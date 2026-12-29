"""Classify literal file accesses in Python setup scripts, without executing them."""

import ast
from dataclasses import dataclass, replace
from io import StringIO
from itertools import product
import tokenize
from enum import Enum, auto
import posixpath
import re

from .setup_paths import Directory


# Keep the current directory in the same branch snapshots as variables.
# This key cannot be a Python identifier.
_CWD = "<working-directory>"
# A virtual absolute path cannot be redirected by a setup script changing cwd.
# Never resolve __file__ against the machine running the inspection.
_SOURCE_ROOT = "/\0project/"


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
    receiver: "_Binding | None" = None
    items: "tuple[_Binding, ...] | None" = None
    truth: bool | None = None


class Unsupported(ValueError):
    """Code the tracker cannot follow. It says nothing about a template: use flat_scan."""


class _Exit(Enum):
    NORMAL = auto()
    RAISE = auto()
    RETURN = auto()
    BREAK = auto()
    CONTINUE = auto()


_EXITS = {
    ast.Raise: _Exit.RAISE,
    ast.Return: _Exit.RETURN,
    ast.Break: _Exit.BREAK,
    ast.Continue: _Exit.CONTINUE,
}


@dataclass(frozen=True)
class _State:
    bindings: dict[str, _Binding]
    exit: _Exit = _Exit.NORMAL


def _may_raise(node):
    # Inspect expression fields only. Nested statement bodies are charged and
    # inspected when their own execution paths reach them.
    if isinstance(node, (ast.Raise, ast.Try, ast.TryStar)):
        return False
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.expr, ast.withitem)) and any(
            isinstance(part, (ast.Call, ast.Attribute, ast.Subscript, ast.BinOp))
            for part in ast.walk(child)
        ):
            return True
    return isinstance(node, ast.Assert)


_MAX_STATES = 64


def _extend(states, additions):
    # Collapse identical environments at join points. Never discard a distinct
    # outcome to fit the limit: the caller must mark the inspection incomplete.
    for state in additions:
        if state not in states:
            if len(states) >= _MAX_STATES:
                raise Unsupported("Python execution state limit exceeded.")
            states.append(state)


def _union(left, right):
    values = tuple(dict.fromkeys(left + right))
    if len(values) > 64:
        raise Unsupported("Too many possible bindings for static inspection.")
    return values


