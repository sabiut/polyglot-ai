"""``/pr`` in the chat, end to end.

A real chat panel reviews a pull request fetched from a local repository;
only GitHub's answers and the two models are scripted. Pinned here: the
project is never touched; you are asked before anything is sent; the
report, the ticks and Copy review; stopping and failing; and a review
that is reopened, also when the pull request has moved on.
"""

from __future__ import annotations

import asyncio
import functools
import json
import shutil

import pytest
from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QApplication, QCheckBox, QPlainTextEdit, QPushButton

from polyglot_ai.core.ai.models import Message, StreamChunk
from polyglot_ai.core.review.pr import github, snapshot as snapshots
from polyglot_ai.core.review.pr.models import PrReview, State
from polyglot_ai.ui.panels import chat_pr_review
from polyglot_ai.ui.panels.chat_commands import handle_slash_command
from polyglot_ai.ui.panels.chat_message import ChatMessage
from polyglot_ai.ui.panels.chat_pr_review import begin, parse
from tests.core.test_pr_review import Origin
from tests.ui.test_chat_review_loop import _Model, _panel, _say, project, _git  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

FINDINGS = [
    {
        "severity": "high",
        "file": "app.py",
        "line": 2,
        "title": "Never charged",
        "body": "The order is marked paid without a charge.",
        "evidence": "order.paid = True",
        "suggestion": "Call charge first.",
    },
    {
        "severity": "high",
        "file": "app.py",
        "line": 1,
        "title": "Wrong name",
        "body": "Nobody calls pay.",
        "evidence": "def pay(order):",
    },
]


def _reply(*findings):
    verdict = "changes_requested" if findings else "approve"
    return _say(json.dumps({"verdict": verdict, "summary": "Pays.", "findings": list(findings)}))


def _opinion(**verdicts):
    return _say(
        json.dumps(
            {
                "checks": [
                    {"id": i, "verdict": v, "reason": f"{i} reason", "evidence": "def pay(order):"}
                    for i, v in verdicts.items()
                ]
            }
        )
    )


@pytest.fixture
def pull(tmp_path, monkeypatch):
    """An open pull request, with GitHub's answers taken from a local repository."""
    origin = Origin(tmp_path / "origin")
    origin.branch()
    origin.write("app.py", "def pay(order):\n    order.paid = True\n")
    origin.commit()
    pr = origin.pull()
    pr.checks = [{"name": "CI", "result": "passed"}]
    pr.files = 1
    monkeypatch.setattr(github, "describe", lambda what, root: pr)
    monkeypatch.setattr(github, "freshness", lambda pr: ("current", ""))
    fetch = functools.partial(snapshots.fetch, url=origin.root.as_uri(), protocol="file")
    monkeypatch.setattr(snapshots, "fetch", fetch)
    pr.origin = origin
    return pr


@pytest.fixture
def asked(monkeypatch):
    """The questions put to the user, all answered yes unless ``answer`` says no."""
    questions = []

    async def ask(panel, title, text, details):
        questions.append(text + details)
        return questions.answer

    class Questions(list):
        answer = True

    questions = Questions()

    async def preview(panel, warnings, text):
        questions.append("Copy this Markdown?" + text)
        return questions.answer

    monkeypatch.setattr(chat_pr_review, "ask", ask)
    monkeypatch.setattr(chat_pr_review, "confirm_copy", preview)
    return questions


def _chat(qtbot, project, reviewer=(), second=()):  # noqa: F811
    first, other = _Model("openai_oauth", reviewer), _Model("claude_oauth", second)
    panel = _panel(qtbot, project, other, first)
    saved = panel._settings_for_test
    panel._save_setting = lambda key, value: saved.__setitem__(key, value)
    return panel, first, other


async def _run(panel, what="7", depth="standard"):
    assert begin(panel, what, depth)
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    await asyncio.sleep(0)


def _shown(panel) -> str:
    return "\n".join(m.content for m in panel.findChildren(ChatMessage))


def _button(panel, text) -> QPushButton:
    found = [b for b in panel.findChildren(QPushButton, "reviewLoopAction") if b.text() == text]
    assert found, text
    return found[-1]


def _ticks(panel) -> dict[str, bool]:
    return {
        t.text().split()[0]: t.isChecked() for t in panel.findChildren(QCheckBox, "prReviewFinding")
    }


