"""When an agent run carries on, and when it pauses.

A fixed limit of 50 rounds used to pause a run however well it was going,
and the same call three rounds in a row paused it even while the result
kept changing. ``RunProgress`` decides instead: a run doing new work at a
progress check carries on, up to a ceiling; one mostly repeating itself
pauses; and a repeat means the same calls *and* the same results.
"""

from __future__ import annotations

import pytest

from polyglot_ai.core.ai.agent_progress import NUDGE_AFTER, PAUSE_AFTER, RunProgress


def _round(progress: RunProgress, *calls) -> None:
    progress.record([(name, args, result) for name, args, result in calls])


def _read(progress, path, result="contents"):
    _round(progress, ("file_read", f'{{"path": "{path}"}}', result))


def test_the_checkpoint_never_increases_the_ceiling():
    progress = RunProgress(checkpoint=50, ceiling=10)
    assert progress.ceiling == 10
    assert progress.checkpoint == progress.next_check == 10


def test_new_work_is_productive_at_the_checkpoint():
    progress = RunProgress(checkpoint=4, ceiling=100)
    for i in range(4):
        _read(progress, f"f{i}.py")

    assert progress.at_checkpoint
    assert progress.productive


def test_going_round_the_same_files_is_not_productive():
    progress = RunProgress(checkpoint=8, ceiling=100)
    for i in range(8):
        _read(progress, f"f{i % 2}.py")

    assert progress.at_checkpoint
    assert not progress.productive
    assert not progress.stuck  # it alternates, so no single repeat run


def test_half_new_rounds_are_still_productive():
    progress = RunProgress(checkpoint=4, ceiling=100)
    for path in ("a.py", "b.py", "a.py", "b.py"):
        _read(progress, path)

    assert progress.productive


def test_carrying_on_moves_the_next_check_and_starts_a_fresh_count():
    progress = RunProgress(checkpoint=4, ceiling=100)
    for i in range(4):
        _read(progress, f"f{i}.py")
    progress.carry_on()

    assert progress.next_check == 8
    assert progress.extended == 1
    assert not progress.at_checkpoint
    # The new window is judged on its own rounds: these repeat earlier work.
    for i in range(4):
        _read(progress, f"f{i}.py")
    assert progress.at_checkpoint
    assert not progress.productive


def test_the_next_check_never_passes_the_ceiling():
    progress = RunProgress(checkpoint=4, ceiling=6)
    for i in range(4):
        _read(progress, f"f{i}.py")
    progress.carry_on()

    assert progress.next_check == 6


def test_the_ceiling_is_reached():
    progress = RunProgress(checkpoint=2, ceiling=3)
    for i in range(3):
        _read(progress, f"f{i}.py")

    assert progress.at_ceiling


def test_the_same_call_and_result_counts_up_to_a_pause():
    progress = RunProgress(checkpoint=50, ceiling=200)
    seen = []
    for _ in range(PAUSE_AFTER):
        _read(progress, "a.py")
        seen.append((progress.repeats, progress.needs_nudge, progress.stuck))

    assert seen[0] == (1, False, False)
    assert seen[NUDGE_AFTER - 1] == (NUDGE_AFTER, True, False)
    assert seen[-1] == (PAUSE_AFTER, False, True)


def test_the_nudge_says_how_many_times_and_what_to_do():
    progress = RunProgress(checkpoint=50, ceiling=200)
    for _ in range(NUDGE_AFTER):
        _read(progress, "a.py")

    text = progress.nudge()
    assert f"{NUDGE_AFTER} rounds in a row" in text
    assert "Try a different approach" in text


@pytest.mark.parametrize(
    "results",
    [
        ["12 failed", "5 failed", "1 failed", "1 failed", "all passed"],
        ["building", "building", "building", "deployed", "deployed"],
    ],
    ids=["tests-improving", "deployment-finishing"],
)
def test_a_result_that_changes_resets_the_count(results):
    progress = RunProgress(checkpoint=50, ceiling=200)
    for result in results:
        _round(progress, ("shell_exec", '{"command": "pytest"}', result))
        assert not progress.stuck
    assert progress.repeats <= 3


def test_different_arguments_are_not_a_repeat():
    progress = RunProgress(checkpoint=50, ceiling=200)
    for i in range(PAUSE_AFTER + 2):
        _read(progress, f"f{i}.py", result="same text")

    assert progress.repeats == 1
    assert not progress.stuck


def test_a_round_of_several_calls_repeats_only_as_a_whole():
    progress = RunProgress(checkpoint=50, ceiling=200)
    for i in range(PAUSE_AFTER):
        _round(
            progress,
            ("file_read", '{"path": "a.py"}', "x"),
            ("file_read", '{"path": "b.py"}', "y" if i < 3 else f"y{i}"),
        )

    assert progress.repeats < PAUSE_AFTER


def test_timing_and_progress_noise_do_not_extend_failing_runs():
    progress = RunProgress(checkpoint=5, ceiling=50)
    for i in range(5):
        result = f"2026-04-01T12:00:0{i}Z attempt {i} {i}% failed after {120 + i}ms\n[exit code: 1]"
        _round(progress, ("shell_exec", '{"command":"pytest"}', result))
    assert progress.at_checkpoint and progress.stuck and not progress.productive


def test_unique_errors_do_not_count_as_work_but_improving_tests_do():
    progress = RunProgress(3, 50)
    for i in range(3):
        _round(progress, ("shell_exec", "{}", f"Error: different problem {i}"))
    assert not progress.productive
    progress = RunProgress(3, 50)
    for count in (12, 5, 1):
        _round(progress, ("shell_exec", "{}", f"{count} failed in 12.3s\n[exit code: 1]"))
    assert progress.productive and not progress.stuck
