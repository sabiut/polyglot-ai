"""Read npm's script and verification settings without running it or saving config values."""

from dataclasses import dataclass
from fnmatch import fnmatchcase
import json
import os
import posixpath
from pathlib import Path, PureWindowsPath
import re
import shutil


RUN_ALIASES = ("run", "run-script", "rum", "urn")
TEST_ALIASES = ("test", "t", "tst")
_SCRIPT_COMMANDS = {*RUN_ALIASES, *TEST_ALIASES, "start", "stop", "restart"}
_BOOLEAN = {"if-present", "usage", "workspaces", "include-workspace-root"}
_PATHS = {"prefix", "userconfig", "globalconfig"}
_VALUES = _PATHS | {"workspace"}
UNKNOWN_SELECTION = "unknown settings"
# The program npm hands each script to. Anything but a real shell can exit
# zero without running the script, and npm still prints its launch message.
_SHELL = "script-shell"
_KEYS = _BOOLEAN | _VALUES | {_SHELL}
_SHELLS = frozenset(
    {"sh", "bash", "dash", "zsh", "ksh", "cmd", "pwsh", "powershell"}
    | {"sh.exe", "bash.exe", "cmd.exe", "pwsh.exe", "powershell.exe"}
)
# Reporting switches change what npm prints, never which script runs.
_REPORTING = frozenset({"--silent", "-s", "--quiet", "-q", "--verbose", "-d", "-dd", "-ddd"})
# Unambiguous npm 10 abbreviations used by verification-relevant switches.
_ABBREVIATIONS = {
    name[:length]: name
    for name, minimum in (
        ("if-present", 2),
        ("usage", 3),
        ("userconfig", 5),
        ("globalconfig", 7),
        ("prefix", 5),
        (_SHELL, 3),
    )
    for length in range(minimum, len(name))
}


@dataclass(frozen=True)
class Invocation:
    words: tuple[str, ...]
    options: dict
    selectors: tuple[str, ...]
    uncertain: bool = False

    @property
    def script(self):
        return bool(self.words and self.words[0] in _SCRIPT_COMMANDS)


@dataclass(frozen=True)
class Settings:
    optional: bool = False
    usage: bool = False
    # Only selectors inherited from configuration. CLI selectors are already
    # part of the canonical script arguments. Never persist these raw values.
    selection: tuple[str, ...] = ()
    require_result: bool = False
    # Scripts are handed to a program that is not a known shell, so neither
    # the exit code nor npm's launch message shows that the script ran.
    unproven_shell: bool = False
    # pnpm 11 prints only the command. Bind it to the selected script
    # before dispatch, without retaining the manifest or shell text.
    launch_digest: str = ""
    multiple_packages: bool = False

    @property
    def needs_proof(self):
        return self.optional or self.usage or self.require_result or self.unproven_shell


def trusted_shell(value, folder=None):
    """Trust standard shell locations, including system aliases such as sh -> dash."""
    if not isinstance(value, str) or not value:
        return False
    if value.casefold() in _SHELLS:
        # npm prepends package bin folders to PATH. A project-local program
        # must not inherit the trust of the host's shell of the same name.
        if folder is not None:
            for parent in (folder, *folder.parents):
                local = parent / "node_modules" / ".bin" / value
                if local.exists() or (os.name == "nt" and local.with_suffix(".exe").exists()):
                    return False
        value = shutil.which(value)
        if not value:
            return False
    if ".." in value.replace("\\", "/").split("/"):
        return False
    if PureWindowsPath(value).is_absolute():
        path = PureWindowsPath(value)
        if os.name == "nt":
            path = PureWindowsPath(Path(value).resolve())
        return path.name.lower() in _SHELLS and path.parent in {
            PureWindowsPath(r"C:\Windows\System32"),
            PureWindowsPath(r"C:\Windows\System32\WindowsPowerShell\v1.0"),
            PureWindowsPath(r"C:\Program Files\PowerShell\7"),
            PureWindowsPath(r"C:\Program Files\Git\bin"),
            PureWindowsPath(r"C:\Program Files\Git\usr\bin"),
        }
    path = Path(value)
    if not path.is_absolute() or path.name not in _SHELLS:
        return False
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    return resolved.parent in (Path("/bin"), Path("/usr/bin")) and resolved.name in _SHELLS


