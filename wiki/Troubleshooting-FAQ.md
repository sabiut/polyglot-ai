# Troubleshooting and FAQ

## Where does the app store its data?

```
~/.config/polyglot-ai/
├── polyglot.db          ← main app DB: conversations, usage, settings
├── tasks.sqlite         ← task workflow DB
├── settings.json        ← UI and editor settings
├── mcp.json             ← MCP server configs (non-secret parts)
└── audit.log            ← security-sensitive actions
```

API keys and secret env vars live in your OS keyring, not in any file
in this directory.

## Backup and restore

- Close the app.
- Copy the whole `~/.config/polyglot-ai/` directory somewhere safe.
- To restore, put it back and re-launch.

Keyring secrets are **not** in that directory — re-enter them by hand
on the new machine.

## Reset

- **Reset tasks only** — delete `tasks.sqlite`.
- **Reset everything except secrets** — delete the whole config dir.
- **Nuke keyring entries** — use your OS keyring manager to remove the
  `polyglot-ai` entries.

---

## Common issues

### The app doesn't launch

- Run from a terminal to see the error: `polyglot-ai` for a package
  install, `.venv/bin/polyglot-ai` for a source checkout.
- Check Python version: must be 3.11+.
- Check PyQt6 installed: `pip show PyQt6` (source checkout), or
  `/opt/polyglot-ai/venv/bin/pip show PyQt6` (package install).

### Fedora: `polyglot-ai: No such file or directory` (or "bad interpreter")

Versions 0.18.16 to 0.18.19 of the `.rpm` installed a launcher that
pointed at a folder which no longer existed once installation finished.
Upgrade to 0.18.20 or later:

```bash
sudo dnf upgrade polyglot-ai
```

### Fedora: `rpm -i` says "does not verify: no signature"

Fedora 45's `rpm` refuses a package file that isn't signed. Install the
downloaded file with `dnf`, which also brings in the system libraries:

```bash
sudo dnf install ./polyglot-ai-*.rpm
```

