"""Tests for the immutable Maker-Checker pass in AiClient (`pass | fail | uncertain`).

Verifies:
  - Maker runs on `worker` (`gemini-4-hydrogen`), Checker on `judge` (`gemini-4-neon`).
  - Checker NEVER rewrites Maker output (`korrigierte_antwort` is absent); Maker history stays immutable.
  - On `fail`, Maker is retried with Checker objections up to `MAX_CHECKER_ROUNDS` (2), then flagged.
  - On `uncertain` or Checker crash, Maker output is preserved and flagged `needs_human_review=True`.
"""

import asyncio
import json

import pytest

pytest.importorskip("google.genai")

from src.clients.ai_client import AiClient

TASK_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}

MAKER_DRAFT_1 = {"answer": "Ja, die Leitlinie liegt vor."}
MAKER_DRAFT_2 = {"answer": "Nein, die Leitlinie fehlt (Beleg: A.0, S. 3)."}


def _client(responses, enabled=True):
    """An AiClient whose generate_json_response replays `responses` in order."""
    client = AiClient.__new__(AiClient)
    client.model = "gemini-4-hydrogen"
    client.judge_model = "gemini-4-neon"
    client.models = {"worker": "gemini-4-hydrogen", "judge": "gemini-4-neon"}
    client.system_message = "x"
    client.checker_enabled = enabled
    client.checker_prompt_template = "Prüfe:\n{original_prompt}\n---\n{antwort_json}"
    client.checker_log = []
    client.calls = []

    async def fake_generate(
        prompt, json_schema, gcs_uris=None, request_context_log="", max_retries=None, thinking_level=None, role="worker"
    ):
        client.calls.append({
            "prompt": prompt,
            "schema": json_schema,
            "log": request_context_log,
            "thinking_level": thinking_level,
            "role": role,
        })
        result = responses[len(client.calls) - 1]
        if isinstance(result, Exception):
            raise result
        return result

    client.generate_json_response = fake_generate
    return client


def _run(client, **kwargs):
    return asyncio.run(client.generate_checked_json_response(
        prompt="Liegt eine Sicherheitsleitlinie vor?",
        json_schema=TASK_SCHEMA,
        request_context_log="Chapter-3: leitlinie",
        **kwargs,
    ))


def test_disabled_checker_makes_a_single_call():
    client = _client([MAKER_DRAFT_1], enabled=False)
    assert _run(client) == MAKER_DRAFT_1
    assert len(client.calls) == 1
    assert client.checker_log == []


def test_approved_answer_is_passed_through():
    client = _client([MAKER_DRAFT_1, {"verdict": "pass", "probleme": []}])
    assert _run(client) == MAKER_DRAFT_1
    assert len(client.calls) == 2
    assert client.calls[0]["role"] == "worker"
    assert client.calls[1]["role"] == "judge"
    entry = client.checker_log[0]
    assert entry["verdict"] == "pass"
    assert entry["freigabe"] is True
    assert entry["needs_human_review"] is False
    assert entry["korrektur_uebernommen"] is False


def test_fail_verdict_triggers_maker_retry_and_preserves_maker_history():
    client = _client([
        MAKER_DRAFT_1,
        {"verdict": "fail", "probleme": ["Beleg fehlt", "Kategorie zu milde"]},
        MAKER_DRAFT_2,
        {"verdict": "pass", "probleme": []},
    ])
    assert _run(client) == MAKER_DRAFT_2
    assert len(client.calls) == 4
    assert "Beleg fehlt" in client.calls[2]["prompt"]
    assert client.calls[2]["role"] == "worker"
    entry = client.checker_log[0]
    assert entry["verdict"] == "pass"
    assert entry["maker_attempts"] == 2
    assert entry["needs_human_review"] is False
    assert entry["maker_history"] == [MAKER_DRAFT_1, MAKER_DRAFT_2]


def test_exhausted_maker_retries_cap_at_two_and_flag_human_review():
    bad = {"verdict": "fail", "probleme": ["Widerspruch bleibt"]}
    client = _client([MAKER_DRAFT_1, bad, MAKER_DRAFT_1, bad, MAKER_DRAFT_2, bad])
    assert _run(client) == MAKER_DRAFT_2
    # Initial Maker + 2 Maker retries = 3 Maker calls + 3 Checker calls = 6 calls total.
    assert len(client.calls) == 6
    entry = client.checker_log[0]
    assert entry["verdict"] == "fail"
    assert entry["maker_attempts"] == 3
    assert entry["needs_human_review"] is True
    assert len(entry["maker_history"]) == 3


def test_uncertain_verdict_does_not_retry_and_flags_human_review():
    client = _client([MAKER_DRAFT_1, {"verdict": "uncertain", "probleme": ["Nur vor Ort prüfbar"]}])
    assert _run(client) == MAKER_DRAFT_1
    assert len(client.calls) == 2
    entry = client.checker_log[0]
    assert entry["verdict"] == "uncertain"
    assert entry["freigabe"] is None
    assert entry["needs_human_review"] is True


def test_checker_failure_fails_open_with_human_review_flag():
    client = _client([MAKER_DRAFT_1, RuntimeError("Vertex 503")])
    assert _run(client) == MAKER_DRAFT_1
    entry = client.checker_log[0]
    assert entry["verdict"] is None
    assert entry["needs_human_review"] is True
    assert any("Checker-Aufruf fehlgeschlagen" in p for p in entry["probleme"])


def test_checker_prompt_carries_task_and_answer_without_format_errors():
    """Both the task prompt and the answer contain JSON braces; str.format would choke."""
    client = _client([MAKER_DRAFT_1, {"verdict": "pass", "probleme": []}])
    asyncio.run(client.generate_checked_json_response(
        prompt='Prüfe diese Daten: {"id": "ISMS.1.A1", "level": "B"}',
        json_schema=TASK_SCHEMA,
        request_context_log="3.6.1-Q3",
    ))
    checker_prompt = client.calls[1]["prompt"]
    assert '{"id": "ISMS.1.A1", "level": "B"}' in checker_prompt
    assert MAKER_DRAFT_1["answer"] in checker_prompt
    assert "{original_prompt}" not in checker_prompt
    assert "{antwort_json}" not in checker_prompt


def test_checker_runs_on_judge_role_at_checker_thinking_level_without_rewrite_field(monkeypatch):
    from src.clients import ai_client as ai_client_module
    monkeypatch.setattr(ai_client_module, "CHECKER_THINKING_LEVEL", "high")
    client = _client([MAKER_DRAFT_1, {"verdict": "pass", "probleme": []}])
    _run(client)
    assert client.calls[0]["thinking_level"] is None
    assert client.calls[1]["thinking_level"] == "high"
    assert client.calls[1]["role"] == "judge"
    assert client.checker_log[0]["checker_model"] == "gemini-4-neon"
    checker_schema = client.calls[1]["schema"]
    assert set(checker_schema["required"]) == {"verdict", "probleme"}
    assert "korrigierte_antwort" not in checker_schema["properties"]
    assert set(checker_schema["properties"]["verdict"]["enum"]) == {"pass", "fail", "uncertain"}
    assert client.calls[1]["log"].startswith("Checker[")


def test_build_checker_schema_does_not_mutate_the_task_schema():
    before = json.dumps(TASK_SCHEMA, sort_keys=True)
    AiClient._build_checker_schema(TASK_SCHEMA)
    assert json.dumps(TASK_SCHEMA, sort_keys=True) == before
