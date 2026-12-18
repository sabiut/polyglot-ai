# Chat

The Chat panel is the AI surface of Polyglot AI. It lives in a dockable
panel on the right side of the window and is available from anywhere in the
app. Toggle it with `Ctrl+Shift+A`.

[Connect an account or key](Getting-Started#set-up-an-ai-provider) · [Switch providers](#switching-model-mid-conversation) · [Use AWS tools](AWS#the-ai-can-use-aws-too)

## Anatomy

```
┌─────────────────────────────────────────────┐
│ AI ASSISTANT                        [+ New] │  ← header
├──────────────┬──────────────────────────────┤
│              │                              │
│ Conversation │         Messages             │
│   sidebar    │          area                │
│              │                              │
│  [search]    │                              │
│  [All|Work|  │                              │
│   Personal|  │                              │
│   Research]  │                              │
│              │                              │
│  • Conv 1    │                              │
│  • Conv 2    │                              │
│  • Conv 3    ├──────────────────────────────┤
│              │  model ▾   attach  send (▶) │  ← input
└──────────────┴──────────────────────────────┘
```

## Slash commands

Type any of these at the start of the chat input. They're handled
locally (no round-trip to the model) and clear the input when
executed. Typing something that starts with `/` but isn't a known
command (e.g. `/wat`) falls through as a regular chat message.

### Quick reference

| Command | Description |
|---------|-------------|
| `/help` | Show the list of commands |
| `/status` | Show session info — project, provider count, message count, MCP servers |
| `/new` | Start a fresh conversation (same as clicking **+ New**) |
| `/clear` | Clear the message area and reset the conversation |
| `/model [name]` | Show the current model, or switch to one matching `name` |
| `/agent [on\|off]` | Show whether Agent mode is on, or switch it — see [Agent mode](#agent-mode) |
| `/review [branch]` | Run a code review on working changes (no arg) or `branch` |
| `/fix [issue]` | Ask the AI to analyze and fix an error or failing test |
| `/test [command]` | Run tests (auto-detects framework if `command` is omitted) and fix failures |
| `/explain [target]` | Ask the AI to explain the current project or a specific target |
| `/commit [message]` | Stage changes and commit; generates a message if omitted |
| `/git [command]` | Run a git command (no arg → current status) |
| `/workflow …` | Run a multi-step workflow — see [Workflows](#workflows) below |

### Each command in detail

#### `/help`
Prints this same command list inline. Use it when you forget the
syntax.

#### `/status`
One-shot diagnostic. Shows:
- **Project** — absolute path, or `None` if no project is open
- **Providers** — how many are active (need at least one)
- **Messages** — count in the current conversation (0 means a new conversation)
- **MCP Servers** — how many are connected and total tool count

Good first thing to run when "why isn't the AI doing X?" — you'll
quickly see if no provider is configured or no MCP server is up.

#### `/new`
Starts a new conversation. The same as clicking **+ New** in the
header. The current conversation is kept in the sidebar — this
doesn't delete it. If a task is active, the new conversation is
bound to the task on first save.

#### `/clear`
Wipes the messages from the current conversation in the DB and the
UI. The conversation row is removed from the sidebar. **This is not
undoable.** Use `/new` instead if you want to keep the old one.

#### `/model [name]`
Without an argument, prints the current model (e.g. "Current model:
GPT-5.5"). With an argument, it searches the same way the model
picker's search box does: every word you type must appear in the
model's name, id or provider. The closest match wins, and an API-key
entry is preferred over a subscription one.

```
/model sonnet        → Claude Sonnet 5
/model opus 4.8      → Claude Opus 4.8
/model o4-mini       → o4-mini
/model nope          → "Model 'nope' not found"
```

#### `/agent [on|off]`
Without an argument, says whether [Agent mode](#agent-mode) is on.
`/agent on` and `/agent off` switch it, the same as clicking the
**Agent** pill next to the model picker.

#### `/review [branch]`
Runs the code-review engine on a diff. Without arguments, reviews
the uncommitted working changes. With a branch name, reviews
`branch..HEAD`. Output lands in the **Review** panel (right tabs),
and the next AI turn can see the findings via the
`get_review_findings` tool.

```
/review              → review of working changes
/review main         → review of everything since main
/review origin/main  → remote comparison
```

See [Tests and Review](Tests-and-Review.md).

#### `/fix [issue]`
Template prompt: *"Please analyze and fix: {issue}. Read the
relevant files, identify the problem, and propose a fix."*

Without an argument, defaults to "the last error or failing test".
The AI is expected to read files, apply patches, and re-run to
confirm.

```
/fix                                     → last error
/fix the 500 in the payment handler      → specific issue
```

#### `/test [command]`
Template prompt. With a command, runs it and fixes failures:
*"Run this test command: `{cmd}`. If it fails, analyze the output
and fix the issues."*

Without a command, asks the AI to detect the test framework
(pytest / jest / go test / etc.) and run it.

```
/test                                  → auto-detect
/test pytest tests/test_auth.py -v     → specific
/test go test ./internal/...            → go package
```

#### `/explain [target]`
Template prompt: *"Explain {target} clearly and concisely. Include
purpose, key components, and how they fit together."*

Without a target, defaults to "the current project". Good for
onboarding or for asking about a specific file / function.

```
/explain                            → whole project
/explain the indexer                → by name
/explain src/polyglot_ai/app.py     → by path
```

#### `/commit [message]`
With a message: asks the AI to stage all changes and commit with
exactly that message. Without: asks the AI to look at `git diff`,
generate a conventional commit message, and show it for review
before committing.

```
/commit                        → AI generates + shows a message
/commit "fix: null deref in X" → commit with the given message
```

#### `/git [command]`
With an argument, runs `git {command}` and shows the output.
Without, defaults to a status + recent commits summary.

```
/git                            → status + branch + recent commits
/git log --oneline -20          → specific
/git rebase -i HEAD~3           → interactive (blocked by sandbox)
```

#### `/workflow …`
See the [Workflows](#workflows) section below for the full command
surface. Summary:

- `/workflow` — list available workflows
- `/workflow seed` — copy bundled defaults into `.polyglot/workflows/`
- `/workflow <name> --key value …` — run a workflow with inputs

## Providers and models

The model button in the chat toolbar opens the **model picker**, which
lists every model exposed by your connected providers. Open it with a
click or `Ctrl+Alt+M` (also **AI → Switch Model…**).

- **Search** — start typing; the field is focused when the list opens.
  It matches names, ids, providers and capabilities (try `fast` or
  `vision`). `↑`/`↓` move, `Enter` selects, `Esc` closes.
- **Each row** shows the model's name, a one-line description, what it
  can do (Vision, Reasoning, Fast — and a **No tools** warning for a
  model that can't run tools), and its estimated price per 1M tokens as
  *input / output*. Models served by a signed-in subscription show
  **Included** instead of a price. **Claude (Subscription)** and
  **Gemini (Google account)** models can use tools (Plan, Agent, web
  search) but can't be sent images.
- **Your account's models** — the ChatGPT and Claude subscriptions
  list the models your plan actually includes, in the provider's own
  order. A model a provider refuses for your account is hidden.
- **What a model can't do is switched off** — with a text-only or
  no-tools model selected, **Plan**, **Agent** and web search are
  disabled (the tooltip says why), and an attached image you send to a
  model without vision is called out instead of silently dropped.
- **Order** — providers are grouped, with each provider's newest and
  strongest model first. Up to three models you used recently sit on
  top under **Recent**. Dated snapshots and older ids are folded behind
  **Show N more models**; searching always looks through them.
- **API key / Subscription tags** appear when the same model is
  available both ways, so you can tell the two entries apart.
- **★ Set as default** — click the star at the right of a row. This is
  the same setting as **Settings → AI → Default model**; it does not
  switch the current conversation.
- **Not set up** — providers you have no key for are listed at the
  bottom with an **Add key** link that opens Settings.

New sessions start on your default model. A model you pick stays
selected for the rest of the session, and reopening an older
conversation switches back to the model that conversation was using.

If the selected model (or your default) runs on a subscription that is
no longer connected, nothing is selected in its place: the button reads
**Select model** and the status line says which subscription is
missing. The same model under an API key is billed per use, so
switching to it is left to you.

### Switching model mid-conversation

1. [Connect the providers](Getting-Started#set-up-an-ai-provider) you want to use. They can stay connected together.
2. Wait for the current reply to finish or press **Stop**. Open **AI → Switch Model…** (`Ctrl+Alt+M`) and search for the next provider or model.
3. Choose the row with the access method you intend to use. Account access and API keys can have different limits and charges. Type `/model` to confirm your selection.
4. Send a follow-up in the same chat. For example, ask Claude to review a change, then select Gemini and ask *“Which of the suggested tests would have caught the original bug?”*

The new provider can receive earlier messages, tool results and selected project context. Choose **+ New** before switching if you want a separate conversation. Review **Context** before sending if you also want to limit project files.

Changing providers leaves the [AWS profile and region](AWS#connect-your-account) alone. To change the Google identity behind Gemini, use [Use a different account…](Troubleshooting-FAQ#how-do-i-sign-in-to-gemini-with-a-different-google-account).

## Conversations

Every message exchange is part of a **conversation** that is persisted in
the main app database. The sidebar on the left of the chat panel lists your
conversations, grouped by category.

Conversations remember the project they were started in. The sidebar
defaults to **This project** — the current project's chats plus any
started with no project open — and the button under the category
filter toggles to **All projects**. Search follows the same scope, and
forked conversations keep their project.

### Sidebar actions
- **This project / All projects** — scope the list (see above).
- **Search** — case-insensitive substring search over conversation
  titles and message contents. Titles filter instantly on each
  keystroke; content matches fill in after a brief typing pause.
- **Category filter** — All / Work / Personal / Research. Right-click a
  conversation to assign it a category.
- **+ New** — start a fresh conversation. If a task is active, the new
  conversation is bound to the task on first save.
- **Right-click** a conversation for: rename, pin, delete, export as
  Markdown.

### Branching

You can **branch** a conversation from any assistant reply (right-click the
message → *Fork from here*). A new conversation is created, seeded with
every message up to and including the branch point. Use this to explore
"what if I asked it differently" without losing your current thread.

### Session restore

When you close the app, the currently open conversation is remembered. Next
launch the same conversation is loaded. (There is no settings toggle for
this yet.)

## Messages

Messages are rendered with full markdown (code blocks, tables, lists,
links) plus syntax highlighting. Long outputs are streamed token-by-token.

### Message actions

Hover over an assistant message and you'll see a toolbar:

- **Copy** — copy the message content (raw markdown).
- **Good response / Bad response** — thumbs up/down feedback.
- **Regenerate** — re-run the reply.

User messages have an **Edit** action (edit and re-send), and
right-clicking a message offers **Fork from here** — see
[Branching](#branching) above.

### Stop streaming

The send button turns into a red stop button while the model is streaming.
Press it to cancel. The partial reply is kept.

## Context: @mentions, attachments, drag-and-drop

### Project context

Choose **Settings → AI → Project context**. Off excludes automatic project,
task and panel context. Explicit attachments and saved messages still travel
with the chat. Minimal adds a bounded project overview and the active editor
selection or saved code near the cursor. Smart adds ranked code excerpts
(up to 30,000 characters). Deep doubles that allowance, follows imports
in both directions and considers related identifiers and Git changes.

Deep also searches by meaning. For example, asking about delivery costs
can surface a function called `shipping_fees`. A quantized MiniLM model
embeds chunks of identifiers, comments and strings on the CPU. Similarity
helps rank files and locate relevant lines within long files. The active
editor cursor or selection still takes precedence.

The first Deep request or draft preview downloads about 24 MB from
Hugging Face into `models/minilm` in the application data directory.
Both files are checked against pinned SHA-256 hashes. Inference runs
locally. Only the normal chat request goes to your chosen chat provider.
While indexing, Deep uses available embeddings alongside regular search.
If the model is unavailable, code search continues and a later Deep
request can retry after one minute. **Context** shows the neural index
status at the time of the last request.

Each project has its own SQLite vector cache under `code-index` with
the extension `.vectors`. It stores hashes and vectors, which can reveal
information about the code. Keep this directory private. To clear these
caches, close the app and delete the `.vectors` files. Unchanged chunks
are reused across sessions and edits.

The local index reads eligible files up to 1 MiB. It stores term counts,
symbols and import paths in the application data directory under
`code-index`. Python uses AST parsing. Other languages use declaration
patterns. Edit `.polyglotignore` or `.gitignore` to exclude paths.
Exclusions apply to new context reads, not past conversation messages.

Open **Files** in chat to pin files for priority within the context budget
or exclude them from automatic excerpts. Choose **Auto** to clear a rule.
You can also right-click a file link in chat to pin it. These choices are
saved locally for each project folder and restored when you reopen it.
Moving or renaming the project folder gives it a new set of choices.
Exclusions do not affect explicit mentions, attachments, tools or history.

Use **Context** beside the model to check the last request's estimated
size, selected files and index timing. With a draft, expand the details
for a local preview of the automatic prompt. Explicit attachments, tool
schemas and conversation history are separate from this preview.
Long conversations use recent complete turns and short excerpts from
earlier messages. The full transcript stays in the conversation database.
The input limit is an application estimate and can differ from provider
token counts.

### @-mentions

Type `@` in the input to bring up the file picker. Start typing a filename
and it fuzzy-matches against every file in the project. Picking a file
inserts a reference — the file's content is attached to the next message
the AI sees (without pasting it in the chat UI).

A mentioned file is only sent if it is a text file inside the project. A
path that leads outside it (`@../notes.txt`, an absolute path, a link
pointing elsewhere), a secrets file such as `.env`, a file containing
what looks like a password or key, and a binary file are left out, and
the chat says which and why. A file over 200,000 characters is cut to
that length. The same rules decide which project files are picked
automatically: links are never followed out of the project.

### Drag and drop

Drag any file from your OS file manager (or from the file explorer panel)
into the chat area. A drop overlay appears. Release to attach. Images are
sent as vision inputs if the model supports them.

### Manual attach

Click the paperclip icon to open a file picker.

### Clearing attachments

Attachments show as chips above the input row. Click the `×` on a chip to
remove one, or press `Esc` to clear all pending attachments.

## Tools

The AI can invoke **tools** to take action. Tools come from three places:

1. **Built-in tools**: file read/write/edit, listing, plain-text file
   search, run shell commands in the sandbox, git operations, web
   search, etc.
2. **MCP tools**: whatever the servers in `Settings → MCP` expose. See
   **[MCP Servers](MCP-Servers)**.
3. **Project-aware tools**: wired in once a project is open
   (ToolRegistry) — these know the project root and refuse operations
   outside it.

### Approval policy

Destructive or sensitive tools require approval. A modal dialog shows the
tool name, arguments, and a preview. You can:

- **Approve once** — run this invocation, but ask again next time.
- **Approve always for this session** — skip for the rest of the session.
- **Reject** — tell the AI the tool call was denied (it will continue
  reasoning).

### How long the AI works on its own

Each **round** is the AI calling one or more tools and then reading the
results. It keeps going round after round until it answers, up to
**Settings → AI → Max Tool Rounds** (default 50). The status line under
the input shows the round count ("Analyzing results… (round 12 of 50)").

When the limit is reached the AI pauses with a note and a **Continue**
button, which gives it another full set of rounds from where it stopped.
You can also just type a new message instead. It also pauses early if it
makes the exact same tool call three rounds in a row, since that usually
means it's stuck. **Stop** works at any point during a run.

### Agent mode

By default the AI stops for approval before every file edit and every
command. For a task like "add a retry to the upload and make the tests
pass" that is a card for each edit and each test run. **Agent mode**
lets it work through the task on its own and leaves the review to the
end.

Turn it on with the **Agent** pill next to the model picker, or type
`/agent on`. The pill is filled while the mode is on, and the choice is
remembered between sessions.

While it is on, these run without an approval card:

- **Edits to project files** (`file_write`, `file_patch`).
- **Commands that check the work**: tests, linters, type checkers,
  formatters and builds. For example `pytest`, `python -m pytest`,
  `ruff`, `mypy`, `npm test`, `npm run lint`, `tsc`, `eslint`,
  `cargo test`, `go test`, `make test`.

Everything else still asks, exactly as before:

- deleting files or folders
- `git_commit`
- installing packages, and any other shell command
- anything that changes Docker, Kubernetes, a database or AWS
- MCP tools you haven't set to run without asking
- a check command pointed outside the project (an absolute path, `~`
  or `..`), since formatters rewrite what they are given

The limits that apply to approved commands still apply: no shell
operators, no `sudo`, nothing outside the project folder, and CI,
workflow and git-hook files stay off limits.

**Reviewing what it did.** Every file the AI edits in Agent mode is
listed in the **Changes** tab with a diff and a **Rollback** button.
That includes files rewritten by a command that ran without a card,
such as `ruff format`, `black` or `eslint --fix`: the project is
compared before and after the command. Dependency folders, build
output, caches, binary files and files git ignores are left out, and a
changed file over 512 KB is named in the run summary but can't be
rolled back from the tab. A file you save in the editor while a command
is running is yours and is not listed. The comparison can't prove who
wrote a file, though (a save from another program looks the same), so
rolling back a change found this way always asks first. If you press
**Stop** during a command, the command and everything it started are
ended, and what it had already changed is still listed.
Several edits to one file are shown as a single change from the
content before the first edit. When a run ends, the chat shows which
files were edited with a **Review changes** button that opens the tab.
Rollback restores the file as it was (or removes a file the AI
created). If you have edited the file since, it asks before discarding
your edit. **Clear** tidies finished entries out of the list without
touching your files. The list belongs to the project: opening another
project shows that project's own changes, and coming back restores
this one's.

**What you are trusting.** A test run executes your project's code,
including code the AI has just written, so Agent mode means letting
the AI run code in the project without checking each step first. Use
it in projects you trust, keep the work in git so a bad run is easy to
discard, and leave it off when you want to approve each step. **Stop**
works at any point, and the round limit above still applies.

Agent mode and [Bootstrap mode](#bootstrap-mode) are separate: Agent
mode never installs packages on its own. Turn Bootstrap on as well if
a task needs installs to go through without a card.

### Bootstrap mode

Greenfield projects need a lot of shell commands up front — `npm
install`, `pip install -r`, `go mod tidy`, `cargo new`, etc. Approving
each one individually is friction. The **Bootstrap** button in the
chat panel header relaxes `shell_exec` approval for **15 minutes** so
scaffolding commands run without dialogs.

- Click **Bootstrap** → the button flips to **Bootstrap · M:SS**
  with an amber background and a live countdown.
- Click again (or let it expire) to revert.
- **Only `shell_exec`** is relaxed. Everything else that normally
  requires approval (`git_commit`, `db_query`, mutating docker/k8s)
  still prompts.
- The window is tracked via monotonic clock so system-clock changes
  can't extend or shrink it.

### Empty-project directive

When you open a truly empty folder (no `pyproject.toml` / `package.json`
/ `go.mod` / etc. and no source files), the chat system prompt gains
this directive:

> *"This project directory is empty or has no recognisable source
> files. BEFORE calling create_plan or writing any files, you MUST ask
> the user which stack/framework they want."*

This stops the model from silently scaffolding Next.js or Django when
you had a specific stack in mind. Pair it with Bootstrap mode for a
smooth "build me X" experience — answer the stack question, approve
the plan, click Bootstrap, let the scaffolding run.

### Sandbox

Shell commands run inside a sandbox rooted at the project directory. The
sandbox enforces:

- **Read confinement** to the project root (symlink escapes blocked).
- **Write confinement** to the project root (tempdirs and `/tmp` allowed).
- **No network** by default.
- **No arbitrary `sudo`**.

See `src/polyglot_ai/core/sandbox.py` for the exact policy.

## Workflows

Workflows are **repeatable multi-step AI investigations** defined in YAML.
Instead of typing a sequence of prompts manually, you define them once and
run them with a single command. Each step is injected into the chat as a
user message — the AI responds using tools (Playwright, shell, K8s,
Docker, DB, Git) as needed, then the engine advances to the next step.

### Running a workflow

| Command | Description |
|---------|-------------|
| `/workflow` | List all available workflows |
| `/workflow seed` | Copy bundled defaults into `.polyglot/workflows/` |
| `/workflow verify-deploy --url https://staging.example.com` | Run a workflow with inputs |

### Bundled workflows

18 workflows ship out of the box, organized by category:

#### QA & Testing
- **verify-deploy** — Navigate to a URL, take a screenshot, check for
  console/network errors, and summarize pass/fail. Requires Playwright MCP.
- **reproduce-bug** — Plan reproduction steps, execute them in the browser,
  capture evidence, and write a structured bug report.
- **record-test** — Describe a test scenario in plain English, the AI
  analyzes the website, executes the scenario, generates Playwright test
  code, and saves it to your project. See [Record Test](#record-test-workflow).
- **record-test-interactive** — Launch a real browser, click through your
  test scenario while Playwright records every action, then the AI
  enhances the raw recording into production-quality test code with robust
  selectors, assertions, and fixtures — and validates by running the test.
  See [Record Test Interactive](#record-test-interactive-workflow).
- **playwright-planner** — Explore a web app with Playwright MCP and
  produce a human-readable Markdown test plan in `specs/`. Stage 1 of the
  Playwright Test Agents loop.
- **playwright-generator** — Read a Markdown test plan from `specs/` and
  produce executable Playwright tests in `tests/`, verifying selectors
  live against the running app. Stage 2 of the loop.
- **playwright-healer** — Run a failing Playwright test, inspect the live
  DOM, and propose a unified diff for approval before any code is
  rewritten. Stage 3 of the loop.

#### Arduino & Microcontrollers
- **arduino-scaffold** — Scaffold a new Arduino / MCU project from the
  bundled starters.
- **arduino-cpp-build** — Compile a C++ Arduino sketch with `arduino-cli`
  and upload it to the board.
- **arduino-python-flash** — Upload a Python script to a microcontroller
  running MicroPython or CircuitPython.

#### DevOps & Operations
- **infra-health-check** — Comprehensive K8s cluster and Docker container
  health assessment with traffic-light status (HEALTHY/WARNING/CRITICAL).
- **incident-response** — Structured incident investigation: triage,
  collect error evidence, check recent changes, assess mitigation options,
  generate an incident report with comms template.
- **investigate-failure** — Check CI status, inspect K8s pods and logs,
  review recent commits, and correlate into a root-cause report.
- **pre-deploy-check** — Validate manifests, dry-run against the cluster,
  check current health, produce a go/no-go deployment decision.
- **resource-optimization** — Find waste: oversized requests, idle pods,
  unused images, right-sizing recommendations, cleanup opportunities.

#### Security & Database
- **security-audit** — Scan IaC files and live cluster for security
  vulnerabilities. Checks Terraform, K8s manifests, Dockerfiles, Helm
  charts, and running container configs. Produces a severity-ranked report
  with remediation code.
- **db-migration-check** — Validate database state before or after a
  schema migration. Reviews migration files, runs data integrity queries,
  assesses downtime and rollback risk.

#### Infrastructure as Code
- **build-infra** — The flagship workflow. Analyze your project, propose
  cloud architecture with tradeoffs, generate modular Terraform, create
  CI/CD pipelines, validate, plan, and deploy — with approval gates at
  every stage. See [Build Infrastructure](#build-infrastructure-workflow).

### Writing your own

Create a `.yml` file in `.polyglot/workflows/` inside your project:

```yaml
# .polyglot/workflows/hello-test.yml
name: Hello Test
description: Simple test workflow
inputs:
  - name: greeting
    description: What to say
    default: "Hello World"
steps:
  - name: Greet
    prompt: "Say this greeting to the user: {{greeting}}"
```

**Fields:**

| Field | Required | Description |
|-------|----------|-------------|
| `name` | yes | Display name shown in `/workflow` listing |
| `description` | no | Short summary shown in the listing |
| `inputs` | no | List of input parameters |
| `inputs[].name` | yes | Variable name (used in `{{name}}` placeholders) |
| `inputs[].description` | no | Shown when prompting for missing inputs |
| `inputs[].required` | no | Default `true`. If true and not provided, workflow won't start |
| `inputs[].default` | no | Fallback value when the user doesn't pass `--name value` |
| `steps` | yes | Ordered list of steps |
| `steps[].name` | yes | Step label shown in the chat |
| `steps[].prompt` | yes | Template string — `{{variable}}` placeholders are replaced with input values |

### How it works under the hood

1. `/workflow name --key value` parses the command and loads the YAML
2. Input validation fills defaults and checks required fields
3. For each step: the prompt template is rendered → injected as a user
   message → `_stream_response()` runs the full tool-calling loop → the
   AI responds with tool calls as needed
4. On completion a `workflow_run` note is attached to the active task
5. The chat input is locked during execution (a guard prevents double-send)

Project-local workflows in `.polyglot/workflows/` **override** bundled
defaults with the same filename.

### Record Test workflow

The `record-test` workflow turns plain-English test descriptions into
production-ready Playwright code. The AI autonomously analyzes the target
website, executes the scenario, and saves the test file to your project.

**Example:**
```
/workflow record-test --url https://myapp.com --scenario "login with admin/pass, search for laptop, add cheapest to cart, go to checkout"
```

For TypeScript output:
```
/workflow record-test --url https://myapp.com --scenario "sign up flow" --language typescript
```

**What happens (5 steps):**

| Step | What the AI does |
|------|-----------------|
| 1. Analyze page and plan | Navigates to the URL, screenshots it, inspects the DOM, and adapts the plan to the **actual page** — if the scenario says "login" but the button says "Sign in", it uses "Sign in" |
| 2. Execute scenario | Runs each action with Playwright, taking screenshots. Adapts on the fly — handles modals/popups, scrolls to find elements, tries alternative selectors if needed |
| 3. Capture evidence | Compiles a structured action log with Playwright locators (`get_by_role`, `get_by_label`), wait conditions, and assertions |
| 4. Generate test code | Produces a complete Playwright test file with configurable credentials, base URL, proper fixtures, and robust locators |
| 5. Save to project | Writes the file to your `tests/` directory and tells you how to install dependencies and run it |

**Key feature — adaptive execution:** The AI doesn't follow a script
blindly. It analyzes the actual website, adapts to what it sees, handles
unexpected popups, and retries with alternative selectors when elements
aren't found.

**Workflow compatibility** depends on the selected model's tool support. Use a model marked **Tools** and check that the required integrations are connected.

### Record Test Interactive workflow

The `record-test-interactive` workflow is the **hybrid approach** — you
click through the site while Playwright records, then the AI transforms
the raw recording into hardened, production-ready test code.

**Example:**
```
/workflow record-test-interactive --url https://myapp.com --test_name patient_registration
```

For TypeScript output:
```
/workflow record-test-interactive --url https://myapp.com --test_name checkout --language playwright-test
```

**What happens (5 steps):**

| Step | What the AI does |
|------|-----------------|
| 1. Install & Launch | Installs Playwright browsers if needed, then opens a real browser at your URL via `playwright codegen`. You click through your test scenario — every action is recorded |
| 2. Read & Analyze | Reads the raw recording, identifies fragile CSS selectors, hardcoded values, missing waits, and actions without assertions |
| 3. Enhance | Rewrites the code applying 10 mandatory hardening rules (see below) |
| 4. Setup & Save | Normalizes `test_name` → safe Python identifier, backs up any existing test file, creates virtualenv if needed, installs `pytest-playwright`, sets up `conftest.py` and `pyproject.toml`, saves the test file |
| 5. Validate & Auto-fix | Runs the test (sourcing `env.sh` if present for credentials). If it fails, reads the error, fixes the code, and retries up to 3 times. Raw recording is kept on disk until the test passes so you can always diff. |

**10 hardening rules applied in Step 3:**

1. **Replace ALL CSS/XPath selectors** with `get_by_role`, `get_by_label`, `get_by_text` (priority order)
2. **Kill all `.nth()` and `.first`** — scope to parents, filter by content
3. **Smart waits** — no `time.sleep`, no `networkidle` on SPAs — element-based waits only
4. **Assertions after every action** — login, form submit, navigation, data creation
5. **Extract all hardcoded values** — credentials to `os.getenv()`, dynamic data to `uuid`
6. **Proper pytest-playwright structure** — fixtures, authenticated page, imports
7. **Explicit dropdown/datepicker handling** — wait for options to be visible before clicking
8. **Section comments** — `# Step 1: Login`, `# Step 2: Fill form`, etc.
9. **Error resilience** — default timeouts (15s actions, 30s navigation)
10. **Clean up codegen artifacts** — remove boilerplate, redundant waits, duplicate clicks

**Autonomous execution:** The workflow runs in autonomous mode — it never
asks "Should I go ahead?". The AI installs dependencies, saves files,
runs tests, and fixes failures without prompting.

**Credentials (security):** The validator runs pytest inside a
subshell that first `source`s `env.sh` (if present). Put your test
credentials there — e.g. `export TEST_USER="alice"`. The workflow
**never** writes credentials into the test source code, and if
`env.sh` is missing it only creates it with empty placeholders. Add
`env.sh` to `.gitignore`.

**Safe filenames:** Whatever you pass for `--test_name` is
normalized before writing any file: lowercased, non-alphanumeric
characters collapsed to `_`, digit-first names get a `t_` prefix.
So `"My Login Test!"` becomes `tests/test_my_login_test.py` — a
valid, importable Python module. If a test file with that name
already exists, it's backed up to `.bak` first.

**Recording kept on failure:** `recorded-test-raw.txt` stays on
disk if the 3 retries all fail, so you can diff the enhanced code
against the original Playwright capture. It's cleaned up only after
a passing run.

**record-test vs record-test-interactive:**

| Feature | record-test | record-test-interactive |
|---------|------------|------------------------|
| Who clicks? | AI clicks autonomously | You click, Playwright records |
| Best for | Simple flows (login, navigation) | Complex forms, dropdowns, date pickers |
| Selectors | AI picks selectors during execution | Playwright captures exact selectors, AI hardens them |
| Validation | No auto-run | Auto-runs the test, fixes failures up to 3x |
| Project setup | Saves test file only | Creates venv, conftest.py, pyproject.toml, installs deps |

### Build Infrastructure workflow

The `build-infra` workflow is an **architecture-first infrastructure
copilot**. It doesn't just generate Terraform — it analyzes your project,
proposes cloud architecture with tradeoffs, and walks you through the
entire deployment lifecycle with approval gates at every stage.

**Example:**
```
/workflow build-infra --provider aws --goal "deploy this Flask API with Postgres for production"
```

```
/workflow build-infra --provider linode --goal "deploy this hobby app cheaply"
```

**What happens (8 steps):**

| Step | What the AI does | Approval needed? |
|------|-----------------|-----------------|
| 1. Analyze project | Reads your codebase to identify stack, DB needs, scale signals | No (read-only) |
| 2. Propose architecture | Designs cloud architecture with component diagram, alternatives, cost estimates | No (read-only) |
| 3. Confirm design | Presents decision checklist (compute, DB, networking, scaling, budget) | No (read-only) |
| 4. Generate Terraform | Creates modular .tf files: main, variables, outputs, providers, tfvars, README | Yes (file writes) |
| 5. Generate CI/CD | Creates GitHub Actions workflow for plan-on-PR, apply-on-merge | Yes (file writes) |
| 6. Review & validate | Runs `terraform fmt`, `terraform validate`, AI security review | Yes (shell commands) |
| 7. Plan deployment | Runs `terraform plan`, summarizes what will be created/changed/destroyed | Yes (shell commands) |
| 8. Post-deploy verify | Checks outputs, health endpoints, browser smoke test, deployment summary | No (read-only) |

**Supported providers:** AWS, Linode, DigitalOcean, Cloudflare, GCP, Azure

**Key design principle:** Architecture first, not code first. Steps 1-3
are about understanding your project and designing the right
infrastructure. Terraform is the artifact, not the product.

### DevOps workflow examples

```
# Health check before a maintenance window
/workflow infra-health-check --namespace production

# Incident response when a service is down
/workflow incident-response --service payment-api --symptom "5xx errors" --severity sev1

# Security audit of your infrastructure code
/workflow security-audit --scope full --namespace production

# Find wasted resources and right-size
/workflow resource-optimization --namespace default

# Validate before deploying
/workflow pre-deploy-check --manifest_path k8s/production/ --environment production

# Check database before/after a migration
/workflow db-migration-check --connection mydb --phase pre
```

### Tips

- **Playwright workflows** (verify-deploy, reproduce-bug, record-test,
  record-test-interactive) need the Playwright MCP server connected in
  the MCP panel. The interactive workflow also needs a display (it opens
  a real browser window for you to click through).
- **DevOps workflows** need `kubectl` and/or `docker` available on
  your machine with appropriate cluster/daemon access.
- **Build Infrastructure** needs the cloud provider's CLI and Terraform
  installed (`aws`, `linode-cli`, `terraform`).
- **Keep steps focused.** Each step is a single AI turn — don't try to
  pack too much into one prompt.
- **Use defaults** for optional inputs so workflows are quick to run
  without flags.
- **Stronger models = better automation.** For complex multi-step
  workflows, use GPT-4o/4.1, Claude Sonnet/Opus, or Gemini 2.5 Pro.

## Plans

For complex asks, the AI can emit a **plan** — a checklist of steps the
chat panel will execute in order. The plan appears in a dedicated **Plan**
sidebar panel with:

- Step name + description
- Status: pending / running / done / failed
- Per-step output

You can pause, resume, or cancel a plan from its header. Failed steps can
be retried without re-running the successful ones.

## MCP integration

When MCP is connected, the chat panel automatically includes the MCP tool
definitions in the tool list it sends to the model. Reconnects trigger a
refresh on the GUI thread so tools become available on the next message.

See **[MCP Servers](MCP-Servers)**.

## Panel awareness (the AI sees what you see)

Ask "can you see the Docker panel?" or "what have I got selected in
Git?" and the AI looks: the `panel_read` tool gives it what a panel is
showing right now as text. That is its lists, tables and trees (with
the selected rows marked and collapsed branches named but not opened),
labels, chosen filters, what is typed in a search box, and which tab is
open. It works for Files, Search, Git, MCP servers, Database, Docker,
Kubernetes, Tests, Tasks, Today, AWS, Plan, Changes, Review, Usage and
CI/CD. You can use `panel_read` without opening a project. The terminal
has its own tool, `terminal_read`.

- The system prompt only names the panels and says which one you have
  in front. What a panel shows is fetched when the AI needs it, not
  sent with every message.
- It is read-only: the AI cannot click anything through it.
- It runs without asking, except for the **Database** panel, which can
  be showing the rows of your last query. Reading that asks first, as
  running a query does. Switching panels while the approval card is open
  keeps the original target.
- The reader skips hidden widgets and masked input fields. It redacts
  recognized credential patterns before shortening long logs or cells.
- It needs a model that can use tools.

The chat's system prompt is also enriched with two kinds of
cross-panel context — **neither requires a task to be active**:

1. **`ACTIVE TASK` block** — when a task is active: title, kind, state,
   branch, description, checklist, files touched.
2. **`PANEL STATE` block — most recent code review** — after any run in
   the Review panel the chat's next turn sees mode, file list, finding
   counts, top 5 most severe findings, and a nudge to call
   `get_review_findings` for drill-down.

The `get_review_findings` tool is auto-approved and standalone — it
reads from `core.panel_state` and returns JSON filtered by `severity`
(including the `high+` shorthand) and/or `file` substring. See
[Tests and Review](Tests-and-Review.md) for the full contract.

## Task integration

If a **task** is active, the chat panel additionally:

- On first persist, writes the conversation's ID to the task's
  `chat_session_id` so activating the task again reloads this conversation.
- Records every assistant reply on the task timeline (a lightweight
  `ai_response` note).

See **[Tasks and Today](Tasks-and-Today)**.

## Exporting

Right-click a conversation → **Export as Markdown…**. Saves a `.md`
file with:

- Title, model, created/updated timestamps, export time
- Full message history (system messages are skipped), with each
  assistant heading naming the model that produced it
- Tool calls as fenced JSON blocks and tool results as fenced text
  blocks

## Usage tracking

Every completion writes token counts and cost to the usage database. See
**[Settings → Usage dashboard](Settings-and-Shortcuts#usage-dashboard)** to
see spend per day, per provider, per model.

## Tips

- **Use `@`** rather than pasting file contents — it keeps the chat UI
  readable and avoids duplicated context.
- **Start a new conversation per task**, or let the task workflow do it for
  you. Chat panels with 500+ messages get slow and run up the token bill.
- **Use branching** to explore alternatives instead of editing and losing
  history.
- **Pin long-running conversations** so they don't get pushed down the list.
- **Set a category** per conversation so the filter buttons actually help.
