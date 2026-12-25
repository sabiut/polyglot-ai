"""After an approved review loop: the reviewed work into Git.

The loop never commits on its own. These helpers read the repository's
state, work out which routes make sense (commit, push, a pull request),
and carry out the one the user confirmed. Only the files the loop
changed are committed, and only while they still match what the
reviewer approved. Nothing here amends, rebases, merges or forces.

Everything that runs Git or ``gh`` is blocking: call it in a thread.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from . import ssh_trust

_TIMEOUT = 60
_NETWORK_TIMEOUT = 180

#: Route keys, in the order they are usually offered.
COMMIT = "commit"
COMMIT_PUSH = "commit_push"
COMMIT_PR = "commit_pr"
PUSH_PR = "push_pr"
BRANCH_PR = "branch_pr"
ROUTES = (COMMIT, COMMIT_PUSH, COMMIT_PR, PUSH_PR, BRANCH_PR)
#: Routes that open (or add to) a pull request.
PR_ROUTES = frozenset({COMMIT_PR, PUSH_PR, BRANCH_PR})
#: How a project takes changes on its default branch.
SOLO, TEAM, FORK = "solo", "team", "fork"


class ShipError(Exception):
    """A Git or ``gh`` step failed. ``output`` is what the command said."""

    def __init__(self, message: str, output: str = "", *, protected: bool = False):
        super().__init__(message)
        self.output = output
        #: The remote refused a push to a protected branch.
        self.protected = protected


def _env() -> dict:
    # Never wait for a password or a question nobody can see.
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}


def _run(args, root, *, timeout=_TIMEOUT, stdin: bytes | None = None, env=None):
    return subprocess.run(
        args,
        cwd=root,
        input=stdin,
        capture_output=True,
        timeout=timeout,
        env=env if env is not None else _env(),
    )


def _text(data: bytes) -> str:
    return os.fsdecode(data).strip()


# ── What the repository looks like ──────────────────────────────────


@dataclass(frozen=True)
class GitFacts:
    repo: bool
    #: None for a detached HEAD.
    branch: str | None = None
    #: The branch pull requests go to, when it can be told.
    default: str | None = None
    upstream: str | None = None
    #: The remote a push goes to, if there is one.
    remote: str | None = None
    #: Host and path only: never the credentials a URL can carry.
    remote_url: str = ""
    ahead: int = 0
    behind: int = 0
    #: "a merge", "a rebase", … when Git is in the middle of one.
    busy: str = ""
    gh: bool = False
    head: str = ""
    git_dir: str = ""
    # Detect changes to fetch and push destinations without retaining credentials.
    remote_id: str = ""
    #: The same without SSH settings, as 0.18.56 saved it for "Fix these" loops.
    legacy_remote_id: str = ""
    # Bind offline commits to the exact Git URLs, including fork upstream.
    # Derived metadata. remote_id and target_id already cover these inputs.
    raw_destination_id: str = field(default="", compare=False)
    ssh_endpoints: tuple[str, ...] = field(default=(), compare=False)
    default_known: bool = False
    fork: bool = False
    target_url: str = ""
    target_id: str = ""
    push_problem: str = ""
    ssh_request: ssh_trust.Request | None = field(default=None, repr=False)
    # Private hashes for the three independently selected Git transports.
    fetch_binding: str = ""
    push_binding: str = ""
    upstream_binding: str = ""

    @property
    def bindings(self) -> tuple[str, str, str]:
        return self.fetch_binding, self.push_binding, self.upstream_binding

    @property
    def on_default(self) -> bool:
        return bool(self.branch) and self.branch == self.default


def _safe_url(url: str) -> str:
    """``url`` without a user name, password or token."""
    if re.search(r"[?#\x00-\x1f\x7f]", url):
        return ""
    url = url.strip()
    match = re.match(r"^([a-zA-Z+.-]+://)(?:[^/]*@)?(.*)$", url)
    if match:
        return match.group(1) + match.group(2)
    return re.sub(r"^[^@/:]+@", "", url)  # git@host:owner/repo


#: Hosts that take SSH under another name than their website.
_SSH_HOSTS = {"ssh.github.com": "github.com", "altssh.gitlab.com": "gitlab.com"}
_SITES = frozenset({"github.com", "gitlab.com", "bitbucket.org", "codeberg.org"})


SSH_UNREAD = "Couldn't read the SSH settings for this remote. Try again."


SSH_CUSTOM = (
    "Cannot verify Git’s custom SSH command. Use OpenSSH with common options "
    "such as -i, -p or -F with a full path."
)
SSH_TRUST = "Review and trust the custom SSH configuration in Repository policy before continuing."
SSH_CONFIG = "Cannot verify the SSH configuration. Use regular files and one literal absolute path per Include."
SSH_PROGRAM = (
    "Couldn't find OpenSSH in a standard system folder, so publishing over SSH is paused. "
    "Local commits and HTTPS remotes still work."
)
SSH_PROBLEMS = (SSH_UNREAD, SSH_CUSTOM, SSH_TRUST, SSH_CONFIG, SSH_PROGRAM)


def ssh_problem(facts) -> str:
    """Why the destination can't be compared: unread SSH settings aren't a changed remote."""
    return facts.push_problem if facts and facts.push_problem in SSH_PROBLEMS else ""


def _ssh_host(
    host: str, user: str, port: str, program: str = "", config: str = ""
) -> tuple[str, str, str] | None:
    """The effective destination, without opening an SSH connection. None if ssh can't say."""
    # The caller already resolved the configured name. Recheck that exact
    # installation, without treating a Cellar/store path as user input.
    ssh = _resolved_ssh(program) if program else _trusted_ssh()
    if program and ssh != program:
        return None
    if not ssh or not re.fullmatch(r"[A-Za-z0-9][\w.-]*", host):
        return None
    args = [ssh, "-G"]
    if config:
        args.extend(["-F", config])
    if user:
        args.extend(["-l", user])
    if port:
        args.extend(["-p", port])
    try:
        result = subprocess.run(
            [*args, host], capture_output=True, stdin=subprocess.DEVNULL, timeout=5, env=_env()
        )
    except (OSError, subprocess.SubprocessError):
        return None
    fields = dict(re.findall(r"(?m)^(hostname|user|port) (\S+)", _text(result.stdout)))
    if result.returncode or "hostname" not in fields:
        return None
    return fields["hostname"].lower(), fields.get("user", user), fields.get("port", port)


# Where OpenSSH is installed. Another program called ssh could be a wrapper.
_SSH_FOLDERS = frozenset(
    {
        "/bin",
        "/usr/bin",
        "/usr/local/bin",
        "/opt/homebrew/bin",
        "/home/linuxbrew/.linuxbrew/bin",
        "/run/current-system/sw/bin",
        "c:/windows/system32/openssh",
        "c:/windows/sysnative/openssh",
        "c:/program files/git/usr/bin",
    }
)
# Where a link in one of those folders, or on PATH, leads for Homebrew and Nix.
_SSH_INSTALL = re.compile(
    r"(?:(?:/opt/homebrew|/usr/local|/home/linuxbrew/\.linuxbrew)/Cellar/openssh/[^/]+"
    r"|/nix/store/[0-9a-z]{32}-openssh-[^/]+)/bin/ssh"
)
# Options that can't change which server, login or port a connection reaches.
_SSH_FLAGS = frozenset("46AaCknqTvx")
_SSH_OPTIONS = frozenset(
    """addkeystoagent addressfamily batchmode ciphers compression connectionattempts
    connecttimeout forwardagent hostkeyalgorithms identitiesonly identityagent identityfile
    ipqos kexalgorithms loglevel macs passwordauthentication preferredauthentications
    pubkeyacceptedalgorithms pubkeyacceptedkeytypes pubkeyauthentication serveralivecountmax
    serveraliveinterval stricthostkeychecking tcpkeepalive userknownhostsfile""".split()
)


