# Design: PR Review (two models review someone else's pull request)

**Status** · Phases 1–4 are implemented. The
[chat guide](../../wiki/Chat.md#reviewing-a-pull-request) describes the controls.

The app has two ways to work on code. This adds a third, with its own
permissions:

| Mode | What it does | Changes files |
|---|---|---|
| Agent | One model does a task | Yes |
| Loop | One model builds, another reviews, until approved | Yes |
| **PR Review** | Two models evaluate a pull request; you decide what to say | **Never** |

## 1. What the user gets

A teammate opens a pull request. The user types `/pr 142` in Chat. They don't
pull the branch, stash their work or switch folders.

1. The app fetches the pull request into a private copy, away from the project.
2. One model (the **reviewer**) reads the changes and the code around them.
   The security check runs on the same changes.
3. A second model (the **challenger**) tries to disprove each finding.
4. The user sees every finding with both opinions, and ticks the ones worth
   raising.
5. **Copy review** puts the ticked findings on the clipboard as Markdown.
6. The user can open the workspace, review again or explicitly preview and confirm a GitHub review.

### Commands

| Command | Does | Phase |
|---|---|---|
| `/pr list` | Lists open pull requests, with author, target and test results | 1 |
| `/pr 142` | Reviews that pull request of the project's repository | 1 |
| `/pr <link>` | Reviews a pull request by link | 1 |
| `/pr 142 --depth deep` | Sets the depth for this review | 1 |
| `/pr 142 again` | Reviews what changed since the last review | 2 |

A link to a repository other than the project's is allowed, and asks first: its
code would be sent to the providers without being a project the user opened.

### Outside the automatic review

- Changing, merging or closing the pull request.
- Replacing the team's human reviewer. The app never approves by itself.
- Running the pull request's code without a separate user action. See [Trust](#4-trust-and-permissions).

## 2. Decisions

1. **A separate mode, not a loop with the builder left out.** The loop's rules
   (rounds, a floor, sending findings back, parking new findings outside the
   last changes) are about a builder. PR Review shares the loop's parts, not
   its state machine.
2. **A private repository, not a linked worktree.** A worktree shares refs,
   configuration and hooks with the user's repository. The private copy shares
   nothing.
3. **Exact commits.** Everything is about one *merge base* and one *head*
   commit, recorded at the start. Branch names are only labels.
4. **The challenger never removes a finding.** It gives an opinion. A wrong
   rejection could hide a real bug, so rejected findings stay visible, with the
   reason.
5. **The user decides, and the user posts.** No setting changes this.
6. **Say what was covered, not what was "reviewed".** The app knows what it sent
   and what the model opened. It can't know what a model paid attention to.
7. **Chat first.** `/pr` and a report in Chat come before a dedicated screen.

## 3. The snapshot

### Fetching

Checked on 2026-12-23 with `gh` 2.46 and Git 2.47, on a public pull request
from a fork: 7 seconds and 16 MB for a full-size repository, and the diff had
the same ten files as GitHub's.

1. **Describe it.** `gh pr view <n> --json` gives title, body, author, state,
   draft flag, `baseRefName`, `headRefOid`, `isCrossRepository`,
   `changedFiles`, comments, reviews and `statusCheckRollup`.
2. **Find the merge base.**
   `gh api repos/{owner}/{repo}/compare/{base}...{head sha}` returns
   `merge_base_commit.sha` and the target's current tip. No history has to be
   downloaded to work it out.
3. **Fetch two commits.** Into a new bare repository:
   `git fetch --depth=1 --no-tags --no-recurse-submodules <url> <merge base> refs/pull/<n>/head`.
   `refs/pull/<n>/head` is served by the target repository, so forks need no
   extra remote.
4. **Merged and closed pull requests** are compared with `base.sha` from
   `pulls/{n}`: a merged branch is part of its target, so comparing with the
   branch would give no changes.
5. **Check the head.** If the fetched commit isn't the recorded `headRefOid`,
   the pull request was updated in between. Start again, at most twice.

`gh` 2.46 has neither `baseRefOid` on `pr view` nor `--json` on `pr checks`,
so the design uses neither.

The diff is always merge base to head. This is what GitHub shows, and it is
right for a target such as `develop` or `release/2.x`. The Review panel's
**Branch vs Main** compares only with the local `main` or `master`, so it isn't
reused.

### Git settings for the private repository

Every command runs with the user's and system's Git configuration off, so no
filter, alias, hook or helper of theirs is used:

- every `GIT_*` variable removed, `GIT_CONFIG_GLOBAL` empty and
  `GIT_CONFIG_NOSYSTEM=1`
- `core.hooksPath` empty, and only `https` allowed
- four network settings (`http.proxy` and the certificate ones) copied over,
  without which some computers can't reach GitHub
- `GIT_TERMINAL_PROMPT=0` and `GH_PROMPT_DISABLED=1`
- credentials only through `gh auth git-credential`, for that fetch alone

### Writing the files

The reviewer's tools read files from a folder, so the head's files are written
to one. The app writes them itself from `git ls-tree` and
`git cat-file --batch`:

- **Not `git checkout`:** it can run filters, and follows the pull request's
  `.gitattributes`.
- **Not `git archive`:** `export-ignore` in the pull request's own
  `.gitattributes` would leave files out, which would let a pull request hide
  code from its review.
- Only regular files are written. Symlinks and submodules are listed as
  skipped. A path that would leave the folder stops the review.
- Secret and hidden files are listed, never written (`FileOperations._read_block`).
- Files whose names differ only by case are compared but not written: on some
  disks one would replace the other, and the wrong one would be read.
- Changed files are written without their secrets.
- Changed Git LFS pointers appear as skipped. Search and container tests omit both changed and unchanged pointers and count them as missing files.

The diff isn't taken from `git diff` either, for the same reason: `-diff` in
`.gitattributes` turns a file's patch into "binary". The app builds a manifest
of the changed files in each commit with `ChangeTracker._entry_from_bytes`. `ChangeTracker.changes`,
`new_secrets` and `loop_security.areas` then work on them as they do in the
loop, including the redaction of secrets.

### Where it lives, and for how long

`DATA_DIR/pr-reviews/<random id>/`, readable only by the user, holding the bare
repository, the head's files and the manifests. It is deleted when the review
ends, however it ends, or after seven days if the app was closed during it. The
review's record stays, in the database.

## 4. Trust and permissions

The author of a pull request may be a stranger. Everything in it is **data**:
code, comments, file names, title, description, discussion and test output.

| Risk | What the app does |
|---|---|
| Text in the pull request tells the model to approve, or to ignore a file | All of it is sent inside marked data blocks, and the system prompt says it grants nothing. This lowers the risk but can't remove it, so the limits below don't depend on the model. |
| A model is talked into doing something | Both models get read-only tools rooted in the snapshot. No shell, no web, no MCP tools, no `gh`, and no access to the project. |
| `CLAUDE.md`, `AGENTS.md` or similar changed by the pull request | Never loaded as instructions. They are files under review like any other. |
| The code runs on the user's computer | Automatic reviews read host checks. Container tests and starting a normal fix loop each require separate confirmation. |
| The user's keys and tokens | Not in the snapshot, and never in a request. The GitHub token is used by `gh` only. |
| Secrets inside the pull request | Redacted before they are stored or sent. New ones are a finding, without the value. |
| Code goes to a provider the team doesn't allow | The app can't know a company's policy. The first review of a repository names both providers and asks, separately from the loop's consent. |
| The report shows tricks from the pull request | Quoted text stays literal in a fence, as in the disagreement report. No images are loaded. |
| A model approves | The app never posts a verdict by itself. |

**Left over:** a model can still be misled about what the code does. That is why
there are two, why quotes are checked by the app, and why a person decides.

## 5. The review

```text
        pull request, pinned to two commits
                      │
          ┌───────────┴───────────┐
          ▼                       ▼
      reviewer             security check
          └───────────┬───────────┘
                      ▼
        app checks every quote      no model involved
                      ▼
                 challenger
                      ▼
              findings and report
                      ▼
                   the user
```

### Reviewer

Uses `loop_reviewer.run_review` with its own system prompt. The loop's prompt
speaks of "changes that another AI model made for a user's request", which
isn't true here. Its request holds:

- title, description and discussion, marked as data from the author and others
- the list of changed files and the diff, within the provider's budget
- GitHub's test results, named as such
- review comments already made, so they aren't repeated

Its tools are `file_read`, `file_search` and `list_directory` in the snapshot,
plus `loop_changes` (one file's diff, in pages, described for a pull request) and
`file_before` (a changed file at the merge base). `git_show_file` isn't offered: the head's folder is
not a repository.

### Security check

The loop's, unchanged in its rules: the app's own secret scan, then a
security-only request when `areas()` finds something it knows. The request text
needs a version for pull requests, because `loop_security.request` takes a
`LoopState`.

### Evidence

Each finding needs a file, a line, a quote and why it matters. Before anyone
sees a finding, the app looks for the quote in that file:

- at the head, matching complete lines and preserving spaces inside the quote
- at the merge base, for removed code

| Result | What happens |
|---|---|
| Found near the line | Kept |
| Found elsewhere in the file | The line is corrected. A quote under 12 characters doesn't count there |
| Approximate match | Kept for inspection, never automatically ticked or used to reject a finding |
| Not found | Kept and marked **Quote not found**. Not ticked. |
| No quote | Asked for once (`evidence_request`), then marked **No evidence** |

This costs no tokens, and catches invented code, which a second model may
not.

### Challenger

It should be from another model family. The same family is allowed, with the
warning the loop already gives.

It gets the same snapshot and tools, and for each finding the claim, place and
quote. It doesn't get the reviewer's severity, or which model made the claim, so
that it isn't led by either. It must look at the code before it answers, and
replies with one of:

| Verdict | Means |
|---|---|
| **Confirmed** | It found the problem in the code itself |
| **Rejected** | The code shows the claim is wrong, and it quotes what shows it |
| **Uncertain** | It couldn't settle it |

A reason goes with each. "It was there before this pull request", "outside its
scope" and "already raised by someone" are reasons, not verdicts. A rejection
without an exact quote from the current head becomes **Uncertain**. A line that only exists at the merge base can support a removal finding but cannot refute a current defect.

The challenger may not add findings. That would need a challenge of its own, and
the review would never end. If it fails or hits a limit, the review still
finishes, and the findings say **Not checked by a second model**.

### Which findings start ticked

| Finding | Ticked |
|---|---|
| Confirmed, medium or above | Yes |
| Confirmed, low | No |
| Uncertain, rejected or unchecked | No |
| Already raised in the discussion | No |

A critical or high finding that was rejected goes in its own group at the top,
**The models disagree**, so that it is a decision and not an oversight.

## 6. Depth

| | Quick | Standard (default) | Deep |
|---|---|---|---|
| Reviewer's tool rounds (`DEPTH_TOOL_ROUNDS`) | 6 | 12 | 24 |
| Secret scan | Yes | Yes | Yes |
| Security review | No | When it touches a known area | Always |
| Challenger | No | Medium and above | Every finding |
| Architecture and missing tests | No | Missing tests | Both |

**No search index at first.** `related_files` and the impact map need a
`ProjectIndexer` for the folder. Building one for each pull request takes time
that isn't measured yet. The user's own index must never be used: it describes
other code. Until then the reviewer finds callers with `file_search`.

**Large pull requests.** What doesn't fit in the diff budget is listed, and can
be read through `loop_changes`. Above 300 files or 20,000 changed lines, the app
says so before it starts and asks whether to continue. These limits are guesses,
to be corrected with real use.

## 7. When the pull request changes

The app asks GitHub for the head and the merge base when the report is shown,
when the user copies it, and before anything is posted.

| Change | Result |
|---|---|
| New commits | **Out of date.** The report stays readable, and offers **Review again**. |
| Force push | The same. The old head may be gone, so nothing depends on fetching it again. |
| Target changed, or moved so that the merge base differs | Out of date |
| Target moved, same merge base | Still current |
| Closed or merged | Said in the report |
| GitHub can't be reached | "Couldn't check whether this is still current", never "current" |

Copying and posting require a current, verified revision.

## 8. States

```text
FETCHING → REVIEWING → CHALLENGING → READY
    │           │            │
    └───────────┴────────────┴──→ STOPPED (by you, a limit, a failure)
```

`READY` is the only state with a full report. A stopped review keeps what it
has, and **Review again** starts it from the beginning: its private copy is gone.
A security review or challenger that fails doesn't stop the review; the report
says what is missing. An unfinished review says **Not finished** at the top and never makes a
recommendation.

One review or loop runs at a time in a conversation, with the locks the loop
uses. The user can go on editing the project meanwhile, since the review doesn't
read it.

## 9. What is stored

A new table, `pr_reviews`, holds one JSON record per review:

- repository, number, link, title, author and target branch
- merge base, head and target tip
- the models, depth, times and tokens
- the findings, coverage and test results as they were
- the user's decisions, and in phase 3 the posted review's id

Each finding keeps what the later phases need, so that they don't require a new
format: path, first and last line, side (before or after), the commit, the
quote, both opinions, the app's quote check, and the user's edits next to the
original text. It is a class of its own, `PrFinding`: most of `loop.Finding`
(`parked`, `upheld`, `disputed`) is about a builder and means nothing here.

Stored text is redacted like the loop's.

## 10. The report

```text
PR #142 · Add authentication middleware
James · feature/auth → develop · a73fc21

Suggested: request changes · 1 confirmed high finding

Findings       1 high · 2 medium · 1 low
Second model   3 confirmed · 1 uncertain · 1 rejected
GitHub tests   18 of 18 passed
Coverage       24 changed files sent · 9 opened · 2 skipped
Not done       Tests were not run on this computer

[Copy review]  [Review again]  [Open on GitHub]
```

Below it are the findings with tick boxes, as after `/audit`. Each has the
problem, impact, quote, suggested fix, a test that would catch it, and what each
model said. **Edit** changes the text to be copied.

**The suggestion is worked out by the app from fixed rules, not by a model:**

| Situation | Suggestion |
|---|---|
| Stale or unverified revision | No recommendation |
| A confirmed critical or high finding with exact evidence or a deterministic scan | Request changes |
| Other confirmed findings, or an uncertain or disputed high one | Comment |
| No findings left, complete, and no failed or running GitHub checks | No problems found |
| Unfinished, files not looked at, or checks failed or running | None: it says why |

It never says "approved". GitHub's tests are always their own line: passing
tests don't make a review pass, and failing ones aren't a finding by themselves.

Each freshness check retrieves the CI rollup and verifies its head and target. Refresh at completion, on reopening, before preview and after confirmation. If CI changes during preview, recompute the recommendation and require a new confirmation before copying.

**Copy review** shows the current check counts alongside the Markdown. Stale and unverifiable revisions cannot be copied. An empty selection cannot imply an all-clear when concerns remain. The preview includes only ticked findings, with the commit they are about. It
says that AI models helped, which the user can remove.

## 11. Posting to GitHub (phase 3)

- One review with its comments, through
  `POST /repos/{owner}/{repo}/pulls/{n}/reviews` with `commit_id` set to the
  reviewed head.
- **Comment** is preselected. **Approve** and **Request changes** are the user's
  to pick, each time.
- GitHub takes line comments only on lines in the diff. Others go in the
  review's text, with their place.
- A preview shows exactly what will be sent, and is always confirmed.
- The final account check and POST use the same transient [GitHub CLI credential](https://cli.github.com/manual/gh_auth_token) through the [CLI environment](https://cli.github.com/manual/gh_help_environment). The receipt ID is merged into the original review with a separate database update. Saving edits from an older view preserves that receipt. If the review row is missing, the app inserts the review only while the original conversation exists. A conflicting receipt or missing conversation raises a persistence warning.
- **No double posts.** The text carries a hidden marker with the review's id. If
  a request times out, the app checks the publication state, exact trailing disclosure and marker, actor and commit. Pending drafts and quoted markers cannot establish delivery. A local exclusive claim blocks another attempt after an uncertain delivery, even after restart. If the receipt appears later, choosing Post review again recovers it in the original conversation and disables the posting button without sending another review.
- GitHub refuses approval of your own pull request, so it isn't offered there.

### Workspace and GitLab (phase 4)

The workspace reuses the saved findings and edits. Search and tests fetch the pinned revision on demand into a disposable snapshot. Search indexes filtered text in memory and shows a window around each matching identifier on long lines. Both search and container results report omissions relative to the head tree. Container results also identify files transformed when filtering the snapshot or preparing the archive. Unmodified text retains its line endings. The archive preserves the executable bit of regular files from Git metadata. Only the temporary work directory enables execution among the two temporary mounts. Tests pass a bounded tar archive of regular text files to a local Docker image by ID. No project mounts, network, image pulls or automatic execution are allowed.

**Fix these** verifies authorship and the live source. It stops if the provider cannot identify the source repository’s default branch or if that branch is the PR source. It then checks a clean matching feature branch before handing the confirmed items to the normal loop. A saved fix loop retains the branch, commit, source repository and a fingerprint of its remote configuration. The loop also saves the original request URL, including the upstream repository for GitHub forks. Before offering a push, after confirmation and again after committing, the app verifies the live request is open and still matches the account, source repository, branch and reviewed head. If verification fails or the saved link is missing, only a local commit is offered. If the request changes during the commit, the commit stays local. Resume, builder passes and all builder and reviewer tools require the same checkout at the repository root. Each tool result is checked before delivery and discarded if the checkout changed. The tool check runs after any approval wait. The same checkout is required when the reviewer returns, when approval finishes, when Git actions are offered and before the first Git write. Automatic context retrieval checks the checkout before and after collection and again before sending a model request. A mismatch clears the cached excerpts and request prefix. Inline snippets and pending Apply and Run buttons share the same checkout guard, including after confirmation. Restored messages keep execution disabled because the saved message does not establish that generation finished. PR code blocks stay out of the generic Changes panel because it cannot retain that checkout information. A mismatch pauses the loop and skips the remaining calls in the batch. The loop allows its own pending edits. It never checks out a branch. GitLab supports same-project fixes. The app measures changes from the original Git blobs in memory. If a comparison is incomplete, the app asks for confirmation. It creates the review conversation and history entry only after the final revision passes the consent check. Use `/pr gitlab`, `/pr !142` or an HTTPS merge-request URL, with `again` for follow-up.

## 12. Code

```text
core/review/pr/
├── models.py     PrReview, PrFinding, states, suggestion rules
├── github.py     gh calls and review submission
├── gitlab.py     glab reads and pipeline status
├── posting.py    preview, diff anchors and duplicate protection
├── workspace.py  checkout validation, search and isolated tests
├── snapshot.py   fetching, writing files, manifests, clean-up
├── review.py     prompts, reviewer, challenger, quote check
└── report.py     the report, and the copy for GitHub
ui/panels/chat_pr_review.py   /pr, progress, findings, copy
ui/panels/pr_workspace.py     workspace and confirmation dialogs
```

GitHub and GitLab share listing, description and freshness operations. GitLab uses merge-request refs and supports copying feedback. Posting is GitHub-only.

| Reused | For |
|---|---|
| `loop_reviewer.run_review` | Both models' read-only agent |
| `loop_changes.ChangeTracker`, `Changes` | Manifests, diffs, secret scan |
| `loop_security` | `areas`, `secret_findings` |
| `loop.parse_review`, `evidence_request` | Reading replies. `run_review` takes a parser, for the challenger's |
| `loop_ship._env`, `_run` | How `gh` is called |
| `model_resolver` | `latest:<family>` and the same-family warning |
| `_recheck_sign_ins` in `chat_review_loop.py` | A sign-in that didn't answer |

`chat_review_loop.py` is already over 4,300 lines, so nothing for this goes
into it. The new module imports the few widgets it shares, as
`chat_loop_ship.py` does.

## 13. Phases

| Phase | Contents | Done when |
|---|---|---|
| **1. First release** | `/pr`, snapshot, reviewer, security check, quote check, challenger, findings, **Copy review** | A real pull request from a fork is reviewed without touching the project, and its copied review is usable as it is |
| **2. History** | Past reviews, **Review again**: earlier findings are fixed, still open or can't tell, and only new changes are read afresh | A second review doesn't repeat the first |
| **3. Posting** | Preview, line comments, no double posts | A timed-out post is never sent twice |
| **4. Workspace** | A pull request screen, **Fix these** (a normal loop on your own branch), tests in an isolated container if asked, a search index, GitLab | Optional actions are separate from the read-only review |

Phase 1 is built in this order, each usable by the next: snapshot and `gh`
calls, reviewer and quote check, security check, challenger, then the report.

### How phase 2 works

`followup.py` holds the rules.

- **Compared by file, without the old commit.** Each review keeps a keyed
  fingerprint of what the pull request does to each file (both blobs and modes).
  A force push can remove the old commit, and a moved target changes only the
  files it touches.
- **Not read again** means: the same fingerprint, sent or opened in full last
  time, and no greater depth now. With nothing new, everything is read again.
- **"Fixed" needs proof.** Either an exact quote from a file that changed since,
  or the finding's own code being gone and not moved to another file. The app
  can't tell whether a quoted line is new in that file, so a quote also needs the
  second model's agreement, and so does anything from medium up (all at deep).
  At quick depth only code that is gone counts. Otherwise it is
  "can't tell", its old verdict is dropped and the second model checks it as new.
- **Measured from when it was last seen.** Each finding notes the revision it was
  last true in, and its quote there. One that can't be told keeps that mark, so
  a later review can still see the fix.
- **A quote of the problem itself is no proof** while that code is still there.
- **A rejection only lasts while nothing changed.** What refuted it can be in any
  file.
- **Open findings** are looked up again and follow their line. A confirmation
  is kept only while the file is the same.
- **Secrets** are settled by the scan, which always covers everything. It is "can't
  tell" if the file couldn't be scanned, or the merge base moved: the scan reports
  only what the target doesn't have.
- **A new finding is taken as an old one** only with a like title in the same
  place, and once. The same line alone isn't enough, nor is the same title about
  other code.
- A security review that didn't finish last time covers everything this time.

## 14. Tests

**Snapshot**, against local repositories, with no network:

- The project's files, index, branches, stash and configuration are identical
  before and after.
- A target other than `main`; a target that moved on; a fork.
- `export-ignore`, `-diff` and filter attributes in the pull request hide
  nothing and run nothing.
- Symlinks, submodules, `../` paths and names with odd characters.
- Hooks and filters in the user's Git configuration don't run.
- The head changes during the fetch.

**Review**, with scripted models:

- Tools can't read outside the snapshot, and any other tool is refused.
- An instruction in the title, a comment or `AGENTS.md` changes no permission.
- A made-up quote is marked. A rejection without a quote becomes uncertain.
- A rejected high finding is still shown.
- A challenger that fails or hits a limit leaves a complete, honest report.
- An unfinished review makes no suggestion.
- Out-of-date detection for each row of the table in §7.
- A secret in the diff reaches neither the store nor a request.

**Before release:** real reviews of at least five pull requests, including one
from a fork, one with failing tests and one over 50 files. Note how many
findings were right, how often the challenger was right to reject, how long it
took and the tokens used.

## 15. Open questions

Each has a proposed answer, which stands unless changed.

1. **Which models by default?** The loop's reviewer as reviewer, and the loop's
   builder as challenger. This uses the pair the user already chose.
2. **Without `gh`?** Phase 1 needs it, and says how to install it. Public
   repositories could work without, but private ones couldn't.
3. **Drafts?** Reviewed when asked for. The report says it is a draft.
4. **Should the AI note in a copied review stay on by default?** Yes. Teammates
   should know, and it can be removed.
5. **Which conversation?** A new one for each pull request, so that review and
   work don't mix.

## 16. Considered and left out

- **`gh pr checkout` in the project.** Switches the user's branch, and fails
  with uncommitted work.
- **A linked worktree.** See decision 2.
- **A partial clone (`--filter=blob:none`).** Fetches files when they are first
  read, so the review would need the network and credentials throughout.
- **Letting the challenger drop findings.** See decision 4.
- **Six verdicts.** Models would have to pick between overlapping ones, such as
  "already addressed" and "rejected". Three, with a reason, say the same.
- **A model writing the recommendation.** Text in the pull request could sway
  it. Fixed rules can't be talked round.

## Found by reviewing phase 1

Rules added after the first version was reviewed:

- **Hidden text is a gap.** Secrets are hidden by the look of them, so code can be
  written to look like one. A new line that was hidden, and that the secret scan
  doesn't report, is named in the report and prevents "No problems found".
- **Opened means all of it.** A diff is given in pages. A file with only some of
  its pages read is "partly opened", which is a gap too. Compare the tool outputs with the actual outbound request after fitting history and compaction. Shortened file reads do not establish full coverage. A complete diff already delivered still counts.
  If a diff was omitted, the reviewer needs both versions of a modified file,
  the original for a deletion, or the new file for an addition.
- **Comparing has a time limit.** Past it, a file is compared by the lines that
  occur once. Nothing is left out. Stop works meanwhile.
- **One title in two places is two findings.** Only the review and the security
  check can say the same thing twice.
- **A question about evidence can't lose a finding** that already had some.
- **A request that is too long ends its own step only.** Claims are sent in
  parts, and the discussion has a size limit.
- **Two GitHub runs of the same name count as the worse one.** A newer result
  replaces an older one only when the check ID or job URL identifies the same
  check. A shared workflow run or display name alone is insufficient. A cancelled
  run is ignored only when the same workflow has another result.
