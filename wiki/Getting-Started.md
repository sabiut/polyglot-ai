# Getting Started

This page walks you through installing Polyglot AI, launching it for the
first time, configuring an AI provider, and opening your first project.

## Requirements

- **Python 3.11+** — the `.deb` is built for Python 3.11–3.14 and the
  `.rpm` for 3.11–3.15, which covers Debian 12 and 13, Ubuntu 24.04 and
  26.04, Fedora 43–45 and RHEL/AlmaLinux 10
- **Qt 6** (installed automatically via PyQt6)
- A terminal (bash, zsh, or fish) — only needed so the integrated terminal can use your preferred shell
- For AI chat, a supported ChatGPT, Claude or Google account, or an API key for OpenAI, Anthropic, Google or DeepSeek.
- Optional: `git`, `gh`, `docker`, `kubectl`, `pytest`, the [AWS CLI](AWS), a database client. Panels that need these will tell you when they're missing.

## Install

### From the package repository (recommended on Debian/Ubuntu/Fedora)

Register the repo once and every future release arrives through your
normal system updates (`apt upgrade` / `dnf upgrade`). The one-line
setup commands are in
[packaging/INSTALL.md](https://github.com/sabiut/polyglot-ai/blob/main/packaging/INSTALL.md).
This route also installs the desktop entry, icon, and system
dependencies.

### With pipx (any Linux)

Polyglot AI is on [PyPI](https://pypi.org/project/polyglot-ai/).
[`pipx`](https://pipx.pypa.io/) installs it in its own isolated venv and
puts the `polyglot-ai` command on your `PATH`:

```bash
pipx install polyglot-ai
```

Upgrade later with `pipx upgrade polyglot-ai`. (A bare `pip install`
fails on modern distros because of PEP 668's
`externally-managed-environment` marker — pipx is the friendly path.)

### From a release download

Grab a `.deb`, `.rpm`, `.AppImage`, or `.whl` from the
[Releases page](https://github.com/sabiut/polyglot-ai/releases).

```bash
sudo apt install ./polyglot-ai_*.deb      # Debian / Ubuntu
sudo dnf install ./polyglot-ai-*.rpm      # Fedora / RHEL
```

Use `apt` and `dnf` rather than `dpkg -i` or `rpm -i`: they also install
the system libraries the app needs, and Fedora 45's `rpm` refuses a
downloaded package ("does not verify: no signature").

Both packages carry their own Python dependencies, at the exact versions
each release is tested with, so installing needs no internet access —
only the system libraries come from your distribution's repositories.
If your Python version isn't one the package was built for, the
installer says so and downloads the dependencies from PyPI instead.

The AppImage runs on any Linux with no install at all:

```bash
chmod +x Polyglot_AI-*.AppImage && ./Polyglot_AI-*.AppImage
```

### From source (for development)

Clone the repo and install in a virtualenv:

```bash
git clone https://github.com/sabiut/polyglot-ai.git
cd polyglot-ai
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

> The project uses `pyproject.toml` with an entry point called `polyglot-ai`.
> After `pip install -e .` the command is on your `PATH` inside the venv.

### Alternative: Nix devshell

If you have [Nix](https://nixos.org/download.html) with flakes enabled,
the repo ships a `flake.nix` with everything wired up — Qt6, Python 3.11,
Node.js (for `npx` MCP servers), `uv` (for `uvx`), `ruff`, `pre-commit`,
`gh`, and the project itself in editable mode:

```bash
git clone https://github.com/sabiut/polyglot-ai.git
cd polyglot-ai
nix develop          # drops you into a fully-set-up shell
polyglot-ai          # launches the app
```

The first `nix develop` creates `.venv` and runs `pip install -e ".[dev]"`
once. Later shells reuse it. With [direnv](https://direnv.net) +
[nix-direnv](https://github.com/nix-community/nix-direnv) the shell
auto-activates on `cd` (the repo includes an `.envrc`).

## Launch

With a package or pipx install, launch from your app menu or run:

```bash
polyglot-ai
```

For a source install, from the project root:

```bash
.venv/bin/polyglot-ai
```

or equivalently:

```bash
.venv/bin/python -m polyglot_ai
```

The first launch creates the app's config directory at
`~/.config/polyglot-ai/` (containing the main database, the task database,
settings, and audit log).

## First-run onboarding

The onboarding wizard lets you sign in with ChatGPT or Claude, enter an API key, or skip setup. For a Google account, skip this step and use **Sign in with Google** under **Settings → Accounts**.

Polyglot stores API keys in your OS keyring. If keys disappear after a restart, check that a keyring service such as GNOME Keyring or KWallet is available and unlocked.

## Set up an AI provider

Open **Settings → Accounts** (`Ctrl+,`). Pick any of these connections, or configure several so you can switch between them.

| To use | In Accounts | What you need |
| --- | --- | --- |
| OpenAI (Subscription) | **Sign in with ChatGPT** | ChatGPT account with access, Node.js and `npx` |
| Claude (Subscription) | **Sign in with Claude** | Claude account with access and an up-to-date Claude Code CLI |
| Gemini (Google account) | **Sign in with Google** | Antigravity CLI (`agy`), Bubblewrap and xdg-dbus-proxy on Linux |
| OpenAI, Anthropic, Google (Gemini) or DeepSeek by API key | Paste the key in **API Keys (Pay-as-you-go)**, click **Test**, then **Save Changes** | An API key with model access and available credit |

Follow the sign-in prompts. Google sign-in offers to install Antigravity if missing. See [CLI setup](Settings-and-Shortcuts#cli-access-and-privacy) for sandbox dependencies.

**Connection Status → Check** sends a short test message. A successful sign-in alone does not establish that the account has model access or quota. A check can use API credit. **Refresh models** updates the list without sending a chat message.

## Pick a model

Open Chat with `Ctrl+Shift+A`, then press `Ctrl+Alt+M`. Search for the provider or model and select its row. Check the billing label if you connected both an account and a key. Star a model to make it the default for new conversations.

To try another provider, reopen the picker and choose its model before sending the next message. Earlier conversation content may go to the new provider. See [switching mid-conversation](Chat#switching-model-mid-conversation).

For infrastructure work, open [AWS](AWS) with `Ctrl+Shift+W`. AWS uses your local CLI profile independently of your AI sign-in.

## Open a project

**File → Open Project** → pick a folder.

When you open a project:

- The **File Explorer** roots itself at the folder.
- The **Search** panel indexes it (shows a progress bar in the status bar).
- **Git**, **Tests**, **CI/CD** panels scope themselves to the repo.
- The **Task Manager** switches to that project's task list and
  auto-activates the most recent ACTIVE/PLANNING/REVIEW task, if any.
- The **Terminal** restarts in the project directory.
- `session.last_project` is saved so next launch auto-restores it.

You can switch projects at any time without restarting the app — everything
re-scopes on the fly.

## Your first chat

1. Press `Ctrl+Shift+A` to show the chat panel (it's open by default).
2. Pick a model with `Ctrl+Alt+M`.
3. Type a message. Use `@` to reference a file in your project —
   autocomplete appears as you type.
4. Drag-and-drop a file from your OS file manager onto the chat to attach
   it.
5. Press `Enter` to send. Stop a stream in progress with the red stop button.

The AI has access to a set of built-in tools (file read/write, run
commands in a sandbox, search, git, etc.), plus any MCP tools you have
connected. It will ask for approval before running destructive actions.

## Your first task

Press `Ctrl+Shift+J` to open the **Tasks** sidebar, then click **+**:

- **Kind**: what you're doing (Feature, Bugfix, Incident, Refactor, Explore, Chore).
- **Title**: one line, e.g. "Add CSV export to user reports".
- **Description**: optional. Fed into the system prompt so the AI has context.

See **[Tasks and Today](Tasks-and-Today)** for the full workflow.

## What's next?

- Learn the chat panel in detail: **[Chat](Chat)**
- Wire up git: **[Git and PRs](Git-and-PR)**
- Run your test suite from the app: **[Tests](Tests-and-Review#tests)**
- Set up automatic code review: **[Review](Tests-and-Review#review)**
