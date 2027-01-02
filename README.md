# Polyglot AI

Polyglot AI is a Linux desktop AI coding app where two models work on a task together. One builds, the other reviews, and the first fixes what the reviewer finds. They take turns until the reviewer approves, or the loop stops and tells you why.

Before a loop is approved, a [security check](wiki/Chat.md#security-check) looks for leaked keys and, when the changes touch areas like login or queries, asks the reviewer to look for security problems.

Choose the builder and reviewer from OpenAI, Claude, Gemini and DeepSeek. You can also switch models mid-conversation, and inspect the AWS resources your code runs on without leaving the project.

[Install](#install) · [Review loop](wiki/Chat.md#review-loop) · [Connect and switch providers](#connect-and-switch-ai-providers) · [Explore AWS](#aws-panel) · [User guide](https://sabiut.github.io/polyglot-ai/) · [Releases](https://github.com/sabiut/polyglot-ai/releases)

![Polyglot AI showing the report of a finished review loop, with its verification results and security check](docs/images/screenshot.png)

## Connect and switch AI providers

Open **Settings → Accounts** (`Ctrl+,`). You can connect several providers at once. An API key is optional when you sign in with a supported account.

| Provider | Account sign-in | API key entry |
| --- | --- | --- |
| OpenAI | **Sign in with ChatGPT** → **OpenAI (Subscription)**. Requires Node.js and `npx`. | OpenAI |
| Anthropic | **Sign in with Claude** → **Claude (Subscription)**. Requires a recent Claude Code CLI. | Anthropic |
| Google | **Sign in with Google** → **Gemini (Google account)**. Settings can install the Antigravity CLI (`agy`) on Linux. | Google (Gemini) |
| DeepSeek | API key only | DeepSeek |

1. Sign in, or paste a key under **API Keys (Pay-as-you-go)** and click **Save Changes**. **Connection Status → Check** sends a short test message and may use credits.
2. In Chat, press `Ctrl+Alt+M` and select a provider and model. Check the **API key** or **Subscription** label when the same model appears twice.
3. To switch, open the picker again before your next message. The conversation continues, so the new provider can receive earlier messages and selected project context. Choose **+ New** for a separate conversation.

**Changing Google accounts (from 0.18.36)?** Choose **Use a different account…** in Settings. This signs Antigravity out across the computer, including the terminal. **Disconnect** only stops Polyglot AI from using that sign-in.

See [account setup and CLI requirements](#configuration) and [model selection](wiki/Chat.md#providers-and-models).

## AWS panel

Open **View → AWS** (`Ctrl+Shift+W`). Polyglot uses your installed AWS CLI. Choose a profile and region, check the displayed account ID and role, then select a resource to see its summary and CLI output.

**First time using AWS?** Choose **Sign in with AWS Console**, **Set up AWS SSO** or **Configure access keys**. [Guided setup](wiki/AWS.md#connect-your-account) shows the command and opens a separate terminal for the AWS CLI. After setup, Polyglot verifies the selected profile and loads its resources. Keep credentials and browser codes out of chat.

Choose **Connection → Add AWS account** to create another local profile or **Manage profiles** to switch or update one. An update requires confirmation. Use a different profile name when changing sign-in methods. If your Console session expires, choose **Sign in again**. Polyglot checks the original account and role settings before reconnecting.

Use **Expand resources** beside Refresh to open the live tree and details side by side. After resources load, choose [**Costs and usage**](wiki/AWS.md#costs-and-usage) to review spending by service, AWS idle recommendations and recent activity. Only **Run report** requests report data. Filters and production label updates in both windows work locally. AWS may charge for API requests. The activity summary separates zero readings from missing or unavailable metrics.

Use **Connection** to test your identity, reload profiles or sign in with AWS SSO. If a connection fails, the panel offers [recovery steps](wiki/AWS.md#recover-a-connection) and an optional diagnostic chat draft. Filter by resource group or ID and [mark production accounts](wiki/AWS.md#protect-a-production-account) for a warning before confirming changes.

If the initial AWS identity check times out, Polyglot retries once with the same profile and region. Each attempt has a 15-second countdown and a **Cancel** button. **Test connection** stays identity-only on retry. Diagnostics distinguish local errors from connection problems reported by the AWS CLI.

The panel verifies the caller before showing each batch of resources and before launching a confirmed action. If the caller changes or an AWS service reports expired credentials, the panel discards interrupted reads and blocks pending changes and [Session Manager](wiki/AWS.md#connect-to-ec2-with-session-manager) launches. After reconnecting, check the account and request the logs, action or session again.

Session Manager opens a dedicated local terminal using the verified AWS CLI environment. Refreshing the same account keeps session status visible and preserves action results, including Lambda logs, for the selected resource. Switching accounts clears the panel’s search history, closes private details windows and stops its local sessions.

Quitting stops the panel’s local discovery, read and SSO login commands. It also cancels pending session launches and actions still awaiting verification. Check AWS before repeating a change that was already submitted.

| Task | What you can do |
| --- | --- |
| Investigate an incident | See firing CloudWatch alarms first, inspect target health, and read the last hour of Lambda logs. |
| Work with compute | Connect to EC2 over SSH or Session Manager, inspect ECS deployments, browse ECR images, or add an EKS cluster to kubeconfig. |
| Inspect data and networking | Browse S3, open RDS in the Database panel, inspect DynamoDB, and trace subnets, load balancers and security groups. |
| Review changes | Inspect CloudFormation stack status, SQS queues and SNS topics. Review confirmations before invoking Lambda, rebooting an EC2 instance or creating an RDS snapshot. |

For a read-only investigation, select a Lambda function and right-click **Tail logs (last hour)**. When the logs appear, choose **Send details to AI**. Review the draft before sending. For example, ask *“Group these errors by cause. Which one should I investigate first?”*

Chat can also query AWS directly. Routine listing and log reads can run without a prompt. Changes, destructive actions and sensitive reads require approval in normal chat. Review the target and command carefully. [AWS setup, all 17 resource types, approvals and redaction](wiki/AWS.md)

## Features

### Core capabilities

- **Multi-provider AI chat** — OpenAI, Anthropic (Claude), Google (Gemini), DeepSeek with streaming responses
- **Integrated code editor** — Syntax highlighting via QScintilla, multi-tab editing
- **Multi-folder explorer** — add extra folders beside the project (File → Add Folder to Explorer…), each with its own collapsible tree, and readable by the AI (it changes files only in the project); dotfiles shown by default with a one-click toggle
- **Inline diagnostics** — ruff lints Python as you type (JSON/YAML parse errors too): squiggles, hover messages, a problems count in the status bar, F8 to jump, right-click "Fix with AI" or apply ruff's auto-fixes
- **Built-in terminal** — Full PTY terminal with mouse text selection, copy/paste, right-click context menu, and one-click SSH sessions (recent targets + `~/.ssh/config` aliases)
- **Per-project chat history** — the conversation sidebar shows the current project's chats by default, with an "All projects" toggle
- **AI tool calling** — File read/write/search, shell execution, git operations
- **Command palette** — Quick actions with Ctrl+Shift+P
- **Plan mode** — Review step-by-step plans and [verify tests across Python, Node.js, PHP, Java, Go and .NET](wiki/Chat.md#framework-verification).
- **Prompt templates** — Built-in templates for code review, debugging, refactoring
- **Project context** — search related code and use local MiniLM embeddings in Deep mode
- **Inline completions** — AI-powered code suggestions
- **Token usage dashboard** — Track costs across providers
- **Session restore & branching** — Save workspace state, fork conversations

### Workflows
- **19 built-in workflows** — Repeatable multi-step AI automations in YAML
- **[Review loop](wiki/Chat.md#review-loop)** — choose a builder and an independent read-only reviewer. Leave Loop on for [questions and standalone test requests](wiki/Chat.md#what-happens-when-loop-is-on). A working-directory question gets an immediate local answer. Inspections stay read-only on retry, and test requests keep their original scope across attachments and restarts. Follow numbered findings through fixes, answer questions in chat, and resume interrupted reviews. Approval requires a reviewer verdict and, by default, passing checks. If every active requirement is unverified, the loop asks for clarification. Use `/audit` to inspect existing code and choose which findings to fix. If the reviewer only repeats findings you declined, the report labels approval as limited to your selection.
- **[Guided commit verification](wiki/Chat.md#checking-a-clean-copy)** — choose **Quick**, **Recommended** or **Full** after committing or pushing. Preview commands and folders, share one install across workspace members and check independent packages separately. A passing browser report cannot erase a unit test failure. Fully skipped Django and Playwright suites stay incomplete. Retries preserve installer options, setup order and failed smoke assertions, even after deleting the chat. [Publication rules](wiki/Chat.md#which-actions-are-available) explain how results affect sharing, direct pushes, merges and releases.
- **[Pull request review](wiki/Chat.md#reviewing-a-pull-request)** — `/pr 142` reviews a teammate's pull request in a private copy, so your branch and unfinished work stay as they are. A second model challenges each finding. Copy your feedback or preview and confirm a GitHub review with line comments. Use `/pr !142` for GitLab merge requests.
- **[From approval to merge](wiki/Chat.md#from-approval-to-merge)** — Choose individual, team or fork workflows. Compare outgoing commits with the full upstream request, sync a fork, open a draft and request reviewers. Resume an interrupted publication from the same chat. Use **Repository policy** to manage CI, named reviewer groups and self-hosted providers. Switching between individual, team and fork workflows preserves the destination’s merge rules. Check the push destination and upstream, compare current and proposed merge outcomes, and see host blockers separately from local requirements. The preview compares immediate merge and auto-merge separately and shows the effective merge method. Select an open review in **Evaluate policy against** to inspect its revision, checks and reviewers. **Refresh all** rechecks the checkout, hosting account and selected request. **Refresh destination** rebuilds the chat preview without publishing. Compare local permissions with the publication actions currently available. CI and approval evidence expires after five minutes, an account change or a failed connection check. Publication previews explain blocked actions, distinguish fork sources from upstream policies and recheck approved files before confirmation. Numbered reviews and request lists require one identifiable hosting repository. Inspect policy history before restoring a version. The Fork preset keeps upstream reviewer groups. Reviews with missing evidence require a fresh review before approval. Search **Saved repositories** to edit or remove policies across projects. If a branch includes earlier commits outside the loop’s approval, select **Review full PR** or **Review full MR** before merging. Inspect CODEOWNERS, see which approvals cover the latest commit and confirm the merge separately.
- **Two models on one task** — [`implement-and-review`](wiki/Chat.md#two-models-on-one-task) runs a read-only review between implementation and fixes. For a second opinion without sharing Chat history, choose an independent model in the [Review panel](wiki/Tests-and-Review.md#who-reviews).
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
- **[AWS panel](#aws-panel)** — browse 17 resource types, inspect logs and connect to instances or databases using your AWS CLI profile.

- **Database panel** — Direct PostgreSQL / MySQL / MariaDB / SQL Server / Oracle / SQLite connections (including Amazon RDS and Aurora, through an SSH or Session Manager tunnel if needed) with schema explorer and SQL runner

### MCP (Model Context Protocol)
- **Built-in MCP marketplace** — One-click install of Filesystem, Git, Memory, GitHub, Fetch, Sequential Thinking, Playwright, GitLab, MySQL, and more
- **Smart defaults** — On first run, Polyglot AI auto-seeds `sequential-thinking` (no-auth) so deep reasoning works out of the box; `memory`, `fetch` and the rest are one click away. MCP tools ask before running unless you mark a server as trusted
- **MCP sidebar** — Live connection status, tool counts, inline connect/disconnect, search filter
- **Sequential-thinking integration** — When the tool is available, the AI is prompted to reason step-by-step on complex tasks

## Documentation

Browse the [searchable guide](https://sabiut.github.io/polyglot-ai/) or the [GitHub Wiki](https://github.com/sabiut/polyglot-ai/wiki). Start with [Getting Started](wiki/Getting-Started.md), [Chat](wiki/Chat.md), [AWS](wiki/AWS.md) or [Troubleshooting](wiki/Troubleshooting-FAQ.md).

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

### Account setup

[Choose a provider](#connect-and-switch-ai-providers) and check the model's capability labels. Claude and Gemini account sign-ins support Plan, Agent, web search, file, shell and Git tools. For images, select a model marked **Vision**. API-key usage is billed separately from account access.

Gemini account chat on Linux needs **Bubblewrap** and **xdg-dbus-proxy**. The `.deb` and `.rpm` packages install both. For AppImage or pip installs on Debian or Ubuntu, run `sudo apt install bubblewrap xdg-dbus-proxy`. See [Google sign-in troubleshooting](wiki/Troubleshooting-FAQ.md#sign-in-with-google-says-the-antigravity-cli-is-not-found) and [how the CLI sandbox works](wiki/Settings-and-Shortcuts.md#cli-access-and-privacy).

If a signed-in provider disconnects, the picker can show **Select model**. Choose the replacement yourself. **Refresh models** requests a fresh model list without sending a chat message.

### Project context

**Settings → AI → Project context** controls automatic source selection.
Use Smart for normal work, Minimal for the editor, Deep for related modules
or Off to omit automatic project data. Deep combines code search with
local MiniLM embeddings. Its first use downloads about 24 MB of verified
model files from Hugging Face. No code or queries are sent for embedding.
Search continues while the neural index builds in the background. Click **Context** beside the model
to inspect the previous request's estimated input and files. With a draft
in the input, expand the details to preview automatic context locally.

See [Chat](wiki/Chat.md) for context controls, model capabilities and workflows.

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
