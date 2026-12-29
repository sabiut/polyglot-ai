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

When extending the registry, include a passing alternative and a narrower
counterexample in `tests/core/test_verification_adapters.py`. Exercise
automatic retries, exact requirements, failures, working directories,
saved checks and both complete and clipped output. Adding an adapter
does not require adding any command to the automatic approval list.
