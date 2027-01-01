# Chat

The Chat panel is the AI surface of Polyglot AI. It lives in a dockable
panel on the right side of the window and is available from anywhere in the
app. Toggle it with `Ctrl+Shift+A`.

[Connect an account or key](Getting-Started#set-up-an-ai-provider) · [Switch providers](#switching-model-mid-conversation) · [Use AWS tools](AWS#the-ai-can-use-aws-too)

## Start a conversation

An empty chat shows the current project name. Choose **Explore the
project** (`/explain`), **Run project tests** (`/test`), **Review my
changes** (`/review`), **Audit existing code** (`/audit`), **Build with
a reviewer** (`/loop`) or **Review a pull request** (`/pr`). Each choice
puts a draft in the message box. Add details, such as a PR number after
`/pr`, then send when ready. You can also type a question directly.
Existing drafts and attachments stay in place.

Sending **Review my changes** without an argument selects **Working
Changes** and reviews the unstaged Git diff, even if you last ran an
audit. To review staged files, choose **Staged Changes** in the Review
tab. To include a new untracked file, stage it first. A branch argument
selects **Branch vs Main**.

Without a project, choose **Open a project**, browse commands with
`/help`, or check your session with `/status`. **Connect an AI provider**
opens Settings if you haven't configured one yet. You can sign in with
ChatGPT, Claude or Gemini, or use an API key.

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

### Choosing a command from the list

From 0.18.38, typing `/` in an empty input opens a list of the commands
just above it, each with a line saying what it does. Keep typing to
narrow it (`/co` leaves `/commit`), or choose from it:

| Key | What it does |
|-----|--------------|
| **↑** / **↓** | Move through the list |
| **Enter** or a click | Choose the highlighted command |
| **Tab** | Fill the command in without sending it |
| **Esc** | Close the list and keep what you typed |

Choosing `/help`, `/status` or `/new` runs it immediately. If you type
`/cl` and press **Enter**, the input fills in `/clear`. Press **Enter**
again to clear the conversation. Typing the full command, clicking its
row or deliberately selecting it with the arrow keys and pressing
**Enter** runs it directly. Backspacing out of a prefix resets the
automatic highlight.

For commands that take arguments, choosing a suggestion adds a space
so you can enter a branch, task or message. Press **Enter** to send it.
Typing `/review` in full and pressing **Enter** still starts a review.

The list closes once you type a space, and it does not open for a `/`
later in a message or for a path such as `/home/me/notes.txt`.

### Quick reference

| Command | Description |
|---------|-------------|
| `/help` | Show the list of commands |
| `/status` | Show session info — project, provider count, message count, MCP servers |
| `/new` | Start a fresh conversation (same as clicking **+ New**) |
| `/clear` | Clear the message area and reset the conversation |
| `/model [name]` | Show the current model, or switch to one matching `name` |
| `/agent [on\|off]` | Show whether Agent mode is on, or switch it — see [Agent mode](#agent-mode) |
| `/review [branch]` | Review unstaged changes or select Branch vs Main with a branch argument |
| `/fix [issue]` | Ask the AI to analyze and fix an error or failing test |
| `/test [command]` | Run tests (auto-detects framework if `command` is omitted) and fix failures |
| `/explain [target]` | Ask the AI to explain the current project or a specific target |
| `/commit [message]` | Stage changes and commit; generates a message if omitted |
| `/git [command]` | Run a git command (no arg → current status) |
| `/workflow …` | Run a multi-step workflow — see [Workflows](#workflows) below |
| `/loop [task] [--builder M] [--reviewer M] [--rounds N] [--floor S] [--depth D] [--security M] [--from-commit] [--audit]` | One model builds, another reviews, until approved — see [Review loop](#review-loop). No task opens its setup |
| `/audit [what to look at]` | The reviewer reads the code as it is and lists what it finds; you choose which findings the builder fixes — see [Reviewing a project you already have](#reviewing-a-project-you-already-have). Takes the same options as `/loop` |
| `/pr [number, link or list] [--depth D]` | [Review a GitHub pull request or GitLab merge request](#reviewing-a-pull-request). GitHub posting requires confirmation |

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
model's name, id or provider. For equally close matches, the picker prefers a subscription.
Use a full ID such as `openai:gpt-5.5` to specify the API key.

```
/model sonnet        → Claude Sonnet 5.6
/model opus 4.8      → Claude Opus 4.8
/model o4-mini       → o4-mini
/model nope          → "Model 'nope' not found"
```

#### `/agent [on|off]`
Without an argument, says whether [Agent mode](#agent-mode) is on.
`/agent on` and `/agent off` switch it, the same as clicking the
**Agent** pill next to the model picker.

#### `/review [branch]`
Sending `/review` selects **Working Changes** for the unstaged Git
diff. This also applies when you start from **Review my changes**.
The app remembers the requested mode for that run even if you change
the dropdown while the review starts. To review only staged files,
choose **Staged Changes** directly in the Review tab.

If the selected diff is empty, the panel points out staged or untracked
files and suggests where to review them. It reports a clean working tree
only after Git confirms it. A failed Git command shows an error. An empty
branch comparison says nothing about local edits.

When you open a subfolder of a larger repository, the review covers only
that folder and its descendants. Paths are relative to the open folder.
Open the repository root to include sibling projects. The panel uses
consistent Git prefixes and preserves Unicode filenames. If it cannot
read all file headers, the review fails and the task history shows the
failure. Resolve any merge conflicts and try again.

Opening a different project or starting another review clears the previous
result, the copy action and the findings available to chat. A late reply
from an earlier review cannot replace the current result or add a note to
the new project's task, even if you switch back.

Adding a branch argument selects **Branch vs Main**. The Review panel
compares HEAD to the merge base with local `main`, falling back to
`master`. It does not resolve an arbitrary remote reference from the
argument. The next AI turn can read the findings via `get_review_findings`.

```
/review              → review unstaged changes
/review main         → review changes since branching from main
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

To have a second model check the first one's work without switching by hand, run the [Implement and Review](#two-models-on-one-task) workflow, or choose a reviewer under **Reviewed by** in the [Review panel](Tests-and-Review#who-reviews).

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

**Regenerate** and **Edit & resend** start a separate chat for the revision.
The original stays in history. The revision keeps the messages before
the selected point, including completed tool calls and their results.
Editing the second of two identical prompts keeps the first one intact.
If an older chat contains a tool result without its matching call, you
can still inspect it. The app leaves it out of future model requests.

Chat saves keep each batch of new messages together in SQLite. If saving
fails partway through a tool exchange, the previous saved history stays
intact. Retrying the save writes the pending messages once. A new chat
appears in history after its first successful save. A failed individual
write is rolled back before the next chat save begins, even when the
request was cancelled while SQLite was starting the write. Deleting a
chat cancels a pending load of that chat only. If you select B while
viewing A and delete A or C while B loads, B still opens. Deleting the
selected chat without another selection opens an empty chat and leaves
neighbouring conversations closed. Finish or stop active work before
confirming **Clear History**.

### Stop streaming

A red **Stop** button appears while the model is working.
Press it to cancel. The partial reply is kept.

### Sending a message while the AI works

*(from 0.18.49)* You don't have to wait for a run to end. Type a follow-up
and press Enter: it waits above the message box, where you can **Edit** or
**Remove** it, until the AI can read it.

| What is running | When the message is read |
|---|---|
| A reply without tools | As soon as the reply ends, as your next message |
| An Agent run, or any reply that uses tools | After the current tool finishes. Pending changes wait for the AI to read your message and reconsider them |
| A workflow | The same, in the step that is running |
| A review loop | By the builder, at its next step. The reviewer then checks the work against it too |

- A follow-up cannot undo a tool that has already started. Project inspection
  can continue while your message waits. Pending writes, shell commands and
  external tool calls must be requested again after the AI reads your message.
- If a message arrives while an approval card is open, even an approved
  action waits for the AI to reconsider it.
- A correction addressed to the builder during review, security checks or
  commit drafting supersedes approval of the earlier request. The builder
  receives it before editing again. The reviewer must check the updated
  request even when the files stay the same. At the round limit, choose
  **One more round** to continue. A verification-only loop stays read-only
  and returns the follow-up to the message box. After the review has ended,
  send a new message for further work. Simple status questions such as
  “What next?” return to the message box if the review ends first.
  A request such as “Could you add tests?” still requires another review.
- Chat, Agent and review loops check queued screenshots together before
  taking any of the waiting instructions. If a screenshot changes or
  disappears while queued, the affected batch returns to the message
  box. Remove or replace the attachment and resend. Once the checks
  pass, models with vision receive the checked copy even if the file
  changes before the request leaves the app. Later reviews
  and reopened loops still check the stored file against its saved digest.
  Pressing Enter again also checks the copy against the original preview.
  A missing or changed image keeps the draft in the composer, even when
  the replacement has the same file size. To send text alone, remove the image.
  A review loop also pauses approval if it cannot deliver the batch.
  To discard the correction, clear the draft and its attachments and
  send an explicit instruction to continue without it.
- After **Stop**, an error or an automatic pause that ends the run, a waiting message returns to the
  message box. Nothing is sent until you press Enter.
- Each follow-up is addressed to the model selected when you press Enter.
  An active run can still read a message addressed to it after you switch
  models. If a new turn would send the message to a different model, it
  returns to the message box with its files. In an ordinary Agent run,
  a correction for another model stops a pending write, command or
  external tool call. The draft returns to you so you can send it to
  the new model. Read-only inspection can finish.
- A review loop keeps its original builder for every round and continuation.
  If you select a different model and queue a message for it, the message
  and its files return to the message box when the loop ends.
- Commands such as `/new` can't run until the AI has finished.

### Monitoring an Agent or review loop task

The live strip near the message box shows the current stage, review round,
elapsed time, time since the last activity and queued messages. Open
**Activity** for the model, recent steps, tool rounds, input tokens and
connection retries. The timer can increase during a long shell command or
while a provider prepares a reply. A quiet period alone does not prove a hang.

- **Chat**, **Plan** and **Agent** stay locked while a request runs. The
  app checks the original conversation, project, tools and mode before
  running a tool, including after an approval. If you open another project
  while waiting for a reply, a pending edit cannot move to that project.
  A file operation already in progress can finish in the original project,
  even if you switch during a backup. The conversation also stays in the
  original project's history, including when its first save happens after
  the switch. Your next message in the new project starts a fresh chat
  automatically. You can read a saved chat from another project in the
  history list. Reopen its project to continue that conversation.
- Wait for the current run to finish or click **Stop** before opening
  another chat. Tool results stay with the chat that requested them.
  If you select several saved chats in quick succession, only the latest
  selection loads its messages and task notes into the panel.
  The history sidebar also ignores late results from a previous project,
  category or search. Saving, renaming, pinning or deleting a chat
  refreshes the list using the current filters.
- **Pause** lets the current operation finish and waits before the next
  model request or tool. **Resume** continues the same run. A pause doesn't
  undo an edit, interrupt an active command or grant permission. If you
  pause while the app checks a branch or project, it repeats that check
  before sending a request or starting a tool. Corrections sent while
  paused can still prevent a pending write. If you resume and immediately
  pause again before a tool starts, even an approved tool waits.
  If you queue an instruction while paused, the Agent or builder includes
  it in the first reply request after **Resume**, even if the app had
  already prepared that request.
- **Stop** cancels the run. A stopped review keeps its saved state. Its
  resume summary lists recorded rounds, changed files, outstanding
  requirements and checks where available, followed by the next step.
  Chat keeps completed tool results and marks calls with missing results
  as cancelled or skipped. When you reopen an interrupted chat, the app
  fills gaps in the conversation without running tools again. An interrupted
  command might already have changed files. Inspect them before retrying.
- If the agent pauses at a checkpoint, the report distinguishes repeated
  calls, insufficient progress and a tool round limit. Use **Continue**
  or the named loop action. An actual question still needs your answer.

#### Optional task limits

Open **Settings → AI**. The settings apply to new runs across projects.
Each task has its own counters. The builder, reviewer, security review,
task notes and commit draft share the same allowance in a review loop.

| Setting | Default | Behavior |
|---|---|---|
| Active minutes per task | Off | Excludes manual pauses and time spent waiting for tool approval. |
| Input tokens per task | Off | Counts reported input, including cached input. With a limit enabled, missing usage on a reply is estimated from the request. |
| Connection retries per task | 1 | Up to five automatic retries with increasing delays. Off disables task retries. |
| Most Tool Rounds | 200 | Limits tool rounds for one message. **Continue** grants fresh tool rounds. |

Set the maximum review rounds in **Review Loop** settings. The existing
default is three. Time and input limits are checked between requests and
after Agent tool rounds. The app warns at 80% when a check falls in the
warning range. One request or tool batch can cross the limit before the
next check. These controls cannot enforce a precise provider bill.
Resuming after a time or input limit grants a fresh time and input allowance.
An ordinary checkpoint preserves the allowance. Review loops save counters
with their conversation. Provider libraries may also handle transport retries.

Automatic recovery covers temporary connection errors, timeouts and
overloaded providers. The existing stream guard can discard an unfinished
tool request and ask again without executing it. Only the replacement reply can supply the step result, tool calls or review verdict.
The app discards text from the interrupted attempt, including any earlier
completion marker. The interrupted attempt
counts toward the input limit, even if the provider only started composing
a tool call. If usage is missing, the app estimates the request size.
The review report counts each attempt separately, even when a retry
fails or you press **Stop**. It includes the input, output and cached
tokens the provider reported for each attempt. Missing usage stays
unknown. Estimates used to enforce the budget stay out of reported totals.
When the limit has been reached, the retry waits for your decision.
If you send a correction while the Agent or builder waits to retry,
the next attempt includes it once. Messages for another model stay separate.
If that correction replaces an optional completion check, it becomes a
required builder request. If the request fails, the loop stops before
independent review and keeps the correction for the next attempt.
The app keeps corrections out of task notes, commit drafts and independent
review requests until the builder has received them.
The retry itself never replays an executed tool. Rejected permissions,
account limits and billing failures remain decisions for you.

### Knowing the AI is still working

From 0.18.37, a line with three moving dots stays at the end of the
conversation for as long as a run is going, including the quiet stretches
between tool calls. It names what is happening and, once that has taken
more than a couple of seconds, counts the time:

| The line says | What is happening |
|---|---|
| **Thinking…** | The request has been sent and the model has not answered yet |
| **Writing…** | The reply is arriving |
| **Preparing the next step…** | The model is composing a tool call, such as the contents of a file. Nothing shows in the conversation while it does |
| **Writing src/app.py…** | *(from 0.18.49)* The model is writing the contents of that file. It is saved once the whole request has arrived |
| **The reply broke off. Asking again…** | *(from 0.18.49)* The connection dropped or the model stopped making progress. The app retries once when safe. It allows 10 minutes before the first response, while thinking, or for providers that send tool calls in one piece. Otherwise it allows 3 minutes. Empty updates, status messages and token counts don't restart the timer. |
| **Running command…**, **Reading file…** and so on | A tool is running. A slow command keeps counting here |
| **Analyzing results… · round 4 of 50** | The model is reading the tool results and deciding what to do next |
| **Waiting for your approval** (amber, not moving) | Nothing is running. The AI needs you to approve or reject the card above |

When the line disappears the run is over. The same status is repeated
under the input box, so it is still in view if you scroll up. Long tool
names shorten to leave room for the timer. Hover over a shortened name
to see it in full.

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

A long Agent run is a single turn that grows with every tool call. From
0.18.37, when it no longer fits, Chat shortens earlier tool output and
large arguments first. If needed, it leaves out whole exchanges, oldest
first. Each call stays with its result. **Context** shows how many steps
were shortened or left out.

Chat uses any remaining space to summarize omitted calls. The summary
prioritizes rejected, blocked and failed actions. When a result doesn't
confirm the outcome, Chat marks it unknown. The summary omits raw commands,
queries, URLs and tool output. It can shrink to counts or disappear to
keep the latest step intact. These changes affect only the outgoing request.

**Task notes.** At about 80% of the input limit, Chat can ask the model
to summarize the objective, constraints, decisions, changes, blockers and
remaining work. This uses a separate request with its own budget and no
tools. When earlier steps no longer fit, Chat can include those notes
as history. They grant no permission to act.

Chat keeps the latest notes with the conversation. Short requests such
as “continue”, “carry on” or “keep going” resume the current task, even
after reopening the conversation. A new request gets a separate task ID,
even if its wording matches an older one. Forks don't inherit saved notes.

Chat filters recognized secrets before saving notes. After an interrupted
or failed notes request, it keeps the last valid notes and waits for 20
more messages before retrying. Turn off **Settings → AI → Keep task notes
on long runs** to stop generating, loading and sending notes. Existing
notes stay in the local database.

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

### Screenshots in saved chats

New chat messages keep a reference to each screenshot in the local
attachment folder, including its size and SHA-256 fingerprint. Reopening
a chat, forking it, editing a prompt or regenerating a response keeps
the image with its original message. Only vision-capable models receive
the image. The database does not store an extra copy of the pixels.

If a saved image is missing, changed or invalid, you can still read the
chat. Restore the original image or start a new chat and attach it again
before continuing. Older messages without fingerprints remain readable,
but the app cannot recover their images from a path alone. Review loops
keep their own screenshot records for resuming a review. If you use
**Reattach images** to restore an identical copy, both the original chat
and new forks check the replacement path against the saved fingerprint
before showing any warning. **Fork from here**
copies the screenshots for the task and answers up to the selected
message. A fork is a separate chat without the original loop's approvals
or resume controls. Older loops can supply images if they saved the
original fingerprints. The fork references the same local files, so
deleting one can make the image unavailable in both chats.

If a saved review and its chat disagree about the screenshots for a
message, the app warns you and uses the fingerprints and order saved
with the chat. The chat also supplies the original filename, image type
and size, even if the review saved different details for the same
fingerprint. A matching copy may live at a new path. The app checks
the file contents before using it. If the replacement is missing or
has changed, both the original chat and new forks try the original
file and verify its fingerprint. This also works if the replacement
disappears after you open the chat. You can resume without reopening
the conversation. If neither file matches, use **Reattach images**
with the original files to continue a paused review. An older fork
that saved only one location can check only that location.

**Regenerate** and **Edit & Resend** start a new chat. If a screenshot
has two saved locations, the new chat keeps both with the same
fingerprint. This works even when the original is the only readable
copy at the time you revise the message. The app checks the files again
when you reopen the revision.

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

When a tool needs your permission, chat shows an approval card. Choose
**Details…** to inspect the full request, **Approve** to run it once, or
**Reject** to decline it.

While you are in another window, click **Review in app** or the body of
the desktop notification to return to the pending card. **Allow once**
runs an eligible command directly. If that button is unavailable, the
card explains why.

For a command you trust, **Add to project list…** lets you confirm the
exact command and project. You still decide the current request separately.
Future matching requests can show **Allow once**. To remove a command,
edit [the project list in Settings](Settings-and-Shortcuts.md#ai).

### How long the AI works on its own

Each **round** is the AI calling one or more tools and then reading the
results. It keeps going round after round until it answers. The
[working line](#knowing-the-ai-is-still-working) at the end of the
conversation and the status under the input show the round count
("Analyzing results… · round 12 of 200").

From 0.18.37 a run is not stopped just because it is long:

- **Progress checks.** Every 50 rounds by default, Chat checks whether
  at least half the rounds did new work. A new error alone doesn't count.
  A drop in the number of failing tests for the same command does.
  This includes pytest, Django/unittest, PHPUnit and Laravel summaries.
  Fewer failures count as progress. The check still needs to pass.
- **Tool round limit.** A run pauses after 200 rounds by default. Lowering
  **Settings → AI → Most Tool Rounds** also shortens the progress check
  interval if needed. A progress check never raises your limit.
- **Repeats.** Chat ignores common timing and retry counters when comparing
  command output. After three equivalent rounds it asks the AI to change
  approach. After five it pauses. The reminder is separate from the
  command output, so an exit code or sandbox refusal remains intact.
- **Tool results.** Chat saves execution status and exit codes alongside new
  tool results. Older messages without status information still use the
  text of the result.

An automatic pause in Agent mode shows a note and a **Continue** button.
If a follow-up moved from the queue into the conversation just as the
budget ran out, **Continue** sends it once.
There is no need to type it again. A completion check interrupted by a
limit resumes in place, including when the check requested more tools.
The review loop saves both whether the builder used tools and whether
its completion check started. If the budget runs out just after a tool
finishes, reopening the conversation preserves the pending check. A new
instruction starts a fresh check cycle for the updated task.
A text-only reply after earlier tool work still qualifies for a check
if one hasn't already started.
You can also just type a new message instead.
**Stop** works at any point during a run.

Only the latest pause can be continued. Sending a message or starting another run turns off earlier **Continue** buttons. Continuing needs the same project, tools, model and mode as the paused run. If reopening the project replaced its tools, send a new request. If you switched to Chat or Plan, switch back to Agent before continuing. The button never changes mode for you.

**Checking the work (Agent mode).** When an Agent run that used tools
ends, the AI is asked once to check its work against your request. If
something you asked for isn't done and needs no decision from you, it
carries on; otherwise it says in a line that it's finished and how it
checked. It is not asked when its reply ended with a question for you,
or inside a workflow. The check is part of the conversation but isn't
shown. It costs one more request per run; turn it off with **Settings →
AI → Check the work before finishing**. A message you sent in the meantime is read before this check. The check is skipped when the reply ends with a question or a `STATUS:` line saying the work is completed, blocked or needs your input.

A long run does not stop when it outgrows the model's input limit: the
earlier steps are shortened or left out to make room (see
[Project context](#project-context)).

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

A targeted edit (`file_patch`) matches whole characters. It expects UTF-8
unless a Python source file declares a supported encoding on its first
or second line. Supported declarations include Latin-1, Windows-1252,
Shift-JIS, CP932, EUC-JP, GBK, GB18030 and Big5. The edit preserves the
encoding, UTF-8 byte order mark and line endings outside the match.
If the encoding is unknown or the edit cannot round-trip, the file stays
unchanged. Confirm the encoding before converting it in an editor.

File previews also honor Python declarations such as ISO-8859-2,
Windows-1251 and KOI8-R. These encodings are read-only for `file_patch`.
If a declaration cannot be used, the preview tries UTF-8, then Latin-1.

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
files were edited with a **View changes** button that opens the tab.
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

19 workflows ship out of the box, organized by category:

#### Implementation and review
- **implement-and-review** *(from 0.18.37)* — One model does the task, a
  second model reviews the changes from the diff, and the first deals
  with what the review found. See [Two models on one task](#two-models-on-one-task).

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
| `steps[].model` | no | The model this step runs on *(from 0.18.37)*. Part of a name or an id, as you would type it after `/model`, or a `{{variable}}`. Left out, the step runs on the model selected when the workflow started |
| `steps[].permissions` | no | `standard` uses the usual chat permissions. `read_only` limits the step to project inspection. Other values are invalid. |

### Two models on one task

For a loop that keeps going between two models until the reviewer
approves, use the [review loop](#review-loop). The workflow below makes
one pass.

*(from 0.18.37)* A step can name the model it runs on, so one workflow
can hand work from one provider to another. The bundled
**implement-and-review** does this in three steps:

```
/workflow implement-and-review --task "add a retry to the uploader" --reviewer gpt-5.5
```

1. **Implement** runs on the model selected in the chat (or the one
   given with `--implementer`).
2. **Review** runs on the `--reviewer` model with `permissions: read_only`.
   It can read and search files, list directories and inspect Git history
   and diffs. Even in Agent mode, Chat blocks writes, shell commands, MCP
   tools and plan creation, and skips automatic application of suggestions.
3. **Address the review** goes back to the first model, which fixes the
   findings it agrees with and says why it left the others.

Turn **Agent** on first if the implementer should edit files and run
tests without an approval card for each step.

**Before sending**, Chat checks all the models and fixes the order for
this run. If a model is missing, no step starts. When models differ,
the banner lists each step's model and connection. API requests may incur
charges. Selecting a new model during a run sets the model to use
afterward. Otherwise Chat returns to the original model.

**What the reviewer receives** depends on where you run the review.
Workflow steps share a conversation, including earlier messages, project
context and tool results. A project workflow can override a bundled one.
If it switches providers, Chat asks you to confirm the destinations
before sending the first message. For a separate review of a diff, use
the [Review panel](Tests-and-Review#who-reviews).

**Stop** cancels the active step and skips later steps. A disconnected
model, failed or truncated reply, or a pause for a plan or tool limit
also ends the run. The final count includes only completed steps.
Earlier edits remain on disk. Check them before restarting the workflow.

Here is a custom workflow with a read-only second step.

```yaml
name: Migration review
inputs:
  - name: change
    description: The database change to make
  - name: reviewer
    description: The model that reviews
steps:
  - name: Write the migration
    prompt: "Write the migration for {{change}}"
  - name: Second opinion
    model: "{{reviewer}}"        # or a fixed name, e.g. model: gpt-5.5
    permissions: read_only
    prompt: "Review the migration above. Do not change any file."
```

A `{{variable}}` in `model:` must be one of the workflow's inputs; a
misspelt one stops the workflow instead of quietly running the step on
the starting model.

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

## Review loop

*(from 0.18.37)* One model does the task, a model from another family
reviews the changes, and the first fixes what the reviewer found. The two
take turns until the reviewer approves, or the loop stops and says why.
Either model can take either role.

### What happens when Loop is on

You can keep Loop enabled while asking questions. The app uses the words
in your new message to decide how to handle it. It checks for pending
answers and slash commands first.

| Example | What happens |
|---|---|
| “What is our working directory?” or `pwd` | The app shows the selected project folder immediately and saves the exchange in chat. No model, shell command or review round is needed. |
| “How do I build and run the project?” or “What was the last commit and what did it change?” | The selected chat model can inspect files and Git history. It cannot run commands, edit files or create a plan during this turn. |
| “Review my changes” | Choose **Audit first** for an independent inspection before selecting any fixes. |
| “Run pytest in the backend container” | A verification-only loop checks the named runner and location, with the usual approvals. It cannot edit source through the file tools or prepare a commit. |
| “Run pytest -q” or “Run the tests, please” | The same verification rules apply to command flags, quoted selectors and requests to summarize the results. |
| “Fix the login and run the tests” | The normal builder and reviewer work through the request together. |

The directory answer describes the project's default working folder. A terminal
may have changed folders independently. A directory question with an attachment goes
to read-only chat so the model can inspect it. A screenshot reporting an
unresolved fix can still start a build loop. Use `/loop` for an explicit build loop or
`/audit` to request an audit. A reply to a paused loop still answers that loop.

**Regenerate** repeats a local directory lookup locally. An inspection stays
read-only after tool replies, after reopening the saved conversation and
even if you turn Loop off. Editing an inspection keeps that restriction.
Send a new message to request file changes.

Automatic routing recognizes common English requests. Ambiguous tasks can
still enter the normal loop. A standalone test request uses the same test
coverage and location rules as Plan. Attaching a PDF, screenshot or text
file does not change which tests you asked for. The original request stays
with the saved loop. Your saved build settings stay unchanged.
Test programs can have side effects, so run them against disposable data.

If a reviewer cannot verify any requirement, a passing application check
can still appear in the report with its actual result. The report separates
that success from proof of the request. If the reviewer says “approve”
but marks every active requirement unverified, the loop asks for clarification
and leaves the changes unapproved. A checklist with both met and unverified
items still follows your existing evidence settings. When two reviews have the same
unverified requirement, blockers, files and evidence, the loop can pause
for clarification before using all its rounds. Reply with the missing
information to continue. The builder gets your answer with the next attempt,
and the reviewer sees it when reassessing the work. If you have used the
configured rounds, the app asks before adding another. Declining keeps
your draft. At the hard limit, start a new loop with the extra information.

### Setting it up

Click **Loop** beside **Agent** to save defaults. Enable **Use the review loop for my next messages** for repeated use, or run one task with `/loop add a retry limit to the upload`. To override defaults once, try `/loop "fix the login" --reviewer gpt-5.5 --rounds 2 --floor high`.

- **Builder** and **Reviewer** default to the Claude and GPT families. Use **⇄ Swap roles** or pin exact tool-capable models. The preview shows what will run.
- **Review depth** sets how far the reviewer looks beyond the changed code. **Quick** checks the changed code against your request and the tests for it. **Standard**, the default, also reads what depends on the changed code and the related tests. **Deep** follows each change through the rest of the project: other components, saved data, failure and concurrency paths. Deeper reviews read more files and use more of the reviewer's allowance. Choosing a depth sets its usual number of rounds (two, three, five), which you can then change. For one loop, add `--depth quick`, `--depth standard` or `--depth deep` to `/loop`; that leaves the number of rounds as it is.
- **Review rounds** defaults to three. **One more round** extends a capped run by one, up to ten completed reviews.
- **Fix findings** defaults to medium and above. Lower severities appear as parked findings.
- **Security check** looks for security problems after the reviewer approves. Choose **Automatic** (the default), **Always** or **Off**, or add `--security always` to one `/loop`. See [Security check](#security-check).
- **Fix straightforward low findings** is off by default. Turn it on to send an isolated low-severity issue back when the reviewer flags it as straightforward, supplies evidence and a suggested fix, and points to a file changed in that round. The reviewer must check the fix again. Audit selection still controls the scope of an audit.
- **Require evidence for requirements** is off by default. The reviewer must cite a passing check ID such as `C2` or an added line in the diff such as `src/upload.py:42` for each met requirement. The loop checks that the reference exists. The reviewer judges whether it supports the claim. A missing or unverified requirement prevents approval. The reviewer gets a chance to correct missing citations. Audit-first loops use the selected findings instead of a requirements checklist.
- **Require functional verification** is off by default. Turn it on to require all planned steps and passing checks on the final files, even when the ordinary check option is off. Missing steps trigger a verification pass before the first review. If steps remain outstanding after a retry, the loop pauses for your reply. **Approve anyway** is unavailable in this mode.
- **Approve only when the project's checks pass** is on by default. At least one recognized check must pass on the reviewed files. If a test runs and fails, rerun that exact command in the same working directory.
  - A broader check can replace an earlier pass or a failed lint check when it covers every previous target. For example, `pytest` can replace an earlier successful `pytest tests/test_upload.py` after an edit. A passing `ruff check .` can clear a failed `ruff check backend/`, but checking only `frontend/` cannot.
  - When a test runner cannot start, an automatic container retry must cover every requested target. For example, `docker compose exec search pytest tests` cannot replace `pytest tests/billing`. The same rule applies when resuming a saved run.
  - For a missing host runner in `backend/`, the loop accepts a matching Compose service launched from the project root or `backend/`. Running `docker compose exec frontend pytest` from `backend/` leaves the backend check outstanding. The same location rules apply after reopening the review.
  - The loop compares command arguments, not actual test discovery. For filters and unfamiliar syntax, rerun the original command. Options that don't change the result, such as `-q`, `-p no:cacheprovider` and `docker compose exec -T`, are ignored, and `manage.py test` covers `manage.py test tasks`. If a test runner is missing or the sandbox prevents startup, a retry must cover the same tests. For example, if `pytest tests/billing` cannot start, `docker compose exec backend pytest tests/billing` can replace it. An unrelated frontend suite, a different runner or a generic `make test` cannot prove that coverage. Other kinds of checks retain their same-kind startup fallback. Only the runner can confirm that a process never started. If Python starts and reports a missing module, rerun that check after fixing the environment. Older saved checks with only a printed startup diagnostic also require a retry. A command you decline yourself stays outstanding.
  - Checks can use `env` or `/usr/bin/env`, including `-i` and `-u HOME`. The normal approval rules apply. Options that hide the command, override the working directory or steer test selection do not earn check credit. Report labels hide environment values apart from simple CI switches. Long prefixes appear as `env …`. The full command still determines which check was run.
  - When you reopen an older loop paused by the `env … docker compose exec` restriction, Polyglot AI checks the original command, its saved fingerprint and the historical refusal. If a later check already satisfied the requirement, click **Confirm reviewed files** to compare the current project with the reviewed snapshot. This requires no waiver. Changed files need another review. If the original evidence is unavailable, the check remains outstanding.
  - Container checks are tied to the Compose project, configuration files, service, working directory and build targets. A failed default `docker compose config` can be retried with `--env-file .env.example`, under any project name. Checks using different explicit environment files remain separate.
  - A missing or blocked Compose test can be replaced by a passing test in the same project and service. Changing an explicit `COMPOSE_PROJECT_NAME` or `COMPOSE_FILE` in the command keeps those runs separate, even after reopening a review. Keep the same selectors when switching from `exec` to `run`.
  - For example, if `env COMPOSE_FILE=ci.yml docker compose exec backend pytest tests/unit` cannot start, a passing `env COMPOSE_FILE=ci.yml docker compose run --rm backend pytest` covers it when the app can verify the runner in `ci.yml`. A test that actually ran and failed still needs an exact rerun.
  - Container checks count, including `docker compose exec -T backend pytest`, `docker compose run --rm backend python manage.py test`, `docker compose config --format json` and `docker compose build`. The loop also recognizes Django's `manage.py check` and known tools launched with `npx`.
  - Other linters count too, such as `shellcheck`, `yamllint`, `helm lint` and `terraform validate`, and so do your project's own scripts when the name says only that they check: `ci/lint.sh` or `scripts/run-tests.sh`, but not `ci/test-and-deploy.sh`. Agent mode still asks before running these.
  - A check that passes but changes project files has to run again until it changes nothing. Files your `.gitignore` lists don't matter, even in a folder without Git.
  - After approval, the builder can run missing checks even on the last review round. If the files change, the reviewer must see them again. At the round limit, choose **One more round** if available.
  - If the builder finishes that pass with the approved files unchanged and checks still outstanding, reply to retry or choose **Approve anyway**. The choice stays available when you reopen the conversation. The report and pull request record your decision. If the builder is blocked, needs an answer, or had a tool request rejected, reply to continue instead.
  - Help, previews, test collection, file listings, tool initialization, starting containers, formatting alone and `curl` requests don't satisfy the requirement. The loop also excludes commands that explicitly override test options such as `PYTEST_ADDOPTS`, including through container environment flags. A passing check doesn't guarantee full coverage.
- **The loop works on the project.** The builder changes files only in the project, the first folder in the Explorer. Other folders you added to the Explorer can be read but not changed. When your task names one of them ("in the django project, add a compose file"), the app asks before anything is sent: **Set *folder* as Project and start** switches to that folder and starts the loop there (the old project stays open as an extra folder), **Start in *project*** keeps the current project, and **Cancel** gives your task back in the message box. The report names the project the loop worked on.
- **The project folder must be writable.** If the loop can't write to the folder, it stops before sending the task. Check permissions and read-only mounts, ask the owner for write access or open a writable copy.
- **Review from the last commit** is off by default. With it enabled, the report identifies paths that already had changes at the start. A file listed there might also have been edited during the loop. Off, the reviewer sees only what the loop itself changes, and the report says how many files already had uncommitted changes when it started. On, the loop counts from the project's last commit, so round 1 also reviews work you hadn't committed yet. Turn it on to review work done before the loop, as in "have my changes reviewed". It needs a Git repository; elsewhere the loop says so and reviews only its own changes. For one loop, add `--from-commit` to `/loop`.

### What "Latest" means

Family choices resolve when a loop starts. **Subscription preferred** favors subscription access and provider ordering. **Recommended** prioritizes featured models. **Latest available** uses catalogue order and version comparisons, which can differ from release dates. Family choices favor stable models. The loop keeps both exact IDs through retries and restarts. If a model disappears, reconnect it or start another loop with an available model.

### Following up on earlier suggestions

If you type `/loop implement the improvements you suggested`, check the
editable list before the fresh chat starts. Requests such as “fix all six
issues” or “implement the above” also open this checklist. A task that
brings its own list doesn't. The draft
keeps descriptions under numbered headings and skips sections labelled
as completed checks or test results. The app looks for the latest
numbered or bulleted list in the last exchange. Mention “earlier” or
“previous” to search up to four exchanges in the current conversation.
If no list is found, you can enter it yourself. Include any constraints
from the earlier discussion that still apply. Remove unrelated items and
private details before continuing.

Each line becomes a requirement, up to 32 items and 6,000 characters.
Only the confirmed list carries over from the old conversation. Cancel
to keep the original chat. The builder and reviewer receive the same
requirements, and the IDs (`R1`, `R2`, …) survive restarts.
For this checklist, each item needs its own assessment and a current
passing check, added source line or removed line, even if **Require
evidence for requirements** is off. The reviewer cites a removed line as
`file:-12`, with its old line number. The app validates the references. The reviewer
judges how well each reference supports the claim. A valid citation cannot
cover an invalid one in the same assessment. For a line range, every line
must be part of the current diff. Evidence corrections preserve
other supported findings. Withdrawing one requires an explicit reason.
The loop checks the full evidence before shortening long notes for display,
including citations to files such as `Dockerfile` and `Makefile`. If a
finding and its requirement contradict each other, the reviewer gets a
chance to resolve the conflict before approval.

Some items have nothing to cite, such as “don't touch `second.py`” in a
project without tests. If the reviewer approves but the app can't confirm
an item, the loop pauses. Choose **Accept without evidence**, or reply
`Accept R1`, `Drop R1` or what the reviewer should look at. The report
says which items you accepted.

During a build loop, an additional instruction such as “Also add a
30-second timeout” gets its own requirement ID. This also applies to
instructions sent when resuming a paused build. Use one action per line.
Answers such as “Allow it” or “Keep going”, and pasted errors, add
nothing. The chat shows what was added or dropped.
The original task stays on the checklist when new work arrives before
the first review. Questions like “Should we use pytest?” remain
clarifications. Both models see them.

To change the work, send `Replace R1 with Add a timeout`, `Drop R1` or
`Drop R1 and R3` as a separate message. The loop records your instruction beside the
withdrawn item and keeps the other IDs stable across restarts. Use the
ID when wording could match multiple items. The app identifies actions
from wording, so check the list in the report. Audit and verification-only
runs keep their original scope.

Later fix rounds keep the paths and outcomes of earlier successful writes
while omitting large file bodies from the builder's request. The saved
transcript remains intact. Reviewers receive identical patches once per
request and can still request the full cumulative diff.

### What happens

1. **Build.** The builder starts a fresh chat if the current chat has messages. It uses Agent mode, your enabled tools and context, and the usual approval cards. The app asks before first use of a provider connection in each project. The builder is told it's in a review loop: the review follows automatically, so it doesn't ask you how to get one, and it doesn't commit or push during the loop. If you asked for a commit, it says that's left for after the review. If a direct test command isn't available, it looks for the project's own way to run the tests (a Makefile, package scripts, Docker) before giving up. When the work needs a command that requires your approval, such as installing packages or rebuilding containers, the builder is told to request it, so you get the usual approval card, instead of stopping to ask you in words first *(from 0.18.38)*.
   - The builder is asked to work the way a careful engineer would: read the request and the code around it first, change only what the task needs, add a regression test for a defect it fixed, read its own final diff, run the checks and say what it couldn't verify. It reports at milestones, not for every file it opens.
   - The builder ends its turn with a `STATUS:` line. If it corrects itself, the last valid status line wins. `completed` starts the review, even when the summary closes with an offer such as "Want me to walk you through it?". `needs_input` and `blocked` pause the loop for your reply, with the reason in the report. `partial` and `verification_failed` send the builder back to finish, up to twice (shown as **Continue** in the chat); after that the loop pauses for you. A reply with no `STATUS:` line is read as before: one that ends with a question pauses the loop.
2. **Review.** The read-only reviewer gets the task, clarifications, checks, findings and changes since the baseline. It can read the project independently. The builder's conversation and extra explorer folders are outside its tools. **Review details** expands evidence and tool activity.
   - **Your request, part by part.** The review card and report keep a checklist across rounds and restarts. Every **partial** or **missing** item goes back to the builder as a **Not done** finding alongside any code defects. It blocks approval until the reviewer confirms it is **met** or explicitly withdraws it. Skipping an item in a later review won't clear it. An item marked **unverified** from the start appears under **Not verified by the review** and doesn't block approval.
   - **What it looks for.** Correctness, missing parts of the request, regressions in code that depends on the change, error handling, security and data safety, tests, and whether the change fits the project. It is told not to invent findings and not to report style preferences.
   - **Findings need evidence.** Each finding says where it is, what happens and what should happen, when it happens, the impact, the lines that show it, a suggested fix and a regression test. A finding with no evidence is asked about once. If the reviewer still can't show it, the finding isn't sent to the builder: it is listed in the report under **Not sent back** as *no evidence given*. Critical findings are sent either way.
   - **Related files.** In a Standard or Deep review of an indexed project, the reviewer can ask the project's index for files related to a topic (callers, tests, similar code) and then read them. It is offered only files its read tools may open.
   - **Where the changed code is used.** Standard and Deep reviews can automatically include an impact map when the project index is ready and project context is Smart or Deep. Off and Minimal skip the map. Files marked **Exclude** stay out of its excerpts, counts and importer lists. The requested diff and explicit tool reads still follow their own rules.
     - The map shows references to changed, removed or renamed definitions, files that import the changed files, and names missing from tests. A textual match helps the reviewer find potential callers. It can't prove that a call runs.
     - Only files containing the exact identifier count toward the 80-file threshold for hiding long lists. Deep reviews show more examples. **Incomplete search** means a limit or an unavailable test file prevented a full search. Counts may be low and the reviewer should check test coverage separately.
3. **Fix.** The builder fixes or disputes numbered findings. When one fix needs your input, the reviewer can check other claimed fixes before the loop pauses. This uses a review round. Settle any disagreements first. The builder then receives your rulings, the updated findings and your answer together. If the review used the last configured round, **Answer and allow one more round** lets you extend the loop when sending your answer. Cancel keeps the draft and the current limit. The absolute limit remains ten rounds. When a finding stays open, the builder gets the latest reviewer explanation before the original evidence. Later reviews see both the latest changes and the overall result. Large patches are available on request. New findings outside the latest changed files are parked unless critical.

By default the loop counts changes from the project as it was when the loop started, so uncommitted work from before isn't reviewed; **Review from the last commit** counts from the last commit instead. The app's own `.polyglot-backups/` folders are never included. Avoid editing the project during a run because concurrent edits can enter the diff. Git projects include tracked and non-ignored untracked files. Untracked nested repositories use their own Git ignore rules. For unreadable files, the loop uses file metadata to detect changes when available. Plain folders follow their own `.gitignore` files and skip common build and dependency directories. Symlinks are skipped. Blocked and secret files are listed without contents, and known secret patterns are redacted. Binary files and files over 2 MB have no text patch.

### Reviewing a project you already have

A loop normally starts from a change to make: the builder makes it and the
reviewer checks that change. "Review this project and improve it" names no
change, so in an ordinary loop the builder alone decides what is wrong, and
the reviewer sees only what the builder chose to touch. Starting with an
audit turns that round: the reviewer reads the existing code first, and you
decide what gets fixed.

Start one with `/audit`, or `/audit the upload and retry code` to point it
at a part of the project. `/loop --audit <task>` does the same. With the
loop on, a message that asks for code to be looked over ("review this
project", "can you audit the API") brings up a question before anything is
sent: **Audit first**, **Build as usual** or **Cancel**, which gives your
message back.

1. **Audit.** The reviewer starts with your request and a short project
   outline. The outline filters out sensitive paths, ignored files and files
   excluded from Chat context. Turning off automatic context or setting
   context mode to **Off** omits the outline. The reviewer can still ask
   its read-only tools to inspect the project.

   An audit requires at least one nonempty read from a current project
   file to reach the reviewer intact. A shortened result, omission notice,
   directory listing, search or historical version cannot satisfy this check.
   If the audit stops for insufficient coverage, use **Start audit** to try again.
   **Audit coverage** counts distinct files read and identifies how many
   look like tests by name or path. **Looked at** is the reviewer's own
   description. Neither guarantees that the reviewer covered the whole project.

   With **Security check** enabled, the reviewer can take a second, read-only
   look at the excerpts it inspected. **Automatic** selects security-related
   excerpts and **Always** includes all inspected excerpts. Any findings join
   your choices. Duplicate findings keep the highest severity and the
   security classification, even when the ordinary audit reported them
   first. Fixes receive their own security check after the build.

   If the security pass stops, **Start audit** reopens the same inspected
   files and resumes the remaining batches. The app keeps the earlier
   findings. If the files have changed or can no longer be read, use
   **Refresh audit** to review the current project.

2. **Choose.** The app removes duplicate findings, puts the most severe
   first and keeps up to 6 for Quick, 12 for Standard or 20 for Deep.
   The report shows how many more were omitted. Findings at or above your
   **Fix findings** level are ticked only when the reviewer supplied
   evidence. Even a critical finding without evidence requires you to tick
   it yourself. Hover over an unticked finding to see why.

   Click **Fix selected** to start the builder. You can reopen the
   conversation to make your choice later. If project files change during
   the audit or before the builder starts, use **Refresh audit** to get a
   new list. The app discards stale selections.

3. **Fix and review.** The builder receives the findings you selected.
   If it changes nothing, the loop waits for your reply. Earlier edits
   included by **Review from the last commit** don't count as fixes.
   Every selected finding must be resolved, regardless of severity.
   If the reviewer only repeats findings you declined and required checks
   pass, the result is **Approved for selected scope**. The report keeps
   the reviewer's request for changes and names the declined findings.

The audit counts as round 1. A three-round loop therefore shows "of 4"
and still allows three reviews of changes. Your selection replaces the
usual requirements checklist. An audit with no findings ends without edits.

### Screenshots and files

From 0.18.39 you can paste or drop files into the chat before sending
a task with **Loop**, `/loop` or `/audit`. You can also attach files
when answering a paused loop. If the loop refuses an attachment, the
draft and files stay in the input so you can correct them and retry.

- Both models read **text files** as part of your task or answer.
  The app checks the original name and project path against secret
  filenames, ignore rules and chat exclusions. It also scans the copy
  for secrets.
- An **image** goes to the builder with your message, and to the
  reviewer in every round, so it can check the result against it. The
  task ends with **Attached:** and the file names.
- A model that can't take images gets only the file name. That includes
  everything on the **Claude** and **Google account** sign-ins, which run
  through a command-line tool that takes text, and models not marked
  **Vision**. When that is the case, the chat says which of the two
  can't see the image: describe what matters in words too, or choose
  models marked Vision in **Loop**.
- A loop accepts up to **8 images totaling 24 MiB** across the task and
  all replies. Each PNG, JPEG, WebP or GIF must be at most 10 MiB and
  24 megapixels.

On restart, the app checks the saved copies and restores each image
to its original message. If a copy is missing or damaged, the report
lists the affected files. Attach those original images in the order
shown, click **Reattach images**, then resume or answer the loop.
Reattaching alone sends nothing to either model.

### Security check

When the reviewer has approved and the project's checks have passed, the loop checks security before it finishes:

1. **Secret scan.** The app looks for passwords, keys and tokens the loop added. Secrets that were there before aren't counted. Obvious placeholders are skipped, and so are passwords in tests, documentation and example files. A real provider key or private key counts everywhere. Anything the scan recognizes is hidden before the changes are saved or sent to the reviewer, and only a keyed fingerprint is kept to tell new from old. Private files such as `.env`, and binary or very large files, can't be scanned, and the report names them.
2. **Security review.** The reviewer reads the changes once more, looking only for security problems such as one user reaching another user's data. On **Automatic** this runs only when the changes touch something like login, requests, uploads, database queries, packages or deployment files. It uses more of the reviewer's allowance. **Always** runs it for every change.

A problem goes back to the builder like any other finding, and the check runs again after the fix. High and critical problems hold up approval even when **Fix findings** is set to critical only.

If a problem is still there after the last round, or the two models call it settled and the check still finds it, the loop pauses for you. Only you can accept a risk, and you have to give a reason. Accepting one covers that code at that severity: the same kind of problem in another place, or a worse one, is asked about again. The reason is kept in the report and shown again before you commit. It isn't added to the pull request.

The security reviewer gets its own copy of the relevant changes. Large changes are sent in batches. The report shows how many required files and batches are complete and lists outstanding paths. One large file can take several batches. A file counts as complete only when the reviewer has received all its parts and returned verdicts.

If a batch is too large, the app retries it in smaller pieces. **Continue security review** resumes outstanding work after an interruption. The app checks that the files, reviewer and review settings still match. **Start security check** starts a fresh pass when there is no saved progress. Neither action requires repeating the build on unchanged files.

If a review pauses, the report keeps local secret alerts and provisional findings visible. A delivered batch can still need evidence. The security reviewer must quote complete lines from the reviewed files. The app checks the redacted snapshots, including removed lines when reviewing a change. A matching quote confirms the code exists. You still need to assess the finding.

If the security reviewer returns an unreadable verdict, the app asks it to correct the format. It can then retry the unfinished batch once with fresh context and divide failing batches up to twice per run. This works for build loops, audits and pull requests. The report shows the last response issue and retry counts without displaying the raw reply. A corrected response still needs to pass the evidence checks. If the reviewer tries to call a tool after its allowance runs out, the app ignores the call and checks any findings in the accompanying text against the reviewed files. A later approval cannot silently remove a supported finding. If the reviewer adds commentary after its JSON, the app keeps findings it can verify and asks for a corrected verdict. The batch remains outstanding until a valid reply arrives.

If the report says **multiple security verdicts**, the reviewer returned multiple answers or repeated a JSON field. The app saves findings it can verify and asks for one clear decision. If a finding repeats a field, the app waits for clarification on that finding. An approval at the end of a conflicting reply cannot erase an earlier finding or complete that batch.

If automatic retries run out, the review pauses. Passing application tests cannot replace a security verdict. Use **Continue security review** for outstanding build checks, **Start audit** to resume a read-only audit or **Review again** on a PR. If the model cannot fit a group of files in one request, even a small group can be retried in separate requests. Completed batches can be reused when the reviewed inputs still match. If the report says the provider interrupted the request, check the account or connection before retrying.

**Continue security review** retries outstanding work. If one finding has a matching quote and another lacks evidence, the supported one stays open. A later approval alone cannot clear it. Resolving the issue, explicitly withdrawing it with a reason, or changing the reviewed snapshot can settle or invalidate it. The report records withdrawal reasons. For high and critical findings, a withdrawal also needs a different matching quote from the current code. A reply like `ok` leaves the finding open. Changing line endings or quoting just part of the same source range does not supply new evidence.

The ordinary build reviewer and the security pass check security quotes against the reviewed files. The report uses the matching line range and marks evidence from before the change. If the ordinary reviewer quotes code that cannot be found, it can correct its answer before the builder receives instructions.

If the reviewer approves while also reporting an unsupported high or critical security problem, the app asks for clarification. The reviewer must supply a verified quote for the same file and title at the original severity or higher. If it gave a line number, the new quote must cover that line. A lower severity or a quote from a different location leaves the question open. The reviewer can also explicitly withdraw the unsupported claim with an explanation. If it does neither, the loop pauses. Choose **Start review** to retry on the same files. The question survives a restart, and a later approval alone cannot clear it. The **Security clarifications** section of the saved report records the original concern, its identifier and severity, and either the verified location or the reason for withdrawal.

When the same problem appears twice, the app keeps the highest severity, the security classification and the verified quote with its source location. During an audit, the app checks candidate quotations before merging them and checks the chosen evidence again before suggesting a fix. An ordinary review can supply missing evidence for an audit finding when the verified quote covers the original reported line in the same file. The app remembers that line through a restart and discards the rejected quote.

A **Possible duplicate** note asks the reviewer to check the two locations separately. For example, if a verified database role finding was fixed and a similar parked report points to a different line without proof, the parked report keeps its own ID. The audit card, selection checklist and report identify the verified range and label the second location as unverified. Both findings keep their own checkboxes. The fix does not automatically close both. Minor wording differences can be grouped when the verified source range and quote match. A change in meaning, such as sending credentials **to** an administrator versus acting **as** one, keeps the findings separate.

File names are case-sensitive. Accepting a risk in `src/App.py` leaves a matching issue in `src/app.py` open. Across rounds, verified findings with the same title at separate locations or on different sides of a change stay separate. Leaving an audit finding out of the fix list does not dismiss a new finding elsewhere. Repeated findings keep their highest reported severity. The app checks parked findings again after combining the reports. For example, a finding that becomes a high-severity security issue can now block approval even if your general threshold is critical. If two audit quotes fail verification at different lines, both claims remain available for inspection.

An accepted risk or a declined audit finding applies to the code you reviewed. A more severe finding, a changed quote or a second occurrence of the same code can require another decision. The app compares saved snapshots even when the line number stays the same. For example, if a new delete handler takes the place of a read handler, a decision about the read handler does not cover the delete handler. A simple line shift can keep your decision when the code matches uniquely. For Python, the app checks every function or class touched by the quote. If a quote begins with a comment and includes a function header on the next line, removing a login check inside that function requires a fresh decision, even when the quote itself stays unchanged. The app also checks preceding executable statements at module level. For example, removing a login check above an unchanged function can require a fresh decision about a line inside it. A comment above the function can move the quote without changing your decision. For other file formats, the app carries your decision forward only if the file at that path has unchanged contents and executable permissions. Even removing a blank line can change whether a shell script runs a login check. Changing a different file does not invalidate your decision. If the app cannot establish the match, it reviews the location separately.

A repeated title or a partial quote alone cannot trigger **Going in circles**. For example, fixing a missing check in the order handler and then finding a missing check in the refund handler gives the builder a new issue to address. An ordinary finding can keep its ID if edits move the matching code a few lines. If a reviewer supplies both the exact quote from a fixed issue and a shorter or longer version, the exact match counts in either order. The report can show the shorter quote while the loop still recognises the confirmed recurrence. The returning finding must qualify for a fix on its own. If a related high-severity finding was open or parked, the combined finding can still need a fix. Its higher priority cannot make a low-severity or out-of-scope recurrence stop the loop. Reopening a fixed finding by ID follows the same stop rule when the original quote is still verified at its location. For an unverified finding, the reviewer must repeat the exact evidence. An ID alone cannot establish that a problem came back.

The app checks older verified quotes against the current snapshot before combining findings. If a reviewer keeps a finding open or omits it, the finding can still block approval. The builder no longer receives the old quote as evidence if the code changed or the file could not be read. Reopening a fixed finding also triggers this check. The finding keeps its ID, and the builder receives the old quote only if it still matches. A new report can supply fresh evidence. The app keeps the original quote for a declined audit finding separately so it can recognise your choice after a restart.

If two findings point to different lines and a third quote covers both, the loop and PR review both keep the two locations. The app uses the more specific quotes as evidence and merges the wider report with the first matching location. This also applies when the narrower reports are ordinary bugs and the wider one is a security concern. The app checks the competing quotes against the same snapshot, so their order does not change the number of findings. If a quote fails verification, the loop uses the reported line only to look for a matching finding after it has checked the other quotes. A rejected quote at another location stays separate.

In an audit, the app ranks findings by severity after combining duplicates. If two distinct findings share a line, the more severe one still appears first. The checklist and the saved report use the same finding IDs.

The app distinguishes “admin sends credentials to user” from “user sends credentials to admin” even when the findings quote the same code. If one was fixed, the other gets its own finding instead of reopening the first one.

On **Review again**, your edited comment and selection follow the original finding when its quote moves with the code. A new concern on the same line gets its own review. It does not inherit your wording or a decision to leave the earlier concern out. A change to the underlying claim can still require another independent check.

On a PR review or **Review again**, a verified quote covering lines 8–10 can support a matching report at line 10. Two verified quotes covering lines 8–10 and 10–12 stay separate. Sharing only line 10 does not establish that they describe the same problem. A report at line 11 or without a line number stays separate and needs its own evidence.

Switching reviewers on the same revision repeats the coverage check and keeps supported findings. Damaged saved progress is marked incomplete and requires a fresh check. If you switch from Deep to Standard, the paused report still counts the files required by the interrupted review, plus any newly required files. If the saved file list cannot be verified, the app includes all readable changes. Batch totals appear once the fresh check has a plan. If the app cannot restore a finding, resume the security check to review the files again. The app keeps the findings it can verify and starts coverage from the beginning. If that fresh check is interrupted, **Continue security review** resumes the new work. For example, if the first of two batches passed after recovery, only the second needs to run again on unchanged inputs.

**Automatic** can also trigger on a manifest alone, including `go.work`, `Package.swift`, `pubspec.yaml`, `pnpm-workspace.yaml`, `Directory.Packages.props` and .NET project files.

For supported lockfiles, the app adds a local dependency inventory to the review. When both snapshots are available it shows before and after counts, such as runtime and development packages in Composer or npm entries with install scripts. It also recognizes Python pylock variants, Swift Package.resolved and Go workspace checksums. Partial and unfamiliar lockfiles still receive diff review. This inventory does not check a live vulnerability database.

When every targeted file is binary or withheld, the report explains why no text was available for model review. The local secret scan has a separate result. If it fails, choose **Scan again** or **Continue without the scan**. The report and commit window disclose a skipped scan.

If checks run again after the reviewer has written the requirement notes, look for **Verification update** below those notes. It lists the passing check IDs for the current files while preserving the original assessment.

With the check **Off**, a security problem the ordinary review finds is treated like any other finding, by what **Fix findings** is set to. A clean result means these checks found nothing, not that the code is secure. Vulnerable packages aren't looked up yet.

### When it stops

| Result | What to do |
|---|---|
| **Audit finished: choose what to fix** | Tick the findings you want fixed and click **Fix selected**; see [Reviewing a project you already have](#reviewing-a-project-you-already-have). Nothing has been changed. |
| **Approved by *reviewer*** | The reviewer explicitly approved, no blocking finding remains, and required checks passed (or you chose **Approve anyway**, which the report says). Inspect the result with **View changes**, then commit it from the card below the report; see [After approval](#after-approval). |
| **The models disagree** | The report and its copied version show the original problem and both arguments, preserving spacing and line breaks in quoted evidence. **Reviewer is right** returns the finding and latest explanation to the builder. **Builder is right** withdraws the finding. A ruling alone cannot approve the task. |
| **A security problem needs your decision** | Click **Send to the builder** to have it fixed, which adds a review round if none is left, or **Accept risk…** to leave it and say why. See [Security check](#security-check). |
| **Going in circles** | A fixed issue returned or the blocking count stalled twice. Inspect the findings before starting another task. |
| **Round limit** | Use **One more round** if available. A capped run has not converged. |
| **The builder needs an answer** | Send a reply in this chat; from 0.18.39 it can carry a screenshot or a file, see [Screenshots and files](#screenshots-and-files). The report says what the builder needs: a decision, a blocker, work it couldn't finish or checks that still fail. A question, rejected tool or unresolved fix keeps the same task and baseline. So does a first build that changed no files: the builder was blocked or thinks nothing is needed, and its last message says which. Your reply goes to the builder and the loop carries on. |
| **Stopped**, **request failed** or **provider limit** | Use the button under the report, named for what happens next: **Start review** sends the changes to the reviewer, **Start audit** runs an interrupted audit again, **Continue build** or **Continue fix** hands back to the builder. The line above it says which model that is. A partial or inconsistent verdict cannot approve or consume a round. Nor can a review that asks for changes but shows no evidence for any of its findings: the report names them, and **Start review** asks again. |
| **Review invalidated by edits** | Inspect concurrent changes, then choose **Review updated files** to include them. |
| **Nothing to review** | After a fix round, no difference remains from the baseline: the builder undid its own changes. |

### Verification and the review report

The builder gets a plan based on your request. The loop updates it from changed filenames. A change limited to documentation such as `README.txt` or `docs/guide.txt` keeps the plan small. Dependency files such as `requirements.txt` and `constraints.txt` retain applicable checks. Naming a technology isn't enough: a request to fix a typo in the database docs gets no plan, unless you require functional verification. For example, a Next.js frontend, Django API and PostgreSQL database under Docker Compose prompt the builder to validate Compose, check service health and migrations, exercise the workflow in a browser and verify persistence. Use an isolated test stack and disposable data. Normal command approvals still apply.

The report lists security verification, independent review and merge readiness separately. If a template needs local inspection before the secret scan and security review can start, both steps show **Pending**. A failed step and a skipped step have distinct labels. For Laravel templates, the validator recognizes boolean `APP_DEBUG` settings and the exact placeholder `APP_KEY=base64:change-me`. A real application key still needs inspection. The report keeps values private. When only templates are blocking approval, choose **Recheck templates** after editing the file or updating the app. This repeats local validation and resumes the review without accepting risk.

**Retry history** keeps up to 32 earlier outcomes per command. A failure followed by a pass on unchanged files is flagged as possibly flaky. A pass after edits is labeled **Passed after file changes**. Older records may lack the snapshots needed to compare attempts. Earlier reviewer assessments can refer to a failed attempt.

For changes to `.env.example`, `.env.sample` and `.env.template`, including inside hidden folders such as `.devcontainer/`, Polyglot checks common placeholders and a limited set of ordinary settings locally. The review receives counts and a result. The result also names the settings it doesn't recognise, without their values. If a value could be a secret (its name says so, or it is anything but a plain word, number or address), or the file has suspected credentials, duplicate entries or lines it can't read, the loop pauses for you. Local addresses such as `ALLOWED_HOSTS=localhost,127.0.0.1` are fine. Any other unrecognised setting is only named in the report, and security verification is then marked *Limited*. Inspect them locally and keep credentials out of chat. Ordinary `.env` files remain private and the loop still excludes withheld files from automatic commits.

The report separates the reviewer's verdict from observed checks. Each level describes the evidence available for the reviewed files.

| Level | Evidence |
| --- | --- |
| 1 · Code reviewed | The reviewer returned a verdict. Passing checks on the current snapshot are missing or incomplete. |
| 2 · Checks passed | Recorded checks passed on the final files. |
| 3 · Runtime verified | The loop also observed healthy services or a runtime assertion. |
| 4 · Functionally verified | The workflow and every planned verification step passed on the reviewed files. |
| 5 · Fully validated | The reviewer approved, all planned steps passed, requirement references were checked, a separate test run reported a positive test count and no evidence warnings remain. This covers the plan only. |

A check needs a successful exit. The loop also reads tool output to decide which planned steps it proves, so a successful smoke test with output it doesn't recognize still passes but proves no step. An explicit zero-test result, including Django's `Ran 0 tests`, leaves a check outstanding even when the command exits successfully. Run pytest against the workflow directly, for example `pytest tests/e2e`. Exclusion paths, option values and mixed unit and workflow targets cannot prove a workflow from a combined count.

A Compose status check provides runtime evidence only. Every returned service needs a healthy, running status and a Compose working-directory label pointing inside the project. If the status check cannot confirm this, a passing browser test cannot satisfy the runtime step. Rerun the status check after the stack recovers. Ordinary project checks remain independent. A builder's description of a successful run cannot satisfy a step. Examples include `docker compose config -q`, `docker compose ps --format json` with running, healthy services, `python manage.py migrate --check`, `pytest tests/e2e` and `npx playwright test` with a positive passed count. A project harness such as `python scripts/smoke_test.py` can report a separate `PASS runtime`, `PASS functional`, `PASS browser` or `PASS persistence` line after each corresponding assertion succeeds. For deletion tests, confirm that the list loaded successfully before checking that the deleted item disappeared. For persistence, read the same record after a test restart. The reliability of these results depends on what the tests assert.

**Compose and Laravel checks.** When a Compose service runs a test by default, the loop looks up the service command in a single local Compose file. For a local build it can also follow the selected Dockerfile stage and its inherited command. For example, `docker compose run --rm e2e` can verify browser interaction when the service runs `npm run test:e2e`, the build context's `package.json` maps that script to `playwright test`, and Playwright reports passing tests. The same applies to `npx playwright test` inside the script. A script named `test:e2e` that runs unit tests earns only unit test credit. The loop skips npm script lookup when a working directory override, mount or Dockerfile copy makes the package location uncertain. A regular source directory copied into the app folder leaves the existing script usable when it contains no replacement `package.json` at its root. If the package is uncertain, name the test runner directly. An explicit command still passes through the service’s entrypoint. When the loop finds a custom entrypoint that could redirect the command, it withholds verification credit. A failed run of such a command is still recorded. Running the same command again with a passing result clears that failure, but earns no credit of its own.

| Example command | What counts |
| --- | --- |
| `docker compose run --rm backend-test` | A resolved test command such as `php artisan test` and its passing summary |
| `php artisan test`, `vendor/bin/phpunit`, `vendor/bin/pest` | A positive test summary, including PHPUnit's `OK (N tests, …)` |
| `docker compose run --rm backend-test vendor/bin/pint --test` | A successful Pint check with a positive file count. Running Pint in formatting mode earns no credit. |
| `docker compose run --rm e2e npx playwright test` | Browser and workflow evidence with a positive passed count. Use your project's actual service name. |

For layered or dynamic configurations, use a single readable Compose file with a dedicated test service and a direct runner. Check the service’s entrypoint first. If Compose cannot resolve the runner, the report keeps explicit test failures and empty suites even when the command exits successfully. After correcting the configuration, rerun the same command from the same directory. A verified retry keeps the earlier attempt in the history. Unit tests alone cannot clear a failed end-to-end check. Normal tool approvals still apply.

PHPUnit’s total includes skipped, incomplete and risky tests. The report subtracts those tests before showing the passed count. If none remain, verification stays incomplete. Warnings and deprecations alone do not reduce the count.

A PHP check can exit successfully without producing a readable summary. The report marks that check **verification incomplete**. Rerun it with the runner's standard text output. An explicit empty suite stays outstanding even if another job reported passing tests. The report keeps the parsed test count even when later log lines push the summary out of the displayed excerpt.

The loop reads test results before shortening a long log for display. It saves the count and whether the runner reported tests run or tests passed. Repeated runs of the same regression suite can share a count in the evidence table, for example **C3 + C2 (25 passed · same suite, 2 runs)**. Each command keeps its own result. Different executable paths, explicitly selected environments and filtered runs appear separately. Older checks without enough information to compare runners also appear separately.

**Retrying incomplete verification.** A result like **4/4 checks passed** counts recorded commands. The verification table also shows which planned steps those commands proved. If a browser step is missing, the report stays below Level 4 and shows **Local verification · Incomplete**. When functional verification is required and the approved files have passing project checks, the builder gets one additional attempt to run the missing browser check explicitly. The retry also asks for any other missing steps, such as persistence. It uses the existing review approval while the files stay unchanged. Automatic retries and **Retry verification** allow project inspection and recognized checks only. Sending a follow-up during a retry keeps these restrictions in place. The reviewer sees your message before approval. If the files changed while paused, the loop offers **Review updated files** before running another check. A test that changes tracked files also requires a fresh review. Security results from an earlier snapshot stay visible as historical information.

If the step still lacks evidence, use **Retry verification** in the original conversation or reply with project-specific instructions. Each retry checks what remains, including newly failed commands, results invalidated by the reviewer and checks from earlier files. Successful checks on the current files need no repeat. The displayed counts and evidence use the files at the pause, even if the last review covered an earlier version. This also works for an older saved functional verification pause. The app needs fresh evidence for previously untracked commands. It does not change earlier results from conversation text. A changed snapshot needs review again.

The approval summary shows the verification level, current check count, requirements met, parked findings and Git status. Each verification step points to the checks that support it. For example, a browser run labelled **C7** can support service health, the workflow and the browser step. Its test count appears once. Expand **Verification commands** to see each numbered command and result. **Copy report** includes the details. **View changes** opens the changes tab.

A finding's severity and its effect on verification are assessed separately. The reviewer should compare the actual command, test assertions and environment before classifying the finding.

| Effect on this run | What happens |
| --- | --- |
| Unaffected | The finding follows the usual severity rules. A custom URL bug can be unaffected if the check used the correct default URL. |
| Potentially affected | The report shows a warning and explains the uncertainty. Approval remains possible when the finding is below the severity threshold. The highest verification level is 4 until the reviewer resolves the concern. |
| Invalidated | The reviewer must quote evidence and identify the affected checks. A confirmed false pass blocks approval even at low severity. The builder must address the finding and rerun those checks on the final files with the affected assertions. The reviewer confirms the fix. A verification-only run reports the problem without editing files. |

The loop asks once for clarification if the reviewer invalidates a result without supporting evidence or names an unknown check. A rerun that still lacks the required assertions cannot restore verification credit, and the report names what it didn't show. If the fix renamed or replaced the command, the new one takes its place once the reviewer confirms the fix, provided it passes on the final files and proves the same steps. A command that already existed when the check was invalidated doesn't count. Findings count as fixed after reviewer confirmation.

- **Run verification** starts a separate loop on the current project with the same models. It recalculates required steps from the original request and clarifications, retains earlier goals, uses existing checks and read tools, and skips commit drafting. Start any required test services first. Check commands can have side effects. Changes to tracked project content during verification stop approval.
- **Fix remaining findings** starts a separate build and review for evidenced, low-severity findings parked below the cutoff outside audits. The builder is asked to confirm each issue and add regression tests. Save or clear unsent drafts before either action.

**Models and token usage** shows request counts, average and peak reported input, repeated file reads and history compaction. The cache percentage uses only input tokens from requests with cache data. Builder totals include task notes and commit drafting. Totals accumulate across requests.

The loop reuses unchanged project excerpts after checking the current file and context rules. It keeps tool definitions in a consistent order and shortens older tool results in batches to preserve a stable prompt prefix. Recent results stay intact during this extra compaction pass. The original conversation stays on disk unchanged by compaction. **Estimated input removed by compaction** compares the history before and after trimming for each request. It includes history omitted to fit the context window. Provider tokenization, cache charges and subscription limits vary, so this estimate cannot determine billing savings.

If you have moved to another window, a desktop notification tells you when the loop needs you, is approved or stops, and when a command is waiting for your approval; see [Settings → Notifications](Settings-and-Shortcuts).

### After approval

*(from 0.18.42)* After approval the report shows the round, findings fixed, checks, files changed and commit status. The builder drafts a commit message and pull request description with read-only tools. If the builder cannot provide a description, the app uses counts and review results. The fallback PR description leaves out your prompt, attachments, finding titles and check logs. Review the draft before sharing it.

For **Approved for selected scope**, the chat, confirmation and PR review section identify the declined findings the reviewer still wants changed. The builder receives the same scope when drafting.

### From approval to merge

**Working alone?** Choose **Straight to main** if direct pushes are allowed. Commit locally to keep working or push the approved change. You can still choose a new branch for work that deserves a separate review. On a feature branch, **Commit and open PR** confirms the commit, push and request together. If you disable direct pushes and Git cannot identify the default branch, commit locally and refresh the destination.

**Working on a team?** Choose **Through pull requests**. Configure required reviews and CI on the host so the rules apply to everyone. A model's verdict never supplies a required teammate approval. On the default branch you can keep a local commit or send your changes through a new branch. On a feature branch you can publish work in progress without opening a request. Check the branch and any earlier local commits before you push.

**Contributing from a fork?** In **Loop → After approval** choose **Push to my fork and open an upstream PR**. Configure `origin` as your fork and `upstream` as the parent repository. Check that the card lists your fork as the push destination and the parent as the request target. A new request uses the parent's default branch. Both repositories must be on the same host. Sign in with `gh` or `glab` so the app can verify the fork relationship and write access to the source. The account and repository IDs are checked again before pushing. Organization-owned GitHub forks use the GitHub API to open the request.

Before starting work, open the clean local default branch and choose **Loop → Sync fork before work…** in fork mode. Inspect the local, fork and upstream commits. Confirmation fast-forwards the fork first, then your local branch. If you have unique commits or a different default branch name, reconcile the branches manually. A failed local update can leave the fork already synchronized. **Fetch missing history…** asks before fetching branch history. It updates remote-tracking references without moving local branches or editing files. The fork preview lists commits unique to the fork, upstream and your local branch. If the histories diverge, review the local list and reconcile manually. A renamed or transferred upstream requires checking its new path and updating the remote. Shallow repositories may require a manual full fetch.

#### Project preferences

Choose how to publish from this checkout under **Loop → After approval**. Open **Repository policy…** to see the checkout workflow and the destination’s merge requirements separately. Changing your workflow leaves existing merge requirements in place. Policies apply on this computer. Configure protections on the host to enforce rules for everyone.

| Working arrangement | Publication | Merge requirements |
|---|---|---|
| Individual | Commit locally or push to the default branch when permitted. | Choose the Individual preset if you work alone and want to allow a merge without a teammate or reported CI. |
| Team | Start a feature branch and open a request. | The Team preset requires passing remote CI and independent human approval of the current revision. On GitHub only people with write access count. |
| Fork | Push to the verified fork and open the request against upstream. | Use the upstream repository’s policy and the permissions granted by the host. |

New destinations start with Team requirements, including when you publish as an individual. Existing destinations retain the previously selected policy until you edit it. Open **Loop → Saved repositories…** to manage policies saved in the new screen without opening each checkout. For older policies, open the project or a request’s status card and save once to add the repository to the list.

- **Overview** shows the destination, effective requirements and pending edits. Select **Automatic**, **GitHub** or **GitLab**. For a self-hosted GitLab instance such as `code.example.org`, explicitly select **GitLab**. Automatic detection looks for `gitlab` in the hostname. A pasted request URL identifies its own provider. For an SSH remote such as `ssh://git@code.example.org:2222/team/app.git`, the port stays in Git's transport settings. The policy and web link use `code.example.org/team/app`. An SSH alias such as `github-work` counts as the site it leads to. Changing its resolved host, login or port requires a fresh preview. If SSH settings are unavailable when you open or edit repository policy, the dialog explains why and disables saving. Choose **Refresh all** after SSH recovers to load the repository rules. An ordinary local commit remains available when the preview shows the outage. PR fixes require a verified destination. A background fetch that only changes ahead and behind counts leaves the policy screen usable.
- **Local publication** controls direct pushes, commit subject prefix, suggested description and branch cleanup for this checkout and workflow. **Ctrl+Alt+K** opens the local commit preview when **Commit** is available. With **Ask the first time**, the prefix, description and cleanup choices act as defaults for workflows without their own settings. Only Individual mode allows direct default-branch pushes. A request card or saved repository opens only the shared settings.
- **Merge rules** offers Individual, Team and Fork presets. All three keep reviewer groups. Fork requires passing local checks and remote CI, independent human approval on the latest revision and complete AI coverage. It keeps the upstream groups, provider and preferred merge method. To change where you push, select **Fork** under **After approval**. You can also adjust the rules separately. A fork and a direct checkout of the same destination share these rules.
- **Reviewer groups** requires one qualifying human approval per line. Enter `Backend: alice, sam` on one line and `Security: kim, jo` on another. Names are optional. A reviewer can satisfy multiple groups. Lists are maintained locally and do not send requests or synchronize host team membership.

Open **Repository policy** from a request card to preview the proposed rules against that request. The overview compares current and proposed merge decisions for the same revision. It separates host requirements from local rules and highlights new and resolved blockers. Check the available methods and the method each configuration would use. A supported manual selection takes priority, followed by a supported preference and then the first available host method. Each reviewer group has its own row. You can see multiple blockers at once, including missing approvals and failed checks. **Changes on save** compares current and proposed values. Removing a requirement prompts for confirmation. Use **Refresh all** to fetch current evidence. Changing the form only updates the preview. The merge action checks the host again before submission.

The overview identifies the workflow, publishing branch, push repository, upstream, policy destination, hosting account and provider when available. **Policy source** tells you whether the rules come from saved preferences or defaults on this computer. Teammates manage their own preferences. **View on GitHub** or **View on GitLab** opens the policy repository. In Fork mode this is the upstream repository.

**Choosing a request**

When several current review cards belong to this repository, use **Evaluate policy against** to select one by number and revision. The list comes from the active conversation. Opening policy from a card selects that card. Otherwise, choose a request to see its evidence. Switching requests keeps your unsaved policy edits. Each request retains its own CI, approvals and merge decision. Saving applies the rules to the repository on this computer.

| What you see | What to do |
|---|---|
| Approved files changed | **Review changes** opens the changes view. Restore the approved files or request another review. |
| Preview expired | **Refresh destination** rebuilds the publication actions in chat. Confirm separately to publish. |
| Account changed | Use **Check connection**, then **Refresh all** for fresh request evidence. |
| Incorrect fork destination | **View Git remotes** shows repository names without credentials. Compare upstream with the reviewed destination, correct the Git configuration and reopen the policy if the repository changed. |
| Missing approvals or pending CI | **View reviewers** opens the request page. **View checks** opens GitHub checks or GitLab pipelines. |
| Incomplete review | **Review full PR** or **Review full MR** starts a fresh review of the entire request. |

**Reading the preview**

| Scope | What the comparison means |
|---|---|
| Checkout and workflow | The local commit, direct push, feature branch and cleanup rows show what the local settings permit. A push still needs Git access, an approved change and a fresh publication preview. Cleanup offers a separate confirmation and checks the branch again. |
| Repository on this computer | The merge method, CI requirements, reviewer groups and provider apply across checkouts of this destination. A fork uses upstream's merge policy. |
| Hosting service | Host permissions and branch protections apply to everyone. Changing local preferences cannot override them. |

**Available now** lists local commit, direct push, feature branch push and request creation separately. Check the reason next to a blocked action. If a request already exists, use the chat action to push updates to that request. For a fork PR opened with **Fix these**, check that the source points to the fork and the policy destination points to upstream. If upstream does not match the reviewed request, you can still commit locally. Publishing requires a matching upstream. If the remote changes after confirmation, publication stops. A commit already made stays local.

The app checks approved files when you open the checkout policy, every five seconds while it is open and on **Refresh all**. Selecting a chat action checks the checkout and approved files again before confirmation. If a file changed, restore its approved contents or review the changes again. **Confirmation available** means you can review the action. Git and host checks still run before publication.

After five minutes, selecting an expired action refreshes the preview without publishing. Earlier action rows and their keyboard shortcuts are disabled when replaced. Unchanged environment templates you explicitly selected stay selected across preview refreshes and policy saves, including saves for another repository. Changed or unverifiable templates are excluded. Review the new contents and use **Inspect templates…** before including them again. Already committed changes remain tied to the saved commit.

**Merge immediately** and **Enable auto-merge** are separate decisions. For example, while CI runs, the host may allow auto-merge. A local rule requiring successful CI blocks both actions until the checks pass. Without a current request snapshot the overview reports unknown eligibility.

**Refresh all** reads the current checkout, checks the selected hosting connection when its CLI is installed and refreshes a linked request card. The overview shows local timestamps for the destination, connection and request evidence. Connection results and open request evidence each expire five minutes after their respective checks. A different verified account or a failed **Check connection** invalidates outdated evidence across open request cards using that provider and host, even when several requests are open. Merge and auto-merge stay disabled on affected cards until status is refreshed. Sign in again and refresh request status before acting. Use **Refresh all** to recheck CI, approvals and merge availability. While the dialog is open, the app checks the local checkout every five seconds. If you switch branches or change a remote, refresh and review the new destination before saving. If the repository changes in the same checkout and workflow, **Refresh all** keeps your unsaved commit prefix and local publication preferences. If you also edited repository rules, choose **Cancel** to keep the old form open or **Discard** to load the new repository’s rules. Reopen the screen when switching projects or workflows.

Open the policy from your checkout to see the push remote, repository and branch. In Fork mode, compare this destination with upstream. **Check connection** uses `gh` or `glab` to identify the account. A request card always uses the provider in its URL, even while you edit the local provider. For a matching fork checkout and provider, the check also verifies fork parentage and write access to the fork. A successful login alone does not establish write access or the identity Git uses for pushes.

For GitHub repositories, `/pr list` and numbered commands such as `/pr 42` use the resolved push repository in Individual and Team workflows, even with Automatic provider selection. Fork mode uses upstream. A pasted link selects its own repository. The chat shows the selected destination. If the project has no remote, a missing configured push remote, multiple push URLs or an unsupported local path, select one hosting destination in Git or paste the full PR or MR URL. The app will not ask the CLI to guess.

If a protected push switches the checkout to Team mode, the recovery button describes the next step. With the hosting CLI missing or signed out, publish the branch and finish creating the request on the host.

Relative paths such as `vendor/team/demo.git` are local Git destinations, even if they resemble a provider address. If the host cannot be identified, or it is another service such as Bitbucket, you can still publish a Git branch in Individual or Team mode. **Review push risk…** asks for acknowledgement before updating an existing feature branch because it could already have an open request. Check the host manually. No automatic request is created or queued for retry. Fork mode requires a verified destination. If a remote changes during fork sync, refresh the preview before proceeding. An interrupted update may have already fetched history or pushed a fork. Inspect both branches before retrying. A checkout change during the push stops the subsequent local switch and update.

Policy history records the time and a short description of each change. Choose a version and select **Compare** to see the differences without changing your edits. Capitalization differences in repository names preserve the same history. **Restore previous rules** loads one of the ten most recent prior configurations into the form. Review the changes and choose **Save**. Restoration includes the provider, merge rules and reviewer groups. Local publication preferences stay unchanged. Under **Saved repositories**, search by host, owner or project. **Remove policy…** asks before clearing the destination’s rules, provider choice and history across local checkouts. Team defaults and automatic provider detection apply again. Custom reviewer groups are removed.

Use **Reset this section** to reset one tab or **Restore Defaults** to reset the entire form. Choose **Save** to apply changes. Removing or replacing requirements prompts for confirmation with Cancel selected. Without an identifiable remote, only checkout preferences are editable. Use a request card to configure the destination.

Publication and merge actions pause during a save. A failed save leaves the previous settings active and keeps your edits available for retry. After a workflow change, use the refreshed publication card. Switching back to **Ask the first time** withdraws the previous publication choices.

| Setting | Default and effect |
|---|---|
| Direct default branch pushes | Available only in Individual mode. Turn it off to use feature branches. |
| Local checks | Required for merging loop work. Turning this off allows missing optional checks. Failed checks and missing required verification still block. |
| Remote CI | The Team preset requires passing CI even for queueing. With this rule off, confirmed absent CI can be allowed by the host. Hidden GitLab pipeline data blocks merging. |
| Human approval | Requires a verified human other than the request author. AI approval never counts. |
| Latest revision | Requires a human approval tied to the current commit. The status card distinguishes recorded GitLab approvals from verified approval of this revision, including for named groups. When GitLab cannot establish this, finish on GitLab or explicitly change the policy and require human approval separately. |
| Partial AI coverage | The Individual preset allows explicit confirmation. Team, Fork and unfamiliar destinations require complete coverage by default. Saved repository rules take precedence. When enabled, only measured gaps can be confirmed. Unknown or inconsistent coverage requires a fresh review in every workflow. Serious findings, incomplete security scans and stale reviews still block. Choose **Review again** if a saved review lacks a complete file list, matching coverage and fingerprints, or security evidence. Older reviews remain readable. Reviewing one again reads every file and still follows up its findings, with your choices and wording. You can share selected findings with a warning. A clean report, GitHub approval, merge and auto-merge require the evidence. |
| Merge method | The card follows the saved preference when supported. An explicit selection on that card takes precedence until unavailable. For GitLab, **project default** leaves the MR’s squash setting unchanged. **squash** and **preserve commits** explicitly choose the behavior when allowed. Check the effective choice in the confirmation. |
| Local cleanup | Optional after merge. Disabling it withdraws the delete action, including on an existing receipt. Deletion requires confirmation. |

**Which remote gets the push?** A branch-specific `branch.<name>.pushRemote` takes precedence over `remote.pushDefault`. Without either setting, fork mode uses `origin`. Other modes follow the branch's remote, then `origin` or the only available remote. The preview reads the push URL, which can differ from the fetch URL. If the destination is uncertain or authentication fails, check Git settings and use **Refresh destination**. A local commit remains available. For the first push to an empty repository, choose **Commit to the default branch** under **Loop → After approval**.

In **Automatic** mode, Bitbucket, Codeberg and unverified custom hosts use Git-only publication. For a self-hosted GitHub or GitLab server, select the provider explicitly to keep manual request creation available without its CLI.

New branches keep the previewed push remote. If a proposed name has a conflicting push setting, choose a different name. Multiple push URLs disable publication while leaving local commits available. If the host CLI is missing for an existing feature branch, **Request status unknown** means a push could change an existing request. Inspect the branch on the host before choosing **Review push risk…** and ticking the confirmation. Fork verification still requires a working CLI.

Below the report, **Ready to commit** shows the branch and the available actions.

| Where you are | First choice | Also offered |
|---|---|---|
| A feature branch | **Commit and open PR**: commit, push, open a pull request into the default branch | **Commit and push**, **Commit** |
| A feature branch with an open pull request | **Commit and push to PR #*n*** | **Commit** |
| The default branch, working alone | **Commit and push** | **Commit**, **New branch and PR** |
| The default branch, working through pull requests | **New branch and PR**: a new `loop/…` branch with the changes, pushed, with a pull request | **Commit** (local only) |
| Default branch of a fork | **New branch and PR** into upstream | **Commit** |
| Feature branch with a verified GitLab request | **Commit and push to MR !*n*** | **Commit** |
| No remote | **Commit** | |

The first time a loop is approved on a verified default branch, choose the individual, team or fork workflow. It remembers the answer for that project. Change it under **Loop → After approval**. If the remote refuses a protected default-branch push, the app saves Team mode before offering **Open a PR** or **Open an MR**. If saving fails, use **Retry Team setup**. After confirmation, the app puts the existing commit on a new branch and pushes it. Request creation uses the signed-in CLI or a manual handoff. Your local branch keeps the commit. Recovery requires that exact commit to remain checked out on the original branch. If HEAD moves, the app stops before creating or pushing a recovery branch.

**Custom SSH settings.** The preview checks Git’s SSH command and variant, including environment overrides. The app checks that OpenSSH resolves to an executable in a standard installation folder, even when Git selects it through PATH. The `ssh` on your PATH can be a link, for example from Homebrew or Nix, as long as it leads to a standard installation. If OpenSSH is missing or resolves to an unsupported location, such as a conda environment, SSH publication pauses and says so. Ordinary local commits remain available. Windows executable paths are rejected on Linux and macOS. A separate key (`ssh -i ~/.ssh/work_key`), another config file (`-F` with a full path, not `~`), a port (`-p`), `-4`, `-6` and common `-o` settings such as `IdentitiesOnly=yes` are fine. Custom wrappers, conflicting ports and options that can lead to another server, such as `-J` or `-o HostName`, pause SSH publication. Review the Git settings or use your usual Git client for those configurations. HTTPS remotes do not require SSH validation. A pre-push hook, including Git LFS, is given the remote's own name. With Git older than 2.46 or a remote name containing `=`, the hook gets a temporary name starting with `polyglot-` instead.

**Using a custom SSH config.** For `ssh -F`, give the full absolute file path. Quote paths containing spaces. Replace `~` with the actual home directory. Open **Repository policy → Review SSH configuration…** and inspect every listed file locally. OpenSSH can run commands while inspecting settings. Choose **Trust for this session** only if you trust all listed files. Cancelling keeps remote actions paused and local preferences unchanged.

Trust applies to this checkout until the app closes. Edits to the config or an included file require another confirmation. Use one literal absolute path per `Include` line. Relative paths, wildcards and dynamic includes pause publication. Ordinary OpenSSH defaults and `-F none` do not require this approval.

**Mixed fork remotes.** You can push to an HTTPS origin and use a trusted SSH upstream. The app checks each destination separately. Discovery, fetching and pushing use private copies of approved custom SSH files until Git finishes. If you add a remote while Repository policy is open, the app rechecks the destination on Save. Review any new trust request and use **Refresh repository policy…** before saving. Your local edits carry over. Changing the SSH command or identity after a fork preview requires a fresh preview, even when the host and repository stay the same.

#### Commit now and push later

Choose **Commit**. Reopen the same project and conversation when you are ready to publish. Depending on the branch, choose **Push**, **Push and open PR**, **New branch and PR** or **Push to PR**. GitLab uses MR labels. These actions reuse the original commit. A different checkout, branch, destination or changed request pauses publication. If the branch has newer commits, push them from Source Control. Older sessions without the required identity data need a fresh review or manual publication from Source Control.

**Committed while SSH was unavailable?** Choose **Refresh destination** after SSH recovers. Check the commit, branch, repository, SSH endpoint and any fork upstream. **Confirm destination** saves the verified destination and opens a publication preview. You still choose and confirm the push separately. If the configured remote URLs changed, restore them or inspect the commit in Source Control. The app will not create a duplicate commit.

**Preview outgoing changes** separates the commits missing from the push destination from earlier commits in the proposed request against the target branch. The lists stay local. For example, if you pushed a change to your fork yesterday, it may already be on the fork and still be new to upstream. Review that change before opening the request. Fetch missing history before retrying.

**Open as draft** is available during creation. On your own open request, use **Mark ready for review…** to remove draft status or **Request reviewers…** to enter up to 15 comma-separated usernames. Leave out the author. Variants such as `Alex` and `@alex` count once. The preview keeps the first spelling. Choose **Preview request**, then check the account, recipients and revision before confirming. The preview sends no notifications. These actions can notify teammates. For GitLab, compare the existing and proposed reviewer lists. If the current assignments cannot be verified, refresh before adding people. During a status refresh the dialog keeps your usernames and temporarily disables **Preview request**. You can continue when the same revision, branches and account are confirmed. If they changed, check the updated request and reopen the dialog. Cancelling the username dialog leaves pending status refreshes active.

**Hosting CLI missing or signed out?** Git can still publish to a verified default branch when direct pushes are allowed. For a new branch, choose the action ending in **continue on GitHub** or **continue on GitLab**. This pushes the branch and leaves request creation to you. After installing and signing in with `gh` or `glab`, choose **Check or resume request…**. Wait for any policy save to finish. Restore the workflow and provider used for the push if they changed. Confirm the account, destination, branch and commit. Changes to unrelated remote branches do not interrupt this confirmation. The app checks the selected source, target and account again, then reconnects an existing request or offers a separate creation preview. Fork publication and updates to a known request require provider verification. If the installed CLI cannot verify an existing feature branch, sign in before publishing it.

**Check or resume request…** is available if a push succeeded but request creation was interrupted. Reopen the original conversation and branch. The app checks the original publishing account and remote tip and looks for an existing open request. If an older record has no confirmed account, inspect it on the host before proceeding manually. A matching request reconnects without a write. Otherwise inspect the host, including closed requests, before confirming a new request. The dialog regenerates the text from the saved draft, so review any edits again. This action never commits or pushes a second time. A changed head or target requires another review.

Each Git action opens a confirmation first. It lists the steps and the files, and lets you edit the message, the branch name and the pull request text. The app writes a **Review** section into the pull request: who built and reviewed it, the rounds, the findings fixed, withdrawn and not sent back, the checks, and what the review couldn't verify.

- **Use the original project and conversation.** While Git is working, wait for it to finish before starting another task. The app checks the checkout, branch, HEAD and remote against the confirmation. If they change, check the repository and confirm the new action separately.
- **The confirmation lists each step before anything runs.** Anything left out or worth checking is highlighted. You can edit the commit message and, for a pull request, the branch name, title and description. The suggested branch name comes from the builder's commit subject. The steps follow the branch name as you type, and the main button stays off until every required field is valid. Press **Ctrl+Enter** to confirm from a text box.
- **Only the selected files go into the commit.** The commit takes the files the loop changed and nothing else. Staged changes to other files stay staged. The confirmation counts other uncommitted files. The card counts the reviewed paths, eligible files and exclusions separately. It names excluded paths before you confirm.
- **Changed files and symlinks.** A changed file or a path that now goes through a symbolic link stops the commit. Start a new review or inspect the changes in **Source Control**.
- **Before publication**, the app checks the local commit’s parent, changed paths, file types and contents. If a hook or Git conversion changes the result, the local commit remains for inspection. The app stops before pushing or offering a release. A push sends the verified commit by its exact ID.
- **A file that already had uncommitted changes when the loop started** is flagged: the commit includes those earlier edits, which the reviewer saw only as context. Turn on **Review from the last commit** to have them reviewed too.
- **If a pre-commit hook refuses the commit,** its output is shown and nothing is committed. Fix what it reports and choose again. If the fix changes the loop's files, they need another review first.
- **Request creation.** Sign in with `gh` for GitHub or `glab` for GitLab. The GitLab dialog sends your edited title and description to the source project with the intended target project and branch. Without `glab`, choose **Commit, push and continue on GitLab** to finish in the browser. If creation times out, check the host for an existing request before trying again.
- **Local history.** The app allows only new branches and fast-forward updates. It verifies the remote tip at push time and stops if another developer took the branch name or changed the destination. A remote merge needs a separate confirmation. A push that the remote refuses because it has newer commits leaves the commit local: pull, then push.
- **Release.** After a commit on the default branch, if the project documents its release (`RELEASING.md`, a `docs/release…` page, a release section in `CONTRIBUTING.md`, `CLAUDE.md` or `AGENTS.md`, or a `release` target in a Makefile or justfile), **Release…** asks the builder to follow it in Agent mode. The original project must still have that exact commit checked out on the default branch when you click. The release instructions must be tracked. Commit or set aside staged, unstaged and untracked work before retrying, including changes in submodules. Git-ignored files are outside this check. If the instructions changed, inspect them and review the new commit before releasing. Every push, tag and publish still asks for your approval. The loop doesn't review the release steps.

#### Why the file counts can differ

If the report shows eight changes and the commit includes seven, look for **Excluded from this commit**. For example, the local validator may have checked `.env.example` without showing its contents to a model. Choose **Inspect templates…** to read eligible templates locally. Tick only files you have checked for real credentials, choose **Update selection**, then confirm the file list. The selection lasts for this card. Reopening the conversation resets it. The app checks the reviewed fingerprint again before committing and checks the committed file before pushing. A private `.env`, unsafe path, unvalidated template or changed file cannot be included through this control.

#### Reading the report

**Publication readiness** brings together the independent verdict, patch coverage, local verification, security checks, commit inspection, clean-copy results, push and latest remote CI. Read **Merge readiness** before acting. **Approved** describes the independent model review.

For example, **Patch coverage · 78/80 complete · 1 partial · 1 omitted** means the reviewer received 78 entire patches. The app compares delivery records with a separate list of expected patches and their fingerprints. If the list is missing, stale or inconsistent, **Unknown** means you need a fresh review. When an approval arrives with gaps and there is tool budget left, the app can ask once for the missing material. That retry requires a new readable verdict. If the reviewer stops or sends an unreadable answer, choose **Start review** to retry. If gaps remain, use **Review full PR** or **Review full MR**. When the destination allows partial coverage, the merge or auto-merge confirmation lists the gap. This setting cannot clear missing setup inputs, outstanding verification commands, stale request evidence or incomplete security checks.

Three commands run seven times appear as three checks and seven recorded attempts. Repeated passes distinguish final files from earlier versions when snapshot information is available. A failure followed by a pass stays visible. Copying the report includes the latest saved delivery state and the time of the last recorded CI result when available.

Commit inspection checks for missing environment templates even when
**Excluded files** is empty. It checks the committed snapshot, so having
a local `.env.example` does not resolve a missing file. A script that
reads that template can block publication until a corrected commit
includes it or removes the dependency. Check the file for secrets before
including it. Opening the original review refreshes older inspections.

For newly discovered dependencies the scanner looks for literal input
paths in setup commands, configuration and common file reads. In Python
it can follow a literal assigned in one statement and read later in the
same file, such as `template = Path(".env.example")` followed by
`template.read_text()`. For a script in `scripts/setup.py`,
`Path(__file__).with_name(".env.example")` and
`Path(__file__).parent / ".env.example"` both refer to
`scripts/.env.example`. A file with the same name in the repository
root cannot satisfy that read. In the same script,
`Path(__file__).resolve().parents[1] / ".env.example"` refers to
the repository root. The scanner follows constant nonnegative parent
indices up to 63 and literal directory changes such as `os.chdir("config")`.
Calling `os.chdir(Path(__file__).parent)` or
`os.chdir(os.path.dirname(__file__))` resets the working directory
to the script folder, even after a previous directory change. A later
`open(".env.example")` then requires `scripts/.env.example`.
A relative path converted with `Path.resolve()`, `Path.absolute()` or
`os.path.abspath()` keeps the directory in effect at the time of conversion.
For example, after changing to `scripts/`, a saved
`Path(".env.example").resolve()` still points to `scripts/.env.example`
after changing to `config/`. The scanner treats `Path.cwd()`, `Path(os.getcwd())`,
`Path().resolve()`, `Path("").resolve()` and `Path(".").resolve()` as
the same directory at the time of evaluation. It follows imported aliases
such as `from os import getcwd as here`. Plain `Path()` and `Path("")`
stay relative until used. This is a static check of project paths.
It uses the resolved path for each expression and checks unresolved
expressions separately, even when both appear on one line.
It inspects the commit without running the script. Writing a template, mentioning it
in a test fixture or storing its name in a constant does not by itself
establish a dependency. The scanner still checks known exclusions conservatively.
Computed paths, indirect reads and unknown working directories can
require manual verification. Run the project's setup in a clean checkout
before relying on it.

After a commit, **Reviewed changes** lists the original review scope. The local commit line counts included paths. **Excluded files** names each omission and explains why it was withheld. An approved local review can still have a blocked merge. For example, `scripts/create_env.py` may read an untracked `.env.example` on your computer. A teammate cloning the branch will not get that file. The preview checks common scripts and configuration files for literal paths to excluded templates, including paths relative to the project or script folder. Examples include a `package.json` setup script, a quoted Compose path such as `"my app/.env.example"`, and `Path("backend") / ".env.example"`. The app checks again against the actual commit. A missing template referenced by code blocks merging, even if the reference is optional. A mention found only in documentation or a comment, including a trailing comment, gives an advisory. Quoted folder names keep their spaces. JSON, JSONC and YAML are parsed locally. The scanner distinguishes script commands, including Composer script arrays, from paths in ordinary settings. It reads Compose inline lists and mappings, Windows paths in PowerShell and batch scripts regardless of extension case, and code after a JavaScript block comment. It also reads a shell string such as `sh -c "cp api/.env.example .env"`, JSON keys ending in `Command` such as `postCreateCommand`, and calls such as `execSync` and `os.popen`. It checks local Dockerfile `COPY` and `ADD` sources, including JSON arrays, plus `RUN`, `CMD`, `ENTRYPOINT` and Makefile recipes. The scanner checks local Docker bind mount sources. It follows heredoc scripts piped to a shell or sent directly to one, including `bash -euo pipefail <<EOF` and `sudo -u app bash <<EOF`, and skips ordinary heredoc text. The scanner checks whether a launcher passes input to the command. For example, `docker exec -i web sh` reads a heredoc as a script. The scanner reads an inline Dockerfile passed to `docker build -f - .` and checks local sources such as `COPY api/.env.example /app/.env`. It also checks inline Compose files and Kubernetes manifests supplied with `-f -`. Ordinary data such as input to `docker login --password-stdin` is skipped. Removing `-i` stops Docker from forwarding it. Compose forwards input by default, even with `-T`, unless interactive input is disabled or the command is detached. Container names and ordinary arguments such as `echo bash` do not select the shell. The scanner also follows simple nested invocations such as `su app -c 'bash -s'`. An unquoted heredoc can still run command substitutions, so the scanner checks those too. It respects continued Makefile comments, inline shell recipes, and Dockerfile escape directives. After `cd api`, commands and heredocs that read `.env.example` use `api/.env.example`. Python subprocesses inherit `os.chdir` unless they set their own `cwd`. A relative symbolic-link target starts in the folder containing the link. A GitHub Actions step can override its job or workflow directory. GitLab setup commands carry into the job script. Docker stages inherit `WORKDIR` from a named parent. If the folder is unknown, the scanner checks the literal path after variable prefixes such as `${ROOT}/${SERVICE}/`. Files with the same trailing path can then require inspection. In a Dockerfile, the scanner follows continued instructions and reads multiple heredocs in order. A standalone `RUN <<EOF` normally runs a script. When a command receives the block, the scanner checks how it uses that input. For example, `RUN <<EOF cat > /notes` writes text. The scanner still checks local `COPY` and `ADD` sources alongside inline files. Quoted text such as `echo '<<EOF'` does not open a block. The scanner recognizes punctuation and partly quoted delimiters, checks literal Python and Node.js file references, and resolves local sources from the Docker build context. In Python heredocs, the scanner follows imports, callable aliases, assignment expressions and starred unpacking. It tracks changes to command lists, allows loops to run zero times and applies `finally` before passing an exception to an outer handler. It keeps each path with its access mode across branches and exception handlers, follows bound path methods, and recognizes files read through `fileinput`. For example, a branch that writes a template can coexist with a branch that reads a different file. In a simple `cp` or `mv` argument list, the scanner checks a known source even when the destination is dynamic. It also recognizes the destination when the source is dynamic. For example, `shutil.copy('api/.env.example', '.env')` requires the source template. Creating the template with `open('api/.env.example', 'w')` does not require it beforehand. Printing a path is harmless, while printing the contents of a file still reads it. The scanner keeps multiline calls together when it encounters shell variables or older Python syntax. If a template read depends on an unknown directory, the scanner cannot recover the block structure, or inspection exceeds 64 distinct states at a join or 65,536 work steps, the result is **Inspection incomplete**. An `ONBUILD` reference appears as a downstream advisory unless a later stage in the same Dockerfile inherits that stage. In that case a missing input blocks publication. If the scanner cannot tell whether a pipeline runs a heredoc as a script, it reports **Inspection incomplete**. Check the input redirects and filters locally. Make the shell invocation explicit or include the validated template, then retry verification. The report omits command contents. A multiline arithmetic expression can include a bit shift. A shift such as `$((1 << 20))` is not read as a heredoc. Makefile assignments are read with or without spaces, as in `ENV_FILE:=api/.env.example`. Comments after shell operators such as `;` give advisories in scripts. Nested PowerShell and batch commands support Windows paths such as `api\.env.example` in a command. In a shell, `#` starts a comment only at the start of a word, so a line containing `$#` still counts. If a stray quote prevents parsing a whole `run` block, the scanner checks its lines individually. For example, the scanner treats `["cp", "my app/.env.example", ".env"]` as three arguments in a Dev Container command. It reads each Composer script entry as a separate command. It accepts comments and trailing commas in `.json` and `.jsonc` files and keeps punctuation inside strings. If a matching configuration file cannot be parsed, exceeds 2 MiB or nests more than 12 shell commands, inspection stays incomplete. Reopen the original review to refresh an older inspection of excluded files. Dynamically computed paths can escape this check.

An older report with exclusions stays blocked while its inspection is missing or outdated. Reopen the original loop with the original commit available locally. If inspection fails, restore the commit locally and reopen the report.

If a required file was left out, choose **Resolve excluded files…** and **View local changes**. Check that the template contains placeholders. Use a follow-up loop with **Review from the last commit**, inspect the template locally and confirm the new commit. This leaves existing commits intact. Review the whole request when earlier commits fall outside the latest approval.

A binary, oversized, unreadable or withheld file has no reviewable text patch. The report lists these separately. Even if your repository permits partial reviews, the loop cannot authorize a direct push, merge or release with these gaps. You can share a branch and review the published request separately. A validated environment template counts as local validation. Its values stay private and including it in the commit still requires your approval.

#### Which actions are available?

| Action | When verification is outstanding |
|---|---|
| Commit locally | You can save approved changes and inspect the resulting commit. |
| Push a feature branch or update an existing request | You can share work for review. Check the warnings in the preview and resolve outstanding checks before merging. |
| Push to the default branch | Requires direct push permission, independent approval, current requirements, the configured checks and a verified commit. A destination that requires passing local checks still requires them when a loop makes checks optional. Waiving a failure does not authorize a direct push. If the final inspection fails, the commit stays local. |
| Merge or enable auto-merge | Resolve publication blockers and satisfy the repository and host rules. For missing evidence, choose **Review full PR** or **Review full MR**. |
| Start a release | Requires complete coverage, independent approval, completed security verification, passing local checks and a clean default branch at the verified commit. The app checks again when you select **Release…**. |

A clean-copy check is optional. Once you start one, an outstanding result blocks a direct default-branch push, merge, auto-merge and release. The partial coverage preference applies only to known coverage gaps on direct pushes and merges. It cannot waive a failed check.

#### Checking a clean copy

Choose **Verify local commit…** after committing or **Verify published commit…**
after pushing. Check the commit ID. Start with **Recommended** if you are
unsure what to run. The app looks at the committed files and shows suggested
commands before anything runs.

| Level | What it selects when available |
|---|---|
| **Quick** | Lightweight checks such as Python syntax, Composer validation, Go module verification or Compose configuration. |
| **Recommended** | Quick checks plus dependency setup, linting and standard tests. |
| **Full** | Recommended checks plus supported builds, integration and browser tests, smoke tests and isolated Compose service tests. |

1. Review the detected projects, commands and folders. For example, a web app
   might show `[frontend] npm ci` followed by `[frontend] npm test`. The folder
   in brackets is where the command runs. **Passed in review** means the same
   command and folder matched earlier successful evidence. The command still
   needs to run on the commit.
2. Select the checks you want. Selecting a test also selects its required
   setup. Clearing setup clears dependent tests. A disabled row explains
   what is missing. If a level offers no checks, try a broader level or
   consult the project's README or CI workflow.
3. For a custom command, enter one plain command at the project root.
   Once discovery finishes, **Add command** appends it to the list so you can enter another. A
   command left in the field also runs when you confirm. Choose **Clear
   checks** first to run a custom sequence alone. Shell chains such as
   `npm ci && npm test` are refused. Add the two commands separately.
4. Select **Run selected checks**. In one temporary copy the app runs
   suggested Compose checks and cleanup first, followed by other suggested
   checks, then your custom commands in the order you entered them.
   Setup files remain available to subsequent steps. A failed
   prerequisite leaves selected dependent tests blocked. Independent
   checks can continue. For example, if `npm ci` fails, a later successful
   install still leaves `npm test` outstanding until you run it with setup.
   **Stop after current check** lets the current command finish and runs
   cleanup. If that command fails, tests that depend on it stay **Blocked**
   and appear in the retry preview. Unrelated pending checks are **Skipped**
   and stay out of the retry.
5. Read the outcome above the progress bar. The bar counts processed
   steps. **Selected checks passed** means every selected step succeeded.
   **Action required** flags failed, blocked or incomplete checks and
   cleanup warnings. A blocked test may be waiting for an installer
   or a database. A test runner reporting failures takes priority over
   environment hints such as “Connection refused” in its logs. Expand
   **Show commands** for exact commands and folders.
6. Choose **Retry failed checks…** to review the unsuccessful checks
   and their setup in the original order. The preview restores project
   warnings. Reconfirm any temporary settings. A check that used temporary
   credentials or disposable PostgreSQL requires those options again,
   even after a restart or when recovering from the PR screen. The app
   saves the required options without saving permission or secret values.
   **Run selected checks** starts a fresh copy of the same commit. An
   unrelated success cannot clear an earlier failure. Check **Clean-copy
   verification** and **Latest attempt** in the report for outstanding work.

If a running command is interrupted, its result is **Incomplete**. Checks
that depend on the interrupted setup are **Blocked**. The retry preview
includes both. Unrelated checks that never started remain **Skipped**.
Stopping during temporary database preparation leaves no new retry to
resolve. If a check has already finished, the app finishes saving its
result before closing when possible. An unconfirmed save leaves a failed
check visible and marks a successful check **Incomplete** for retry.

**Prepare a test environment.** Missing settings appear before execution.
Example files may list optional values. Check the README when unsure.
The app never copies your untracked `.env`. Two optional controls appear
for supported projects.

- **Use temporary test credentials** generates random settings for recognized
  Compose, Django or Laravel checks. These replace the named settings for
  the selected commands, even if your shell or a Compose example file
  already supplies them. In Compose, this includes inherited entries such
  as `- POSTGRES_PASSWORD` and `POSTGRES_PASSWORD: null`, including entries
  inherited through YAML merge keys. A quoted `#` stays part of the value.
  If the preview warns about settings it could not inspect, check those
  settings before running. External environment files may still supply
  credentials. In Django,
  this covers literal names in `os.getenv`, `os.environ.get` and lookups
  such as `os.environ["DJANGO_SECRET_KEY"].strip()`. Optional lookups
  with defaults stay optional. Custom commands and package
  installers do not receive generated values. Other inherited environment
  settings still apply.
- **Start disposable PostgreSQL on localhost** is available for Django checks and tests
  with a recognized PostgreSQL configuration and a matching versioned
  `postgres` image in Compose. Have that image available locally. This
  option uses the local Docker socket at `/var/run/docker.sock` or the
  Windows Docker Engine named pipe. It ignores `DOCKER_HOST` and context
  overrides. If you use only a remote daemon or a custom socket, configure
  a separate test database yourself. The app creates a separate container with
  a random password and port, then removes it and its volumes. It never
  pulls an image for this option. Configuration checks and tests for one
  Django project share this database during the run. The option requires
  a single, recognizable connection. The app checks that the launcher and
  the loaded settings both use the database it started. The child process
  also pins PostgreSQL's driver address and port and clears inherited
  service and password settings. Your shell stays unchanged. A mismatch blocks
  the check. If loading settings fails because a required key is missing,
  the message identifies the key so you can retry with the right option.
  If Docker becomes unavailable or its identity changes, check the cleanup
  warning. Verify the original daemon and container name before removing
  any resources.

For a Django project missing `DJANGO_SECRET_KEY` and `POSTGRES_PASSWORD`,
select both options when offered. The first supplies values for Compose
validation and Django configuration. The second gives the Django test
runner its own database. For other services, configure a disposable test
instance yourself. A temporary password alone does not isolate a database.

**Run trusted projects only.** Project code, package installations and tests
run with your account, environment and network access. They can affect
other files and services. Use disposable data. Never enter credentials.
The app exports ordinary tracked files from Git, excluding working-copy
edits, untracked files, local-only dependencies and Git metadata. A file
already tracked by Git is part of the snapshot. Each command has 120 seconds.
The temporary copy is removed at the end. Symlinks, submodules, projects over
20,000 files and exports larger than 128 MiB are unsupported.

**What the app can detect.** Suggestions cover Python and Django, Node.js
with npm, pnpm, Yarn or Bun, PHP and Laravel, Maven and Gradle, Go, .NET
and Docker Compose. Discovery checks the root and up to four directory
levels. Complex workspaces and nonstandard layouts may need custom
commands. Browser tests can need installed browsers and a separate test
server. Service access and package downloads can only be confirmed at run time.

**Workspaces and mixed projects.** In a declared Node.js workspace, look
for one dependency install at the workspace root and separate checks in
each selected package. For example, a pnpm workspace with a root lockfile
can show `pnpm install --frozen-lockfile` followed by
`[packages/web] pnpm test`. Scoped directories such as `packages/@acme/web`
are included when they match a workspace declaration. In npm, declaring
`!packages/tool` before `packages/*` keeps the tool independent. Listing
`packages/tool` explicitly afterward adds it back. An empty npm workspace
list at the root allows separate checks for the root and independent
packages. If the root already includes `apps/web`, an empty list in
`apps/web/package.json` still lets that member use the root install.
Check the notes if package managers disagree.
If a `package.json` is unreadable, invalid or larger than 512 KiB, the
app leaves out automatic Node.js suggestions under that folder. Check the
committed manifest before choosing a custom command. Other projects
remain available.

For a suggested Playwright check without a browser test script, the app
looks for the installed launcher in the package first, then up to the
workspace root. The test still runs in the package folder. It never
downloads a launcher or uses a global one for this step. A missing or
unusable launcher after installation leaves the check incomplete. Check
the package dependencies and retry with setup.

A JavaScript `tests/` directory and Ruff settings alone do not trigger
pytest. The app looks for Python test files or test configuration.

**Docker Compose.** For a supported local build the app substitutes a new
project ID for `SESSION`, builds a one-off test container and uses
project-specific volumes. It shows the cleanup command and attempts cleanup
even if a check fails. It does not reuse a running container for this step.
For shared or ambiguous setups, including bind mounts, named external
resources or multiple manifests, the app can suggest just configuration
validation. A recognized tracked `.env.example` may supply settings.
An invalid build field or a Dockerfile entrypoint that could intercept
test commands can also limit suggestions to configuration checks. Other
projects remain available. A Compose test needs a recognizable passing
test summary. A service startup message or a successful build alone leaves
the test incomplete. For Django and Python unittest, `Ran 2 tests` followed
by `OK (skipped=2)` leaves the check incomplete. If one of the two tests
ran and passed, the app counts one executed test. Prefer a test image
that runs the supplied command and a reporter that prints its results.
This also applies to custom Compose commands. For a smoke script, print
`PASS functional` on its own line after the workflow succeeds. A health
check alone cannot prove the workflow ran.

**Retrying a smoke check.** If the script reports `FAIL persistence`, a
retry that prints only `PASS functional` leaves the check open. Run the
same command again and confirm it prints `PASS persistence` after testing
the stored data. If several assertions failed, all must pass in one
successful attempt. The app remembers these requirements across restarts
and recovery after deleting the chat.

**Playwright results.** The app reads text summaries and Playwright JSON
reports printed to the terminal, even when an npm script prints other
messages before or after the report. A suite with only skipped tests stays
incomplete. A test that passes on retry counts as executed. If one script
runs Node.js unit tests and Playwright, a reported unit test failure still
fails the check even when Playwright passes and the script exits with
code zero. Unexpected results or errors fail the check. If your reporter only writes to a file,
enable a terminal reporter as well so the app can verify the result.

Custom commands, project scripts and browser tests can still contact
existing services. Inspect their targets before running them.

**How results count.** A success applies only to that command. Local
functional verification, clean-copy checks and remote CI stay separate.
The report counts distinct checks. A process that fails or reports failing
tests remains outstanding. Zero-test and dry-run results can be incomplete
even with a successful exit. A skipped step creates no attempt and cannot
clear a previous failure. The suggested Playwright check includes validating
the local launcher after installation. A failed snapshot
inspection prevents verification until the original commit is available.
The saved report contains outcomes, command fingerprints and the names of
outstanding assertions. Raw command text and output from this screen stay
out of the report.

For an older failure without a fingerprint, choose **Revalidate earlier
failure…** in the original conversation. Confirm a replacement command that
tests the same behavior. Only an explicit successful revalidation resolves
that unidentified failure.

While verification runs, the app prevents reloading or switching conversations. The result belongs to the original conversation and commit. The report, repository policy preview and available publication actions update when verification finishes. If verification changes while a confirmation is open, review the updated evidence and confirm again.

Missing setup inputs, incomplete commit inspections and failed clean-copy checks block merge and auto-merge for that request and commit across conversations and restarts. A full PR or MR review also checks for these blockers. A separate conversation cannot clear the original failure by saving a successful review.

**If you opened the request on the host**, review it using its link. For a supported push recorded before the request existed, the app matches the provider, destination, source repository, branch and exact commit. Two forks can share a commit without sharing a blocker. If a matching source cannot be verified, refresh the status after restoring access.

**Older commit inspections.** Reopening an approved loop with an outdated setup scan starts a fresh inspection of the saved commit, including commits without excluded files. Publication stays pending until the app verifies the revision and setup inputs. Reinspection does not run project commands or clear earlier test failures.

**If you deleted the original conversation or replaced its loop**, reopen
the same project and review the same request revision. Choose **Resolve
verification blockers…**. For a custom check, keep its suggested setup
selected and re-enter the exact failed command. For example, if `npm ci`
passed before `npm run test:ci` failed, keep `npm ci` selected and type
`npm run test:ci`. Both run in the same new copy. The same rule applies to
suggested checks and custom Node.js commands such as `node scripts/check.js`,
`npx --no-install playwright test` and `node_modules/.bin/vitest run`.
If you type commands yourself, add the original installer first. Adding it
after the test or choosing an installer for another package cannot clear
the failure. Clear unrelated setup if you are retrying only one check.

Keep directory options in the command you re-enter. Both
`npm --prefix frontend test` and `env -C frontend npm test` can depend on
an install in `frontend`. Retry the exact form you originally ran. A
`--prefix` passed to a script after `--` does not select another package.
The app reads npm settings for the selected package and workspace. If
`if-present=true` lets npm skip a missing test script, a quiet exit leaves
that check incomplete. Check the script name and enable a test summary.

Keep environment settings in the command you re-enter. For example,
`env CI=true npm test` still needs the original install and cannot be
replaced with `npm test`. For multiple installers, the preview restores
their original order. If the installer itself included settings, re-enter
that exact command and choose **Add setup**. The app checks its fingerprint
before adding it. Never enter secrets.

For example, if you used `npm --prefix frontend ci --offline`, enter that
full command and choose **Add setup** before retrying the test. The app
checks the options too. If two deleted conversations used different
setup sequences for the same check, the app offers one sequence at a
time. After the first passes, reopen **Resolve verification blockers…**
to review and run the other sequence. Each conversation keeps its own
failed smoke assertions.

The app rechecks the project, revision and outstanding fingerprints before
execution. It can reconstruct recognized setup commands whose fingerprints
were saved with that check. Older records may have only the failed command
fingerprint. Arbitrary setup scripts cannot be reconstructed. If the check
cannot be reproduced, publish a corrected revision and review it.

**Paused: review context exhausted** means the reviewer ran out of room before returning a verdict. Passing checks remain visible. The app can shorten large file reads and retry a rejected request up to twice with less context. **Latest input estimate** shows the estimated size and limit for the last successful request. The pause message describes the request that could not fit.

Choose **Start review** to retry the pending review without starting the build over. The app checks the project again. On the same snapshot with the same reviewer, the app prioritizes missed patches and suggests where to continue reading large files. Earlier attempts guide the order of reads. The new review must still establish coverage and return a verdict. A PR report distinguishes shortened reads from reads replaced entirely by omission notices. If the required material alone is too large, choose a reviewer with more context or reduce attachments for a new run.

**Context efficiency** compares repeat reads for the same model role, file and options. Identical and changed counts compare the returned text. Identical reads can still be useful after earlier context has been dropped. The model receives a short reference only when the same result is still available in the request. Later review rounds prioritize changed patches, unresolved findings and patches that did not fit in earlier requests. The app can reuse an unchanged patch after the complete patch reached the reviewer in a prompt or through tool pages. Delivery does not guarantee that the model understood the change. Provider cache hits vary by provider and workload.

#### Checking and merging a request

Before updating an existing request the app checks its actual target commit, including release branches. A moved target requires a fresh preview. Creation uses a temporary credential for the account shown in the confirmation. If the account or author differs, inspect the result on the host before retrying.

After a push to a linked request, the status card opens automatically. On a teammate's completed `/pr` review choose **Merge status…**. If you created the request manually, review its URL with `/pr`. Use **View PR** or **View MR** to inspect the **entire** remote change. It can include work from before the loop.

- **View CODEOWNERS** opens the first matching ownership file at the exact target revision on GitHub or GitLab. Check it when choosing reviewers. Host ownership requirements still apply independently of local reviewer groups.
- **Refresh status** reads the host again. GitHub dismissal events show the reviewer and the reason when supplied. A dismissed approval cannot satisfy the latest revision rule. The card separates current, older and unverified approvals and lists individual GitHub checks that have not succeeded when available. GitHub merge queues are managed on GitHub. If the target uses one, open the PR to join the queue or track its progress. Pending checks refresh about every 20 seconds while the card is visible, for up to 30 automatic reads. A refresh failure disables merging. Check your CLI login and permissions and refresh again.
- **Review full PR** or **Review full MR** starts a fresh review of the whole published request. Use this when the loop approved only the last commit on a branch. Earlier commits outside the target, unavailable history, missing coverage records or a changed target revision block both merge actions on the loop card. After the full review, use **Merge status…** on that review. The loop preserves its original scope across restarts.
- **Review again** on a standalone review checks the current request. Use it after a new push or if the local commit omitted a reviewed file. A limited local approval also requires a separate review of the published request. Unseen or partially reviewed files, hidden lines and an interrupted challenger can leave review coverage incomplete. By default, resolve the reported gaps before merging or queuing. See [project preferences](#project-preferences) for partial coverage. If a file must stay private, finish the review and merge on the host.
- **Merge PR…** or **Merge MR…** becomes available once the checks and host rules allow it. Review the account, source, target, exact commits and method. **Cancel** is the default. A changed request or account during confirmation requires a refresh. A repository without reported CI displays *none reported*. Decide whether to add CI first.
- **Enable auto-merge…** is a separate decision when CI is pending and the provider permits it. The host may merge later without another prompt. Manage or cancel that request on the host. If the outcome is uncertain, check the host before trying again. Polyglot never retries a merge automatically.

#### After a merge

**View merged changes** opens the host diff. **Done** dismisses the follow-up options. Merging alone leaves the checkout untouched. A loop that published the request can also offer these separate confirmations.

- **Switch to default and update…** fetches the current default branch and fast-forwards your local copy. Save or stash changes first. The app updates the corresponding remote-tracking reference and refreshes Source Control.
- **Sync fork with upstream…** previews the upstream commit and the fork destination. It can fast-forward the fork’s default branch, then switch and update locally. Both defaults must have the same name. A local failure after the push can leave the fork updated. Check both copies before retrying.
- **Delete local feature branch…** requires the updated default branch to be checked out and the original feature tip to be in its history. After a squash or rebase merge the app keeps the branch and shows the command that deletes it. No remote branch is deleted.

If the branch, destination or request changed, refresh and inspect it. For a teammate’s review with no original publication checkout, use the host diff and manage your own clone separately.

Reopen the original conversation and project to continue after a restart. A loop waiting for your reply takes it only in its own project: after you switch to another project, your messages there are ordinary messages (or a new loop, with the loop on). Private snapshots live under the app's data directory. Finished loops remove them. Starting or resuming a loop cleans up interrupted stores older than seven days. Reports remain in the chat database. The app restores the previous model and Agent setting when the loop stops.

## Reviewing a pull request

*(from 0.18.54)* A teammate opened a pull request and wants your review. You don't need to pull it, stash your work or switch branches:

```
/pr list
/pr 142
/pr https://github.com/company/backend/pull/142
/pr 142 --depth deep
/pr 142 again
/pr gitlab
/pr !142
/pr !142 again
/pr reviews
```

The app fetches the pull request into a private copy, away from your project. You can go on editing your own files meanwhile. When the review ends, the copy is deleted.

**What you need:** the [GitHub CLI](https://cli.github.com) (`gh`), signed in with `gh auth login`. Pull requests from forks work, and so do merged and closed ones.

With a configured GitLab destination, `/pr` and `/pr 142` use GitLab automatically. In fork mode these commands use upstream. If upstream is unavailable, restore the remote or paste the full request URL.

For [GitLab merge requests](https://docs.gitlab.com/api/merge_requests/), install [glab](https://docs.gitlab.com/cli/api/) and sign in with `glab auth login` for the host. Use `/pr gitlab` to list open requests in the current project, `/pr !142` to open one, or paste an HTTPS merge-request URL after `/pr`. Nested groups work. The review includes recent discussion and the pipeline status. An outdated pipeline belongs to another commit. Unavailable means the app could not verify a result. Neither counts as passing. The app counts changed lines from the original files in a temporary copy before redacting them. Large reviews and uncertain sizes require confirmation. If you cancel at that prompt, the app discards the copy and leaves your conversation and review history unchanged. Use **Copy review** to share feedback on GitLab.

### What happens

1. **You are asked first**, once for each repository and provider. The pull request's code, description and discussion go to the two models, so check that your team allows it. A very large pull request (over 300 files or 20,000 changed lines) is asked about every time.
2. **The reviewer reads the changes** and the code around them. This is the loop's reviewer.
3. **The security check** looks for new secrets, then for security problems when the changes touch something it knows, such as sign-in or database queries.
4. **The app looks up every quote** in the real code. Evidence must match complete source lines. Removed lines can support a finding about a deletion. A rejection needs evidence from the current revision. Approximate matches, including changes to spaces inside literals, need human inspection.
5. **The second model tries to disprove each finding.** This is the loop's builder, in another role. It answers *confirmed*, *rejected* or *uncertain*. It never removes a finding: if it rejects a serious one, you see both sides at the top.
6. **You choose.** Tick what you want to raise, and use **Edit** to put it in your own words. **Copy review** checks the revision, previews the Markdown and checks the revision again after confirmation. A stale or unverifiable revision leaves the clipboard unchanged. GitHub checks refresh at completion, when reopening the review and on both sides of the preview. A change during preview requires fresh confirmation. An empty selection only produces a clean review if the app found no outstanding problems and coverage is complete. Names such as `@octocat` are changed slightly so that pasting notifies nobody.

To use other models, change the two in the [loop's setup](#setting-it-up).

### How deep

| | Quick | Standard (default) | Deep |
|---|---|---|---|
| Looks at | The changed lines | Also callers and tests | Also failures, concurrent use and design |
| Security review | No | When the changes touch a known area | Always |
| Second model | No | Medium findings and above | Every finding |

New secrets are looked for at every depth. Large GitHub and GitLab security reviews use the same batches as build loops. If a review is interrupted, choose **Review again**. The app repeats the local scan and reuses completed security batches only when the revision, reviewer, depth and review inputs still match. If a follow-up expands to cover the whole request, completed ranges stay credited and the reviewer receives the remaining files. A retry remembers smaller batch sizes even if the first request was interrupted before a verdict. Changing to Quick or Standard can skip a new model security pass. Previously verified findings on the same revision still appear in the review.

If saved findings are damaged, use **Review again** at Deep depth to run a fresh security review. A shallower retry cannot reduce the list of files that must be rechecked. For example, if Deep covered application code and a package manifest, a Standard security pass must recheck both, even when only the manifest would normally trigger it. A scan alone cannot clear the warning. If the saved file list is missing or damaged, the app rechecks all readable changes.

A pending secret scan or unverified security quote keeps the review incomplete. The report lists outstanding files and provisional findings. An unfinished pass cannot support approval. If a retry stops during the local scan, the report still counts saved findings as provisional while the app waits to recheck them.

### Reading the report

- **The suggestion** (*request changes*, *comment* or *no problems found*) follows fixed rules in the app. No model writes it, so text in the pull request can't talk it round. Only you can choose to submit an approval.
- **No suggestion** means the review isn't complete enough to say. The report gives the reason: a file that couldn't be shown or was only partly opened, a check that didn't finish, or GitHub's checks failing.
- **Coverage** says how many changed files were sent and how many were opened. A shortened file read counts as partial unless the reviewer received the full file or its complete diff elsewhere. Earlier saved reviews with uncertain coverage need rechecking. Coverage cannot tell you what a model paid attention to.
- **Look at these lines yourself** names new lines where the app hid text that looks like a secret but may be code. The models didn't see that text, so check it on GitHub.
- **Out of date** appears when the pull request has new commits, or was updated from its target branch. Use **Review again**.

### Reviewing it again

When the author has pushed changes, click **Review again** or type `/pr 142 again`. The new review builds on your last finished one:

- **What counts as fixed.** The app checks that the problem code was removed or that the reviewer’s exact quote includes changed code. The second model must agree on a quoted fix. It also checks removals of medium or higher severity, and all removals at Deep. Quick can confirm only removals.
- **Renames and formatting.** Moving code, changing comments, adjusting spacing or wrapping a call across lines won’t establish a fix. Spaces inside quoted strings can change their value. The app checks where comments start, even before the quote. A new safeguard must appear inside the quoted lines to count as evidence. Python backslash continuations count as wrapping, including inside ordinary strings. Spaces and raw string changes can still affect the value. If a quote ends halfway through a Python string, the app ignores the fragment and keeps the complete lines for later reviews. An older Python excerpt may start inside a string that continues for several lines. A `#` can hide a continuation backslash on one line and another `#` can hide the closing quote on the next. If the first statement is ambiguous, the app keeps the finding under *can’t tell* when the only evidence is that the excerpt disappeared. Comments on later statements do not trigger this rule. A fresh review can check the full source. The app remembers which parts of the original quote were code, so removing a comment above a moved statement won’t resolve the finding.
- **Skipped files.** A new or changed file the app can’t read might contain moved code. That blocks confirmation by removal. If the app can read a destination now but couldn’t read its earlier contents, it also can’t confirm that the quoted code is new. An empty earlier file is a valid comparison. An unchanged, unrelated private file won’t block a removal. A Git LFS pointer, including an older Hawser or Git Media pointer, only identifies a file. The app can’t use it to verify the file’s contents or prove a fix. Blank lines at the end of a pointer are allowed. A guide with a pointer example followed by explanatory text stays available for review. If you used a development build that indexed pointers with trailing blank lines, run a fresh review to rebuild the comparison data. Your saved drafts and selections are still available in the earlier review.
- **Older reviews and retries.** The app saves private fingerprints of code tokens and neighboring pairs locally. A retry still compares against the last verified revision. An older non-Python quote without saved comment context may have come entirely from a comment. The app keeps that finding unresolved if its only evidence is that the quote disappeared. Older fingerprints or rearrangements of existing code may also require manual review. A fresh full review can establish a new baseline.
- **Drafts after a move.** Your draft and selection follow the issue when the app verifies its new location. A possible match alone leaves them in place. A copy leaves your choices on the original.
- **Only what changed is read again.** Files that are the same as last time are skipped, if they were read then. Everything is read again when you choose a greater depth, or when nothing has changed.
- **Ambiguous answers get a retry.** If a review, follow-up or second opinion repeats a JSON field, the app asks for a corrected answer. This applies to nested fields too. The ambiguous reply cannot confirm a finding or mark it fixed.
- **Switching the second model clears its earlier verdicts.** Your draft and selection preferences stay with the finding. The new model checks eligible findings at your selected depth, and the report credits only the model that checked them.
- **Changes to a claim need a fresh check.** A different severity, category, description, impact, reproduction step or supporting quote clears the earlier second opinion. This includes a reviewer replacing a missing quote with evidence from the same file or a different file. The second model checks the updated finding when your review depth calls for it. Quick reviews leave it unchecked.
- **Secret alerts follow the value.** If a secret moves within a file or the file is renamed, the app can match it using a private fingerprint. This includes a file added in one push and renamed in the next. For that case the original path must disappear and the unchanged file must have a unique match. A copy gets its own alert. If two files already contained the same secret and you remove it from one, only that occurrence is marked fixed. The other alert stays open with its own draft and selection, even if its file was renamed. The app must be able to match that unchanged file uniquely. Replacing a secret creates a new alert, even at the same line. When an earlier review lacks a fingerprint or more than one alert could match, the app leaves the earlier decision separate for you to check.
- **A moved secret can leave an alert unresolved.** If a secret could have moved into a new or changed file the scanner couldn’t read, the earlier alert stays under *can’t tell*. This includes replacing a hardcoded value in an existing file with an environment lookup. An unchanged, unrelated private file won’t block a removal. If another copy was renamed while the scan was delayed, the app remembers the verified rename across saved reviews. If the scanner stops temporarily, the alert stays unresolved. When the app verifies an unchanged file was renamed, it updates the exact location in backticks in your draft, even if you save and resume before the scan succeeds. Comments preserve backticks in filenames so similar paths stay distinct. In older drafts, the app checks the location under the generated heading first. When it updates that line, it leaves historical references in your text alone. If you edited the heading and the older location could refer to a different file, the app leaves the draft unchanged. Check its location in the preview. If you uncheck an alert, it stays unchecked after a retry. You can select it again at any time. After a successful retry, the app can mark the removed copy fixed once it verifies the surviving credential and its file history.
- **Your choices are kept.** What you ticked, left out or reworded stays that way while the finding is open. This includes duplicate reports with different amounts of context around the same verified line. If the same review reopens a finding it had marked fixed, a unique match restores your choices. If a similar finding is already open or appears first, your draft and selection still go to the exact match when it arrives. When several findings share a title and starting line, the app prefers the one with the identical verified quote. If the evidence still ties, it leaves your choices separate and flags the new finding for review. If the ordinary and security reviews flag the same ambiguous claim with identical verified evidence, you see one checkbox and the higher severity. When you run **Review again**, a unique matching warning keeps its own draft and selection. The original findings keep their separate choices. **Review again** combines untouched duplicate warnings when their verified evidence matches, including after the reviewer finds the same code in a renamed file. Warnings you edited, selected or dismissed stay separate. A draft about current code follows a rename when the reviewer verifies its quoted lines at the new location. A match only on the base branch leaves that finding unresolved. Comments about removed code stay on the base side. **Ambiguous match, select manually** means the app can’t tell which earlier finding this belongs to. Even if the second model confirms the issue, you decide whether to tick it for copying or posting. Each finding keeps its own wording and selection. The second model checks the fresh claim when your review depth calls for it. A finding on a different line gets its own decision. Copied text says *still open*.

`/pr 142` without `again` starts afresh. `/pr reviews` lists the ten pull requests you reviewed last, with a button that opens the latest review of each. Earlier ones are in the conversation list. Deleting a conversation deletes its review.

### Posting a GitHub review

Select the findings you want to share, edit the wording and choose **Post review…**. Check the destination, signed-in account, commit, checks and full text. The preview marks inline comments with the file, line and side. **LEFT** means removed code and **RIGHT** means added code. Findings without an exact changed line go in the review body. Check any mentions you typed yourself.

**Comment** is the default. On another person's open, non-draft PR you can also choose **Approve** or, with findings selected, **Request changes**. Confirm the labeled action to send one [GitHub review](https://docs.github.com/en/rest/pulls/reviews). Cancel leaves GitHub untouched. This never merges the PR.

A changed revision requires **Review again**. If the account or checks change during preview, open a new preview. The app saves the GitHub receipt with the original review even if you switch chats during submission. If the review record is missing, it can recover the record while the original conversation still exists. It preserves newer edits and never recreates a deleted conversation. After a timeout, choose **Post review…** again to check for a published review from the same account on the same commit. The app looks for its original footer and saves the receipt if it finds it. Pending drafts and quoted markers do not confirm delivery. An uncertain delivery blocks another attempt from that saved review. Check GitHub before starting a fresh review.

### Review workspace

Open **Review workspace** on a completed review to inspect the report, evidence and findings together. You can change the selection or edit comments there. The initial review does not execute project code. The following actions are optional.

- **Code search** fetches the reviewed revision on first use. Search for a whole identifier, ignoring case. Long lines show an excerpt around the match. The local index lasts for the open workspace. A partial index means files were omitted or the index reached its size limit. A search with no matches then covers only the indexed text.
- **Container tests** requires Docker and a trusted, locally installed Linux image with `sh`, `tar` and any test dependencies. For example, enter `python:3.12-slim` and `python -m unittest discover` for a standard-library project. Review the command and image before confirming. The app sends filtered text files to a non-root container with no network or host mounts and a two-minute time limit. The container preserves original line endings and Git’s executable bit for regular text files. Results report omissions and flag files changed by redaction or encoding conversion. Check those warnings before relying on a result. Private files, environment templates, binaries and dependencies may be missing. Containers share a kernel with their host. Only run code whose risk you accept. Output stays local and does not count toward approval.
- **Fix these…** starts a separate, normal build and review loop. It requires your own open request and a clean checkout of the reviewed source branch at that exact commit. Open the repository root. The app checks the branch, commit and remote on resume, during automatic context collection, before model requests and around tool calls by either model. A checkout change during a read stops the loop and discards the result. Inline Apply and Run actions check again after you confirm. Restore the original checkout to continue or start a fresh review. After approval you can commit locally. To push from the chat, the app must verify the original open request, author, target branch, merge base, source branch and reviewed commit. If the request changed or an older loop lacks its link, start a fresh review before pushing. The app never switches branches for this action. GitLab forks are excluded. Review the selected text and trust the checkout before starting. This loop can edit files and run commands under your usual permissions.

The review is kept with its conversation, with your ticks and edits. Reopen it any time.

## Plans

For complex asks, the AI can emit a **plan** — a checklist of steps the
chat panel will execute in order. The plan appears in a dedicated **Plan**
sidebar panel with:

- Step name + description
- Current step status and available actions
- Per-step output

The plan can arrive in the first reply, after the AI reads files, or
after you click **Continue**. In each case the AI pauses for you to
review the plan. Other tools requested alongside the plan do not run.
Each plan needs at least one step with a title. If the AI returns an
empty or malformed plan, ask it to generate a corrected plan.

Use **Approve** or **Skip** on pending steps while reviewing a draft.
Completed and skipped steps stay locked when you resume. For example,
if you skip publishing and keep writing release notes, the executor
asks the model to write the notes and explicitly excludes publishing.
It repeats the exclusion after tool calls and on **Resume**. Skipping
a step leaves the existing tool approval settings in place. If you skip
every step, the panel shows **All steps skipped** and closes the plan
without calling the model or running tools.

If the AI proposes another plan during execution, the current step
pauses before any tool in that batch runs. The step card shows the
reason. **Retry** on that card and **Resume** in the header both
retry the original step. To change the plan, request a revision in
chat and review the new steps before executing them.

If you send a correction or an attachment while the AI is still
drafting or saving a plan, the draft cannot be executed. Your message
returns to the composer. Check the selected model and send the message
to request a new plan. A simple status question such as “Any updates?”
leaves the draft available.

If a step needs a decision, the Plan panel pauses and shows the question
on the step card. For example, if you skipped creating a database, the
next step might ask which existing database to use. Click **Answer…**
and enter your reply to continue that step. Canceling or leaving the
answer blank keeps the plan paused. Sending a new instruction in chat
can invalidate the plan. Use chat when you want to change the task.

The waiting step does not count as complete. Later steps wait, and
tool calls proposed alongside the question are discarded. Your answer
stays in the current plan's in-memory context and is sent to the selected
model. It does not approve tools or restore skipped steps.

If execution stops before the model finishes replying to your answer,
the panel can show **Answer…** again. Check the question and submit
your choice again. Once the model has replied, **Resume** keeps the
answers for that step even if a large tool result forces the app to
shorten the conversation. If the model asks a second question, answer
only that question. The first choice still applies. Answers are not
saved as part of a plan checkpoint for a later session.

The app asks the model to mark required questions with
`STATUS: needs_input`. A request for permission or a required choice
still pauses the step if the reply also says `STATUS: completed`.
For permission beyond the usual approval card, the model can include a
standalone line such as
`DECISION: {"permission_required":true,"question":"May I use staging?"}`.
The app pauses for that question even when the reply also claims success.
The label can use mixed case or Markdown emphasis, such as `**Decision:**`.
A standalone label can also follow a Markdown bullet, heading or ordered
list marker such as `1. **Decision:**` or `2) Decision:`. The JSON object
belongs on that same line. Block quotes and triple-backtick examples
do not control execution. An unreadable
decision, a duplicate JSON key or a question paired with a false permission
flag also pauses execution.
A false flag cannot grant permission or override another blocker.
Ordinary tool approval cards still apply.

Plan mode, Agent mode and the review loop check for outstanding decisions
before dispatching tools. Both “Approval is required before I can proceed”
and “I need you to approve this before I can continue” pause a plan.
A technical statement such as “I need input validation here” can proceed.
The app drops tool calls from that reply. After your answer it assesses
the next reply separately. An optional offer to summarize
finished work can proceed without an answer. A report about passing
search tests cannot resolve a blocker about billing tests.

The app tracks three decisions separately.

- **Delivery** records whether a complete reply arrived for your answer. A broken stream can be retried without accepting its partial tool calls or status.
- **Completion** determines whether the current step can advance or needs another decision.
- **Verification** uses results from tools the app ran in this step. A model's claim or a pasted transcript cannot satisfy a required check.

### Required checks in a plan

A step can declare one project-root command in `verification`. The Plan
card shows the command and matching rule before you approve it. The
model must request the command through the normal tool approval process.
A declared check adds to the step's requirements. A step titled “Run
pytest” with a required check of `ruff check .` needs both checks to pass.

- **Required check** uses `verification_mode: exact`. The command must match
  exactly. Older plans keep this rule. A new draft uses it when you
  name a recognized runner in the request, when the model specifies an
  exact check, or when the app cannot establish an equivalent command.
- **Equivalent test check** uses `verification_mode: equivalent`. A new
  AI draft can accept a [supported alternative](#framework-verification)
  for a local project-root test. For example, `pytest -q` can be satisfied
  by `pytest`, `pytest -q -x` or `python -m pytest -q`. The working
  directory and targets must match. Changing package managers, adding
  environment overrides, running in a subfolder or switching to a
  container does not satisfy the declared local check. A test that ran
  and failed still needs a successful rerun of its original command.
- The app recognizes the active Python interpreter by absolute path.
  With a project open, the local `.venv/bin/pytest` and
  `.venv/bin/python -m pytest` launchers can also provide equivalent
  evidence when the environment and executable are present. Recognition
  does not give a program permission to run.

For an unsupported command or prose in the verification field, the app
can ask the model once for a corrected draft within the remaining tool
budget. That reply can propose a plan only. It cannot execute work or
apply code. If correction fails, request another draft. Put manual checks
such as visual inspection in the description. A description alone does
not provide evidence of a successful command.

Supported session commands include `tox`, `tox -e py312`, `nox` and
`nox -s tests`. A single named session must use a Python version label
such as `py312` or a recognized test label such as `tests`, `unit`,
`integration` or `pytest`. The app won't infer full-suite coverage from
a session command.
For a local HTTP health check use a command such as
`curl -fsS http://127.0.0.1:8000/health`. The app recognizes simple
requests to localhost or 127.0.0.1 with an HTTP failure flag and a
health, healthz, ready or readyz endpoint, optionally under `/api`.
A successful command confirms that probe only. It provides no regression
test coverage.

Before a step can advance, the app checks three things.

- **Execution** requires a successful tool result. Neither a completion marker nor an answer to a question counts as a test run.
- **Coverage** compares the requested runner, working directory, component, targets and meaningful arguments with the proposed retry or actual run. The examples below show how to specify scope.
- **Freshness** compares project files when a check starts and when the step finishes. A source edit by a script or during a pause requires a rerun. In Git projects the app ignores untracked Python bytecode under `__pycache__` so a first test run can count. Tracked bytecode and source edits still count as changes. Ignored files, external services and databases can require separate checks.

**Generated test reports**

Plan mode compares files immediately before and after each successful
test. In a Git project, untracked root-level `report.txt`, `junit.xml`,
`coverage.xml`, `.coverage` and `lcov.info` can change during that run
without requiring a retry. For other reports, review the **Generated
reports** list on the step. The optional `verification_outputs` field
accepts up to ten literal .txt, .xml or .lcov paths at the project root
or directly in `reports/` or `test-results/`. Declare only generated outputs.
Outside Git, an existing report needs an explicit declaration.

Tracked reports, files listed as planned edits, source changes and
deleted files still invalidate verification. The step lists up to five
changed paths when a check changes its inputs. A later edit, including a
report changed by a separate command, requires fresh evidence. These
exceptions apply to Plan tests only. The review loop still checks the
whole reviewed snapshot.

**When a response pauses work**

Agent, Plan and review calls distinguish displayed messages and README
examples from requests for a decision. A message such as “It now shows
‘Please provide your email’ when empty” can accompany a completed step.
An outstanding permission decision, a blocked status or a direct request
for confirmation still pauses tool dispatch, even alongside a completion
marker. Answering a question does not approve a tool.

| Step instruction | What counts |
|---|---|
| Run tests | A recognized successful test run, including one in a project subfolder. |
| Run the full test suite | A recognized unfiltered invocation such as `pytest -q --tb=short`, `pytest --disable-warnings`, `python manage.py test` or `npm test`. A single test file, a Django label or a pytest selector cannot count as the full suite. |
| Run the full suite | The same unfiltered execution requirement applies even when the instruction omits the word “test”. |
| Run the full test suite with pytest | An unfiltered pytest run. Passing `npm test` cannot satisfy a request for pytest. |
| Run the full suite with python manage.py test and npm test | Both Django and npm must pass on the current files. Repeating one runner cannot satisfy the other. |
| Run the full suite with pytest in backend and npm test in frontend. | Pytest must pass in `backend` and npm must pass in `frontend`. Running both in the same folder or service leaves one requirement open. |
| Run pytest in backend/ | A pytest run in the `backend/` directory or a matching Compose service. A project-root run alone does not demonstrate this directory-specific request. |
| Run backend tests | A test run identified with the backend, such as a run in `backend/` or the Compose service `backend`. Frontend tests alone do not count. |
| Run pytest tests/billing | The requested target, a parent directory or a full pytest run from the project root. Running pytest from `search/` does not cover it. A matching container retry can count. |
| Run pytest -k billing | The same selector and value. A display option such as `-q` can change. |

**Supported test instructions**

Start a title or description with `Run`, `Rerun` or `Execute`. Use `tests`
for a general check or `the full suite` for an unfiltered run. Specify
the runner directly or after `with`, `using` or `via`. Supported names
include `pytest`, `python -m unittest`, `python manage.py test`,
`phpunit`, `php artisan test`, `vendor/bin/pest`, `jest`, `vitest`, `node --test`,
`npm test`, `pnpm test`, `mvn test`, `./gradlew test`, `dotnet test`,
`go test ./...`, `cargo test`, `make test` and `rspec`.

Join required runners with commas, `and`, `then` or `and then`. For example,
“Run mvn test then run npm test, then summarize” requires both suites to
pass. Summarizing adds no check. Commas in Maven selections such as
`-pl api,web` and words inside quoted selectors such as
`pytest -k "auth and jest"` stay part of the command.
An intervening action such as “fix failures” or “report results” leaves
later requirements in place. For example, “Run tests with pytest, fix
failures, and run npm test” requires both suites to pass on the final
files. If a fix changes the project, rerun any checks from before that fix.

Put a shared directory before `with`, as in “Run tests in api/ with pytest
and npm test”. A directory after an individual runner applies to that
runner alone. The same rule applies to a component named with `for`.
A step such as “Run tests in backend then run npm test in frontend”
needs a successful backend test and a separate frontend npm result.
If the builder retries only the frontend check in a container, it can
say which runner it is retrying. The backend requirement stays open
until it has its own passing evidence.
A period attached to the last runner ends the sentence. A separate
`.` argument still means the current directory.

A live retry can supply the missing result while the files remain unchanged.
Reopening a saved plan requires fresh passes for the unfinished step.
An unknown runner anywhere in a named list such as “Run tests with pytest
and mysteryrunner” pauses the step, even without the word “full”.
Use separate steps for conditional choices or complex arguments. Free-form
prose outside these patterns may not create a test requirement.

### Framework verification

Plan steps and review loops recognize tests from the executed command.
A repository can use several frameworks in one step. For example, “Run
the full suite with go test ./... in api and npm test in frontend”
requires both checks in their respective directories. No framework
setting or repository-wide language choice is needed.

| Framework | Example check | A full run that can satisfy it | What leaves the original check outstanding |
|---|---|---|---|
| Python | `python -m unittest` | `python -m unittest discover` | A single test module |
| Python | `python manage.py test` | `python manage.py test --noinput` | A single Django app |
| Node.js | `npm test` | `npm t`, `npm run test` or `npm run-script test` | Switching to pnpm or selecting one file |
| Node.js | `jest` or `vitest` | `jest --ci` or `vitest run`, respectively | Filtering by test name |
| Node.js | `node --test` | `node --test --test-reporter=spec` or `--test-reporter=tap` | A name filter or a report with only skipped tests |
| PHP | `php artisan test` | `php artisan test --parallel` | `--filter` or an unreadable Artisan summary |
| PHP | `vendor/bin/phpunit` | `vendor/bin/phpunit --no-coverage` | Switching to Pest or listing tests |
| Java | `mvn test` | `mvn -B test`, `mvn -q test` or `mvn clean test` | `-Dtest=Users`, `-pl api` or `-DskipTests` |
| Java | `./gradlew test` | `./gradlew --no-daemon test` or `./gradlew clean test` | `--tests com.acme.Users`, `:app:test`, a different launcher or a dry run |
| Go | `go test ./...` | `go test -v ./...`, `go test -json ./...` or `go test -race -count=1 ./...` | One package, `-run`, `-short`, compilation only or listing tests |
| .NET | `dotnet test` | `dotnet test --verbosity minimal` or `dotnet test -c Release --no-restore` | `--filter`, `--no-build`, a specific project or listing tests |

These examples apply to equivalent checks and inferred full-suite
requests. An exact check keeps the specified command. A blocked or
missing runner can be retried only with evidence covering the requested
tests and location. A nonzero exit or recognized failure summary stays
outstanding until that command passes. Output that explicitly reports
no executed tests cannot verify the suite.

**Requested options still matter.** Read the table from left to right.
For example, `go test -race ./...` can cover a plain Go suite. When the
step requests race detection, a plain run leaves that requirement open.
The same applies to Go coverage and repetition counts, Java clean and
offline builds, and .NET configuration and restore choices. A Release
request accepts `dotnet test --configuration Release` or
`dotnet test -c Release` in equivalent mode. A Debug run cannot satisfy it.
These rules also apply when retrying in a container.

You can write “Run the full suite with mvn clean test” or “Run the full
suite with ./gradlew --offline test”. For selected projects, write
“Run mvn test -pl api,web and npm test”. The first command must cover
both named Maven modules, and the Node.js suite must also pass. A step
such as “Run ./gradlew :app:test” requires the named Gradle project.

**Named npm scripts** keep their exact spelling and case. For example,
`npm run-script test:e2e` can satisfy “Run npm run test:e2e”. A plain
`npm test` cannot replace that script, and the script alone cannot verify
the full npm suite. Automatic retries use the same matching rules.
Recognizing a script as a check does not grant permission to run it.

**Filtered npm tests** use the same aliases. For instance, `npm t -- auth`
and `npm run-script test -- auth` can both cover “Run npm test -- auth”.
Changing `auth` to `billing`, dropping `--` or adding another selector
changes the request. A filtered run cannot verify the full suite.
Exact commands and retries of a failed test still need the original command.

**Optional npm scripts** can exit successfully when the script is missing.
With `npm test --if-present` or `npm run test:e2e --if-present`, the app
requires a recognizable summary showing tests passed. An empty log or
an npm notice alone leaves verification incomplete in plans, reviews
and **Verify commit**, including when npm uses `--silent`. Ordinary quiet
test runs still count. An option after `--` goes to the script, so
`npm test -- --if-present` does not make the npm script optional.

For a required check, use `npm test --if-present=false` or
`npm run build --if-present=false` to make npm report a missing script.
The distinction matters because `--if-present=0` on the command line
can still skip the script, even though `if-present=0` in an `.npmrc`
file disables skipping.

The app checks command-line options first, then `npm_config_if_present`
in the command environment, followed by the project, user and global npm
settings. In these settings, use lowercase `false` to require the script.
Values such as `off`, `no` and `False` can enable skipping. Text after
`--` goes to the script, even when it looks like an environment assignment.
The same rules apply to `--if-pres` and settings selected with
`--userconfig` or `--globalconfig`. Keep custom files in the project so
the app can read the relevant settings. To require a script, use a plain
`if-present=false` line. npm 10.9.8 can still skip it with
`if-present="false" # note`, a bare `if-present` followed by a comment,
or a list entry such as `if-present[]=false`. Use `0` or `false` instead of
`0_0` if you want to disable skipping.

If your project’s `.npmrc` points to another file with `userconfig` or
`globalconfig`, npm resolves relative paths from the folder where you run
the command. Keep those files inside the project. The app reads the settings
before starting the command, including in **Verify commit**.

Plan titles and retries recognize `npm rum` and `npm urn` as aliases of
`npm run`. A step asking for `npm rum test:unit` requires that script to run.
If the AI says “I'll run npm run 'test:e2e'” and tries to run `test:unit`,
automatic recovery pauses before running the wrong script.

**npm workspaces.** Running `npm test` inside a workspace member uses
the workspace root's `.npmrc`. Running `npm --prefix web test` explicitly
selects the settings in `web`. With `--no-workspaces` or `--workspaces=false`,
npm uses the member package's settings. When the app cannot resolve the package,
it requires evidence that the script ran. For containers it uses the
settings available on the host.

A run limited to one workspace, such as `npm test -w web`, can verify
that workspace. A full-suite step stays open. This applies even when
the selector comes from `workspace=web` in an npm settings file or from
`npm_config_workspace`. If your settings use `workspace=${TARGET}`, the app
uses the value of `TARGET` at launch. A plan asking for `npm test` can
complete with that workspace selected. A plan asking for the full suite
still needs a full run. If the run failed in one workspace, switching to
another and passing there leaves the original failure open, even after resume.

A single npm selector can cover several packages. For example, `npm -w apps test`
can run both `apps/api` and `apps/ui`. Polyglot checks shell lookup in each
selected package. If one package's local shell may have skipped its script,
a passing test count from another package leaves the combined run incomplete.

**pnpm and Bun** can skip a missing script when you place `--if-present`
before its name. Adding `--silent` still requires proof that the script
ran. If **Verify commit** reports an incomplete build, rerun it with
`pnpm run build` or `bun run build`. Options after `run <script>` go to
the script, so moving a switch there changes the command. Polyglot reads
these switches from the command line only.

In a plan, `pnpm run --if-present "test:unit"` still requires `test:unit`.
Automatic recovery pauses if the proposed command runs a different script
or switches packages. You can name a single package or folder with
`pnpm --filter web test`, `pnpm -C web test` or `bun --cwd web test`.
These commands verify that selection only. If pnpm finds no matching
projects or prints no evidence, check the package name and rerun without
`--silent`. A filtered test needs a test summary and a build needs a
matching launch message. For pnpm 11, Polyglot matches the printed command
to the selected package's script and arguments. If the package name is
ambiguous, use its full scoped name or a relative filter such as
`pnpm --filter ./apps/ui run build`.

Put pnpm filters and directory options before the script name. Use
`pnpm --filter web run test` to test the web package. With
`pnpm test --filter web`, the package that runs depends on the pnpm version.
Polyglot requires a test summary for that shorthand and keeps it separate
from `pnpm run test --filter web`, which forwards the filter to the script.

**Bun commands.** Use `bun test` or `bun build` for Bun's built-in tools.
Use `bun run test` or `bun run build` for your project's scripts. Passing
one cannot clear a pending check for the other. In Bun 1.5.0 the equals sign
matters when specifying a working directory.

| Command | What runs in `web` |
|---|---|
| `bun --cwd=web test` | Bun's built-in test runner |
| `bun --cwd web test` or `bun --cwd web run test` | The package's test script |

The same distinction applies to `build`. Bun can run a system
executable when a script is missing. If Polyglot cannot confirm a local
test script in `package.json`, or you run it in a container, make sure
the runner prints a test summary. An optional test always needs a summary.
Bun's final total includes skipped tests and todos. Only passing tests
count toward a pass, and a run containing only skips or todos stays incomplete.

**Quiet npm runs.** `npm -s test`, `npm --silent test`, `npm -q test` and
`npm --loglevel silent test` are the same check as `npm test`.

**A package folder.** `npm --prefix web test` and `npm test` run from
`web` are the same run, so a step that says "Run npm test in web" accepts
either. The same applies to a generated package check. An exact command
you specified still has to run as written. A package run cannot verify
the whole project's test suite. If npm could not start, a run inside
a container named `web` cannot clear the local prefix check.

**A custom script shell.** If `script-shell` in `.npmrc` or the
environment is not a normal shell (sh, bash, zsh, cmd, PowerShell), npm
can report success without running your script. Tests then need a real
test summary, and a build or lint stays incomplete until you remove the
setting and rerun. This also applies if a local program shadows a standard
shell or Polyglot cannot read the settings that select it. With `--prefix`
or workspaces, check the selected package's `node_modules/.bin` as well
as the project root. On Linux, npm 10 also looks up `sh` when
`script-shell` is blank or absent. If the shell is uncertain for one
workspace, a passing test count from another workspace cannot verify
the combined run. After fixing the shell or settings, rerun the original
command in the same folder.

**Workspace folders.** `npm -w apps test` (also `apps/` or `./apps`) runs
every package under `apps`. If one of them may not have run, the check is
incomplete; rerun each package by name.

**pnpm across packages.** `pnpm test -r` and `pnpm run test -r` are
different commands: the first runs the workspace's tests, the second
passes `-r` to the root script. A step that names one needs that one. The
same goes for `--recursive`, `-w` and `--workspace-root`.

**Commands written with a folder.** A step such as "Run docker compose
exec api .venv/bin/pytest" or "Run ./vendor/bin/phpunit" needs that
command to run, exactly as the bare name does.

**Wrapped commands.** "Run uv run pytest", "Run poetry run pytest" and
"Run docker compose exec frontend npx playwright test" each need that
command to run and pass. For Playwright it must be the same command in
the same place.

**pnpm with options.** `pnpm test --coverage` and
`pnpm run test --coverage` are treated as different commands, and so are
`pnpm test -- file` and `pnpm run test -- file`, because pnpm handles the
arguments differently. Without options the two spellings are the same.

**Retrying with Playwright.** If the assistant says it will run
`docker compose exec frontend npx playwright test`, only that command is
allowed through. A different command, different arguments, or the same
command in another service or on your machine pauses the plan.

**Playwright and smoke scripts as tests.** A passing Playwright run, or a
smoke script that prints its `PASS` lines, completes a step that just
says "Run tests". It does not complete "Run the full test suite" or a
step that names another tool such as pytest.

**A step that names a Playwright or smoke command.** "Run npx playwright
test" is met only by that command, with the same arguments, the same
environment settings (`env BASE_URL=...`) and the same options
(`npx --no-install`), run from the project folder, and only when its
output shows the result. A run in another folder, against another URL,
or one that prints nothing does not count.

You can add where it runs, with or without backticks: "Run
`npx playwright test` in the frontend container" is met by
`docker compose exec frontend npx playwright test`, also with `-T` or as
`docker compose run --rm frontend ...`. A launch that sets its own
environment (`-e BASE_URL=...`) is a different command and does not
count unless the step names it.

**Which Compose project.** For every test tool, a step or retry that
names a place ("in the frontend container") is not met by a launch that
picks another project: `-p other`, `--project-directory`, another Docker
host or context, an environment file, or a Compose file outside the
project folder. A Compose file inside the project (`-f ci.yml`) is fine
when it really is in the project (not a link to somewhere else), can be
read, and runs the same Compose project as a plain `docker compose`
there. Compose names a project after the `name` in the file, or else
after the file's folder, so `-f compose/tests.yml` is a project called
`compose`, and an unnamed `ci.yml` beside a default file that declares
`name: shop` is not `shop`. Give such a file the same `name`, or name
the full command in the step. A retry keeps the
Compose file the failed command used, and never moves into another
project on its own. To use a different stack on purpose, name the full
command in the step.
After updating, a saved plan may ask for container tests to be run once
more.

**Retrying a browser or smoke command.** If the assistant cannot start
`npx playwright test --project=chromium` locally, it can retry that
command in the frontend container. Switching to `--project=firefox`
pauses the plan. If the original command already specified
`docker compose exec frontend`, the retry must keep that launch.
Switching to the backend service, the host, Podman or a fresh
`compose run` container pauses the plan before execution. Adding
`-T` to the same `exec` command is fine.

**Resuming a blocked browser or smoke check.** If a Playwright or smoke
command could not start on the host, a saved plan or review loop remembers
which command is still needed. A matching run in a local service can clear
that check when its output confirms success. For example, a step asking
for browser tests in the frontend container can recover from a missing
host runner using `docker compose exec frontend npx playwright test`.
Keep the same browser, script arguments and environment settings.
An empty success message is insufficient. If a test actually failed, rerun
the original command. A step that requires a particular launch still
requires that launch.

Older saves can recover a host command automatically when the full command
and project folder match the saved fingerprint. If the command was
shortened or redacted, rerun the original check.

**After a real failure.** Rerun the original Playwright or smoke command
and make sure its output confirms the result. A Playwright summary such
as `3 passed` or a smoke script's `PASS functional` line provides that
evidence. A retry that exits successfully and prints only `ok` stays
incomplete, even if pytest passes afterward. This rule also applies after
reopening a plan or review loop. A custom script with no prior failure can
still exit successfully without earning functional verification credit.

**Reporting a failed smoke check.** Print a separate line such as
`FAIL persistence` when an assertion fails. The app recognizes `FAIL`
and `FAILED` followed by `runtime`, `functional`, `browser` or
`persistence`. A script that prints `PASS functional` and then
`FAIL persistence` fails the check even if it exits with code zero.
This also works when the line is outside the displayed output. A retry
that prints only `PASS functional` leaves persistence open, even after
reopening the plan. Run the same check again and have the script print
`PASS persistence` once the persistence assertion succeeds. If several
assertions failed, one successful run must confirm them all.
This rule also applies when a Compose repair lets the app identify
the test script for the first time. A passing count alone cannot clear
an earlier `FAIL browser` or `FAIL persistence`.

**Automatic retries after reopening a plan.** If a saved Playwright
check used the frontend service, saying “I'll retry the tests” keeps
that service. The app compares the step, the saved check, the assistant's
message and the command it proposes. A backend command pauses before it
runs. So does a frontend command if the assistant says it will use the
backend. If a batch contains a conflicting retry, no command in the
batch runs. This applies even when the assistant says “I'll run it
again” or sends only the tool call. Ordinary tool approvals still apply
to matching retries.

If the assistant says “I'll run pytest again in the frontend container”,
the app checks the entire batch against that announcement. A backend
build or an extra npm command pauses the batch before approval. To
select a file or directory literally named `again`, quote the argument
or write the path as `./again`.

If a Compose file now selects a different project, the retry pauses
even when the file path and command look identical. Check the project
name and restore the intended stack before resuming. The app checks
again after tool approval. Older saved checks without a project
fingerprint acquire one when the same command runs again.
If the app cannot determine the original project name, it cannot
verify that a retry targets the same stack. For example, a name like
`name: ${STACK:-blue}` depends on the environment. Start a fresh
verification with the intended project pinned, such as
`docker compose -p blue exec frontend pytest` for the blue stack.

**A targeted failure during a full-suite step.** Suppose the plan
requires `pytest` and `pytest tests/test_login.py` fails. The builder
can rerun the file first or start with the full suite. Both must pass
on the current files before the step completes. The builder can still
inspect files and run separate diagnostics while fixing the failure.

**One runner in two services.** A step can ask for pytest in the
frontend in its title and pytest in the backend in its description.
The builder can run either service first. Passing one leaves the other
open. The same applies when the second command is in the verification
field.

**Retrying somewhere else.** "in", "inside", "within" and "from" all name
the folder, whether or not the assistant also names the command. Folder
names such as `2fa` count; times such as "in 5 minutes" do not. If the assistant says "I'll retry in
frontend", every command it then proposes has to run in `frontend`.
Otherwise the plan pauses.

**Containers in a plan.** Any wording that names the service is kept:
"in the frontend container", "in Docker Compose service frontend",
"in the service named frontend". "Run npm test inside the frontend
container" requires that service. A local folder called `frontend` cannot satisfy
this instruction or a promised container retry. The same applies when the
assistant says “I'll use the frontend container” before naming a command.
If a plan says `Run docker compose exec -T frontend npm test`, the step
needs a successful run in that Compose project and service, even when
there is no separate verification field. When the assistant proposes
several retries together, each call must match its announced command and
location. If any call conflicts, the whole batch pauses before execution.
Use “Run npm test in frontend” if either the local folder or the service
is acceptable.

npm's help options (`--usage`, `-?`, `-H`, `-h`, `--help`) show usage
without running the script, so they never count as a check. If npm prints
help because of `usage=true` in settings, retry with `npm test --no-usage`.

For optional build, lint, check and type-check scripts, the app looks
for npm's launch message naming the requested script and its command.
A `prebuild` message alone cannot verify `build`. If `--silent` hides the
launch message, rerun without `--silent`. That rerun settles the earlier
incomplete attempt when it runs the same script with the same arguments
in the same folder. A script that actually failed still needs its
original command to pass. This remains true after reopening a plan or
review, even when the failure has scrolled out of the 32-attempt history.

**Quoted arguments in a step** are kept exactly. In
“Run npm test -- --grep "sign in form" in frontend”, the folder is
`frontend`, and `"auth."` is not the same selector as `auth`. Escaped
quotes and spaces (`\"`, `\ `) and quoted folder names such as
`in "front end"` are read the way a shell reads them.

**Naming the retry.** When the AI cannot run a check and proposes another
way, any command it names must be the one its tool call runs, in the place
it says. For “Run tests in backend then run npm test in frontend”, it may
say it will run pytest in the backend container when that is the call.
If it names the command without a place (“I'll run npm test”), the place
from your step is assumed, and the call still has to run there.
If you asked only to “Run tests”, the AI can say “I'll run npm test”
and run it in `frontend/`. An explicit folder in either the request or
the retry still has to match the tool call. If the AI names a selector
such as `jest billing` or a package such as `npm --prefix web test`, it
must keep that selection when it retries.

**Version and discovery commands** cannot verify the project. For example,
`npm test -v` prints npm's version, `npm test --versions` lists versions
and `vitest list` lists tests. Verbose runs such as `pytest -v` and
`go test -v ./...` remain eligible. In `npm test -- -v`, the script
receives the flag.

**Verify commit** records a successful dry run, a command that disables
tests, or a Go zero-count run as incomplete. For example, `mvn test
-DskipTests`, `gradle test --dry-run` and `go test -count=0 ./...` cannot
verify a commit even if the process exits successfully. Setup commands
such as `python3 setup.py --init` can succeed. In `npm run build -- --version`,
the build script receives the version argument. Forwarding `--help` or
`--dry-run` still leaves the check incomplete. The temporary copy excludes
`.git`, so commands that need Git metadata, such as
`git submodule update --init`, can still fail there.

The app tracks **what ran** separately from **how it ended**. A passing
`./gradlew test --tests com.acme.Users` verifies that selection. A step
asking for the full suite still needs `./gradlew test`. If the selected
tests failed first, rerun that same selection after fixing them. A later
full run alone leaves the failed check open. The same rule applies to
`./mvnw test -Dtest=AdminTest`. The app preserves the case of Java options
and test names when reading plan steps.

Maven's `Tests are skipped` and Gradle's `SKIPPED` or `NO-SOURCE` leave a
check incomplete unless another module reports tests that ran successfully.
Go output can mix packages reporting coverage with packages containing no
test files. The packages that ran still count. A failure in Go JSON events
or a .NET test summary, including a multiline summary, overrides a successful
wrapper exit.

The report reads runner summaries before long logs are shortened.
It uses reported test counts where available. A Go package marked
`ok` does not establish a count of individual tests. A multi-module
build may repeat totals, so the report avoids adding those figures
together. A quiet zero exit can count as a command success without
proving a particular test count or an end-to-end workflow.

The app relies on the runner's output. For example, a Node.js test
launcher may report one passing test file even when the file contains
only skipped cases. For a skip-sensitive check, use a test script that
prints individual results and the final pass and skip counts. Both TAP
and the spec reporter support this check. An all-skipped summary leaves
verification incomplete, and failed or cancelled tests fail the check.

These rules classify evidence. Tool approval settings still determine
whether a command can run. The app does not install runtimes or infer
what a custom package script actually executes.

**Container locations**

Plan completion, automatic retries and review checks for missing runners
use the same location rules. The host folder tells the app where Compose
was launched. The service and any explicit working directory tell it
where the tests ran.

| Request | Execution | Result |
|---|---|---|
| Run pytest tests/billing in backend | `docker compose exec backend pytest` or `docker compose exec backend pytest tests` | A passing broader run in the matching service covers the requested path. |
| Run pytest tests/billing in backend | `docker compose exec backend pytest tests/search` | The sibling path leaves billing unverified. |
| Run pytest in backend | `docker compose exec frontend pytest` launched from `backend/` | The frontend service cannot satisfy the backend request. |
| Run the full backend test suite with pytest | `docker compose exec -w /app/backend backend pytest` | Counts when it passes. The service and working directory both match. |
| Run the full backend test suite with pytest | `docker compose exec -w /app/search backend pytest` | The conflicting working directory leaves the backend check outstanding. |

The broader retry rule applies when the requested directory identifies
the service. If pytest cannot start in `backend/`, a successful run in
the `backend` service can cover several paths beneath that directory.
This also works when resuming a saved plan. A conflicting `-w`, a narrower
selection, an exact **Required check**, or a real test failure still
requires a matching rerun.

**Compose project identity**

If a host check could not start because the runner was missing or blocked,
the app keeps that check open until a matching run succeeds in the same
project. This applies to automatic retries, resumed plans and saved review
loops, even when the step simply says **Run pytest**. A passing
`docker compose -p unrelated exec frontend pytest` cannot clear the
host check. A local `-f ci.yml` can qualify when its project name matches.
If you explicitly requested a particular stack, retry that same launch.
A new step with no location or pending check can still use any project.

The app fingerprints Compose selectors explicitly supplied in the command,
including project name, configuration files, path separator, profiles,
environment file settings, Docker host and context. Assignment order does
not matter when the final values agree. A later assignment replaces an
earlier one. The parser also tracks explicit unsets and environment resets.
Unrelated variables such as `CI` do not change this project fingerprint.
Coverage records store the fingerprint without the raw selector values.

The same rules apply when the assistant describes a failed command or
announces a retry. In `env COMPOSE_PROJECT_NAME=shop env CI=1 docker compose exec frontend pytest`,
the second `env` adds `CI=1` and keeps the `shop` project. A retry that
drops the project selection pauses before execution.

For example, in `env COMPOSE_FILE=old.yml env COMPOSE_FILE=ci.yml docker compose exec frontend pytest`,
only `ci.yml` selects the project. Using `env -u COMPOSE_FILE` instead of
the second assignment removes that selector alone. Using `env -i` clears
all earlier environment settings. The app uses the resulting selection
for service discovery, retry decisions and verification.

**How the app selects Compose files**

Command-line `-f` or `--file` options take priority over `COMPOSE_FILE`.
For example, `COMPOSE_FILE=local.yml docker compose -f ci.yml run --rm backend pytest`
uses only `ci.yml` to check the project and the backend service. Without
a file option, the app accepts a single relative path in `COMPOSE_FILE`.
A missing or unreadable selection leaves the check unverified.

With neither selector, the app searches from the command's working folder
up to the project root. In the nearest folder with a default file it uses
the first available file in this order — `compose.yaml`, `compose.yml`,
`docker-compose.yml`, `docker-compose.yaml`. Only the first applicable
override is considered. Keeping an older default file alongside the
preferred one no longer pauses an otherwise valid retry.

The app checks the selected service's entrypoint before crediting a
`compose run` check. When a default override exists, supply the test
command explicitly. If that override modifies the service, or several
`-f` files require merging service definitions, the app leaves the
runner unverified.

The comparison is static. It cannot verify values inherited from the host
or infer that different command forms point to the same running stack.
Alternate container retries require current fingerprints on both checks.
Older reviews still open, but two matching legacy fingerprints cannot
establish that the projects were the same. Rerun the original command
in the same directory to refresh its evidence.

**Wrapped commands and volume overrides**

The same service checks apply through `uv run`, `poetry run`, `pipenv run`,
`bundle exec`, `pnpm exec` and supported `npx` forms. For example,
`uv run env COMPOSE_FILE=ci.yml docker compose run --rm backend pytest`
uses the backend definition in `ci.yml`. A custom entrypoint that might
replace the test command prevents automatic recovery and verification
credit, even if the process exits successfully.

A command-line `-v` or `--volume` on `compose run` can replace the files
inside the service. The app cannot establish which checkout was tested,
so it won't use that run to clear a blocked check or verify a Plan step.
Retry without the override using the project's configured service. The
normal approval rules still apply. Runner options after the service such
as `docker compose run --rm backend pytest -v` still work.

The app uses the command and its recorded execution context. It cannot
inspect the behavior of every custom test script or prove that every test
was discovered. For example, running unfiltered pytest in the `search` service
under `/app/search` does not verify `tests/billing`. If the step requests
`pytest tests/billing tests/search`, running `pytest` in the `search`
service alone cannot verify both paths. A service named `tests` also
cannot establish coverage just because the paths start with `tests/`.
The same applies to a generic working directory name. For example,
`docker compose exec -w /app/search/tests search pytest tests/billing`
does not verify a request for `pytest tests/billing`. The final directory
name `tests` cannot establish a match with the billing component.
For “Run pytest for billing”, a command selecting only `tests/search`
cannot qualify even if the service is called `billing`. Adding `-k login`
or `-m slow` does not hide that path. The app reads the positional paths
separately from selector values. A selector alone or an unfamiliar option
cannot establish component coverage from the service name. If the step
explicitly requests a selector, rerun it with the same arguments.
These rules apply both to automatic retries and to results after resuming.
Use explicit targets or a project-root host run covering the requested paths. When a saved check
lacks scope details, rerun the original check to establish fresh evidence.

A failed check keeps the step open. The model can fix the problem and
rerun the check in the same step. If it reports completion too soon,
the plan pauses before the next step. **Retry** keeps outstanding checks.
A real test failure needs a passing rerun of the same command in the
same working directory. A different suite or a different directory cannot
clear that failure. A missing runner can use the review loop's fallback rules,
subject to any explicitly required command. After a file edit, rerun the
checks on the edited files. Saved checkpoints retain outstanding checks
without their output and don't restore passing evidence for unfinished steps.

A pytest summary with failures or errors counts as a failure even if
a wrapper exits successfully. A run that only skipped or deselected tests
is incomplete. These rules also apply to review and clean-copy checks.

Use **Pause** in the Plan panel or the Agent bar, or **Stop** in chat,
to interrupt a plan. Resume an interrupted step from the Plan panel.
Even a quick pause and resume invalidates the pending tool call.
If you pause while an approval is open, accepting the card cannot start
that pending tool. **Resume** asks the model to reconsider the interrupted
step and requests any required approvals again. Completed and skipped
steps stay that way. Check for changes from a tool that was already
running before you resume. A plan only finishes when every step has
completed or been skipped.

During the current session, **Resume** includes completed step results
and finished tool calls with their results. For example, if step one
chose a filename, step two can still see that choice after a pause.
If only the first of two tools returned a result, the model gets that
first exchange. It has to request the second operation again. The
history records the arguments each completed tool actually used. For
example, changing the AWS panel selection while paused leaves the
original profile and region in the history of earlier calls. This also
applies to tools run in chat or Agent mode before the plan was created.
Reopening that chat preserves those earlier tool arguments. Unfinished
calls and previous approvals are never replayed. Normal context limits
still apply. Closing the app ends the in-memory plan checkpoint.

When a plan runs in Agent mode, **Pause** and **Stop** preserve the
active time, input tokens and connection retries already used. Time
spent waiting to resume does not count. For example, if a plan has used
60 of 100 input tokens, a manual pause leaves 40. If the next reply
uses another 60, the plan pauses before starting the proposed tool.
Resuming after a time or token limit grants fresh time and tokens.
Retries already used still count. Pausing during a connection retry
prevents the next request.

Sending a correction while a plan runs cancels the old plan before its
next tool call, including when you selected a different model. The app
closes any pending approval. Pressing **Stop** immediately afterward
cannot make that plan resumable. The correction and its attachments
return to the message box. Check the selected model and send the draft
to request a revised plan. A simple status question
such as “Any updates?” can wait until the plan finishes.

If you send new instructions or attachments after a plan has paused,
the old plan is cancelled immediately. Ask for a revised plan to
continue. A simple status question such as “Any updates?” keeps
**Resume** available. Use the original mode to resume a plan. Switching
back restores access to the same checkpoint.

A plan belongs to the chat, project and tools that created it. Opening
another chat, starting a revision, switching projects or replacing the
tool registry clears the Plan panel and its in-memory checkpoint.
Returning to the old chat restores its history. Ask for a new plan
before continuing the work.
If the project or tools change during approval, the plan pauses before
starting that tool. A tool already running can finish in the original
project. Check its effects before creating a replacement plan.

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

The dashboard estimates costs from recorded token counts. Haiku 5.5 API
requests with up to 100,000 input tokens cost $0.10 per million input tokens
and $0.50 per million output tokens. Above that threshold, the entire request
costs $0.50 per million input tokens and $2.50 per million output tokens.
Separate requests stay separate when calculating the rate. See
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