@pytest.mark.parametrize(
    "text, expected",
    [
        ("", ("list", "standard")),
        ("list", ("list", "standard")),
        ("142", ("142", "standard")),
        ("#142 --depth deep", ("142", "deep")),
        ("--depth quick 142", ("142", "quick")),
        (
            "https://github.com/a/b/pull/3",
            ("https://github.com/a/b/pull/3", "standard"),
        ),
        ("142 --depth huge", None),
        ("142 --depth", None),
        ("142 again please", None),
        ("0", None),
        ("--web", None),
    ],
)
def test_parse(text, expected):
    assert parse(text) == expected


@pytest.mark.asyncio
async def test_a_review_from_start_to_copy(qtbot, project, pull, asked):  # noqa: F811
    panel, reviewer, second = _chat(
        qtbot, project, [_reply(*FINDINGS)], [_opinion(F1="confirmed", F2="rejected")]
    )
    panel._current_conversation.messages.append(Message(role="user", content="earlier work"))
    earlier = panel._current_conversation
    before = {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}

    await _run(panel)

    assert {p: p.read_bytes() for p in project.rglob("*") if p.is_file()} == before
    assert panel._current_conversation is not earlier and len(earlier.messages) == 1
    assert not panel._workflow_running and not panel._streaming and panel._pr_run is None
    shown = _shown(panel)
    assert "Suggested: request changes" in shown
    assert "1 confirmed · 1 rejected" in shown
    assert "The models disagree about this one" in shown and "F2 reason" in shown
    assert "Tests were not run on this computer" in shown
    assert _ticks(panel) == {"F1": True, "F2": False}
    # What a stranger wrote stays out of the conversation the chat's own model reads.
    assert [m.content for m in panel._current_conversation.messages] == [
        "Review pull request #7 of acme/shop"
    ]
    assert "Send" not in shown and len(asked) == 1 and "acme/shop" in asked[0]

    QApplication.clipboard().setText("untouched")
    _button(panel, "Copy review").click()
    for _ in range(100):
        if QApplication.clipboard().text() != "untouched":
            break
        await asyncio.sleep(0.01)
    assert "Copy this Markdown?" in asked[-1]
    text = QApplication.clipboard().text()
    assert "Never charged" in text and "Wrong name" not in text and pull.head[:7] in text
    # Nothing is left of the private copy.
    import polyglot_ai.constants as constants

    assert not any((constants.DATA_DIR / "pr-reviews").iterdir())


@pytest.mark.asyncio
async def test_you_are_asked_once_per_repository(qtbot, project, pull, asked):  # noqa: F811
    panel, *_ = _chat(qtbot, project, [_reply(), _reply(), _reply()])
    await _run(panel)
    await _run(panel)
    assert len(asked) == 1
    pull.repo = "other"
    await _run(panel)
    assert len(asked) == 2 and "acme/other" in asked[1]


@pytest.mark.asyncio
async def test_a_very_large_one_is_asked_about_every_time(qtbot, project, pull, asked):  # noqa: F811
    pull.files = 301
    panel, *_ = _chat(qtbot, project, [_reply(), _reply()])
    await _run(panel)
    await _run(panel)
    assert len(asked) == 2 and "This one is large" in asked[1]


@pytest.mark.asyncio
async def test_no_means_nothing_is_sent(qtbot, project, pull, asked):  # noqa: F811
    asked.answer = False
    panel, reviewer, second = _chat(qtbot, project)
    conversation = panel._current_conversation
    await _run(panel)
    assert "Nothing was sent" in _shown(panel)
    assert not reviewer.requests and not second.requests
    assert panel._current_conversation is conversation and not conversation.messages


@pytest.mark.asyncio
async def test_a_wrong_number_leaves_the_conversation(
    qtbot,
    project,  # noqa: F811
    pull,
    asked,
    monkeypatch,
):
    def describe(what, root):
        raise github.GitHubError("There is no pull request with that number.")

    monkeypatch.setattr(github, "describe", describe)
    panel, *_ = _chat(qtbot, project)
    conversation = panel._current_conversation
    await _run(panel)
    assert "no pull request with that number" in _shown(panel)
    assert panel._current_conversation is conversation and not panel._workflow_running


@pytest.mark.asyncio
async def test_quick_uses_one_model(qtbot, project, pull, asked):  # noqa: F811
    panel, reviewer, second = _chat(qtbot, project, [_reply(*FINDINGS)])
    await _run(panel, depth="quick")
    assert not second.requests and len(reviewer.requests) == 1
    assert "Suggested: comment" in _shown(panel)
    assert _ticks(panel) == {"F1": False, "F2": False}


