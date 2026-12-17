"""Retrieval and request boundaries, independent of any external provider."""

import pytest

from polyglot_ai.core.ai.context import ContextBuilder
from polyglot_ai.core.ai.context_budget import prepare
from polyglot_ai.core.indexer import ProjectIndexer


def test_large_module_and_late_symbol_beat_repetitive_tests(tmp_path):
    src = tmp_path / "billing.py"
    src.write_text("x = 1\n" * 16000 + "def calculate_invoice():\n    return 4613\n")
    (tmp_path / "test_billing.py").write_text("# calculate_invoice billing\n" * 500)
    idx = ProjectIndexer()
    idx._build_sync(tmp_path)
    builder = ContextBuilder(tmp_path)
    builder.set_indexer(idx)
    query = "How does calculate_invoice work?"
    assert idx.query(query)[0][0] == "billing.py"
    result = builder.build_augmented_prompt(query)
    assert "return 4613" in result
    assert "return 4613" not in builder.build_augmented_prompt(query, mode="minimal")
    assert "return 4613" in builder.build_augmented_prompt(
        query, mode="minimal", active="billing.py", line=16001
    )
    assert "billing.py" not in builder.build_augmented_prompt(query, mode="off")
    assert "return 4613" not in builder.build_augmented_prompt(
        query + "\n\n--- billing.py ---\nexplicit"
    )
    assert len(result.split("RELEVANT FILES")[1]) < 30100


def test_ignore_rules_binary_secrets_and_changed_files(tmp_path):
    (tmp_path / ".gitignore").write_text("generated/\n")
    (tmp_path / "generated").mkdir()
    (tmp_path / "generated/a.py").write_text("example = 42")
    (tmp_path / ".polyglotignore").write_text("local.py\n")
    (tmp_path / "local.py").write_text("example = 43")
    (tmp_path / "blob.py").write_bytes(b"example\0")
    (tmp_path / "key.py").write_text(
        "# comment\n" * 6000 + 'AWS_SECRET_ACCESS_KEY = "AKIAIOSFODNN7EXAMPLEKEY9"'
    )
    safe = tmp_path / "safe.py"
    safe.write_text("example = 44")
    index = ProjectIndexer()
    index._build_sync(tmp_path)
    assert index._files == {"safe.py"}
    safe.write_text("newmethod = 10")
    index.update_file(safe)
    assert not index.query("example")
    assert index.query("newmethod")
    (tmp_path / ".polyglotignore").write_text("*.py\n")
    index.update_file(tmp_path / ".polyglotignore")
    assert not index.is_ready


def test_cached_import_graph_invalidation_and_deduplication(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "checkout.py").write_text("import ledger\ndef purchase(): pass")
    (root / "ledger.py").write_text("balance = 998")
    index = ProjectIndexer(tmp_path / "cache")
    index._build_sync(root)
    index._build_sync(root)
    assert "ledger.py" in dict(index.query("purchase", deep=True))
    builder = ContextBuilder(root)
    builder.set_indexer(index)
    assert builder.build_augmented_prompt("purchase", mode="deep").count("balance = 998") == 1
    (root / "ledger.py").write_text("debit = 999")
    index._build_sync(root)
    assert not index.query("balance")
    assert index.query("debit")


def test_compact_preserves_tool_groups_and_original_history():
    messages = [
        {"role": "user", "content": "Build a calculator"},
        {"role": "assistant", "content": "a" * 20000},
        {"role": "user", "content": "fix totals"},
        {"role": "assistant", "tool_calls": [{"id": "one"}]},
        {"role": "tool", "tool_call_id": "one", "content": "x" * 18000},
    ]
    req = prepare(messages, "instructions", [], "test", 128, window=3000)
    assert req.omitted == 2 and req.estimated <= req.limit
    assert "Build a calculator" in req.messages[0]["content"]
    assert req.messages[-2]["tool_calls"][0]["id"] == req.messages[-1]["tool_call_id"]
    assert len(messages[-1]["content"]) == 18000
    with pytest.raises(ValueError, match="input budget"):
        prepare(messages, "instructions", [{"description": "x" * 15000}], "test", 128, window=3000)


def test_deep_mode_finds_related_terms_without_an_import(tmp_path):
    (tmp_path / "payment.py").write_text("def payment_invoice(): pass")
    (tmp_path / "ledger.py").write_text("def save_invoice(): return 4821")
    index = ProjectIndexer()
    index._build_sync(tmp_path)
    assert "ledger.py" not in dict(index.query("payment"))
    assert "ledger.py" in dict(index.query("payment", deep=True))


def test_editor_selection_respects_exclusions_and_secrets(tmp_path):
    (tmp_path / "source.py").write_text("x = 1")
    builder = ContextBuilder(tmp_path)

    def prompt(selection):
        return builder.build_augmented_prompt(
            "selection", active="source.py", selection=selection, mode="minimal"
        )

    assert "new_code" in prompt("new_code")
    assert "AKIAIOSFODNN7EXAMPLE" not in prompt(
        'AWS_SECRET_ACCESS_KEY = "AKIAIOSFODNN7EXAMPLEKEY9"'
    )
    (tmp_path / ".polyglotignore").write_text("source.py")
    assert "new_code" not in prompt("new_code")


def test_screenshot_budget_counts_image_without_changing_payload():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 500000}}
    messages = [{"role": "user", "content": [{"type": "text", "text": "What is this?"}, image]}]
    req = prepare(messages, "", [], "gemini-flash")
    assert 4096 <= req.estimated < 5000
    assert req.messages[0]["content"][1] is image


def test_fallback_does_not_pick_arbitrary_files_or_duplicate_mentions(tmp_path):
    (tmp_path / "a.py").write_text("x = 32768")
    builder = ContextBuilder(tmp_path)
    assert "32768" not in builder.build_augmented_prompt("look\n\n--- a.py ---\nx = 32768")
    (tmp_path / "b.py").write_text("x = 65536")
    prompt = builder.build_augmented_prompt("What is here?")
    assert "32768" not in prompt and "65536" not in prompt
