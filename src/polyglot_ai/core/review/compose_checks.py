"""Resolve literal Compose test commands locally. Never execute project configuration."""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import stat
from pathlib import Path

import yaml

from .loop_ship import ShipError

_SUFFIXES = (".yaml", ".yml")
_LIMIT = 512 * 1024


def _inside(root: Path, path: Path) -> Path:
    from polyglot_ai.core.file_safety import resolve_project_path

    return resolve_project_path(root, str(path))[0]


def _read(root, path):
    path = _inside(root, path)
    if not path.is_file() or path.stat().st_size > _LIMIT:
        raise ValueError("missing or oversized manifest")
    with path.open("rb") as stream:
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("oversized manifest")
    return raw.decode("utf-8-sig")


def _words(value):
    words = shlex.split(value) if isinstance(value, str) else value
    if not isinstance(words, list) or not all(
        isinstance(word, str) and re.fullmatch(r"[A-Za-z0-9_./:=@+-]+", word) for word in words
    ):
        return []
    return words


def _may_copy_package(context, src):
    """COPY merges a directory's immediate contents into the destination."""
    if any(ch in src for ch in "$*?[") or src.endswith("package.json"):
        return True
    try:
        source = _inside(context, context / src.lstrip("/"))
        mode = source.stat().st_mode
        if not stat.S_ISDIR(mode):
            return not stat.S_ISREG(mode)
        try:
            (source / "package.json").lstat()
        except FileNotFoundError:
            return False
        return True  # Includes symlinks, without following them.
    except OSError:
        return True  # Missing, outside the context or unreadable.


def _image_stage(root, context, build):
    """Follow local FROM aliases and select the requested stage, never a later CMD."""
    from .template_references import docker_headers

    if "dockerfile_inline" in build:
        return None
    dockerfile = build.get("dockerfile", "Dockerfile")
    text = _read(root, context / dockerfile)
    stages = {}
    selected = build.get("target")
    found = False
    cmd = []
    stage = None
    entrypoint = False
    custom_shell = False
    # Where the image runs, and where the build context's root was copied to.
    # package.json is only known to be the context's own when the two agree.
    workdir, copied = "/", {}
    for line in docker_headers(iter(text.splitlines()), []):
        if "<<" in line:
            return None
        parts = line.split(None, 1)
        if len(parts) != 2:
            return None
        instruction, value = parts[0].upper(), parts[1]
        if instruction == "FROM":
            source = re.fullmatch(r"(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", value, re.I)
            if not source:
                return None
            found = True
            parent, stage = source.groups()
            cmd, entrypoint, custom_shell, workdir, copied = stages.get(
                parent.lower(), ([], False, False, "/", {})
            )
            if stage:
                stage = stage.lower()
        elif instruction == "WORKDIR":
            workdir = posixpath.normpath(posixpath.join(workdir, value.strip().strip("\"'")))
        elif instruction in ("COPY", "ADD"):
            # Only infer root scripts from a known context-root copy. A
            # different package (including a subsequent overwrite) is ambiguous.
            operands = re.sub(r"^(?:--\S+\s+)+", "", value)
            words = json.loads(operands) if operands.startswith("[") else shlex.split(operands)
            if len(words) < 2 or not all(isinstance(w, str) for w in words):
                return None
            dest = posixpath.normpath(posixpath.join(workdir, words[-1]))
            named_package = posixpath.basename(dest) == "package.json"
            if named_package:
                dest = posixpath.dirname(dest)
            # Copy on write since a later stage may inherit this mapping.
            copied = copied.copy()
            for src in words[:-1]:
                src = posixpath.normpath(src)
                if src in (".", "package.json", "package*.json") and "--from" not in value:
                    copied[dest] = True
                elif "--from" in value or named_package or _may_copy_package(context, src):
                    copied[dest] = False
        elif instruction == "ENTRYPOINT":
            entrypoint = not re.fullmatch(r"\[\s*\]", value)
            cmd = []
        elif instruction == "SHELL":
            custom_shell = True
        elif instruction == "CMD":
            if value.startswith("["):
                cmd = _words(json.loads(value))
            else:
                cmd = [] if custom_shell else _words(value)
        if stage:
            stages[stage] = (cmd, entrypoint, custom_shell, workdir, copied)
    if selected:
        return stages.get(selected.lower())
    return (cmd, entrypoint, custom_shell, workdir, copied) if found else None


def _package_command(root, folder, words):
    """A script name alone says nothing about the suite it runs."""
    if words[:2] in (["npm", "run"], ["npm", "run-script"]) and len(words) == 3:
        name = words[2]
    elif words in (["npm", "test"], ["npm", "t"]):
        name = "test"
    else:
        return []
    package = json.loads(_read(root, folder / "package.json"))
    literal = package.get("scripts", {}).get(name)
    script = _words(literal) if isinstance(literal, str) else []
    if script[:1] in (["npm"], ["yarn"], ["bun"]) or (
        script[:1] == ["pnpm"] and script[1:2] != ["exec"]
    ):
        return []
    return script


