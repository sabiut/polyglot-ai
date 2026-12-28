"""Tests get a keyring of their own, never the desktop's."""

from __future__ import annotations

import os
import subprocess
import sys

import keyring

from polyglot_ai.core.keyring_store import KeyringStore


def test_the_keyring_in_a_test_is_the_stand_in(memory_keyring):
    assert keyring.get_keyring() is memory_keyring
    keyring.set_password("polyglot-ai-db", "prod", "secret")
    assert keyring.get_password("polyglot-ai-db", "prod") == "secret"
    assert memory_keyring.items == {("polyglot-ai-db", "prod"): "secret"}


def test_nothing_is_left_from_another_test(memory_keyring):
    assert memory_keyring.items == {}
    assert keyring.get_password("polyglot-ai-db", "prod") is None


def test_the_apps_own_store_uses_it(memory_keyring):
    store = KeyringStore()
    store.store_key("openai", "sk-test")
    assert store.get_key("openai") == "sk-test"
    assert [name for _service, name in memory_keyring.items] == ["openai"]
    store.delete_key("openai")
    assert memory_keyring.items == {}


def test_a_program_started_by_a_test_gets_a_keyring_that_stores_nothing():
    assert os.environ["PYTHON_KEYRING_BACKEND"] == "keyring.backends.null.Keyring"
    done = subprocess.run(
        [sys.executable, "-c", "import keyring; print(type(keyring.get_keyring()).__module__)"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.stdout.strip() == "keyring.backends.null"
