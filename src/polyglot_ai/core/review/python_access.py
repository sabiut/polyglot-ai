"""Classify literal file accesses in Python setup scripts, without executing them."""

import ast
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


class PythonAccess(ast.NodeVisitor):
    """Collect dependencies in source order, keeping aliases local to their scope."""

    def __init__(self):
        self.aliases = {}
        self.literals = {}
        self.paths = set()
        self.accesses = []
        self.commands = []
        self.unparsed = []

    def _name(self, node):
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{self._name(node.value)}.{node.attr}"
        return ""

    def _literal(self, node):
        if isinstance(node, ast.Name):
            return self.literals.get(node.id)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = [self._literal(node.left), self._literal(node.right)]
        elif isinstance(node, ast.Call) and node.args:
            name = self._name(node.func)
            if name in _PATHS or name == "os.path.join":
                parts = [self._literal(arg) for arg in node.args]
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath":
                parts = [self._literal(node.func.value), *(self._literal(arg) for arg in node.args)]
            else:
                return None
        else:
            return None
        if None in parts:
            return None
        # Bound expansion when a script repeatedly joins previously bound paths.
        if sum(map(len, parts)) + len(parts) > 65536:
            raise ValueError("Path too long for static inspection.")
        return posixpath.join(*parts)

    def _is_path(self, node):
        if isinstance(node, ast.Name):
            return node.id in self.paths
        if isinstance(node, ast.Call):
            return self._name(node.func) in _PATHS or (
                isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath"
            )
        return isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)

    def _record(self, node, access):
        path = self._literal(node)
        if path and ".env." in path:
            self.accesses.append((path, access))

    def visit_Import(self, node):
        for alias in node.names:
            name = alias.asname or alias.name.split(".")[0]
            self.aliases[name] = alias.name if alias.asname else name
            self.literals.pop(name, None)
            self.paths.discard(name)

    def visit_ImportFrom(self, node):
        for alias in node.names:
            name = alias.asname or alias.name
            self.aliases[name] = f"{node.module}.{alias.name}"
            self.literals.pop(name, None)
            self.paths.discard(name)

    def visit_Assign(self, node):
        self.visit(node.value)
        value = self._literal(node.value)
        is_path = self._is_path(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.aliases[target.id] = ""
                self.literals[target.id] = value
                if is_path:
                    self.paths.add(target.id)
                else:
                    self.paths.discard(target.id)
            else:
                self.visit(target)

    def visit_FunctionDef(self, node):
        outer = self.aliases, self.literals, self.paths
        self.aliases, self.literals = self.aliases.copy(), self.literals.copy()
        self.paths = self.paths.copy()
        for arg in ast.walk(node.args):
            if isinstance(arg, ast.arg):
                self.aliases[arg.arg] = ""
                self.literals.pop(arg.arg, None)
                self.paths.discard(arg.arg)
        self.generic_visit(node)
        self.aliases, self.literals, self.paths = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def _creates(self, flags):
        if isinstance(flags, ast.BinOp) and isinstance(flags.op, ast.BitOr):
            return self._creates(flags.left) or self._creates(flags.right)
        return self._name(flags) == "os.O_CREAT"

    def visit_Call(self, node):
        name = self._name(node.func)
        method = name.rsplit(".", 1)[-1]
        if name in ("open", "builtins.open", "io.open", "codecs.open"):
            mode = _arg(node, 1, "mode")
            self._record(
                _arg(node, 0, "file", "filename"),
                _mode_access(self._literal(mode) if mode is not None else "r"),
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
        elif method in ("load_dotenv", "dotenv_values", "fileinput"):
            self._record(_arg(node, 0, "dotenv_path", "files"), FileAccess.READ)
        elif isinstance(node.func, ast.Attribute):
            receiver = node.func.value
            if method == "open":
                mode = _arg(node, 0, "mode")
                self._record(
                    receiver, _mode_access(self._literal(mode) if mode is not None else "r")
                )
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
                values = [self._literal(item) for item in arg.elts]
                if None not in values:
                    self.commands.append(values)
            elif command := self._literal(arg):
                self.commands.append(command)
        # A print or output-only call may itself contain a read.
        self.generic_visit(node)


def _parse(text):
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None


def inspect_python(script):
    result = PythonAccess()
    tree = _parse(script)
    if tree is None and "$" in script:
        # Keep multiline calls intact when the shell supplies a Python expression.
        # The placeholder is never evaluated and cannot resolve to a literal path.
        masked = re.sub(r"\$(?:\{[A-Za-z_]\w*\}|[A-Za-z_]\w*)", "__shell_value__()", script)
        tree = _parse(masked)
    if tree is not None:
        result.visit(tree)
        return result

    # Keep import bindings across valid lines. Inspect the expression in a
    # legacy print statement too, and leave broken calls to the lexical scan.
    for line in script.splitlines():
        tree = _parse(line.strip())
        if tree is None and (legacy := re.match(r"^\s*print\s+(.+)", line)):
            tree = _parse(legacy[1])
        if tree is None:
            result.unparsed.append(line)
        else:
            result.visit(tree)
    return result
