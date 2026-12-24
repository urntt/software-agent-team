"""Verify telemetry source, visible text selection, redaction, and bounds."""

from __future__ import annotations

import json

from software_agent_team.budgets import AgentBudget, AgentBudgetLedger, BudgetAuthority
from software_agent_team.terminal_metrics import TerminalRunMetrics
from software_agent_team.terminal_presentation import (
    display_text,
    invocation_preview,
    native_stream_run_id,
    stream_preview,
    tool_preview,
)


def test_context_uses_latest_attributed_request_and_compaction_invalidates_it() -> None:
    def message(tokens):
        return {
            "type": "message",
            "message": {
                "role": "assistant",
                "provider": "provider",
                "model": "model",
                "usage": {"input": tokens, "cacheRead": 20, "cacheWrite": 3},
                "content": [
                    {"type": "thinking", "thinking": "PRIVATE REASONING"},
                    {"type": "text", "text": "Visible output"},
                ],
            },
        }

    records = [message(100), message(40)]
    result = invocation_preview(records, session_id="current", model="provider/model")
    assert result.context_input_tokens == 63
    assert result.model_text == "Visible output"
    assert "PRIVATE" not in result.model_dump_json()
    compacted = invocation_preview(
        [*records, {"type": "compaction"}], session_id="current", model="provider/model"
    )
    assert compacted.context_input_tokens is None
    mismatch = invocation_preview(records, session_id="current", model="other/model")
    assert mismatch.context_input_tokens is None and not mismatch.model_text


def test_stream_only_projects_current_session_visible_events_and_redacts(
    monkeypatch,
) -> None:
    key = "fixture-private-credential-123"
    monkeypatch.setenv("EXAMPLE_API_KEY", key)
    records = [
        {
            "sessionId": "other",
            "event": "assistant_text_stream",
            "evtType": "text_delta",
            "content": "OTHER SESSION",
        },
        {
            "sessionId": "current",
            "event": "assistant_thinking_stream",
            "evtType": "thinking_delta",
            "content": "PRIVATE THINKING",
        },
        {
            "sessionId": "current",
            "event": "assistant_text_stream",
            "evtType": "text_delta",
            "content": "Working " + key + "\x1b[2J",
        },
    ]
    raw = "\n".join(json.dumps(record) for record in records).encode()
    text = display_text(stream_preview(raw, session_id="current"))
    assert "Working" in text and "[redacted]" in text
    assert key not in text and "OTHER SESSION" not in text and "PRIVATE" not in text
    assert "\x1b" not in text
    assert len(display_text("a" * 100000, limit=1000)) == 1000
    assert "hidden" not in display_text("hello <think>hidden</think> world")
    boundary = "a" * (65536 - 12) + key
    for raw in (boundary, boundary[:65536]):
        preview = display_text(raw, limit=1000, tail=True)
        assert key[:12] not in preview and preview.endswith("[redacted]")
    tool = tool_preview(
        "exec",
        {"command": "python app.py --api-key=sk-examplekey"},
        result="password=private",
    )
    assert (
        "sk-examplekey" not in tool.model_dump_json()
        and "password=[redacted]" in tool.result
    )
    submission = tool_preview(
        "sat_submit_artifact", {"artifact": "OPAQUE CONTENT"}, result="OPAQUE RESULT"
    )
    assert "OPAQUE" not in submission.model_dump_json()


def test_display_text_redacts_regex_credentials_across_source_bound() -> None:
    credentials = (
        "sk-regexonlysecretvalue123456",
        "Bearer regexOnlyBearerTokenValue",
        "api_key=regexOnlyAssignmentSecret",
        "password=regexOnlyPasswordSecret",
    )
    for credential in credentials:
        straddling = "n" * (65536 - 13) + " " + credential
        preview = display_text(straddling, limit=1000, tail=True)
        assert credential[:12] not in preview
        assert credential not in preview
        assert preview.endswith("[redacted]")
    clipped_marker = "n" * (65536 - 4) + " sk-regexonlysecretvalue123456"
    clipped_preview = display_text(clipped_marker, limit=1000, tail=True)
    assert "sk-" not in clipped_preview
    assert "regexonly" not in clipped_preview
    assert clipped_preview.endswith("[redacted]")


def test_native_frames_bind_private_run_id_without_session_id_and_reset_text() -> None:
    def frame(kind, delta="", **metadata):
        return {
            "ts": "2026-09-30T00:00:00Z",
            "event": "assistant_text_stream",
            "runId": "native-current",
            "evtType": kind,
            "content": "",
            "delta": delta,
            **metadata,
        }

    records = [
        frame("text_start"),
        frame("text_delta", "visible "),
        frame("text_delta", "WRONG RUN", runId="other-run"),
        frame("text_delta", "WRONG SESSION", sessionId="other-session"),
        {"event": "assistant_message_end", "rawThinking": "PRIVATE"},
        frame("thinking_delta", "PRIVATE"),
        frame("text_delta", "stream"),
    ]
    raw = "\n".join(json.dumps(record) for record in records).encode()
    identity = native_stream_run_id(raw)
    assert identity == "native-current"
    assert stream_preview(raw, session_id="current") == ""
    assert (
        stream_preview(
            raw, session_id="current", runtime_run_id=identity, previous="old request"
        )
        == "visible stream"
    )


def test_global_clock_updates_without_events_and_context_is_not_ledger_total() -> None:
    clock = [10.0]
    ledger = AgentBudgetLedger(
        AgentBudget(authority=BudgetAuthority.USER_TASK, max_estimated_cost_usd="1")
    )
    metrics = TerminalRunMetrics(
        ledger=ledger,
        model_windows={"provider/model": 8192},
        monotonic=lambda: clock[0],
    )
    metrics.observe(
        "writer",
        "provider/model",
        invocation_preview([], session_id="one", model="provider/model"),
    )
    clock[0] = 17.0
    lines = "\n".join(metrics())
    assert "00:00:07 elapsed" in lines
    assert "unavailable / 8192" in lines
    assert "Git · unavailable" in lines