@pytest.mark.asyncio
async def test_a_used_up_allowance_says_so_and_suggests_nothing(
    qtbot,
    project,  # noqa: F811
    pull,
    asked,
):
    limit = [StreamChunk(delta_content="x", finish_reason="error", error_kind="usage_limit")]
    panel, *_ = _chat(qtbot, project, [limit])
    await _run(panel)
    shown = _shown(panel)
    assert "Not finished" in shown and "usage limit" in shown and "Suggested" not in shown
    assert _button(panel, "Review again") and not panel._workflow_running


@pytest.mark.asyncio
async def test_stop_ends_it_and_cleans_up(qtbot, project, pull, asked):  # noqa: F811
    started = asyncio.Event()

    async def forever():
        started.set()
        await asyncio.sleep(60)

    panel, *_ = _chat(qtbot, project, [forever])
    assert begin(panel, "7")
    task = panel._workflow_task
    await asyncio.wait_for(started.wait(), 10)
    assert not begin(panel, "7")  # one at a time
    panel._new_conversation()
    assert "A pull request review is running" in _shown(panel)
    panel._stop_generation()
    await asyncio.wait({task}, timeout=10)
    assert "Stopped by you" in _shown(panel)
    assert not panel._workflow_running and not panel._streaming
    import polyglot_ai.constants as constants

    assert not any((constants.DATA_DIR / "pr-reviews").iterdir())


@pytest.mark.asyncio
async def test_one_updated_while_it_is_fetched_is_looked_up_again(
    qtbot,
    project,  # noqa: F811
    pull,
    asked,
    monkeypatch,
):
    origin, old = pull.origin, pull
    origin.write("app.py", "def pay(order):\n    refund(order)\n")
    origin.commit()
    new = origin.pull()
    answers = [old, new]
    monkeypatch.setattr(github, "describe", lambda what, root: answers.pop(0))
    panel, reviewer, _ = _chat(qtbot, project, [_reply()])
    await _run(panel)
    assert "+    refund(order)" in reviewer.requests[0]["messages"][0]["content"]
    assert new.head[:7] in _shown(panel)


@pytest.mark.asyncio
async def test_your_own_wording_is_what_is_copied(qtbot, project, pull, asked):  # noqa: F811
    panel, *_ = _chat(
        qtbot, project, [_reply(*FINDINGS)], [_opinion(F1="uncertain", F2="uncertain")]
    )
    await _run(panel)
    assert _ticks(panel) == {"F1": False, "F2": False}
    panel.findChildren(QPushButton, "prReviewEdit")[0].click()
    text = panel.findChild(QPlainTextEdit, "prReviewText")
    assert "Never charged" in text.toPlainText()
    text.setPlainText("Could you charge first?")
    dialog = text.parent()
    next(b for b in dialog.findChildren(QPushButton) if "Save" in b.text()).click()
    assert _ticks(panel)["F1"]  # worth rewording is worth raising
    QApplication.clipboard().setText("untouched")
    _button(panel, "Copy review").click()
    for _ in range(100):
        if QApplication.clipboard().text() != "untouched":
            break
        await asyncio.sleep(0.01)
    assert "Copy this Markdown?" in asked[-1]
    copied = QApplication.clipboard().text()
    assert "Could you charge first?" in copied and "Never charged" not in copied


@pytest.mark.asyncio
async def test_a_review_is_kept_and_shown_again(qtbot, project, pull, asked, db, monkeypatch):  # noqa: F811
    panel, *_ = _chat(
        qtbot, project, [_reply(*FINDINGS)], [_opinion(F1="confirmed", F2="rejected")]
    )
    panel._db = db
    await _run(panel)
    conv_id = panel._current_conversation.id
    box = panel.findChildren(QCheckBox, "prReviewFinding")
    first = next(b for b in box if b.text().startswith("F1"))
    first.setChecked(False)
    for _ in range(20):
        await asyncio.sleep(0.01)
    unchecked = PrReview.from_json(await db.get_pr_review(conv_id))
    assert unchecked.findings[0].declined and not unchecked.findings[0].ticked
    first.setChecked(True)
    next(b for b in box if b.text().startswith("F2")).setChecked(True)
    for _ in range(20):
        await asyncio.sleep(0.01)
    kept = PrReview.from_json(await db.get_pr_review(conv_id))
    assert kept.state == State.READY and [f.ticked for f in kept.findings] == [True, True]

    assert not any(f.declined for f in kept.findings)

    # The pull request got new commits before the conversation was opened again.
    monkeypatch.setattr(github, "freshness", lambda pr: ("stale", "It has new commits."))
    panel._new_conversation()
    await panel._load_conversation(conv_id)
    for _ in range(20):
        await asyncio.sleep(0.01)
    shown = _shown(panel)
    assert "Suggested:" not in shown and "Out of date" in shown
    assert PrReview.from_json(await db.get_pr_review(conv_id)).freshness == "stale"

    await db.delete_conversation(conv_id)
    assert await db.get_pr_review(conv_id) is None


