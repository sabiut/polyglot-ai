"""Classify literal file accesses in Python setup scripts, without executing them."""

import ast
from dataclasses import dataclass
from io import StringIO
from itertools import product
import tokenize
from enum import Enum, auto
import posixpath
import re


class FileAccess(Enum):
    """Dependency of an operation on the original contents or existence of a path."""

    READ = auto()
    WRITE = auto()  # A destination that may be created from scratch.
    READ_WRITE = auto()  # An existing path is needed, even if it is changed.

    @property
    def requires_input(self):
        return self is not FileAccess.WRITE


_PATHS = {
    "pathlib.Path",
    "pathlib.PurePath",
    "pathlib.PurePosixPath",
    "Path",
    "PurePath",
    "PurePosixPath",
}
_COPY = {"shutil.copy", "shutil.copy2", "shutil.copyfile", "shutil.copytree", "os.link"}
_MOVE = {"shutil.move", "os.rename", "os.renames", "os.replace"}
_METADATA = {"shutil.copymode", "shutil.copystat"}
_CHECKS = {
    "os.stat",
    "os.lstat",
    "os.readlink",
    "os.path.exists",
    "os.path.isfile",
    "os.path.lexists",
    "os.path.getsize",
    "os.path.isdir",
    "os.path.islink",
}
_MUTATIONS = {"os.remove", "os.unlink", "os.chmod", "os.chown", "os.truncate"}
_COMMANDS = {"run", "Popen", "call", "check_call", "check_output", "system", "popen"}


def _arg(call, index, *names):
    if index < len(call.args):
        return call.args[index]
    return next((kw.value for kw in call.keywords if kw.arg in names), None)


def _mode_access(mode):
    if isinstance(mode, str):
        # w+, a+ and x+ can read after opening, but need no pre-existing file.
        if any(c in mode for c in "wax"):
            return FileAccess.WRITE
        if mode.startswith("r") and "+" not in mode:
            return FileAccess.READ
    return FileAccess.READ_WRITE


@dataclass(frozen=True)
class _Binding:
    names: tuple[str, ...] = ("",)
    values: tuple[str | None, ...] = (None,)
    path: bool = False
    creates: bool = False
    unresolved: bool = False

    def merge(self, other):
        return _Binding(
            _union(self.names, other.names),
            _union(self.values, other.values),
            self.path or other.path,
            self.creates and other.creates,
            self.unresolved or other.unresolved,
        )


def _union(left, right):
    values = tuple(dict.fromkeys(left + right))
    if len(values) > 64:
        raise ValueError("Too many possible bindings for static inspection.")
    return values


