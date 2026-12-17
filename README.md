# Polyglot AI

AI-powered coding assistant for Linux — multi-provider desktop IDE with OpenAI, Anthropic, Google, and DeepSeek support.

![Polyglot AI Screenshot](docs/images/screenshot.png)

## Features

### Core
- **Multi-provider AI chat** — OpenAI, Anthropic (Claude), Google (Gemini), DeepSeek with streaming responses
- **Integrated code editor** — Syntax highlighting via QScintilla, multi-tab editing
- **Multi-folder explorer** — add extra folders beside the project (File → Add Folder to Explorer…), each with its own collapsible tree; dotfiles shown by default with a one-click toggle
- **Inline diagnostics** — ruff lints Python as you type (JSON/YAML parse errors too): squiggles, hover messages, a problems count in the status bar, F8 to jump, right-click "Fix with AI" or apply ruff's auto-fixes
- **Built-in terminal** — Full PTY terminal with mouse text selection, copy/paste, right-click context menu, and one-click SSH sessions (recent targets + `~/.ssh/config` aliases)
- **Per-project chat history** — the conversation sidebar shows the current project's chats by default, with an "All projects" toggle
- **AI tool calling** — File read/write/search, shell execution, git operations
- **Command palette** — Quick actions with Ctrl+Shift+P
- **Plan mode** — Structured step-by-step development plans
- **Prompt templates** — Built-in templates for code review, debugging, refactoring
- **RAG indexing** — TF-IDF project indexer for context-aware responses
- **Inline completions** — AI-powered code suggestions
- **Token usage dashboard** — Track costs across providers
- **Session restore & branching** — Save workspace state, fork conversations

### Workflows
- **18 built-in workflows** — Repeatable multi-step AI automations in YAML
- **QA & Testing** — verify-deploy, reproduce-bug, record-test, record-test-interactive
- **Record Test Interactive** — Click through a site while Playwright records, AI hardens the code with 10 rules (resilient selectors, smart waits, assertions), auto-validates and fixes failures up to 3x
- **DevOps** — infra-health-check, incident-response, pre-deploy-check, resource-optimization
- **Security & Database** — security-audit, db-migration-check
- **Build Infrastructure** — Architecture-first infra copilot: analyze project → propose architecture → generate Terraform → CI/CD → validate → plan → deploy
- **Custom workflows** — Create your own in `.polyglot/workflows/` with YAML
- **Autonomous execution** — Workflows run without asking permission; the user approved by launching

### Code review
- **Diff review** — AI-powered review of working changes, staged changes, or branch-vs-main
- **IaC security scans** — One-click security reviews for:
  - Terraform (`.tf`, `.tfvars`, `.hcl`)
  - Kubernetes manifests (real YAML parsing, not substring matching)
  - Dockerfiles and Docker Compose
  - Helm charts (Chart.yaml, values.yaml, templates)
  - Frontend Design Audit
- **Structured findings** — Severity, category, file:line, suggested fix
- **Copy results** — Export full review as formatted Markdown

### DevOps panels
- **Git panel** — Branch view, staging, commits
- **CI/CD panel** — GitHub Actions workflow runs, job status, live log streaming
- **Docker panel** — Containers, images, logs, start/stop/restart/remove with approval
- **Kubernetes panel** — Pods, deployments, services, logs, scale/delete/apply with approval
- **AWS panel** — EC2, Lambda, ECS, EKS, ECR, S3, RDS, DynamoDB, VPCs, subnets, load balancers, target groups, security groups, SQS, SNS, CloudFormation and CloudWatch alarms at a glance via your own `aws` CLI, with readable details and one-click AWS Console links; CloudWatch log tail, invoke/start/stop with confirmation, connect to EC2 over SSH or Session Manager in the terminal, and AI tools that run read-only calls freely and gate anything mutating behind approval
- **Database panel** — Direct PostgreSQL / MySQL / MariaDB / SQL Server / Oracle / SQLite connections (including Amazon RDS and Aurora, through an SSH or Session Manager tunnel if needed) with schema explorer and SQL runner

### MCP (Model Context Protocol)
- **Built-in MCP marketplace** — One-click install of Filesystem, Git, Memory, GitHub, Fetch, Sequential Thinking, Playwright, GitLab, MySQL, and more
- **Smart defaults** — On first run, Polyglot AI auto-seeds `sequential-thinking` (no-auth) so deep reasoning works out of the box; `memory`, `fetch` and the rest are one click away. MCP tools ask before running unless you mark a server as trusted
- **MCP sidebar** — Live connection status, tool counts, inline connect/disconnect, search filter
- **Sequential-thinking integration** — When the tool is available, the AI is prompted to reason step-by-step on complex tasks

## Documentation

