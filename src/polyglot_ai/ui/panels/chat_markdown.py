"""Qt-compatible chat Markdown. Only the renderer can create action links."""

from __future__ import annotations

import re
from functools import lru_cache
from html import escape
from pathlib import Path

import mistune
from polyglot_ai.core.security import is_secret_file

from polyglot_ai.core.file_safety import resolve_project_path, is_sensitive_path
from polyglot_ai.ui import theme_colors as tc


def project_path(root: Path | None, name: str):
    if not root or not name or Path(name).is_absolute():
        return None
    try:
        path, rel = resolve_project_path(root, name)
        if rel and not is_secret_file(path) and not is_sensitive_path(rel):
            return path
    except (ValueError, OSError, RuntimeError):
        pass
    return None


@lru_cache(maxsize=48)
def _highlight(code, lang, theme):
    from pygments import highlight
    from pygments.formatters import HtmlFormatter
    from pygments.lexers import get_lexer_by_name
    from pygments.util import ClassNotFound

    try:
        lexer = get_lexer_by_name(lang, stripnl=False, ensurenl=False)
    except ClassNotFound:
        return escape(code)
    formatter = HtmlFormatter(
        nowrap=True, noclasses=True, style="default" if theme == "light" else "monokai"
    )
    return highlight(code, lexer, formatter)


class ChatMarkdown(mistune.HTMLRenderer):
    def __init__(self, root=None):
        super().__init__(escape=True)
        self.root = Path(root) if root else None
        self.refs = {}
        self.snippets = {}
        self.actions = False
        self._parse = mistune.create_markdown(
            renderer=self, plugins=["table", "task_lists", "strikethrough"], hard_wrap=True
        )

    def render(self, text):
        self.refs.clear()
        self.snippets.clear()
        try:
            return self._parse(text)
        except (ValueError, RecursionError, RuntimeError, IndexError):
            return "<pre>" + escape(text) + "</pre>"

    def _reference(self, name, label):
        match = re.fullmatch(r"([^:\n]{1,512}?)(?:(?::|#L)([1-9]\d{0,7}))?", name)
        if match and len(self.refs) < 150:
            name, line = match.groups()
            path = project_path(self.root, name)
            if path and (path.is_file() or path.is_dir()):
                key = f"project:{len(self.refs)}"
                self.refs[key] = (name, int(line) if line else None)
                return self._anchor(key, label)
        return label

    def _anchor(self, key, label):
        return f'<a style="color:{tc.get("text_link")}" href="{escape(key)}">{label}</a>'

    def link(self, text, url, title=None):
        if url.startswith(("https://", "http://")):
            return self._anchor(url, text)
        return self._reference(url, text)

    def image(self, text, url, title=None):
        return text

    def text(self, text):
        rendered = super().text(text)
        if "  " in text or "\t" in text:
            return f'<span style="white-space: pre-wrap;">{rendered}</span>'
        return rendered

    def codespan(self, text):
        color = "#83d8df" if tc.current_theme() != "light" else "#006976"
        return f'<code style="white-space: pre-wrap;background-color:{tc.get("bg_inline_code")};color:{color}">{self._reference(text, escape(text))}</code>'

    def table(self, text):
        return f'<table width="100%" border="1" cellspacing="0" cellpadding="5" style="border-color:{tc.get("border_card")}">{text}</table>'

    def table_cell(self, text, align=None, head=False):
        tag = "th" if head else "td"
        bg = f' bgcolor="{tc.get("bg_inline_code")}"' if head else ""
        return f'<{tag}{bg} align="{align or "left"}">{text}</{tag}>'

    def task_list_item(self, text, checked=False):
        return f'<li style="list-style-type:none">{"☑" if checked else "☐"} {text}</li>'

    def block_code(self, code, info=None):
        fields = (info or "").strip().split(maxsplit=1)
        lang = fields[0].lower() if fields else "text"
        name = fields[1] if len(fields) > 1 else ""
        actions = ["Copy", "Save"]
        if self.actions and self.root:
            if project_path(self.root, name):
                actions.extend(["Diff", "Apply"])
            elif not name and lang in ("sh", "shell", "bash", "zsh") and code.strip():
                actions.append("Run")
        links = []
        for action in actions:
            key = f"snippet:{len(self.snippets)}"
            self.snippets[key] = (action, name, lang, code)
            links.append(self._anchor(key, action))
        body = escape(code)
        if lang != "text" and len(code) < 32000 and len(lang) < 40:
            body = _highlight(code, lang, tc.current_theme())
        return (
            f"<p><b>{escape(lang)}</b> {escape(name)} &nbsp; {' &nbsp; '.join(links)}</p>"
            f'<pre style="background-color:{tc.get("bg_inline_code")}">{body.rstrip(chr(10))}</pre>'
        )