def parse(owned):
    """Consume npm options on either side of the script, never after '--'."""
    options, words, selectors = {}, [], []
    uncertain = False
    at = 0
    while at < len(owned):
        word = owned[at]
        at += 1
        flag, sep, value = word.partition("=")
        if flag in _REPORTING and not sep:
            continue
        if flag == "--loglevel":
            # The level is npm's own word, given here or as the next one.
            if not sep:
                if at == len(owned):
                    uncertain = True
                at += 1
            continue
        flag = {"-C": "--prefix", "-w": "--workspace", "-ws": "--workspaces"}.get(flag, flag)
        negative = flag.startswith("--no-")
        key = flag[5:] if negative else flag[2:] if flag.startswith("--") else ""
        # npm accepts unambiguous long-option abbreviations.
        key = _ABBREVIATIONS.get(key, key)
        if key in _BOOLEAN:
            if not sep and at < len(owned) and owned[at] in ("true", "false"):
                value = owned[at]
                at += 1
            # Only literal false negates a CLI switch, even for =0 or =null.
            options[key] = negative == (value == "false")
            if key in ("workspaces", "include-workspace-root"):
                selectors.append(f"--{key}={str(options[key]).lower()}")
        elif key == _SHELL:
            if negative:
                value = ""
            elif not sep and at < len(owned) and not owned[at].startswith("-"):
                value = owned[at]
                at += 1
            # The last one given decides, and it is never a script argument.
            options[key] = value
        elif not negative and key in _VALUES:
            if not sep and at < len(owned) and not owned[at].startswith("-"):
                value = owned[at]
                at += 1
            if not value or value.startswith("-") or (key != "workspace" and key in options):
                uncertain = True
            if key == "workspace":
                options.setdefault(key, []).append(value)
            else:
                options[key] = value
            selectors.append(f"--{key}={value}")
        else:
            # Keep unknown tokens for exact comparisons. Never infer the
            # subcommand from an unknown leading option's possible value.
            words.append(word)
    # A command that names an unknown program is not read as a check.
    shell = options.get(_SHELL)
    uncertain = uncertain or (bool(shell) and not trusted_shell(shell))
    return Invocation(tuple(words), options, tuple(selectors), uncertain)


_INSTALL_SWITCHES = frozenset(
    {
        "offline",
        "prefer-offline",
        "prefer-online",
        "audit",
        "fund",
        "progress",
        "ignore-scripts",
        "foreground-scripts",
        "legacy-peer-deps",
        "strict-peer-deps",
        "package-lock",
        "install-links",
        "force",
        "optional",
        "production",
    }
)


def is_install(invocation):
    """Recognize project installs, never a package argument, dry run or help request.

    Flags are consumed only for classification. Each installer still has its
    own exact fingerprint and must be explicitly selected before execution.
    """
    if invocation.uncertain or invocation.options.get("usage"):
        return False
    args = iter(invocation.words)
    command = None
    for word in args:
        name, sep, value = word.partition("=")
        if name.startswith("--"):
            flag = name[2:].removeprefix("no-")
            if flag in _INSTALL_SWITCHES and (not sep or value in {"true", "false"}):
                continue
            if name in {"--omit", "--include", "--cache", "--install-strategy"}:
                value = value if sep else next(args, "")
                if value and not value.startswith("-"):
                    continue
        if command or word not in {"ci", "install", "i", "clean-install"}:
            return False
        command = word
    return bool(command)


def _setting_enabled(value):
    """File and environment booleans have different semantics from switches."""
    value = value.strip()
    if value in ("false", "null", "undefined"):
        return False
    if not value:
        return True
    # npm accepts JavaScript numeric zero. Python's float also accepts
    # underscores and non-ASCII digits, which npm treats as ordinary text.
    if re.fullmatch(r"0[xXbBoO]0+", value):
        return False
    if re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?", value):
        return bool(float(value))
    return True