Full documentation is available on the **[Polyglot AI Wiki](https://github.com/sabiut/polyglot-ai/wiki)** — getting started, chat, workflows, MCP servers, review, DevOps panels, settings, and more.

## Install

### From the package repository (automatic updates)

Register the repo once and future releases arrive via `apt upgrade` /
`dnf upgrade` — see [packaging/INSTALL.md](packaging/INSTALL.md) for
the one-line setup commands.

### From PyPI

Polyglot AI is on [PyPI](https://pypi.org/project/polyglot-ai/); the
recommended installer is [`pipx`](https://pipx.pypa.io/), which isolates
the app in its own venv and puts `polyglot-ai` on your `PATH`:

```bash
pipx install polyglot-ai
```

Upgrade later with `pipx upgrade polyglot-ai`. On Debian/Ubuntu the
`.deb` route above is still preferred — it adds the desktop entry, icon,
and apt-managed system dependencies the wheel can't provide.

### From release

Download the latest release from [Releases](https://github.com/sabiut/polyglot-ai/releases):

| Format | Platform | Install |
|--------|----------|---------|
| `.deb` | Ubuntu/Debian | `sudo apt install ./polyglot-ai_*.deb` |
| `.rpm` | Fedora/RHEL | `sudo dnf install ./polyglot-ai-*.rpm` |
| `.AppImage` | Any Linux | `chmod +x Polyglot_AI-*.AppImage && ./Polyglot_AI-*.AppImage` |
| `.whl` | pip (pipx recommended) | `pipx install polyglot_ai-*.whl` |

> **Use `apt` and `dnf`, not `dpkg -i` / `rpm -i`:** they also install the
> system libraries the app needs, and Fedora 45's `rpm` refuses a
> downloaded package outright ("does not verify: no signature"). Both
> packages carry their Python dependencies, so the install itself needs no
> internet access.

> **Note on the wheel install:** modern distros (Ubuntu 23.04+, Fedora 38+,
> Debian 12+) ship Python with PEP 668's `externally-managed-environment`
> marker, so a bare `pip install` errors with a hint to use a venv or
> [`pipx`](https://pipx.pypa.io/). Installing from PyPI (above) is simpler
> than downloading the wheel by hand.

### From source

```bash
git clone https://github.com/sabiut/polyglot-ai.git
cd polyglot-ai
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
polyglot-ai
```

### With Nix (devshell)

If you have [Nix](https://nixos.org/download.html) with flakes enabled,
you don't need to install Python, Qt, or any system libraries manually:

```bash
git clone https://github.com/sabiut/polyglot-ai.git
cd polyglot-ai
nix develop          # drops you into a shell with everything ready
polyglot-ai          # launches the app
```

The first `nix develop` creates a `.venv` and runs `pip install -e ".[dev]"`
inside it, using Qt6 / asyncpg / aiomysql from nixpkgs and the rest from
PyPI. Subsequent shells reuse the venv. If you use [direnv](https://direnv.net)
with [nix-direnv](https://github.com/nix-community/nix-direnv), the shell
auto-activates on `cd` thanks to the included `.envrc`.

## Configuration

1. Launch the app and open **Settings** (gear icon)
2. Add your API key for at least one provider:
   - OpenAI API key
   - Anthropic API key
   - Google AI API key
   - DeepSeek API key
3. Or sign in with your existing subscription (OpenAI/Claude) or Google account (Gemini)

For Claude subscription chat, install an up-to-date Claude Code CLI and use
**Sign in with Claude**. Select **Claude (Subscription)** in the model picker;
it lists the models your plan includes. Replies stream in as they are written.
Plan mode, Agent mode, web search and the file, shell and git tools all work
on this route: Claude Code is shown Polyglot's tools but runs none of them.
When the model asks for one, Polyglot runs it itself, with the same approvals
as for any other model, and Claude Code's own tools, settings, skills and MCP
servers stay switched off. Image attachments are the one thing this route
can't take; for those, select the separately billed **Anthropic** API-key
entry. Disconnecting in Polyglot leaves Claude Code signed in.

For Gemini on a Google account (free, Google AI Plus, Pro or Ultra), use
**Sign in with Google**. It runs through Google's Antigravity CLI; if that isn't
installed the button offers to install it for you: it downloads Google's
install script in full over HTTPS, checks the file format, then runs it.
For manual installation, follow the [terminal instructions](wiki/Troubleshooting-FAQ.md#sign-in-with-google-says-the-antigravity-cli-is-not-found).
Select **Gemini (Google account)** in the model
picker. Plan mode, Agent mode, web search and the file, shell and git tools work
on this route too; image attachments are the one thing it can't take. The CLI
runs in a sandbox, which needs Bubblewrap and
xdg-dbus-proxy. The `.deb` and `.rpm` packages install both; with the AppImage
or a pip install, add them yourself (`sudo apt install bubblewrap xdg-dbus-proxy`
on Debian or Ubuntu).

What the sandboxed CLI can reach: Google over the network, the desktop keyring
through a filtered proxy (that is where your Google sign-in is held), and one
read-only marker file from `~/.gemini` that tells it a sign-in exists. It gets a
temporary home, no project folder, and nothing from your real home that it can
write to. Tool permissions are denied, Polyglot's own tools included: the CLI is
only told that they exist (by a listing on a local port, open for the length of
the request and answering only that request's token). When the model asks for
one, the CLI refuses as it refuses everything else; Polyglot reads the refused
request from the CLI's output, stops the CLI, and runs the tool itself with the
same approvals as for any other model. Because its home is temporary, chats sent
this way are not added to Antigravity's own history (`agy conversations list`),
and the CLI's logs and cache for the run are discarded when it exits. Google
still receives the conversation, as with any provider.

Hidden-model records are kept per Google account. The account is read from
`agy login --status`; only a hash of the address is stored. If your system
cannot start the sandbox, use the Google API-key entry. That entry also
supports tool calls and images.

**Settings → AI → Project context** controls automatic source selection.
Use Smart for normal work, Minimal for the editor, Deep for related modules
or Off to omit automatic project data. Deep combines code search with
local MiniLM embeddings. Its first use downloads about 24 MB of verified
model files from Hugging Face. No code or queries are sent for embedding.
Search continues while the neural index builds in the background. Click **Context** beside the model
to inspect the previous request's estimated input and files. With a draft
in the input, expand the details to preview automatic context locally.

**Settings → Accounts → Connection Status** shows every provider that is set
up, the plan and how many models the account has, and a **Check** button that
signs in and sends one short test message, so "signed in" and "chat works" are
reported separately.

## Requirements

### Core
- Python 3.11+
- Linux (X11 or Wayland) — the supported platform
- Qt 6.6+

### Platform support
| Platform | Status | How to install |
|---|---|---|
| Linux | Supported — packages, AppImage, apt/dnf repos, pipx | see [Install](#install) |
| macOS | Experimental — no native installer yet | `pipx install polyglot-ai` (needs Python 3.11+) |
| Windows | Experimental — no native installer yet; the built-in terminal is disabled (no POSIX pty) | `pipx install polyglot-ai` |

On macOS and Windows the app keeps its data under the platform's usual per-user location (`~/Library/Application Support/polyglot-ai`, `%LOCALAPPDATA%\polyglot-ai`). CI runs an informational smoke job on both so portability regressions are visible; native `.dmg` / `.msi` builds are planned but not there yet.

### Optional runtimes for MCP servers
Most MCP servers are distributed as Node.js or Python packages. Install whichever runtimes you need for the servers you want to use:

| Runtime | Install | Used by |
|---|---|---|
| **Node.js 20+** (`npx`) | [nodejs.org](https://nodejs.org/) or `sudo apt install nodejs npm` | sequential-thinking, memory, filesystem, github, gitlab, playwright, mysql |
| **uv** (`uvx`) | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | fetch, git |

If either runtime is missing, the corresponding MCP servers simply fail to connect — the rest still work. The default seeded on first run (`sequential-thinking`) needs `npx`.

### Optional CLIs for DevOps panels
These are only needed if you want to use the corresponding panel:

| Tool | Install | Panel |
|---|---|---|
| `git` | system package | Git panel, CI/CD panel |
| `gh` (GitHub CLI) | [cli.github.com](https://cli.github.com/) | CI/CD panel (GitHub Actions) |
| `docker` | [docs.docker.com](https://docs.docker.com/engine/install/) | Docker panel |
| `kubectl` | [kubernetes.io/docs/tasks/tools](https://kubernetes.io/docs/tasks/tools/) | Kubernetes panel |
| `aws` | [aws.amazon.com/cli](https://aws.amazon.com/cli/) | AWS panel and `aws_cli` AI tool |
| `arduino-cli` | [arduino.github.io/arduino-cli](https://arduino.github.io/arduino-cli/latest/installation/) | Arduino panel (C++ build & upload) |
| `mpremote` | `pip install --user mpremote` | Arduino panel (MicroPython upload) |

## Linux notes

- **GNOME on Wayland — system tray icon won't appear** unless the
  AppIndicator extension is installed and enabled. The app runs
  normally either way; only the tray icon is affected. Install with:

  ```bash
  sudo apt install gnome-shell-extension-appindicator   # Debian/Ubuntu
  sudo dnf install gnome-shell-extension-appindicator   # Fedora
  ```

  Then enable it in the GNOME *Extensions* app and log out / back in.

- **Arduino uploads need `dialout` group membership** — without it,
  flashing a board fails with a permission-denied error on `/dev/ttyUSB*`.

  ```bash
  sudo usermod -aG dialout $USER
  # then log out and back in
  ```

- **AppImage on Ubuntu 22.04+ / Fedora 36+** needs `libfuse2`
  (or `fuse-libs` on Fedora) since modern distros no longer ship it
  by default. See [packaging/INSTALL.md](packaging/INSTALL.md) for the
  full distro-specific guide.

## License

LGPL-3.0-or-later

## Acknowledgements

[![OSS hosting by Cloudsmith](https://img.shields.io/badge/OSS%20hosting%20by-cloudsmith-blue?logo=cloudsmith&style=flat-square)](https://cloudsmith.com)

Package repository hosting is graciously provided by
[Cloudsmith](https://cloudsmith.com). Cloudsmith is the only
fully hosted, cloud-native, universal package management solution
that enables your organization to create, store and share packages
in any format, to any place, with total confidence.