@dataclass(frozen=True)
class _SshCommand:
    program: str = ""  # empty for the ssh on PATH
    config: str = ""
    port: str = ""
    options: tuple[str, ...] = field(default=(), repr=False)


def _ssh_program(word: str) -> str | None:
    """Only accept native OpenSSH names and absolute installation paths."""
    if os.name == "nt":
        path = word.replace("\\", "/")
        if path.lower() == "ssh":
            return ""
        if path.lower() == "ssh.exe":
            found = shutil.which(word)
            default = shutil.which("ssh")
            try:
                if found and default and os.path.samefile(found, default):
                    return ""
            except OSError:
                pass
            return None
        path = re.sub(r"^/([A-Za-z])/", r"\1:/", path)
        folder, _, name = path.rpartition("/")
        if not re.match(r"^[a-zA-Z]:/", path) or name.lower() != "ssh.exe":
            return None
        folder = folder.lower()
    else:
        if word == "ssh":
            return ""
        path = word
        folder, _, name = path.rpartition("/")
        if not path.startswith("/") or name != "ssh":
            return None
    if folder in _SSH_FOLDERS:
        return path
    return None


def _trusted_ssh(program: str = "") -> str | None:
    """The real OpenSSH executable to run: only ever one in a standard installation.

    The ssh on PATH can be a link from anywhere, because the program it leads to
    is what gets checked, and what runs.
    """
    candidate = program or shutil.which("ssh")
    if not candidate or not os.path.isabs(candidate):
        return None
    if program and not _ssh_program(candidate):
        return None
    return _resolved_ssh(candidate)


def _resolved_ssh(candidate: str) -> str | None:
    """Validate the final executable, including package-manager installations."""
    try:
        path = Path(candidate).resolve(strict=True)
        if (
            path.is_file()
            and os.access(path, os.X_OK)
            and (_ssh_program(str(path)) or (os.name != "nt" and _SSH_INSTALL.fullmatch(str(path))))
        ):
            return path.as_posix()
    except (OSError, RuntimeError):
        pass
    return None


def _ssh_command(command: str) -> _SshCommand | None:
    """What an OpenSSH command line changes about the destination, None if it can't be told.

    Git hands it to a shell, so anything a shell would work out is left alone.
    """
    if re.search(r"[$`;|&<>()*?\[\]{}#!\r\n]", command):
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    program = _ssh_program(words[0]) if words else None
    if program is None:
        return None
    config = port = ""
    options = []
    rest = iter(words[1:])
    for word in rest:
        if not re.match(r"-[A-Za-z0-9]", word):
            return None
        kind, value = word[1], word[2:]
        if kind not in "iFpo":
            if set(word[1:]) <= _SSH_FLAGS:
                options.append(word)
                continue
            return None
        value = value or next(rest, "")
        if not value:
            return None
        if kind == "o":
            match = re.fullmatch(r"\s*(\w+)\s*[=\s]\s*(\S.*)", value)
            if not match:
                return None
            original = value
            name, value = match[1].lower(), match[2].strip()
            if name == "port":
                kind = "p"
            elif name in _SSH_OPTIONS or (name, value.lower()) in (
                ("controlmaster", "no"),
                ("controlpath", "none"),
            ):
                options.extend(["-o", original])
                continue
            else:
                return None
        if kind == "p":
            if port or not re.fullmatch(r"[0-9]{1,5}", value) or not 0 < int(value) <= 65535:
                return None
            port = value
        elif kind == "F":
            # A relative file could come with the repository.
            if config or not (value == "none" or ssh_trust.absolute(value)):
                return None
            config = value
        elif kind == "i":
            options.extend(["-i", value])
    return _SshCommand(program, config, port, tuple(options))


def _git_ssh(git, root) -> _SshCommand | None:
    """The OpenSSH command Git connects with, None for unsupported.

    Never execute a configured wrapper to discover its settings.
    """

    def setting(name, variable, fallback):
        if variable in os.environ:
            return os.environ[variable]
        result = _run([git, "config", "--null", "--get", name], root)
        if result.returncode == 1:
            return fallback
        if result.returncode or not result.stdout.endswith(b"\0"):
            return None
        return os.fsdecode(result.stdout[:-1])

    variant = setting("ssh.variant", "GIT_SSH_VARIANT", "auto")
    if not variant or variant.lower() not in ("auto", "ssh"):
        return None
    command = setting("core.sshCommand", "GIT_SSH_COMMAND", "")
    if command is None:
        return None
    if command:
        return _ssh_command(command)
    if "GIT_SSH_COMMAND" in os.environ:
        return None
    # GIT_SSH specifies an executable, never a command with arguments.
    program = _ssh_program(os.environ.get("GIT_SSH", "ssh"))
    return None if program is None else _SshCommand(program)


@contextmanager
def _verified_ssh(git_dir, command):
    """Keep one validated executable and private config tree alive through Git exit."""
    if command is None:
        raise ShipError(SSH_CUSTOM)
    program = _trusted_ssh(command.program)
    if not program:
        raise ShipError(SSH_PROGRAM)
    config = command.config
    snapshot = None
    if config and config not in ("none", os.devnull):
        try:
            snapshot = ssh_trust.snapshot(git_dir, config)
        except OSError as exc:
            raise ShipError(SSH_UNREAD) from exc
        except (RuntimeError, ValueError) as exc:
            raise ShipError(SSH_CONFIG) from exc
    request = snapshot.request if snapshot else None
    if request and not ssh_trust.trusted(request):
        yield None, request, ""
        return
    stat = Path(program).stat()
    identity = (
        program,
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        command.options,
        command.port,
        config,
        request.digest if request else "",
    )
    digest = hashlib.sha256(os.fsencode(json.dumps(identity))).hexdigest()
    with snapshot.materialize() if snapshot else nullcontext(config) as pinned:
        yield replace(command, program=program, config=pinned), request, digest


def _binding(key, identity):
    return hashlib.sha256(os.fsencode(json.dumps([key, identity]))).hexdigest()


def _resolve_endpoint(command, host, user, port):
    if command.port and port and port != command.port:
        raise ShipError(SSH_CUSTOM)
    options = {"program": command.program}
    if command.config:
        options["config"] = command.config
    return _ssh_host(host, user, command.port or port, **options)


def _resets_urls(root) -> bool:
    """Since Git 2.46 an empty value clears the URLs a remote already has."""
    found = re.match(r"git version (\d+)\.(\d+)", _git(root, "version"))
    return bool(found) and (int(found[1]), int(found[2])) >= (2, 46)