class PythonAccess(ast.NodeVisitor):
    """Track possible literal inputs without executing setup code."""

    def __init__(self, source=None):
        self.bindings = {}
        self.source = source
        self.resolved_literals = set()
        if source:
            self.bindings["__file__"] = _Binding(values=(_SOURCE_ROOT + source,))
        self.accesses = []
        self.commands = []
        self.unparsed = []
        self.steps = 0
        self.catching = False
        self.directories = {}

    @property
    def cwd(self):
        bound = self.bindings.get(_CWD)
        return Directory(bound.values[0]) if bound else Directory()

    def _directory(self, node):
        values = self._values(node)
        target = values[0] if len(values) == 1 else None
        # __file__ uses a virtual absolute root. Changing to a directory
        # derived from it resets cwd, even after a previous relative chdir.
        if self.source and target:
            absolute = posixpath.normpath(target)
            if absolute == _SOURCE_ROOT.rstrip("/"):
                return Directory()
            if absolute.startswith(_SOURCE_ROOT):
                return Directory(absolute[len(_SOURCE_ROOT) :])
        return self.cwd.enter(target)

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

    def _absolute(self, path):
        """Freeze a path at evaluation time without inspecting the host."""
        if not path or posixpath.isabs(path):
            return path
        resolved = self.cwd.enter(path).path
        if resolved is None or resolved == ".." or resolved.startswith("../"):
            return None
        return posixpath.normpath(_SOURCE_ROOT + resolved)

    def _values(self, node):
        if isinstance(node, ast.NamedExpr):
            return self._values(node.value)
        if isinstance(node, _Binding):
            return node.values
        if isinstance(node, ast.Name):
            return self._binding(node.id).values
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return (node.value,)
        if isinstance(node, ast.IfExp):
            return _union(self._values(node.body), self._values(node.orelse))
        if (
            self.source
            and isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "parents"
            and isinstance(node.slice, ast.Constant)
            and type(node.slice.value) is int
            and 0 <= node.slice.value < 64
        ):

            def ancestor(path):
                if not path or not path.startswith(_SOURCE_ROOT):
                    return None
                for _ in range(node.slice.value + 1):
                    path = posixpath.dirname(path)
                return (
                    path
                    if path.startswith(_SOURCE_ROOT.rstrip("/") + "/")
                    or path == _SOURCE_ROOT.rstrip("/")
                    else None
                )

            return tuple(ancestor(v) for v in self._values(node.value.value))
        if self.source and isinstance(node, ast.Attribute) and node.attr == "parent":
            return tuple(
                posixpath.dirname(v) or "." if v else None for v in self._values(node.value)
            )
        if self.source and isinstance(node, ast.Call) and not node.args and not node.keywords:
            # Path() stays relative until use. Path.cwd() captures the current
            # directory immediately, just like Path(".").resolve().
            names = self._names(node.func)
            if any(name in _PATHS for name in names):
                return (".",)
            if any(name in {"pathlib.Path.cwd", "Path.cwd", "os.getcwd"} for name in names):
                return (self._absolute("."),)
        if self.source and isinstance(node, ast.Call) and len(node.args) == 1:
            names = self._names(node.func)
            if "os.path.dirname" in names:
                return tuple(
                    posixpath.dirname(v) if v else None for v in self._values(node.args[0])
                )
            if "os.path.abspath" in names:
                return tuple(self._absolute(v) for v in self._values(node.args[0]))
        if self.source and isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"resolve", "absolute"} and not node.args:
                return tuple(self._absolute(v) for v in self._values(node.func.value))
            if node.func.attr == "with_name" and len(node.args) == 1:
                return tuple(
                    posixpath.join(posixpath.dirname(path), name)
                    if path and name and "/" not in name
                    else None
                    for path, name in self._combinations([node.func.value, node.args[0]])
                )
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = [node.left, node.right]
        elif isinstance(node, ast.Call) and node.args:
            names = self._names(node.func)
            if any(name in _PATHS for name in names):
                # pathlib normalizes an empty constructor argument to ".".
                # Keep literal empty strings unchanged outside Path constructors.
                return tuple(
                    None if None in group else posixpath.join(*group) or "."
                    for group in self._combinations(node.args)
                )
            if "os.path.join" in names:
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
                raise Unsupported("Path expansion too large for static inspection.")
            options.append(values)
        return product(*options)

    def _is_path(self, node):
        if isinstance(node, _Binding):
            return node.path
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
        if isinstance(node, _Binding):
            return node.unresolved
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

    def _record(self, node, access, directory=None):
        values = self._values(node)
        # Only suppress lexical fallback for this fully resolved operand.
        # AST columns are UTF-8 byte offsets, not Python character indices.
        if (
            self.source
            and isinstance(node, ast.AST)
            and values
            and all(values)
            and any(".env." in v for v in values)
        ):
            for part in ast.walk(node):
                if (
                    isinstance(part, ast.Constant)
                    and isinstance(part.value, str)
                    and ".env." in part.value
                ):
                    self.resolved_literals.add((part.lineno, part.col_offset, part.end_col_offset))
        if not self.source and access.requires_input and self._unresolved(node, values):
            raise ValueError("Unresolved Python template path.")
        for path in values:
            if path and ".env." in path:
                if path.startswith(_SOURCE_ROOT):
                    path = posixpath.normpath(path)
                    if path.startswith(_SOURCE_ROOT):
                        self.accesses.append((path[len(_SOURCE_ROOT) :], access))
                else:
                    self.accesses.append(((directory or self.cwd).resolve(path), access))

    def visit_Import(self, node):
        for alias in node.names:
            name = alias.asname or alias.name.split(".")[0]
            self.bindings[name] = _Binding((alias.name if alias.asname else name,))

    def visit_ImportFrom(self, node):
        for alias in node.names:
            name = alias.asname or alias.name
            self.bindings[name] = _Binding((f"{node.module}.{alias.name}",))

    def _capture(self, value):
        if isinstance(value, ast.Constant) and isinstance(value.value, (bool, int)):
            return _Binding(truth=bool(value.value))
        if value is None:
            return _Binding()
        if isinstance(value, ast.NamedExpr):
            value = value.target
        if isinstance(value, ast.Name):
            return self._binding(value.id)
        receiver = items = None
        if isinstance(value, ast.Attribute) and self._is_path(value.value):
            # Bound methods retain the original receiver after reassignment.
            receiver = self._capture(value.value)
        if isinstance(value, (ast.List, ast.Tuple)):
            if len(value.elts) > 4096:
                raise Unsupported("Python collection limit exceeded.")
            items = tuple(self._capture(item) for item in value.elts)
        values = self._values(value)
        return _Binding(
            self._names(value),
            values,
            self._is_path(value),
            self._creates(value),
            self._unresolved(value, values),
            receiver,
            items,
            bool(items) if items is not None else None,
        )

    def _update_items(self, old, items):
        if len(items) > 4096:
            raise Unsupported("Python collection limit exceeded.")
        updated = replace(
            old,
            items=tuple(items),
            truth=bool(items),
            unresolved=any(
                item.unresolved or any(v and ".env." in v for v in item.values) for item in items
            ),
        )
        # Direct aliases in this state share the mutation. Branch snapshots
        # retain their old immutable bindings.
        for key, bound in self.bindings.items():
            if bound is old:
                self.bindings[key] = updated

    def _mutate(self, receiver, operation, args):
        if not isinstance(receiver, ast.Name):
            return
        old = self._binding(receiver.id)
        if old.items is None:
            return
        items = list(old.items)
        if operation == "append" and len(args) == 1:
            items.append(self._capture(args[0]))
        elif operation == "extend" and len(args) == 1:
            extra = self._capture(args[0]).items
            if extra is None:
                raise Unsupported("Unresolved Python list extension.")
            items.extend(extra)
        elif operation == "remove" and len(args) == 1:
            value = self._capture(args[0])
            if value.values == (None,):
                raise Unsupported("Unresolved Python list removal.")
            if value in items:
                items.remove(value)
        elif operation == "clear":
            items.clear()
        elif operation == "reverse":
            items.reverse()
        elif operation in ("insert", "set", "pop"):
            index = 0
            if operation == "pop" and not args:
                index = -1
            elif args:
                index = args[0]
                if (
                    isinstance(index, ast.UnaryOp)
                    and isinstance(index.op, ast.USub)
                    and isinstance(index.operand, ast.Constant)
                    and type(index.operand.value) is int
                ):
                    index = -index.operand.value
                elif isinstance(index, ast.Constant) and type(index.value) is int:
                    index = index.value
                else:
                    raise Unsupported("Unresolved Python list index.")
            if operation == "insert" and len(args) == 2:
                items.insert(max(-len(items), min(index, len(items))), self._capture(args[1]))
            elif not -len(items) <= index < len(items):
                raise Unsupported("Invalid Python list index.")
            elif operation == "set" and len(args) == 2:
                items[index] = args[1]
            elif operation == "pop":
                items.pop(index)
            else:
                raise Unsupported("Unresolved Python list mutation.")
        else:
            raise Unsupported("Unsupported Python list mutation.")
        self._update_items(old, items)

    def _bind(self, target, binding):
        if isinstance(target, ast.Name):
            self.bindings[target.id] = binding
        elif isinstance(target, (ast.Tuple, ast.List)):
            items = binding.items
            star = next((i for i, t in enumerate(target.elts) if isinstance(t, ast.Starred)), None)
            if items is not None and star is not None and len(items) >= len(target.elts) - 1:
                end = len(items) - (len(target.elts) - star - 1)
                middle = _Binding(items=items[star:end], truth=end > star)
                items = (*items[:star], middle, *items[end:])
            if items is None or len(target.elts) != len(items):
                # Invalidate every destination, including old creation flags.
                items = [_Binding(unresolved=binding.unresolved)] * len(target.elts)
            for child, item in zip(target.elts, items):
                self._bind(child, item)
        elif isinstance(target, ast.Subscript):
            self._mutate(target.value, "set", [target.slice, binding])
        elif isinstance(target, ast.Starred):
            self._bind(target.value, binding)
        else:
            self.visit(target)

    def _assign(self, targets, value):
        self.visit(value)
        # Capture all RHS values before changing any target (including swaps).
        binding = self._capture(value)
        for target in targets:
            self._bind(target, binding)

    def visit_NamedExpr(self, node):
        self._assign([node.target], node.value)

    def visit_Assign(self, node):
        self._assign(node.targets, node.value)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self._assign([node.target], node.value)

    def visit_AugAssign(self, node):
        self.generic_visit(node)
        if isinstance(node.target, ast.Name):
            if isinstance(node.op, ast.Add) and self._binding(node.target.id).items is not None:
                self._mutate(node.target, "extend", [node.value])
                return
            creates = isinstance(node.op, ast.BitOr) and (
                self._creates(node.target) or self._creates(node.value)
            )
            self._bind(
                node.target, _Binding(creates=creates, unresolved=self._unresolved(node, (None,)))
            )

    def visit_Module(self, node):
        self._block(node.body, [_State(self.bindings)])

    def _tick(self):
        self.steps += 1
        if self.steps > 65536:
            raise Unsupported("Python inspection work limit exceeded.")

    def _block(self, statements, states):
        """Only normal paths advance. The enclosing construct consumes exits."""
        for statement in statements:
            following = []
            for state in states:
                if state.exit is not _Exit.NORMAL:
                    _extend(following, [state])
                    continue
                self._tick()
                self.bindings = state.bindings
                if hasattr(statement, "lineno"):
                    self.directories.setdefault(statement.lineno, set()).add(self.cwd)
                if self.catching and _may_raise(statement):
                    _extend(following, [_State(self.bindings.copy(), _Exit.RAISE)])
                _extend(following, self._step(statement))
            states = following
            if all(state.exit is not _Exit.NORMAL for state in states):
                break
        return states

    def _guard(self, test):
        if isinstance(test, ast.Constant):
            return bool(test.value)
        if isinstance(test, ast.NamedExpr):
            test = test.target
        if isinstance(test, ast.Name):
            return self._binding(test.id).truth
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            value = self._guard(test.operand)
            return None if value is None else not value
        return None

    def _branch(self, test, yes, no):
        self.visit(test)
        truth = self._guard(test)
        if truth is not None:
            return self._block(yes if truth else no, [_State(self.bindings)])
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            test, yes, no = test.operand, no, yes
        if isinstance(test, ast.NamedExpr):
            test = test.target
        before = self.bindings.copy()
        if isinstance(test, ast.Name):
            guard = self._binding(test.id)
            self.bindings[test.id] = replace(guard, truth=True)
            before[test.id] = replace(guard, truth=False)
        states = self._block(yes, [_State(self.bindings)])
        _extend(states, self._block(no, [_State(before)]))
        return states

    def _try(self, node):
        enclosing = self.catching
        self.catching = True
        paths = self._block(node.body, [_State(self.bindings)])
        # Exceptions from handlers and else also pass through this finally.
        self.catching = enclosing or bool(node.finalbody)
        completed = self._block(node.orelse, [s for s in paths if s.exit is not _Exit.RAISE])
        for state in paths:
            if state.exit is not _Exit.RAISE:
                continue
            for handler in node.handlers:
                local = state.bindings.copy()
                if handler.name:
                    local[handler.name] = _Binding()
                _extend(completed, self._block(handler.body, [_State(local)]))
            # Types of exceptions from external calls are unknown. A typed
            # handler may decline an exception, whereas a bare except catches all.
            if not any(handler.type is None for handler in node.handlers):
                _extend(completed, [state])
        self.catching = enclosing
        if not node.finalbody:
            return completed
        result = []
        for pending in completed:
            for final in self._block(node.finalbody, [_State(pending.bindings)]):
                # An explicit exit inside finally supersedes the previous one.
                if final.exit is _Exit.NORMAL:
                    final = replace(final, exit=pending.exit)
                _extend(result, [final])
        return result

    def _loop(self, node):
        """Unroll literal iterables. Explore dynamic loops to a bounded fixed point."""
        items = None
        if not isinstance(node, ast.While):
            self.visit(node.iter)
            iterable = self._capture(node.iter)
            items = iterable.items
            if items is None and iterable.unresolved:
                raise ValueError("Unresolved Python loop inputs.")
            if (
                isinstance(node.iter, ast.Call)
                and isinstance(node.iter.func, ast.Name)
                and node.iter.func.id == "range"
                and "range" not in self.bindings
                and 1 <= len(node.iter.args) <= 3
                and not node.iter.keywords
                and all(
                    isinstance(arg, ast.Constant) and type(arg.value) is int
                    for arg in node.iter.args
                )
            ):
                items = (
                    _Binding(truth=bool(i)) for i in range(*(arg.value for arg in node.iter.args))
                )
        active = [_State(self.bindings)]
        finished, exhausted, seen = [], [], []
        iterator = iter(items) if items is not None else None
        while active:
            self._tick()
            if iterator is None:
                active = [state for state in active if state not in seen]
                _extend(seen, (_State(s.bindings.copy()) for s in active))
                item = _Binding()
            else:
                item = next(iterator, None)
                if item is None:
                    _extend(exhausted, active)
                    break
            again = []
            for state in active:
                self.bindings = state.bindings
                if isinstance(node, ast.While):
                    self.visit(node.test)
                    truth = self._guard(node.test)
                else:
                    truth = True if iterator is not None else None
                if truth is not True:
                    _extend(exhausted, [_State(self.bindings.copy())])
                if truth is False:
                    continue
                if not isinstance(node, ast.While):
                    self._bind(node.target, item)
                for end in self._block(node.body, [state]):
                    if end.exit in (_Exit.NORMAL, _Exit.CONTINUE):
                        _extend(again, [_State(end.bindings)])
                    elif end.exit is _Exit.BREAK:
                        _extend(finished, [_State(end.bindings)])
                    else:
                        _extend(finished, [end])
            active = again
        _extend(finished, self._block(node.orelse, exhausted))
        return finished

    def _step(self, node):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            # A conditional mutation (for example argv.append(a if flag else b))
            # must update different states, never apply both to one list.
            split = self._conditional_call(node.value)
            if split is not None:
                test, yes, no = split
                return self._branch(test, [ast.Expr(value=yes)], [ast.Expr(value=no)])
        if isinstance(node, ast.If):
            return self._branch(node.test, node.body, node.orelse)
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.IfExp):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            return self._branch(
                node.value.test,
                [ast.Assign(targets=targets, value=node.value.body)],
                [ast.Assign(targets=targets, value=node.value.orelse)],
            )
        if isinstance(node, (ast.Try, ast.TryStar)):
            return self._try(node)
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            return self._loop(node)
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self.visit(item.context_expr)
                if item.optional_vars:
                    self._bind(item.optional_vars, _Binding())
            return self._block(node.body, [_State(self.bindings)])
        if isinstance(node, ast.ClassDef):
            for expr in node.decorator_list + node.bases + node.keywords:
                self.visit(expr)
            outer = self.bindings
            self._block(node.body, [_State(outer.copy())])
            self.bindings = outer
            self.bindings[node.name] = _Binding()
        elif isinstance(node, ast.Match):
            raise Unsupported("Unsupported Python pattern matching.")
        else:
            self.visit(node)
        return [_State(self.bindings, _EXITS.get(type(node), _Exit.NORMAL))]

    def visit_FunctionDef(self, node):
        outer = self.bindings
        # def setup(src="api/.env.example"): a call may omit the argument, so
        # the default is one of the values the parameter can hold.
        spec = node.args
        positional = [*spec.posonlyargs, *spec.args]
        defaults = dict(zip(reversed(positional), reversed(spec.defaults)))
        defaults.update(zip(spec.kwonlyargs, spec.kw_defaults))
        captured = {
            arg.arg: replace(self._capture(default), truth=None)
            for arg, default in defaults.items()
            if default is not None
        }
        self.bindings = outer.copy()
        for arg in ast.walk(node.args):
            if isinstance(arg, ast.arg):
                self.bindings[arg.arg] = captured.get(arg.arg, _Binding())
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.visit(node.args)
        enclosing = self.catching
        self.catching = False
        self._block(node.body, [_State(self.bindings)])
        self.catching = enclosing
        self.bindings = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def _creates(self, flags):
        if isinstance(flags, ast.IfExp):
            return self._creates(flags.body) and self._creates(flags.orelse)
        if isinstance(flags, ast.BinOp) and isinstance(flags.op, ast.BitOr):
            return self._creates(flags.left) or self._creates(flags.right)
        if isinstance(flags, ast.Name):
            binding = self._binding(flags.id)
            return binding.creates or binding.names == ("os.O_CREAT",)
        return self._names(flags) == ("os.O_CREAT",)

    def _mode(self, mode):
        if mode is None:
            return FileAccess.READ
        roles = {_mode_access(value) for value in self._values(mode)}
        return roles.pop() if len(roles) == 1 else FileAccess.READ_WRITE

    @staticmethod
    def _conditional_call(node):
        # Split related direct conditional arguments together. Only a stable
        # name can be assumed to have the same truth across two expressions.
        args = [*node.args, *(kw.value for kw in node.keywords)]
        choice = next((arg for arg in args if isinstance(arg, ast.IfExp)), None)
        if choice is None:
            return None

        def guard(test):
            inverse = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
            term = test.operand if inverse else test
            return (term.id if isinstance(term, ast.Name) else None), inverse

        name, inverse = guard(choice.test)

        def variant(yes):
            def select(arg):
                if arg is choice:
                    return choice.body if yes else choice.orelse
                if name is not None and isinstance(arg, ast.IfExp):
                    other, negated = guard(arg.test)
                    if other == name:
                        return arg.body if yes ^ inverse ^ negated else arg.orelse
                return arg

            return ast.Call(
                func=node.func,
                args=[select(a) for a in node.args],
                keywords=[ast.keyword(arg=k.arg, value=select(k.value)) for k in node.keywords],
            )

        return choice.test, variant(True), variant(False)

    def visit_Call(self, node):
        split = self._conditional_call(node)
        if split is not None:
            test, yes, no = split
            self.visit(test)
            truth = self._guard(test)
            for call in [yes, no] if truth is None else [yes if truth else no]:
                self._tick()
                self.visit_Call(call)
            return
        for name in self._names(node.func):
            self._classify(node, name)
        # A print or output-only call may itself contain a read.
        self.generic_visit(node)
        if isinstance(node.func, ast.Attribute) and node.func.attr in {
            "append",
            "extend",
            "insert",
            "pop",
            "clear",
            "reverse",
            "remove",
            "sort",
        }:
            self._mutate(node.func.value, node.func.attr, node.args)

    def _classify(self, node, name):
        method = name.rsplit(".", 1)[-1]
        if name == "os.chdir":
            directory = self._directory(_arg(node, 0, "path"))
            self.bindings[_CWD] = _Binding(values=(directory.path,))
        elif name in ("open", "builtins.open", "io.open", "codecs.open"):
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
            # A relative target is interpreted from the link's parent.
            link = _arg(node, 1, "dst")
            for dest in self._values(link):
                parent = self.cwd.enter(posixpath.dirname(dest) or ".") if dest else Directory(None)
                self._record(_arg(node, 0, "src"), FileAccess.READ, parent)
            self._record(link, FileAccess.WRITE)
        elif name in ("fileinput.input", "fileinput.FileInput"):
            files = self._capture(_arg(node, 0, "files"))
            for item in files.items if files.items is not None else [files]:
                self._record(item, FileAccess.READ)
        elif method in ("load_dotenv", "dotenv_values", "fileinput"):
            self._record(_arg(node, 0, "dotenv_path", "files"), FileAccess.READ)
        elif isinstance(node.func, ast.Attribute) or (
            isinstance(node.func, ast.Name) and self._binding(node.func.id).receiver is not None
        ):
            receiver = (
                node.func.value
                if isinstance(node.func, ast.Attribute)
                else self._binding(node.func.id).receiver
            )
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
            cwd = _arg(node, len(node.args), "cwd")
            directory = (
                self._directory(cwd)
                if cwd is not None and not (isinstance(cwd, ast.Constant) and cwd.value is None)
                else self.cwd
            )
            arg = _arg(node, 0, "args", "command", "cmd")
            command = self._capture(arg)
            if command.items is not None:
                for values in self._combinations(command.items):
                    # Preserve argv positions for nested launchers. A dynamic
                    # destination does not invalidate a known source.
                    if any(item.unresolved for item in command.items):
                        raise ValueError("Unresolved Python command argument.")
                    if (
                        len(values) == 3
                        and len(command.items[0].values) == 1
                        and values[0] in ("cp", "mv")
                        and (values[1] is None or not values[1].startswith("-"))
                    ):
                        self._record(
                            command.items[1],
                            FileAccess.READ if values[0] == "cp" else FileAccess.READ_WRITE,
                            directory,
                        )
                        self._record(command.items[2], FileAccess.WRITE, directory)
                        break
                    self.commands.append(
                        (directory, [v if v is not None else "__unknown_arg__" for v in values])
                    )
            elif command.unresolved:
                raise ValueError("Unresolved Python command.")
            else:
                self.commands.extend((directory, value) for value in command.values if value)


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