class PythonAccess(ast.NodeVisitor):
    """Track possible literal inputs without executing setup code."""

    def __init__(self):
        self.bindings = {}
        self.accesses = []
        self.commands = []
        self.unparsed = []

    def _binding(self, name):
        return self.bindings.get(name, _Binding((name,)))

    def _names(self, node):
        if isinstance(node, ast.IfExp):
            return _union(self._names(node.body), self._names(node.orelse))
        if isinstance(node, ast.Name):
            return self._binding(node.id).names
        if isinstance(node, ast.Attribute):
            return tuple(f"{name}.{node.attr}" for name in self._names(node.value))
        return ("",)

    def _values(self, node):
        if isinstance(node, ast.Name):
            return self._binding(node.id).values
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return (node.value,)
        if isinstance(node, ast.IfExp):
            return _union(self._values(node.body), self._values(node.orelse))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = [node.left, node.right]
        elif isinstance(node, ast.Call) and node.args:
            if any(name in _PATHS or name == "os.path.join" for name in self._names(node.func)):
                parts = node.args
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath":
                parts = [node.func.value, *node.args]
            else:
                return (None,)
        else:
            return (None,)
        return tuple(
            dict.fromkeys(
                None if None in group else posixpath.join(*group)
                for group in self._combinations(parts)
            )
        )

    def _combinations(self, nodes):
        # Limit both branching and repeated joins of previously bound paths.
        options = []
        size, count = 0, 1
        for node in nodes:
            values = self._values(node)
            count *= len(values)
            size += max(len(value or "") for value in values) + 1
            if count > 64 or size * count > 65536:
                raise ValueError("Path expansion too large for static inspection.")
            options.append(values)
        return product(*options)

    def _is_path(self, node):
        if isinstance(node, ast.Name):
            return self._binding(node.id).path
        if isinstance(node, ast.Call):
            return any(name in _PATHS for name in self._names(node.func)) or (
                isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath"
            )
        return isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)

    def _unresolved(self, node, values):
        # A known template suffix on an unknown directory is not a resolved
        # literal. Carry this uncertainty until a consumer actually needs it.
        if node is None or None not in values:
            return False
        for part in ast.walk(node):
            if (
                isinstance(part, ast.Constant)
                and isinstance(part.value, str)
                and ".env." in part.value
            ):
                return True
            if isinstance(part, ast.Name):
                binding = self._binding(part.id)
                if binding.unresolved or any(v and ".env." in v for v in binding.values):
                    return True
        return False

    def _record(self, node, access):
        values = self._values(node)
        if access.requires_input and self._unresolved(node, values):
            raise ValueError("Unresolved Python template path.")
        for path in values:
            if path and ".env." in path:
                self.accesses.append((path, access))

    def visit_Import(self, node):
        for alias in node.names:
            name = alias.asname or alias.name.split(".")[0]
            self.bindings[name] = _Binding((alias.name if alias.asname else name,))

    def visit_ImportFrom(self, node):
        for alias in node.names:
            name = alias.asname or alias.name
            self.bindings[name] = _Binding((f"{node.module}.{alias.name}",))

    def _assign(self, targets, value):
        self.visit(value)
        values = self._values(value)
        binding = _Binding(
            self._names(value),
            values,
            self._is_path(value),
            self._creates(value),
            self._unresolved(value, values),
        )
        for target in targets:
            if isinstance(target, ast.Name):
                self.bindings[target.id] = binding
            else:
                self.visit(target)

    def visit_Assign(self, node):
        self._assign(node.targets, node.value)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self._assign([node.target], node.value)

    def visit_AugAssign(self, node):
        self.generic_visit(node)
        if isinstance(node.target, ast.Name):
            creates = isinstance(node.op, ast.BitOr) and (
                self._creates(node.target) or self._creates(node.value)
            )
            self.bindings[node.target.id] = _Binding(
                creates=creates, unresolved=self._unresolved(node, (None,))
            )

    def visit_If(self, node):
        self.visit(node.test)
        if isinstance(node.test, ast.Constant):
            for statement in node.body if node.test.value else node.orelse:
                self.visit(statement)
            return
        before = self.bindings.copy()
        for statement in node.body:
            self.visit(statement)
        then = self.bindings
        self.bindings = before
        for statement in node.orelse:
            self.visit(statement)
        # A path can be required on either branch. Creation must be guaranteed
        # on both branches to count as a pure output.
        for name in then.keys() | self.bindings.keys():
            self.bindings[name] = then.get(name, _Binding((name,))).merge(self._binding(name))

    def visit_FunctionDef(self, node):
        outer = self.bindings
        self.bindings = outer.copy()
        for arg in ast.walk(node.args):
            if isinstance(arg, ast.arg):
                self.bindings[arg.arg] = _Binding()
        self.generic_visit(node)
        self.bindings = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def _creates(self, flags):
        if isinstance(flags, ast.IfExp):
            return self._creates(flags.body) and self._creates(flags.orelse)
        if isinstance(flags, ast.BinOp) and isinstance(flags.op, ast.BitOr):
            return self._creates(flags.left) or self._creates(flags.right)
        if isinstance(flags, ast.Name) and self._binding(flags.id).creates:
            return True
        return self._names(flags) == ("os.O_CREAT",)

    def _mode(self, mode):
        if mode is None:
            return FileAccess.READ
        roles = {_mode_access(value) for value in self._values(mode)}
        return roles.pop() if len(roles) == 1 else FileAccess.READ_WRITE

    def visit_Call(self, node):
        for name in self._names(node.func):
            self._classify(node, name)
        # A print or output-only call may itself contain a read.
        self.generic_visit(node)

    def _classify(self, node, name):
        method = name.rsplit(".", 1)[-1]
        if name in ("open", "builtins.open", "io.open", "codecs.open"):
            mode = _arg(node, 1, "mode")
            self._record(
                _arg(node, 0, "file", "filename"),
                self._mode(mode),
            )
        elif name == "os.open":
            flags = _arg(node, 1, "flags")
            self._record(
                _arg(node, 0, "path"),
                FileAccess.WRITE if self._creates(flags) else FileAccess.READ_WRITE,
            )
        elif name in _COPY | _MOVE | _METADATA:
            self._record(
                _arg(node, 0, "src"), FileAccess.READ_WRITE if name in _MOVE else FileAccess.READ
            )
            self._record(
                _arg(node, 1, "dst"),
                FileAccess.READ_WRITE if name in _METADATA else FileAccess.WRITE,
            )
        elif name in _CHECKS | _MUTATIONS:
            self._record(
                _arg(node, 0, "path", "filename"),
                FileAccess.READ_WRITE if name in _MUTATIONS else FileAccess.READ,
            )
        elif name == "os.symlink":
            self._record(_arg(node, 1, "dst"), FileAccess.WRITE)
        elif name in ("fileinput.input", "fileinput.FileInput"):
            files = _arg(node, 0, "files")
            for item in files.elts if isinstance(files, (ast.List, ast.Tuple)) else [files]:
                self._record(item, FileAccess.READ)
        elif method in ("load_dotenv", "dotenv_values", "fileinput"):
            self._record(_arg(node, 0, "dotenv_path", "files"), FileAccess.READ)
        elif isinstance(node.func, ast.Attribute):
            receiver = node.func.value
            if method == "open":
                mode = _arg(node, 0, "mode")
                self._record(receiver, self._mode(mode))
            elif method in ("read_text", "read_bytes", "exists", "is_file", "stat", "readlink"):
                self._record(receiver, FileAccess.READ)
            elif method in ("write_text", "write_bytes", "touch"):
                self._record(receiver, FileAccess.WRITE)
            elif method in ("rename", "replace", "unlink", "chmod") and self._is_path(receiver):
                self._record(receiver, FileAccess.READ_WRITE)
                if method in ("rename", "replace"):
                    self._record(_arg(node, 0, "target"), FileAccess.WRITE)
        if method in _COMMANDS:
            arg = _arg(node, 0, "args", "command", "cmd")
            if isinstance(arg, (ast.List, ast.Tuple)):
                for values in self._combinations(arg.elts):
                    if None not in values:
                        self.commands.append(list(values))
            else:
                self.commands.extend(command for command in self._values(arg) if command)


