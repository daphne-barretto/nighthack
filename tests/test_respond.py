"""The fast path, and the contract that keeps it honest.

The escalation token is the whole safety story here: this path has no tools, so
the only alternative to handing off is guessing. These tests pin the parsing of
that contract, and the end-to-end behaviour against a deterministic backend.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from atrium.agent.backends.local import LocalBackend
from atrium.models import ConversationEvent, EventKind, Source
from atrium.respond import ESCALATE_TOKEN, Answer, Responder, parse_answer
from atrium.settings import Settings
from atrium.store import Store

# ---------------------------------------------------------------------------
# Escalation contract
# ---------------------------------------------------------------------------


def test_a_plain_answer_is_usable():
    result = parse_answer("576")
    assert result.usable
    assert result.text == "576"
    assert not result.escalate


def test_the_escalation_token_hands_off():
    result = parse_answer(f"{ESCALATE_TOKEN}: needs to read the CSV")
    assert result.escalate
    assert not result.usable
    assert "csv" in result.reason.lower()


def test_the_token_is_recognised_without_a_colon():
    assert parse_answer(f"{ESCALATE_TOKEN} must run code").escalate


def test_the_token_only_counts_at_the_start():
    # An answer that happens to discuss tooling is still an answer.
    result = parse_answer(f"The build needs tools. Specifically {ESCALATE_TOKEN} is a token.")
    assert result.usable


def test_empty_output_escalates_rather_than_posting_nothing():
    assert parse_answer("").escalate
    assert parse_answer("   \n ").escalate


def test_code_fences_are_stripped():
    assert parse_answer("```\n576\n```").text == "576"
    assert parse_answer("```json\n{\"a\": 1}\n```").text == '{"a": 1}'


def test_markdown_headers_are_flattened():
    # A '###' renders as literal noise in a Zoom chat message.
    assert parse_answer("### Result\n576").text == "Result\n576"


# ---------------------------------------------------------------------------
# End to end against a deterministic backend
# ---------------------------------------------------------------------------


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "t.db")
    await s.connect()
    yield s
    await s.close()


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


async def test_answers_a_question_using_meeting_context(store: Store):
    for speaker, text in [
        ("Dana", "Cohort A finished Q3 at 82 percent."),
        ("Priya", "B was 61 and C was around 74."),
    ]:
        await store.add_event(
            ConversationEvent(
                space_id="s1",
                source=Source.MEETING_TRANSCRIPT,
                kind=EventKind.UTTERANCE,
                speaker=speaker,
                text=text,
            )
        )

    backend = LocalBackend(answer="82, 61 and 74 percent.")
    responder = Responder(backend, store, _settings())
    result = await responder.answer("s1", "what were the three cohort numbers?")

    assert result.usable
    assert result.text == "82, 61 and 74 percent."
    # The conversation must actually reach the model, or context-dependent
    # questions silently degrade to general knowledge.
    _, prompt = backend.calls[0]
    assert "Cohort A finished Q3 at 82 percent." in prompt
    assert "what were the three cohort numbers?" in prompt


async def test_arithmetic_works_with_no_model_at_all(store: Store):
    responder = Responder(LocalBackend(), store, _settings())
    result = await responder.answer("s1", "What is 12 percent of 4800?")
    assert result.text == "576"


async def test_a_backend_failure_escalates_instead_of_raising(store: Store):
    class Broken(LocalBackend):
        async def answer(self, *a, **kw):
            raise RuntimeError("backend exploded")

    responder = Responder(Broken(), store, _settings())
    result = await responder.answer("s1", "anything")
    assert result.escalate
    assert not result.usable


async def test_a_timeout_escalates(store: Store):
    class Slow(LocalBackend):
        async def answer(self, *a, **kw):
            raise TimeoutError

    result = await Responder(Slow(), store, _settings()).answer("s1", "anything")
    assert result.escalate
    assert "timed out" in result.reason


async def test_an_empty_request_never_reaches_the_backend(store: Store):
    backend = LocalBackend()
    result = await Responder(backend, store, _settings()).answer("s1", "   ")
    assert result.escalate
    assert backend.calls == []


async def test_missing_context_does_not_break_the_answer(store: Store):
    # A brand-new space has no history; the question should still be answered.
    result = await Responder(LocalBackend(answer="Paris"), store, _settings()).answer(
        "brand-new", "capital of France?"
    )
    assert result.text == "Paris"


def test_answer_usability_is_explicit():
    assert Answer(text="hi").usable
    assert not Answer(text="hi", escalate=True).usable
    assert not Answer().usable