def inspect_python(script, *, source=None):
    result = PythonAccess(source)
    tree = _parse(script)
    if tree is None and "$" in script:
        # Keep multiline calls intact when the shell supplies a Python expression.
        # The placeholder is never evaluated and cannot resolve to a literal path.
        script = re.sub(
            r"\$(?:\(\([^()\n]*\)\)|\{[A-Za-z_]\w*(?::?-[^{}\n]*)?\}|[A-Za-z_]\w*)",
            "__shell_value__()",
            script,
        )
        tree = _parse(script)
    if tree is None:
        # Repair legacy print syntax before falling back to isolated statements.
        repaired = re.sub(r"(?m)^([ \t]*)print[ \t]+(.+)$", r"\1print(\2)", script)
        tree = _parse(repaired)
    if tree is not None:
        result.visit(tree)
        known = {path for path, role in result.accesses if role.requires_input}
        result.accesses.extend(
            (path, FileAccess.READ)
            for path in _escaped(tree, result.directories)
            if path not in known
        )
        return result

    # Stripping indentation here would execute mutually exclusive bodies in
    # sequence. An unrepairable compound statement needs human inspection.
    if re.search(r"(?m):[ \t]*(?:#[^\n]*)?\n(?:[ \t]*\n)*[ \t]+\S", script):
        raise ValueError("Unresolved Python control flow.")
    # Keep bindings across logical statements, including legacy print calls.
    states = [_State(result.bindings)]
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
                for state in states
                if (binding := state.bindings.get(name))
            ):
                raise ValueError("Unresolved Python template access.")
            result.unparsed.extend(line.splitlines())
        else:
            states = result._block(tree.body, states)
    return result