def _service(root, start, files, name, explicit):
    manifests = _manifest_paths(root, start, files)
    if not manifests:
        # Preserve explicit runners in projects without local manifests.
        return explicit or []
    if len(manifests) > 1:
        # Multiple explicit files require a Compose merge. For a default
        # override, only trust a supplied command on an untouched service.
        if files or not explicit:
            return []
        extra = _manifest(root, manifests[1])
        if extra is None or name in extra.get("services", {}):
            return []
    manifest = manifests[0]
    doc = _manifest(root, manifest)
    if doc is None:
        return []
    spec = doc.get("services", {}).get(name)
    if spec is None:
        return explicit or []
    return _service_command(root, manifest, spec, explicit)


def _manifest(root, manifest):
    text = _read(root, manifest)
    # Alias-heavy documents and custom Compose tags require a real Compose evaluator.
    if any(isinstance(t, (yaml.tokens.AliasToken, yaml.tokens.TagToken)) for t in yaml.scan(text)):
        return None
    doc = yaml.safe_load(text)
    return doc if isinstance(doc, dict) and "include" not in doc else None


def _service_command(root, manifest, spec, explicit):
    if (
        not isinstance(spec, dict)
        or "extends" in spec
        or spec.get("entrypoint") not in (None, [], "")
    ):
        return []
    build = spec.get("build", {})
    if isinstance(build, str):
        build = {"context": build}
    context = build.get("context", ".")
    if "$" in context or "://" in context:
        return []
    folder = _inside(root, manifest.parent / context)
    command = spec.get("command")
    words = explicit or _words(command)
    # Clearing ENTRYPOINT removes the image default, but npm still needs
    # the selected stage's package mapping for a supplied script.
    inherited = spec.get("entrypoint") is None
    if "build" in spec and (inherited or words[:1] == ["npm"]):
        stage = _image_stage(root, folder, build)
        if stage is None or (inherited and stage[1]):
            return []
        if not explicit and command is None and inherited:
            words = stage[0]
        # The script is read from the context's package.json. Another file
        # decides what it runs when the Dockerfile copies the context root
        # somewhere the image does not run, or Compose moves the directory.
        _, _, _, workdir, copied = stage
        at_root = (
            not spec.get("volumes")
            and not spec.get("volumes_from")
            and "working_dir" not in spec
            and "$" not in workdir
            and (not copied or copied.get(workdir, False))
        )
    else:
        at_root = False
    if words[:1] == ["npm"] and (not explicit or "build" in spec):
        return _package_command(root, folder, words) if at_root else []
    return words


# The order Compose itself looks in (compose-go; measured with Compose 2.26).
_DEFAULT_FILES = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")
_OVERRIDE_FILES = (
    "compose.override.yml",
    "compose.override.yaml",
    "docker-compose.override.yml",
    "docker-compose.override.yaml",
)


def _project_name(text):
    """A folder name as Compose turns it into a project name."""
    return re.sub(r"[^a-z0-9_-]", "", str(text).lower()).lstrip("_-")


def _effective_name(manifests, docs):
    """The project name Compose gives a list of manifests, in its own order.

    The last manifest that declares ``name`` wins. With none, it is the
    folder of the first manifest. A name that needs interpolation, or a
    manifest that cannot be read here, is not known: ``ValueError``.
    """
    name = None
    for doc in docs:
        if doc is None:
            raise ValueError("manifest needs a real Compose evaluator")
        if "name" in doc:
            declared = doc["name"]
            if not isinstance(declared, str) or not declared or "$" in declared:
                raise ValueError("project name is not literal")
            name = declared
    return name or _project_name(manifests[0].parent.name)


def selected_files(cli_files, environment):
    """Return the effective file arguments, or None for an unresolved selection.

    Compose uses all command-line files in order, or the final COMPOSE_FILE
    binding. An empty list requests normal discovery. Never combine sources.
    """
    if cli_files:
        return list(cli_files) if all(f and f != "-" for f in cli_files) else None
    file = environment.get("COMPOSE_FILE")
    if file is None:
        return []
    separator = environment.get("COMPOSE_PATH_SEPARATOR")
    if "COMPOSE_PATH_SEPARATOR" not in environment and "-i" not in environment:
        separator = os.environ.get("COMPOSE_PATH_SEPARATOR")
    if (
        not file
        or file == "-"
        or Path(file).is_absolute()
        or any(c in file for c in ":;$")
        or (separator and separator in file)
    ):
        return None
    return [file]


