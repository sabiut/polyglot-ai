# Polyglot AI — User Guide

Polyglot AI brings chat, an editor, a terminal and infrastructure tools into one desktop workspace. Start with a project folder and choose which model handles each turn.

| I want to… | Start here |
| --- | --- |
| Install the app and open a project | [Getting Started](Getting-Started) |
| Connect ChatGPT, Claude, Gemini or DeepSeek | [Set up a provider](Getting-Started#set-up-an-ai-provider) in **Settings → Accounts** |
| Get another model's opinion on a conversation | [Switch providers](Chat#switching-model-mid-conversation) with `Ctrl+Alt+M` |
| Change the Google account used by Gemini | [Switch Google accounts](Troubleshooting-FAQ#how-do-i-sign-in-to-gemini-with-a-different-google-account) |
| Investigate an alarm, inspect a deployment or read Lambda logs | [Open the AWS panel](AWS) with `Ctrl+Shift+W` |

**Using a packaged release?** The guide follows the repository. Features marked *from 0.18.36*, including the Google account switch button and AWS pagination, require that version or newer.

## Contents

### Getting started
- **[Getting Started](Getting-Started)** — install, first launch, onboarding wizard, opening a project

### AI
- **[Chat](Chat)** — multi-provider chat, conversations, tools, attachments, @mentions, plans
- **[MCP Servers](MCP-Servers)** — connect Model Context Protocol servers, browse their tools
- **[Review](Tests-and-Review#review)** — AI code review on diffs, branches, and PRs

### Coding
- **[Editor, Terminal, Files, Search](Editor-Terminal-Files)** — the code workspace
- **[Git and PRs](Git-and-PR)** — commits, branches, PR description generator, diff review
- **[Tests](Tests-and-Review#tests)** — pytest explorer with live output and AI fix

### Infrastructure
- **[AWS](AWS)** — browse 17 resource types, inspect logs, connect to EC2 or RDS and review AI actions
- **[CI / Docker / Kubernetes](CI-Docker-Kubernetes)** — inspect runs, containers and clusters
- **[Database](Database)** — multi-engine explorer, query runner, schema browser
- **[Arduino](Arduino)** — build, upload and watch the output of Arduino, ESP32 and Pico boards

### Workflow
- **[Workflows](Chat#workflows)** — repeatable multi-step AI investigations from YAML
- **[Tasks and Today](Tasks-and-Today)** — the workflow layer that ties everything together
- **[Settings and Keyboard Shortcuts](Settings-and-Shortcuts)**
- **[Troubleshooting and FAQ](Troubleshooting-FAQ)**

---

## Working across panels

Open a resource in [AWS](AWS), review its details and choose **Send details to AI** to prepare a draft. You can also ask a model with tools to inspect a panel or fetch live data. [Check what the assistant can see](Chat#panel-awareness-the-ai-sees-what-you-see) before sharing sensitive information.

Use **+ New** to separate conversations. A provider switch within the same conversation can send earlier messages to the next provider. [Learn about data sharing](Troubleshooting-FAQ#is-my-data-sent-anywhere).

## Recent additions

- **Build Infrastructure** — architecture-first infrastructure copilot.
  Describe what you want ("deploy this Flask API to AWS with Postgres"),
  the AI analyzes your project, proposes architecture with tradeoffs,
  generates modular Terraform, validates, and deploys — with approval gates
  at every stage. See **[Chat → Build Infrastructure](Chat#build-infrastructure-workflow)**.
- **19 Built-in Workflows** — repeatable multi-step AI workflows for
  QA (verify-deploy, record-test, record-test-interactive, reproduce-bug),
  DevOps (health check, incident response, pre-deploy check, resource
  optimization), security audit, and database migration checks. Create
  your own in `.polyglot/workflows/`. See **[Chat → Workflows](Chat#workflows)**.
- **Record Test Interactive** — click through a site while Playwright
  records, AI hardens the code with 10 mandatory rules (resilient
  selectors, smart waits, assertions), auto-validates by running the test,
  and fixes failures up to 3 times. See
  **[Chat → Record Test Interactive](Chat#record-test-interactive-workflow)**.
- **Copy Review Results** — new Copy button in the Review panel header
  exports the full review as formatted Markdown (summary, stats, all
  findings grouped by severity with suggestions).
- **Shell exec timeout** — the AI can now request up to 10-minute
  timeouts for long-running commands like Playwright codegen.
- **Autonomous workflow mode** — all workflows now execute without
  asking "Should I go ahead?". The user approved by launching the workflow.
- **Docker Compose Security** review mode — scans `docker-compose*.yml`
  for hardcoded secrets, privileged containers, docker.sock mounts, DB
  ports on `0.0.0.0`, missing `cap_drop`, and more.
- **Panel state in the system prompt** — the chat can now see the most
  recent review without the user pasting anything.
- **Bootstrap mode** in the chat header — relaxes `shell_exec` approval
  for 15 minutes so scaffolding commands (`npm install`, `pip install`,
  `go mod tidy`) don't prompt per command.
- **Empty-project directive** — when you open a blank folder, the chat
  is forced to ask which stack you want before scaffolding anything.
- **Inline quick-create** for tasks — click `+` in the Tasks sidebar,
  type a title, press Enter. No modal dialog.
- **Non-modal Task Detail window** with a maximize button — keep it
  open alongside chat, review, and git while you work.
- **`Task:` command palette entries** — every task operation is
  reachable via `Ctrl+Shift+P`.
- **Today panel is now alerts-only** — the duplicate task list was
  removed; use the Tasks sidebar or `View all tasks` quick action.

---

## Quick tour

1. **Open a project**: `File → Open Project`. The file explorer, git panel,
   tests panel, CI panel, and task manager all re-scope to the new project.
2. **Chat**: press `Ctrl+Shift+A` and ask anything. Use `@` to reference a
   file, drag-and-drop a file onto the chat to attach it.
3. **Create a task** (optional): press `Ctrl+Shift+J`, click **+**, type
   what you're working on, press Enter. From now on commits, test runs,
   and PRs are all linked to it. Skip this step entirely if you just
   want one-shot chat or a single review.
4. **Run tests**: press `Ctrl+Shift+T`. Click a failing test to jump to the
   assertion, or use **Fix with AI** to hand the failure back to the chat.
5. **Open a PR**: in the git panel, click **Generate PR description** and
   then **Create PR**. The task moves to REVIEW automatically.

For a deeper walkthrough, start with **[Getting Started](Getting-Started)**.

---

## Layout at a glance

```
┌──┬──────────────┬───────────────────┬────────────┐
│A │              │                   │            │
│c │   Sidebar    │    Editor /       │    Chat    │
│t │  (selected   │    Preview /      │   Panel    │
│i │   panel)     │    Notebook       │            │
│v │              │                   │            │
│i │              │                   │            │
│t │              ├───────────────────┤            │
│y │              │     Terminal      │            │
└──┴──────────────┴───────────────────┴────────────┘
```

- **Activity bar** (far left): switches which panel is showing in the sidebar.
- **Sidebar**: the currently selected panel (Today, Tasks, Files, Search,
  Git, MCP, Database, Docker, Kubernetes, AWS, Tests).
- **Editor**: tabbed code editor + previews + notebook.
- **Terminal**: integrated shell at the bottom. Toggle with `` Ctrl+` ``.
- **Chat**: always-available AI panel on the right. Toggle with `Ctrl+Shift+A`.

---

## License and project status

Polyglot AI is under active development. See the repository README for
license and contribution information.
