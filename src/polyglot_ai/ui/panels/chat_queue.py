"""Messages sent while the AI is still working.

They wait in a strip above the input until the run can take them:

* between two rounds of tools, the model reads them with the results;
* when the reply ends first, they are sent as the next message;
* when the run is stopped, fails, pauses or was a review loop that ended,
  they go back in the message box: what they answer may have changed.

In a review loop only the builder takes them, and they are recorded with
the request, so the reviewer judges the work against them too.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from polyglot_ai.core.ai.models import Message
from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.panels.chat_commands import SLASH_COMMANDS
from polyglot_ai.ui.panels.database_widgets import ElidedLabel

if TYPE_CHECKING:
    from polyglot_ai.ui.panels.chat_panel import ChatPanel

logger = logging.getLogger(__name__)

#: Said to the model just before a message that joins a run. Without it
#: a quick question could end the run with the first request half done.
_WHILE_WORKING = (
    "[Polyglot AI] The user sent the next message while you were working. Take it into "
    "account and answer any question in it, then carry on with their earlier request, "
    "unless the message changes or stops it."
)


class CorrectionUnavailable(Exception):
    """A queued instruction could not be delivered. Keep the batch for the user."""


@dataclass(eq=False)
class QueuedMessage:
    text: str  # as typed, for the strip and for going back in the input
    content: str  # with the mentioned and attached files
    conversation: object
    images: list = field(default_factory=list)
    attached: list[dict] = field(default_factory=list)
    # Who it was written to: it must not reach another provider because
    # the picker was changed, or the run had begun on another model.
    model: str = ""

    @property
    def shown(self) -> str:
        names = ", ".join(item["filename"] for item in self.attached)
        if not names:
            return self.text
        return f"Attached: {names}" + (f"\n\n{self.text}" if self.text else "")


class MessageQueue(QWidget):
    """The strip above the input: one row for each waiting message."""

    edit_requested = pyqtSignal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.items: list[QueuedMessage] = []
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(8, 2, 8, 6)
        self._layout.setSpacing(2)
        self.hide()

    def add(self, item: QueuedMessage) -> None:
        self.items.append(item)
        self._refresh()

    def remove(self, item: QueuedMessage) -> None:
        if item in self.items:
            self.items.remove(item)
            self._refresh()

    def take(self) -> list[QueuedMessage]:
        items, self.items = self.items, []
        self._refresh()
        return items

    def _refresh(self) -> None:
        while self._layout.count():
            widget = self._layout.takeAt(0).widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        self.setVisible(bool(self.items))
        if not self.items:
            return
        title = QLabel("Queued · waiting for the next available step")
        title.setStyleSheet(
            f"color: {tc.get('text_tertiary')}; font-size: {tc.FONT_SM}px; background: transparent;"
        )
        self._layout.addWidget(title)
        for item in self.items:
            self._layout.addWidget(self._row(item))

    def _row(self, item: QueuedMessage) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        label = ElidedLabel(" ".join(item.shown.split()))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setStyleSheet(
            f"color: {tc.get('text_primary')}; font-size: {tc.FONT_BASE}px; background: transparent;"
        )
        layout.addWidget(label, stretch=1)
        for text, tip, act in (
            ("Edit", "Take this message back to change it", self.edit_requested.emit),
            ("Remove", "Don't send this message", self.remove),
        ):
            button = QPushButton(text)
            button.setObjectName(f"queued{text}Btn")
            button.setToolTip(tip)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(
                f"QPushButton {{ background: transparent; border: none; padding: 2px 6px; "
                f"color: {tc.get('text_secondary')}; font-size: {tc.FONT_SM}px; }}"
                f"QPushButton:hover {{ color: {tc.get('text_primary')}; }}"
            )
            button.clicked.connect(lambda _checked=False, act=act: act(item))
            layout.addWidget(button)
        return row


def _verified_images(images):
    from polyglot_ai.ui.panels.chat_attachments import checked_attachment

    verified = []
    for image in images:
        checked = checked_attachment(image)
        if checked is None:
            raise CorrectionUnavailable(
                f"Cannot send {image.filename}. The screenshot is missing, changed or invalid. Remove or replace it before sending."
            )
        verified.append(checked)
    return verified


def queue_message(panel: "ChatPanel", text: str) -> None:
    """Take what is in the input, to be read when the run can take it."""
    if text.startswith("/"):
        name = text[1:].split(maxsplit=1)[0].lower() if text[1:].strip() else ""
        if any(command.name == name for command in SLASH_COMMANDS):
            panel._add_system_message(
                "Commands can't run while the AI is working. Wait for it to finish, or click Stop."
            )
            return
    root = panel._get_project_root()
    waiting = list(panel._attachments.pending)
    content, images, attached = panel._compose_attachments(panel._with_mentions(text, root), root)
    if len(attached) != len(waiting):
        return  # the message says which file to remove
    panel._message_queue.add(
        QueuedMessage(
            text,
            content,
            panel._current_conversation,
            images,
            attached,
            panel._get_selected_model()[0] or "",
        )
    )
    panel._input.clear()
    panel._attachments.clear()


def pending(panel: "ChatPanel") -> list[QueuedMessage]:
    """Only the corrections addressed to this conversation and running model."""
    conversation = panel._current_conversation
    if not panel._message_queue.items or conversation is None:
        return []
    loop = panel._review_loop
    if loop is not None and panel._workflow_read_only:
        return []  # never inject a correction into the read-only commit draft
    recipient = loop.state.builder_id if loop is not None else panel._run_model
    if not recipient:
        return []
    return [
        item
        for item in panel._message_queue.items
        if item.conversation is conversation and item.model == recipient
    ]


def needs_builder(panel: "ChatPanel") -> bool:
    """Only an unambiguous status inquiry can wait until after approval.

    Questions can change scope ("could you also add tests?"). Match the
    entire message and never infer intent from a trailing question mark.
    """
    return any(_correction(item) for item in pending(panel))


def _correction(item: QueuedMessage) -> bool:
    if item.attached or item.images or item.content.strip() != item.text.strip():
        return True
    return not status_question(item.text)


def status_question(text: str) -> bool:
    return bool(
        re.fullmatch(
            r"(?:(?:and )?(?:now|next)|what(?:['’]s| is)? (?:next|new|the status|the progress)"
            r"|what now|how(?:['’]s| is) it going|any (?:updates?|progress|news)"
            r"|status(?: update)?|are (?:we|you) (?:done|finished))\s*\?+",
            " ".join(text.casefold().split()),
        )
    )


def interrupts_plan(panel: "ChatPanel") -> bool:
    """Permission to continue belongs to the chat. Delivery belongs to the model."""
    return any(
        item.conversation is panel._current_conversation and _correction(item)
        for item in panel._message_queue.items
    )


def defer_change(panel: "ChatPanel") -> bool:
    """A different recipient must reconsider a pending change in its own turn."""
    if not panel._workflow_running and any(
        item.conversation is panel._current_conversation
        and item.model != panel._run_model
        and _correction(item)
        for item in panel._message_queue.items
    ):
        raise CorrectionUnavailable(
            "Change stopped. Send your draft to the selected model before continuing."
        )
    return bool(pending(panel))


def deliver(panel: "ChatPanel") -> bool:
    """Give the waiting messages to the model that is working. True if any were."""
    items = pending(panel)
    if not items:
        return False
    queue = panel._message_queue
    conversation = panel._current_conversation
    loop = panel._review_loop
    prepared = (
        loop.prepare_follow_ups(items)
        if loop is not None
        else [_verified_images(i.images) for i in items]
    )

    task = next(
        (m.task_id for m in reversed(conversation.messages) if m.role == "user" and m.task_id),
        None,
    )
    delivered = False
    for index, item in enumerate(items):
        queue.remove(item)
        if loop is not None:
            message = loop.follow_up(item, prepared[index])
        else:
            # The same task: a new one would let the work in progress be
            # shortened as if it belonged to an earlier request.
            message = Message(
                role="user", content=item.content, task_id=task, attachments=prepared[index] or None
            )
        if not delivered:
            conversation.messages.append(Message(role="user", content=_WHILE_WORKING, origin="app"))
        conversation.messages.append(message)
        panel._add_message_widget("user", item.shown)
        if loop is None:
            panel._say_images_not_sent(item.images)
        delivered = True
    return delivered


def settle(panel: "ChatPanel", *, send: bool) -> None:
    """A run ended with messages still waiting: send them, or hand them back."""
    if not panel._message_queue.items:
        return
    if not send:
        _hand_back(panel)
        return
    # Once the task that is ending has let go of the panel.
    try:
        asyncio.get_running_loop().call_soon(_send_now, panel)
    except RuntimeError:
        QTimer.singleShot(0, panel, lambda: _send_now(panel))


def _send_now(panel: "ChatPanel") -> None:
    try:
        queue = panel._message_queue
        if not queue.items or panel._streaming or panel._workflow_running:
            return  # taken back, or another run has begun and will read them
        conversation = panel._current_conversation
        full_id, _name = panel._get_selected_model()
        if (
            panel._shipping
            or not panel._owns_conversation()
            or conversation is None
            or any(item.conversation is not conversation for item in queue.items)
            # A message starts a loop now, or answers one: yours to send.
            or panel._loop_enabled()
            or panel._loop_awaits_answer()
            or not full_id
            or any(item.model != full_id for item in queue.items)
            or not panel._provider_manager
            or not panel._provider_manager.get_provider_for_model(full_id)
        ):
            _hand_back(panel)
            return
        try:
            prepared = [_verified_images(item.images) for item in queue.items]
        except CorrectionUnavailable as error:
            panel._add_system_message(str(error))
            _hand_back(panel)
            return
        for item, images in zip(queue.take(), prepared, strict=True):
            conversation.messages.append(
                Message(role="user", content=item.content, attachments=images or None)
            )
            panel._add_message_widget("user", item.shown)
            panel._say_images_not_sent(item.images)
        panel._start_stream_task()
    except RuntimeError:  # the panel is gone
        logger.debug("queued messages dropped with their panel", exc_info=True)


def _hand_back(panel: "ChatPanel") -> None:
    items = panel._message_queue.take()
    _put_back(panel, items)
    panel._add_system_message(
        f"Your queued message{'s were' if len(items) != 1 else ' was'} not sent. "
        f"{'They are' if len(items) != 1 else 'It is'} back in the message box."
    )


def edit(panel: "ChatPanel", item: QueuedMessage) -> None:
    if item in panel._message_queue.items:
        panel._message_queue.remove(item)
        _put_back(panel, [item])
        panel._input.setFocus()


def _put_back(panel: "ChatPanel", items: list[QueuedMessage]) -> None:
    """Before whatever has been typed since, with the files."""
    typed = panel._input.toPlainText()
    panel._input.setPlainText("\n\n".join(t for t in [*(i.text for i in items), typed] if t))
    cursor = panel._input.textCursor()
    cursor.movePosition(cursor.MoveOperation.End)
    panel._input.setTextCursor(cursor)
    panel._attachments.put_back([file for item in items for file in item.attached])
