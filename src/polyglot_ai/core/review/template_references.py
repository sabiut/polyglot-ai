"""Static setup reference parsers. Emit literal names without resolving or opening paths."""

import json
from pathlib import Path
import posixpath
import re
import shlex

from . import loop_ship as ship
from .shell_execution import Input, resolve_execution

# Spaces are part of a path only inside a quoted literal. A command string
# such as "cp api/.env.example .env" instead matches the bare argument.
_TEMPLATE_PATH = re.compile(
    r"""(?P<join>(?:["'][\w./ -]+["']\)?\s*/\s*)+)?"""
    r"""(?P<quote>["'])(?P<quoted>(?:[\w. -]+/)*\.env\.(?:example|sample|template))(?P=quote)"""
    r"""|(?:^|[\s=`("'])(?P<bare>(?:[\w.-]+/)*\.env\.(?:example|sample|template))(?=$|[^\w.-]|\.(?:\s|$))"""
)


# Only known APIs with a command string in the first position. A name
# beginning with "run" or "exec" is not evidence of shell interpretation.
_COMMAND_CALL = re.compile(
    r"\b(?:subprocess\.(?:run|Popen|call|check_call|check_output|getoutput|getstatusoutput)"
    r"|os\.(?:system|popen)|execSync|exec|shell_exec|system)\s*\(\s*"
    r"""(?P<quote>["'`])(?P<body>(?:\\.|(?!(?P=quote))[^\\])*)(?P=quote)"""
)
_JSON_SUFFIXES = (".json", ".jsonc")


def _comment_ranges(line, file, in_block):
    """Track JS block delimiters even on lines with no template reference."""
    js = file.suffix.lower() in (".js", ".ts", ".mjs", ".cjs", *_JSON_SUFFIXES)
    if not js and re.match(r"\s*(?:#|//|/?\*|<!--|::|[Rr][Ee][Mm]\s)", line):
        return [(0, len(line))], False
    # In a shell, "#" starts a comment only at the start of a word: "$#" and
    # "http://host/page#part" are code. Python comments can follow anything.
    word_comment = file.suffix.lower() == ".py"
    comments = []
    quote = None
    i = 0
    while i < len(line):
        if js and (in_block or (not quote and line.startswith("/*", i))):
            end = line.find("*/", i if in_block else i + 2)
            if end < 0:
                comments.append((i, len(line)))
                return comments, True
            comments.append((i, end + 2))
            i = end + 2
            in_block = False
            continue
        char = line[i]
        if char == "\\":
            i += 2
            continue
        if quote:
            if char == quote:
                quote = None
        elif char in "'\"`":
            quote = char
        elif line.startswith("//" if js else "#", i) and (
            js or word_comment or _word_start(line, i)
        ):
            comments.append((i, len(line)))
            break
        i += 1
    return comments, in_block


def _template_name(match):
    parts = re.findall(r"""["']([\w./ -]+)["']""", match["join"] or "")
    return posixpath.join(*parts, match["quoted"] or match["bare"])


def _word_start(text, i):
    return i == 0 or text[i - 1].isspace() or text[i - 1] in ";|&()<>"


_HEREDOC = re.compile(r"""(?<!<)<<(?!<)(-?)[ \t]*(?:'([^']+)'|"([^"]+)"|\\?([\w.-]+))""")


class AmbiguousShell(ship.ShipError):
    """An unresolved heredoc must never grant a successful inspection."""

    guidance = (
        "Cannot determine how a heredoc is used. "
        "Review its input and pipeline locally, then use an explicit shell or include the validated template and retry."
    )

    def __init__(self):
        super().__init__("Inspection incomplete. " + self.guidance)


