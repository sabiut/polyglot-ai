# Settings and Keyboard Shortcuts

## Settings dialog

Open with `Ctrl+,`. Choose **Accounts**, **Editor**, **Panels**, **AI**, **Terminal** or **MCP Servers**. Click **Save Changes** to keep edited settings and keys. Signing in or disconnecting takes effect immediately.

### Review loop controls

Open **Loop** on the chat toolbar to set the builder, reviewer, family selection policy, severity threshold, passing checks and round limit. The app remembers these defaults across projects. Permission to share a project's data with a provider is specific to that project. Use [a one-off loop](Chat#review-loop) to override models or the round limit for a single task.

### Sections

#### Accounts & API Keys
One row per AI provider (OpenAI, Anthropic, Google, DeepSeek) with an
API key field and a **Test** button — keys are stored securely in your
system keyring. **Test** checks the key in the field in two steps: is it
accepted, and does a model answer a one-line message. A key that is
valid but has no credit shows **⚠ No credit**, not a tick; hover the
result for what to do.

You can keep multiple accounts and API keys connected. Choose **Sign in with ChatGPT**, **Sign in with Claude** or **Sign in with Google**. After sign-in, Polyglot sends a short test message to check model access. See [provider setup](Getting-Started#set-up-an-ai-provider) and [switching models in Chat](Chat#switching-model-mid-conversation).

**Google accounts (from 0.18.36).** The card shows the account address when Antigravity supplies it. **Disconnect** stops Polyglot from using the session. **Use a different account…** signs the Antigravity CLI out everywhere on the computer, including in the terminal. Confirm the address first. If it changes during confirmation, Polyglot asks again. A failed status check stops the switch. [Troubleshoot Google account switching](Troubleshooting-FAQ#how-do-i-sign-in-to-gemini-with-a-different-google-account).

**Connection Status**, at the top of the page, lists every provider
that is set up with its plan, how many models the account has, and a
**Check** button (or **Check all**). A check sends one short test
message, which on an API key is billed like any other request. The result is one of:

- **Chat working** — signed in and a model replied.
- **Signed in, but chat fails** — with the reason: no credit, plan
  limit reached, rate limited, no access to the model.
- **Not signed in / key rejected / no connection.**

A model the provider refuses for your account is hidden from the model
picker for a week, then tried again; a successful check brings it back
straight away. The record is kept per account: another key, another
sign-in or another plan starts with nothing hidden. **Refresh models**
asks every provider again which models your account has and offers the
hidden ones again, without sending a chat message. Use it after
changing plan.

#### CLI access and privacy

- **ChatGPT** uses Codex login through Node.js and `npx`.
- **Claude** uses a recent Claude Code CLI. Disconnecting in Polyglot leaves Claude Code signed in.
- **Gemini** uses Antigravity (`agy`). Settings offers to download and run the installer with your approval. See [manual installation](Troubleshooting-FAQ#sign-in-with-google-says-the-antigravity-cli-is-not-found).

Gemini account chat runs in a Linux sandbox. The `.deb` and `.rpm` packages install Bubblewrap and xdg-dbus-proxy. For AppImage or pip installations on Debian or Ubuntu, run `sudo apt install bubblewrap xdg-dbus-proxy`.

Antigravity gets a temporary home, filtered keyring access and a read-only sign-in marker. It can reach Google over the network. Polyglot discards the temporary home, logs and cache when the process exits. Google still receives the chat request. Settings displays the account address and keeps a fingerprint for model availability.

For Claude and Gemini account chat, Polyglot handles tool requests and approvals. The CLIs cannot run project tools directly. These connections support Plan, Agent and web search. Select a **Vision** model through an API key for image attachments.

#### Editor
- **Theme** — Dark / Light. A toggle is also available in the View menu.
- **Font family** / **font size**.
- **Tab width**.
- **Word wrap**.
- **Line numbers**.
- **Inline AI completions** — on/off.

Editor changes apply to tabs opened after saving.

#### Panels
One checkbox per activity-bar panel (Today, Tasks, MCP, Database,
Docker, Kubernetes, AWS, Tests, Arduino). Unticked panels leave the bar
but stay reachable from the View menu, their shortcut and the command
palette. Arduino and Database are hidden by default; Explorer, Search
and Source Control are always shown.

#### Terminal
- **Shell** — path to your preferred shell (`/bin/bash`, `/usr/bin/zsh`, …).
- **Font size**.

#### AI
- **Default model** — the model new sessions start on. The same list as
  the chat's model picker; starring a model there (★) sets this too.
- **Temperature** / **max tokens**.
- **Check progress every** — how often, in tool rounds, a run's progress
  is checked (default 50, 5–500). A run still doing new work carries on;
  one that mostly repeats earlier work pauses with a **Continue** button.
- **Most tool rounds** — the most rounds for one message, however well it
  is going (default 200, 10–1000). If this is lower than the progress
  interval, the interval is shortened to match.
- **Check the work before finishing** — after an Agent run that used
  tools, the AI checks its work against your request and carries on if
  something isn't done (on by default; one extra request per run).
- **Keep task notes on long runs** — as a run nears the input limit, the
  AI writes notes on the task that stand in for the steps left out (on by
  default). Each update uses an extra request. Turning it off stops note
  generation, loading and transmission while keeping saved notes on disk.
  See [Chat → How long the AI works on its own](Chat#how-long-the-ai-works-on-its-own).
- **System prompt** — extra instructions appended to every conversation.
- **Notifications** — enable/disable desktop notifications, and set the
  threshold (in seconds) below which a finished AI response doesn't
  trigger one. From 0.18.37 they tell you when the app needs you while
  you are in another window:
  - **Approval needed** offers **Review in app** on desktops with
    notification buttons. Clicking it or the notification body opens
    the pending card in chat and leaves the decision to you.
    For commands that require an in-app decision, the notification says
    *A shell command requires your approval.* The card explains why
    and shows any custom working directory.
  - **Allow commands from the notification** lets you approve these
    exact test commands from a desktop notification on Linux, in the
    project root only. Starting with 0.18.39, the default changes from
    off to on. An existing saved choice takes precedence. A stored null
    or other invalid value leaves approval disabled. Untick this option
    to keep every command off the notification.
    The supported commands are `make test`, `npm test`, `cargo test`,
    `go test ./...`, `pytest`, `pytest -q`, `python -m pytest` and
    `python -m pytest -q`. Extra arguments and custom working directories
    require approval in the app.
  - **Also allow in this project** adds commands for the open project,
    one per line, such as `npm run e2e`. Re-enter any commands from the
    old global list separately in each project where you trust them.
    The field is disabled until you open a project and turn on
    **Allow commands from the notification**.
    Commands must match exactly and run at the project root. Use one
    ordinary space between words. Saving skips lines over 200 characters
    and lines with tabs, repeated internal spaces (even inside quotes)
    or hidden characters. Only add commands you understand and trust.
  - You can also choose **Add to project list…** on an eligible approval
    card. Check the command and project before confirming. Future matches
    show a question such as *Allow the AI to run make test?* with
    **Allow once** and **Review in app**. Commands flagged as containing
    possible credentials stay in the app.
  - **Allow once** approves one request. Tests can execute project code, so
    only approve them in projects you trust. The command may be visible
    on a shared screen or lock screen. To inspect or reject a request,
    open the app. Tray messages and desktop services that don't advertise
    support for buttons show only the operation type.
  - **AI response ready** appears once when a successful reply or Agent run
    takes longer than the threshold. Cancelled turns stay silent.
  - **AI needs your attention** means a paused turn needs input. **AI error**
    means the request failed. Open chat for details.
  - **Review loop** tells you when the loop needs your answer or ruling,
    receives approval or stops.
  - **Workflow finished** reports how many steps completed.

  Nothing is shown outside the window while any Polyglot AI window is in
  front: the approval card or the reply is already on screen. On Linux
  the notification goes to the desktop's own notification list (no tray
  icon needed), the taskbar entry is marked, and clicking the
  notification brings the app back. While Linux is processing an alert, the app
  queues only the latest update. Returning to the app clears pending alerts
  and withdraws the desktop notification. On macOS
  and Windows the tray icon's message is used.

#### MCP Servers
See **[MCP Servers](MCP-Servers)**. Add / edit / remove server configs,
set environment variables, reconnect.

### Usage dashboard

Not in the settings dialog — the **Usage** tab in the right-side panel
shows token spend, backed by the usage table in the main app DB.

---

## Environment variables

- **`POLYGLOT_AI_DISABLE_UPDATE_CHECK`** — when set (to any value),
  skips the automatic launch-time update check. Normally the app checks
  for a new release in the background about 8 seconds after launch
  (results are cached for 24 hours) and shows a one-time toast if one is
  available. Intended for distro packagers who ship updates through
  their own repos, and for test suites. The manual
  **Help → Check for Updates…** action still works either way — it
  forces a fresh check and always reports back with a dialog.
- **`POLYGLOT_AI_DATA_DIR`** — relocates the data directory (database,
  logs, single-instance lock). Handy for running a second, isolated copy
  next to the installed app, or for benchmarks.
- **`POLYGLOT_AI_STARTUP_TIMING=1`** — prints a per-phase startup
  timing report once the window is up (it's also written to the log at
  INFO level). **`POLYGLOT_AI_EXIT_AFTER_STARTUP=1`** quits right after
  the report and skips the first-run dialogs, so a cold start can be
  measured from a script:

  ```bash
  POLYGLOT_AI_DATA_DIR=/tmp/pg-bench POLYGLOT_AI_STARTUP_TIMING=1 POLYGLOT_AI_EXIT_AFTER_STARTUP=1 polyglot-ai
  ```

---

## Keyboard shortcuts

### View / navigation

| Shortcut | Action |
|---|---|
| `Ctrl+Shift+H` | Today panel |
| `Ctrl+Shift+J` | Tasks sidebar |
| `Ctrl+Shift+E` | File explorer |
| `Ctrl+Shift+F` | Search |
| `Ctrl+Shift+G` | Git |
| `Ctrl+Shift+M` | MCP servers |
| `Ctrl+Shift+D` | Database |
| `Ctrl+Shift+K` | Docker |
| `Ctrl+Shift+8` | Kubernetes |
| `Ctrl+Shift+W` | [AWS](AWS) |
| `Ctrl+Shift+T` | Tests |
| `Ctrl+Shift+I` | CI/CD inspector |
| `Ctrl+Shift+A` | Toggle AI chat |
| `` Ctrl+` `` | Toggle terminal |
| `Ctrl+Shift+O` | Open project |
| `Ctrl+Alt+Shift+O` | Add folder to explorer |
| `Ctrl+Shift+P` | Command palette |
| `Ctrl+,` | Settings |

### Editor

| Shortcut | Action |
|---|---|
| `Ctrl+S` | Save |
| `Ctrl+Shift+S` | Save all |
| `Ctrl+W` | Close tab |
| `Ctrl+F` | Find |
| `Ctrl+H` | Replace |
| `F8` | Go to next problem (diagnostics) |
| `Ctrl+N` | New file (explorer focused) |

### Chat

| Shortcut | Action |
|---|---|
| `Ctrl+Shift+N` | New conversation |
| `Ctrl+Alt+M` | Switch model (opens the model picker) |
| `Enter` | Send message |
| `Shift+Enter` | Newline in input |
| `Esc` | Clear pending attachments / dismiss completion |

### Git

| Shortcut | Action |
|---|---|
| `Enter` | Commit (in commit message field) |

### Terminal

See **[Terminal panel](Editor-Terminal-Files#terminal-panel)** for full details.

| Shortcut | Action |
|---|---|
| `` Ctrl+` `` | Toggle terminal visibility |
| `Ctrl+Shift+C` | Copy selection (or full visible screen) |
| `Ctrl+Shift+V` | Paste clipboard (bracket-paste mode) |
| Middle-click | Paste X11 primary selection |
| `Ctrl+=` / `Ctrl++` | Zoom in |
| `Ctrl+-` | Zoom out |
| `Ctrl+0` | Reset zoom to 11pt |
| `Shift+PageUp` / `Shift+PageDown` | Scroll scrollback one page |
| `Ctrl+C` / `Ctrl+D` / `Ctrl+Z` / `Ctrl+L` | Standard terminal control characters |
| Double-click | Select word + copy |
| Triple-click | Select line + copy |
| Drag-drop file | Paste shell-quoted absolute path |
| `Ctrl+click` URL | Open in default browser |
| Right-click | Copy / Paste / Select All / Copy All (with Scrollback) / Send selection to AI… / Zoom |

### Tasks

| Shortcut | Action |
|---|---|
| `Ctrl+Shift+J` | Open Tasks sidebar |
| `Ctrl+Shift+H` | Open Today panel |
| Click `+` in sidebar | Toggle inline quick-create row |
| `Enter` (in quick-create) | Create task with default kind |
| `Esc` (in quick-create) | Cancel quick-create |
| Double-click a card | Open Task Detail window (non-modal) |
| Right-click a card | Context menu |
| `` in detail title row | Toggle maximize of the detail window |

### Command palette task entries

`Ctrl+Shift+P` → type `Task:` to see all of these:

| Entry | What it does |
|---|---|
| **Task: New** | Show Tasks sidebar, focus the inline quick-create row |
| **Task: New (with kind/description)** | Open the full new-task dialog |
| **Task: Switch Active…** | Pick a task to make active from a list |
| **Task: Open Active Task Detail** | Open the detail window for the active task |
| **Task: Mark Active as Done** | Transition the active task → DONE |
| **Task: Block Active Task…** | Prompt for a blocker reason and mark BLOCKED |
| **Task: Show Tasks Panel** | Reveal the Tasks sidebar |
| **Task: Show Today Panel** | Reveal the Today panel |

> There's no direct shortcut for *Task: New* because `Ctrl+Shift+T`
> is the Tests panel. Bind one in your own config if you want, or use
> the palette.

### Chat panel header

| Button | Action |
|---|---|
| **Bootstrap** | Relax `shell_exec` approval for 15 min (scaffolding) — see [Chat › Bootstrap mode](Chat.md#bootstrap-mode) |
| **+ New** | New conversation |

## Tips

- Most shortcuts can be discovered via the menu bar — the accelerator is
  shown next to each action.
- The activity bar also shows shortcuts in its tooltips.