def _pin_remote(env, remote, url, *, push_token=None):
    """Give only this Git process a remote bound to the already expanded URL.

    A unique rewrite token prevents Git applying insteadOf a second time to
    the verified URL. Explicit pushurl also prevents pushInsteadOf redirects.
    Keep the URL out of argv and the repository's configuration.

    For named pushes the caller sets pushurl with Git's final -c overrides.
    """
    alias = remote if push_token else "polyglot-" + uuid.uuid4().hex
    token = push_token or alias + ":"
    values = []
    if not push_token:
        values = [
            (f"remote.{alias}.url", token),
            (f"remote.{alias}.pushurl", token),
            (f"remote.{alias}.fetch", f"+refs/heads/*:refs/remotes/{remote}/*"),
        ]
    values.append((f"url.{url}.insteadOf", token))
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    for key, value in values:
        env[f"GIT_CONFIG_KEY_{count}"] = key
        env[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    return alias


@contextmanager
def network_env(root, remote, *, push, expected, push_token=None):
    """Recheck the selected transport and override live Git SSH settings for this call.

    Only named pushes supply a rewrite token for the command-line override.
    """
    url = _git(root, "remote", "get-url", *(["--push", "--all"] if push else []), remote)
    if not url or len(url.splitlines()) != 1:
        raise ShipError("Cannot verify a single Git destination.")
    if not expected:
        expected = read_facts(root, fork=remote == "upstream")
    if expected.push_problem:
        raise ShipError(expected.push_problem)
    if remote == "upstream" and expected.fork and not push:
        binding = expected.upstream_binding
    elif remote == expected.remote:
        binding = expected.push_binding if push else expected.fetch_binding
    else:
        raise ShipError("Remote changed. Refresh the destination.")
    git_dir = _git(root, "rev-parse", "--absolute-git-dir")
    if str(Path(git_dir).resolve()) != expected.git_dir:
        raise ShipError("Git checkout changed. Refresh the destination.")
    env = _env()
    # Never let a non-SSH operation fall back to a live SSH command.
    env["GIT_SSH_COMMAND"] = "false"
    env["GIT_SSH_VARIANT"] = "ssh"
    env.pop("GIT_SSH", None)
    keys = {}
    _transport(url, keys, lambda *_: None)
    if not keys:
        if binding != _binding(url, ""):
            raise ShipError("Remote changed. Refresh the destination.")
        yield env, _pin_remote(env, remote, url, push_token=push_token)
        return
    command = _git_ssh(shutil.which("git"), root)
    with _verified_ssh(git_dir, command) as (pinned, request, identity):
        if not pinned or request != expected.ssh_request:
            raise ShipError(SSH_TRUST)
        resolved = {}
        _, key = _transport(url, resolved, lambda *args: _resolve_endpoint(pinned, *args))
        endpoint = next(iter(resolved.values()))
        if not endpoint or binding != _binding(key, identity):
            raise ShipError("SSH destination changed. Refresh and confirm again.")
        host, user, port = endpoint
        args = [pinned.program, *pinned.options]
        if pinned.config:
            args.extend(["-F", pinned.config])
        args.extend(["-o", "HostName=" + host])
        if user:
            args.extend(["-l", user])
        if port:
            args.extend(["-p", port])
        env["GIT_SSH_COMMAND"] = shlex.join(args)
        yield env, _pin_remote(env, remote, url, push_token=push_token)


def _transport(raw: str, resolved: dict, resolve=None) -> tuple[str, str]:
    """Return a sanitized site URL and a private transport identity for hashing.

    Share lookups only within one Git snapshot. Included SSH configuration files
    can change without touching ~/.ssh/config.
    """
    url = _safe_url(raw)
    # Git accepts both legacy spellings for SSH transport.
    url = re.sub(r"^(?:git\+ssh|ssh\+git)://", "ssh://", url)
    match = re.match(r"^(ssh://)([^/:]+)(:\d+)?(/.*)$", url)
    if not match and ("://" in url or re.match(r"^[A-Za-z]:[/\\]", url)):
        return url, raw
    match = match or re.match(r"^()([^/:]+)()(:.*)$", url)
    if not match:
        return url, raw
    host = match[2]
    login = re.match(r"^(?:(?:ssh|git\+ssh|ssh\+git)://)?([\w.-]+)@", raw)
    key = host, login[1] if login else "", (match[3] or "").lstrip(":")
    if key not in resolved:
        resolved[key] = (resolve or _ssh_host)(*key)
    endpoint = resolved[key] or key
    real = _SSH_HOSTS.get(endpoint[0], endpoint[0])
    # Preserve a self-hosted web name even if the SSH address is internal.
    if real != host and (
        real in _SITES or ("." not in host and re.fullmatch(r"[\w-]+(?:\.[\w-]+)*\.[a-z]+", real))
    ):
        url = match[1] + real + match[4]
    return url, json.dumps([raw, *endpoint])


def _site_url(url: str) -> str:
    return _transport(url, {})[0]


def repository(url: str) -> str:
    """Web identity for a Git transport URL. Keep the original URL for Git and fingerprints."""
    from urllib.parse import urlsplit

    value = _safe_url(url or "")
    if "://" in value:
        try:
            parts = urlsplit(value)
            if (
                parts.scheme not in ("ssh", "http", "https")
                or not parts.hostname
                or parts.query
                or parts.fragment
                or parts.port == 0
            ):
                return ""
            # A transport port is not a namespace. Never guess a different web endpoint.
            if parts.scheme != "ssh" and parts.port not in (
                None,
                443 if parts.scheme == "https" else 80,
            ):
                return ""
            value = parts.hostname + parts.path
        except ValueError:
            return ""
    else:
        # Only scp syntax identifies a host here. Bare paths are local Git remotes.
        if not re.match(r"^[^/:]+:", value) or re.match(r"^[A-Za-z]:[/\\]", value):
            return ""
        value = value.replace(":", "/", 1)
    return repository_identity(value.rstrip("/").removesuffix(".git"))


def repository_identity(value: str) -> str:
    """Validate a stored web identity separately from Git transport parsing."""
    if not re.fullmatch(r"[a-zA-Z0-9][\w.-]*/(?:[\w.-]+/)+[\w.-]+", value) or any(
        x in (".", "..") for x in value.split("/")
    ):
        return ""
    host, path = value.split("/", 1)
    return host.lower() + "/" + path


def read_facts(root, *, fork=False) -> GitFacts:
    """The repository's branch, remote and state, as seen from ``root``."""
    git = shutil.which("git")
    root = Path(root)
    if not git:
        return GitFacts(repo=False)

    def out(*args: str) -> str | None:
        result = _run([git, *args], root)
        return _text(result.stdout) if result.returncode == 0 else None

    git_dir = out("rev-parse", "--absolute-git-dir")
    if not git_dir:
        return GitFacts(repo=False)
    marks = (
        ("MERGE_HEAD", "a merge"),
        ("rebase-merge", "a rebase"),
        ("rebase-apply", "a rebase"),
        ("CHERRY_PICK_HEAD", "a cherry-pick"),
        ("REVERT_HEAD", "a revert"),
        ("BISECT_LOG", "a bisect"),
    )
    busy = next((what for name, what in marks if (Path(git_dir) / name).exists()), "")
    branch = out("symbolic-ref", "--quiet", "--short", "HEAD")
    remotes = (out("remote") or "").split()
    preferred = (out("config", "--get", f"branch.{branch}.pushRemote") if branch else None) or out(
        "config", "--get", "remote.pushDefault"
    )
    tracked = out("config", "--get", f"branch.{branch}.remote") if branch else None
    remote = preferred or ("origin" if fork else tracked)
    problem = ""
    if remote not in remotes:
        if preferred or fork or (tracked and tracked != "."):
            problem = "The configured push remote is unavailable. Check Git remote settings."
            remote = None
        else:
            remote = (
                "origin" if "origin" in remotes else (remotes[0] if len(remotes) == 1 else None)
            )
            if remotes and not remote:
                problem = "Choose a Git push remote before publishing."
    target = (out("remote", "get-url", "upstream") or "") if fork else ""
    if fork and (not target or remote == "upstream"):
        problem = "Fork mode requires a separate push remote and an upstream remote."
    resolved = {}
    config_problem = ""
    request = None
    identity = ""
    command = None

    def resolve(host, user, port):
        nonlocal command, config_problem, request, identity
        if config_problem:
            return None
        try:
            if command is None:
                command = _git_ssh(git, root)
            with _verified_ssh(git_dir, command) as (pinned, current, digest):
                if not pinned:
                    request = current
                    config_problem = SSH_TRUST
                    return None
                if identity and identity != digest:
                    config_problem = SSH_UNREAD
                    return None
                identity, request = digest, current
                return _resolve_endpoint(pinned, host, user, port)
        except ShipError as exc:
            config_problem = str(exc)
        except (OSError, RuntimeError, ValueError):
            config_problem = SSH_UNREAD
        return None

    def transport(url):
        safe, key = _transport(url, resolved, resolve)
        return safe, key, _binding(key, identity if key != url else "")

    fetch_binding = push_binding = upstream_binding = ""
    remote_url = remote_id = legacy_id = ""
    if remote:
        fetch = out("remote", "get-url", remote)
        push_urls = out("remote", "get-url", "--push", "--all", remote)
        if not fetch or not push_urls or len(push_urls.splitlines()) != 1:
            problem = "Cannot publish with missing or multiple push URLs. Choose one destination."
            remote_id = hashlib.sha256(
                os.fsencode((fetch or "") + "\0" + (push_urls or ""))
            ).hexdigest()
        else:
            legacy_id = hashlib.sha256(os.fsencode(fetch + "\0" + push_urls)).hexdigest()
            _, fetch_id, fetch_binding = transport(fetch)
            remote_url, push_id, push_binding = transport(push_urls)
            remote_id = hashlib.sha256(os.fsencode(fetch_id + "\0" + push_id)).hexdigest()
    target_url, target_key, upstream_binding = transport(target) if target else (remote_url, "", "")
    if None in resolved.values():
        problem = problem or config_problem or SSH_UNREAD
    default = None
    if remote:
        head = out("symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD")
        if head and head.startswith(remote + "/"):
            default = head[len(remote) + 1 :]
    known = bool(default)
    if not default:
        for name in ("main", "master", "trunk", "develop"):
            if out("show-ref", "--verify", "--quiet", f"refs/heads/{name}") is not None:
                default = name
                break
    if not default and branch and branch in ("main", "master"):
        default = branch  # a new repository: the branch has no commit yet
    upstream = out("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}") if branch else None
    ahead = behind = 0
    if upstream:
        counts = (out("rev-list", "--left-right", "--count", "@{u}...HEAD") or "").split()
        if len(counts) == 2 and all(c.isdigit() for c in counts):
            behind, ahead = int(counts[0]), int(counts[1])
    return GitFacts(
        repo=True,
        head=out("rev-parse", "--verify", "HEAD") or "",
        git_dir=str(Path(git_dir).resolve()),
        branch=branch,
        default=default,
        upstream=upstream,
        remote=remote,
        remote_url=remote_url,
        remote_id=remote_id,
        legacy_remote_id=legacy_id,
        raw_destination_id=hashlib.sha256(os.fsencode(legacy_id + "\0" + target)).hexdigest()
        if legacy_id
        else "",
        ssh_endpoints=tuple(
            dict.fromkeys(
                f"{host}:{port}" if port else host
                for endpoint in resolved.values()
                if endpoint
                for host, _, port in [endpoint]
            )
        ),
        default_known=known,
        fork=fork,
        target_url=target_url if target or not fork else "",
        target_id=hashlib.sha256(os.fsencode(target_key)).hexdigest() if target else remote_id,
        push_problem=problem,
        ssh_request=request,
        fetch_binding=fetch_binding,
        push_binding=push_binding,
        upstream_binding=upstream_binding,
        ahead=ahead,
        behind=behind,
        busy=busy,
        gh=bool(shutil.which("gh")),
    )


def verify_checkout(
    root, expected: GitFacts, branch: str, head: str, *, local_only=False
) -> GitFacts:
    """Recheck the local checkout and the destination the user confirmed."""
    current = read_facts(root, fork=True) if expected.fork else read_facts(root)
    # Only tolerate an already disclosed outage for a local commit. All
    # checkout fields and raw transport fingerprints must still match.
    if (unread := ssh_problem(current)) and not (local_only and ssh_problem(expected)):
        raise ShipError(unread)
    if (
        not current.repo
        or current.busy
        or current.git_dir != expected.git_dir
        or current.branch != branch
        or current.head != head
        or current.default != expected.default
        or current.remote != expected.remote
        or current.remote_url != expected.remote_url
        or current.target_url != expected.target_url
        or current.remote_id != expected.remote_id
        or current.target_id != expected.target_id
        or current.ssh_request != expected.ssh_request
        or current.fetch_binding != expected.fetch_binding
        or current.push_binding != expected.push_binding
        or current.upstream_binding != expected.upstream_binding
        or current.push_problem != expected.push_problem
    ):
        raise ShipError(
            "The repository, branch, HEAD or remote changed. Review the current checkout before continuing."
        )
    return current


def open_pr(root, branch: str) -> tuple[int, str] | None:
    """``(number, url)`` of the branch's open pull request, if ``gh`` can tell."""
    gh = shutil.which("gh")
    if not gh or not branch:
        return None
    try:
        result = _run([gh, "pr", "view", branch, "--json", "number,url,state"], root, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    try:
        data = json.loads(result.stdout or b"{}")
    except ValueError:
        return None
    if (
        isinstance(data, dict)
        and data.get("state") == "OPEN"
        and isinstance(data.get("number"), int)
        and isinstance(data.get("url"), str)
    ):
        return data["number"], data["url"]
    return None


# ── Which routes make sense ─────────────────────────────────────────


def routes(facts: GitFacts, mode: str | None, pr: tuple[int, str] | None = None):
    """``(route keys, why none)``: the primary route first.

    ``mode`` is how the project takes changes on its default branch
    (``SOLO`` or ``TEAM``), or None when that hasn't been asked yet: the
    caller asks first, and both kinds of route are offered meanwhile.
    """
    if not facts.repo:
        return [], "This project isn't a Git repository, so there's nothing to commit to."
    if facts.busy:
        return [], (
            f"Git is in the middle of {facts.busy}. Finish or abort it first, "
            "then commit from Source Control."
        )
    if not facts.branch:
        return [], "Git isn't on a branch (detached HEAD). Switch to a branch first."
    if not facts.remote or facts.push_problem:
        return [COMMIT], ""
    if mode in (TEAM, FORK) and (not facts.default_known or not facts.default):
        return [COMMIT], ""
    if not facts.on_default:
        if pr:
            return [PUSH_PR, COMMIT], ""
        if not facts.default:
            return [COMMIT_PUSH, COMMIT], ""
        return [COMMIT_PR, COMMIT_PUSH, COMMIT], ""
    if mode in (TEAM, FORK):
        return [BRANCH_PR, COMMIT], ""
    if mode == SOLO:
        return [COMMIT_PUSH, COMMIT, BRANCH_PR], ""
    return [COMMIT_PUSH, BRANCH_PR, COMMIT], ""


def request_name(pr: tuple[int, str], *, short=False) -> str:
    if "/-/merge_requests/" in pr[1]:
        return f"MR !{pr[0]}" if short else f"merge request !{pr[0]}"
    return f"PR #{pr[0]}" if short else f"pull request #{pr[0]}"


def label(route: str, pr: tuple[int, str] | None = None) -> str:
    return {
        COMMIT: "Commit",
        COMMIT_PUSH: "Commit and push",
        COMMIT_PR: "Commit and open PR",
        PUSH_PR: f"Commit and push to {request_name(pr, short=True)}" if pr else "Commit and push",
        BRANCH_PR: "New branch and PR",
    }[route]


def steps(route: str, facts: GitFacts, files: int, branch: str = "", pr=None) -> list[str]:
    """What a route does, one step per line, for the confirmation."""
    what = f"{files} file{'s' if files != 1 else ''}"
    target = branch if route == BRANCH_PR else facts.branch
    out = []
    if route == BRANCH_PR:
        out.append(f"Create the branch {branch} from {facts.branch}, keeping the changes.")
    out.append(f"Commit {what} on {target}.")
    if route in (COMMIT_PUSH, COMMIT_PR, PUSH_PR, BRANCH_PR):
        out.append(f"Push {target} to {facts.remote}.")
    if route in (COMMIT_PR, BRANCH_PR):
        out.append(f"Open a pull request from {target} into {facts.default}.")
    if route == PUSH_PR and pr:
        out.append(f"The push updates {request_name(pr)}.")
    return out


def branch_name(task: str, existing=frozenset()) -> str:
    """``loop/<a few words of the task>``, not already taken."""
    words = re.findall(r"[a-z0-9]+", (task or "").lower())
    slug = ""
    for word in words:
        if len(slug) + len(word) + 1 > 40:
            break
        slug = f"{slug}-{word}" if slug else word
    # Cut short, it can end on a word that leads nowhere: "due-dates-and".
    slug = re.sub(r"(?:-(?:a|an|and|as|at|by|for|from|in|of|on|or|so|the|to|with))+$", "", slug)
    name = "loop/" + (slug or "changes")
    candidate, n = name, 2
    while candidate in existing:
        candidate, n = f"{name}-{n}", n + 1
    return candidate


def local_branches(root) -> set[str]:
    git = shutil.which("git")
    if not git:
        return set()
    result = _run([git, "for-each-ref", "--format=%(refname:short)", "refs/heads"], root)
    return set(_text(result.stdout).splitlines()) if result.returncode == 0 else set()


def valid_branch(root, name: str) -> bool:
    git = shutil.which("git")
    if not git or not name or name.startswith("-"):
        return False
    return _run([git, "check-ref-format", "--branch", name], root).returncode == 0


def uncommitted(root) -> list[str]:
    """Uncommitted paths under ``root``, relative to it: changed, new, deleted or staged."""
    git = shutil.which("git")
    if not git:
        return []
    names: set[str] = set()
    for args in (
        ["ls-files", "--modified", "--deleted", "--others", "--exclude-standard", "-z", "--", "."],
        ["diff", "--cached", "--name-only", "--relative", "-z", "--", "."],
    ):
        try:
            result = _run([git, *args], root)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            names.update(n for n in os.fsdecode(result.stdout).split("\0") if n)
    return sorted(names)


# ── Is it still what was reviewed? ──────────────────────────────────


def fingerprint(root, name: str) -> list | None:
    """A file's identity for the staleness check: None when it doesn't exist.

    Matches ``manifest_fingerprint`` of a snapshot entry: the executable
    bits and a SHA-256 of the contents; for a file withheld from review
    (a secret), only that it was withheld.
    """
    from polyglot_ai.core.file_safety import check_blocked_file
    from polyglot_ai.core.security import is_secret_file

    relative = Path(name)
    if not relative.parts or relative.anchor or ".." in relative.parts or ".git" in relative.parts:
        raise ShipError("An approved path is outside the project.")
    path = Path(root)
    try:
        for part in relative.parts:
            path = path / part
            if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                return ["not a file"]
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not path.is_file():
        return ["not a file"]
    bits = info.st_mode & 0o111
    if is_secret_file(path) or any(check_blocked_file(part) for part in Path(name).parts):
        return [bits, "withheld"]
    with path.open("rb") as source:
        return [bits, hashlib.file_digest(source, "sha256").hexdigest()]


def manifest_fingerprint(entry) -> list | None:
    """``fingerprint`` of a ``ChangeTracker`` snapshot entry."""
    if not entry:
        return None
    if entry[1] in ("text", "binary or large"):
        return [entry[0], entry[2]]
    if entry[1] == "template":
        from . import env_template

        if env_template.clean(entry[3]):
            return [entry[0], entry[2], "template", "withheld"]
    if entry[1] in ("withheld", "template"):
        return [entry[0], "withheld"]
    return ["unreadable"]


def _template_digest(data):
    import hmac
    from polyglot_ai.constants import DATA_DIR
    from .loop_changes import fingerprint_key, TrackingError

    try:
        return hmac.new(fingerprint_key(DATA_DIR), data, "sha256").hexdigest()
    except (TrackingError, OSError) as exc:
        raise ShipError("Unable to verify the local template fingerprint.") from exc


def inspect_template(root, name, expected):
    """Read only a validated, reviewed template for local display. Never log the contents."""
    import hmac
    import stat

    from polyglot_ai.core.file_safety import check_blocked_file
    from . import env_template

    error = ShipError("Template unavailable, changed or no longer safe. Review the files again.")
    relative = Path(name)
    if (
        not expected
        or len(expected) != 4
        or not isinstance(expected[1], str)
        or not expected[1].isascii()
        or expected[2:] != ["template", "withheld"]
        or not env_template.is_template(name)
        or relative.anchor
        or ".." in relative.parts
        or any(check_blocked_file(p) or p.startswith(".") for p in relative.parts[:-1])
    ):
        raise error
    path = Path(root)
    for part in relative.parts:
        path /= part
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise error
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o111 != expected[0]:
        raise error
    with path.open("rb") as stream:
        data = stream.read(env_template.MAX_BYTES + 1)
    if not env_template.clean(env_template.validate(data)) or not hmac.compare_digest(
        _template_digest(data), expected[1]
    ):
        raise error
    return data.decode("utf-8-sig")


def _selected_template(entry):
    return entry and len(entry) == 3 and entry[2] == "template"


def _matches(root, name, expected):
    if _selected_template(expected):
        try:
            inspect_template(root, name, [*expected, "withheld"])
        except (OSError, ShipError):
            return False
        return True
    return (fingerprint(root, name) or None) == (expected or None)


def stale(root, approved: dict) -> list[str]:
    """Approved paths whose files changed since the review."""
    return sorted(name for name, expected in approved.items() if not _matches(root, name, expected))


def withheld(approved: dict) -> list[str]:
    """Paths the reviewer never saw the contents of: never committed by the loop."""
    return sorted(
        name
        for name, value in approved.items()
        if value and (value[-1] == "withheld" or value[0] in ("unreadable", "not a file"))
    )


# ── Doing it ────────────────────────────────────────────────────────


def _git(
    root,
    *args: str,
    stdin: bytes | None = None,
    timeout=_TIMEOUT,
    env=None,
    config: tuple[str, ...] = (),
) -> str:
    git = shutil.which("git")
    if not git:
        raise ShipError("Git isn't installed.")
    command = next((a for a in args if not a.startswith("-")), "")
    try:
        overrides = [arg for setting in config for arg in ("-c", setting)]
        result = _run([git, *overrides, *args], root, stdin=stdin, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as error:
        raise ShipError(f"git {command} took too long and was stopped.") from error
    if result.returncode:
        output = (_text(result.stderr) + "\n" + _text(result.stdout)).strip()
        # Remote diagnostics can echo the full transport including signed parameters.
        output = re.sub(r"(?i)[a-z][a-z0-9+.-]*://\S+", "[remote]", output)
        raise ShipError(f"git {command} failed.", output[-4000:])
    return _text(result.stdout)


def _pathspec(paths) -> bytes:
    return b"\0".join(os.fsencode(p) for p in paths)


def switch_branch(root, name: str, *, at: str = "", destination: str = "") -> None:
    """A new branch at HEAD, taking the uncommitted changes with it."""
    if not valid_branch(root, name):
        raise ShipError(f"{name} isn't a valid branch name.")
    if name in local_branches(root):
        raise ShipError(f"A branch called {name} already exists.")
    # The old branch may be the only place where the destination is configured.
    # Pin the new branch before switching. Never overwrite an existing preference.
    key = f"branch.{name}.pushRemote"
    added = False
    if destination:
        result = _run([shutil.which("git"), "config", "--get-all", key], root)
        if result.returncode == 1:
            _git(root, "config", "--local", key, destination)
            added = True
        elif result.returncode or _text(result.stdout).splitlines() != [destination]:
            raise ShipError("The new branch has a different push destination. Choose another name.")
    try:
        _git(root, "switch", "-c", name, *([at] if at else []))
    except ShipError:
        if added and name not in local_branches(root):
            _git(root, "config", "--local", "--fixed-value", "--unset", key, destination)
        raise


def commit(
    root,
    paths,
    message: str,
    *,
    approved: dict | None = None,
    checkout: GitFacts | None = None,
    local_only=False,
) -> str:
    """Commit exactly ``paths`` as they are in the working tree; the new commit's SHA.

    Changes staged for other paths stay staged and out of the commit. New
    files are marked with intent-to-add only, so a failed commit (a hook
    that refuses it) leaves the index as it was.
    """
    paths = sorted(set(paths))
    if not paths:
        raise ShipError("There is nothing to commit.")
    if not message.strip():
        raise ShipError("The commit message is empty.")
    spec = _pathspec(paths)
    wanted = set(paths)
    untracked = [
        p
        for p in _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ".").split(
            "\0"
        )
        if p in wanted
    ]
    if approved is not None:
        if wanted != set(approved):
            raise ShipError("The selected files differ from the approved paths.")
        changed = stale(root, approved)
        if changed:
            raise ShipError(
                "Not committed. Files changed since the review: " + ", ".join(changed[:10])
            )
    if checkout is not None:
        verify_checkout(root, checkout, checkout.branch, checkout.head, local_only=local_only)
    if untracked:
        _git(
            root,
            "--literal-pathspecs",
            "add",
            "--intent-to-add",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            stdin=_pathspec(untracked),
        )
    with tempfile.NamedTemporaryFile("wb", suffix=".txt", delete=False) as handle:
        handle.write(message.strip().encode("utf-8") + b"\n")
    try:
        _git(
            root,
            "--literal-pathspecs",
            "commit",
            "--only",
            "--file",
            handle.name,
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            stdin=spec,
            timeout=_NETWORK_TIMEOUT,  # hooks can run the tests
        )
    except ShipError as error:
        if untracked:
            try:
                _git(
                    root,
                    "--literal-pathspecs",
                    "rm",
                    "--cached",
                    "--quiet",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                    stdin=_pathspec(untracked),
                )
            except ShipError:
                pass
        raise ShipError(
            "The commit didn't go through. Nothing was committed.", error.output
        ) from error
    finally:
        os.unlink(handle.name)
    return _git(root, "rev-parse", "HEAD")


def verify_commit(root, sha: str, parent: str, approved: dict) -> None:
    """Check the actual Git objects, including changes outside a nested project.

    Hooks can alter the index. Never push or release an unexpected tree, and
    never try to undo a local commit on the user's behalf.
    """
    problem = "The local commit differs from the reviewed changes. Inspect it in Source Control before publishing."
    if _git(root, "rev-list", "--parents", "-n", "1", sha).split() != [sha] + (
        [parent] if parent else []
    ):
        raise ShipError(problem)
    git = shutil.which("git")
    prefix = _git(root, "rev-parse", "--show-prefix")
    wanted = {prefix + name: entry for name, entry in approved.items()}
    result = _run(
        [
            git,
            "diff-tree",
            "--root",
            "-r",
            "--no-renames",
            "--no-commit-id",
            "--no-abbrev",
            "--raw",
            "-z",
            sha,
        ],
        root,
    )
    fields = result.stdout.split(b"\0")
    if result.returncode or fields[-1] or len(fields) != 2 * len(wanted) + 1:
        raise ShipError(problem)
    for header, path in zip(fields[::2], fields[1::2]):
        _, mode, _, oid, status = header.split()
        name = os.fsdecode(path)
        if name not in wanted:
            raise ShipError(problem)
        entry = wanted.pop(name)
        if entry is None and status == b"D":
            continue
        if not entry or mode not in (b"100644", b"100755"):
            raise ShipError(problem)
        blob = _run([git, "cat-file", "blob", oid.decode("ascii")], root)
        bits = int(mode, 8) & 0o111
        if _selected_template(entry):
            from . import env_template

            digest = _template_digest(blob.stdout)
            if (
                blob.returncode
                or not env_template.is_template(name.removeprefix(prefix))
                or not env_template.clean(env_template.validate(blob.stdout))
                or [bits, digest, "template"] != entry
            ):
                raise ShipError(problem)
        elif blob.returncode or [bits, hashlib.sha256(blob.stdout).hexdigest()] != entry:
            raise ShipError(problem)


_PROTECTED = re.compile(
    r"protected branch|GH006|pre-receive hook declined|not allowed to push|"
    r"push access .* denied|You are not allowed to force|changes must be made through a pull request",
    re.IGNORECASE,
)
_BEHIND = re.compile(r"non-fast-forward|fetch first|\[rejected\]", re.IGNORECASE)


def contains(root, commit: str, ref: str) -> bool:
    """Whether ``commit`` is in the history of ``ref``, as far as is known here."""
    try:
        _git(root, "merge-base", "--is-ancestor", commit, ref)
    except (ShipError, OSError, subprocess.SubprocessError):
        return False
    return True


def earlier_commits(root, parent, target):
    """Count commits in the request before the verified single-parent loop commit."""
    if not all(
        isinstance(oid, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid)
        for oid in (parent, target)
    ):
        return None
    if parent == target:
        return 0
    try:
        if _git(root, "rev-parse", "--is-shallow-repository") != "false":
            return None
        return int(_git(root, "rev-list", "--count", parent, "^" + target, "--"))
    except (ShipError, ValueError, OSError, subprocess.SubprocessError):
        return None


def push(
    root,
    remote: str,
    branch: str,
    *,
    set_upstream: bool,
    sha: str = "",
    expected_tip: str | None = None,
    expected: GitFacts | None = None,
) -> None:
    # The branch can move after verification. Send only the verified object.
    source = sha or _git(root, "rev-parse", "--verify", f"refs/heads/{branch}")
    # A lease enforces create-only or an exact previewed tip. Never permit a rewrite.
    guard = []
    if expected_tip is not None:
        if expected_tip:
            try:
                _git(root, "merge-base", "--is-ancestor", expected_tip, source)
            except ShipError as exc:
                raise ShipError(
                    "The destination is ahead or diverged. Fetch and review before pushing."
                ) from exc
        guard = [f"--force-with-lease=refs/heads/{branch}:{expected_tip}"]
    sent = False
    try:
        token = None
        config = ()
        if "=" not in remote and _resets_urls(root):
            # Git reads inherited GIT_CONFIG_PARAMETERS after GIT_CONFIG_COUNT.
            # Reset and set pushurl last, so even a parent git -c cannot append
            # a second destination. Hooks still see the familiar remote name.
            token = "polyglot-" + uuid.uuid4().hex + ":"
            key = f"remote.{remote}.pushurl"
            config = (f"{key}=", f"{key}={token}")
        with network_env(root, remote, push=True, expected=expected, push_token=token) as (
            env,
            alias,
        ):
            sent = True
            args = [
                "push",
                "--no-follow-tags",
                *guard,
                "--",
                alias,
                f"{source}:refs/heads/{branch}",
            ]
            _git(root, *args, timeout=_NETWORK_TIMEOUT, env=env, config=config)
    except ShipError as error:
        if not sent:
            # The destination didn't pass its last check: say why, Git never ran.
            raise ShipError(f"{error} Nothing was pushed.", error.output) from error
        if _PROTECTED.search(error.output):
            raise ShipError(
                f"{remote} refused the push: {branch} is protected. "
                "Changes go in through a pull request.",
                error.output,
                protected=True,
            ) from error
        if _BEHIND.search(error.output):
            raise ShipError(
                f"{remote} has commits on {branch} that this copy doesn't. "
                "The commit stays local: pull, then push.",
                error.output,
            ) from error
        raise ShipError(f"The push to {remote} failed. The commit stays local.", error.output)

    if set_upstream:
        try:
            _git(root, "branch", "--set-upstream-to", f"{remote}/{branch}", branch)
        except ShipError:
            # The push succeeded even if a restricted fetch refspec prevents tracking.
            pass


def create_pr(
    root, base: str, branch: str, title: str, body: str, *, repository="", draft=False, token=""
) -> str:
    """Open a pull request with ``gh``; its URL."""
    gh = shutil.which("gh")
    if not gh:
        raise ShipError("The GitHub CLI (gh) isn't installed.")
    env = _env()
    if token:
        env.pop("GH_DEBUG", None)
        env.update(GH_TOKEN=token, GH_ENTERPRISE_TOKEN=token)
    try:
        result = _run(
            [
                gh,
                "pr",
                "create",
                *(["--draft"] if draft else []),
                *(["--repo", repository] if repository else []),
                "--base",
                base,
                "--head",
                branch,
                "--title",
                title,
                "--body-file",
                "-",
            ],
            root,
            stdin=body.encode("utf-8"),
            env=env,
            timeout=_NETWORK_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise ShipError("gh pr create took too long and was stopped.") from error
    output = (_text(result.stdout) + "\n" + _text(result.stderr)).strip()
    if result.returncode:
        raise ShipError("gh couldn't open the pull request.", output[-4000:])
    urls = re.findall(r"https?://\S+", output)
    return urls[-1] if urls else ""


def compare_url(remote_url: str, base: str, branch: str, *, lab=None) -> str:
    """Where to open a pull request by hand, for GitHub and GitLab remotes."""
    repo = repository(remote_url)
    if not repo:
        return ""
    host, path = repo.split("/", 1)
    from .pr.publication import is_gitlab
    from urllib.parse import quote

    base, branch = quote(base, safe="/"), quote(branch, safe="/")
    if lab is False or (lab is None and host == "github.com"):
        return f"https://{host}/{path}/compare/{base}...{branch}?expand=1"
    if lab is True or (lab is None and is_gitlab(host)):
        return (
            f"https://{host}/{path}/-/merge_requests/new"
            f"?merge_request%5Bsource_branch%5D={branch}&merge_request%5Btarget_branch%5D={base}"
        )
    return ""


# ── Release ─────────────────────────────────────────────────────────

_RELEASE_WORD = re.compile(r"\brelease\b", re.IGNORECASE)
_RELEASE_HEADING = re.compile(r"^#+ .*\breleas", re.IGNORECASE | re.MULTILINE)
_RELEASE_TARGET = re.compile(r"^release\s*:", re.MULTILINE)


def release_doc(root) -> str | None:
    """The file that says how this project releases, relative to ``root``."""
    root = Path(root)

    def valid(path):
        return not path.is_symlink() and not path.parent.is_symlink() and path.is_file()

    def read(name: str) -> str:
        try:
            if not valid(root / name):
                return ""
            return (root / name).read_text(encoding="utf-8", errors="replace")[:200_000]
        except OSError:
            return ""

    for name in ("RELEASING.md", "RELEASE.md", "docs/RELEASING.md", "docs/release.md"):
        if valid(root / name):
            return name
    docs = root / "docs"
    if not docs.is_symlink() and docs.is_dir():
        for path in sorted(docs.glob("releas*.md")):
            if valid(path):
                return path.relative_to(root).as_posix()
    if _RELEASE_HEADING.search(read("CONTRIBUTING.md")):
        return "CONTRIBUTING.md"
    for name in ("CLAUDE.md", "AGENTS.md"):
        if _RELEASE_WORD.search(read(name)):
            return name
    for name in ("Makefile", "justfile", "Justfile"):
        if _RELEASE_TARGET.search(read(name)):
            return name
    return None


def verify_release_checkout(root, doc):
    """Fail closed, including untracked files and dirty submodules in the repository."""
    if _git(root, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"):
        raise ShipError(
            "Release requires a clean checkout. Inspect staged, unstaged and untracked files first."
        )
    _git(root, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", doc)


def release_snapshot(root):
    if name := release_doc(root):
        with (Path(root) / name).open("rb") as source:
            return name, hashlib.file_digest(source, "sha256").hexdigest()
    return None


def release_request(doc: str, commit_sha: str, branch: str) -> str:
    return (
        f"The review loop's changes are committed on {branch} as {commit_sha[:12]}. "
        f"Release them as {doc} describes. Read it first and follow it step by step; "
        "if it leaves a decision open (the version number, for example), ask me. "
        "Stop and tell me if a step fails."
    )


# ── The builder's draft ─────────────────────────────────────────────


@dataclass
class Draft:
    subject: str
    body: str = ""
    pr_title: str = ""
    pr_body: str = ""
    #: The builder wrote it; False when the app had to.
    by_builder: bool = True

    @property
    def message(self) -> str:
        return self.subject.strip() + (f"\n\n{self.body.strip()}" if self.body.strip() else "")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data) -> Draft | None:
        if not isinstance(data, dict) or not isinstance(data.get("subject"), str):
            return None
        fields = {k: data.get(k) for k in ("subject", "body", "pr_title", "pr_body")}
        if not all(isinstance(v, str) for v in fields.values()):
            return None
        return cls(**fields, by_builder=data.get("by_builder") is not False)


def draft_request(reviewer: str, round_: int, declined: str = "") -> str:
    verdict = (
        f"Only the selected scope passed in round {round_}. {reviewer} still requested changes for declined findings {declined}. Do not claim full approval. "
        if declined
        else f"{reviewer} reviewed your changes in round {round_} and approved them. "
    )
    return (
        verdict
        + "Describe the changes without copying private prompts, attachments or credentials. "
        "Nothing is committed yet. Don't change any files and don't run anything.\n\n"
        "Draft the commit message and a pull request description for the changes, "
        "in exactly this format:\n\n"
        "COMMIT SUBJECT: <one line, at most 72 characters, saying what the change does>\n"
        "COMMIT BODY:\n<a few short lines: what changed and why>\n"
        "PR TITLE: <one line>\n"
        "PR BODY:\n<what changed, why, and how it was checked>\n\n"
        "The user reviews and edits this before anything is committed."
    )


_SECTION = re.compile(
    r"^\s*\**\s*(COMMIT SUBJECT|COMMIT BODY|PR TITLE|PR BODY)\s*\**\s*:\s*\**",
    re.IGNORECASE | re.MULTILINE,
)


def parse_draft(text: str) -> Draft | None:
    """The builder's draft, or None when it isn't in the asked-for format."""
    text = re.sub(r"^```[a-z]*\s*$", "", text or "", flags=re.MULTILINE)
    marks = list(_SECTION.finditer(text))
    parts: dict[str, str] = {}
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        value = text[mark.end() : end]
        value = re.sub(r"^\s*STATUS:.*$", "", value, flags=re.MULTILINE | re.IGNORECASE)
        parts.setdefault(mark.group(1).upper(), value.strip())
    subject = parts.get("COMMIT SUBJECT", "").splitlines()[0:1]
    subject = subject[0].strip().strip("`*").strip() if subject else ""
    if not subject:
        return None
    title = (parts.get("PR TITLE", "").splitlines() or [""])[0].strip().strip("`*").strip()
    return Draft(
        subject=subject[:100],
        body=parts.get("COMMIT BODY", ""),
        pr_title=(title or subject)[:200],
        pr_body=parts.get("PR BODY", ""),
    )


def fallback_draft(state) -> Draft:
    """A message made from the task and the fixed findings, when the builder gave none."""
    first = next((line.strip() for line in (state.task or "").splitlines() if line.strip()), "")
    first = re.sub(r"^/(loop|audit)\b\s*", "", first).strip().strip('"').strip()
    subject = first[:1].upper() + first[1:] if first else "Changes from the review loop"
    if len(subject) > 72:
        subject = subject[:72].rsplit(" ", 1)[0].rstrip(",.;:")
    fixed = [f for f in state.ledger.values() if f.status == "fixed"]
    body = "\n".join(f"- {f.title}" for f in fixed[:12])
    count = len(getattr(state, "approved", {}))
    summary = f"Reviewed changes to {count} file{'s' if count != 1 else ''}."
    return Draft(
        subject=subject.rstrip("."),
        body=("Fixed in review:\n" + body) if body else "",
        pr_title="Changes from the review loop",
        pr_body=summary,
        by_builder=False,
    )


def review_section(state, names: dict[str, str], checks: str, *, summary_only: bool = False) -> str:
    """The pull request's *Review* section, written by the app from the loop."""
    reviewer = names.get(state.reviewer_id, state.reviewer_id)
    builder = names.get(state.builder_id, state.builder_id)
    rounds = f"{state.round} round{'s' if state.round != 1 else ''}"
    if getattr(state, "scoped_approval", False):
        outcome = (
            f"Built by {builder}. Only the selected scope passed after {rounds}. "
            f"{reviewer} still requested changes for declined findings {state.rounds[-1].declined_only}."
        )
    else:
        outcome = f"Built by {builder} and approved by {reviewer} after {rounds}."
    lines = [
        "## Review",
        "",
        outcome,
        "",
        "This assessment covers the loop’s changes only. Review any earlier commits separately.",
    ]
    if getattr(state, "verification_plan", None):
        from polyglot_ai.core.review import loop_verification as verification

        score = verification.level(state)
        lines.extend(["", f"Verification level {score} · {verification.LEVELS[score]}"])
        gaps = verification.missing(state)
        if gaps:
            lines.append("Unverified steps · " + ", ".join(gaps))
    if state.waived:
        lines.extend(["", "Accepted by the user without its checks passing."])
    fixed = [f for f in state.ledger.values() if f.status == "fixed"]
    withdrawn = [f for f in state.ledger.values() if f.status == "withdrawn"]
    parked = [f for f in state.ledger.values() if f.status == "parked"]
    if summary_only:
        # Requirements, finding titles and logs can quote the private request.
        unchecked = sum(r.get("status") == "unverified" for r in state.requirements)
        lines.extend(
            [
                "",
                f"Findings: {len(fixed)} fixed, {len(withdrawn)} withdrawn, {len(parked)} parked.",
                f"Unverified requirements: {unchecked}.",
            ]
        )
        if not state.waived:
            lines.extend(
                ["", "Checks passed." if state.checks_ok() else "No passing checks recorded."]
            )
        return "\n".join(lines)
    if fixed:
        lines.append("")
        lines.append("Fixed in review:")
        lines.extend(f"- {f.id} [{f.severity}] {f.title}" for f in fixed)
    if withdrawn:
        lines.append("")
        lines.append("Withdrawn: " + ", ".join(f"{f.id} {f.title}" for f in withdrawn))
    if parked:
        lines.append("")
        lines.append(
            f"Not sent back to the builder: {len(parked)} "
            + ("finding" if len(parked) == 1 else "findings")
            + " ("
            + ", ".join(sorted({f.parked_because for f in parked if f.parked_because}) or ["low"])
            + ")."
        )
    lines.append("")
    lines.append(f"Checks: {checks}")
    unverified = [r["text"] for r in state.requirements if r.get("status") == "unverified"]
    if unverified:
        lines.append("")
        lines.append("Not verified by the review:")
        lines.extend(f"- {text}" for text in unverified)
    return "\n".join(lines)