_JOINS = ("Path", "PurePath", "PurePosixPath", "join", "joinpath")


def _joins(parent, child):
    """Is child one part of a path or string that parent builds?"""
    if isinstance(parent, (ast.JoinedStr, ast.FormattedValue)):
        return True
    if isinstance(parent, ast.BinOp):
        return isinstance(parent.op, (ast.Div, ast.Add))
    if isinstance(parent, ast.Attribute):
        return parent.attr == "joinpath"
    if isinstance(parent, ast.Call):
        func = parent.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        return name in _JOINS and (child in parent.args or child is func)
    return False


def flat_scan(script):
    """Conservative reading for code inspect_python reports as Unsupported.

    No values are followed. Every template literal outside a bare print call is
    a required input, including one the script only writes, and a literal
    joined to anything that is not a literal is unresolved.
    """
    result = PythonAccess()
    tree = _parse(script)
    if tree is None:
        raise ValueError("Unresolved Python control flow.")
    # When flow is unavailable we cannot determine which chdir ran.
    directory = (
        Directory(None)
        if any(
            (isinstance(n, ast.Attribute) and n.attr == "chdir")
            or (
                isinstance(n, ast.ImportFrom)
                and n.module == "os"
                and any(a.name == "chdir" for a in n.names)
            )
            for n in ast.walk(tree)
        )
        else Directory()
    )
    aliases = PythonAccess()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            aliases.visit(n)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and ".env." in node.value
        ):
            continue
        top = node
        while (parent := parents.get(top)) is not None and _joins(parent, top):
            top = parent
        user = parents.get(top)
        if (
            isinstance(user, ast.Call)
            and isinstance(user.func, ast.Name)
            and user.func.id == "print"
            and top in user.args
        ):
            continue
        if isinstance(user, ast.Expr) and top is node:
            # A docstring or a bare string statement.
            continue
        values = (node.value,) if top is node else PythonAccess()._values(top)
        if len(values) != 1 or values[0] is None:
            raise ValueError("Unresolved Python template path.")
        # Whitespace is legal in filenames. Parse command text only in
        # the command slot of a recognized launcher, never based on spelling.
        call = parents.get(user) if isinstance(user, ast.keyword) else user
        if (
            isinstance(call, ast.Call)
            and any(name.rsplit(".", 1)[-1] in _COMMANDS for name in aliases._names(call.func))
            and _arg(call, 0, "args", "command", "cmd") is top
        ):
            result.commands.append((directory, values[0]))
        else:
            entry = (directory.resolve(values[0]), FileAccess.READ)
            if entry not in result.accesses:
                result.accesses.append(entry)
    return result


