# Design: PR Review (two models review someone else's pull request)

**Status** · Phases 1–6 are implemented. The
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

Every PR depth runs the local secret scan. Standard requests an independent
security pass for recognized areas. Deep covers all reviewable text.
GitHub and GitLab use the same batch engine as build loops and audits.
PR prompts keep the isolated snapshot, untrusted-data boundaries and
quote checks at the head and merge base.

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

It gets the same snapshot and tools, and for each finding the claim, location,
reproduction steps, impact and quote. It doesn't get the reviewer's severity, or which model made the claim, so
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

On **Review again**, compare the current claim with the one the second
model checked. A change in title, description, reproduction steps, impact,
severity, category, source location or supporting evidence clears the old
verdict, reason and counter-evidence. The usual depth rules determine
whether the challenger runs again. Keep the user's draft and selection
preferences separate from that verdict. An unchanged claim in unchanged
code can retain its confirmation only when the saved and current challenger
IDs match. A different or missing challenger ID clears confirmations,
rejections, uncertainty and the associated explanations. Recheck eligible
claims at the selected depth. The report must never credit the newly
selected challenger with a previous model’s opinion.

Use `confirmation_scope` and `revalidate_confirmation` when resolving
saved quotes, replacing missing evidence during follow-up settlement,
and merging claims. A replacement quote in another file needs a new
opinion even if the earlier file was unchanged. An unverified quote
becoming verified also changes the scope. The shared regression matrix
in `tests/core/test_finding_decisions.py` checks both replacement paths
and verifies that unchanged evidence avoids an extra model request when
the same challenger remains selected.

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

### Review context and recovery

Agent, loop and PR review share a local planning window. Claude, Gemini and numbered GPT families starting with GPT-5 use 96,000 tokens. Other model names default to 32,000. These are application estimates. The provider can enforce a different limit. With 8,000 output tokens reserved, 85% of the window minus output leaves 73,600 or 19,200 tokens for input, including system instructions, tools and images.

The reviewer tries to leave one third of the input allowance, up to 12,000 tokens, for reads. It can rebuild the prompt with fewer optional excerpts. Requirements, the findings ledger and screenshots stay in the request. When a batch of reads still overflows, the app shortens results and can replace individual results with explicit omission notices. Tool calls and results stay paired. Only complete delivered patches count toward full coverage.

A provider context rejection allows up to two smaller retries per reviewer run. The first target for each retry is 75% of the rejected estimate. If required content exceeds that target, the app can use the smallest reduction of one estimated token as its ceiling. Every submitted retry must still be smaller than the rejected request. The loop rechecks cancellation and checkout state and reuses pending results. It never resends an equally large request or repeats the tool execution for this retry. If required content cannot fit, the loop pauses with the effective limit and pending read count.

**Start review** starts a fresh reviewer conversation for the pending round. For the same reviewer, baseline and snapshot, the app matches patch fingerprints before using saved progress. It prioritizes unseen paths in both the current and cumulative diffs, and in the bounded follow-up list of up to 20 missing paths. Even when no individual patch fits inline, the reviewer can use the saved offset of the next page for a partially delivered patch. These hints store paths, digests and character offsets only. They confer no coverage or approval and expire after a completed review. The new attempt must establish its own coverage, including earlier pages. A stopped attempt can consume tokens without adding a completed round.

When space is tight in a PR review, the reviewer can receive less discussion and fewer inline patches. Count inline patches only in the accepted request. A patch present only in a rejected request still needs to reach the reviewer through a later request before it can count as fully delivered.

### Evidence after context fitting

The loop compares each original tool result with what reached the reviewer in an accepted request. A complete result matches the original. A shortened result is partial. A missing result or an app-generated replacement notice is omitted. The app distinguishes these notices from file contents with the same wording. A complete patch can arrive inline or through consecutive pages without gaps. Only complete pages advance the saved offset.

Audit coverage counts distinct current project files with at least one successfully delivered, nonempty read. A requested range can count, but the app must deliver that range intact.

The security pass tracks its own deliveries. Automatic security checks require the reviewable patches that triggered them. **Always** in a loop and **Deep** in a PR review require all reviewable text patches in that pass. Tool calls can supply surrounding context. A security batch earns coverage only when its entire prompt reaches the model and it returns a usable verdict. When every target is binary, withheld or skipped, the report explains the limitation and the separate local secret scan retains its own result.

### Shared security review engine

`security_batches.prepare` builds a plan from the required redacted inputs.
`run_batches` owns delivery, splitting, validation and checkpoints. Workflow
adapters retain their own prompts, tools, cancellation and approval rules.

The shared engine applies three checks in order.

1. **Coverage.** Each required character range must reach an accepted request. Delivery of a batch that lacks a usable verdict is disclosed separately from completed coverage.
2. **Evidence.** Check each redacted verdict before saving it and again on restore. The security pass checks each quote against complete source lines, even when the verdict says approve. Build reviews use the redacted before and after snapshots, including the old path of a rename. Audits use the inspected revision. PR reviews use the isolated head and merge base. The shared matcher accepts outer indentation and CRLF differences and requires a nearby line number for short quotes. Missing and approximate quotes leave the batch outstanding.
3. **Completion.** Combine only validated findings. Require every batch to be complete, with no remaining paths, unresolved evidence or provisional alerts. The local scan and workflow-specific approval rules still apply. A finished security review may have open findings.

- Build and fix loops review the cumulative changes. An objection that still lacks required evidence after clarification leaves its batch outstanding. The builder and approval workflow receive the combined findings only once the pass completes.
- Audit first uses only intact, nonempty file excerpts delivered during the read-only audit as its batch inputs. Automatic selects relevant excerpts and Always selects all inspected excerpts. After an interruption the app restores the redacted ordinary verdict and reopens the original paths with the read-only tools. A digest binds those excerpts and the verdict to the original task, settings and snapshot. Changed or unavailable inputs require a fresh audit. These results join the list the user can choose from. They cannot certify subsequent changes or stand in for a secret scan.
- PR review saves progress to the conversation. **Review again** repeats the local scan and can restore matching security batches independently of a finished ordinary review. Scope includes the host, repository, request number, head, merge base, snapshot pair, reviewer, depth and actual required patches. When retrying an incremental review requires full coverage, reconstruct the original ranges and their splits first, then pack the extra files separately. This keeps earlier receipts usable even when additional paths sort first. A missing scan record means pending. Restored findings go through the same quote checks as new findings.
- Reports show local scan alerts and provisional findings while work is outstanding. Incomplete security evidence cannot authorize publication. Verification updates name passing checks separately when runtime health remains unconfirmed.

#### Unreadable security verdicts

For build loops, audits and PRs, distinguish a complete response that fails parsing from an interrupted request. A tool call after the tool budget, empty response, malformed JSON, missing or unsupported verdict and invalid fields each have a separate diagnostic. Ask for one corrected JSON object in the current conversation. Preserve independently verifiable findings from a readable array even if its verdict is missing or the reply also contains a tool call after the tool budget. If a complete JSON object is followed by commentary, decode it separately for provisional findings only. Validate each candidate against the same redacted snapshot and checkpoint supported claims before asking for a correction. The malformed response cannot earn a batch receipt or settle any earlier concern. Check only the response text for these claims. Never execute the rejected call, read its arguments as evidence or accept withdrawals from an invalid reply.

Ordinary build, audit and PR reviews read the final JSON object after any introductory text. The shared decoder rejects repeated keys at every depth, including escaped spellings of the same key. An ambiguous initial verdict gets one format retry. If that retry fails, the reply grants neither approval nor PR coverage. An invalid citation correction cannot override an earlier valid finding or authorize its withdrawal.

A dedicated security reply must contain a single decision. If it contains multiple complete objects with verdicts or findings, or a decision object repeats a JSON key at any depth, report **multiple security verdicts** and ask for a single reconciled answer. Read each complete object once. Nested examples do not count as separate decisions. Inspect keys before the JSON decoder can discard earlier values. Recover unambiguous rows from every repeated findings array and skip any row with its own duplicate fields. Validate and checkpoint the supported findings from every object before requesting clarification. Ignore approvals and withdrawals from that ambiguous reply. Even during an evidence correction, the batch cannot receive credit until a single valid answer passes the evidence checks. The same retry limit applies if the ambiguity persists.

The PR challenger and **Review again** use the same duplicate-key detection for the final checks object, including each nested answer. A duplicate field invalidates the entire set of answers. Request one corrected response. If the correction is also unreadable, leave challenger confirmation incomplete or stop the follow-up assessment. A repeated key cannot confirm a finding or settle it as fixed. Separate check entries for the same ID with conflicting verdicts still count as uncertain.

For security batches, if the correction also fails, the shared engine can start one fresh conversation for the outstanding batch per run. Further failures can split the current batch up to twice across the run. Both format retries and context rejections can split a group by file regardless of the combined length. The minimum size applies only to subdividing one patch by range. Leave an indivisible patch pending when retries run out. Each new attempt checks the workflow guard and requires its own delivery and verdict. Persist the split plan and completed receipts so a manual retry can resume on unchanged inputs. A new run gets a new retry allowance.