def _heredoc_modes(header, pending):
    """Resolve the format and local base directory of each redirected input."""
    # Use distinct placeholders so later redirects can supersede earlier ones.
    # NUL is not a shell command character. Reject it in structured strings
    # rather than accepting user text as one of the internal placeholders.
    marker = "\x00heredoc"
    if any("\x00" in part for part in header):
        return [(Input.UNKNOWN, ".")] * len(pending)
    markers = {}
    modes = [(Input.DATA, ".")] * len(pending)
    for index, (_, _, _, position) in enumerate(pending):
        # An explicit descriptor is adjacent to <<. A separate numeric
        # argument (for instance a timeout duration) is not a descriptor.
        left = position
        while left and header[left - 1].isdigit():
            left -= 1
        if left < position and (
            not left or header[left - 1].isspace() or header[left - 1] in ";|&()"
        ):
            fd = "".join(header[left:position])
            header[left:position] = [" "] * (position - left)
            if fd.strip("0"):
                # An auxiliary descriptor does not replace stdin. Its later
                # use through descriptor duplication is not statically known.
                modes[index] = (Input.UNKNOWN, ".")
                continue
        key = f"{marker}{index}"
        markers[key] = index
        header[position] = f" {key} "
    lexer = shlex.shlex("".join(header), posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return [(Input.UNKNOWN, ".")] * len(pending)
    words = []
    source = None
    transformed = False
    redirected = False
    target = False
    for word in [*tokens, ";"]:
        if word in markers:
            source = markers[word]
            transformed = False
        elif target:
            target = False
        elif word in (">", ">>", ">&", "&>", "&>>", ">|", "<", "<&"):
            fd = words.pop() if words and words[-1].isdigit() else None
            if word.startswith("<") and fd in (None, "0"):
                source = None
            elif ">" in word and fd in (None, "1"):
                redirected = True
            target = True
        elif word and not word.strip(";&|()"):
            pipe = word in ("|", "|&") and not redirected
            if source is not None:
                execution = resolve_execution(words)
                mode = execution.stdin
                if mode in (Input.SCRIPT, Input.CONFIGURATION, Input.DOCKERFILE, Input.UNKNOWN):
                    modes[source] = (Input.UNKNOWN if transformed else mode, execution.input_root)
                    # Configuration is consumed here, but a later interpreter
                    # would read the tool's output, not the original document.
                    if pipe and mode in (Input.CONFIGURATION, Input.DOCKERFILE):
                        transformed = True
                    else:
                        source = None
                elif mode is Input.DISCARD:
                    source = None
                elif mode in (Input.FILTER, Input.DATA):
                    transformed = True
            if not pipe:
                source = None
            words.clear()
            redirected = False
        else:
            words.append(word)
    return modes


class _ShellContext:
    """Track nested command, arithmetic and data contexts without executing them."""

    def __init__(self, comments, heredocs):
        self.comments = comments
        self.heredocs = heredocs
        self.scripts = []
        self.paths = []

    def _body(self, text, i, pending, header, depth):
        modes = _heredoc_modes(header, pending)
        for (delimiter, tabs, quoted, _), (mode, root) in zip(pending, modes, strict=True):
            lines = []
            while i < len(text):
                end = text.find("\n", i)
                if end < 0:
                    end = len(text)
                line = text[i:end].removesuffix("\r")
                i = end + 1
                if tabs:
                    line = line.lstrip("\t")
                if line == delimiter:
                    break
                lines.append(line)
            else:
                raise ship.ShipError("Unterminated shell heredoc during template inspection.")
            body = "\n".join(lines)
            if ".env." not in body:
                continue
            if not quoted:
                # The outer shell expands an unquoted heredoc before the recipient
                # sees it, even inside text the inner shell will treat as quoted.
                body, _ = self.scan(body, depth + 1, data=True)
            if mode is Input.UNKNOWN and ".env." in body:
                raise AmbiguousShell()
            if mode is Input.SCRIPT:
                code, _ = self.scan(body, depth + 1)
                self.scripts.append(code)
            elif mode in (Input.DOCKERFILE, Input.CONFIGURATION):
                comments = self.comments if self.comments is not None else []
                if mode is Input.DOCKERFILE:
                    paths = _dockerfile_paths(Path("Dockerfile"), body, comments)
                else:
                    paths = _structured_paths(Path("stdin.yaml"), body, comments)
                self.paths.extend(posixpath.join(root, name) for name in paths)
        return i

    def scan(self, text, depth, i=0, *, stop="", data=False):
        if depth > 12:
            raise ship.ShipError("Too many nested shell commands to inspect.")
        out = []
        pending = []
        quote = None
        arithmetic = 0
        groups = 0
        start = 0
        while i < len(text):
            char = text[i]
            if char == "\\" and quote != "'":
                if text[i : i + 2] != "\\\n":
                    out.append(text[i : i + 2])
                i += 2
                continue
            if not quote and char == stop and not groups and not arithmetic:
                return "".join(out), i + 1
            if quote != "'" and (
                char == "`" or (text.startswith("$(", i) and not text.startswith("$((", i))
            ):
                # A command substitution has its own quoting and redirections,
                # including inside a double-quoted word or an arithmetic shift.
                command, i = self.scan(
                    text,
                    depth + 1,
                    i + (2 if char == "$" else 1),
                    stop=")" if char == "$" else char,
                )
                self.scripts.append(command)
                out.append("__substitution__")
                continue
            if data:
                out.append(char)
                i += 1
                continue
            if quote:
                if char == quote:
                    quote = None
            elif char in "'\"":
                quote = char
            elif char == "#" and _word_start(text, i):
                end = text.find("\n", i)
                if end < 0:
                    end = len(text)
                if self.comments is not None:
                    self.comments.append(text[i:end])
                i = end
                continue
            elif not arithmetic and text.startswith("((", i):
                arithmetic = 2
                out.append("((")
                i += 2
                continue
            elif arithmetic and char in "()":
                arithmetic += 1 if char == "(" else -1
            elif char == "(":
                groups += 1
            elif char == ")" and groups:
                groups -= 1
            elif char == "<" and not arithmetic and (match := _HEREDOC.match(text, i)):
                if self.heredocs:
                    quoted = bool(match[2] or match[3] or "\\" in match[0])
                    pending.append(
                        (match[2] or match[3] or match[4], bool(match[1]), quoted, len(out) - start)
                    )
                out.append(" ")
                i = match.end()
                continue
            elif char == "\n":
                if pending:
                    header = out[start:]
                    i = self._body(text, i + 1, pending, header, depth)
                    pending.clear()
                else:
                    i += 1
                out.append(";\n")
                start = len(out)
                continue
            out.append(char)
            i += 1
        if pending or stop:
            raise ship.ShipError(
                "Unterminated shell heredoc or substitution during template inspection."
            )
        return "".join(out), i


def _shell_code(text, comments=None, *, heredocs=True, depth=0):
    context = _ShellContext(comments, heredocs)
    code, _ = context.scan(text, depth)
    return ";\n".join([code, *context.scripts]), context.paths


def _command_paths(command: str | list[str], depth=0, *, comments=None, heredocs=True):
    """Inspect literal arguments without running or expanding a shell command."""
    if depth > 12:
        raise ship.ShipError("Too many nested shell commands to inspect.")
    if isinstance(command, str):
        command, paths = _shell_code(command, comments, heredocs=heredocs, depth=depth)
        yield from paths
        # A Windows runner writes api\.env.example, which a POSIX lexer would
        # read as an escaped dot. A backslash between path characters is a separator.
        command = re.sub(r"(?<=[\w.])\\(?=[\w.])", "/", command)
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        # shlex would also end the line at the "#" in "$#" or a URL fragment.
        lexer.commenters = ""
        argv = []
        for token in lexer:
            if token and not token.strip(";&|()"):
                yield from _stage_paths(argv, depth, comments, heredocs)
                argv = []
            else:
                argv.append(token)
    else:
        # An argument array already represents a single command.
        argv = command
    yield from _stage_paths(argv, depth, comments, heredocs)


def _stage_paths(argv, depth, comments, heredocs):
    if not argv:
        return
    execution = resolve_execution(argv, depth)
    if execution.command is not None:
        yield from _command_paths(
            execution.command, depth + 1, comments=comments, heredocs=heredocs
        )
    for token in argv:
        if ".env." in token and token != execution.command:
            if re.match(r"^(?:--?[\w-]+|[A-Za-z_]\w*)=", token):
                token = token.split("=", 1)[1]
                if token == execution.command:
                    continue
            yield token.replace("\\", "/")


def _literal_paths(value, command=False, *, comments=None, heredocs=True):
    if ".env." not in value:
        return
    if command:
        try:
            names = list(_command_paths(value, comments=comments, heredocs=heredocs))
        except ValueError:
            # A heredoc or message with a stray quote cannot be tokenized as a
            # whole. Read each line alone, and a line that still fails as text.
            code, names = _shell_code(value, heredocs=heredocs)
            for line in code.splitlines():
                if ".env." not in line:
                    continue
                try:
                    names.extend(_command_paths(line, heredocs=heredocs))
                except ValueError:
                    names.extend(_template_name(m) for m in _TEMPLATE_PATH.finditer(line))
        yield from names
    else:
        yield value.replace("\\", "/")


def _json_paths(value, *, mode="literal", root=True):
    if isinstance(value, dict):
        for key, item in value.items():
            # Composer scripts are lists of independent command strings.
            # Devcontainer lifecycle arrays contain one already-split argv.
            child = mode
            if root and key == "scripts":
                child = "scripts"
            elif mode != "scripts" and key.lower().endswith("command"):
                child = "command"
            yield from _json_paths(item, mode=child, root=False)
    elif isinstance(value, list):
        if mode == "command" and all(isinstance(arg, str) for arg in value):
            yield from _command_paths(value)
        else:
            for item in value:
                yield from _json_paths(item, mode=mode, root=False)
    elif isinstance(value, str):
        yield from _literal_paths(value, mode != "literal")


def _yaml_paths(document):
    """Inspect nodes without constructing tagged objects or expanding alias graphs."""
    import yaml

    pending = [(document, False)]
    seen = set()
    while pending:
        node, command = pending.pop()
        key = (id(node), command)
        if key in seen:
            continue
        seen.add(key)
        if isinstance(node, yaml.MappingNode):
            for field, child in node.value:
                is_command = isinstance(field, yaml.ScalarNode) and field.value in (
                    "command",
                    "entrypoint",
                    "run",
                    "script",
                    "before_script",
                    "after_script",
                )
                if (
                    is_command
                    and isinstance(child, yaml.SequenceNode)
                    and field.value in ("command", "entrypoint")
                ):
                    if all(isinstance(arg, yaml.ScalarNode) for arg in child.value):
                        yield from _command_paths([arg.value for arg in child.value])
                    else:
                        pending.append((child, False))
                else:
                    pending.append((child, is_command))
        elif isinstance(node, yaml.SequenceNode):
            pending.extend((child, command) for child in node.value)
        elif isinstance(node, yaml.ScalarNode):
            yield from _literal_paths(node.value, command)


def _without_json_comments(text):
    """Strip JSONC trivia only outside strings. Leave syntax checks to json.loads."""
    out = []
    comma = None
    previous = ""
    newline = re.compile(r"[\r\n]")
    i = 0
    while i < len(text):
        if text.startswith("//", i):
            end = newline.search(text, i + 2)
            if not end:
                break
            i = end.start()
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError("Unterminated JSON comment")
            out.append(" ")
            i = end + 2
        elif text[i] == '"':
            end = json.decoder.scanstring(text, i + 1)[1]
            out.append(text[i:end])
            previous = '"'
            comma = None
            i = end
        else:
            char = text[i]
            if char not in " \t\r\n":
                if char in "]}" and comma is not None:
                    out[comma] = " "
                comma = (
                    len(out) if char == "," and previous not in ("", "{", "[", ":", ",") else None
                )
                previous = char
            out.append(char)
            i += 1
    return "".join(out)


def _configuration_paths(file, text):
    import yaml

    try:
        if file.suffix.lower() in _JSON_SUFFIXES:
            try:
                data = json.loads(text)
            except ValueError:
                # tsconfig.json, devcontainer.json and editor settings allow
                # comments and trailing commas. Anything else stays unparsed.
                data = json.loads(_without_json_comments(text))
            yield from _json_paths(data)
        else:
            for doc in yaml.compose_all(text, Loader=yaml.SafeLoader):
                yield from _yaml_paths(doc)
    except (ValueError, RecursionError, yaml.YAMLError):
        # Parser exceptions can contain source text, including credentials.
        raise ship.ShipError("Could not parse configuration for template inspection.") from None


_DOCKER_FLAG = re.compile(r"""--(?:[^\s"']|"[^"]*"|'[^']*')+\s+""")


def _docker_arguments(body):
    """Return instruction flags without re-tokenizing the JSON or shell payload."""
    flags = []
    while match := _DOCKER_FLAG.match(body):
        flags.extend(shlex.split(match[0]))
        body = body[match.end() :]
    return flags, body


def _bind_sources(flags):
    for flag in flags:
        if not flag.startswith("--mount="):
            continue
        options = dict(item.split("=", 1) for item in flag[8:].split(",") if "=" in item)
        if options.get("type", "bind") == "bind" and "from" not in options:
            source = options.get("source") or options.get("src")
            if source:
                yield source


_DOCKER_HEREDOC = re.compile(r"\s*(RUN|COPY|ADD)\s", re.I)


def _docker_block(command, body):
    """Rebuild a RUN command and its heredoc as the shell text it stands for."""
    marker = _HEREDOC.search(command)
    return "\n".join([command, *body, marker[2] or marker[3] or marker[4]])


def _dockerfile_paths(file, text, comments):
    """Parse Docker instructions before choosing shell or exec form."""
    lines = []
    escape = "\\"
    directives = True
    blocks = []
    block = None
    for line in text.splitlines():
        if block is not None:
            # A BuildKit heredoc: its lines are a script or a file, not instructions.
            op, header, delimiter, tabs, body = block
            if (line.lstrip("\t") if tabs else line) == delimiter:
                blocks.append((op, header, body))
                block = None
            else:
                body.append(line)
            continue
        opened = _DOCKER_HEREDOC.match(line)
        if opened and (marker := _HEREDOC.search(line, opened.end(1))):
            block = (
                opened[1].upper(),
                line[opened.end() :],
                marker[2] or marker[3] or marker[4],
                bool(marker[1]),
                [],
            )
            continue
        if directives:
            directive = re.fullmatch(r"\s*#\s*(syntax|escape|check)\s*=\s*(\S+)\s*", line, re.I)
            if not directive:
                directives = False
            elif directive[1].lower() == "escape" and directive[2] in ("\\", "`"):
                escape = directive[2]
        if line.lstrip().startswith("#"):
            comments.append(line)
        elif line.strip():
            lines.append(line)
    if block is not None:
        raise ship.ShipError("Unterminated Dockerfile heredoc during template inspection.")
    for op, header, body in blocks:
        if op != "RUN" or not any(".env." in part for part in (header, *body)):
            # COPY <<EOF /dest writes the text to a file in the image.
            continue
        flags, command = _docker_arguments(header)
        yield from _bind_sources(flags)
        if command.lstrip().startswith("<<"):
            # RUN <<EOF hands the block to the default shell.
            yield from _literal_paths("\n".join(body), True, comments=comments)
        else:
            # RUN bash <<EOF, RUN cat <<EOF > file: the shell reader decides.
            yield from _literal_paths(_docker_block(command, body), True, comments=comments)
    # BuildKit only joins a line when the last escape is itself unescaped.
    token = re.escape(escape)
    continuation = re.compile(rf"(?<!{token}){token}[ \t]*\n")
    for line in continuation.sub("", "\n".join(lines)).splitlines():
        if ".env." not in line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        op, body = parts[0].upper(), parts[1]
        if op in ("COPY", "ADD", "RUN", "CMD", "ENTRYPOINT"):
            flags, body = _docker_arguments(body)
            if op == "RUN":
                yield from _bind_sources(flags)
            if op in ("COPY", "ADD") and any(flag.startswith("--from=") for flag in flags):
                continue
            if re.match(r'^\[\s*"', body):
                try:
                    argv = json.loads(body)
                except ValueError:
                    raise ship.ShipError("Could not inspect Dockerfile arguments.") from None
                if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
                    raise ship.ShipError("Could not inspect Dockerfile arguments.")
                if op in ("COPY", "ADD"):
                    yield from argv[:-1]
                else:
                    yield from _command_paths(argv, comments=comments)
                continue
            if op in ("COPY", "ADD"):
                try:
                    yield from shlex.split(body)[:-1]
                except ValueError:
                    raise ship.ShipError("Could not inspect Dockerfile sources.") from None
                continue
        if op in (
            "RUN",
            "CMD",
            "ENTRYPOINT",
            "ENV",
            "ARG",
            "HEALTHCHECK",
            "ONBUILD",
            "SHELL",
            "WORKDIR",
            "VOLUME",
        ):
            yield from _literal_paths(body, True, comments=comments)


_MAKE_ASSIGNMENT = re.compile(
    r"\s*(?:(?:export|override|private)\s+)*[\w.-]+\s*(?::{1,3}|[?+!])?=(.*)$"
)


def _make_lines(text):
    """Fold non-recipe continuations before deciding where comments end."""
    pending = ""
    for line in text.splitlines():
        if not pending and line.startswith("\t"):
            yield line
            continue
        if pending:
            line = pending + line.lstrip()
        if (len(line) - len(line.rstrip("\\"))) % 2:
            pending = line[:-1].rstrip() + " "
            continue
        pending = ""
        yield line
    if pending:
        yield pending


def _makefile_paths(file, text, comments):
    lines = list(_make_lines(text))
    one_shell = any(re.match(r"^ *\.ONESHELL\s*:", line) for line in lines)
    recipe = []
    for line in [*lines, None]:
        if line is not None and line.startswith("\t"):
            recipe.append(line[1:].lstrip("@+-"))
            continue
        if recipe and line is not None and (not line.strip() or line.lstrip().startswith("#")):
            comments.append(line)
            continue
        if recipe:
            if one_shell:
                yield from _literal_paths("\n".join(recipe), True, comments=comments)
            else:
                for command in recipe:
                    yield from _literal_paths(command, True, comments=comments, heredocs=False)
            recipe.clear()
        if line is None:
            continue
        # After a rule's semicolon, '#' belongs to the shell, even without
        # a leading tab. Keep inline recipes together with .ONESHELL lines.
        if ";" in line and not _MAKE_ASSIGNMENT.match(line):
            rule, _, command = line.partition(";")
            if ":" in rule and not re.search(r"(?<!\\)#", rule):
                recipe.append(command.lstrip().lstrip("@+-"))
                line = rule
        if ".env." not in line:
            continue
        # Outside recipes Make starts a comment even immediately after a value.
        for match in re.finditer(r"(\\*)#", line):
            if len(match[1]) % 2 == 0:
                comments.append(line[match.end() - 1 :])
                line = line[: match.end() - 1]
                break
        if assignment := _MAKE_ASSIGNMENT.match(line):
            line = assignment[1]
        yield from _literal_paths(line, True, comments=comments, heredocs=False)


def parser_for(file):
    suffix = file.suffix.lower()
    name = file.name.lower()
    if suffix in (*_JSON_SUFFIXES, ".yml", ".yaml"):
        return _structured_paths
    if suffix in (".md", ".rst") or name.startswith("readme"):
        return None
    if suffix == ".sh":
        return _script_paths
    if "dockerfile" in name:
        return _dockerfile_paths
    if name.endswith("makefile"):
        return _makefile_paths
    return None


def _script_paths(file, text, comments):
    yield from _literal_paths(text, True, comments=comments)


def _structured_paths(file, text, comments):
    yield from _configuration_paths(file, text)
    block = False
    for line in text.splitlines():
        ranges, block = _comment_ranges(line, file, block)
        comments.extend(line[start:end] for start, end in ranges)


def parse(parser, file, text, record):
    comments = []
    try:
        for name in parser(file, text, comments):
            record(name)
    except (ValueError, RecursionError):
        raise ship.ShipError("Could not parse setup file for template inspection.") from None
    for comment in comments:
        for match in _TEMPLATE_PATH.finditer(comment):
            record(_template_name(match), advisory=True)


def parse_line(file, line, in_block, record):
    """Other source languages use a lexical scan of matching lines."""
    comments, open_block = _comment_ranges(line, file, in_block)
    if ".env." not in line:
        return open_block
    suffix = file.suffix.lower()
    documentation = suffix in (".md", ".rst") or file.name.lower().startswith("readme")
    if suffix in (".ps1", ".cmd", ".bat"):
        line = line.replace("\\", "/")
    parsed = []
    if not documentation and suffix in (".py", ".js", ".cjs", ".mjs", ".ts"):
        for call in _COMMAND_CALL.finditer(line):
            if any(start <= call.start() < end for start, end in comments):
                continue
            body = call["body"].replace("\\" + call["quote"], call["quote"])
            try:
                for name in _command_paths(body):
                    record(name)
                parsed.append(call.span())
            except ValueError:
                # Keep the conservative literal scan for partial commands.
                continue
    for match in _TEMPLATE_PATH.finditer(line):
        if any(start <= match.start() < end for start, end in parsed):
            continue
        record(
            _template_name(match),
            advisory=documentation or any(start <= match.start() < end for start, end in comments),
            local=bool(re.search(r"with_name\(\s*$", line[: match.start()])),
        )
    return open_block
