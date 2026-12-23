import asyncio
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QComboBox, QDialog, QPlainTextEdit, QPushButton, QWidget, QTabWidget

from polyglot_ai.ui.panels import chat_pr_review as chat, chat_review_loop, pr_workspace as ui
from tests.core.test_pr_workspace import ready


def panel():
    return SimpleNamespace(
        _db=None,
        _current_conversation=object(),
        _streaming=False,
        _workflow_running=False,
        _shipping=False,
        _get_project_root=lambda: "/project",
        _add_system_message=lambda msg: None,
    )


@pytest.mark.asyncio
async def test_confirmation_requires_explicit_action(qtbot):
    parent = QWidget()
    qtbot.addWidget(parent)
    task = asyncio.create_task(
        ui.confirm(parent, "Review", "destination", "payload", tuple(ui.posting.EVENTS))
    )
    await asyncio.sleep(0)
    dialog = parent.findChild(QDialog)
    assert dialog.findChild(QPlainTextEdit).toPlainText() == "payload"
    choice = dialog.findChild(QComboBox)
    assert choice.currentData() == "COMMENT"
    choice.setCurrentIndex(1)
    assert any(
        b.text() == "Approve on GitHub" and not b.isDefault()
        for b in dialog.findChildren(QPushButton)
    )
    dialog.reject()
    assert await task is None


@pytest.mark.parametrize("change", ["cancel", "edit", "navigate", "send"])
@pytest.mark.asyncio
async def test_post_only_after_stable_preview(monkeypatch, change):
    p = panel()
    r = ready()
    sent = []
    preview = SimpleNamespace(
        target=r.pr.url,
        head=r.pr.head,
        login="sam",
        warnings=(),
        checks="ok",
        text=lambda: "body",
        events=("COMMENT",),
    )
    monkeypatch.setattr(ui.posting, "prepare", lambda frozen: preview)
    monkeypatch.setattr(ui.posting, "submit", lambda *args: sent.append(args) or 1)

    async def confirm(*args):
        assert not sent and args[3] == "body"
        if change == "edit":
            r.findings[0].ticked = False
        if change == "navigate":
            p._current_conversation = object()
        return None if change == "cancel" else "COMMENT"

    monkeypatch.setattr(ui, "confirm", confirm)
    task = ui.post(p, r)
    assert ui.post(p, r) is None
    await task
    assert not p._pr_pending and len(sent) == int(change == "send")


@pytest.mark.asyncio
async def test_fix_only_confirmed_wording_and_selected_items(monkeypatch):
    p = panel()
    r = ready()
    r.findings[0].edited = "Keep this wording"
    r.findings.append(ready().findings[0])
    r.findings[-1].ticked = False
    calls = []

    async def confirm(*args):
        return True

    monkeypatch.setattr(ui, "confirm", confirm)
    monkeypatch.setattr(
        ui.workspace,
        "fix_target",
        lambda r, root: (root, "work", r.pr.head, "github.com/team/tool"),
    )
    monkeypatch.setattr(
        chat_review_loop, "start_loop", lambda *args, **kw: calls.append((args, kw))
    )
    await ui.fix(p, r)
    args, kwargs = calls[0]
    assert "Keep this wording" in args[1] and "Off by one" not in args[1]
    assert len(kwargs["pr_items"]) == 1 and kwargs["pr_target"][1] == "work"
    assert kwargs["pr_url"] == r.pr.url
    assert kwargs["overrides"] == {"audit": False, "from_commit": False}


def test_gitlab_workspace_is_copy_only(qtbot):
    p = QWidget()
    qtbot.addWidget(p)
    r = ready()
    r.pr.provider = "gitlab"
    dialog = ui.show(p, r)
    assert dialog.findChild(QTabWidget).count() == 5
    buttons = {b.text() for b in dialog.findChildren(QPushButton)}
    assert "Post review…" not in buttons and "Copy review" in buttons
    dialog.close()
    link = "https://gitlab.com/team/nested/tool/-/merge_requests/7"
    for arg in ("gitlab", "!7", link):
        assert chat.parse(arg) == (arg, "standard")