The shared engine raises `RetryBatch` for a resumable batch failure. The workflow supplies the action label. Build loops use **Continue security review**, audits use **Start audit** and PRs use **Review again**. Provider interruptions, account limits, missing evidence and failed delivery follow their own recovery paths. None can earn a receipt through a format retry. A report may show a recovered response issue alongside completed coverage. The diagnostic records the last issue, finish category and counts for invalid responses, corrections, fresh retries and subdivisions for that run. Never copy the raw reply, exception or tool arguments into those diagnostics.

#### Finding identity across workflows

The three decisions live in `core/review/quotes.py`. They apply to the build ledger, audits and PRs, including the final PR merge after **Review again**.

| Decision | Shared rule | Effect |
| --- | --- | --- |
| Group duplicates | `matches_finding` checks the location, title and supporting evidence. A verified quote can support more than one problem. | Combine compatible reports while retaining the strongest severity and verified source. |
| Detect recurrence | `same_source` checks the prior claim against the new one. The order of actors and recipients matters for security titles. | A reversed direction creates a new finding and leaves the earlier resolution intact. |
| Reuse a user decision | `consent_matches` requires a matching title and source. PRs recheck the quote on the current revision and require the same verified starting line and side. Additional complete lines may provide context. | Keep a draft, manual selection or decline with its original finding. A similar title alone cannot transfer the decision. |

Local PR secret alerts have their own identity because their source values are redacted. Store the scanner’s existing keyed fingerprint in the local review record. Exclude it from model prompts, reports and posted comments. A successful scan can carry a draft, tick or decline only across a unique match on the mapped file path, alert kind and fingerprint. Apply the snapshot rename map before comparing paths. A file introduced and then renamed within the same PR can appear as a new file in both merge-base diffs. For these moves, also compare the two reviewed heads using a local keyed fingerprint of the Git mode, type and blob identity. Require unique content in each tree, a missing original path and a new destination. Keep these fingerprints separate from coverage and out of prompts, reports and comments. When a possible move lacks proof, keep the earlier alert unclear and evaluate new alerts independently.

When a previously detected value disappears from its original location, check unscanned paths against the revision where the alert was last verified. This applies even when the original file still exists, for example after replacing a literal with an environment lookup. First account for each surviving occurrence by path, alert kind and private fingerprint. If two files already contained the same credential and only one occurrence remains, mark the removed occurrence fixed and keep the other open with its own user choices. Require a unique earlier and current match for the surviving occurrence. A renamed survivor counts at its new path when the two reviewed heads establish a unique, unchanged file identity and the alert kind and private fingerprint still match. A merge-base rename alone cannot establish that a second occurrence was removed. For an older unresolved alert, compare history at the survivor’s original path before crediting its rename. When a scan is delayed, retain the survivor’s keyed file version for the unresolved revision on the local scan finding. Carry that reference across saves and further renames only while the file contents and alert identity continue to match uniquely. Check it against the saved revision history before resolving the removal. During a scanner interruption, retain previously verified references only while each file identity remains unique and unchanged. When this proves a rename, update the exact backtick-quoted path and line in the saved draft at the same time as the alert location. Preserve other references and the author’s wording. Repeat this on each verified rename, including before a retry. Render the full filename in an inline Markdown span with a delimiter longer than any run of backticks in the path. Update the generated location line alone. For custom wording, move a single unambiguous inline reference and leave repeated references untouched. Older drafts may have lost embedded backticks. Check the location line under the generated title and severity first. If it contains the old shortened path, update that line even when the full path occurs later in a historical note. Never infer a shortened path from a standalone reference in custom prose. If an edited or removed heading leaves a shortened location line and a full historical reference, preserve the entire draft for manual review. Keep the raw path for file identity. Save checkbox decisions explicitly. For older records, capture an unchecked default before a scan interruption changes the alert to unclear. A temporary loss of automatic selection during an interruption does not count as a user decision. The interrupted scan cannot establish a new occurrence or close an alert. On recovery, require a successful scan of the destination, a unique match on the mapped path, alert kind and fingerprint, and a matching historical file version before counting the survivor. Do not infer a successful scan from a file identity alone. Changed contents, missing history or a newly introduced copy cannot supply this proof. Prune references once the related scan decisions are settled and exclude them from prompts and reports. If the same fingerprint appears in a new location without proof of a rename, keep the earlier alert unclear and present the new one separately. On later retries, compare the destination against file history from the last verified revision of the missing alert. A newly observed location cannot become an established copy merely because another review ran. A new or changed unscanned file could contain an edited move. Keep the alert unclear across retries while that gap remains. Missing history also leaves the move unresolved. An unrelated unscanned file with the same recorded version does not prevent closing a removed alert. A different value at the same line is a new alert. Missing, invalid or ambiguous identifiers cannot carry decisions. When the earlier alert cannot be distinguished from a current candidate, keep its status unclear and surface the current alerts separately.

Compare the current claim against open, provisionally fixed and already reopened findings before attempting a paraphrase match. A similar open item cannot take precedence over a unique exact match to a fixed item, even when the two claims arrive in separate passes. Keep each item’s draft and selection independent. When several verified claims share the same title, side and starting line, prefer an identical normalized quotation over a compatible excerpt with more or fewer lines. Apply that preference in both follow-up matching and the final merge. If the best candidates tie, show the new finding separately as unclear with no inherited choices. When the ordinary and security passes report that same ambiguous claim, combine their fresh, undecided reports into one warning with the highest severity. Require the same file, side, starting line, title and normalized verified quote. Keep earlier drafts and decisions separate. Before reassessing an older review, combine untouched ambiguous warnings only at the same verified file, side, line range, title and normalized quote. Repeat this comparison after the reviewer locates moved evidence and before matching new reports. A file rename alone cannot establish a match. Recheck carried evidence on its original side of the diff. A quote found only on the base branch cannot keep a current-code finding open at a deleted path. For a move across files, check the last verified quote against the location supported by the reviewer’s current excerpt. If there was never a verified quote, the reviewer may supply a correction. Invalidate the previous verdict and apply the normal challenger rules to the corrected evidence. Use that occurrence when the lines repeat. If the evidence is missing or unrelated, keep the finding unresolved. Findings about removed code continue to use the base side. Keep the highest severity and discard conflicting challenger verdicts for revalidation. When both verified findings are still open, preserve that status while awaiting the challenger. Preserve every edited, selected or explicitly declined row. If multiple independent choices remain, refresh the undecided warning separately. On later reviews, reuse a single previous ambiguous warning with the same verified anchor, title and normalized quote, even if it was provisionally fixed earlier in the round. Keep its own wording and checkbox decision. An overlapping quote alone cannot resolve a tie between saved choices. Store matching ambiguity independently of the challenger verdict. The challenger may confirm the issue, but that confirmation cannot identify the earlier draft. Keep the warning visible in the report and selection list, and require manual selection for the ambiguous finding. Preserve that selection across a save and reload. Continue applying normal selection defaults to unambiguous findings. A single compatible quotation remains sufficient when no other claim competes.

If a later pass within the same PR review reopens a finding provisionally marked fixed, restore the edited comment, tick and decline only on a unique consent match. A paraphrase can provisionally reopen the issue, but the original decision remains available throughout the ordinary and security passes. When a unique exact match arrives, move the reopened status to that claim and leave the paraphrase separate with no inherited choices. This works in either arrival order. Use the new claim and evidence for independent confirmation. A PR follow-up can recognize an ordinary paraphrase without inheriting user choices. A distinct claim stays separate through evidence correction, the follow-up pass and the final merge. The independent challenger still evaluates changed claims under the existing depth rules. The audit card and its selectable rows use the same possible-duplicate note as the report. A reported line stays explicitly unverified and does not change the default selection.

#### Finding lifetime and restart behavior

`SecurityClaims` owns findings and withdrawal decisions. The batch plan owns delivery receipts and split points. A verified security finding stays open on the same snapshot until a review explicitly resolves it or withdraws it with a reason. An empty approval cannot erase it. Verification confirms the quoted lines exist. The reviewer still has to assess the claim.