def _parse(text):
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _statements(script):
    """Preserve multiline calls even if a different statement breaks parsing."""
    lines = script.splitlines(keepends=True)
    start = 0
    try:
        for token in tokenize.generate_tokens(StringIO(script).readline):
            if token.type == tokenize.NEWLINE:
                end = token.end[0]
                yield "".join(lines[start:end]).strip()
                start = end
    except (tokenize.TokenError, IndentationError):
        pass
    if start < len(lines):
        yield "".join(lines[start:]).strip()


def inspect_python(script):
    result = PythonAccess()
    tree = _parse(script)
    if tree is None and "$" in script:
        # Keep multiline calls intact when the shell supplies a Python expression.
        # The placeholder is never evaluated and cannot resolve to a literal path.
        masked = re.sub(
            r"\$(?:\{[A-Za-z_]\w*(?::?-\d+)?\}|[A-Za-z_]\w*)", "__shell_value__()", script
        )
        tree = _parse(masked)
    if tree is not None:
        result.visit(tree)
        return result

    # Keep bindings across logical statements, including legacy print calls.
    for line in _statements(script):
        tree = _parse(line.strip())
        if tree is None and (legacy := re.match(r"^\s*print\s+(.+)", line)):
            tree = _parse(legacy[1])
        if tree is None:
            # A partial call can use an earlier binding without spelling out
            # the path. Do not silently certify an unresolved dependency.
            if any(
                binding.unresolved or any(value and ".env." in value for value in binding.values)
                for name in re.findall(r"\b\w+\b", line)
                if (binding := result.bindings.get(name))
            ):
                raise ValueError("Unresolved Python template access.")
            result.unparsed.extend(line.splitlines())
        else:
            result.visit(tree)
    return result