@pytest.mark.asyncio
async def test_the_app_closing_midway_is_not_a_finished_review(qtbot, project, pull, asked, db):  # noqa: F811
    panel, *_ = _chat(qtbot, project)
    panel._db = db
    conv = await db.create_conversation("t", "m")
    review = PrReview("r", pull, "openai_oauth:gpt-5.6-sol", "", state=State.REVIEWING.value)
    del pull.origin
    await db.set_pr_review("r", conv, pull.repository, 7, pull.head, review.to_json())
    await panel._load_conversation(conv)
    shown = _shown(panel)
    assert "The app was closed during the review" in shown and "Suggested" not in shown


@pytest.mark.asyncio
async def test_the_list_offers_a_review_of_each(qtbot, project, pull, asked, monkeypatch):  # noqa: F811
    row = {"number": 7, "title": "Pay | once", "author": "james", "base": "main"}
    row |= {"draft": True, "files": 1, "checks": "passed"}
    row["url"] = "https://github.com/acme/shop/pull/7"
    _git(project, "remote", "add", "origin", "https://github.com/acme/shop.git")
    monkeypatch.setattr(
        github,
        "list_open",
        lambda root, repository: [row] if repository == "github.com/acme/shop" else [],
    )
    panel, *_ = _chat(qtbot, project, [_reply()])
    assert handle_slash_command(panel, "/pr")
    for _ in range(50):
        await asyncio.sleep(0.01)
        if "Open pull requests" in _shown(panel):
            break
    assert "Pay \\| once (draft)" in _shown(panel)
    asked_for = []
    monkeypatch.setattr(github, "describe", lambda what, root: asked_for.append(what) or pull)
    _button(panel, "Review #7").click()
    await asyncio.wait_for(panel._workflow_task, 20)
    assert "Suggested: no problems found" in _shown(panel)
    assert asked_for == [row["url"]]  # whichever project is open by then


@pytest.mark.asyncio
async def test_a_review_isnt_part_of_the_active_task(qtbot, project, pull, asked, db):  # noqa: F811
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    panel, *_ = _chat(qtbot, project, [_reply()])
    panel._db = db
    panel._active_task, panel._task_manager = SimpleNamespace(title="My task"), MagicMock()
    await _run(panel)
    panel._task_manager.update_active.assert_not_called()
    row = await db.fetchone("SELECT title FROM conversations")
    assert "My task" not in row["title"]


@pytest.mark.asyncio
async def test_an_unfinished_review_offers_nothing_to_tick(qtbot, project, pull, asked):  # noqa: F811
    panel, *_ = _chat(qtbot, project)
    review = PrReview("r", pull, "openai_oauth:m", "claude_oauth:m", state=State.STOPPED.value)
    from polyglot_ai.core.review.pr.models import PrFinding

    review.findings = [PrFinding("F1", "high", "app.py", 2, "Never charged")]
    chat_pr_review.show(panel, review)
    assert "Never charged" in _shown(panel) and not _ticks(panel)


