"""The AI's view of the app's panels: the ``panel_read`` tool and what leads to it."""

from __future__ import annotations

import json

import pytest

from polyglot_ai.core import panel_state
from polyglot_ai.core.ai.context import ContextBuilder
from polyglot_ai.core.ai.tools import ToolRegistry
from polyglot_ai.core.ai.tools import definitions
from polyglot_ai.core.ai.tools.panel_tools import _PANEL_MAX_CHARS, panel_read, resolve_panel


@pytest.fixture(autouse=True)
def panels():
    panel_state.clear()
    shown = {
        "files": ("Files", "k8s-pipeline-lab\n  charts  (collapsed)"),
        "docker": ("Docker", "CONTAINERS\nweb-1 | Up 2 hours\ndb-1 | Exited (1)  ← selected"),
        "kubernetes": ("Kubernetes", ""),
        "database": ("Database", "customers\n1 | Ada | ada@example.com"),
        "cicd": ("CI/CD", "main: passed"),
    }
    for key, (title, text) in shown.items():
        panel_state.set_panel_reader(key, title, lambda text=text: text)
    front = {"key": "docker"}
    panel_state.set_front_panel(lambda: front["key"])
    yield front
    panel_state.clear()


async def _read(**args) -> dict:
    return json.loads(await panel_read(args))


async def test_a_panel_is_read_by_name():
    seen = await _read(panel="docker")

    assert seen["available"] is True
    assert (seen["panel"], seen["title"], seen["in_front"]) == ("docker", "Docker", True)
    assert "db-1 | Exited (1)  ← selected" in seen["text"]
    assert seen["truncated"] is False


@pytest.mark.parametrize(
    ("asked", "key"),
    [
        ("Docker", "docker"),
        ("the docker pannel".removeprefix("the "), "docker"),
        ("DOCKER PANEL", "docker"),
        ("k8s", "kubernetes"),
        ("directory", "files"),
        ("file explorer", "files"),
        ("CI/CD", "cicd"),
        ("ci_cd".replace("_", "/"), "cicd"),
    ],
)
def test_a_panel_goes_by_the_names_people_use(asked, key):
    assert resolve_panel({"panel": asked}) == key


async def test_with_no_name_it_is_the_panel_in_front(panels):
    assert (await _read())["panel"] == "docker"

    panels["key"] = "files"
    seen = await _read()

    assert (seen["panel"], seen["in_front"]) == ("files", True)
    assert (await _read(panel="docker"))["in_front"] is False


async def test_with_no_name_and_nothing_in_front_it_asks_which(panels):
    panels["key"] = None

    seen = await _read()

    assert seen["available"] is False
    assert "Say which panel" in seen["message"]
    assert seen["panels"]["docker"] == "Docker"


async def test_an_unknown_panel_gets_the_list_of_real_ones():
    seen = await _read(panel="spaceship")

    assert seen["available"] is False
    assert "spaceship" in seen["message"]
    assert set(seen["panels"]) == {"files", "docker", "kubernetes", "database", "cicd"}


async def test_the_terminal_is_pointed_at_its_own_tool():
    seen = await _read(panel="terminal")

    assert seen["available"] is False and "terminal_read" in seen["message"]


async def test_a_panel_showing_nothing_says_so():
    seen = await _read(panel="kubernetes")

    assert seen["available"] is True
    assert seen["text"] == "(the panel is showing nothing right now)"


async def test_credentials_on_screen_are_not_passed_on():
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    panel_state.set_panel_reader("aws", "AWS", lambda: f"Access key: {key}\nRegion: ap-southeast-2")

    seen = await _read(panel="aws")

    assert key not in seen["text"]
    assert "ap-southeast-2" in seen["text"]


async def test_a_very_long_panel_is_cut_and_says_so():
    panel_state.set_panel_reader("docker", "Docker", lambda: "row\n" * _PANEL_MAX_CHARS)

    seen = await _read(panel="docker")

    assert seen["truncated"] is True
    assert len(seen["text"]) == _PANEL_MAX_CHARS


async def test_a_panel_whose_window_has_gone_is_not_an_error():
    def gone():
        raise RuntimeError("wrapped C/C++ object of type DockerPanel has been deleted")

    panel_state.set_panel_reader("docker", "Docker", gone)

    assert (await _read(panel="docker"))["available"] is False