@pytest.mark.asyncio
async def test_receipt_saved_to_original_conversation_after_navigation(monkeypatch):
    from unittest.mock import AsyncMock

    p = panel()
    p._db = SimpleNamespace(record_pr_receipt=AsyncMock())
    p._current_conversation = SimpleNamespace(id=45)
    r = ready()
    preview = SimpleNamespace(
        target=r.pr.url,
        head=r.pr.head,
        login="sam",
        warnings=(),
        checks="ok",
        text=lambda: "body",
        events=("COMMENT",),
    )
    monkeypatch.setattr(ui.posting, "prepare", lambda frozen: preview)
    monkeypatch.setattr(ui, "confirm", AsyncMock(return_value="COMMENT"))

    def submit(*args):
        p._current_conversation = SimpleNamespace(id=46)
        return 987

    monkeypatch.setattr(ui.posting, "submit", submit)
    await ui.post(p, r)
    p._db.record_pr_receipt.assert_awaited_once_with(
        r.id, 45, 987, fallback=(r.pr.repository, r.pr.number, r.pr.head, r.to_json())
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_first", [True, False])
async def test_reopened_edits_and_receipt_both_survive(db, receipt_first):
    conv = SimpleNamespace(id=await db.create_conversation("Review", "model"))
    p = panel()
    p._db = db
    review = ready()
    await chat.save(p, review, conv)
    reopened = ui.PrReview.from_json(await db.get_pr_review(conv.id))
    if receipt_first:
        await db.record_pr_receipt(review.id, conv.id, 987)
    reopened.findings[0].edited = "Updated after reopening"
    await chat.save(p, reopened, conv)
    if not receipt_first:
        await db.record_pr_receipt(review.id, conv.id, 987)
    await db.close()
    await db.init()
    saved = ui.PrReview.from_json(await db.get_pr_review(conv.id))
    assert saved.posted_id == 987
    assert saved.findings[0].edited == "Updated after reopening"


@pytest.mark.asyncio
@pytest.mark.parametrize("during_submit", [False, True])
async def test_late_github_receipt_recovered_after_timeout_and_restart(
    db, monkeypatch, tmp_path, during_submit
):
    from tests.core.test_pr_workspace import mock_github
    from polyglot_ai.core.review.pr import github

    account = mock_github(monkeypatch)
    r = account.review
    p = panel()
    p._db = db
    p._current_conversation = SimpleNamespace(id=await db.create_conversation("Review", "model"))
    await chat.save(p, r, p._current_conversation)
    monkeypatch.setattr(ui, "DATA_DIR", tmp_path)

    def timeout(pr, payload, *, token):
        account.posts.append(payload)
        raise github.GitHubError("timeout")

    monkeypatch.setattr(github, "submit_review", timeout)
    confirmations = []

    def visible():
        account.reviews.append(
            dict(
                user=dict(login=account.login),
                id=82,
                state="COMMENTED",
                commit_id=r.pr.head,
                body=account.posts[0]["body"],
            )
        )

    async def confirm(*args):
        confirmations.append(True)
        if account.posts:
            visible()
        return "COMMENT"

    monkeypatch.setattr(ui, "confirm", confirm)
    await ui.post(p, r)
    assert not r.posted_id and len(account.posts) == 1
    if not during_submit:
        visible()
    await ui.post(p, r)
    assert r.posted_id == 82 and len(account.posts) == 1
    assert len(confirmations) == 1 + int(during_submit)
    await db.close()
    await db.init()
    saved = ui.PrReview.from_json(await db.get_pr_review(p._current_conversation.id))
    assert saved.posted_id == 82
    assert ui.post(p, saved) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["missing", "deleted", "edited", "repeat"])
async def test_delivery_receipt_recovers_only_in_original_conversation(
    db, monkeypatch, tmp_path, scenario
):
    from tests.core.test_pr_workspace import mock_github

    p = panel()
    p._db = db
    conv = p._current_conversation = SimpleNamespace(
        id=await db.create_conversation("Review", "model")
    )
    messages = []
    p._add_system_message = messages.append
    account = mock_github(monkeypatch)
    r = account.review
    monkeypatch.setattr(ui, "DATA_DIR", tmp_path)
    if scenario != "missing":
        await chat.save(p, r, conv)

    async def confirm(*args):
        if scenario == "edited":
            newer = ui.PrReview.from_json(r.to_json())
            newer.findings[0].edited = "Keep this newer edit"
            await chat.save(p, newer, conv)
        elif scenario == "repeat":
            await db.record_pr_receipt(r.id, conv.id, 15)
        elif scenario == "deleted":
            await db.delete_conversation(conv.id)
        return "COMMENT"

    monkeypatch.setattr(ui, "confirm", confirm)
    await ui.post(p, r)
    await db.close()
    await db.init()
    raw = await db.get_pr_review(conv.id)
    if scenario == "deleted":
        assert raw is None
        assert any("Could not save the receipt" in msg for msg in messages)
        assert not await db.fetchone("SELECT id FROM conversations WHERE id=?", (conv.id,))
    else:
        assert ui.PrReview.from_json(raw).posted_id == 15
        assert not any("Could not save" in msg for msg in messages)
        if scenario == "edited":
            assert ui.PrReview.from_json(raw).findings[0].edited == "Keep this newer edit"


@pytest.mark.asyncio
async def test_conflicting_receipt_preserves_the_original(db):
    conv = SimpleNamespace(id=await db.create_conversation("Review", "model"))
    p = panel()
    p._db = db
    review = ready()
    await chat.save(p, review, conv)
    await db.record_pr_receipt(review.id, conv.id, 15)
    with pytest.raises(ValueError, match="different"):
        await db.record_pr_receipt(review.id, conv.id, 16)
    stored = ui.PrReview.from_json(await db.get_pr_review(conv.id))
    assert stored.posted_id == 15
