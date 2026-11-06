"""Tests for the AI -> command execution bridge.

The model cannot call functions, so it emits `CMD: /command ...` and the host
runs it. These tests cover parsing and the execute/summarise loop with the
model stubbed out.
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
        "mm_ai_cmd", str(Path(__file__).resolve().parent.parent / "mesh-master.py")
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["mm_ai_cmd"] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "text,expected",
    [
        ("CMD: /address a to b", "/address a to b"),
        ("Sure.\nCMD: /near fuel", "/near fuel"),
        ("```\nCMD: /near food 1216 Olive Ave\n```", "/near food 1216 Olive Ave"),
        ("CMD: `/address a to b`", "/address a to b"),
        ("CMD: /address a to b (2s)", "/address a to b"),
        ("CMD: /near fuel (0.5s)", "/near fuel"),
        ("no directive here", None),
        ("CMD: not a command", None),
        ("", None),
    ],
)
def test_extracts_single_directive(mm, text, expected):
    assert mm._extract_ai_command(text) == expected


def test_run_ai_command_returns_command_text(mm, monkeypatch):
    seen = {}

    def fake_parse(text, sender_id, is_direct, channel_idx, thread_root_ts=None, check_only=False):
        seen["text"] = text
        return mm.PendingReply("3.8mi ~8min", "test")

    monkeypatch.setattr(mm, "parse_incoming_text", fake_parse)
    out = mm._run_ai_command("/address a to b", "!u", True, None, None)
    assert out == "3.8mi ~8min"
    assert seen["text"] == "/address a to b"


def test_run_ai_command_sets_and_restores_flag(mm, monkeypatch):
    flags = []

    def fake_parse(*a, **k):
        flags.append(mm._AI_ISSUED_COMMAND)
        return mm.PendingReply("ok", "test")

    monkeypatch.setattr(mm, "parse_incoming_text", fake_parse)
    mm._run_ai_command("/near fuel", "!u", True, None, None)
    assert flags == [True]
    assert mm._AI_ISSUED_COMMAND is False


def test_run_ai_command_reports_failures(mm, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("nope")

    monkeypatch.setattr(mm, "parse_incoming_text", boom)
    out = mm._run_ai_command("/address a to b", "!u", True, None, None)
    assert "failed" in out.lower()


def test_resolve_executes_then_summarises(mm, monkeypatch):
    ran = []

    def fake_parse(text, *a, **k):
        ran.append(text)
        return mm.PendingReply("REAL DATA", "test")

    replies = iter(["Short summary."])
    monkeypatch.setattr(mm, "parse_incoming_text", fake_parse)
    monkeypatch.setattr(mm, "send_to_openai", lambda *a, **k: next(replies))

    out = mm.resolve_ai_commands("CMD: /address a to b", "!u", True, None, None, "sys")
    assert ran == ["/address a to b"]
    assert out == "Short summary."


def test_resolve_allows_one_followup_command(mm, monkeypatch):
    ran = []

    def fake_parse(text, *a, **k):
        ran.append(text)
        return mm.PendingReply(f"out of {text}", "test")

    replies = iter(["CMD: /near fuel", "Done."])
    monkeypatch.setattr(mm, "parse_incoming_text", fake_parse)
    monkeypatch.setattr(mm, "send_to_openai", lambda *a, **k: next(replies))

    out = mm.resolve_ai_commands("CMD: /address a to b", "!u", True, None, None, "sys")
    assert ran == ["/address a to b", "/near fuel"]
    assert out == "Done."


def test_resolve_is_bounded(mm, monkeypatch):
    """A model that keeps asking for commands must not loop forever."""
    calls = []

    def fake_parse(text, *a, **k):
        calls.append(text)
        return mm.PendingReply("data", "test")

    monkeypatch.setattr(mm, "parse_incoming_text", fake_parse)
    monkeypatch.setattr(mm, "send_to_openai", lambda *a, **k: "CMD: /near fuel")

    mm.resolve_ai_commands("CMD: /address a to b", "!u", True, None, None, "sys")
    assert len(calls) <= mm.AI_CMD_MAX_HOPS + 1


def test_plain_text_passes_through(mm, monkeypatch):
    monkeypatch.setattr(mm, "send_to_openai", lambda *a, **k: pytest.fail("should not call AI"))
    assert mm.resolve_ai_commands("just an answer", "!u", True, None, None, "sys") == "just an answer"
