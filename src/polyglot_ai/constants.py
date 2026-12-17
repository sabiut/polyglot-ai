import os
import sys
from pathlib import Path

from polyglot_ai import __version__

APP_NAME = "Polyglot AI"
APP_ID = "io.github.sabiut.polyglotai"
APP_VERSION = __version__

# Platform. Linux is the supported platform; macOS and Windows are
# experimental (pipx install) — see README "Platform support".
IS_LINUX = sys.platform.startswith("linux")
IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"


def default_data_dir(platform: str = sys.platform, env: dict | None = None) -> Path:
    """Per-user data directory for this platform.

    POLYGLOT_AI_DATA_DIR overrides it everywhere — for startup
    benchmarks and for running a second, isolated copy alongside the
    installed app (database, logs and the single-instance lock all
    live under it).
    """
    env = os.environ if env is None else env
    override = env.get("POLYGLOT_AI_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if platform == "win32":
        base = env.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "polyglot-ai"
    if platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "polyglot-ai"
    xdg = env.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "polyglot-ai"


# Directories
DATA_DIR = default_data_dir()
LOG_DIR = DATA_DIR / "logs"
DB_PATH = DATA_DIR / "polyglot.db"

# Legacy directories (for migration from Codex Desktop)
LEGACY_DATA_DIR = Path.home() / ".local" / "share" / "codex-desktop"
LEGACY_CONFIG_DIR = Path.home() / ".config" / "codex-desktop"

# Limits
COMMAND_TIMEOUT = 30  # seconds

# Event names — AI
EVT_AI_STREAM_CHUNK = "ai:stream_chunk"
EVT_AI_STREAM_DONE = "ai:stream_done"
EVT_AI_ERROR = "ai:error"
# The set of models on offer changed: a provider signed in or out, or a
# model turned out not to be on the account.
EVT_AI_MODELS_CHANGED = "ai:models_changed"

# Event names — Files
EVT_FILE_SAVED = "file:saved"
EVT_FILE_CHANGED = "file:changed"
EVT_FILE_CREATED = "file:created"
EVT_FILE_DELETED = "file:deleted"

# Event names — Project
EVT_PROJECT_OPENED = "project:opened"
EVT_PROJECT_CLOSED = "project:closed"

# Event names — Terminal
EVT_TERMINAL_OUTPUT = "terminal:output"
EVT_TERMINAL_EXITED = "terminal:exited"

# Event names — Approval

# Event names — Git
EVT_GIT_COMMITTED = "git:committed"

# Event names — Conversation

# Event names — Indexing
EVT_INDEX_READY = "index:ready"

# Keyring
KEYRING_SERVICE = "polyglot-ai"
LEGACY_KEYRING_SERVICE = "codex-desktop"

# Sandbox — allowed shell commands (union of both tiers)
# Read-only commands can run without approval.
# Dangerous commands ALWAYS require explicit user approval.
SAFE_COMMANDS = frozenset(
    {
        "ls",
        "cat",
        "grep",
        "find",
        "head",
        "tail",
        "wc",
        "sort",
        "uniq",
        "diff",
        "tree",
        "echo",
        "printf",
        "git",  # read-only git subcommands; commits need approval via tool
    }
)

DANGEROUS_COMMANDS = frozenset(
    {
        "python",
        "python3",
        "pip",
        "pip3",
        "node",
        "npm",
        "npx",
        "cargo",
        "rustc",
        "make",
        "cmake",
        "mkdir",
        "touch",
        "cp",
        "mv",
        "rm",
        "sed",
        "awk",
        "tee",
    }
)

ALLOWED_COMMANDS = SAFE_COMMANDS | DANGEROUS_COMMANDS

# File extensions recognized as source code
CODE_EXTENSIONS = frozenset(
    {
        ".py",
        ".pyw",
        ".js",
        ".mjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".java",
        ".go",
        ".rs",
        ".c",
        ".cpp",
        ".cxx",
        ".cc",
        ".h",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".kt",
        ".scala",
        ".dart",
        ".lua",
        ".r",
        ".m",
        ".sh",
        ".bash",
        ".zsh",
        ".sql",
        ".html",
        ".htm",
        ".css",
        ".scss",
        ".xml",
        ".svg",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".cfg",
        ".ini",
        ".md",
        ".markdown",
        ".txt",
        ".env.example",
        ".gitignore",
        ".dockerignore",
        "Dockerfile",
        "Makefile",
        "CMakeLists.txt",
        # DevOps / IaC
        ".tf",
        ".tfvars",
        ".hcl",
        ".j2",
        ".jinja2",
        "Chart.yaml",
        "values.yaml",
        "dbt_project.yml",
    }
)

# Directories to skip when walking project trees
SKIP_DIRS = frozenset(
    {
        ".git",
        ".svn",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".eggs",
        ".tox",
        ".nox",
        "target",
        "bin",
        "obj",
        ".next",
        ".nuxt",
        ".idea",
        ".vscode",
        ".polyglot-backups",  # code_applier backup files — may contain old secrets
    }
)

# Max file size for indexing / context inclusion (bytes)
MAX_FILE_SIZE = 50_000

BLOCKED_PATTERNS = frozenset(
    {
        "sudo",
        "rm -rf /",
        "rm -rf /*",
        "curl|bash",
        "curl|sh",
        "wget|bash",
        "wget|sh",
        "chmod 777",
        "dd if=",
        "mkfs",
        ":(){",  # fork bomb
        "shutdown",
        "reboot",
        "poweroff",
        "init 0",
        "init 6",
    }
)