def test_a_command_that_isnt_understood_explains_itself(qtbot, project):  # noqa: F811
    panel, *_ = _chat(qtbot, project)
    assert handle_slash_command(panel, "/pr nonsense here")
    assert "/pr 142" in _shown(panel)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["unknown", "stale", "push_during_preview", "cancel", "unselected", "missing_evidence"]
)
async def test_copy_does_not_publish_misleading_review(
    qtbot,
    project,  # noqa: F811
    pull,
    asked,
    monkeypatch,
    case,
):
    panel, *_ = _chat(
        qtbot, project, [_reply(*FINDINGS)], [_opinion(F1="uncertain", F2="uncertain")]
    )
    await _run(panel)
    review = PrReview("id", pull, "m", state=State.READY.value, freshness="current")
    if case != "missing_evidence":
        review.manifest = ["app.py"]
        review.versions = {"app.py": "v"}
        review.coverage = dict(
            sent=["app.py"], opened=[], earlier=[], partly=[], unseen=[], hidden=[], skipped=[]
        )
        review.security = dict(unscanned=[], wanted=False)
    if case == "unselected":
        from polyglot_ai.core.review.pr.models import PrFinding

        review.findings = [PrFinding("F1", "high", "app.py", 2, "problem")]
    statuses = iter(
        ["current", "stale"]
        if case == "push_during_preview"
        else [case if case in ("unknown", "stale") else "current"]
    )
    monkeypatch.setattr(github, "freshness", lambda pr: (next(statuses), "changed"))
    asked.answer = case != "cancel"
    QApplication.clipboard().setText("untouched")
    await chat_pr_review.copy(panel, review)
    assert QApplication.clipboard().text() == "untouched"
    assert len(asked) == (2 if case in ("push_during_preview", "cancel") else 1)


@pytest.mark.asyncio
async def test_copy_preview_shows_all_literal_text_and_accepts_only_explicitly(qtbot):
    from PyQt6.QtWidgets import QDialog, QWidget

    panel = QWidget()
    qtbot.addWidget(panel)
    text = "<b>line one</b>\n" + "a  b\n" * 200
    task = asyncio.create_task(chat_pr_review.confirm_copy(panel, ["Partial review"], text))
    await asyncio.sleep(0)
    preview = panel.findChild(QPlainTextEdit, "prCopyPreview")
    assert preview.isReadOnly() and preview.toPlainText() == text
    panel.findChild(QDialog).reject()
    assert not await task


@pytest.mark.asyncio
async def test_ci_changes_require_a_new_preview(qtbot, project, pull, asked, monkeypatch):  # noqa: F811
    from polyglot_ai.core.review.pr.models import PrFinding

    panel, *_ = _chat(qtbot, project)
    review = PrReview("id", pull, "m", state=State.READY.value, freshness="current")
    review.findings = [PrFinding("F1", "medium", "app.py", 2, "problem", ticked=True)]
    results = iter(["passed", "failed"])
    previews = []

    def refresh(pr):
        pr.checks = [{"name": "CI", "result": next(results)}]
        return "current", ""

    async def preview(panel, warnings, text):
        previews.append(warnings)
        return len(previews) == 1

    monkeypatch.setattr(github, "freshness", refresh)
    monkeypatch.setattr(chat_pr_review, "confirm_copy", preview)
    QApplication.clipboard().setText("untouched")
    await chat_pr_review.copy(panel, review)
    assert len(previews) == 2 and "1 failed" in previews[1][0]
    assert QApplication.clipboard().text() == "untouched"


# ── Reviewing it again ──────────────────────────────────────────────


def _became(**verdicts):
    return _say(
        json.dumps(
            {
                "checks": [
                    {"id": i, "verdict": v, "reason": "R.", "file": "app.py", "evidence": quote}
                    for i, (v, quote) in verdicts.items()
                ]
            }
        )
    )


@pytest.mark.asyncio
async def test_review_again_says_what_became_of_the_last_one(qtbot, project, pull, asked, db):  # noqa: F811
    fixed = _became(F1=("fixed", "order.paid = settled"), F2=("open", "def pay(order):"))
    panel, reviewer, second = _chat(
        qtbot,
        project,
        [_reply(*FINDINGS), fixed, _reply()],
        [
            _opinion(F1="confirmed", F2="confirmed"),
            _became(F1=("fixed", "order.paid = settled")),
            _opinion(F1="confirmed"),
        ],
    )
    panel._db = db
    await _run(panel)
    first = panel._current_conversation
    pull.origin.write("app.py", "def pay(order):\n    order.paid = settled\n")
    pull.origin.commit()
    new = pull.origin.pull()
    pull.head, pull.merge_base = new.head, new.merge_base

    _button(panel, "Review again").click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    await asyncio.sleep(0)

    assert panel._current_conversation is not first
    shown = _shown(panel)
    assert "1 fixed · 1 still open" in shown and "Fixed since the last review" in shown
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)  # the last one's boxes
    assert _ticks(panel) == {"F1": True}
    review = PrReview.from_json(await panel._db.get_pr_review(panel._current_conversation.id))
    assert [f.title for f in review.fixed] == ["Never charged"]
    assert [(f.title, f.follow) for f in review.findings] == [("Wrong name", "open")]

    handle_slash_command(panel, "/pr reviews")
    await asyncio.sleep(0.1)
    assert "Your pull request reviews" in _shown(panel) and "| 2 | 1 |" in _shown(panel)
    _button(panel, "Open shop #7")


