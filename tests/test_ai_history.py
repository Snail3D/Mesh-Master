"""Tests for conversation-history assembly.

The bot's memory is the `messages` list rendered into a string. Two bugs made
it useless in practice: the budget was so small the AI saw almost nothing, and
truncation sliced mid-word so lines arrived as garbage.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "utilities"))


@pytest.fixture(scope="module")
def mm():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "mm_hist", str(Path(__file__).resolve().parent.parent / "mesh-master.py")
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["mm_hist"] = module
    spec.loader.exec_module(module)
    return module


def _seed(mm, sender, turns):
    for q, a in turns:
        e = mm.log_message(sender, q, direct=True, channel_idx=None, is_ai=False)
        mm.log_message("Mesh Master", a, reply_to=e.get("timestamp"),
                       direct=True, channel_idx=None, is_ai=True)


def test_history_includes_both_sides(mm):
    sender = "telegram_test_1"
    _seed(mm, sender, [("hello", "hi there")])
    text, _ = mm.build_ollama_history(sender_id=sender, is_direct=True)
    assert "hello" in text
    assert "hi there" in text


def test_history_preserves_early_turns_when_budget_allows(mm):
    """The 400-char default truncated real conversations to ~2 messages."""
    sender = "telegram_test_2"
    _seed(mm, sender, [
        ("my name is Eric and I live on Olive Avenue", "Got it Eric."),
        ("what is my name", "Eric."),
        ("what street do I live on", "Olive Avenue."),
    ])
    text, _ = mm.build_ollama_history(sender_id=sender, is_direct=True, max_chars=8000)
    assert "my name is Eric" in text
    assert "Olive Avenue" in text


def test_truncation_drops_whole_lines_not_characters(mm):
    """A character slice produced '0030703: hey...' instead of a whole line."""
    sender = "telegram_test_3"
    _seed(mm, sender, [
        ("first question here", "answer one"),
        ("second question", "answer two"),
        ("third question", "answer three"),
    ])
    for cap in (400, 120, 60, 30):
        text, _ = mm.build_ollama_history(sender_id=sender, is_direct=True, max_chars=cap)
        assert len(text) <= cap, f"cap={cap} len={len(text)}"
        for line in text.splitlines():
            assert line.startswith("Node_"), f"cap={cap} broken line {line!r}"


def test_truncation_keeps_most_recent(mm):
    sender = "telegram_test_4"
    _seed(mm, sender, [("oldest turn", "old answer"),
                       ("newest turn", "new answer")])
    text, _ = mm.build_ollama_history(sender_id=sender, is_direct=True, max_chars=70)
    assert "newest turn" in text
    assert "oldest turn" not in text


def test_history_is_per_sender(mm):
    _seed(mm, "telegram_a", [("secret from A", "ok A")])
    _seed(mm, "telegram_b", [("secret from B", "ok B")])
    text_a, _ = mm.build_ollama_history(sender_id="telegram_a", is_direct=True)
    text_b, _ = mm.build_ollama_history(sender_id="telegram_b", is_direct=True)
    assert "secret from A" in text_a and "secret from B" not in text_a
    assert "secret from B" in text_b and "secret from A" not in text_b


def test_no_history_for_unknown_sender(mm):
    text, truncated = mm.build_ollama_history(sender_id="nobody_at_all", is_direct=True)
    assert text == ""
    assert truncated is False