- Save supported findings before asking for corrections. When only some quotes match, keep those findings independently of the unfinished batch. Store redacted fields, their checksums and snapshot identity. Recheck the quotes before reusing them. Retry the batch without granting it coverage in advance.
- On retry, the reviewer sees stable S identifiers for retained findings. To withdraw one it returns its identifier, `withdrawn` status and a specific note in `previous`. A bare acknowledgement is insufficient. For high and critical findings require distinct evidence from the current revision in `file`, `line` and `evidence`. Compare quotations after normalizing CRLF and outer whitespace. Reject an identical quote, a range contained in the original current-file span or a quote available only in the earlier revision. Record the explanation in the report. Matching the quote does not prove the reasoning. The ordinary ledger and PR follow-up process continue to handle resolved findings after the pass.
- Ordinary build reviews check security quotations before asking for a correction. Use the matched line range in the ledger and report, and mark evidence from the previous revision. An unsupported objection cannot become a builder instruction.
- If an ordinary build approval includes an unsupported high or critical security claim, save a redacted question under a U identifier bound to the reviewed snapshot. Bind the identifier to a case-sensitive normalized path, Unicode-normalized title, original severity and reported line. A correction must quote the same location at equal or higher severity. An unspecified line allows a verified match in the same file under that title. The alternative is an explicit `previous` decision with the U identifier, `status: withdrawn` and a specific explanation. Preserve unresolved questions across retries and restarts. An empty approval cannot close one. Only a validated round can clear questions on unchanged files. U identifiers represent unsupported claims. Persist the identifier, redacted label and resolution in the clarification history when the review round is accepted. Previously saved IDs without location and severity data can still be addressed by explicit withdrawal. The stricter proof rule for verified findings still applies.
- A different reviewer repeats coverage. Verified findings from the same snapshot still apply. A changed revision invalidates that checkpoint. Preserve split boundaries even when a provider stops before the first usable verdict. When a Quick or Standard follow-up skips the model security pass, recheck existing claims against the snapshot and include them in the PR findings. Do not credit a model pass that never ran.
- Group minor security title variations when at least four distinct informative words match in the same order and the verified file, revision side, range and quote agree. Preserve role and direction when comparing titles. Sending credentials to an account and sending them as the account are separate claims, even with identical quotes. Apply this distinction before grouping PR claims or testing recurrence. A reordered security title cannot establish identity from an unordered fingerprint. A parked claim without proof may resemble one verified finding in that file. Show the verified range and explicitly label the other location as unverified in the reviewer prompt and report. If its line is unavailable, say so. Keep both IDs. This hint grants no evidence, user consent, recurrence decision or resolution.
- Check the saved finding list as well as each individual finding. On damage keep recoverable findings, discard batch credit and require a fresh security pass. Keep the complete required path list and a snapshot-bound checksum independently of the first batch layout. Recovery uses the union of the original and newly required paths. If the list cannot be trusted, fall back to all readable changes. Unavailable required files prevent completion. A scan-only retry cannot clear the recovery warning. Mark the start of the fresh pass separately from its completion. If the pass stops again, allow matching receipts and splits from that fresh pass to resume. Keep approval blocked until the pass finishes.
- While recovery is pending, show one recovery warning and mark findings as pending revalidation. Report the same set of outstanding files that a fresh retry would review, including when the depth changes. Discard old batch totals until the fresh plan exists.
- Match ledger paths case-sensitively after normalization. Across rounds, an accepted risk or a parked audit decision applies only to the matching finding. A verified finding at another site gets its own ID. Keep an unsupported audit claim’s original line as a hint through revalidation and restart. Discard its rejected quote. A verified duplicate can supply proof only when the range includes the claimed line.
- For changed Python files, compare the positions and syntax trees of every declaration that intersects the full quoted span, including decorators and guards. A quote starting with a comment can include a function header on a later line. Compare that function even when the quoted lines are unchanged. Include preceding executable module statements and surrounding control flow even for a quote inside a function or class. This catches removal of an earlier module-level guard. Ignore later unrelated module statements. Ignore comments and source coordinates in the tree comparison. A changed enclosing declaration or an ambiguous move prevents reuse of consent.
- For other file formats, require the same file content fingerprint and executable bits at the same path in both saved snapshots. Compare these locally before reusing an accepted risk or declined audit choice. Redacted text may hide differences. Even a blank line can change shell continuation behavior. Missing or unreadable files cannot establish a match. Edits to other files leave the decision intact.
- In build, audit and security rounds, resolve exact recurrences first. During a build, verify ordinary quotes that share a path and title fingerprint with a security report. Keep the existing file-wide validation in audits. Process competing line-specific claims before wider verified spans, breaking ties by location. An unverified claim can establish ordering without acquiring verified status. Only reorder overlapping spans, preserving audit priority at unrelated sites. Within each overlapping group, match rejected quotes last using their reported line hints. Carry the hint with the chosen evidence through audit reconciliation and restarts. A hint outside a verified span cannot acquire proof from that span. Keep the narrower proof when merging a wider duplicate. Use ledger insertion order for ties. After resolving audit duplicates, rank the remaining findings by severity and apply the depth limit. Preserve that order when assigning IDs and building the selection list. Two distinct multi-line quotes can overlap without describing the same issue.
- Check fixed quotes against the new snapshot in case a reviewer reopens a finding by ID alone. Retain the prior source identity until reconciliation finishes. Record confirmation against the original finding ID when the snapshot confirms its quote or the reviewer repeats the exact finding. Apply the recurrence stop only if that finding still blocks approval. A narrower duplicate may supply the displayed quote without undoing the earlier confirmation. Carry the exact historical match through ordering. Classify the incoming report independently before merging any open, disputed or parked duplicate. Keep the recurrence decision separate from the combined priority. A merged finding may become actionable without triggering a recurrence stop. Only an independently eligible recurrence follows the surviving blocking ID. A status update with stale or missing proof does not establish recurrence. Preserve closed records as history. On reopening, clear the closure round and keep only matching or freshly supplied proof. After matching, expire any remaining stale quotes on open, disputed and parked findings, including when the reviewer only updates a status. Keep the finding and its priority. Store a declined audit’s original after-side quote separately for decision matching against the audit snapshot. Never use this historical field for current evidence or builder instructions.
- Check `quotes.compatible_sites` before matching a PR finding by title or similar text, both on first review and on **Review again**. For two verified PR quotes, require the same revision side and complete containment of the narrower range. Compare its text to the corresponding lines of the wider quote, preserving internal whitespace and normalizing line endings and outer whitespace. A shared boundary line or identical text at another offset is insufficient. When only one quote is verified, its range must include the other report’s line. A missing line or a nearby line outside the range leaves the unverified report separate. The rule applies in either input order, before combining severity, confirmation or evidence.
- Use `quotes.reconcile` after matching duplicates in the build ledger, audit, PR review and follow-up. Verified ranges must overlap on the same revision before they can be merged. Title similarity and line proximity alone are insufficient. A follow-up rechecks a legacy line hint against the snapshot when the matched range is missing. If the quote cannot be found, keep it separate for inspection. In audits, verify ordinary quotations that could supply evidence for a security finding before ranking them. Preserve the highest severity and security classification independently of the evidence choice. Keep the verified quote, revision and line range together. PR findings also retain the corresponding verification status and source. On follow-up, retain the carried finding’s draft, selection, decline and revision history when a fresh duplicate satisfies the consent rule. Apply this even if an earlier match changed the source of its evidence. Keep independent saved decisions separate. Recheck challenger confirmation when the merged claim changes. During PR grouping, process verified excerpts from narrowest to widest, breaking ties by line. Assign a wider duplicate to one matching site only. Preserve separate sites and order unrelated groups of equal severity by their first appearance. Recheck merged audit evidence against the snapshot before applying severity or depth limits.
- If a PR retry stops before rebuilding previews, derive the provisional count from retained claims without exposing raw saved records. The local scan stays pending.
- Validate saved progress before rendering or using it for approval. When its structure is invalid, show an incomplete security check and require a new pass. Older records without batching retain their existing completion rules.

Use one coverage rule for all project types. Identify the required text patches, divide them into ranges, and require a delivered request with a readable verdict for every range. The ordinary review cannot supply coverage for this pass. A local dependency inventory helps the reviewer interpret a diff. It earns no coverage on its own.

- Pack smaller changes together. Split large diffs at a line boundary where possible and label each range with its file and character positions. A single long line can span several requests.
- Check that the accepted prompt still contains the complete batch. On a context rejection or lost delivery, split only the outstanding batch. Stop at the minimum size and report the outstanding paths if it still cannot be delivered. A provider limit pauses the loop without losing completed work.
- Save completed batch identities and redacted findings. Reconstruct the plan from the current patches on resume. Reuse only a matching consecutive prefix for the same base, snapshot, reviewer, review settings and user instructions. Recheck the snapshot between batches and before approval. Keep findings from earlier batches even if later batches approve.
- Report security coverage separately from ordinary patch coverage. Record passing checks run after the most recent review alongside the original requirement notes. A later verification result cannot replace reviewer approval.

The dependency registry in `security_batches.is_dependency` selects manifests as well as lockfiles. A change to a Go workspace, Swift package, Dart pubspec, pnpm workspace, .NET project or central package file can trigger automatic review without an accompanying lockfile change. Inventory support is optional.

Dependency inventory uses complete redacted snapshots where available and summarizes the before and after counts for modified lockfiles. Readers cover Composer, npm, Pipenv, Poetry, uv, PDM, Cargo, Python pylock variants, Swift Package.resolved and Go checksum files. No package names or sources are stored in the inventory. The raw redacted changes remain required.

For a new framework, add a format reader only when it provides useful structured facts. Unrecognized lockfile formats and partial changes still go through full diff review. Test the same coverage, interruption, changed-input and approval rules with a recognized layout and an unfamiliar one. The shared regression cases live in `tests/core/test_security_batches.py` and `tests/ui/test_chat_loop_security.py`.

### Local verification in a build or fix loop

Validate Laravel templates locally. Recognize `base64:change-me` only for `APP_KEY` and apply the existing debug boolean rules to `APP_DEBUG`. A template that requires inspection can delay both the secret scan and security review. Report those steps as pending until they run. Keep failures, policy skips and completed steps distinct.

Extract runner results from the complete command output and redact multiline secrets before creating the 10,000-character display excerpt. Carry counts, units, failure and empty-suite indicators and workflow observations separately from the excerpt. The loop and clean-copy checks use the same runner results. Record truncation separately from the exit status. Compare each failed attempt with the first subsequent pass using saved file snapshots. Only flag possible flakiness for matching snapshots. Missing history leaves the comparison unknown.