@pytest.mark.asyncio
async def test_an_outdated_rejection_isnt_clean(qtbot, project, pull, asked, db):  # noqa: F811
    """It was rejected because guard.py checks it; then that check is removed."""
    origin = pull.origin
    origin.write("guard.py", "def charge(order):\n    must_be_open(order)\n")
    origin.commit()
    new = origin.pull()
    pull.head, pull.merge_base = new.head, new.merge_base
    claim = {**FINDINGS[0], "severity": "medium", "title": "Closed orders are paid"}
    panel, reviewer, _second = _chat(
        qtbot,
        project,
        [_reply(claim), _became(F1=("open", claim["evidence"].strip())), _reply()],
        [_opinion(F1="rejected"), _opinion(F1="confirmed")],
    )
    panel._db = db
    await _run(panel)
    first = PrReview.from_json(await db.get_pr_review(panel._current_conversation.id))
    assert [f.verdict for f in first.findings] == ["rejected"]
    origin.write("guard.py", "def charge(order):\n    return order\n")
    origin.commit()
    new = origin.pull()
    pull.head, pull.merge_base = new.head, new.merge_base

    _button(panel, "Review again").click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    review = PrReview.from_json(await db.get_pr_review(panel._current_conversation.id))
    assert review.state == "ready", (review.state, review.detail)
    assert [(f.follow, f.verdict) for f in review.findings] == [("open", "confirmed")]
    assert "o problems" not in str(review.suggestion())


@pytest.mark.asyncio
async def test_a_full_review_mentions_the_last_one_and_again_needs_one(
    qtbot,
    project,  # noqa: F811
    pull,
    asked,
    db,
):
    panel, *_ = _chat(qtbot, project, [_reply(), _reply()])
    panel._db = db
    _git(project, "remote", "add", "origin", "https://github.com/acme/shop.git")
    handle_slash_command(panel, "/pr 7 again")
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    assert "no finished review of this one to build on" in _shown(panel)
    await _run(panel)
    assert "You reviewed this one before" in _shown(panel)


@pytest.mark.parametrize("text", ["again", "list again", "7 again again", "reviews again"])
def test_again_needs_a_pull_request(qtbot, project, text):  # noqa: F811
    panel, *_ = _chat(qtbot, project)
    handle_slash_command(panel, "/pr " + text)
    assert "Review a pull request with" in _shown(panel) and not panel._workflow_running


@pytest.mark.asyncio
async def test_workspace_selection_and_search_on_real_review(qtbot, project, pull, asked):  # noqa: F811
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QDialog, QLineEdit, QListWidget

    panel, _, _ = _chat(
        qtbot, project, [_reply(*FINDINGS)], [_opinion(F1="confirmed", F2="rejected")]
    )
    await _run(panel)
    _button(panel, "Review workspace").click()
    dialog = next(d for d in panel.findChildren(QDialog) if d.windowTitle() == "Review workspace")
    choices = dialog.findChild(QListWidget)
    item = choices.findItems("F1 ", Qt.MatchFlag.MatchStartsWith)[0]
    assert item.checkState() == Qt.CheckState.Checked
    item.setCheckState(Qt.CheckState.Unchecked)
    assert _ticks(panel) == {"F1": False, "F2": False}
    query = next(
        q for q in dialog.findChildren(QLineEdit) if q.placeholderText().startswith("Function")
    )
    query.setText("charge")
    query.returnPressed.emit()
    for _ in range(200):
        if any("util.py:1" in e.toPlainText() for e in dialog.findChildren(QPlainTextEdit)):
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("The workspace did not find charge in the unchanged file")
    dialog.reject()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_review_merge_request_and_copy_with_gitlab(qtbot, project, pull, asked, monkeypatch):  # noqa: F811
    from polyglot_ai.core.review.pr import gitlab
    from tests.core.test_pr_review import git

    git(pull.origin.root, "update-ref", "refs/merge-requests/7/head", pull.head)
    pull.host = "gitlab.com"
    pull.url = "https://gitlab.com/acme/shop/-/merge_requests/7"
    pull.provider = "gitlab"
    monkeypatch.setattr(gitlab, "describe", lambda what, project: pull)
    monkeypatch.setattr(gitlab, "freshness", lambda pr: ("current", ""))
    monkeypatch.setattr(github, "freshness", lambda pr: pytest.fail("Wrong provider"))
    panel, _, _ = _chat(
        qtbot, project, [_reply(*FINDINGS)], [_opinion(F1="confirmed", F2="rejected")]
    )
    await _run(panel, "!7")
    assert "MR !7" in _shown(panel)
    assert not any(b.text() == "Post review…" for b in panel.findChildren(QPushButton))
    _button(panel, "Open on GitLab")
    QApplication.clipboard().setText("untouched")
    _button(panel, "Copy review").click()
    for _ in range(100):
        if QApplication.clipboard().text() != "untouched":
            break
        await asyncio.sleep(0.01)
    assert "Never charged" in QApplication.clipboard().text()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["large", "changed", "unknown"])