def _ini_word(raw):
    """npm's ini reader checks whole-word quoting *before* removing comments."""
    value = raw.strip()
    if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
        if value[0] == "'":
            return value[1:-1]
        try:
            return json.loads(value)
        except ValueError:
            return value
    # An escaped comment marker is data, and two backslashes quote each other.
    result = []
    escaped = False
    for char in value:
        if escaped:
            if char not in "\\;#":
                result.append("\\")
            escaped = False
        elif char == "\\":
            escaped = True
            continue
        elif char in ";#":
            break
        result.append(char)
    if escaped:
        result.append("\\")
    return "".join(result).strip()


def _read_settings(path):
    """Retain only verification-relevant keys from the top-level section."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return {}
    if size > 1_000_000 or not path.is_file():
        raise ValueError("Unreadable npm settings")
    settings = {}
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if re.fullmatch(r"\[[^]]*]\s*", line):
            break
        if not line.strip() or line.lstrip().startswith(("#", ";")):
            continue
        key, sep, value = line.partition("=")
        key = _ini_word(key)
        name = key.removesuffix("[]")
        if name not in _KEYS:
            continue
        value = _ini_word(value) if sep else ""
        # An array stays an array even if a later line omits the brackets.
        if key.endswith("[]") or isinstance(settings.get(name), list):
            settings.setdefault(name, [])
            if not isinstance(settings[name], list):
                settings[name] = [settings[name]]
            settings[name].append(value)
        else:
            settings[name] = value
    return settings


def _env_key(name):
    key = name.casefold()
    return (
        key.removeprefix("npm_config_").replace("_", "-") if key.startswith("npm_config_") else ""
    )


_VARIABLE = re.compile(r"(?<!\\)(\\*)\$\{([^$}{]+)\}")


class Environment:
    """Expand npm references in the effective launcher environment, never a shell."""

    def __init__(self):
        self.values = {
            k: v for name, v in os.environ.items() if v and (k := _env_key(name)) in _KEYS
        }
        self.overrides = set()
        self._inherit = True
        self._bindings = {}

    def expand(self, value):
        # npm substitutes once. An odd number of backslashes quotes a
        # reference. Unknown variables remain literal.
        remaining = 1_000_000

        def replace(match):
            nonlocal remaining
            slashes, name = match.groups()
            literal = match[0][len(slashes) :]
            replacement = literal
            if len(slashes) % 2 == 0:
                raw = self._bindings.get(name, os.environ.get(name) if self._inherit else None)
                if raw is not None:
                    replacement = raw
            remaining -= len(replacement)
            if remaining < 0:
                raise ValueError("Oversized npm setting")
            return slashes[: len(slashes) // 2] + replacement

        return _VARIABLE.sub(replace, value)

    def bind(self, name, value):
        if name is None:
            self.values.clear()
            self.overrides.clear()
            self._inherit = False
            self._bindings.clear()
            return
        self._bindings[name] = value
        if (key := _env_key(name)) in _KEYS:
            self.overrides.add(key)
            if value:
                self.values[key] = value
            else:
                self.values.pop(key, None)


def _workspace_match(parts, pattern):
    """Match a root-relative path, without enumerating the filesystem."""
    if not isinstance(pattern, str) or any(c in pattern for c in "{}()\\"):
        raise ValueError("Uncertain workspace pattern")
    # Each position is the number of path components matched so far.
    positions = {0}
    for segment in pattern.strip("/").split("/"):
        if segment in ("", "."):
            continue
        if segment == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {
                pos + 1
                for pos in positions
                if pos < len(parts) and fnmatchcase(parts[pos], segment)
            }
        if not positions:
            return False
    return len(parts) in positions


def read_manifest(manifest):
    if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > 1_000_000:
        raise ValueError("Unreadable workspace manifest")
    data = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Invalid package manifest")
    return data


def workspace_patterns(data, *, manager="npm"):
    patterns = data.get("workspaces", [])
    if isinstance(patterns, dict):
        patterns = patterns.get("packages")
    if not isinstance(patterns, list) or len(patterns) > 1024:
        raise ValueError("Uncertain workspace declaration")
    expanded = []
    exclusions = []
    for pattern in patterns:
        if not isinstance(pattern, str) or len(pattern) > 1024:
            raise ValueError("Invalid workspace pattern")
        if manager == "npm" and pattern.startswith("!"):
            exclusions.extend(_brace_alternatives(pattern))
        else:
            # npm collects exclusions separately. A later declaration cancels
            # an exclusion only when that declaration itself matches it, before
            # brace expansion. A broad include does not undo a specific exclusion.
            if exclusions:
                parts = tuple(pattern.strip("/").split("/"))
                exclusions = [p for p in exclusions if not _workspace_match(parts, p[1:])]
            expanded.extend(_brace_alternatives(pattern))
        if len(expanded) + len(exclusions) > 1024:
            raise ValueError("Uncertain workspace declaration")
    return expanded + exclusions


_BRACES = re.compile(r"\{([^{}]*)\}")


def _brace_alternatives(pattern):
    """Spell out ``apps/{api,web}`` in order. Other brace forms stay unreadable."""
    results = [pattern]
    while any(_BRACES.search(item) for item in results):
        spelled = []
        for item in results:
            group = _BRACES.search(item)
            if not group:
                spelled.append(item)
                continue
            choices = group[1].split(",")
            # A range such as {1..3} or a single choice is not a plain list.
            if len(choices) < 2 or ".." in group[1] or "\\" in item:
                return [pattern]
            spelled.extend(
                item[: group.start()] + choice + item[group.end() :] for choice in choices
            )
        results = spelled
        if len(results) > 1024:
            raise ValueError("Uncertain workspace declaration")
    return results


def _workspace_member(patterns, relative):
    member = False
    for pattern in patterns:
        if _workspace_match(relative.parts, pattern.lstrip("!")):
            member = not pattern.startswith("!")
    return member


def _candidates(folder, head):
    if not any(c in head for c in "*?["):
        yield folder / head
    else:
        with os.scandir(folder) as entries:
            for entry in entries:
                yield Path(entry.path)


def workspace_packages(project, patterns):
    """Resolve declared packages only when launch evidence needs their files.

    Bound both traversal and manifest reads. Never follow a workspace link
    or let a partial search establish a unique match.
    """
    remaining = 4096
    byte_limit = 8_000_000
    seen = set()
    for pattern in patterns:
        if pattern.startswith("!"):
            continue
        parts = tuple(p for p in pattern.split("/") if p not in ("", "."))
        if ".." in parts or any(c in pattern for c in "{}()\\:") or len(parts) > 32:
            raise ValueError("Unsupported workspace pattern")
        pending = [(project, parts)]
        while pending:
            folder, tail = pending.pop()
            if (folder, tail) in seen:
                continue
            seen.add((folder, tail))
            if not tail:
                manifest = folder / "package.json"
                if (
                    folder != project
                    and manifest.is_file()
                    and _workspace_member(patterns, folder.relative_to(project))
                ):
                    byte_limit -= manifest.stat().st_size
                    if byte_limit < 0:
                        raise ValueError("Workspace manifests exceed limit")
                    yield folder, read_manifest(manifest)
                continue
            head, rest = tail[0], tail[1:]
            if head == "**":
                pending.append((folder, rest))
            for child in _candidates(folder, head):
                remaining -= 1
                if remaining < 0:
                    raise ValueError("Workspace search exceeds limit")
                if child.name in {".git", "node_modules"} or not fnmatchcase(child.name, head):
                    continue
                if child.is_symlink():
                    raise ValueError("Uncertain workspace link")
                if child.is_dir():
                    pending.append((child, tail if head == "**" else rest))


def workspace_owner(package, candidates):
    """Resolve membership from ancestor declarations, nearest first."""
    for parent, patterns in candidates:
        if _workspace_member(patterns, package.relative_to(parent)):
            return parent
    return None


def _package_folder(folder, root, prefix, standalone):
    """Return the settings owner and the package where npm launches the script."""
    folder = Path(folder).resolve()
    root = Path(root).resolve() if root else folder
    if prefix is not None:
        folder = (folder / prefix).resolve()
    if not folder.is_relative_to(root):
        raise ValueError("Package outside the project")
    if prefix is not None:
        return folder, folder

    def ancestors():
        for candidate in (folder, *folder.parents):
            yield candidate
            if candidate == root:
                break

    candidates = ancestors()
    for package in candidates:
        if (package / "package.json").is_file() or (package / "node_modules").is_dir():
            if standalone:
                return package, package
            owner = workspace_owner(
                package,
                (
                    (parent, workspace_patterns(read_manifest(parent / "package.json")))
                    for parent in candidates
                    if (parent / "package.json").is_file()
                ),
            )
            return owner or package, package
    return folder, folder


def _npm_global_files():
    for name in ("npm", "node"):
        for folder_name in os.environ.get("PATH", "").split(os.pathsep):
            program = Path(folder_name) / name
            if folder_name and program.is_file():
                yield program.resolve().parent.parent / "etc" / "npmrc"
                break
    yield Path("/etc/npmrc")


def _custom_path(value, folder, root):
    # A command or repository cannot select arbitrary files from the host.
    if not value or not folder or not root or value.startswith(("~/", "~\\")):
        raise ValueError("Unknown configuration path")
    path = (folder / value).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Configuration outside the project")
    return path


def _load_settings(invocation, folder, root, environment, values):
    """npm loads project, user and global files in order, once each.

    A higher-priority source can redirect a subsequent file. Only paths
    from the inherited environment or machine defaults may leave the project.
    """

    def merge(source):
        for name, raw in source.items():
            if name in values:
                continue
            if isinstance(raw, list):
                if name in _BOOLEAN:
                    values[name] = True
                elif name == "workspace":
                    values[name] = [environment.expand(item) for item in raw]
                elif name == _SHELL:
                    values[name] = "unknown"
                else:
                    raise ValueError("Ambiguous npm configuration path")
            else:
                value = environment.expand(raw)
                values[name] = _setting_enabled(value) if name in _BOOLEAN else value

    options = invocation.options
    merge(environment.values)
    prefix = options.get("prefix")
    project = package = None
    if folder is not None:
        project, package = _package_folder(folder, root, prefix, options.get("workspaces") is False)
        config = (project / ".npmrc").resolve()
        if not config.is_relative_to(root or folder):
            raise ValueError("Configuration outside the project")
        merge(_read_settings(config))
    elif prefix is not None:
        raise ValueError("Unknown package directory")

    for key in ("userconfig", "globalconfig"):
        value = values.get(key)
        if value is not None:
            if (
                key in environment.values
                and key not in options
                and key not in environment.overrides
            ):
                path = (folder or Path.cwd()) / Path(value).expanduser()
            else:
                path = _custom_path(value, folder, root)
            merge(_read_settings(path))
        elif key == "userconfig":
            merge(_read_settings(Path.home() / ".npmrc"))
        elif prefix is not None:
            merge(_read_settings(_custom_path(str(Path(prefix) / "etc/npmrc"), folder, root)))
        else:
            for path in _npm_global_files():
                merge(_read_settings(path))
    return project, package


def _workspace_launch(shell, project, package, values):
    """Return shell trust and multiplicity for the same set of script packages."""
    trusted = not shell or trusted_shell(shell, package)
    selected = values.get("workspace")
    if values.get("workspaces") is False or (not selected and not values.get("workspaces")):
        return trusted, False
    names = set(selected if isinstance(selected, list) else [selected]) if selected else set()
    include_root = bool(values.get("include-workspace-root"))
    possibly_many = not names or include_root or len(names) > 1
    # Absolute shell paths do not depend on a package's bin directory.
    check_bins = isinstance(shell, str) and shell.casefold() in _SHELLS
    if project is None:
        return trusted and not check_bins, possibly_many
    # npm reads a selector as a package name or as a folder, so "apps//"
    # and "./apps/" are the folder "apps". Compare one spelling of each.
    folders = {}
    for name in names:
        if isinstance(name, str) and name and not name.startswith(("/", "~")):
            folders.setdefault(posixpath.normpath(name.replace("\\", "/")), set()).add(name)
    found = set()
    packages = set()
    patterns = None
    manifest = project / "package.json"
    # With no manifest there are no workspaces for a selector to reach.
    declared = manifest.is_symlink() or manifest.exists()
    try:
        patterns = workspace_patterns(read_manifest(manifest))
        for path, manifest in workspace_packages(project, patterns):
            # A single -w apps selects every declared package below apps.
            # Match path segments, never string prefixes such as apps-old.
            relative = path.relative_to(project)
            matches = names.intersection((manifest.get("name"),))
            for parent in (relative, *relative.parents):
                matches.update(folders.get(parent.as_posix(), ()))
            if not names or matches:
                packages.add(path)
                found.update(matches)
    except (OSError, RuntimeError, ValueError, TypeError):
        # An unreadable declaration can hide additional script targets. Even
        # a trusted absolute shell cannot prove which of them actually ran.
        # A missing manifest is different: there is no workspace to select.
        if declared or packages:
            return False, True
        return trusted and not check_bins, possibly_many
    if include_root:
        packages.add(project)
    if check_bins:
        trusted = (
            trusted
            and bool(patterns)
            and found == names
            and all(trusted_shell(shell, path) for path in packages)
        )
    # Every declared package was listed, so a selector that matched none of
    # them makes npm fail. It cannot hide a second package.
    return trusted, len(packages) > 1 or (found != names and possibly_many)


def resolve(owned, *, folder=None, root=None, environment=None):
    """Resolve skip, help and workspace decisions from one view of the launch."""
    invocation = parse(owned)
    options = invocation.options
    values = dict(options)
    uncertain = invocation.uncertain
    incomplete_settings = False
    project = package = None
    try:
        project, package = _load_settings(
            invocation, folder, root, environment or Environment(), values
        )
    except (OSError, RuntimeError, ValueError):
        uncertain = True
        incomplete_settings = True

    if not invocation.script:
        ambiguous = bool(
            invocation.words
            and invocation.words[0].startswith("-")
            and _SCRIPT_COMMANDS.intersection(invocation.words)
        )
        return Settings(optional=ambiguous, usage=values.get("usage", False))
    # An empty value is npm's own default shell. Unreadable settings may hide one.
    shell = values.get(_SHELL)
    if not shell and package is not None and os.name == "posix":
        # npm 10 launches the bare name "sh", so package-local bins also
        # affect an empty or omitted script-shell setting.
        shell = "sh"
    # Missing knowledge of the program that executed a script is independent
    # of whether npm may skip it. --if-present=false only answers the latter.
    trusted, multiple = _workspace_launch(shell, project, package, values)
    unproven = not trusted or (
        incomplete_settings
        and (_SHELL not in values or (isinstance(shell, str) and shell.casefold() in _SHELLS))
    )
    selection = []
    if (
        "workspace" in values
        and "workspace" not in options
        and options.get("workspaces") is not False
    ):
        selected = values["workspace"]
        for item in selected if isinstance(selected, list) else [selected]:
            selection.append("--workspace=" + item)
    for name in ("workspaces", "include-workspace-root"):
        if values.get(name) and name not in options:
            selection.append(f"--{name}=true")
    if uncertain and not invocation.selectors:
        selection.append(UNKNOWN_SELECTION)
    # A workspace selection can skip missing lifecycle scripts. Demand
    # execution evidence regardless of the position of the selector.
    optional = values.get("if-present", False)
    if uncertain or "workspace" in options:
        optional = options.get("if-present", True)
    return Settings(
        optional,
        values.get("usage", False),
        tuple(selection),
        unproven_shell=unproven,
        multiple_packages=multiple,
    )
