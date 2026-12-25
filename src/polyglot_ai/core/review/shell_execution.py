"""Resolve literal launch commands and their stdin behavior without running them."""

from dataclasses import dataclass
from enum import Enum, auto
import posixpath
import re
import shlex


class Input(Enum):
    SCRIPT = auto()
    PYTHON = auto()
    JAVASCRIPT = auto()
    DOCKERFILE = auto()
    CONFIGURATION = auto()
    DATA = auto()
    DISCARD = auto()
    FORWARD = auto()
    FILTER = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class ExecutionContext:
    program: str
    arguments: tuple[str, ...]
    stdin: Input
    target: str | None = None
    command: str | None = None
    input_root: str = "."


# Commands that run the command after them, with the options that take a value.
_WRAPPERS = {
    "env": ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"),
    "sudo": ("-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "-r", "-t"),
    "doas": ("-u", "-C"),
    "nice": ("-n",),
    "timeout": ("-s", "-k", "--signal", "--kill-after"),
    "if": (),
    "elif": (),
    "while": (),
    "until": (),
    "time": ("-o", "-f"),
    "exec": ("-a",),
    "command": (),
    "nohup": (),
    "then": (),
    "do": (),
    "else": (),
    "!": (),
}


def _unwrapped(words):
    """Remove control words, assignments and wrappers, retaining program arguments."""
    i = 0
    while i < len(words):
        word = words[i]
        name = posixpath.basename(word)
        if re.match(r"^[A-Za-z_]\w*=", word):
            i += 1
            continue
        if name not in _WRAPPERS:
            return words[i:]
        i += 1
        while i < len(words) and words[i].startswith("-"):
            flag = words[i]
            i += 1
            if flag == "--":
                break
            if name == "env" and flag in ("-S", "--split-string"):
                return []
            if flag in _WRAPPERS[name]:
                i += 1
        if name == "timeout":
            # Duration is mandatory and comes after the timeout options.
            i += 1
    return []


_SHELLS = ("sh", "bash", "dash", "ash", "zsh", "ksh")


_CONTAINER = {"docker", "docker-compose", "podman", "nerdctl"}
_CLUSTER = {"kubectl", "oc"}
_ENGINE_VALUES = set(
    "-H --host --context --config --log-level --connection --url --namespace --address --root".split()
)
_COMPOSE_VALUES = set(
    "-f --file -p --project-name --project-directory --env-file --profile --parallel --progress --ansi".split()
)
_RUN_VALUES = set(
    "-e --env --env-file -u --user -w --workdir --index --name --entrypoint --detach-keys "
    "-v --volume --mount -p --publish --network --net -h --hostname --platform --pull "
    "-l --label --env-from-file --device --cap-add --cap-drop --security-opt --userns "
    "--group-add --add-host --restart --runtime --gpus --cpus --memory -m --network-alias "
    "--cidfile --pid --ipc --dns --tmpfs --ulimit -a --attach".split()
)
_CLUSTER_VALUES = set(
    "-n --namespace -c --container --context --kubeconfig --cluster --user --server --as --as-group --token --request-timeout --pod-running-timeout -f --filename".split()
)
_SWITCHES = set(
    "--rm --build --no-build --no-deps --service-ports --remove-orphans --quiet-pull --privileged --no-TTY --no-tty --tty --read-only --init --quiet --no-color --no-interpolate --compatibility --tls --tlsverify --insecure-skip-tls-verify --disable-content-trust --skip-layers --all -q -t -T".split()
)


class _Unresolved(Exception):
    pass


class _ConsumesInput(Exception):
    """The launcher consumes stdin instead of forwarding it to a child."""

    def __init__(self, mode=Input.DATA, root="."):
        self.mode = mode
        self.root = root


def _stdin_file(args, short, long):
    """Recognize -f -, -f-, --file=- and equivalents before the option boundary."""
    for i, arg in enumerate(args):
        if arg == "--":
            break
        if arg in (short + "-", short + "=-", long + "=-"):
            return True
        if arg in (short, long) and args[i + 1 : i + 2] == ["-"]:
            return True
    return False


# Subcommands that hand stdin to a process in the container, which may be a shell.
_ATTACHING = {"exec", "run", "attach", "start", "debug", "rsh"}


def _subcommand(args, runs):
    """Require a subcommand that launches a program, or say why there is none."""
    if not args or args[0].startswith("-"):
        raise _Unresolved
    if args[0] in runs:
        return
    if args[0] in _ATTACHING or not re.fullmatch(r"[a-z][a-z0-9-]*", args[0]):
        raise _Unresolved
    # kubectl apply -f -, docker build -f -, docker login --password-stdin.
    raise _ConsumesInput


@dataclass
class _Options:
    interactive: bool = False
    detached: bool = False
    entrypoint: str | None = None
    project_directory: str = "."
    attached: bool = False
    attach_stdin: bool = False

    def consume(self, args, values):
        """Consume only options before the next positional boundary."""
        i = 0
        while i < len(args) and args[i].startswith("-") and args[i] != "-":
            item = args[i]
            i += 1
            if item == "--":
                break
            flag, eq, value = item.partition("=")
            if flag in values:
                if not eq:
                    if i == len(args):
                        raise _Unresolved
                    value = args[i]
                    i += 1
                if flag == "--entrypoint":
                    self.entrypoint = value
                elif flag == "--project-directory":
                    self.project_directory = value
                elif flag in ("-a", "--attach"):
                    self.attached = True
                    self.attach_stdin |= value == "stdin"
            elif flag in ("-i", "--interactive", "--stdin", "-d", "--detach"):
                if eq and value.lower() not in ("true", "false", "0", "1"):
                    raise _Unresolved
                enabled = not eq or value.lower() in ("true", "1")
                if flag in ("-d", "--detach"):
                    self.detached = enabled
                else:
                    self.interactive = enabled
            elif re.fullmatch(r"-[itTdq]+", item):
                self.interactive |= "i" in item
                self.detached |= "d" in item
            elif flag in _SWITCHES:
                continue
            elif not item.startswith("--") and item[:2] in values and len(item) > 2:
                if item[:2] == "-a":
                    self.attached = True
                    self.attach_stdin |= item[2:] == "stdin"
            else:
                raise _Unresolved
        return args[i:]


def _build_root(args):
    """Find the single build context without confusing a flag value for it."""
    values = {
        "-f",
        "--file",
        "-t",
        "--tag",
        "--target",
        "--build-arg",
        "--build-context",
        "--platform",
        "--progress",
        "--output",
        "-o",
        "--secret",
        "--ssh",
        "--builder",
        "--network",
        "--cache-from",
        "--cache-to",
        "--label",
        "--iidfile",
    }
    switches = {"--no-cache", "--pull", "--load", "--push", "--rm", "--quiet", "-q", "--compress"}
    positional = []
    tokens = iter(args)
    for token in tokens:
        flag, eq, _ = token.partition("=")
        if token == "--":
            positional.extend(tokens)
            break
        if flag in values:
            if not eq and next(tokens, None) is None:
                raise _Unresolved
        elif flag in switches or token.startswith(("-f", "-t", "-o")):
            continue
        elif token.startswith("-"):
            raise _Unresolved
        else:
            positional.append(token)
    if len(positional) != 1:
        raise _Unresolved
    root = positional[0]
    if "://" in root or root.startswith(("/", "git@", "~")) or "$" in root:
        raise _Unresolved
    return root


def _container(name, args):
    compose = name == "docker-compose"
    opts = _Options()
    if not compose:
        args = opts.consume(args, _ENGINE_VALUES)
        if args[:1] == ["compose"]:
            compose = True
            args = args[1:]
        elif args[:1] == ["container"]:
            args = args[1:]
    if compose:
        before = args
        args = opts.consume(args, _COMPOSE_VALUES)
        if _stdin_file(before[: len(before) - len(args)], "-f", "--file"):
            raise _ConsumesInput(Input.CONFIGURATION, opts.project_directory)
    elif args[:1] == ["build"] or args[:2] in (["buildx", "build"], ["image", "build"]):
        if _stdin_file(args, "-f", "--file"):
            start = 1 if args[0] == "build" else 2
            raise _ConsumesInput(Input.DOCKERFILE, _build_root(args[start:]))
    elif args[:2] == ["stack", "deploy"] and _stdin_file(args, "-c", "--compose-file"):
        raise _ConsumesInput(Input.CONFIGURATION)
    _subcommand(args, ("exec", "run"))
    opts.interactive = compose
    rest = opts.consume(args[1:], _RUN_VALUES)
    if not rest:
        raise _Unresolved
    target, *command = rest
    if opts.entrypoint:
        command.insert(0, opts.entrypoint)
    forwarded = opts.interactive and not opts.detached and (not opts.attached or opts.attach_stdin)
    return target, command, forwarded


def _cluster(args):
    opts = _Options()
    args = opts.consume(args, _CLUSTER_VALUES)
    if args[:1] in (["apply"], ["create"], ["replace"]) and _stdin_file(args, "-f", "--filename"):
        raise _ConsumesInput(Input.CONFIGURATION)
    _subcommand(args, ("exec",))
    rest = opts.consume(args[1:], _CLUSTER_VALUES)
    if not rest:
        raise _Unresolved
    target = rest[0]
    command = opts.consume(rest[1:], _CLUSTER_VALUES)
    return target, command, opts.interactive


def _su(args):
    target = None
    shell = "sh"
    command = None
    i = 0
    while i < len(args):
        flag, eq, value = args[i].partition("=")
        i += 1
        if flag in (
            "-c",
            "--command",
            "--session-command",
            "-s",
            "--shell",
            "-g",
            "--group",
            "-G",
            "--supp-group",
        ):
            if not eq:
                if i == len(args):
                    raise _Unresolved
                value = args[i]
                i += 1
            if flag in ("-s", "--shell"):
                shell = value
            elif flag in ("-c", "--command", "--session-command"):
                command = value
        elif flag in ("-", "-l", "--login", "-m", "-p", "--preserve-environment", "--"):
            continue
        elif flag.startswith("-"):
            raise _Unresolved
        elif target is None:
            target = flag
        else:
            i -= 1
            break
    if command is not None:
        return target, [shell, "-c", command, *args[i:]], True
    return target, [shell, *args[i:]], True


def _launch(name, args):
    if name in _CONTAINER:
        return _container(name, args)
    if name in _CLUSTER:
        return _cluster(args)
    if name == "su":
        return _su(args)
    if name == "chroot":
        rest = _Options().consume(args, {"--userspec", "--groups"})
        if not rest:
            raise _Unresolved
        return rest[0], rest[1:] or ["sh"], True
    # BusyBox dispatches its first argument directly as the applet.
    return None, args, True


def _nested(command, depth):
    """Only follow a single literal command. Complex input routing stays unresolved."""
    # shlex flattens newlines into whitespace. Never mistake a second command
    # for an argument to the first when deciding who consumes the heredoc.
    if "\n" in command.strip() or "\r" in command.strip():
        raise _Unresolved
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        raise _Unresolved from None
    words = []
    target = False
    redirected = False
    for word in tokens:
        if word.startswith("#"):
            break
        if target:
            target = False
        elif word in (">", ">>", ">&", "&>"):
            fd = words.pop() if words and words[-1].isdigit() else None
            redirected |= fd in (None, "1")
            target = True
        elif word and not word.strip(";&|()<>"):
            raise _Unresolved
        else:
            words.append(word)
    if target:
        raise _Unresolved
    child = resolve_execution(words, depth + 1)
    mode = child.stdin
    if redirected and mode in (Input.FORWARD, Input.FILTER):
        return Input.DISCARD, "."
    return mode, child.input_root


def _shell_input(args):
    option = False
    stdin = False
    for index, flag in enumerate(args):
        if option:
            option = False
            continue
        if flag in ("--rcfile", "--init-file"):
            option = True
            continue
        if flag == "--":
            return (Input.SCRIPT if stdin or index + 1 == len(args) else Input.DISCARD), None
        if not flag.startswith(("-", "+")):
            return (Input.SCRIPT if stdin else Input.DISCARD), None
        if flag.startswith("--"):
            continue
        if "c" in flag[1:] and flag.startswith("-"):
            if index + 1 == len(args):
                raise _Unresolved
            return Input.UNKNOWN, args[index + 1]
        stdin |= "s" in flag[1:] and flag.startswith("-")
        option = "o" in flag[1:] or "O" in flag[1:]
    return Input.SCRIPT, None


def _interpreter_input(name, args):
    """Distinguish scripts read from stdin from inline code and script filenames."""
    python = bool(re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", name))
    if not python and name not in ("node", "nodejs", "ruby", "php", "perl", "lua"):
        return None
    for arg in args:
        if arg == "-":
            break
        if not arg.startswith("-") or arg in ("-c", "-m", "-e", "--eval", "-r", "-p", "--print"):
            return Input.DATA
        if arg not in ("-u", "-B", "-I", "-O", "-OO", "-S", "-s", "-E", "--"):
            return Input.UNKNOWN
    if python:
        return Input.PYTHON
    if name in ("node", "nodejs"):
        return Input.JAVASCRIPT
    return Input.UNKNOWN


def resolve_execution(words, depth=0):
    """Resolve one pipeline stage, retaining the launch target separately from argv."""
    argv = _unwrapped(list(words))
    name = posixpath.basename(argv[0].replace("\\", "/")) if argv else ""
    args = argv[1:]
    context = ExecutionContext(name, tuple(args), Input.UNKNOWN)
    if depth > 12 or not name or "$" in name or "__substitution__" in name:
        return context
    try:
        if name in _CONTAINER or name in _CLUSTER or name in ("chroot", "su", "busybox"):
            target, command, forwarded = _launch(name, args)
            child = resolve_execution(command, depth + 1)
            return ExecutionContext(
                child.program,
                child.arguments,
                child.stdin if forwarded else Input.DISCARD,
                target or child.target,
                child.command,
                child.input_root,
            )
        shell = name.lower().removesuffix(".exe")
        if shell in _SHELLS or shell in ("cmd", "powershell", "pwsh"):
            if shell in _SHELLS:
                mode, command = _shell_input(args)
            else:
                flags = ("/c",) if shell == "cmd" else ("-command", "-c")
                command = next(
                    (args[i + 1] for i, arg in enumerate(args[:-1]) if arg.lower() in flags), None
                )
                mode = Input.UNKNOWN
            root = "."
            if command is not None:
                try:
                    mode, root = _nested(command, depth)
                except _Unresolved:
                    mode = Input.UNKNOWN
            return ExecutionContext(name, tuple(args), mode, command=command, input_root=root)
        elif (interpreter := _interpreter_input(shell, args)) is not None:
            mode = interpreter
        elif name in ("eval", "source", "."):
            mode = Input.UNKNOWN
        elif name in ("wc", "true", "false", "echo", "printf"):
            mode = Input.DISCARD
        elif name in ("cat", "tee"):
            mode = Input.FORWARD
        elif name != "ssh" and any(posixpath.basename(arg) in _SHELLS for arg in args):
            mode = Input.UNKNOWN
        else:
            mode = Input.FILTER
    except _ConsumesInput as consumed:
        return ExecutionContext(name, tuple(args), consumed.mode, input_root=consumed.root)
    except _Unresolved:
        return context
    return ExecutionContext(name, tuple(args), mode)
