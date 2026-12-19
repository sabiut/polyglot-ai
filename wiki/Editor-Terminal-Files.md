# Editor, Terminal, Files, Search

The code workspace — where you actually write, read, and navigate your project.

## Editor panel

The editor is a tabbed code editor based on QScintilla with syntax
highlighting, line numbers, and AI-powered inline completions.

### Features
- **Tabs** — multiple open files. `Ctrl+W` to close.
- **Syntax highlighting** — Python, JS/TS, Go, Rust, HTML/CSS, Markdown, YAML, JSON, SQL, shell, and more.
- **Line numbers** — always visible, click to place cursor.
- **Find / Replace** — `Ctrl+F` opens the find bar, `Ctrl+H` opens it with
  the replace controls. See below.
- **Save** — `Ctrl+S`. Save-all: `Ctrl+Shift+S`.
- **Preview** — Markdown files and HTML files get a preview tab.

### Find / Replace

`Ctrl+F` reveals a find bar above the editor (prefilled from the current
selection). `Ctrl+H` shows the same bar with the replace field and
buttons.

- **Match case** (`Aa`) and **regex** (`.*`) toggles.
- `Enter` (or **Next**) finds the next match; `Shift+Enter` (or **Prev**)
  searches backwards. Search wraps around the document.
- In replace mode, **Replace** substitutes the current match and advances;
  **Replace All** replaces every match and reports the count.
- `Esc` closes the bar and returns focus to the editor.

There is no whole-word option or go-to-line command.

### Inline completions

When enabled in **Settings → Editor → Inline AI Completions** (on by
default), the editor requests a short completion from the active AI
provider as you pause typing. The suggestion is shown as an annotation
below the current line; automatic insertion isn't implemented yet —
`Tab` dismisses the annotation.

### Diagnostics

Python buffers are linted by **ruff** as you type (about 0.7 s after
you pause), and JSON / YAML files get parse errors. Problems show as
squiggles — red for errors (syntax errors, undefined names), amber for
warnings — and the message appears when you hover the line. The status
bar shows a count ("2 errors · 1 warning"); click it or press `F8` to
jump to the next problem.

Right-click a squiggled line for:

- **Fix with AI: <problem>** — pre-fills the chat with the file, line,
  message and the surrounding code so you can send it as-is.
- **Apply ruff auto-fixes** — applies ruff's safe fixes (unused
  imports, etc.) to the buffer; undo reverts it.
- **Go to next problem**.

ruff is installed with the app. If it isn't found on `PATH` or in the
app's environment, Python diagnostics are simply off; JSON/YAML still
work. Files with other suffixes aren't checked at all.

### Refactoring preview

Ask the AI to refactor a file (via chat) and you get a diff preview in a
dedicated tab. Accept applies the change, reject drops it. The diff viewer
shows the old and new content side by side.

## Terminal panel

An integrated terminal at the bottom of the window. Toggle with `` Ctrl+` ``.
It's a real PTY-backed shell (uses `pty.fork()`), so interactive programs
like vim, ssh, htop, and `docker attach` work.

### SSH sessions

**View → New SSH Session…**, the terminal header's SSH button, or the
command palette opens a small dialog: host (or `user@host:port`, or a
`~/.ssh/config` alias — both recent targets and config aliases are
suggested), user, port and an optional identity file. Connect types the
`ssh …` command into the terminal, so what runs is exactly what you
see; the last ten targets are remembered.

The AWS panel hooks into this: right-click a running EC2 instance for
**Connect via SSH…** (pre-filled with its address) or **Connect via
Session Manager (SSM)**, which runs `aws ssm start-session` — no open
port 22 needed.

This is the first cut of remote projects: the terminal is the remote
surface. Editing remote files in the editor isn't there yet.

### Basics
- **Shell** — configurable in **Settings → Terminal**; defaults to
  `/bin/bash`. If the configured shell doesn't exist, the terminal
  prints a red error line instead of sitting blank.
- **Starting directory** — when a project is open, the terminal starts
  in that directory.
- **Opening a different project** sends `cd <newpath>` to the running
  shell rather than tearing it down — any running process, scrollback,
  and shell history survive the switch. The `cd` command is submitted
  with a leading space so bash/zsh `HISTCONTROL=ignorespace` keeps it
  out of your recall history.
- **Scrollback** — 5,000 lines of history. A slim indicator on the
  right edge shows your position whenever the buffer has grown.
- **Rendering** — ANSI/VT100 via pyte, with full 16-color, 256-color,
  and SGR (bold/italic/underline/reverse) support. Honors the app's
  dark/light theme for default foreground and background.

### Copy / paste
| Gesture | What it does |
|---|---|
| Click-drag | Select text; auto-copies to clipboard on release |
| Double-click | Select word; auto-copies |
| Triple-click | Select whole line; auto-copies |
| `Ctrl+Shift+C` | Copy current selection (or full visible screen if none) |
| `Ctrl+Shift+V` | Paste clipboard (bracket-paste mode — newlines don't auto-execute) |
| Middle-click | Paste X11 primary selection (falls back to clipboard on Wayland) |
| Drag-drop file | Pastes the shell-quoted absolute path at the cursor |
| Right-click → **Copy All (with Scrollback)** | Copies the full history buffer + visible screen |

### Navigation and scrollback
| Gesture | Action |
|---|---|
| Mouse wheel | Scroll the scrollback view by 3 lines per tick |
| `Shift+PageUp` / `Shift+PageDown` | Page through scrollback without sending keys to the shell |
| Any other keystroke | Snaps the view back to the latest output |

### Keyboard mappings
- **Arrows / Home / End / PageUp / PageDown / Insert / Delete** — standard VT220 escape sequences
- **F1–F4** — SS3-encoded (standard VT220)
- **F5–F12** — CSI-encoded (xterm-compatible). Works with `htop`, `mc`, `nano`.
- **Ctrl+C / Ctrl+D / Ctrl+Z / Ctrl+L** — standard terminal control
- **Tab** — always sent to the shell (Qt focus-navigation is suppressed)

### Font zoom
| Shortcut | Action |
|---|---|
| `Ctrl+=` (or `Ctrl++`) | Zoom in one size |
| `Ctrl+-` | Zoom out one size |
| `Ctrl+0` | Reset to default (11pt) |

Zoom range is clamped 7pt–24pt. Changing the font recalculates the
grid dimensions and resizes the PTY, so programs running inside the
shell see the updated geometry immediately (try it with `htop`).

### Integration
- **`Ctrl+click` a URL** in the visible output to open it in your
  default browser. Matches `http(s)://…` and `file://…`.
