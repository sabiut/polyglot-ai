"""The chat panel's model picker: a button that opens a searchable list.

Replaces the plain dropdown. The list shows, for every model, its
friendly name, a one-line description, what it can do, and what it
costs, so the choice can be made without leaving the list. Models are
grouped by provider with the strongest first; recently used ones sit
on top; providers that have no key yet are offered at the bottom with
a link to Settings.

``build_rows`` decides what the list contains and is plain Python, so
the behaviour is tested without opening a window. The Qt classes below
it only draw those rows and report clicks.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from PyQt6.QtCore import QEvent, QPoint, QPointF, QRect, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core.ai import model_catalog as catalog
from polyglot_ai.ui import theme_colors as tc

# How many recently used models the list keeps on top.
MAX_RECENT = 3
# A provider's uncatalogued models (dated snapshots, older ids) are
# folded behind "Show N more" once there are more than this many.
_FOLD_ABOVE = 2
# The "Recent" section only earns its space in a long list.
_RECENT_MIN_MODELS = 6

_ROW_ROLE = Qt.ItemDataRole.UserRole

_POPUP_WIDTH = 480
_LIST_MAX_HEIGHT = 440
_H_HEADER = 28
_H_MODEL = 48
_H_SMALL = 34

_GUTTER = 30  # room for the checkmark left of the name
_STAR_BOX = 34  # the star's click area at the right edge


@dataclass(frozen=True)
class ModelOption:
    """One selectable model: a model id as served by one provider."""

    provider: str  # registered provider name, e.g. "anthropic", "claude_oauth"
    provider_label: str  # e.g. "Anthropic", "Claude (Subscription)"
    model_id: str
    #: Set by a provider that returns a curated list for the account:
    #: True for a current model, False for an older one it still
    #: serves. None when the provider only knows the id, and the
    #: catalogue decides what is shown first.
    featured: bool | None = None

    @property
    def full_id(self) -> str:
        return f"{self.provider}:{self.model_id}"


@dataclass(frozen=True)
class Row:
    """One line of the list."""

    kind: str  # "header" | "model" | "more" | "setup" | "empty"
    title: str = ""
    detail: str = ""
    full_id: str = ""  # model rows
    provider: str = ""  # "more": provider to unfold; "setup": family to configure
    tag: str = ""  # "API key" / "Subscription" when a model is offered twice
    price: str = ""
    chips: tuple[str, ...] = ()
    warning: str = ""  # e.g. "No tools"
    current: bool = False
    default: bool = False

    @property
    def selectable(self) -> bool:
        return self.kind in ("model", "more", "setup")


def default_options() -> list[ModelOption]:
    """Every catalogued model, as if all four API-key providers were set up.

    Shown before the providers have been asked what they actually
    serve (and when that request fails), so the picker is never empty.
    """
    return [
        ModelOption(family, label, model_id)
        for family, label in catalog.PROVIDERS.items()
        for model_id in catalog.default_models(family)
    ]


def _matches(query: str, *fields: str) -> bool:
    haystack = " ".join(fields).lower()
    return all(term in haystack for term in query.lower().split())


def _chips(option: ModelOption) -> tuple[tuple[str, ...], str]:
    """(capability chips, warning) for a model as this provider serves it."""
    if catalog.is_text_only(option.provider):
        # Whatever the model can do elsewhere, here it is text in, text out.
        return (), "Text chat only"
    caps = catalog.capabilities(option.model_id, option.provider)
    chips = tuple(
        label
        for key, label in (("vision", "Vision"), ("reasoning", "Reasoning"), ("fast", "Fast"))
        if caps[key]
    )
    # Nearly every model can call tools, so say so only when one can't:
    # that is the fact that changes what the assistant is able to do.
    can_use_tools = catalog.supports_tools(option.model_id, option.provider)
    return chips, "" if can_use_tools else "No tools"


def resolve(options: list[ModelOption], model: str | None) -> str | None:
    """The ``full_id`` in ``options`` that ``model`` refers to.

    ``model`` is provider-qualified (``"openai:gpt-5.5"``) or a bare
    model name (``"gpt-5.5"``). A bare name offered by both a signed-in
    subscription and an API key follows the provider manager's preference
    for the subscription. Explicit provider choices always win.
    """
    model = (model or "").strip()
    if not model:
        return None
    by_name: list[ModelOption] = []
    for option in options:
        if option.full_id == model:
            return option.full_id
        if option.model_id == model:
            by_name.append(option)
    if not by_name:
        return None
    by_name.sort(key=lambda o: not catalog.is_subscription(o.provider))
    return by_name[0].full_id


def _groups(options: list[ModelOption]):
    """Provider groups in display order, shared with /model."""
    groups: dict[str, list[ModelOption]] = {}
    for option in options:
        groups.setdefault(option.provider, []).append(option)

    for provider, group in groups.items():
        if any(o.featured is not None for o in group):
            # The provider listed these for this account, best first,
            # and said which are current. That beats the catalogue,
            # which is edited by hand and may not know the newest.
            main = [o for o in group if o.featured is not False]
            extra = [o for o in group if o.featured is False]
        else:
            order = {
                model_id: i
                for i, model_id in enumerate(catalog.sort_models([o.model_id for o in group]))
            }
            group = sorted(group, key=lambda o: order[o.model_id])
            main = [o for o in group if catalog.get(o.model_id) is not None]
            extra = [o for o in group if catalog.get(o.model_id) is None]
        if not main:
            # A provider the catalogue knows nothing about: nothing to
            # prefer, so nothing to fold away.
            main, extra = group, []

        yield provider, main, extra


def find(options: list[ModelOption], query: str) -> str | None:
    """Best match for what someone typed after ``/model``."""
    query = (query or "").strip().lower()
    if not query:
        return None
    ranked = []
    ordered = (o for _, main, extra in _groups(options) for o in main + extra)
    for index, option in enumerate(ordered):
        name = catalog.display_name(option.model_id).lower()
        model_id = option.model_id.lower()
        # ``full_id`` is in the haystack so a provider-qualified id
        # ("anthropic:claude-opus-4-8") finds its model.
        if not _matches(query, name, model_id, option.provider_label, option.full_id):
            continue
        if query in (name, model_id, option.full_id.lower()):
            closeness = 0
        elif name.startswith(query) or model_id.startswith(query):
            closeness = 1
        else:
            closeness = 2
        ranked.append((closeness, not catalog.is_subscription(option.provider), index, option))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[:3])
    return ranked[0][3].full_id


def build_rows(
    options: list[ModelOption],
    *,
    current: str | None = None,
    default: str | None = None,
    recent: list[str] | tuple[str, ...] = (),
    unconfigured: list[str] | tuple[str, ...] = (),
    query: str = "",
    expanded: frozenset[str] | set[str] = frozenset(),
) -> list[Row]:
    """The rows to show, top to bottom.

    ``options`` keeps the providers in the order given; models within a
    provider are re-sorted best first. ``unconfigured`` lists provider
    families with no key, offered as "Add key" rows. ``expanded`` holds
    the providers whose "Show N more" has been clicked.
    """
    query = query.strip()
    served_by: dict[str, int] = {}
    for option in options:
        served_by[option.model_id] = served_by.get(option.model_id, 0) + 1

    def model_row(option: ModelOption) -> Row:
        chips, warning = _chips(option)
        subscription = catalog.is_subscription(option.provider)
        tag = ""
        if served_by[option.model_id] > 1:
            tag = "Subscription" if subscription else "API key"
        return Row(
            kind="model",
            title=catalog.display_name(option.model_id),
            detail=catalog.description(option.model_id),
            full_id=option.full_id,
            provider=option.provider,
            tag=tag,
            price="Included" if subscription else catalog.price_label(option.model_id),
            chips=chips,
            warning=warning,
            current=option.full_id == current,
            default=option.full_id == default,
        )

    def wanted(option: ModelOption, row: Row) -> bool:
        return _matches(
            query,
            row.title,
            option.model_id,
            option.full_id,
            option.provider_label,
            row.detail,
            row.tag,
            row.warning,
            *row.chips,
        )

    rows: list[Row] = []

    by_id = {option.full_id: option for option in options}
    if not query and len(options) >= _RECENT_MIN_MODELS:
        recents = [by_id[full_id] for full_id in recent if full_id in by_id][:MAX_RECENT]
        if recents:
            rows.append(Row(kind="header", title="Recent"))
            rows.extend(model_row(option) for option in recents)

    for provider, main, extra in _groups(options):
        section: list[Row] = []
        if query:
            for option in main + extra:
                row = model_row(option)
                if wanted(option, row):
                    section.append(row)
        else:
            section.extend(model_row(option) for option in main)
            if provider in expanded or len(extra) <= _FOLD_ABOVE:
                section.extend(model_row(option) for option in extra)
            elif extra:
                # Never hide the model that is selected or is the default.
                pinned = [o for o in extra if o.full_id in (current, default)]
                section.extend(model_row(option) for option in pinned)
                hidden = len(extra) - len(pinned)
                if hidden:
                    section.append(
                        Row(
                            kind="more",
                            title=f"Show {hidden} more {'model' if hidden == 1 else 'models'}",
                            provider=provider,
                        )
                    )
        if section:
            rows.append(Row(kind="header", title=main[0].provider_label))
            rows.extend(section)

    setup: list[Row] = []
    for family in unconfigured:
        label = catalog.PROVIDERS.get(family, family)
        names = [catalog.display_name(m) for m in catalog.default_models(family)]
        if query and not _matches(query, label, *names, *catalog.default_models(family)):
            continue
        shown = ", ".join(names[:3]) + (" and more" if len(names) > 3 else "")
        setup.append(Row(kind="setup", title=label, detail=shown, provider=family))
    if setup:
        rows.append(Row(kind="header", title="Not set up"))
        rows.extend(setup)

    if not any(row.selectable for row in rows):
        message = f"No models match “{query}”" if query else "No models available"
        return [Row(kind="empty", title=message)]
    return rows


# ─── Drawing ────────────────────────────────────────────────────────


def _font(base: QFont, px: int, *, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    font = QFont(base)
    font.setPixelSize(px)
    font.setWeight(weight)
    return font


def star_rect(row_rect: QRect) -> QRect:
    """Where the "set as default" star sits in a model row."""
    return QRect(row_rect.right() - _STAR_BOX, row_rect.top(), _STAR_BOX, row_rect.height())


def _star_polygon(cx: float, cy: float, outer: float) -> QPolygonF:
    inner = outer * 0.42
    points = []
    for i in range(10):
        radius = outer if i % 2 == 0 else inner
        angle = math.pi * i / 5 - math.pi / 2
        points.append(QPointF(cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
    return QPolygonF(points)


class _RowDelegate(QStyledItemDelegate):
    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        row: Row = index.data(_ROW_ROLE)
        if row.kind == "header":
            height = _H_HEADER
        elif row.kind in ("more", "empty"):
            height = _H_SMALL
        elif row.kind == "model" and not row.detail and not row.chips and not row.warning:
            height = _H_SMALL
        else:
            height = _H_MODEL
        return QSize(option.rect.width(), height)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        row: Row = index.data(_ROW_ROLE)
        rect = option.rect
        highlighted = bool(option.state & QStyle.StateFlag.State_Selected) and row.selectable
        base = option.font

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if highlighted:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(tc.get("bg_hover")))
            painter.drawRoundedRect(rect.adjusted(4, 1, -4, -1), 6, 6)

        if row.kind == "header":
            painter.setFont(_font(base, tc.FONT_XS, weight=QFont.Weight.DemiBold))
            painter.setPen(QColor(tc.get("text_muted")))
            painter.drawText(
                rect.adjusted(14, 6, -14, 0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                row.title.upper(),
            )
        elif row.kind == "empty":
            painter.setFont(_font(base, tc.FONT_MD))
            painter.setPen(QColor(tc.get("text_muted")))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, row.title)
        elif row.kind == "more":
            painter.setFont(_font(base, tc.FONT_MD))
            painter.setPen(QColor(tc.get("accent_info")))
            painter.drawText(
                rect.adjusted(_GUTTER, 0, -14, 0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                row.title,
            )
        elif row.kind == "setup":
            self._paint_setup(painter, rect, row, base)
        else:
            self._paint_model(painter, rect, row, base, highlighted)

        painter.restore()

    def _paint_setup(self, painter: QPainter, rect: QRect, row: Row, base: QFont) -> None:
        link_font = _font(base, tc.FONT_SM, weight=QFont.Weight.Medium)
        link = "Add key"
        link_width = QFontMetrics(link_font).horizontalAdvance(link)
        painter.setFont(link_font)
        painter.setPen(QColor(tc.get("accent_info")))
        painter.drawText(
            QRect(rect.right() - 14 - link_width, rect.top(), link_width, rect.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
            link,
        )
        text_width = rect.width() - _GUTTER - link_width - 28
        name_font = _font(base, tc.FONT_BASE, weight=QFont.Weight.Medium)
        painter.setFont(name_font)
        painter.setPen(QColor(tc.get("text_secondary")))
        painter.drawText(
            QRect(rect.left() + _GUTTER, rect.top() + 7, text_width, 18),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            row.title,
        )
        detail_font = _font(base, tc.FONT_SM)
        painter.setFont(detail_font)
        painter.setPen(QColor(tc.get("text_muted")))
        painter.drawText(
            QRect(rect.left() + _GUTTER, rect.top() + 25, text_width, 16),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            QFontMetrics(detail_font).elidedText(
                row.detail, Qt.TextElideMode.ElideRight, text_width
            ),
        )

    def _paint_model(
        self, painter: QPainter, rect: QRect, row: Row, base: QFont, highlighted: bool
    ) -> None:
        two_lines = rect.height() >= _H_MODEL
        line1 = QRect(rect.left(), rect.top() + (7 if two_lines else 0), rect.width(), 18)
        if not two_lines:
            line1.setHeight(rect.height())
        line2 = QRect(rect.left(), rect.top() + 26, rect.width(), 16)

        # Checkmark on the model in use.
        if row.current:
            painter.setPen(QPen(QColor(tc.get("accent_info")), 2.0, cap=Qt.PenCapStyle.RoundCap))
            cx, cy = rect.left() + 17, line1.center().y() + 1
            painter.drawLine(cx - 4, cy, cx - 1, cy + 3)
            painter.drawLine(cx - 1, cy + 3, cx + 5, cy - 4)

        # Star: filled on the default, outlined on the row under the cursor.
        if row.default or highlighted:
            box = star_rect(rect)
            star = _star_polygon(box.center().x() - 2, line1.center().y() + 1, 6.5)
            if row.default:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(tc.get("accent_warning")))
            else:
                painter.setPen(QPen(QColor(tc.get("text_muted")), 1.2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPolygon(star)
            painter.setBrush(Qt.BrushStyle.NoBrush)

        right = rect.right() - _STAR_BOX - 4

        # Price, right-aligned on the first line.
        price_font = _font(base, tc.FONT_SM)
        price_width = QFontMetrics(price_font).horizontalAdvance(row.price) if row.price else 0
        if row.price:
            painter.setFont(price_font)
            painter.setPen(QColor(tc.get("text_secondary")))
            painter.drawText(
                QRect(right - price_width, line1.top(), price_width, line1.height()),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                row.price,
            )

        # Name, then the API key / Subscription tag beside it.
        tag_font = _font(base, tc.FONT_XS)
        tag_width = QFontMetrics(tag_font).horizontalAdvance(row.tag) + 12 if row.tag else 0
        name_font = _font(base, tc.FONT_BASE, weight=QFont.Weight.Medium)
        name_metrics = QFontMetrics(name_font)
        name_room = right - price_width - 12 - (rect.left() + _GUTTER) - (tag_width + 8)
        name = name_metrics.elidedText(row.title, Qt.TextElideMode.ElideRight, max(name_room, 40))
        painter.setFont(name_font)
        painter.setPen(QColor(tc.get("text_heading")))
        painter.drawText(
            QRect(rect.left() + _GUTTER, line1.top(), max(name_room, 40), line1.height()),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            name,
        )
        if row.tag:
            x = rect.left() + _GUTTER + name_metrics.horizontalAdvance(name) + 8
            self._pill(
                painter,
                QRect(x, line1.center().y() - 7, tag_width, 16),
                row.tag,
                tag_font,
                tc.get("text_secondary"),
            )

        if not two_lines:
            return

        # Second line: chips right-aligned, description in the room left.
        chip_font = _font(base, tc.FONT_XS)
        chip_metrics = QFontMetrics(chip_font)
        x = right
        labels = [(row.warning, tc.get("accent_warning"))] if row.warning else []
        labels += [(chip, tc.get("text_secondary")) for chip in reversed(row.chips)]
        for label, colour in labels:
            width = chip_metrics.horizontalAdvance(label) + 12
            x -= width
            self._pill(painter, QRect(x, line2.top(), width, 16), label, chip_font, colour)
            x -= 4
        detail_font = _font(base, tc.FONT_SM)
        detail_room = x - 8 - (rect.left() + _GUTTER)
        if row.detail and detail_room > 40:
            painter.setFont(detail_font)
            painter.setPen(QColor(tc.get("text_muted")))
            painter.drawText(
                QRect(rect.left() + _GUTTER, line2.top(), detail_room, line2.height()),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                QFontMetrics(detail_font).elidedText(
                    row.detail, Qt.TextElideMode.ElideRight, detail_room
                ),
            )

    @staticmethod
    def _pill(painter: QPainter, rect: QRect, text: str, font: QFont, colour: str) -> None:
        painter.setPen(QPen(QColor(tc.get("border_menu")), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, 8, 8)
        painter.setFont(font)
        painter.setPen(QColor(colour))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)


class _RowList(QListWidget):
    """The list of rows; reports which row, and which part of it, was clicked."""

    row_clicked = pyqtSignal(object)  # Row
    star_clicked = pyqtSignal(object)  # Row

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setItemDelegate(_RowDelegate(self))
        self.setMouseTracking(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFrameShape(QFrame.Shape.NoFrame)

    def set_rows(self, rows: list[Row]) -> None:
        self.clear()
        for row in rows:
            item = QListWidgetItem()
            item.setData(_ROW_ROLE, row)
            if not row.selectable:
                item.setFlags(Qt.ItemFlag.NoItemFlags)
            if row.kind == "model":
                item.setToolTip(row.full_id.split(":", 1)[-1])
            self.addItem(item)

    def rows(self) -> list[Row]:
        return [self.item(i).data(_ROW_ROLE) for i in range(self.count())]

    def content_height(self) -> int:
        return sum(self.sizeHintForRow(i) for i in range(self.count()))

    def highlighted(self) -> Row | None:
        item = self.currentItem()
        return item.data(_ROW_ROLE) if item else None

    def highlight(self, index: int) -> None:
        if 0 <= index < self.count():
            self.setCurrentRow(index)
            self.scrollToItem(self.item(index))

    def highlight_first(self, prefer: str | None = None) -> None:
        """Highlight ``prefer`` (a full id) if listed, else the first choice."""
        rows = self.rows()
        for i, row in enumerate(rows):
            if prefer and row.kind == "model" and row.full_id == prefer:
                self.highlight(i)
                return
        for i, row in enumerate(rows):
            if row.selectable:
                self.highlight(i)
                return

    def step(self, delta: int) -> None:
        """Move the highlight to the next selectable row up or down."""
        rows = self.rows()
        index = self.currentRow()
        for _ in range(len(rows)):
            index += delta
            if not 0 <= index < len(rows):
                return
            if rows[index].selectable:
                self.highlight(index)
                return

    def mouseMoveEvent(self, event) -> None:
        item = self.itemAt(event.position().toPoint())
        if item is not None and item.data(_ROW_ROLE).selectable:
            self.setCurrentItem(item)
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event) -> None:
        # Selection follows the cursor; a press must not start a drag-select.
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position().toPoint()
        item = self.itemAt(pos)
        if item is None:
            return
        row: Row = item.data(_ROW_ROLE)
        if row.kind == "model" and star_rect(self.visualItemRect(item)).contains(pos):
            self.star_clicked.emit(row)
        elif row.selectable:
            self.row_clicked.emit(row)


class _Popup(QFrame):
    """The floating panel: search field, list, footnote."""

    def __init__(self, picker: ModelPicker) -> None:
        super().__init__(picker, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self._picker = picker
        self._expanded: set[str] = set()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedWidth(_POPUP_WIDTH)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self._card = QFrame(self)
        self._card.setObjectName("modelPickerCard")
        outer.addWidget(self._card)

        layout = QVBoxLayout(self._card)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(6)

        self.search = QLineEdit(self._card)
        self.search.setObjectName("modelPickerSearch")
        self.search.setPlaceholderText("Search models…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _text: self.refresh())
        self.search.installEventFilter(self)
        layout.addWidget(self.search)

        self.list = _RowList(self._card)
        self.list.row_clicked.connect(self._activate)
        self.list.star_clicked.connect(self._toggle_default)
        layout.addWidget(self.list)

        self._footer = QLabel("Price per 1M tokens, input / output  ·  ★ sets your default")
        self._footer.setObjectName("modelPickerFooter")
        layout.addWidget(self._footer)

        self.apply_theme()

    def apply_theme(self) -> None:
        self.setStyleSheet(f"""
            #modelPickerCard {{
                background-color: {tc.get("bg_surface_overlay")};
                border: 1px solid {tc.get("border_menu")};
                border-radius: 10px;
            }}
            #modelPickerSearch {{
                background-color: {tc.get("bg_input")};
                color: {tc.get("text_heading")};
                border: 1px solid {tc.get("border_input")};
                border-radius: 6px;
                padding: 6px 8px;
                margin: 0 4px;
                font-size: {tc.FONT_BASE}px;
            }}
            #modelPickerSearch:focus {{ border-color: {tc.get("border_focus")}; }}
            #modelPickerCard QListWidget {{
                background: transparent; border: none; outline: none;
            }}
            #modelPickerCard QScrollBar:vertical {{
                background: transparent; width: 8px; margin: 2px 0;
            }}
            #modelPickerCard QScrollBar::handle:vertical {{
                background: {tc.get("border_menu")}; border-radius: 4px; min-height: 28px;
            }}
            #modelPickerCard QScrollBar::add-line:vertical,
            #modelPickerCard QScrollBar::sub-line:vertical {{ height: 0; }}
            #modelPickerCard QScrollBar::add-page:vertical,
            #modelPickerCard QScrollBar::sub-page:vertical {{ background: transparent; }}
            #modelPickerFooter {{
                color: {tc.get("text_muted")};
                font-size: {tc.FONT_XS}px;
                padding: 2px 10px 2px 10px;
                background: transparent;
            }}
        """)

    # ── Content ──

    def refresh(self, *, keep_highlight: bool = False) -> None:
        picker = self._picker
        previous = self.list.highlighted() if keep_highlight else None
        rows = build_rows(
            picker.options(),
            current=picker.current_id(),
            default=picker.default_id(),
            recent=picker.recent(),
            unconfigured=picker.unconfigured(),
            query=self.search.text(),
            expanded=frozenset(self._expanded),
        )
        self.list.set_rows(rows)
        self.list.setFixedHeight(min(self.list.content_height() + 4, _LIST_MAX_HEIGHT))
        if previous is not None and previous in rows:
            self.list.highlight(rows.index(previous))
        elif self.search.text().strip():
            self.list.highlight_first()
        else:
            self.list.highlight_first(prefer=picker.current_id())
        self.adjustSize()

    def open_at(self, anchor: QWidget) -> None:
        self._expanded.clear()
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self.refresh()
        self.move(self._position_for(anchor))
        self.show()
        self.search.setFocus()

    def _position_for(self, anchor: QWidget) -> QPoint:
        """Above the button when there is room (the input sits at the bottom)."""
        self.adjustSize()
        height = self.sizeHint().height()
        top_left = anchor.mapToGlobal(QPoint(0, 0))
        screen = QGuiApplication.screenAt(top_left) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        x = min(max(top_left.x(), area.left() + 4), area.right() - _POPUP_WIDTH - 4)
        y = top_left.y() - height - 6
        if y < area.top() + 4:
            y = min(top_left.y() + anchor.height() + 6, area.bottom() - height - 4)
        return QPoint(x, max(y, area.top() + 4))

    # ── Interaction ──

    def _activate(self, row: Row) -> None:
        if row.kind == "model":
            self.hide()
            self._picker.select(row.full_id, by_user=True)
        elif row.kind == "more":
            self._expanded.add(row.provider)
            self.refresh()
        elif row.kind == "setup":
            self.hide()
            self._picker.setup_requested.emit(row.provider)

    def _toggle_default(self, row: Row) -> None:
        self._picker.choose_default(row.full_id)
        self.refresh(keep_highlight=True)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key == Qt.Key.Key_Down:
                self.list.step(1)
                return True
            if key == Qt.Key.Key_Up:
                self.list.step(-1)
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                row = self.list.highlighted()
                if row is not None and row.selectable:
                    self._activate(row)
                return True
            if key == Qt.Key.Key_Escape:
                self.hide()
                return True
        return super().eventFilter(watched, event)


class ModelPicker(QPushButton):
    """The button in the chat toolbar that shows and changes the model."""

    model_changed = pyqtSignal(str)  # the selection changed, for any reason
    model_picked = pyqtSignal(str)  # the user chose a model
    default_chosen = pyqtSignal(str)  # the user starred a model as their default
    setup_requested = pyqtSignal(str)  # "Add key" for this provider family
    about_to_open = pyqtSignal()

    _BUTTON_TEXT_WIDTH = 170

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._options: list[ModelOption] = []
        self._unconfigured: list[str] = []
        self._current: str | None = None
        self._default: str | None = None
        self._recent: list[str] = []
        self._popup: _Popup | None = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(28)
        self.clicked.connect(self.open_popup)
        self.apply_theme()
        self._update_button()

    # ── State ──

    def options(self) -> list[ModelOption]:
        return list(self._options)

    def ids(self) -> list[str]:
        return [option.full_id for option in self._options]

    def unconfigured(self) -> list[str]:
        return list(self._unconfigured)

    def set_options(
        self, options: list[ModelOption], unconfigured: list[str] | tuple[str, ...] = ()
    ) -> None:
        """Replace the list. The selection survives if it is still offered."""
        self._options = list(options)
        self._unconfigured = list(unconfigured)
        if self._current not in self.ids():
            self._current = None
            self._update_button()

    def current_id(self) -> str | None:
        return self._current

    def current_option(self) -> ModelOption | None:
        for option in self._options:
            if option.full_id == self._current:
                return option
        return None

    def current_name(self) -> str:
        option = self.current_option()
        return catalog.display_name(option.model_id) if option else ""

    def resolve(self, model: str | None) -> str | None:
        return resolve(self._options, model)

    def find(self, query: str) -> str | None:
        return find(self._options, query)

    def select(self, model: str | None, *, by_user: bool = False) -> bool:
        """Select a model by full id or bare name. False if it isn't offered."""
        full_id = self.resolve(model)
        if full_id is None:
            return False
        changed = full_id != self._current
        self._current = full_id
        self._update_button()
        if by_user:
            self._recent = [full_id] + [r for r in self._recent if r != full_id]
            del self._recent[MAX_RECENT:]
        if changed:
            self.model_changed.emit(full_id)
        if by_user:
            self.model_picked.emit(full_id)
        return True

    def select_first(self) -> bool:
        return bool(self._options) and self.select(self._options[0].full_id)

    def clear_selection(self) -> None:
        """Have no model selected: the button asks for one to be chosen."""
        self._current = None
        self._update_button()

    def recent(self) -> list[str]:
        return list(self._recent)

    def set_recent(self, full_ids) -> None:
        self._recent = [str(full_id) for full_id in (full_ids or [])][:MAX_RECENT]

    def default_id(self) -> str | None:
        """The starred model's full id, if it is in the list."""
        return self.resolve(self._default)

    def set_default(self, model: str | None) -> None:
        self._default = (model or "").strip() or None

    def choose_default(self, full_id: str) -> None:
        self._default = full_id
        self.default_chosen.emit(full_id)

    # ── Popup ──

    @property
    def popup(self) -> _Popup:
        if self._popup is None:
            self._popup = _Popup(self)
        return self._popup

    def rows(self, query: str = "") -> list[Row]:
        """What the list would show for ``query`` (nothing unfolded)."""
        return build_rows(
            self._options,
            current=self._current,
            default=self.default_id(),
            recent=self._recent,
            unconfigured=self._unconfigured,
            query=query,
        )

    def open_popup(self) -> None:
        self.about_to_open.emit()
        self.popup.open_at(self)

    # ── Appearance ──

    def apply_theme(self) -> None:
        self.setStyleSheet(f"""
            QPushButton {{
                font-size: {tc.FONT_BASE}px;
                padding: 4px 10px;
                background-color: {tc.get("bg_input")};
                color: {tc.get("text_secondary")};
                border: none;
                border-radius: 8px;
                text-align: left;
            }}
            QPushButton:hover {{
                background-color: {tc.get("bg_hover")};
                color: {tc.get("text_on_accent")};
            }}
        """)
        if self._popup is not None:
            self._popup.apply_theme()

    def _update_button(self) -> None:
        option = self.current_option()
        if option is None:
            self.setText("Select model  ▾")
            self.setToolTip("Choose a model (Ctrl+Alt+M)")
            return
        name = catalog.display_name(option.model_id)
        shown = self.fontMetrics().elidedText(
            name, Qt.TextElideMode.ElideRight, self._BUTTON_TEXT_WIDTH
        )
        self.setText(f"{shown}  ▾")
        self.setToolTip(
            f"{name} · {option.provider_label}\n{option.model_id}\nSwitch model: Ctrl+Alt+M"
        )