def _template_literals(tree):
    """Each template literal with the whole path it is part of and the node that uses it."""
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and ".env." in node.value
        ):
            continue
        top = node
        while (parent := parents.get(top)) is not None and _joins(parent, top):
            top = parent
        yield node, top, parents


def _escaped(tree, directories):
    """Template literals that leave the code the tracker follows.

    Function bodies are read where they are defined, without their callers, so
    a literal passed to the script's own function, returned from one, kept on a
    class or bound after the function that reads it is never seen at the call
    that opens it. Treat each as a required input.
    """
    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    # Names a function reads, with the line of the function that reads them.
    reads = {}
    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(function):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    reads[node.id] = min(reads.get(node.id, function.lineno), function.lineno)
    found = []
    for node, top, parents in _template_literals(tree):
        user = parents.get(top)
        # cp(*["api/.env.example", ".env"]), cp(src="..."): look through the wrapping.
        while isinstance(user, (ast.List, ast.Tuple, ast.Set, ast.Starred, ast.keyword)):
            top, user = user, parents.get(user)
        escapes = False
        if isinstance(user, ast.Call):
            func = user.func
            callee = func.id if isinstance(func, ast.Name) else ""
            if isinstance(func, ast.Attribute) and getattr(func.value, "id", "") in ("self", "cls"):
                callee = func.attr
            escapes = callee in defined and top is not func
        elif isinstance(user, ast.Return):
            escapes = True
        elif isinstance(user, ast.comprehension):
            escapes = top is user.iter
        elif isinstance(user, (ast.Assign, ast.AnnAssign)):
            targets = user.targets if isinstance(user, ast.Assign) else [user.target]
            owner = parents.get(user)
            if isinstance(owner, ast.ClassDef) or any(
                isinstance(target, ast.Attribute) for target in targets
            ):
                escapes = True
            elif isinstance(owner, ast.Module):
                # SRC = "..." below the function that reads SRC.
                escapes = any(
                    isinstance(target, ast.Name) and reads.get(target.id, user.lineno) < user.lineno
                    for target in targets
                )
        if not escapes:
            continue
        values = PythonAccess()._values(_literal_root(node, parents))
        if len(values) != 1 or values[0] is None:
            raise ValueError("Unresolved Python template path.")
        statement = node
        while statement in parents and not isinstance(statement, ast.stmt):
            statement = parents[statement]
        for cwd in directories.get(statement.lineno, (Directory(),)):
            path = cwd.resolve(values[0])
            if path not in found:
                found.append(path)
    return found


def _literal_root(node, parents):
    top = node
    while (parent := parents.get(top)) is not None and _joins(parent, top):
        top = parent
    return top