- **Right-click → Send selection to AI…** takes whatever you've
  highlighted, frames it as terminal-output context, and prefills the
  chat input with a prompt asking the AI to explain/debug it.
  Great for stack traces, build errors, cryptic exit codes.
- **Visual bell** — a brief red flash on genuine BEL (`\a`). Only
  fires for real bells; the `\x07` used as an OSC string terminator
  (e.g. bash's title-setting `PROMPT_COMMAND`) is handled silently by
  the parser and does NOT flash.

### Cursor
- **Block cursor** with blink while the terminal has focus
- **Hollow outline** when unfocused — the position is still visible
  but the blink pauses so you're not distracted by motion in a panel
  you're not typing into

## File Explorer

Open with `Ctrl+Shift+E` or the first activity-bar icon (after Today/Tasks).

- **Tree view** of the project root.
- **Double-click** a file to open it in the editor.
- **Right-click** for a context menu: new file, new folder, rename, delete, copy path (absolute or relative), reveal in file manager.
- **Drag and drop** a file into the chat panel to attach it.
- **New file** shortcut: right-click → New file, or `Ctrl+N` when the explorer is focused.
- **More than one folder** — **File → Add Folder to Explorer…**
  (`Ctrl+Alt+Shift+O`) stacks another folder beneath the project, with
  its own collapsible header and tree; add as many as you like and drag
  the divider between them. The first folder is the **project** (marked
  PROJECT): git, tests, indexing and the AI's tools work on that one.
  Right-click an extra folder's header for **Set as Project** (the two
  swap places) or **Remove Folder from Explorer**. Extra folders are
  remembered across restarts.
- **The AI can read extra folders** *(from 0.18.37)* — ask "what is left
  to build in Pathfinder?" and it reads, lists and searches that folder
  too. It cannot change anything there: file edits, shell commands and
  git stay in the project. To have it work on an extra folder, make
  that folder the project with **Set as Project**. Secret files
  (`.env`, keys) and hidden directories such as `.git` are withheld in
  extra folders as they are in the project, and the AI is given each
  folder's name, never its location on disk.
- **Dotfiles** (`.env`, `.gitignore`, `.github`, …) are shown by default.
  The eye button in the explorer header hides or shows them; the choice
  is remembered. `.git`, virtualenvs, `__pycache__` and other caches and
  build output are always left out of the tree.

The tree watches the filesystem and refreshes automatically when files
change outside the app.

## Search panel

Open with `Ctrl+Shift+F`.

- **Content search** across the project — type a query and press `Enter`.
  The search is a literal (not regex) text match, run via `grep` over a
  fixed set of common source-file extensions (`.py`, `.js`, `.ts`,
  `.html`, `.css`, `.json`, `.yaml`/`.yml`, `.toml`, `.md`, `.txt`,
  `.rs`, `.go`, `.java`, `.c`/`.cpp`/`.h`, `.rb`, `.sh`).
- **Results** are listed as matching *files* (up to 50) — click one to
  open it in the editor. There are no per-line results, glob filters,
  case/whole-word/regex toggles, or batch replace yet.

A semantic search index is built in the background when a project opens
(via the RAG indexer). The AI uses this for @-mention suggestions and for
"relevant files" context.

## Tips

- Use the **command palette** (`Ctrl+Shift+P`) for anything you can't find
  in a menu.
- Drag files out of the explorer into the chat to attach them without
  pasting content.
