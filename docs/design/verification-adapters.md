# Shared framework verification

The [framework guide](../../wiki/Chat.md#framework-verification) lists
supported commands. A project may use multiple adapters. Dispatch uses
the runner of each check, with no global project type.

- `core/review/verification_adapters.py` maps runner names and phrases to
  framework-specific full-suite forms. Unknown arguments keep exact
  matching. The local requirement fingerprint is deliberately narrower
  than retry coverage. It never replaces a real failed command.
- `execution_checks.py` resolves environment wrappers and Compose services,
  binds the working directory and container identity, and retains the
  original command fingerprint. Approval policy remains in Agent mode
  and the sandbox. Adapters never execute commands.
- `plan_verification.py` checks both the declared command and every
  inferred requirement against fresh evidence. The same runner phrases
  drive automatic recovery. Existing serialized exact checks stay exact.
- `loop_verification.runner_results` extracts facts from complete output
  before truncation. Python and PHP retain their existing summary parsers.
  Node.js, Java, Go and .NET add runner-specific results. Review checks
  and clean-copy verification select facts by runner. Exit failures take
  precedence, and native summaries cannot create a passing process result.

## Routing and evidence in Loop

The [chat guide](../../wiki/Chat.md#what-happens-when-loop-is-on) describes
how a fresh message selects a workflow. The shared classifier in
`core/review/task_routing.py` runs on the instruction before attachments.
Pending answers, slash commands and queued corrections keep their existing
owners. The classifier grants no permissions.

- A standalone directory lookup returns the project root locally. During a
  build, successful `pwd` and `git rev-parse --show-toplevel` results can
  corroborate the builder's answer. The reviewer gets a statement of
  agreement with the local root. These observations supply no test credit.
- An inspection permits project and Git reads. Both the offered tools and
  dispatch enforce this limit. The local user-message origin records
  `user:inspect` or `user:directory` through SQLite and transcript revisions.
  Regeneration uses the initiating user turn even if a tool replied last.
  A review request retains the audit-first
  choice. Ordinary changes retain the build and review workflow.
- A standalone test request runs against the working snapshot. The builder
  has verification-only permissions. Plan's request parser recognizes
  runner flags, quoted selectors and literal test commands. A separate
  instruction to modify files still selects the build route. Persist
  `test_instruction` before adding attachments. Older loops recover the
  instruction up to the first text, image or binary attachment marker.
  `test_launch` calls Plan's preflight
  before approval and again at dispatch. `test_request_gap` applies Plan's
  completion rules to current passing checks. A narrower run cannot finish a
  full-suite request. Saved build settings and the report's separate **Run
  verification** action keep their original scope.
- When all active requirements are assessed as unverified, display passing
  checks separately and cap the report at level 2. An approval verdict alone
  cannot settle this case or unlock a waiver of outstanding checks. Pause for
  clarification. Preserve the existing rules for confirmed rows, explicit
  user decisions, audits and partially verified checklists. The review baseline
  controls patch scope. The initial working snapshot and pre-existing paths
  identify earlier work even for commit-relative reviews.
- Persist a digest of the snapshot, outstanding evidence, blockers, check
  outcomes, local observations and answer count. Consecutive identical
  gaps can pause the fix cycle for clarification. A new answer or changed
  evidence resets the stale round count for that gap. Include the pending
  clarification and its images in the next builder turn, even when the
  preceding review finished. Ask before extending the configured round
  limit and respect the hard cap. Security decisions, audit selection and
  disagreements retain their own rules.

`tests/routing_cases.py` supplies the same requests to the core and desktop
tests. Each test request has an allowed command and a competing command.
Exercise both at approval, dispatch, completion and saved-state recovery.
The desktop integration tests also run real passing and failing pytest
projects through the shell tool in temporary Git checkouts.

## Guided commit verification

The **Verify local commit** and **Verify published commit** dialogs build
a local plan from a read-only inspection of the requested Git tree. The
preview exports blobs through `published.clean_workspace` and reads bounded
manifest data without running project code. No checkout, credentials,
provider calls or current working-tree dependencies are needed for discovery.

- **Discovery.** `guided_verification.discover` inspects package roots up to
  four levels down. A nested Python test folder or project already covered
  by a .NET solution should not automatically launch a second suite. For
  Node.js, select the declared manager or a consistent lockfile. Conflicting
  managers require a custom command. Limit automatic suggestions in large
  repositories. Command templates use known script names, never script
  bodies. Earlier passing checks can select a known command only through
  a matching execution identity for the same folder and current snapshot.
  Use `npm_settings.workspace_patterns` for both guided discovery and
  workspace evidence. Apply exclusions according to the package manager.
  For npm, an explicit exclusion such as `!packages/tool` survives a later
  `packages/*` declaration. A later literal `packages/tool` restores it.
  Resolve exclusions before expanding brace lists. Keep ordered matching
  for pnpm and Yarn. An empty npm workspace list leaves the root and
  independent nested packages eligible for separate setup. A member with
  an empty list of its own still inherits the enclosing install. Discovery
  and settings resolution use `npm_settings.workspace_owner` to find the
  nearest matching ancestor. Traverse scope
  folders such as `packages/@acme/web` within the same depth limit. The owner supplies
  the manager and lockfile. Member commands keep their own directory.
  One install supports all members and appears at the lowest level that
  requires it. A conflict or unreadable declaration stops automatic
  selection for affected packages. A missing package.json is valid for a
  pnpm workspace. Invalid JSON, a non-object manifest, a read failure or
  a file over 512 KiB establishes an unknown owner. Suppress automatic
  Node.js choices in that subtree without affecting sibling projects.
  Host and Compose Python detection share
  the same test-file and pytest configuration checks. Isolate malformed
  configuration so that independent detectors can continue.
- **Selection.** Quick, Recommended and Full progressively include eligible
  checks. The operator sees commands, relative folders and prerequisite
  steps. The app disables unavailable tools and dependent steps. Adding a
  custom command keeps the existing command policy. Selection and acceptance
  never imply permission for a future run.
- **Prerequisites.** `verification_environment.Inputs` carries names and
  service requirements. Discovery reads bounded examples in detected
  projects and reports blank settings and common database markers as hints.
  Direct Compose required substitutions, literal Django environment lookups
  and a conventional Laravel application key can drive setup choices.
  Dynamic project code is never evaluated for discovery. Environment checks
  are advisory because the application can supply defaults at startup.
  Keep required names, values available from a template and optional
  credential references separate. A supplied placeholder affects the
  missing-input warning only. Explicit generation overrides inherited and
  example values for recognized references, including Compose defaults.
  Compose discovery reads bounded YAML documents as a graph. It visits
  each node once per scope, including aliases and merge keys, without
  expanding a duplicated subtree. Read substitutions from scalar values
  so quoted and multiline values retain literal `#` characters. Bare list
  entries and null mapping values can inherit host credentials. Include
  these in optional generation. Leave explicit assignments, including
  empty strings, alone. Warn in both discovery and retry when external
  inputs, unsupported tags or unreadable manifests limit coverage. In Django
  assignments, literal `os.getenv` and `os.environ.get` lookups contribute
  optional names from the credential allowlist. A direct `os.environ[key]`
  lookup stays required through chained calls such as `.strip()`. Nested
  conditional lookups outside database settings are eligible for generation
  without causing a missing-settings warning.
- **Temporary inputs.** Generate per-run, per-directory values only on
  explicit selection. Supported names are `DJANGO_SECRET_KEY`, `SECRET_KEY`,
  `POSTGRES_PASSWORD` and a base64-encoded 32-byte `APP_KEY`. Supply values
  through child environments, including the matching Compose cleanup.
  Keep values out of argv, project files, prompts and persisted outcomes.
  Installers and custom commands inherit the ordinary environment.
- **Disposable database.** For Django's single default PostgreSQL connection,
  require literal mappings to `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_HOST`,
  `POSTGRES_PORT` and `POSTGRES_PASSWORD`, and a single supported official
  image tag in a nearby Compose manifest. A separate opt-in starts that
  local image with `--pull=never`, no project mounts and an ephemeral
  loopback port. The disposable database helper removes inherited `DOCKER_*`
  variables and supplies an explicit local `--host` for every operation.
  Use the native Docker named pipe on Windows and `/var/run/docker.sock`
  on Unix. Check the daemon ID before creation, reuse and cleanup. Abort
  on a missing or changed ID and report any unconfirmed cleanup. Ordinary
  Compose checks retain their existing Docker configuration. Check readiness
  before launching tests. Reject extra writes and aliases to `DATABASES`.
  Recheck the literal configuration after installation. Django configuration
  checks and tests share one database per folder in a run. Before launching
  Python, the parent fingerprints the database name, user, random password,
  host and port together. The temporary settings module checks the child
  environment against that fingerprint before and after importing project
  settings. The child pins libpq's `PGHOSTADDR`, `PGHOST`, `PGPORT`,
  `PGDATABASE` and `PGUSER` to this connection. It omits inherited
  `PGSERVICE`, `PGSERVICEFILE`, `PGPASSWORD` and `PGPASSFILE`. The guard
  checks these driver settings along with the effective Django connection,
  engine and allowed options.
  Only successful validation writes the confirmation marker. The module
  contains no credential values. Report recognized missing inputs before
  falling back to a generic unconfirmed destination message. A missing
  confirmation can never count as a pass. Abort on setup failure and
  clean up on exit, cancellation and project switches. Dynamic settings or test code can
  override configuration. Only run trusted projects.
- **Execution.** Recheck the owner, commit and approved paths before running.
  Export a fresh copy once for all selected steps. Use the shared sandbox
  and `published.run_in_copy` for each 120-second command.
  `execution_plan` orders the preview and the actual dispatch. It checks
  for duplicate identities, cycles and dependencies that would invert
  the order of Compose, generated host checks and custom commands.
  Run setup before dependents, skip dependents of a failed prerequisite and continue
  independent work. Recheck ownership and cancellation between steps.
  The same result classifier handles guided checks and custom commands.
  Shared failure diagnosis covers every runner and custom commands. Only
  fixed guidance and recognized setting names reach the screen. A failed
  prerequisite blocks dependent rows without manufacturing test evidence.
  Consult structured runner failures and assertion markers before scanning
  log text for missing settings, dependency or connectivity hints. The
  same priority applies to custom commands and clipped output.
  Completion counts include blocked and skipped rows. A cleanup warning
  prevents an all-clear heading.
- **Retry preview.** Build the transitive closure of failed, incomplete
  and blocked steps over the original execution plan. Restore ordering,
  workspace identity and dependencies, drop temporary setup consent and
  require confirmation. A new copy and the usual publication guards apply.
  Recheck orphaned PR failures against the current stored fingerprints at
  dispatch. Only matching passes can resolve those failures.
  Preserve project advisories on the checks that produced them. Persist
  selected transitive dependents as blocked with a failed prerequisite in
  the same save. `blocked_by_setup` applies the same dependency rule to
  the progress display and retry preview when the user stops during an
  installer. The shared `_Verification` handler coordinates guided batches,
  custom checks and legacy revalidation. Cancellation during workspace or
  database preparation creates no new obligation. After dispatch, interrupting
  a command records an incomplete attempt. Once a command finishes, shield
  its single result write from cancellation and allow up to two seconds to
  finish that write during shutdown. Use the reconciled outcome for progress
  and retry before propagating cancellation. An unconfirmed save keeps a
  known failure visible and makes an apparent pass incomplete. Unrelated
  skipped work creates no obligation.
  `published.RetryPlan` carries ordered prerequisites and minimum isolation
  by fingerprint for live loops and SQLite recovery rows. Old records
  default to ordinary execution. A damaged isolation value blocks recovery.
  Require fresh consent for every previously selected option in preview
  and at dispatch, and compare the actual run again before recording a
  pass. Typing the same command manually cannot replace an isolated check.
  For generated Playwright launches, resolve the installed binary after
  setup from the member up to its declared owner. Keep the member working
  directory and the original command fingerprint. Reject targets outside
  that workspace. Missing or unusable launchers make the post-install
  check incomplete. Never search PATH or substitute npx for this step.
- **Containers.** Pin the selected Compose files and assign a random
  project ID per folder and session. Offer one-off builds only for a
  supported service with a local Dockerfile and project-scoped resources.
  Reject shared names, outside build contexts, explicit host mounts,
  unsupported service options and ambiguous overrides for automatic
  launches. Validate build field types before constructing paths and
  reuse the Dockerfile stage resolver. Skip automatic service tests for
  unknown stages or a nonempty effective entrypoint, including one
  inherited from a local stage.
  Attempt `down --volumes --remove-orphans --rmi local` for the
  generated project before host setup and on early termination. Surface
  cleanup failures to the operator. This is not OS-level isolation.
- **Evidence.** The root fingerprint retains the original command convention.
  For a subproject, hash the relative directory, a NUL separator and the
  command. Fingerprint the stable Compose template before substituting
  the session ID. Distinct failures remain outstanding across sessions.
  The report keeps clean-copy checks separate from remote CI and the
  original review. An unstarted step cannot clear a blocker.
  For Compose tests, `RunnerResults.confirms_compose_test` requires a
  positive result from the shared runner classifier. Django and pytest
  summaries must match the requested runner's own lines before clipping.
  Docker build progress, quiet exits and zero tests cannot clear a failure.
  Use the functional or browser mode even when the command classifier
  assigns a different kind to the underlying executable. A Compose smoke
  check can also prove execution with a whole-line `PASS functional`
  marker. A runtime-only marker cannot prove a functional workflow.
  `extract_playwright` separates complete JSON reports from surrounding
  process output before clipping. Ignore titles, traces and captured logs
  inside reports. Preserve independent failures and smoke assertions before
  and after them, including npm lifecycle output. In `RunnerResults.for_command`,
  a nonzero exit, harness failure or failed structured runner summary takes
  precedence over a passing Playwright report, in either output order.
  Apply the same rule in plan steps, review loops and clean copies. Count expected
  results and successful retries (flaky), exclude skips and reject
  unexpected results or global errors. Preserve a nonzero process exit.
  Pair each unittest total with its own skipped count before bounding
  process output. Plans, review checks and clean copies use the remaining
  executed count. An all-skipped run provides no passing evidence.
- **Recovery.** If the original chat is gone, intersect suggestions with
  the locally stored project and revision fingerprints. Include only
  matching checks and the prerequisites they need. Re-read those fingerprints
  at dispatch. Clear only matching successful results. Unidentified legacy
  failures retain their separate explicit replacement confirmation.
  `setup_links` records ordered, transitive dependencies for generated
  and custom commands. Custom checks link to preceding recognized setup in
  their folder and tool family, including Node, npx and local package
  binaries. Explicit package managers retain their own installer identity.
  `execution_checks.local_execution` resolves the launch directory after
  supported `env -C` or `--chdir` changes separately from the package
  selected by npm's `--prefix`. Pass the clean-copy root and the relative
  working directory to configuration resolution so it can find workspace
  settings without leaving the snapshot. Apply the prefix once relative to
  that launch directory. Ignore script arguments after `--` for this
  decision. Bind to the effective package or a declared member of the
  generated installer. Reject ambiguous or out-of-project paths for this
  match. Containers cannot inherit host setup by matching an executable.
  Keep the original directory and entire command in the fingerprint.
  `npm_settings.is_install` recognizes project installs with supported
  npm options, including offline mode, audit and funding switches, script
  settings, dependency selection and cache paths. A named dependency,
  unknown switch, help request or dry run cannot authorize an installer.
  Recovery requires the exact fingerprint even for reporting options.
  Store those edges as command fingerprints in `setup_links`
  and the SQLite recovery record. The older fingerprint list remains
  readable. Reconstruct known commands from the committed project or
  supported installer templates, require the user to re-enter custom text
  and check setup fingerprints again at dispatch. `restore_order` merges
  saved ordering constraints before displaying installers, including a
  matching installer the user has re-entered. Keep manual commands in the
  order the user entered them during a new run. `missing_setup` verifies
  the saved sequence against the actual dependencies of each retry.
  Retyping a command cannot remove its recorded prerequisites. All must
  succeed in the same copy before the dependent runs. A setup pass alone
  cannot clear the dependent check.
  `execution_checks.pending_goals` reconciles explicit smoke assertions
  in review checks and clean copies. Retain the union of failures across
  attempts until one successful run proves them all. Apply that decision
  before updating progress, dispatching dependents or removing a blocker.
  Store only the assertion names against outstanding command fingerprints
  in `verification_goals` and SQLite recovery data for that revision.
  Legacy records without assertion data keep their existing retry rules.
  Damaged assertion data leaves the affected check incomplete and reports
  that the saved evidence is unreadable.
  For deleted chats, expose one saved prerequisite sequence per command
  at a time, in stable origin order. Validate it against the selected
  steps at dispatch. Compare the sequence again in SQLite before updating
  each matching record. Evaluate assertions separately for each origin.
  A different setup order stays pending for the next preview. Existing
  fingerprint-only rows remain recoverable without a schema migration.

The core matrix lives in `tests/core/test_guided_verification.py` and
`tests/core/test_verification_environment.py`. Desktop recovery tests live in
`tests/ui/test_verification_recovery.py`. Desktop
coverage in `tests/ui/test_chat_review_loop.py` includes the real commit
path, cancellation, saved results, retry controls and deleted conversations.

## Result and coverage

For example, a filtered Gradle run can have a result of `passed` and
coverage of `targeted`. A full Maven invocation can have coverage of
`full` and a result of `skipped`. Neither verifies a full-suite request.

`RunnerResults.for_command` checks execution evidence and delegates test
summaries to `RunnerResults.for_test` for the executed tool.
Plan steps and review loops consume that decision through `checks_run`.
Clean-copy verification uses the same decision after checking process
status. Only a started test command has a runner result. A missing tool
or a denied launch keeps its separate recovery reason.

| Saved `test_result` | Meaning for verification |
|---|---|
| `passed` | Positive evidence from the runner. Counts require an unambiguous total. |
| `failed` | A failed process or explicit failure, even if a wrapper returned zero. |
| `empty` | No executable tests were reported. |
| `skipped` | The runner reported skips and no successful execution. |
| `incomplete` | A required summary is missing or a reported total cannot be reconciled. |
| `unknown` | No recognized summary. A quiet zero exit can still satisfy a command that does not require a summary. |

Clean-copy checks map empty, skipped and incomplete results to
`incomplete`. The final `passed` flag in a review also depends on
snapshot freshness and invalidation. A stale pass cannot verify edits.
When one run reports multiple modules, failures take precedence.
Positive results survive empty sibling modules. The parser never adds
per-class and aggregate totals together or counts Go packages as tests.
For Maven it sums each module's bare totals line, and falls back to the
per-class lines only when no totals line is present. The .NET terminal
logger line (`Test summary: total: …`) is read like `Passed!`.
For Go JSON output, individual test events take precedence over package
success when every reported test was skipped.

## How a command earns credit

`verification_adapters.classify` separates three decisions.

1. **Execution eligibility.** `non_execution` identifies known no-op modes
   before a quiet exit can count as success. These include Maven skip
   switches, Gradle dry runs and Go zero counts such as `-count=0` and
   `-count 0`. Plans reject these as verification commands. Review loops
   give them no test credit. Clean-copy verification checks the same
   rules inside supported wrappers and maps a zero exit to `incomplete`.
   A nonzero exit remains a failure. Ordinary setup commands need no
   registered test runner.
2. **Coverage.** `coverage` returns `full`, `targeted` or `unknown` and a
   canonical suite for recognized full runs. Only `full` can satisfy a
   full-suite request. Filtered and uncertain runs keep their target
   fingerprints. A leading Java `clean` task leaves coverage unchanged.
   Go `-short` and .NET `--no-build` stay `unknown` because tests may skip
   themselves or run a stale build.
3. **Execution requirements.** A matching suite key identifies the
   runner and targets. `satisfies_execution` also checks that the actual
   run includes every requested execution option. A race-enabled run can
   cover a plain Go suite. A plain run cannot prove race detection.
   Plans, retries and missing-runner recovery use this same comparison.

| Runner | Required when requested on a full run | Examples of optional differences |
|---|---|---|
| Go | `-race`, `-cover`, positive `-count=N` | `-v`, `-json`, `-failfast`, supported timeouts and parallelism |
| .NET | `-c Name` or `--configuration Name`, `--no-restore` | `--nologo`, supported verbosity values |
| Maven and Gradle | `clean`, `--offline` (also Maven `-o`) | Maven `-B` and `-e`, Gradle `--info` and `--stacktrace` |

Repeated count or configuration options require exact matching. The
rules for exact commands, actual test failures, working directories,
services, container identity, freshness and user approval still apply.

Plan text captures the Java launcher and preserves the argument case.
Maven accepts `-Dtest=Name`, `-pl api,web` and `--projects api,web`
before or after `test`. A comma inside the selection belongs to that
argument. In “Run mvn test -pl api,web, and run npm test”, both commands
are required. Gradle project tasks such as `:app:test` and selectors
such as `--tests Name` and `--tests=Name` are targeted.

Older saved checks can omit both classifications. New records retain
the legacy `full` flag and must agree with it. The optional
`test_scope.execution` list contains only option fingerprints. Missing
fingerprints cannot prove a requested option. Loading rejects malformed
fingerprints, invalid classification values and conflicting coverage.
The extra fields carry no raw arguments, paths or log text.

## Package scripts and plan instructions

`package_script` identifies the package manager's script and arguments.
It shares the boundary between package options and forwarded arguments
with `requires_summary`. The test alias `npm t` maps to `npm test`, while
`npm run t` names a different script. The `run` and `run-script` forms
keep the complete, case-sensitive target such as `test:Unit`. Named
targets stay separate from full runs and from each other.

`PackageScript.canonical` supplies the same argument sequence for inferred
coverage, automatic retries and equivalent generated checks. The npm test
aliases preserve the literal `--` boundary, case, argument order and selectors.
A shared target fingerprint grants no
additional coverage. Declared exact checks and actual failures retain
the original command identity.

`requires_summary` checks for `--if-present` before `--` in the unwrapped
command. A leading `--silent` leaves the script identity intact. If another
option makes the script ambiguous, a quiet exit cannot establish that
an optional test actually ran. For optional npm tests,
`RunnerResults.for_test` maps an unknown result to `incomplete`. A
positive summary captured before output truncation still counts.
Process failures, reported failures and empty suites retain their usual
outcomes. The rule applies to plans, saved review results and clean copies.

`npm_settings.parse` reads npm-owned options on either side of the script.
`package_script` uses those parsed words for the script name and selectors.
`npm_settings.resolve` combines them with the launch environment and files
without invoking npm. The resulting settings drive execution evidence in
`RunnerResults.for_command` for plans, review loops and clean copies.
Precedence and value interpretation both depend on the source.

At dispatch, `prepare_check` captures the requested command, resolved
command and npm settings together. Plans and build loops pass this snapshot
to `checks_run`. Clean-copy verification resolves the same settings in the
exported folder before starting the process. A script that rewrites its
own settings cannot change how its result is judged. Older message histories
without a snapshot still use the available configuration on import.

| Source in precedence order | How the decision is made |
|---|---|
| Command line | The last npm-owned boolean switch before `--` wins. This includes abbreviations such as `--if-pres`. Literal `--if-present=false` and `--no-if-present` disable the option. With npm 10.9.8, `--if-present=0`, `=null` and `=undefined` can still skip a missing script. |
| Launcher and inherited environment | The launcher parser passes prefix assignments, resets and unsets to `Environment.bind`. The inherited value applies when no launcher override is present. A script argument such as `npm_config_if_present=false` after `--` has no effect. |
| Package, user and global files | The first file with a setting decides. Within a file the last scalar above the first section wins. A key declared with `[]` stays a list even when later entries omit the brackets. For settings and environment values, lowercase `false`, `null`, `undefined` and numeric zero (including `0x0`) disable the option. `0_0`, `off`, `no` and `False` enable it. |

For a working directory inside the project, locate the nearest package
and check its ancestors up to the project root for workspace membership.
Read the owning workspace's `.npmrc` for member packages, including runs
from their subdirectories. Support `workspaces` arrays and
`workspaces.packages`, path segments with `*` and `?`, recursive `**`
and exclusions beginning with `!`. Match the relative path directly
without scanning the directory tree. An explicit `--prefix web`, `--prefi web` or `-C web`
selects `web/.npmrc` directly. With `--no-workspaces` or
`--workspaces=false`, stop at the member package, including when the
command starts in a subdirectory.

Load each tier once. A project file can supply `userconfig` or `globalconfig`,
and the user file can supply `globalconfig` if a higher tier has not set it.
Environment overrides and explicit `--userconfig` or `--globalconfig`
take precedence. A switch after `--` belongs to the script. Resolve relative
references from the command's working directory, even when the referring
file is elsewhere. Restrict command and project references to files inside
the project after resolving symlinks. Unresolved settings require execution
evidence. Machine defaults and inherited config paths can be outside the project.

Expand `${TARGET}` once against the launch environment, including assignments,
resets and unsets. Escaped or missing variables remain literal. Expansion
does not invoke a shell.

### Workspace evidence and retries

A workspace selector from `-w`, `--workspace`, `workspace[]`, a scalar
`workspace` setting or `npm_config_workspace` limits what a successful
test verifies. For example, a configured `workspace=web` can supply the
evidence for `npm test -w web`. It cannot verify a full-suite request or
a test of another workspace. Keep the selection in target, script and
suite fingerprints. Bind the result identity to configured selectors so
changing workspace cannot erase an earlier failure. Only hashes of
inherited selectors enter saved check metadata.

For npm, count distinct selected packages at dispatch. A selector can name a
package, its path or a parent directory. For example, with `apps/*` declared,
`-w apps` and `--workspace=./apps` select both `apps/api` and `apps/ui`.
Use that same set for checking package-local shell lookup. Overlapping
selectors count once, and `--include-workspace-root` adds the root.
If a selected package may have skipped execution through a shadowed shell,
an aggregate test count cannot establish that all selected packages ran.

Keep three decisions separate. Match an exact verification against the
requested command and directory (`command_identity`). Match a test scope
against the effective selection, retaining `command_target` for a named
command with no full-suite requirement. Reconcile failures against the
workspace-bound result identity. For example, with `workspace=${TARGET}`,
a successful `npm test` in A satisfies the literal command but cannot prove
full coverage or clear B's failed run, even after save and resume.

For a retry announcement, compare the proposed command's actual targets
with the announced selectors. Parse the original quoted arguments once a
runner is found outside quoted prose. In “I'll run npm run 'test:e2e'” the
apostrophe leaves the script name intact. Preserve alphabetic selectors such as
`jest billing` and recognize container prose such as “inside the container”.
An unrecognized option-led test command cannot silently match another runner.
The aliases `npm t`, `npm tst`, `npm rum test` and `npm urn test` use the
same parser in plan titles, retry descriptions and tool results. A title
requiring a test still needs evidence when there is no separate verification
field. All approval checks continue to use the original command.

For a literal command such as `Run docker compose exec -T frontend npm test`,
keep the container launch with the runner in titles, descriptions and retry
announcements. Use the shared test scope to compare the project, service,
working directory and targets. A passing host command or a command in
another service cannot satisfy this step. A retry batch must match in both
directions. Every announced runner needs a corresponding tool call, and
every proposed call must match an announced runner when any are named.
An opening location applies to the list unless a clause supplies its own.
The original request still constrains every call.

Unresolved prefixes, unsupported workspace patterns such as brace expansion,
and unreadable or oversized manifests require execution evidence. Container
checks use the available host settings. They cannot inspect the container's
private npm configuration.

### Settings file syntax and help output

In a settings file a byte-order mark is skipped. Check whole-value
quoting before stripping unescaped comments from keys and values. In npm
10.9.8, `if-present="false" # note` enables skipping while
`if-present=false # note` disables it. A bare key before a comment enables it, as does the list form
`if-present[]=`. The regression matrix in `tests/core/test_verification_adapters.py`
(`_NPM_VALUES`, `_NPM_FILE_MATRIX`, `_NPM_COMMAND_MATRIX`) records what
npm 10.9.8 did for each row.

### pnpm and Bun command identity

Step titles and automatic retry descriptions use the same shell-word reader
for quoted names and selectors. The launch parser then classifies each
`PackageScript` as a project script, native command or unresolved launch.
For example, a step naming `pnpm run --if-present "test:unit"` needs that
script. Announcing it and calling pytest pauses before dispatch.

Before the script name, `--silent` (also `-s` for pnpm) controls reporting.
It leaves the launcher's `--if-present` decision intact. After `run <script>`,
arguments stay in the script identity. In `pnpm run --if-present test
--if-present=false`, the last word reaches the script and cannot turn off
skipping. A shorthand such as `pnpm test --if-present` can vary by version,
so require proof and retain the trailing argument. Skip flags for these
two managers come from the command line. The pnpm workspace file is used
only to locate the selected package for execution evidence.

A single literal pnpm package filter (`--filter web` or `-F web`),
pnpm directory (`--dir web` or `-C web`) or Bun directory (`--cwd web`)
before the script is part of `PackageScript.location`. The parser accepts
separate values and the equals form. Canonicalization keeps the dispatch
mode as well as the location, including Bun's syntax distinction below.
These runs verify only the selected scope. Compound filters, globs and paths outside the project
cannot establish coverage.

Trailing location options on pnpm shorthand depend on the pnpm version.
With `pnpm test --filter web`, pnpm 9.15.4 selected the web package and
11.9.0 forwarded the option to the root script. Keep shorthand with a
trailing filter or directory option distinct from `pnpm run test --filter web`
for coverage, retries and incomplete attempts. Require execution evidence
for the ambiguous shorthand and do not infer its package from a local
manifest. Prefer `pnpm --filter web run test` for a package selection.
Arguments after a standalone `--` remain script arguments.

A pnpm filter may select no projects and still exit successfully. A filtered
test needs a result summary. A filtered build needs evidence of that script
starting. The no-projects message makes the result incomplete even if other
output resembles a summary. Capture this before truncating output.

pnpm 9 prints the script name and command. pnpm 11 can print only
`$ <command>`. For a direct local launch, resolve a single literal name,
unique unscoped alias or `./relative/path` in the nearest
`pnpm-workspace.yaml`. Read the selected package's `scripts` entry and
fingerprint the expected command including forwarded arguments at dispatch.
Compare that fingerprint with complete launch lines before clipping output.
A different command from a prebuild or postbuild hook cannot verify the
build. An ambiguous filter, missing script, unreadable manifest or container
cannot use a host command fingerprint. A failed exit always wins.

Workspace discovery for this proof and for bare npm shell names follows
declared patterns within the project. It skips `.git` and
`node_modules`, rejects links and limits searches to 4,096 candidate entries
and 8 MB of member manifests, with a 1 MB per-file limit. An incomplete
search cannot establish a unique package or a trusted shell.

An unknown launcher option may consume the following word. Keep the launch
unresolved and withhold test coverage. If it may skip a script, Verify commit
reports an incomplete check even on exit zero. For recognized optional
launches, require a test summary or, for other scripts, a matching launch
header or the verified pnpm command fingerprint. pnpm headers can include
a package folder and a bare `@` for unnamed packages. Bun prints only the command, so rerun
an optional Bun build without the switch to confirm it.

Bun's native `test` and `build` commands have different identities from
`bun run test` and `bun run build`. A native run cannot settle an incomplete
project script, even with identical arguments. Each test command can cover
its own full suite. A component label never overrides the runner
fingerprint.

Bun 1.5.0 dispatches `bun --cwd web test` to the package script, just like
`bun --cwd web run test`. It dispatches `bun --cwd=web test` to the native
runner. The same distinction applies to `build`. Preserve the equals form
in native fingerprints and canonical commands, including on save and resume.

Bun includes skipped tests and todos in its final discovery
total. The native pass, skip, todo and fail rows take precedence over
that total. Only executed passes contribute to the passing count.

For local Bun test scripts, capture the nearest project `package.json`
before execution. Only a nonempty string in the corresponding `scripts`
entry can justify a quiet, required run. Stop at the project boundary or
the first manifest. Wrapped commands, missing entries, symlinks, unreadable
files and manifests over 1 MB require a recognized test result. This keeps
an executable found on PATH (for example, `/usr/bin/test`) from supplying
verification through its exit code alone. A clean copy uses its own files.

### npm help output

npm's own help modes (`--usage`, `-?`, `-H`, `-h`, `--help` before `--`)
print usage and exit zero, so `non_execution` rejects them for every
script. The same mode enabled by settings or the environment makes a
successful exit incomplete, even if the output contains test-like text.
An explicit `--no-usage` turns this setting off. The same words after `--` belong to the script.

### Three shared rules for a package launch

Every surface (plan steps, automatic recovery, review checks, saved
state and Verify commit) asks the same three questions through the same
functions. Add new launcher behaviour to one of them, never to a caller.

1. **Ownership: whose word is it?** `npm_settings.parse` (npm) and
   `_switch_script` (pnpm, Bun) decide which words the launcher consumes
   and which reach the script. npm's reporting switches (`-s`, `--silent`,
   `-q`, `--quiet`, `-d`, `-dd`, `-ddd`, `--verbose`, `--loglevel <level>`)
   and `--script-shell` (also `--scr`, `--script`, ...) are npm's own on
   either side of the script name, and never part of the script's
   arguments. After `--` everything belongs to the script.
2. **Identity: what ran, and where?** `PackageScript` and `test_scope`
   name the script, its arguments and its package. `npm --prefix web test`
   keeps its own `script_id` and targeted coverage, and its scope also
   carries `relocated`: the fingerprints of plain `npm test` started in
   `web`. `_scope_views` exposes both spellings on either side of a
   comparison only when both executions are local. Plan coverage, generated
   checks and missing-runner recovery can match the same package in either
   direction. A service named `web` cannot substitute for a host prefix. Explicit user commands and real
   failures retain their exact identities. Only one relative prefix
   on a plain host command is rewritten. A second prefix, a workspace
   selector, an absolute or escaping path, a wrapper or a container keeps
   the literal reading. A package's suite never counts as the project's.
3. **Evidence: what shows it ran?** `RunnerResults.for_command` takes the
   resolved `Settings`. `needs_proof` covers a script that may be skipped,
   a help mode, an undeclared Bun script and `unproven_shell`.

`script-shell` names the program npm hands each script to. With npm
10.9.8, `script-shell=/bin/true` prints the launch message for a failing
script and exits zero. On POSIX, npm 10 uses the bare name `sh` when
the setting is absent or empty. Apply the same checks as for an explicit
`script-shell=sh`. The `trusted_shell` function checks the shell name and
standard installation directory.
It resolves bare names on PATH and checks for package-local shadows in
`node_modules/.bin`. The settings owner and script directory can differ.
Check the actual prefixed package, the implicit workspace member or every
selected workspace before granting credit from a header. A project
executable called `sh` does not qualify.
An unreadable, oversized or out-of-project settings reference can also
leave the shell unknown. `--if-present=false` cannot establish which
program ran. With an unknown shell, a single-package test needs a result
summary and other scripts stay incomplete. For a multi-package run, one
member's test count cannot prove that a sibling's script started. If any
selected shell is unverified, keep the combined result incomplete even
when there is an aggregate passing count. Preserve explicit failures. On the command line the last switch wins, and a command that
ends up naming an unknown program is not treated as a check at all. The
value itself is never saved.

In step text and retry descriptions, "inside" or "within" followed by a
container phrase ("inside the web container", "within docker") is a
location, read by the same `_qualifiers` as "in the web container". It
ends the command's arguments and requires container execution. A local
folder or npm prefix named after the service cannot satisfy it. The same
constraint applies to a proposed retry that promises to use a container.
Read the introduction before the first runner as well as each command's
qualifiers. Both “use the frontend container” and “run tests in the
frontend container with npm test” require that service.
A plain "in web" still allows the matching local folder or service.
Elsewhere those words stay arguments, so `pytest -k inside` is unchanged.

### Uncertainty, equivalence and location

Three rules decide the cases where a command could be read two ways.

1. **Uncertain workspace coverage cannot establish complete
   verification.** npm reads `-w` as a package name or a folder, so
   `-w apps//`, `-w ./apps/` and `-w apps` all reach every declared
   package below `apps` (npm 10.9.8). `_workspace_launch` compares one
   normalized spelling of each selector. `workspace_patterns` spells out
   plain brace lists (`apps/{api,web}`), so those projects resolve like
   any other. Ranges and other declarations that cannot be listed leave
   the selection unresolved, and it is then treated as several packages.
   With several packages, a summary from one cannot vouch for another
   whose script may not have started. When every declared package was
   listed, a selector matching none makes npm itself fail, so it is not
   treated as several.
2. **Equivalence needs confidence that both commands run the same
   workload.** `pnpm test` and `pnpm run test` are one check. With an
   option that changes which packages run (`-r`, `--recursive`, `-w`,
   `--workspace-root`, `--filter`, `--parallel` and the rest of
   `_PNPM_SCOPE`) they are not: after the shorthand pnpm takes the option,
   after `run <script>` the script does (pnpm 9.15.4). The shorthand keeps
   its own identity and targets, so neither spelling satisfies a step
   naming the other, and neither clears the other's failure.
3. **Plan requirements, execution evidence and recovery share one reading
   of location.**
   - A runner written with its folder (`.venv/bin/pytest`,
     `./vendor/bin/phpunit`, `.venv/bin/python -m pytest`) is found by the
     same pattern as the bare name, on the host or after a container
     launch, and the folder stays part of the command's first word.
   - A step that is one literal command the execution parser reads as a
     test run (`_literal_test`) is a requirement even when no prose
     pattern names its runner. If the parser cannot give it a scope, the
     step asks for clarification.
   - `_container_place` reads every order of a container phrase and keeps
     the service: "in the frontend container", "in Docker Compose service
     frontend", "in the service named frontend". Without a name, any
     container qualifies but the host does not.
   - A retry that names no runner still names a place: "I'll retry in
     frontend". Every proposed call must be there. Words that say how
     ("in parallel", "in a moment") are not places.

### Supported syntax and its boundaries

These are bounded rules. Outside them the step asks for clarification.

- **Literal commands.** A step whose title or description is exactly
  "Run|Execute|Rerun <command>" (backticks and a final period allowed) is
  given to the execution parser, with no punctuation test. If
  `is_check` reads it as a test run, wrappers included (`uv run`,
  `poetry run`, `pipenv run`, a container launch), the step needs that
  run. Browser and functional runners such as `npx playwright test` have
  no coverage fingerprint, so the same command, in the same place, must
  pass. Lint, build and install commands add no test requirement.
- **pnpm dispatch.** `pnpm <script>` and `pnpm run <script>` are aliases
  with no arguments or with plain words (a file or folder). With any
  option, or with `--`, they are different commands: pnpm may take the
  option itself, and it drops the `--` that `run` hands to the script
  (pnpm 9.15.4). `PackageScript.shorthand` keeps the identity apart
  without changing what evidence is needed; scope options
  (`ambiguous_location`) additionally require a result. Short clusters
  containing `r` or `w` (`-rs`) are scope options.
- **Unreadable workspace manifests.** The limits are unchanged: 1 MB,
  1,024 declarations, no links. A root manifest that exists but cannot
  be read within them makes every selection "several packages". A
  missing manifest does not: npm itself fails for a selector there.
- **Retry places.** After retry, rerun, run, try or execute, the
  prepositions in, from, inside and within are read by the one location
  reader. A folder may be any name, `ci` included. Only words that say
  how (`_MANNER`) are skipped.
- **Container phrases.** A word after "container" or "service" is a name
  only when it is not an adverb of time or manner (`_PLACE_FILLER`):
  "in the container instead" names no service, "in the web container
  now" names `web`.

### Recovery uses the same matching as completion

- **Exact runs.** A browser or functional check (`npx playwright test`,
  `python3 scripts/smoke_test.py`) is read as a check but has no coverage
  fingerprint. `checks.exact_scope` describes one in the shape of
  `test_scope`, from the command as it was written:
  - *command and environment*: every word outside and inside the container
    launch, so arguments, `env BASE_URL=...` bindings and launcher options
    such as `npx --no-install` are all part of the identity. Only a hash
    is kept, never the values;
  - *location*: the host folder it started from, and for a container the
    launch as written (its options included), service and workdir.

  It is never coverage (`full` is always False) and is stored apart, as
  `exact_scope`, only on a run whose output proved the browser or
  workflow result. A record without it is not evidence.
- **Pending exact checks.** A blocked launch or missing executable stores
  a separate `pending_exact_scope` fingerprint in the plan or review loop.
  It describes the command still owed and grants no credit. To clear it,
  a later pass needs a proven `exact_scope`. `matches_exact_command` checks
  the runner and all inner command arguments, including environment
  bindings. `_location_matches` checks project, directory and container
  constraints. An exit code of zero without proof leaves the check open,
  even for the same command. An actual failure requires an exact rerun.

  On reload, `restore_pending_exact_scope` can recover an older host
  obligation when the complete command and project-root directory
  reproduce the stored identity. A redacted or shortened label cannot
  establish a match. Older container launches require a fresh run.
- **Failed browser and smoke checks.** A successful process with no
  recognizable browser or workflow result carries `unproven_exact`.
  This preserves support for custom harnesses that exit successfully
  without supplying functional evidence. If the same command previously
  failed, `combine_checks` records that retry as incomplete. The failure
  remains in the attempt history. Subsequent quiet retries and unrelated
  passing tests leave the check outstanding, including after a reload.
  Only proof from the original command clears a real failure. A missing
  or blocked runner keeps its separate fallback eligibility.
- **Explicit smoke results.** `runner_results` scans the complete command
  output before clipping it for display. A standalone `FAIL` or `FAILED`
  followed by `runtime`, `functional`, `browser` or `persistence` on the
  same line marks the check failed. This takes precedence over exit code
  zero, positive counts and other `PASS` lines. Plans, review loops and
  clean-copy verification use that result. Match whole, case-sensitive
  marker lines so a test title mentioning a failure cannot set a verdict.

  Store only the assertion names in `failed_goals` and `passed_goals`.
  A failed assertion stays open through clipping, reloads, unrelated
  passes and partial reruns. A single successful rerun of the same
  command must explicitly pass every failed goal. For example, after
  `FAIL persistence`, neither a passing count nor `PASS functional`
  proves persistence. An incomplete rerun lists the outstanding goals
  and earns no proof of browser or workflow verification. A custom
  harness without a previous explicit failure keeps its usual behavior.
- **Step requirements.** `plan_verification.exact_meets` determines whether
  the evidence satisfies the step. A check must match the required
  command, its environment, the project location and the execution
  evidence, in recovery and in completion, whether the requirement is a
  step title or the `verification` field:
  - never a full-suite requirement, and never a runner the request named;
  - a generic test requirement, when the shared location rules
    (`matches_test_scope`) place it where the request asked;
  - a named exact command, when the fingerprint is the same. With no
    place given it must be the same launch from the project root. A bare
    command named with a folder or a container is placed by the shared
    location rules, which keep the host project folder for containers.
- **Launch boundaries.** `_describe_check` records each container launch
  exactly as written (`evidence["launch_words"]`), so `exact_scope` never
  rebuilds it from a filtered copy. Flags that change nothing (`-T`,
  `-it`, `--rm`) are left out of the identity. Options that change the
  run inside (`-e`, `--env`, `-u`, `-w`) are
  part of the command fingerprint (`_launch_parts`), so a bare
  "npx playwright test in the frontend container" is met by
  `docker compose exec -T frontend npx playwright test` and by
  `docker compose run --rm frontend ...`, and not by a launch that sets
  `-e BASE_URL=...`, wherever the assignment is written.
- **Project identity (every runner).** `_project_selection` reads what
  comes before the subcommand. `_environment_selection`, `launch_selection`
  and service discovery use the same final selector bindings captured
  for each launch. Later assignments replace earlier ones across nested
  `env` wrappers. An unset removes the named selector and `env -i` clears
  earlier bindings. The launch fingerprint retains explicit unsets and
  resets. The inner command still distinguishes unrelated settings such
  as `BASE_URL` for exact browser and smoke checks. A project
  name, project directory, Docker host or context, environment file, or
  a Compose file outside the folder selects another stack, and so does
  an option the reader does not know. An in-project CI file can satisfy
  the original request when its effective project name matches.
  For a foreign or uncertain selection, `test_scope` and `exact_scope`
  record a hash as `project`. The shared `matches_project` check
  rejects that evidence for any requirement that names a place ("in the
  frontend container", "frontend tests", "pytest in backend") unless the
  requirement names the same launch. A standalone step with no location
  and no pending check accepts any project. Older container evidence
  needs a fresh run under `_CONTAINER_VERSION` 3.
- **Manifest selection.** `compose_checks.selected_files` gives project
  validation and service discovery the same ordered list. Command-line
  `-f` and `--file` options replace `COMPOSE_FILE` completely. Otherwise,
  the final environment binding after wrappers, resets and unsets
  supplies a single relative path. For example, with
  `COMPOSE_FILE=shop.yml docker compose -f ci.yml exec frontend pytest`,
  only `ci.yml` contributes a project name. The original launch is still
  fingerprinted for retries. An unresolved selection cannot fall back to
  default discovery.

  `_manifest_paths` resolves explicit paths or discovers the default
  base and override for both `project_name` and `_service`. A lower-priority
  file cannot supply a service, change an entrypoint or block a valid run.
  Computing the name across several explicit files is supported. Inferring
  what a merged service runs is outside the static parser's scope, so
  `compose run` still requires a single explicit file or the defaults.
  With a default override, only an explicit command on a service untouched
  by that override can count.
- **Effective project identity.** With a project folder,
  `prepare_check` asks `compose_checks.local_stack` whether the manifests
  a launch selects run this project's own stack. That is decided by the
  effective project name, computed the way Compose does (measured with
  `docker compose config`, Compose 2.26):
  - a selection's name is the last `name` its manifests declare, else
    the folder of the first manifest, lower-cased with other characters
    dropped (`-f compose/tests.yml` is project `compose`);
  - a plain launch loads the first of `compose.yaml`, `compose.yml`,
    `docker-compose.yml`, `docker-compose.yaml`, found here or in a
    parent up to the project root, plus the first of
    `compose.override.yml`, `compose.override.yaml`,
    `docker-compose.override.yml`, `docker-compose.override.yaml`
    beside it; with no default file it is the folder's name.

  Every selected file must really be inside the project (no symlinked
  component, no `..`) and be a readable manifest; a name that needs
  interpolation is not known. A selection whose name differs, or cannot
  be established, is carried as `PreparedCheck.foreign`, and both scope
  builders record a `project` marker for it, for `exec` as for `run`. A
  local CI manifest stays this project exactly when the names match. A
  different stack needs an explicit request: a step that names that
  launch, whose identical retry is the same request. Without a project
  folder there is nothing to check and the text of the command decides.
- **Selection through retries.** `launch_selection` includes the effective
  environment bindings and explicit options, including local files and
  profiles. The reader keeps the complete launch in both a reported
  failure and an announced retry. The shared environment parser resolves
  nested wrappers before project comparison. For example,
  `env COMPOSE_PROJECT_NAME=shop env CI=1 docker compose exec frontend pytest`
  still selects `shop`. The second wrapper does not clear the project.
  For Go, a period ending the sentence after `./...` leaves the package
  selector intact. A retry keeps the original stack selection. The project
  boundary applies both when deciding whether to dispatch a recovery
  and when matching the resulting evidence. A missing or blocked host
  runner stays outstanding through plan and review-loop reloads until
  a matching check runs successfully in the same project. This applies
  even when the step names no folder or service. A same-project CI
  manifest remains eligible. A real test failure still requires its
  original check to pass.
- **Resolved Compose project.** When a project folder is available,
  `PreparedCheck` also records a digest of the effective Compose name.
  An explicit project flag takes precedence over a command environment
  binding, followed by the selected or default manifests and folder.
  A change to the name inside `ci.yml` can redirect a command even if
  every argument is unchanged. The check key combines the execution
  identity and project digest for reconciliation and report citations.
  An earlier failure stays open if a later result comes from another
  stack. A legacy record without a digest can acquire one on its next
  identical run. Its prior project cannot be reconstructed from the
  display label.

  A name derived from interpolation, such as `name: ${STACK:-blue}`,
  can change without a corresponding change to the command. The
  scanner does not evaluate those expressions. If no explicit override
  supplies a name, `UNKNOWN_PROJECT` identifies the unresolved state,
  including the null digest in older records. Two such records cannot
  establish project equivalence. Automatic recovery pauses and a
  separately collected pass cannot clear the unresolved failure. Use
  a literal name or pin the intended project when starting a fresh check.

  If YAML aliases make the service command unreadable, a separate
  header inspection can still identify a literal project name or the
  default folder name without expanding aliases. This information only
  binds the failed attempt. It grants no service, coverage or local-stack
  credit. After a repair, a verified rerun can settle the earlier
  failure on the same project. If resolving a package script gives the
  command a new execution identity, its `original_identity` links the two
  attempts. The verified result must prove every failed assertion in one
  run before the original failure and citation can move to that result.
- **Automatic recovery before dispatch.** The executor gives
  `retry_commands` the active step and the entire proposed batch.
  `_step_allows_retry` checks each proposed launch against pending tests,
  the required verification command, and test instructions in the title
  and description. `PreparedCheck.identity_fields` supplies the same
  launch, folder, service and package identities used to reconcile
  completed checks. `can_retry` uses the saved command or the same
  permitted replacement rules that will apply after execution.

  A pending test and a related tool call trigger recovery checks even
  when the assistant says “I'll run it again” or supplies no text.
  An announcement supplies additional constraints. A bare command can
  inherit an identical saved launch. An unrelated read, edit or separate
  diagnostic test in the same execution context can still help the
  builder investigate. Such diagnostics cannot clear a real failure.
  A conflicting retry stops the batch before approval. The executor
  compares each prepared recovery launch again after approval and stops
  before dispatch if the runner, settings or resolved project changed.

  When the assistant announces a specific retry, compare every proposed
  call with the announcement before filtering for related runners. This
  catches a different runner, a build command, or an extra unannounced
  call even if another call matches. In “I'll run pytest again in the
  frontend container”, `again` may describe repetition. Only an unquoted
  bare runner permits this extra reading. A quoted argument, `-k again`
  or a required command retains its literal selector.

  Permission to attempt a retry, settlement of an earlier failure and
  step completion are separate decisions. A call may settle one pending
  test or address an independent named requirement. For example, after
  `pytest tests/test_login.py` fails in a step requiring `pytest`, the
  builder can run those two commands in either order. The first pass
  leaves the other obligation open. `outstanding` requires successful,
  current evidence for both. `_step_requirements` collects the title and
  description into one list for both decisions. A generic title cannot
  erase a location in the description. Two suites using pytest in
  different services are independent obligations even if the author
  put them in separate fields. The explicit verification command
  retains its own exact or equivalent matching policy.
- **Execution identity.** `exact_operation` reads "I can't run
  `npx playwright test --project=chromium` in the frontend container"
  with the parser a title uses. `_matches_exact_retry` checks every
  proposed call against the original command and any named location
  before considering the retry announcement. An explicit container
  launch goes through `exact_meets`, just as it does at completion.
  The engine, Compose project, service, launch type and working
  directory must match. A correct command paired with a contradictory
  spoken destination also pauses. A bare host command can still move to
  an announced service in the local project. Coverage runners keep their
  launch binding in `_location_matches`.
- **Announcement consistency.** A retry of an exact command that names a
  coverage runner ("I'll run pytest in the frontend container") is
  refused whatever tool it proposes. A browser run proposed without
  being announced is refused as before.
- **Titles.** `_literal_command` reads a step's command and its place
  apart, the same for "Run `npx playwright test` in the frontend
  container" and the same words without backticks. The place is read by
  `_announced_place`, as in recovery. A quoted command followed by other
  prose ("... and fix any failures") keeps its requirement.
- **Announcements.** In recovery a retry must announce the exact command
  it proposes, and every announced exact command needs its call. All
  written arguments are kept; only a closing word from `_TRAILING_PROSE`
  ("instead", "now", "again" ...) may be left out, and nothing is left
  out between backticks. A place named before or after the command binds
  it ("I'll use the frontend container to run npx playwright test"). A
  place left out is the one the request gave, as for a named runner.
- **Announced places.** `_announced_place` reads the prose around a
  command on every recovery path, with or without a named runner. In,
  from, inside and within are equal there. A backticked name is always a
  folder. Otherwise an amount of time (`5 minutes`, `30s`, `250ms`) or a
  word that says how (`_MANNER`) is skipped, so `2fa` and `3d-viewer`
  are folders and `2 seconds` is not. A command's own arguments are
  never reread this way: "run npm test inside frontend" still asks.

### Recovery and saved checks

After settings become readable, an exact successful rerun without an
implicit workspace can clear an incomplete attempt whose only selection
was unknown. This exception preserves known workspace selections, earlier
failures and invalidated evidence.

An incomplete optional script has not failed. `_replaces` lets a later
pass of the same script (same package manager, script name and forwarded
arguments, recorded as `script_id`) in the same folder and service settle
it, so rerunning without `--silent` clears the earlier attempt. A real
failure, another script, other arguments or another folder still needs
the original command. Inconclusive retries inherit `pending_failure`
before the display history is clipped to 32 attempts. This flag survives
plan checkpoints and saved reviews. Only a passing rerun of the original
command clears the obligation. For older records without the flag,
`_failure_outstanding` uses the last decisive result. A full legacy buffer
with no decisive result conservatively requires an exact rerun.

Step text is read as shell words by one reader (`_WORD`, `_argument`)
for commands, locations and retry descriptions. A quoted or
backslash-escaped stretch is part of its argument, including `\"` inside
double quotes and `\ ` between words: it is never a location (`in`), a
component (`for`), a clause boundary or sentence punctuation. Punctuation
after a closing quote ends the sentence, so `in "front end".` names the
folder `front end`.

An automatic retry that names a command is compared with the tool calls
it proposes, using the same scope matching as completion: runner, script,
selectors and location. The builder may name the runner that covers a
generic request ("tests in backend" retried as "pytest in the backend
container"), and may not name a script or folder other than the one the
tool runs. A retry that omits its location inherits the matched requirement's
location. If a generic request also leaves the folder open, the already
validated tool call supplies it. This exception applies only when comparing
the retry explanation with the tool. Completion checks, explicit locations,
full-suite requirements and exact commands keep their existing rules.
Maven module and class lists keep their commas as they do in step text.

For optional non-test scripts, `RunnerResults.for_command` requires the
requested lifecycle header followed by npm's command line. Capture up
to 64 distinct script-name fingerprints before clipping. This keeps a
matching launch visible even when it falls outside the displayed output.
A missing header, an unrelated hook or an npm notice leaves the check
incomplete. A failed process takes precedence. This evidence never
supplies a test count or converts a build into a test.

Interpret options at the level that consumes them. For example, `--init`
is a setup action for Git and an initialization mode for Jest. A forwarded
`--version` can be a build argument. Test scripts still reject version
queries, and help and dry runs remain ineligible. npm owns `-v` and
`--versions` before `--`. The same short option enables verbose output
in pytest and Go. Vitest's `list` subcommand only discovers tests.
Check classification does not change Agent approval or sandbox policy.

`_requirements` parses the same runner list for completion and recovery.
Commas, `and`, `then` and `and then` can introduce another runner or a
follow-up action. Quoted selectors keep their original offsets and Maven
module lists keep internal commas. `recovery_boundary` keeps a following
runner in the request when separating it from the proposed workaround.
A retry may cover one requested runner at a time. Completion requires all
of them. Unrecognized runners in a list still pause the step.

When the first clause asks for generic tests, only that clause supplies
its component and directory. A shared introduction before `with` still
applies to the whole list. Match each proposed tool against the requested
scopes, then compare the retry message with the clauses those tools
cover. Naming one valid runner in a multi-runner step does not require
the builder to repeat every runner in its message. A conflicting runner,
wrong directory or mismatched selector still stops dispatch.

## Regression matrix

When extending the registry, include a passing alternative and a narrower
counterexample in `tests/core/test_verification_adapters.py`. Exercise
automatic retries, exact requirements, failures, working directories,
saved checks and both complete and clipped output. Adding an adapter
does not require adding any command to the automatic approval list.

For package scripts, pair quiet and optional runs, real summaries and
missing scripts, equivalent aliases and different targets. For plan text,
check each separator with the first runner alone, the second alone and
both together. Include quoted selectors, Maven lists and recovery in a
container. Check setup flags separately from test discovery modes.

For each launcher option, cover the three shared rules: the option on
both sides of the script name and after `--` (ownership), the same
`script_id` as the plain command and a different one for a real selector
(identity), and a quiet exit, a launch message and a real summary
(evidence). The `_QUIET`, `_FAKE_SHELLS`, `_REAL_SHELLS` and
`_PREFIX_MATRIX` rows record what npm 10.9.8 did.

For workspace selectors, cover each spelling of a folder against each
declaration form. For pnpm scope options, pair the shorthand with
`run`. For locations, pair every wording with the right service, the
wrong service and the host (`_SERVICE_WORDING`, `_PNPM_SCOPES`,
`_PATH_COMMANDS`).

Compare CLI switches with environment and file settings separately.
Exercise member packages, explicit prefixes and non-members. Pair a
launcher assignment with the same string after `--`. Test failure
retention at 32, 33 and 65 incomplete attempts, including save and
resume, with a control that has no earlier failure. Verify that generic
retry descriptions work in subdirectories while conflicting locations
and selectors still block dispatch.