def test_a_panel_can_stop_being_readable():
    panel_state.set_panel_reader("docker", "Docker", None)

    assert "docker" not in panel_state.panels()
    assert panel_state.read_panel("docker") is None
    # It was the one in front; a panel that cannot be read is not offered.
    assert panel_state.front_panel() is None


# ── Asking first ─────────────────────────────────────────────────────


def test_looking_at_a_panel_needs_no_approval_except_the_users_data(panels):
    registry = ToolRegistry.__new__(ToolRegistry)
    registry._agent_mode = False
    registry._bootstrap_mode = False

    for panel in ("docker", "files", "k8s", "spaceship"):
        assert registry.needs_approval("panel_read", {"panel": panel}) is False
        assert registry.is_auto_approved("panel_read", {"panel": panel}) is True
    # The Database panel shows the rows of the user's own query.
    for args in ({"panel": "database"}, {"panel": "DB panel"}):
        assert registry.needs_approval("panel_read", args) is True
        assert registry.is_auto_approved("panel_read", args) is False
    # Also when it is simply the one in front.
    panels["key"] = "database"
    assert registry.needs_approval("panel_read", {}) is True
    assert registry.needs_approval("panel_read", None) is True


# ── The model is told ────────────────────────────────────────────────


def test_the_tool_is_offered_to_the_model():
    names = [tool["function"]["name"] for tool in definitions.TOOL_DEFINITIONS]

    assert names.count("panel_read") == 1


def test_the_system_prompt_says_which_panels_there_are_and_which_is_in_front(tmp_path, panels):
    prompt = ContextBuilder(tmp_path).build_system_prompt()

    assert "--- PANEL STATE ---" in prompt
    assert "Panels in this window: Files, Docker, Kubernetes, Database, CI/CD." in prompt
    assert "The user has the Docker panel in front." in prompt
    assert "call panel_read" in prompt and "Do not say you cannot see panels." in prompt
    # What a panel shows is fetched when asked for, not sent with every message.
    assert "web-1" not in prompt and "ada@example.com" not in prompt

    panels["key"] = None
    assert "No side panel is in front right now." in ContextBuilder(tmp_path).build_system_prompt()


def test_without_readable_panels_the_prompt_does_not_mention_them(tmp_path):
    panel_state.clear()

    assert "panel_read" not in ContextBuilder(tmp_path).build_system_prompt()


@pytest.mark.parametrize(
    "raw",
    [
        '{"panel":"docker"}{"panel":"database"}',
        '{"panel":"docker","panel":"database"}',
        '{"panel":false}',
        '{"panel":null}',
        "[]",
        "not json",
        '{"panle":"database"}',
    ],
)
async def test_invalid_panel_arguments_never_read_a_widget(raw):
    from polyglot_ai.core.ai.tools import prepare_arguments

    registry = ToolRegistry()
    reads = []
    for key in ("docker", "database"):
        panel_state.set_panel_reader(key, key, lambda key=key: reads.append(key) or "private")
    assert registry.needs_approval("panel_read", None)
    assert not registry.is_auto_approved("panel_read", None)
    with pytest.raises(ValueError):
        prepare_arguments("panel_read", raw)
    assert (await registry.execute("panel_read", raw)).startswith("Error:")
    assert not reads


@pytest.mark.parametrize(
    ("front", "next_panel"), [("database", "docker"), ("docker", "database"), (None, "database")]
)
async def test_panel_target_is_fixed_before_approval(panels, front, next_panel):
    from polyglot_ai.core.ai.tools import prepare_arguments

    panels["key"] = front
    registry = ToolRegistry()
    raw = prepare_arguments("panel_read", "{}")
    assert registry.needs_approval("panel_read", json.loads(raw)) == (front == "database")
    panels["key"] = next_panel
    result = json.loads(await registry.execute("panel_read", raw))
    assert result.get("panel") == front
    assert result["available"] == (front is not None)


async def test_standalone_chat_offers_and_executes_panel_read():
    registry = ToolRegistry()
    names = {tool["function"]["name"] for tool in registry.get_tool_definitions()}
    assert "panel_read" in names
    assert "k8s_current_context" in names
    assert not names.intersection({"file_read", "shell_exec", "git_status"})
    assert (
        json.loads(await registry.execute("panel_read", '{"panel":"docker"}'))["panel"] == "docker"
    )