Installing from the [package repository](Getting-Started#install) avoids
this altogether — the repository is signed.

### Debian / Ubuntu: `libglib-2.0.so.0: cannot open shared object file`

Qt needs GLib, and packages up to 0.18.20 didn't ask for it. Every
desktop has it; a minimal server or container install may not:

```bash
sudo apt install libglib2.0-0
```

Later packages pull it in themselves when installed with
`sudo apt install ./polyglot-ai_*.deb`.

### The app is slow to start

Run it with `POLYGLOT_AI_STARTUP_TIMING=1` to get a per-phase report
(see [Settings & Shortcuts → Environment variables](Settings-and-Shortcuts#environment-variables)).
On a typical machine the window appears well under a second; the AI
provider SDKs load in the background afterwards and the model list
fills in when they're ready. Anything much slower usually points at
the keyring (a slow Secret Service / KWallet) or a network-mounted
home directory — the report says which phase.

### "No module named 'polyglot_ai'"

You're running from outside the virtualenv. Activate it:

```bash
source .venv/bin/activate
```

Or call the venv's Python directly: `.venv/bin/python -m polyglot_ai`.

### Chat shows "No providers configured"

Open **Settings → Accounts**. Sign in with ChatGPT, Claude or Google, or enter an API key for OpenAI, Anthropic, Google or DeepSeek and click **Save Changes**. Open the model picker with `Ctrl+Alt+M`. See [provider setup](Getting-Started#set-up-an-ai-provider).

### Signed in, but chat doesn't answer

Open **Settings → Accounts → Connection Status** and click **Check**
on the provider. It signs in, sends one short test message and says
which step failed: the key or sign-in was rejected, the account has no
credit, the plan's usage limit is reached, you are being rate limited,
the account has no access to that model, or there is no connection.
Hover the result for what to do about it. Errors in the chat use the
same wording.

### Plan, Agent and web search are greyed out

The selected model can't call tools, and all three work by calling
tools. Pick any model without the **No tools** mark. Your Plan/Agent
choice is kept and comes back when you switch. Pressing a greyed-out
button says which model is the reason.

**Claude (Subscription)** and **Gemini (Google account)** models
support all three; only image attachments are left out on those routes.

### Agent mode on the Google sign-in uses the weekly allowance quickly

Every step of a task is a separate request through the Antigravity
CLI, and each carries the CLI's own instructions as well as the
conversation (15,000 tokens or more before your project is counted).
On a free or Plus plan a long Agent run can take a noticeable share of
the week's allowance: `agy usage` shows what is left. For long tasks,
the **Google** API-key entry is the economical route.

### A Claude (Subscription) reply stops with "too old for Polyglot AI"

Tools on the Claude subscription need a recent Claude Code. Run
`claude update` and try again.

### Sign in with Google says the Antigravity CLI is not found

Gemini on a Google account runs through Google's Antigravity CLI
(`agy`). Press **Sign in with Google** and choose **Install**: that
runs Google's installer, which puts `agy` in `~/.local/bin` (no
administrator password), then carries on to the sign-in. For manual
installation, run this in a Bash terminal. It ignores local curl settings
and waits for the HTTPS download to succeed before running the script.

```bash
(
  file=$(mktemp) || exit 1
  trap 'rm -f "$file"' EXIT
  curl --disable -fsSL --proto =https --proto-redir =https -o "$file" https://antigravity.google/cli/install.sh &&
    bash "$file"
)
```

Press **Sign in with Google** again without restarting the app. If the install fails, the reason is shown next to the button
(no network, or `curl` missing). The older Gemini CLI no longer works
for personal accounts.

### Replies through the Google sign-in take a few seconds to start

Each reply runs in a fresh copy of the Antigravity CLI, and before it
reads your prompt the CLI signs in and fetches your account's settings
from Google, which takes three to four seconds. To hide that wait,
Polyglot AI starts the next copy ahead of time: when you pick a Gemini
(Google account) model, and again as each reply finishes. With one
waiting, the first words arrive in three to four seconds instead of
about seven.

- The waiting copy runs in the same sandbox, with every tool action
  denied, and is sent nothing until you send a message. It uses none
  of your allowance.
- It is signed in as the Google account Antigravity held when it
  started. Every message first asks Antigravity who is signed in now
  (about half a second). If that is another account, or nobody, the
  waiting copy is stopped and never sees the message. Disconnecting
  while a copy is still starting withholds the message from it too.
  A copy is only used if Antigravity was also asked while that copy
  was starting and named the same account. If your Antigravity does
  not say which account is signed in, no copy is kept waiting and
  every reply starts the slow way.
- It is stopped after ten minutes without a message, when you sign
  out, when you pick another provider's model, and when the app
  closes. The message after that starts a copy the slow way.
- A reply that finishes after you have moved to another model or
  provider starts nothing: only the model you are on has a copy
  waiting.
- Changing model, or the set of tools (an MCP server connecting, say),
  needs a new copy, so the first message afterwards may be slow.
- The first message after starting the app can still be slow if you
  send it before the copy has finished signing in.

Where the time of a reply went is in the log
(`~/.local/share/polyglot-ai/logs/polyglot-ai.log`), one line per
reply starting `Google sign-in (model):`. It
says when the CLI was ready, when the first output came, and whether
the CLI went quiet or had to retry.

### How do I sign in to Gemini with a different Google account?

In **Settings → Accounts**, on the **Google Account (Gemini)** card,
press **Use a different account…** *(from 0.18.36)*. It signs the
Antigravity CLI out and opens your browser, where you choose the
account. The card then shows "Account: …" with the new address.

Disconnect followed by Sign in with Google does not change the account
by itself: Disconnect only stops Polyglot AI using the sign-in, and
Antigravity stays signed in. Sign in with Google now asks which you
want when it finds Antigravity signed in.

If the account changes while the question is open, Settings asks you to
confirm the new account. A failed status check stops the switch.

If the card says **Could not sign out of Antigravity**, check
`agy login --status` in a terminal. Only run `agy logout` if the account
shown is the one you want to sign out everywhere. Then press **Sign in
with Google** again. For versions before 0.18.36, disconnect in the app
first and use the same terminal steps to switch accounts.

The models offered and the ones hidden after a refusal are kept per
account, so the list can change with the account. **Refresh models**
asks again.

### Gemini (Google account) lists fewer models than I expected

The picker shows exactly what `agy models` prints for the signed-in
account, and that follows your Google plan: an account may be offered a
single model family at several reasoning levels (Low to XHigh) and
nothing else. Run `agy models` in a terminal to compare, and
`agy usage` to see which models your weekly limit covers. If the
terminal shows more than the picker, press **Refresh models** in
Settings → Accounts. Models your plan doesn't include are available
through the **Google** API-key entry.

### Sign in with Google says "Signed in, but: Access denied"

Chat runs the Antigravity CLI inside an isolated sandbox, which needs
`bubblewrap` and `xdg-dbus-proxy` installed and the desktop keyring
unlocked. The `.deb` and `.rpm` packages install both; with the
AppImage or a pip install, run
`sudo apt install bubblewrap xdg-dbus-proxy` (or your distribution's
equivalent). Press **Check** in Connection Status for the exact reason.

### Chats through the Google sign-in don't appear in `agy conversations list`

That is intended. The sandboxed CLI is given a temporary home, so its
history, logs and cache for the run are thrown away when it exits. The
conversation is kept in Polyglot AI as usual.

### "Antigravity ran a tool even though its tools are switched off"

On the Google sign-in, Antigravity itself is not meant to run anything:
Polyglot AI runs its own tools and Antigravity's are all denied. Every
tool action is denied for the run, but it is Antigravity that enforces
those rules; Polyglot AI can only watch what it reports. If a tool is
reported to have run, the reply is stopped there. That ends the run. It
does not undo what the tool did, so check what it was (the message
names it).
Please report it, and use the **Google** API-key entry in the meantime.

### A model disappeared from the picker

The provider refused it for your account ("model not found" or "no
access"), so it was hidden rather than left there to fail again. It is
tried again after a week, or straight away when a **Check** in
Connection Status succeeds with it. **Refresh models** in the same card
brings every hidden model back at once; changing key, account or plan
does too.

### The model button says "Select model" after I disconnected a subscription

The model you were using ran on that subscription. The app does not
move you to another model on its own, because the next one on the list
is usually the same model under an API key, which is billed per use.
Sign in again in **Settings → Accounts** and the model comes back, or
pick another model yourself.

### Chat reply cuts off

- Check the model's context limit vs your conversation length.
- Try a more capable model.
- Start a new conversation if this one is huge.

### MCP server won't connect

- Click the server row in the sidebar — the error from stderr is shown.
- Common causes: binary not on `PATH`, wrong args, missing env var,
  server crashing at startup.
- Try running the exact command in a terminal to see what happens.

### Git panel shows "Not a git repo"

The project root isn't a git worktree. Run `git init` in a terminal or
re-open a folder that is one.

### Tests panel empty

Pytest collection failed. Expand the output pane at the bottom of the
panel to see the collection error. Usually a missing test dependency or
an `ImportError` in a `conftest.py`.

### CI panel empty

- `gh` isn't installed.
- `gh auth login` hasn't been run.
- The current project isn't a GitHub repo.

### "Permission denied" on Docker panel

Your user isn't in the `docker` group. On Linux:

```bash
sudo usermod -aG docker $USER
# then log out and back in
```

### Kubernetes panel shows no contexts

`kubectl` isn't installed or `~/.kube/config` is missing/empty.

### Task didn't record my commit

- Did you commit via the Git panel? Commits made from an external
  terminal are not seen.
- Was a task active at the time? Check the Tasks sidebar — the active
  task has a blue border.

### Chat didn't switch when I clicked a different task

- If the task has no `chat_session_id` yet, the chat panel leaves the
  current conversation alone. The next new conversation will bind to it.
- If the task *does* have one, switching should work. Try clicking the
  task again.

### Task Detail dialog closes after I click "Mark done"

Intentional — see the note in [Tasks and Today](Tasks-and-Today). Reopen
by double-clicking the card.

---

## FAQ

### Is my data sent anywhere?

Your selected provider receives the chat request, which can include earlier messages, attachments, project context and tool results. When you [switch providers](Chat#switching-model-mid-conversation), the next request may share that history with another provider. Start a new conversation and inspect **Context** to control what goes with your next message.

Connected services also make their own network requests. For example, the AWS panel calls AWS through your CLI. **Send details to AI** creates an editable draft. Chat tools can also return AWS data directly to the model. [AWS redaction](AWS#what-is-withheld-from-the-ai) masks common secrets but cannot identify every confidential value.

### Can I use a local model?

The built-in chat connections are OpenAI, Anthropic, Google and DeepSeek. [MCP servers](MCP-Servers) supply tools to the selected model. Deep project context uses local embeddings for retrieval while the selected chat provider generates replies.

### Can I use multiple projects at once?

One *project* per window, but the explorer can show several folders:
**File → Add Folder to Explorer…** stacks extra folders beneath the
project for browsing and editing. Git, tests, indexing and the AI's
tools work on the project folder (marked PROJECT); right-click an extra
folder's header → **Set as Project** to switch. You can also open
multiple windows — each has its own task manager scope. Chat
conversations are shared across windows.

### Does it work on Windows / macOS?

Linux is the supported platform. macOS and Windows are **experimental**:
install with `pipx install polyglot-ai` (Python 3.11+). The app keeps
its data in the platform's usual per-user location and skips the
Linux-only setup (desktop files, display checks). On Windows the
built-in terminal is disabled — it needs a POSIX pty — everything else
works. CI runs an informational smoke job on both so regressions are
visible; native `.dmg` / `.msi` installers are planned.

### Where do I file bugs or feature requests?

The project's GitHub issues. Use the templates for bug and feature.

### How do I contribute?

See `CONTRIBUTING.md` in the repo root. The short version:

1. Fork, branch, commit.
2. Run the tests: `.venv/bin/pytest`.
3. Open a PR. The review engine will comment on your diff automatically.

### Is there a plugin system?

Not yet. MCP is the nearest thing — custom MCP servers give you full
tool extensibility without touching the app itself. A first-party plugin
API is on the roadmap.

### What's the "plan" feature in the Tasks detail dialog?

The model carries an ordered list of plan steps; the UI renders them
read-only. An AI plan generator to populate them automatically is the
next thing on the workflow roadmap. Until then the section stays empty
unless you populate it yourself via the scripting API.

### Can I script the app?

Yes — anything in `polyglot_ai.core.*` is importable. Example:

```python
from polyglot_ai.core.task_store import TaskStore
from polyglot_ai.core.tasks import TaskState

store = TaskStore()
for t in store.list_tasks("/path/to/project", state_filter=[TaskState.ACTIVE]):
    print(t.title, t.branch, t.pr_url)
```

UI modules depend on a running Qt event loop and aren't safe to import
from arbitrary scripts.
