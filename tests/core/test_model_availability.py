"""The record of models an account was refused (``core/ai/model_availability.py``)."""

from __future__ import annotations

import json

from polyglot_ai.core.ai import model_availability
from polyglot_ai.core.ai.model_availability import ModelAvailability


def test_a_refused_model_is_left_out_for_that_provider_only(tmp_path):
    store = ModelAvailability(tmp_path / "a.json")

    assert store.mark_unavailable("anthropic", "claude-opus-4-8") is True

    assert store.visible("anthropic", ["claude-opus-4-8", "claude-sonnet-5"]) == ["claude-sonnet-5"]
    # The same model through another provider is another account.
    assert store.visible("claude_oauth", ["claude-opus-4-8"]) == ["claude-opus-4-8"]
    assert store.hidden("anthropic") == ["claude-opus-4-8"]


def test_marking_twice_reports_the_change_once(tmp_path):
    store = ModelAvailability(tmp_path / "a.json")

    assert store.mark_unavailable("openai", "gpt-9") is True
    assert store.mark_unavailable("openai", "gpt-9") is False


def test_a_model_that_answers_is_offered_again(tmp_path):
    store = ModelAvailability(tmp_path / "a.json")
    store.mark_unavailable("openai", "gpt-9")

    assert store.mark_available("openai", "gpt-9") is True
    assert store.mark_available("openai", "gpt-9") is False
    assert store.visible("openai", ["gpt-9"]) == ["gpt-9"]


def test_the_record_survives_a_restart(tmp_path):
    path = tmp_path / "a.json"
    ModelAvailability(path).mark_unavailable("openai", "gpt-9")

    assert ModelAvailability(path).is_unavailable("openai", "gpt-9")


def test_an_old_refusal_expires(tmp_path, monkeypatch):
    """Plans change: a model refused last week is offered again."""
    store = ModelAvailability(tmp_path / "a.json")
    store.mark_unavailable("openai", "gpt-9")

    later = model_availability.time.time() + model_availability.TTL_SECONDS + 1
    monkeypatch.setattr(model_availability.time, "time", lambda: later)

    assert store.visible("openai", ["gpt-9"]) == ["gpt-9"]
    assert store.hidden("openai") == []


def test_a_damaged_file_is_ignored_not_fatal(tmp_path):
    path = tmp_path / "a.json"
    path.write_text("{not json")

    store = ModelAvailability(path)

    assert store.visible("openai", ["gpt-9"]) == ["gpt-9"]
    store.mark_unavailable("openai", "gpt-9")
    assert "gpt-9" in json.loads(path.read_text())["providers"]["openai"][""]


def test_an_unwritable_location_does_not_break_the_chat(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    store = ModelAvailability(blocker / "inside" / "a.json")

    assert store.mark_unavailable("openai", "gpt-9") is True
    assert store.is_unavailable("openai", "gpt-9")  # still remembered for this run


def test_clearing_one_provider_leaves_the_others(tmp_path):
    store = ModelAvailability(tmp_path / "a.json")
    store.mark_unavailable("openai", "gpt-9")
    store.mark_unavailable("anthropic", "claude-9")

    store.clear("openai")

    assert store.hidden("openai") == []
    assert store.hidden("anthropic") == ["claude-9"]


# ── One record per account ───────────────────────────────────────────


def test_what_one_account_was_refused_is_not_held_against_another(tmp_path):
    """Pro to Max, or one key to another: the new account starts clean."""
    store = ModelAvailability(tmp_path / "a.json")
    pro, max_ = (
        model_availability.fingerprint("me", "pro"),
        model_availability.fingerprint("me", "max"),
    )

    store.mark_unavailable("claude_oauth", "claude-opus-5-5", account=pro)

    assert store.visible("claude_oauth", ["claude-opus-5-5"], account=pro) == []
    assert store.visible("claude_oauth", ["claude-opus-5-5"], account=max_) == ["claude-opus-5-5"]
    assert store.hidden("claude_oauth", account=max_) == []


def test_going_back_to_the_first_account_finds_its_record(tmp_path):
    path = tmp_path / "a.json"
    store = ModelAvailability(path)
    store.mark_unavailable("openai", "gpt-9", account="first")
    store.mark_unavailable("openai", "gpt-8", account="second")

    again = ModelAvailability(path)

    assert again.hidden("openai", account="first") == ["gpt-9"]
    assert again.hidden("openai", account="second") == ["gpt-8"]


def test_a_model_answering_on_one_account_leaves_the_other_alone(tmp_path):
    store = ModelAvailability(tmp_path / "a.json")
    store.mark_unavailable("openai", "gpt-9", account="first")
    store.mark_unavailable("openai", "gpt-9", account="second")

    assert store.mark_available("openai", "gpt-9", account="second") is True

    assert store.is_unavailable("openai", "gpt-9", account="first")
    assert not store.is_unavailable("openai", "gpt-9", account="second")


def test_clearing_one_account_leaves_the_providers_other_accounts(tmp_path):
    store = ModelAvailability(tmp_path / "a.json")
    store.mark_unavailable("openai", "gpt-9", account="first")
    store.mark_unavailable("openai", "gpt-9", account="second")

    assert store.clear("openai", account="first") is True
    assert store.clear("openai", account="first") is False  # nothing left to forget

    assert store.hidden("openai", account="first") == []
    assert store.hidden("openai", account="second") == ["gpt-9"]


def test_a_fingerprint_tells_accounts_apart_without_holding_the_secret(tmp_path):
    key = "sk-ant-api03-not-a-real-key-0123456789"
    mark = model_availability.fingerprint(key)

    assert mark and key not in mark and len(mark) == 16
    assert mark == model_availability.fingerprint(key)  # stable across runs
    assert mark != model_availability.fingerprint(key + "x")
    assert model_availability.fingerprint() == model_availability.fingerprint(None, "") == ""

    store = ModelAvailability(tmp_path / "a.json")
    store.mark_unavailable("anthropic", "claude-9", account=mark)
    assert key not in (tmp_path / "a.json").read_text()


def test_a_record_from_before_accounts_were_kept_apart_is_dropped(tmp_path):
    """There is no telling whose refusals those were."""
    path = tmp_path / "a.json"
    path.write_text(json.dumps({"openai": {"gpt-9": model_availability.time.time()}}))

    store = ModelAvailability(path)

    assert store.visible("openai", ["gpt-9"]) == ["gpt-9"]