async def test_gitlab_rechecks_size_before_sending(qtbot, project, pull, asked, monkeypatch, case):  # noqa: F811
    from dataclasses import replace
    from polyglot_ai.core.review.pr import gitlab
    from tests.core.test_pr_review import git

    origin = pull.origin
    old = replace(
        pull,
        host="gitlab.com",
        url="https://gitlab.com/acme/shop/-/merge_requests/7",
        provider="gitlab",
        files=0,
    )
    git(origin.root, "update-ref", "refs/merge-requests/7/head", old.head)
    monkeypatch.setattr(gitlab, "describe", lambda what, project: old)
    monkeypatch.setattr(gitlab, "freshness", lambda pr: ("current", ""))
    panel, reader, _ = _chat(qtbot, project, [_reply()])
    await _run(panel, "!7", depth="quick")
    assert len(asked) == 1 and reader.requests
    reader.requests.clear()
    asked.answer = False
    if case == "unknown":
        origin.write("big.py", "x" * (snapshots.MAX_BYTES + 1))
    else:
        origin.write("large.py", "row\n" * 20001)
        origin.write(".gitattributes", "large.py -diff\n")
    head = origin.commit()
    git(origin.root, "update-ref", "refs/merge-requests/7/head", head)
    current = replace(old, head=head, files=0, additions=0, deletions=0)
    answers = [old, current] if case == "changed" else [current]
    monkeypatch.setattr(gitlab, "describe", lambda what, project: answers.pop(0))
    await _run(panel, "!7", depth="quick")
    assert not answers and not reader.requests and len(asked) == 2
    assert ("size is unknown" if case == "unknown" else "This one is large") in asked[-1]


@pytest.mark.asyncio
async def test_gitlab_decline_leaves_no_review_or_conversation(
    qtbot,
    project,  # noqa: F811
    pull,
    asked,
    db,
    monkeypatch,
):
    from polyglot_ai.core.review.pr import gitlab
    from polyglot_ai.constants import DATA_DIR
    from tests.core.test_pr_review import git

    git(pull.origin.root, "update-ref", "refs/merge-requests/7/head", pull.head)
    pull.host = "gitlab.com"
    pull.url = "https://gitlab.com/acme/shop/-/merge_requests/7"
    pull.provider = "gitlab"
    pull.body = "private description"
    monkeypatch.setattr(gitlab, "describe", lambda what, project: pull)
    panel, reader, second = _chat(qtbot, project)
    panel._db = db
    original = panel._current_conversation
    original.messages.append(Message(role="user", content="earlier task"))
    asked.answer = False
    await _run(panel, "!7")
    assert len(asked) == 1 and not reader.requests and not second.requests
    assert panel._current_conversation is original
    assert [m.content for m in original.messages] == ["earlier task"]
    assert not await db.list_pr_reviews()
    assert not await db.fetchall("SELECT id FROM conversations")
    assert not any((DATA_DIR / "pr-reviews").iterdir())


@pytest.mark.asyncio
async def test_recovered_receipt_disables_post_button(qtbot, project, pull, asked, monkeypatch):  # noqa: F811
    from polyglot_ai.core.review.pr import posting

    panel, _, _ = _chat(
        qtbot, project, [_reply(*FINDINGS)], [_opinion(F1="confirmed", F2="rejected")]
    )
    await _run(panel)

    def recovered(review):
        raise posting.AlreadyPosted(82)

    monkeypatch.setattr(posting, "prepare", recovered)
    button = _button(panel, "Post review…")
    button.click()
    for _ in range(100):
        if not panel._pr_pending:
            break
        await asyncio.sleep(0.01)
    assert not button.isEnabled() and button.text() == "Posted · 82"
    assert "Found existing GitHub review 82" in _shown(panel)


