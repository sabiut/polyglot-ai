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

_NAMES = ("compose", "docker-compose")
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


def _service(root, start, file, name, explicit):
    if file:
        manifest = _inside(root, start / file)
        if manifest.suffix not in _SUFFIXES:
            return []
    else:
        folder = start
        while True:
            files = [
                folder / (base + ext)
                for base in _NAMES
                for ext in _SUFFIXES
                if (folder / (base + ext)).exists()
            ]
            if files or folder == root:
                break
            folder = folder.parent
        if not files:
            # Preserve explicit runners in projects without local manifests.
            return explicit or []
        if len(files) != 1:
            return []
        for base in _NAMES:
            for ext in _SUFFIXES:
                override = folder / (base + ".override" + ext)
                if override.exists():
                    if not explicit:
                        return []
                    extra = _manifest(root, override)
                    if extra is None or name in extra.get("services", {}):
                        return []
        manifest = files[0]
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


def default_command(root, workdir, argv, *, environment=None):
    """Resolve a service default without running Compose."""
    return resolve_run(root, workdir, argv, environment=environment)


def resolve_run(root, workdir, argv, explicit=None, *, environment=None):
    """Validate both default and explicit commands against the same service."""
    environment = environment or {}
    if not root or not argv:
        return []
    if (
        "COMPOSE_FILE" not in environment
        and "-i" not in environment
        and os.environ.get("COMPOSE_FILE")
    ):
        return []
    argv = [posixpath.basename(argv[0]), *argv[1:]]
    if argv[:2] in (["docker", "compose"], ["podman", "compose"]):
        args = argv[2:]
    elif argv[0] in ("docker-compose", "podman-compose"):
        args = argv[1:]
    else:
        return []
    # Resolve a single literal selector relative to the invocation directory.
    # Keep the original argv for fingerprinting. Multiple sources need Compose.
    file = environment.get("COMPOSE_FILE")
    if file is not None:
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
            return []
    while args and args[0] != "run":
        key, eq, value = args[0].partition("=")
        if key not in ("-f", "--file", "--profile", "-p", "--project-name", "--env-file"):
            return []
        if not eq and len(args) < 2:
            return []
        value = value if eq else args[1]
        if key in ("-f", "--file"):
            if file is not None or not value or value == "-":
                return []
            file = value
        args = args[1 if eq else 2 :]
    if len(args) < 2 or (
        not explicit
        and any(w not in ("--rm", "-T", "--build", "--no-deps", "--quiet-pull") for w in args[1:-1])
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
        return _service(root, start, file, args[-1], explicit)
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
