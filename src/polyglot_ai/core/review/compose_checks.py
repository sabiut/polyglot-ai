"""Resolve literal Compose test commands locally. Never execute project configuration."""

from __future__ import annotations

import json
import os
import re
import shlex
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
            cmd, entrypoint, custom_shell = stages.get(parent.lower(), ([], False, False))
            if stage:
                stage = stage.lower()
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
            stages[stage] = (cmd, entrypoint, custom_shell)
    if selected:
        return stages.get(selected.lower())
    return (cmd, entrypoint, custom_shell) if found else None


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


def _service(root, start, file, name):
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
        if len(files) != 1 or any(
            (folder / (base + ".override" + ext)).exists() for base in _NAMES for ext in _SUFFIXES
        ):
            return []
        manifest = files[0]
    text = _read(root, manifest)
    # Alias-heavy documents and custom Compose tags require a real Compose evaluator.
    if any(isinstance(t, (yaml.tokens.AliasToken, yaml.tokens.TagToken)) for t in yaml.scan(text)):
        return []
    doc = yaml.safe_load(text)
    if not isinstance(doc, dict) or "include" in doc:
        return []
    spec = doc.get("services", {}).get(name)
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
    # Compose command replaces CMD, but still supplies arguments to ENTRYPOINT.
    if "build" in spec and spec.get("entrypoint") is None:
        stage = _image_stage(root, folder, build)
        if stage is None or stage[1]:
            return []
        words = stage[0] if command is None else _words(command)
    else:
        words = _words(command)
    if words[:1] == ["npm"]:
        return _package_command(root, folder, words) if "build" in spec else []
    return words


def default_command(root, workdir, argv):
    """Resolve only a single attached Compose run with no explicit command."""
    if not root or not argv or os.environ.get("COMPOSE_FILE"):
        return []
    if argv[:2] in (["docker", "compose"], ["podman", "compose"]):
        args = argv[2:]
    elif argv[0] in ("docker-compose", "podman-compose"):
        args = argv[1:]
    else:
        return []
    file = None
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
    if len(args) < 2 or any(
        w not in ("--rm", "-T", "--build", "--no-deps", "--quiet-pull") for w in args[1:-1]
    ):
        return []
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", args[-1]):
        return []
    try:
        root = Path(root).resolve()
        start = _inside(root, root / workdir)
        return _service(root, start, file, args[-1])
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