@pytest.mark.asyncio
async def test_review_again_repairs_missing_saved_coverage(qtbot, project, pull, asked, db):  # noqa: F811
    panel, *_ = _chat(qtbot, project, [_reply(), _reply()])
    panel._db = db
    await _run(panel)
    conversation = panel._current_conversation
    first = PrReview.from_json(await db.get_pr_review(conversation.id))
    assert first.has_coverage_record() and first.has_security_record()
    first.coverage.clear()
    first.security.clear()
    await chat_pr_review.save(panel, first, conversation)
    _button(panel, "Review again").click()
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    await asyncio.sleep(0)
    current = PrReview.from_json(await db.get_pr_review(panel._current_conversation.id))
    assert current.state == State.READY and current.id != first.id
    # Read in full again, and still a follow-up of what was found before.
    assert current.follows["unchanged"] == 0 and current.coverage["sent"] == ["app.py"]
    assert current.has_coverage_record() and current.has_security_record()


@pytest.mark.asyncio
async def test_again_resumes_security_batches_from_database(
    qtbot,
    project,  # noqa: F811
    pull,
    asked,
    db,
    monkeypatch,
):
    from polyglot_ai.core.review import security_batches

    monkeypatch.setattr(security_batches, "MAX_WIDTH", 4800)
    pull.origin.write("app.py", "# first-batch\n" + "v=1\n" * 1600 + "# last-batch\n")
    pull.origin.commit()
    new = pull.origin.pull()
    pull.head, pull.merge_base = new.head, new.merge_base
    err = StreamChunk(finish_reason="error", error_kind="rate_limit", delta_content="limit")
    panel, reviewer, _ = _chat(qtbot, project, [_reply(), _reply(), [err]])
    panel._db = db
    await _run(panel, depth="deep")
    saved = PrReview.from_json(await db.get_pr_review(panel._current_conversation.id))
    assert saved.security["batches_done"] == 1 and not saved.has_security_record()
    reviewer.script = [_reply(), _reply()]
    assert begin(panel, "7", "deep", again=True)
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    final = PrReview.from_json(await db.get_pr_review(panel._current_conversation.id))
    assert final.has_security_record() and final.security["batches_done"] == 2
    prompt = str(reviewer.requests[-1]["messages"])
    assert "last-batch" in prompt and "first-batch" not in prompt


@pytest.mark.asyncio
async def test_again_restores_split_before_first_verdict(pull, db):
    from polyglot_ai.core.review.security_batches import Plan
    from polyglot_ai.core.review.loop_changes import Changes, FileChange
    from types import SimpleNamespace

    review = PrReview("split", pull, "model", "", state=State.REVIEWING.value)
    changes = Changes([FileChange("modified", "app.py")], {"app.py": "x" * 8000})
    plan = Plan(review, changes, changes.paths, 12000, scope_id="pr", expand=True)
    assert plan.split()
    plan.update()
    conv = await db.create_conversation("t", "m")
    await db.set_pr_review("split", conv, pull.repository, 7, pull.head, review.to_json())
    target = {}
    assert await chat_pr_review._finished_review(SimpleNamespace(_db=db), pull, target) is None
    review.security = target
    restored = Plan(review, changes, changes.paths, 12000, scope_id="pr", expand=True)
    assert restored.queue == plan.queue and not restored.receipts


@pytest.mark.asyncio
async def test_quick_again_shows_interrupted_deep_finding_from_database(
    qtbot,
    project,  # noqa: F811
    pull,
    asked,
    db,
):
    mixed = _reply(FINDINGS[0], dict(FINDINGS[1], evidence=""))
    err = StreamChunk(finish_reason="error", error_kind="rate_limit", delta_content="limit")
    panel, reviewer, _ = _chat(qtbot, project, [_reply(), mixed, [err]])
    panel._db = db
    await _run(panel, depth="deep")
    saved = PrReview.from_json(await db.get_pr_review(panel._current_conversation.id))
    assert saved.security["retained"] and not saved.has_security_record()
    reviewer.script = [_reply()]
    assert begin(panel, "7", "quick", again=True)
    await asyncio.wait_for(panel._workflow_task, timeout=20)
    final = PrReview.from_json(await db.get_pr_review(panel._current_conversation.id))
    assert final.state == State.READY and final.has_security_record()
    assert not final.security["wanted"]
    assert [(item.title, item.verified) for item in final.findings] == [("Never charged", True)]
    assert final.suggestion()[0] != "No problems found"