Group regression evidence only when the snapshot, directory, service, runner, targets, count and count unit match. Compare a fingerprint of the resolved command including executable paths, environment wrappers and explicit test selection. Keep older checks without this fingerprint separate. Preserve each command identifier and evaluate each result independently for approval.

Keep the displayed command separate from the resolved runner. For an attached Compose `run` without a command, inspect a single local manifest and the service's literal `command` or selected Dockerfile stage. Follow local stage aliases. A Compose `command` replaces the image's `CMD` but still passes through its `ENTRYPOINT`. Inspect the selected local stage even for a command override unless Compose explicitly clears the entrypoint. Resolve a literal npm script once in the build context and classify its implementation with the same runner rules as an explicit command. Do not read the script when the selected stage copies the context root (`COPY . <dest>`) to a folder other than its final `WORKDIR`, or the service sets `working_dir`. Another `package.json` is then the one npm reads, so resolve nothing. A unit runner behind `test:e2e` supplies no workflow evidence. Do not execute project code to discover a runner. Limit reads to regular project files of at most 512 KiB and reject symlink traversal. For an explicit Compose run, validate the supplied runner against the same local entrypoint and package mapping. For a local directory copied into the working directory, check its immediate contents for a replacement `package.json`. Nested manifests stay in their subdirectories. Treat missing, unreadable or symlinked sources as uncertain.

When the service cannot be resolved, retain nonzero exits and explicit failure or empty-suite summaries for recognized test commands, including those with a zero exit. A successful unresolved command earns no evidence and is not kept as a check. It settles one thing only: an earlier unresolved failure of the same command in the same directory, when the run left the files unchanged and, for a test, reported a positive passed count. It cannot clear a failure from a resolved runner or from a different command. When an explicit npm command resolves on retry, match the original command and directory by fingerprint. Preserve its check number and attempt history. Only a verified run covering the requested workflow can settle the unresolved failure. Keep distinct known script implementations separate. A direct command can still be recognized without a local Compose file. If local configuration is present but ambiguous, use a single supported file with a known test service. Static discovery cannot attest to the contents of a cached image.

Resolve before execution and retain the result by tool call ID. Preserve the service, directory, target and effective command in check identity or scope fingerprints. Require matching before and after snapshots for credit. Ignore terminal color escapes when interpreting runner summaries. Read empty-suite and failure messages from the runner's own lines only (`FAILURES!`, `ERRORS!`, a line starting with `FAIL`, or a `Tests:` line with a failed or error count), so a passing test named after a failure does not fail the check. Accept every non-failing state Pest prints beside the passed count, including todo, deprecated and notice. Artisan, Pest and PHPUnit need a positive test count. For PHPUnit totals, subtract skipped, incomplete and risky tests. Preserve warnings and deprecations as events that do not reduce the count. Pint in check mode needs a passing file count. Parse the full output before clipping the stored log. Preserve the parsed test count with the check. An empty suite or failure takes precedence over unrelated passing output. A zero exit with no recognized summary is incomplete and cannot satisfy the gate. None of these counts proves browser interaction.

Use the same snapshot for check totals, evidence citations, command history, local verification, secret scans and security reviews. Label older security results as historical. Prefer the paused snapshot, then the pending review snapshot, then the last reviewed snapshot. Keep approval tied to the reviewed files. A new snapshot cannot inherit approval or passing evidence from an older one.

The report separates command success, plan completion and reviewer approval. Missing planned steps cap the verification level below 4. When required browser evidence is still missing after the checks pass on approved files, persist the snapshot identifier before one targeted builder retry. Recompute missing goals and outstanding commands for each attempt, including manual retries after a restart. Include failed, invalidated and stale checks and omit current successes. A manual retry consumes any remaining automatic browser retry for this snapshot. Restrict targeted retries to inspection tools and recognized checks. Persist the active retry independently of approval so a queued message can require another review without enabling edits during the retry. Compare the approved snapshot before asking the builder, before running a check and after the retry. On a mismatch offer a new review. Keep ordinary approval and cancellation controls. A continuing gap gets a verification pause and **Retry verification**. A user decision or a rejected tool still follows its own pause flow. This local workflow never authorizes running a teammate's PR code automatically.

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
| **5. Publishing reviewed work** | Contextual commit and push choices, local template inspection and explicit exclusions | The user sees the exact scope before confirming a Git operation |
| **6. Remote status and merge** | Live checks, review again, merge method and optional host auto-merge | A confirmed action is bound to the displayed account, request and revision |

### From a local verdict to a remote merge

#### Phase 5 · Publishing reviewed work

The project setting selects individual, team or fork routes. The live remote HEAD identifies the default branch. A local name such as `main` is only a hint. If the remote default is unknown, team and fork mode keep local commits available and withhold publication. Fork mode resolves the push repository and the upstream target separately.