def _manifest_paths(root, start, files):
    """One ordered manifest list for project names and service discovery.

    Explicit files replace default discovery. Otherwise take the first
    default in the nearest folder and only its first matching override.
    """
    if files:
        paths = [_inside(root, start / file) for file in files]
        if any(path.suffix not in _SUFFIXES for path in paths):
            raise ValueError("unsupported Compose manifest")
        return paths
    folder = start
    while True:
        base = next((folder / name for name in _DEFAULT_FILES if (folder / name).is_file()), None)
        if base or folder == root:
            break
        folder = folder.parent
    if not base:
        return []
    override = next((folder / name for name in _OVERRIDE_FILES if (folder / name).is_file()), None)
    return [base, override] if override else [base]


def _project_header(root, manifest):
    """Read only the project header, without expanding any service aliases.

    This can bind an unresolved runner to a project. It cannot establish
    local-stack eligibility or identify what a service actually runs.
    """
    node = yaml.compose(_read(root, manifest), Loader=yaml.SafeLoader)
    if not isinstance(node, yaml.MappingNode):
        return None
    header = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode) or key.value in ("<<", "include"):
            return None
        if key.value == "name":
            if (
                "name" in header
                or not isinstance(value, yaml.ScalarNode)
                or value.tag != "tag:yaml.org,2002:str"
            ):
                return None
            header["name"] = value.value
        elif key.value == "services" and isinstance(value, yaml.MappingNode):
            header["services"] = {}
    return header


def project_name(root, workdir, files=(), *, binding_only=False):
    """The effective Compose project name for a launch, or ``None`` when unknown.

    ``files`` are the manifests the launch selects, relative to the folder
    it starts in. With none, it is the project a plain ``docker compose``
    runs there. Every file must really be inside the project (no symlink,
    no ``..``) and be a readable manifest.
    """
    try:
        root = Path(root).resolve()
        start = _inside(root, root / workdir)
        manifests = _manifest_paths(root, start, files)
        if not manifests:
            return _project_name(start.name)
        read = _project_header if binding_only else _manifest
        docs = [read(root, manifest) for manifest in manifests]
        if files and not any(doc and isinstance(doc.get("services"), dict) for doc in docs):
            return None
        return _effective_name(manifests, docs) or None
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        RuntimeError,
        yaml.YAMLError,
        ShipError,
    ):
        return None


def local_stack(root, workdir, files):
    """Whether explicitly selected Compose files run this project's own stack.

    Decided by effective project identity, as Compose computes it: the
    selection must resolve to the same project name as a plain launch from
    the same folder. A local CI manifest passes exactly when it does.
    Anything that cannot be validated is not known to be this stack.
    """
    selected = project_name(root, workdir, files)
    return bool(selected) and selected == project_name(root, workdir)


def default_command(root, workdir, argv, *, environment=None):
    """Resolve a service default without running Compose."""
    return resolve_run(root, workdir, argv, environment=environment)


def resolve_run(root, workdir, argv, explicit=None, *, environment=None):
    """Validate both default and explicit commands against the same service."""
    environment = environment or {}
    if not root or not argv:
        return []
    argv = [posixpath.basename(argv[0]), *argv[1:]]
    if argv[:2] in (["docker", "compose"], ["podman", "compose"]):
        args = argv[2:]
    elif argv[0] in ("docker-compose", "podman-compose"):
        args = argv[1:]
    else:
        return []
    cli_files = []
    while args and args[0] != "run":
        key, eq, value = args[0].partition("=")
        if key not in ("-f", "--file", "--profile", "-p", "--project-name", "--env-file"):
            return []
        if not eq and len(args) < 2:
            return []
        value = value if eq else args[1]
        if key in ("-f", "--file"):
            cli_files.append(value)
        args = args[1 if eq else 2 :]
    if (
        not cli_files
        and "COMPOSE_FILE" not in environment
        and "-i" not in environment
        and os.environ.get("COMPOSE_FILE")
    ):
        return []
    files = selected_files(cli_files, environment)
    if (
        files is None
        or len(args) < 2
        or (
            not explicit
            and any(
                w not in ("--rm", "-T", "--build", "--no-deps", "--quiet-pull") for w in args[1:-1]
            )
        )
    ):
        return []
    if (
        explicit
        and explicit[0] == "npm"
        and any(w.partition("=")[0] in ("--workdir", "-w", "-v", "--volume") for w in args[1:-1])
    ):
        return []
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", args[-1]):
        return []
    try:
        root = Path(root).resolve()
        start = _inside(root, root / workdir)
        return _service(root, start, files, args[-1], explicit)
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        RuntimeError,
        yaml.YAMLError,
        ShipError,
    ):
        return []