1. Resolve the push remote using the branch push setting, global push default and project mode. Read the advertised branch tips at the actual push URL. For a fork, query the upstream default separately.
2. Show the proposed source, target, reviewed files and earlier outgoing commits. Keep subjects in the local dialog. Verify a discovered request against the active author, source project, branch, head and target. Recheck after confirmation and again before pushing.
3. Suggest a name unused locally and remotely. Use an [explicit Git lease](https://git-scm.com/docs/git-push) with an empty expected tip for a new branch. Existing branches require a successful ancestry check and the exact previewed tip. This prevents rewriting shared history even if the remote changes during a commit hook.
4. Save the original commit, parent, branch, checkout and remote fingerprints, included template paths and any request identity. A local commit can be published later after verifying those bindings and the committed blobs. The app does not create a second commit.
5. Use [GitHub PR creation](https://cli.github.com/manual/gh_pr_create) with an explicit repository and head, or [GitLab MR creation](https://docs.gitlab.com/api/merge_requests/#create-a-merge-request) with source and target project identity. The GitLab body goes through stdin. An uncertain response requires host inspection before another attempt.

A **Fix these** loop persists the original URL, target, author and merge base alongside the checked-out source. Revalidate these before publishing, including after restarts and commit hooks. Missing historical scope permits local work only. Multiple push URLs also restrict the card to local commits. When a hosting CLI is signed out, retain verified direct Git publication and offer a manual handoff for a new branch. An existing feature branch still needs successful discovery with an installed CLI. A missing CLI on a published feature branch requires an explicit acknowledgement of unknown request status. A newly created branch pins its confirmed push remote.

Fork mode reads [GitHub repository metadata](https://docs.github.com/en/rest/repos/repos#get-a-repository) or [GitLab project metadata](https://docs.gitlab.com/api/projects/). Compare repository IDs and parentage, check the signed-in account and source write permission, then repeat before publication. Organization-owned GitHub forks use [Create a pull request](https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request) with an explicit head repository and owner-qualified branch.

Changing the checkout workflow, including clearing it to Ask first, invalidates publication previews. A protected push keeps the commit local. Wait for Team mode to persist before showing the recovery action. A failed save offers a retry without another commit or push. Verify the exact workflow before publishing. Bind a release offer to the default branch, commit, relative instruction path and SHA-256 of the entire instruction file. Recheck before handing off to Agent mode. Changed instructions require a fresh decision.

##### Publication and recovery

- For an existing PR or MR, retain its actual target name and tip separately from the repository default. Recheck that tip on confirmation and after commit hooks. For **Fix these**, resolve the branch on the original host even if no upstream tracking branch exists locally.
- Preview the publishing username. Use a verified host-specific credential for creation, check the author on the response and independent read, and persist only the username for recovery. A changed identity or missing legacy identity requires host inspection. A confirmed manual handoff without a CLI records the provider and a separate manual flag. Only that state allows binding a new account after confirmation and a second matching preview. Compare the published branch tip, request, target revision, actor, provider and repository identities across confirmation. Ignore changes to unrelated refs. Reconnect or create independently of commit and push. A CLI sign-in can differ from the account used by Git transport.
- Use the same explicit clean-tree check for sync and cleanup, including untracked files regardless of Git display preferences. Before syncing, list divergent commits locally. Confirm history fetches separately and stop on repository identity changes.

- Calculate the outgoing range against the source branch tip and the request range against the target tip. Show both in the local preview. Fork-only commits remain visible even when the push range is empty.
- A disabled direct push requires a known default branch. Recheck the policy immediately before publication. Bind **Fix these** to the original checkout fingerprint and record a separate verified upstream fingerprint for fork cleanup.
- Recheck the advertised source and target before creation. Validate the head returned by REST and read the resulting request independently, including when the CLI returns only a URL. Creation is not atomic with Git push. On a mismatch, leave the request unlinked and require inspection. Never delete it automatically.
- Persist the workflow and pending request creation after the push. Reserve the same operation lock on resume as on first publication. Block resume during settings writes and recheck the workflow, provider, destination and settings generation before reconnecting or creating a request. On resume verify the original checkout and exact published tip, look up the open request and reconnect if it matches. Otherwise preview creation and repeat discovery before submission. No second commit or push is needed.
- For drafts use the GitHub draft flag or a GitLab draft title. The author can confirm [marking a GitHub request ready](https://docs.github.com/en/graphql/reference/mutations#markpullrequestreadyforreview) or [requesting reviewers](https://docs.github.com/en/rest/pulls/review-requests#request-reviewers-for-a-pull-request). [GitLab MR updates](https://docs.gitlab.com/api/merge_requests/#update-a-merge-request) preserve existing reviewer IDs. Recheck the account and snapshot before each write and inspect the response. These endpoints cannot lock a branch while the request is in flight.

##### Commit verification and evidence scope

Keep the workspace verdict attached to its reviewed snapshot. Compare the Git parent and included blob fingerprints before publication. List excluded paths separately from the published count. Validated templates require explicit local selection. Preserve the private treatment of real environment files. Check for literal references to excluded environment templates before confirmation and again in the committed tree. Resolve paths relative to the project root and the referring script, respecting script-local references such as Python’s `with_name`. Report references found only in documentation or comments, including trailing comments, as advisories. Keep quoted paths containing spaces intact. In a command string such as `"cp api/.env.example .env"`, match the template argument separately. Store paths and inspection results without template values. Use case-insensitive Git path matching for supported script extensions. Read matching JSON, JSONC and YAML files from the same workspace or Git revision as the initial scan. Use a shared static parser for command strings and argument arrays. Preserve each argument of a Dev Container lifecycle array or Compose command array. Treat npm and Composer scripts as command strings, including each entry of a Composer script list. Recognize a nested command only after a shell and a command flag such as `sh -ec`. Limit shell nesting to 12 levels. Treat `#` as a shell comment only at the start of a word, in both the tokenizer and the comment ranges, so `$#` and URL fragments stay code. When a command block cannot be tokenized as a whole, tokenize each line, and scan a line that still fails as text, so a stray quote never leaves inspection incomplete. Read a backslash between path characters in a configuration command as a separator. Use separate Dockerfile, shell, Makefile and structured configuration parsers. Resolve their literal references through the same project and source directory lookup. Read Dockerfile instructions case-insensitively, including flags, continued lines and JSON arguments. Check local `COPY` and `ADD` sources, excluding destinations and sources from other stages. Treat Makefile recipe prefixes separately from shell commands. Track shell execution contexts for heredocs, command substitutions and arithmetic. Resolve each pipeline stage to a program, its arguments, a launch target and the role of standard input. Parse engine, Compose, Kubernetes, chroot, BusyBox and su arguments separately. A shell name used as a target, option value or ordinary argument does not select the interpreter. Docker, Podman and nerdctl exec/run and Kubernetes exec require input forwarding. Compose exec/run accept input by default. Detached and explicitly non-interactive commands discard the heredoc as script input. Follow simple nested shell commands and su command strings up to 12 levels. Treat unresolved routing as incomplete. Follow shell input through conditional commands, wrappers such as timeout, and pipelines. The last redirect for standard input wins. A count from wc replaces the original text, while cat and tee can forward it. An unresolved filter feeding a shell, a dynamic interpreter, or an ambiguous file descriptor leaves the inspection incomplete. Save a reason code and show fixed guidance without command text. The word after `-o`, `-O`, `+o`, `--rcfile` or `--init-file` names an option or file, so `bash -euo pipefail <<EOF` still reads its script from stdin. A shell given a script file treats stdin as data. Resolve a literal command supplied through `-c` or `su --command` using the same execution context for command arguments and heredoc routing. Preserve shell option values, argument boundaries and trailing comments. A multiline command whose input routing cannot be resolved leaves inspection incomplete. Classify stdin before scanning it. Route a Dockerfile supplied with `docker build -f -` to the Dockerfile parser and resolve its local sources against the build context. Use the YAML parser for inline Compose files, stack deployments and Kubernetes manifests. Keep ordinary data such as password input out of the command parser. When the output of a configuration tool feeds an interpreter, its generated command text is unknown. Look through wrappers such as `sudo`, `env`, `time`, `nice` and `nohup` to the shell they run, skipping the value of an option such as `sudo -u app`. For an unquoted delimiter, inspect command substitutions before interpreting the receiving command. Skip ordinary data, including data inside arithmetic command substitutions. Track arithmetic parentheses across lines so shifts inside `$(( ))` and `(( ))` stay arithmetic. An unquoted `let x=1<<3` redirects input. Honor the Dockerfile escape directive when joining instruction lines. Resolve each input against its active [setup directory](#setup-directories). Join continued lines before identifying heredocs. A doubled escape ends the instruction. Collect every declared block in order, removing quotes from delimiter words without expanding variables. Punctuation and partial quotes are valid in delimiters. A quoted operator such as `'<<EOF'` remains literal text. A standalone `RUN <<EOF` uses the default shell unless a shebang selects an interpreter. Pass explicit commands and their blocks together to the shared input router. Inspect literal Python file and pathlib calls through the syntax tree and Node.js source through the JavaScript scanner. Never execute the code. An unterminated block or unresolved interpreter leaves inspection incomplete. See [Supported Python syntax in setup heredocs](#supported-python-syntax-in-setup-heredocs) for file roles, control flow and inspection limits. For `COPY` and `ADD`, skip inline file content and check remaining local sources. Normalize local sources and bind mount paths against the build context before resolving its directory. Ignore destinations and other stages. Report `ONBUILD` dependencies separately as downstream advisories. If a later stage inherits the declaring stage, apply its triggers as current dependencies. Fold non-recipe continuations before identifying Makefile comments. Use shell comment rules for the inline recipe following a rule’s semicolon. Strip unescaped comments from assignments even without a preceding space. Parse grouped `.ONESHELL` recipes together to preserve heredoc boundaries. Recognize comments after shell operators and preserve Windows separators in nested command strings. Only interpret the string argument of recognized command calls such as `subprocess.run`, `os.popen` or `execSync`. Traverse YAML nodes without constructing tagged objects. If strict JSON parsing fails, strip comments and trailing commas outside strings before retrying. Unterminated block comments, unparseable configurations and matching files larger than 2 MiB leave inspection incomplete. Preserve quoted paths containing spaces and literal Python path joins. Scan version 19 supersedes older excluded-file inspections. Database version 28 rebuilds the publication index on upgrade so other chats see the pending inspection before the original chat reopens. Reinspect the saved commit when the original chat reopens. Failed reinspection keeps the gate closed.

Index publication blockers in SQLite by provider, host, repository, request number, head SHA and originating conversation. Backfill saved loops on upgrade. For pushes awaiting a request URL, index the provider, target repository, source repository, case-sensitive source branch and head SHA. Match these against live host metadata on refresh and before submission. GitHub supplies the head repository. For GitLab forks, verify the source project ID and namespace. Missing source identity with a possible match requires a refresh. Replace the pending key when the app links the request. Keep outstanding blockers when another conversation opens or the loop is replaced. Refresh the index lookup on the status card and before submitting a merge or auto-merge. Apply the same gate to a standalone full review. A pass in another conversation cannot erase the original failure.

The review loop and clean-copy checks use the same command outcome classifier. Preserve runner startup errors through redaction, storage and conversation forks. Never infer a startup failure from child output. Record unavailable commit inspection separately and stop before running the command. Treat explicit empty-suite summaries as incomplete, including when resolving an earlier failure. Guard chat reloads before and after database reads. If the UI detaches, save a completed check only against the original conversation, project and revision. A clean-copy check requires a user-entered command. Export regular files from the exact local Git commit with replacement objects disabled. Reject unsafe paths, links, submodules and oversized exports. Recheck the active conversation and revision before execution. Use the application command runner in the temporary directory with a 120-second limit. The command inherits user privileges. Do not automatically run code from the request. Keep separate command fingerprints for passed, failed, blocked and incomplete outcomes per commit. Record an outcome only for a command that started. Validate the command in the dialog, and record nothing when the runner refuses it, the program is missing or the commit cannot be exported, because no retry of that command could ever pass. Show the latest attempt separately from the aggregate. Only a successful retry of the matching command clears its failure. Keep legacy failures without command fingerprints outstanding across ordinary retries. Only explicit, successful revalidation for the same commit clears the unidentified result. Preserve known failures separately. For a verified snapshot, persist the project identity and outstanding fingerprints independently of the chat. Offer an explicit retry when the original conversation is deleted or its saved loop now owns a different publication. Compare both the current loop record and the original blocker when clearing evidence. Check the project, head and fingerprint before execution and compare the saved evidence again before removing the matching failure. Never save commands or output in the blocker table. Remote status is a separate observation and a changed head requires another review.

For model requests, compare read results after permission checks and redaction. Keep the first matching read in the fitted context and shorten subsequent identical copies. Preserve actual tool outcomes and full saved history. Track changed results separately. Across fix rounds reuse the stable reviewer prompt and tool definitions, prioritize new patches and files tied to open or disputed findings, and keep cumulative patches accessible by path. Persist an independent manifest of cumulative patch fingerprints along with the delivery record for a valid verdict. Track old rename paths separately for comparison with the approved file set. Count renamed patches once and retain deletions and withheld template summaries. Require an exact manifest match for complete or partial delivery. Missing or inconsistent manifests require a fresh review even when partial coverage is permitted. Prioritize partial, changed and previously unrecorded patches on the next round. Older snapshots start with unknown coverage. Report complete, partial and omitted text patches separately from locally validated templates, unreadable paths, withheld files and binary or oversized changes. Bind non-text markers to the snapshot entries and rename source. Never count the text of a withholding notice as delivered content. For an otherwise clean approval with unused tool rounds, ask once for missing patches within the existing budget. Discard the earlier approval when requesting additional evidence. A missing or malformed updated verdict pauses the review. Use the repository coverage preference for both loop and standalone merge confirmations. The Individual preset allows explicit confirmation of partial coverage. Team and Fork require complete coverage by default. Changing the checkout workflow keeps the existing destination rules.

Use the shared publication eligibility check before loop merge, auto-merge, default-branch push and release. Apply checkout permissions to direct pushes and destination rules to partial coverage. Verify the actual committed snapshot again before pushing. Local commits and feature branches remain available for review. Direct pushes require independent approval, current requirements and the configured security and verification checks. Releases require complete coverage, completed security verification and passing local checks. Before the release handoff, verify tracked instructions, checkout identity, default branch, exact commit and Git status including untracked files and dirty submodules. A failed preflight leaves the release available for retry after cleanup.

Bind confirmations to the local evidence shown in the preview. Recheck that evidence after asynchronous work. When a clean-copy result changes, refresh the visible report, merge controls, repository policy preview and publication actions for the same conversation and commit. Reopening the chat may restore a release offer only for the original matching checkout. Existing request updates keep their own verified source and target checks.

Keep the reviewer dialog open while polling. Disable preview during refresh and revalidate against fresh status before accepting. Preserve typed handles and use the latest verified reviewer assignments. Strip optional leading @ signs and deduplicate case-insensitively before applying the 15-person limit. Require a new preview after a revision or account change.

###### Setup directories

A known directory determines where to look for a relative input. For example, after `cd api`, a heredoc that opens `.env.example` requires `api/.env.example` only. The scanner resolves paths without opening the referenced files.

| Context | Directory used for the input |
|---|---|
| Shell | A literal `cd` or `pushd` changes the directory for later commands, substitutions and heredocs. A matching `popd` or the end of a parenthesized subshell restores the previous directory. |
| Python | `os.chdir` and its import aliases affect later reads and subprocesses on the same execution path. A subprocess’s `cwd` applies only to that invocation. |
| GitHub Actions | A step’s `working-directory` takes precedence over the job default, which takes precedence over the workflow default. |
| GitLab CI | A job’s `before_script` and `script` run in one shell. A job may inherit a default setup script. `after_script` starts separately. |
| Docker | A named parent stage passes its working directory to a child stage. A literal `COPY . /app` lets the scanner map `WORKDIR /app/api` to `api` in the checkout. Local `COPY`, `ADD` and bind-mount sources use the build context. |

When the directory is unknown, the scanner checks the remaining literal suffix at a folder boundary. For example, `${ROOT}/${SERVICE}/api/.env.example` matches `api/.env.example` and `services/api/.env.example`. It cannot match `notapi/.env.example`. This conservative rule can flag several files if they share the same suffix. Shell commands are inspected statically, so conditional directory changes, arbitrary expansion and image layouts without a known context mapping may require manual verification.

###### Supported Python syntax in setup heredocs

The publication check statically inspects Python blocks in shell scripts and Dockerfiles. It never runs a project’s Python code. A checked result covers the literal dependencies the scanner could identify. Use clean-copy verification to check the actual committed project.

| Construct | What the scanner tracks |
|---|---|
| Names and paths | Imports with aliases, literal strings, `Path` constructors, path division, `joinpath` and `os.path.join`. A bound path method keeps its original receiver when a variable is reassigned. |
| Assignments | Simple and annotated assignments, chained assignment, assignment expressions (`:=`), tuple and list unpacking with a starred target, and updates to file creation flags. The scanner captures the right side before assigning the targets. |
| File access | Built-in and common library `open` calls, `os.open`, common path reads and writes, copy and move operations, file metadata checks, dotenv readers and `fileinput`. A source must exist. A destination that the operation can create may be absent. |
| Commands | Literal argument lists and tuples, direct list aliases, integer item replacement, `append`, `extend`, `+=`, `insert`, `pop`, `clear`, `reverse` and literal `remove`. In a simple three-argument `cp` or `mv` command, the last argument is the destination even when the source is dynamic. Options and wrappers can require more conservative handling. |
| Choices | `if`, `elif`, `else`, conditional assignments and direct conditional call arguments. A shared name and its negation preserve the relationship between a path and its mode until the name is rebound. Conditions involving separate calls may produce independent alternatives. |
| Repetition | Literal lists and tuples and simple integer `range` calls are visited in order. Unknown iterables include a zero-iteration path. For dynamic loops the scanner explores distinct states until they repeat or reach a limit. `break` skips the loop’s `else` and `continue` advances to the next iteration. |
| Control flow | Function, class and `with` bodies use the same statement budget. Normal completion, `return`, `raise`, `break` and `continue` travel separately through `try`, handlers, `else` and `finally`. Cleanup runs before the enclosing block sees an exit. A new exit in cleanup supersedes the pending one. Exception types and exception groups are approximated conservatively. |

**File roles.** The scanner requires existing inputs for `r`, `r+` and unknown modes. Creation modes including `w+`, `a+` and `x+` can start without a file. For `os.open`, every possible flag combination must guarantee `O_CREAT` to classify the path as an output. Metadata operations such as `shutil.copystat` need both files to exist. Printing a path only displays its name. A read nested inside a print expression still requires the input.

In this example, a clean copy needs `defaults.txt`. The template can be absent.

```python
import shutil

def prepare(generate):
    with open("api/.env.example" if generate else "defaults.txt", "w" if generate else "r") as stream:
        print(stream.name)
    shutil.copy("defaults.txt", "api/.env.example")
```

The first call reads `defaults.txt` when `generate` is false. It only uses the template in write mode. The second call always reads `defaults.txt`.

**Parsing fallback.** If shell interpolation prevents parsing, the scanner retries with inert placeholders for simple variables, defaults and arithmetic. It attempts to recover legacy print expressions and preserve multiline calls as logical statements. A literal scan covers remaining broken statements. A broken reference to a known template binding or an unresolved template directory on a read leaves inspection incomplete.

**Limits.** The scanner allows 64 distinct states at a join, 65,536 work steps per block of Python input and 4,096 items in a tracked literal or updated collection. Statements, loop advances and nested conditional alternatives consume work. On budget exhaustion, an unsupported `match` statement, or an unresolved tracked-list index or extension, the scanner stops following values and reads the block flat instead. In that reading every template literal outside a bare `print` call is a required input, including one the script only writes, and the scanner parses command text only in a recognized launcher’s command argument. Spaces in a filename stay intact. A template joined to an unknown expression leaves inspection incomplete. It also reports **Inspection incomplete** for control flow it cannot safely recover from malformed source. Saved results from older scanner versions require a fresh inspection.

**Scope.** The scanner does not simulate Python imports, invoke user functions, resolve arbitrary environment values, or model all side effects of comprehensions, nested containers, custom iterators, context managers and dynamically constructed code. It inspects function bodies in isolation, with each parameter holding its default value when it has one. The scanner conservatively requires template literals passed to local functions or methods, returned from functions, kept on a class or instance, used as a comprehension source or bound at module level below a function that reads them. A separate write to the same path cannot cancel this read. A relative `os.symlink` target resolves from the link’s parent directory. For example, `os.symlink('.env.example', 'api/.env')` requires `api/.env.example`. Dynamic behavior can produce extra warnings or hide a dependency. Prefer explicit file arguments and simple branches in setup scripts.

#### Phase 6 · Remote status and merge

A loop records a commit and a push separately. The original conversation restores the linked request after a push. Reviewing someone else's request remains read-only until the user chooses a separate action. Both paths use the same remote status card. See the [individual, team and fork guide](../../wiki/Chat.md#from-approval-to-merge).

| Situation | Decision |
|---|---|
| Earlier commits outside loop approval, missing history, unknown saved coverage or changed target revision | Require **Review full PR** or **Review full MR** before merging or enabling auto-merge |
| Review and local commit differ, or checks or security coverage are incomplete | Inspect and review the published request separately |
| The PR report lists coverage gaps or an unfinished challenger | Block by default. An explicit project preference permits confirmation of partial AI coverage. Security failures always block |
| Host reports a new head | Require another review. Never transfer approval to a new commit |
| Closed, merged, draft, conflicting, insufficient permission, pending required reviews or unresolved blocking discussions | Disable immediate merge and show the reason |
| No CI reported | State that explicitly. Require a clean host decision and a policy that allows absent CI. For GitLab require explicit null head pipeline and an empty visible pipeline lookup for that SHA |
| CI running | Poll while visible. Auto-merge needs an explicit confirmation and host support |
| Unknown response, transport failure or incomplete data | Disable the action. Never retry a write in the background |

For standalone reviews, save an independent manifest of the complete local diff before evaluating coverage. Include renamed files under their new path, deleted files under the original path and binary or withheld files under the paths shown in the snapshot. Provider counts can be approximate. Require exact agreement between the manifest, fingerprint keys and the union of coverage paths. A missing manifest requires a new review. Apply the same evidence checks to the report, clipboard, GitHub posting, merge and auto-merge. Keep selected findings available with a warning and withhold approval when evidence is missing. Verify a complete secret scan and a completed security review whenever required. Partial coverage confirmation only applies to known gaps. A follow-up reads the entire change when coverage records are missing and repeats security analysis when prior evidence is incomplete.

After verifying the loop commit against its parent, count commits reachable from the parent and absent from the target tip. Persist that count, the published head and the exact target tip. A zero count authorizes only this scope and still requires all normal checks. An unavailable count stays unknown. A full request review starts independently of the loop and uses the standalone merge decision.

The merge dialog shows the full request URL, account, branches, commit IDs, method and CI. The default action cancels. The app obtains a temporary CLI credential, repeats the status read with that credential and compares the result with the preview before issuing a single mutation. It never stores the credential in chat or review state. There is no model tool for merging. The host enforces its rules at the time of the write.

- [GitHub pull request GraphQL API](https://docs.github.com/en/graphql/reference/pulls) supplies the decision, thread status and commit checks. A truncated thread list blocks merging. Allowed repository methods use the [viewer preference](https://docs.github.com/en/graphql/reference/repos) when available. Both mutations specify `expectedHeadOid`.
- [GitLab merge requests](https://docs.gitlab.com/api/merge_requests/#merge-a-merge-request) use `sha`, project squash policy, pipeline identity and the [approvals API](https://docs.gitlab.com/api/merge_request_approvals/). A CLI that cannot provide a host-specific credential or an unavailable approval endpoint requires finishing on the host.
- The provider guards the source commit atomically. The target is rechecked before submission and can still advance afterward. Use host branch protection, required checks and a merge queue where the target must stay current. Native auto-merge follows host policy after submission. The app never overrides policy or uses an administrator bypass.

**Repository policy** keeps the checkout workflow and publication preferences separate from one destination policy. A change of workflow, including automatic recovery from a protected push, cannot replace destination rules. Fork contributors use the upstream rules. A standalone card uses the request URL. Unknown repositories begin with strict Team requirements. The previous active policy remains readable until a new record is saved.

Save the normalized repository name, provider and merge requirements together under a destination key. The saved repository picker supports search, editing and confirmed removal. Removal clears the destination's current and legacy rules and history together. Keep up to ten previous destination configurations locally. Restoring one populates the form and goes through the normal confirmation process. Save rules, history and any checkout edits in a single SQLite statement and update the cache after success. Keep publication and merge controls unavailable during the write. On failure retain edits for retry. Local commit prefix, description, cleanup and direct pushes stay with the checkout and workflow. Recheck cleanup at confirmation and after refreshing the remote state. A saved merge preference applies until the user explicitly chooses a supported method on the card.

Checkout preferences saved under Ask first supply defaults for unconfigured workflows. Direct push permission always comes from the selected workflow. SSH ports remain in transport fingerprints and stay out of the provider path and destination policy key. Each Git snapshot resolves SSH aliases through `ssh -G`. Check `GIT_SSH_COMMAND`, `core.sshCommand`, then `GIT_SSH` in precedence order and honor `GIT_SSH_VARIANT` over `ssh.variant`. Accept OpenSSH by name or in a standard folder, with options that cannot change the host or login. Require native executable paths and reject ambiguous executable names. Accept literal absolute `-F` paths, including paths quoted for spaces. Never expand a tilde after parsing. Before invoking OpenSSH with a custom file, require explicit checkout-local, session-only approval in Repository policy. Bind it to the paths, resolved paths and contents of the complete static Include tree. Support one absolute literal file per Include, at most 64 files, 12 nested levels and 1 MiB total. Block unsupported, missing or changed inputs. Pass private copies of approved bytes with remapped Includes and the selected port to `ssh -G`. For remote discovery, fetch and push, recheck the selected transport against the preview. Give each Git subprocess a temporary remote bound to the expanded URL. Keep credentials out of command arguments and avoid resolving the original remote name or rewriting the expanded URL again. Carry all three transport bindings through fork comparisons, history fetches, synchronization and post-merge updates. Resolve the native OpenSSH executable, including bare names from PATH, to an executable in an approved installation directory. Bind the executable identity, validated options, endpoint and custom configuration digest to that operation. Supply Git with a process-local SSH command using private copies of approved custom files for the subprocess lifetime. Keep fetch, push and fork upstream bindings separate so an HTTPS origin does not inherit its SSH upstream’s trust metadata. Recheck the full resolution result when saving a policy opened without a remote. Reject shell syntax and every other option. Do not execute a configured wrapper to discover its settings. Run the executable a PATH link resolves to, and only from a standard installation, including Homebrew's Cellar and the Nix store. Use the remote's own name for pre-push hooks when possible. Apply a final pair of Git command-line overrides to clear all push URLs, including inherited ones, then set a single temporary token that resolves to the approved URL. Keep the URL out of the arguments. Use a temporary remote name for Git before 2.46 and for remote names containing `=`, which Git's `-c` option treats as a separator. An unsupported command, variant or conflicting port pauses publication. Transport fingerprints cover the original URL and the resolved SSH host, user and port for fetch, push and upstream. Never cache a resolution across snapshots. A failed lookup is a publication problem of its own, never a changed destination. Bindings saved by 0.18.56 hold the fingerprint of the URLs alone. On the first successful checkout validation, pin the resolved transport fingerprint and save it with the loop. A failed lookup leaves the binding untouched. An ordinary local commit can proceed during an SSH outage already shown in the preview if the checkout and approved files still match. PR fixes and remote operations require successful resolution. For an unbound local commit made during an outage, save an unverified marker with a hash of the original fetch, push and fork upstream URLs. Recheck the checkout, branch, commit, approved contents and URL hash before showing the resolved destination. Recheck the transport again on explicit confirmation before saving it. Publication still requires its own preview and confirmation. Ignore only ahead and behind counts when comparing checkout snapshots. Publication still rechecks the remote tips. A self-hosted name with a domain is kept, because its SSH address can be internal.

Show the normalized push repository, current branch and policy destination for a matching checkout. Keep host requirements separate from the local evidence and reviewer checklist. Compare current and proposed decisions on the same revision, including new and resolved blockers. The card and preview select a supported manual choice first, then a supported policy preference, then the host’s first available method. Flag unsupported preferences explicitly.

The overview lists every applicable host, coverage, verification and reviewer-group check. The merge gate evaluates the same checks. Show current and proposed values, including removed groups. Match policy keys, history and card destinations case-insensitively. History describes the transition from each saved configuration to its successor. Compare a version against current settings without editing the form. The Fork preset strengthens verification while keeping saved upstream reviewer groups, provider and method. Publication workflow remains a separate checkout setting. Evaluate proposed rules against the request card's latest status, with explicit refresh and a separate optional CLI login check. An explicit request URL determines the connection check even when the proposed local provider differs. For matching fork checkouts, verify parentage and source write permission before displaying confirmed access. Other probes identify only the hosting account. Resetting a section leaves the other tabs intact. Applying a preset preserves reviewer groups. Removing checks, weakening approval requirements, replacing a reviewer group or allowing incomplete coverage requires separate confirmation. Group labels precede a colon and never count as usernames.

Use the selected provider for local publication, request discovery, recovery, manual links, history fetch and fork synchronization. Explicit links identify the service by request path. Resolve numbered requests and the open list against upstream in fork mode.

Reviewer groups are explicit lists of usernames with at least one qualifying approval per list. Ignore bot and author approvals. When current-revision verification is enabled, count only approvals for that head. Follow GitHub review cursors using the same request ID and source and target revisions. Missing pagination data, repeated cursors, a failed page or more than 100 pages block both merge actions. Count each qualifying account once across pages. Show recent GitHub dismissal reasons. Link to [GitHub CODEOWNERS](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners) or [GitLab CODEOWNERS](https://docs.gitlab.com/user/project/codeowners/) at the target SHA. The app checks file metadata and leaves path matching and enforcement to the host.

For GitLab merging, project default omits the squash override. When the project allows a choice, explicit squash and preserve commits send true and false respectively. Include the MR squash setting in the confirmation snapshot and repeat the read before submission.

The GitLab update endpoint sets reviewer IDs. Require a known list, preview the union, re-read the snapshot before writing and verify the returned set. A concurrent host edit between the read and write remains possible. Never retry ambiguous writes. Keep status polling active while collecting usernames.

The Team preset requires an independent approval of the current commit by default. Compare [GitHub review commits](https://docs.github.com/en/graphql/reference/pulls) with the request head and keep older and unverified approvals separate. [GitLab approval records](https://docs.gitlab.com/api/merge_request_approvals/) without revision evidence cannot satisfy the strict rule. Direct users to the host when a GitHub merge queue is enabled. Show pending or failing check names when supplied.

The policy overview compares local publication permissions and separately evaluates immediate merge and auto-merge using the same eligibility function as the card. A pending check may allow the latter. Show unknown eligibility without a current request snapshot. Label checkout preferences, repository rules on this computer and host protections separately.

Timestamp the Git snapshot, CLI verification and host request evidence. Refresh all repeats applicable reads without saving. Carry edited checkout preferences across destination refreshes within the same checkout and workflow. Ask before dropping unsaved repository rules and never transfer them to a different destination. Recheck the checkout and trust request after SSH confirmation before granting session trust. Expire the connection and fork access result after five minutes. Independently expire open request evidence after five minutes and invalidate it if a connection probe reports another account. Require fresh evidence before enabling merge or auto-merge again. Show the destination, account, provider and workflow together. Display current publication actions only for matching, enabled, unexpired previews in the active conversation.

Chat, protected-branch recovery and the policy overview share a publication status record. It tracks the offered routes, checkout and workflow, approved paths, creation time and blockers. The overview reads that record independently of button visibility. Compare the selected file fingerprints off the UI thread on opening, during local checks and on explicit refresh. Before showing confirmation, reserve the operation and re-read the checkout and approved paths off the UI thread. Reject a superseded preview. Recheck the files before committing. When refreshing an expired preview, carry forward only explicitly included templates whose approved fingerprints and current contents still match. Never submit the refreshed action automatically. Recovery verifies the existing commit and never stages later worktree edits.

For **Fix these** on a fork, retain the PR source binding and a separate upstream checkout snapshot. The latter must match the request destination and preserve the source branch, revision and remote identity. Use the upstream snapshot for policy comparisons. A missing or mismatched upstream permits only local commit. Verify both snapshots again after confirmation, before commit and before push, using the new head after committing. Retain the confirmed upstream identity for post-merge operations. Show the source, policy destination, local origin of the rules and recovery guidance for unavailable actions.

Retire the previous publication row as a unit, including shortcuts and secondary actions. A refresh may carry forward only explicitly selected templates from the same active loop after comparing both the approval record and local contents. Apply this to policy saves as well as expiry and manual refresh. Discard background previews superseded by a newer preview or an action selection.

For multiple current request cards matching the policy repository, offer an explicit selector keyed to the card and revision. Preserve policy edits across selections. A newly selected card supplies its own snapshot, provider and recovery links. Discard connection results from an earlier selection. Request links open the host for checks and reviewers. Full review starts a fresh review. Refreshing the publication destination never submits a Git operation.

A CLI probe applies to all current request cards on the same provider and host. A failed probe invalidates pending reads as well as displayed evidence. A successful probe discards mismatched account evidence, including responses that arrive after the probe. Other hosts and providers retain their own evidence.

A failed login probe invalidates request evidence, including in-flight status reads started before the failure. Show the reason and require a new request read to enable merge actions.

Pin numbered GitHub requests and lists to the resolved repository in Automatic mode too. Reject unresolved, ambiguous or unsupported destinations with a diagnostic and accept an explicit request link. Use the same action labels for protected push recovery and ordinary publication, including manual host handoff.

Both synchronization paths recheck the local checkout after provider calls, confirm the branch and starting tip before fast-forwarding, and verify the resulting branch, tip and working tree before reporting success. Check checkout identity locally every five seconds while the dialog is visible and again at save time. Require an explicit refresh after branch, commit or transport drift, and reopen for a new destination or workflow.

Parse Git transports separately from stored repository identities. A bare relative path such as `vendor/team/app.git` has no provider identity. Retain the original transport fingerprint for Git-only operations.

Only a completed provider lookup can establish that a published feature branch has no open request. When the provider cannot be identified, keep raw Git URLs out of previews and recovery records. In Automatic mode, Bitbucket and Codeberg use Git only. A custom GitHub host requires a verified CLI login for automatic identification. An explicit GitHub or GitLab selection retains manual request handoff when the CLI is unavailable. Offer Git-only publication with explicit risk acknowledgement for an existing feature branch. Never start request creation or recovery for an unidentified repository.

Bind fork synchronization to fingerprints of the original fetch, push and upstream URLs. Recheck them before and after each history fetch, before pushing and before updating the local branch, including when the web repository name is unchanged. After a post-merge fork push, accept only the expected source tip advance. Recheck the original local branch, commit, worktree and destinations before switching, then verify the selected branch again before fast-forwarding.

Fork sync before work accepts only a clean matching default branch and a verified fork. Recheck the preview, fetch the exact upstream branch into its tracking reference, require both the local and fork heads to be ancestors and use an exact-tip lease. Refresh Source Control after updates. Only individual mode permits direct default pushes. The Team preset requires passing remote CI by default. The optional independent approval rule excludes the author. Both actions recheck project preferences at confirmation. The receipt shows the provider merge commit when available.

After a confirmed merge, optional follow-up actions verify the original published checkout, clean working tree, branch tips and remote identities. Preview and recheck before each operation. Updating uses fast-forward only. Fork sync pushes only to the verified fork under a lease. Local deletion requires the exact published feature tip to be an ancestor of the checked-out default and uses non-forced Git deletion. A standalone review has no local cleanup authority.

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
- **“Fixed” needs proof.** Accept a verified removal or an exact citation
  containing changed code. The second model must agree on quoted fixes and on
  removals of medium or higher severity (all severities at Deep). Quick can
  confirm only removals. Otherwise the finding stays under *can't tell*.
- **Check the citation itself.** Locate the exact excerpt in the current
  file. Read from the start of the file to track block comments, but count
  only code inside the cited lines. A comment ending in the quote or a new
  guard outside it cannot establish a fix.
- **Preserve the original comment context.** Before closing the private
  snapshot, save the normalized code from the verified span alongside the
  exact quote. Keep both across unresolved retries. Only the exact quote
  can relocate a draft or selection. If a quote starts inside a block
  comment, deleting that comment leaves the code available for matching
  after a move. A comment-only span cannot prove code removal. For older
  records missing the normalized span, even a plain line with no delimiters
  can come from inside a block comment. For non-Python files, keep removal
  unverified in that case. An independently supported code change can still
  qualify.
- **Keep continued Python strings in context.** Mark spans normalized from
  the full source file when saving a finding. Reuse that result on retries,
  including an empty result. If the quote ends halfway through a continued
  string, only the complete statements in the span can support removal.
  For older records without that marker, check Python tokens before using
  the excerpt or its cached comparison. An excerpt may start inside a
  string and continue over several physical lines. Until the tokenizer
  emits its first `NEWLINE`, treat a comment containing a quote mark or
  ending in a backslash as ambiguous. A hash inside the original string
  can hide the continuation backslash, so the tokenizer may report the
  end of the statement before a second hash hides the closing quote.
  Keep removal unverified across retries in either case, or if the
  excerpt has an unmatched quote or incomplete continuation. Comments
  on later statements do not trigger this rule.
  Current reviews use the saved full-file context.
- **Require a readable baseline.** Compare against the original file and any
  different destination at the last verified revision. For a destination
  newly included in the diff, compare against its merge-base contents.
  Only a genuinely added file can omit that comparison. An empty file is a
  valid baseline. A binary, oversized or otherwise unreadable earlier file
  leaves the citation unverified, including after a saved retry.
  Git LFS pointers describe content that the snapshot does not contain.
  Exclude them from current citations, merge-base comparisons and saved
  evidence fingerprints. This includes the current v1 header and the
  [Hawser and Git Media aliases](https://github.com/git-lfs/git-lfs/blob/main/lfs/pointer.go).
  The snapshot, evidence index and GitLab change counts use one check for
  pointers under 1,024 bytes. It requires an exact version line, valid
  optional extensions with distinct priorities, a SHA-256 object ID and
  a nonnegative size within the signed 64-bit range. Apply the byte limit
  before ignoring trailing whitespace, including blank LF and CRLF lines.
  A URL prefix, an incomplete example or extra prose after the size field
  stays reviewable as text. The reviewer does not download LFS objects.
  The intermediate v5 fingerprint index could record padded pointers as
  code. Use v6 fingerprints for new comparisons and discard incompatible
  indexes when carrying evidence into a retry. Keep drafts, selections
  and verified quotes. Independent removal checks remain available.
- **Ignore wrapping and spacing.** Store keyed fingerprints of code tokens
  and neighboring token pairs, including pairs across line breaks. A quote
  must show a new token or a new pairing within a line of code. Splitting a
  call across lines or joining it again cannot supply that evidence.
  For Python, ignore explicit backslash continuations before LF or CRLF.
  Use Python tokenization to join escaped newlines inside non-raw strings,
  including byte strings and formatted text. Preserve significant spaces,
  escaped backslashes and raw string contents. A citation must include all
  physical lines of a continued literal to use it as evidence. Subsequent
  line numbers stay intact. A new guard in the quote can qualify. The models still assess whether the change
  addresses the finding. Moves and citations share the same comparison
  rules for comments, punctuation and quoted strings. Spaces inside
  single-line strings and Python floor division stay visible. Multiline
  literals, unusual syntax and edits that reuse existing token pairs can
  require manual review.
- **Keep the comparison private and bounded.** Fingerprints come from
  redacted text and stay out of prompts and reports. Each snapshot has a
  50,000-entry limit including key identifiers. Discard incomplete file
  indexes. Keep up to another 50,000 entries for outstanding revisions,
  prioritizing the findings' original file versions on retry. Missing
  history, incompatible fingerprint formats or a changed key cannot prove
  a citation is new. Independently verified removal remains available.
- **Check for moves before accepting removal.** Search changed destinations
  for exact, approximate and comment-insensitive matches, including in the
  original file. Compare the cited occurrence itself even when another
  occurrence is an exact match. An inserted comment or reindentation alone
  cannot resolve a finding. If a possible destination changed since the last
  verified revision and is skipped, unreadable or has hidden code, removal
  remains unverified across retries. Unchanged private files and deleted
  paths do not block removal. A separately verified citation can still
  establish a fix with the second model's agreement. Only verified evidence
  can relocate a draft or checkbox choice. If the original still exists,
  keep its choices there.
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
- An incomplete security pass requires the full applicable scope on the next review. Only verified batches with matching inputs may carry over.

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
