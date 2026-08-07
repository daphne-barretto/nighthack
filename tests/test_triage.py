"""Triage is the gate in front of every model call, so it gets exhaustive tests.

Two failure modes matter and they pull in opposite directions:

* a missed DIRECT means somebody said "Atrium, do X" and nothing happened, which
  reads as broken;
* a spurious CANDIDATE means an agent starts working on a passing remark, which
  reads as unsafe.

The ambient corpus at the bottom is the real guard against the second one.
"""

from __future__ import annotations

import pytest

from atrium.detect.triage import (
    Intent,
    Mode,
    classify_mode,
    strip_wake_word,
    triage,
)

# ---------------------------------------------------------------------------
# Wake word
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Atrium, plot 1 2 3", "plot 1 2 3"),
        ("atrium plot 1 2 3", "plot 1 2 3"),
        ("Hey Atrium, plot 1 2 3", "plot 1 2 3"),
        ("hey atrium plot 1 2 3", "plot 1 2 3"),
        ("OK Atrium — plot 1 2 3", "plot 1 2 3"),
        ("Hello Atrium: plot 1 2 3", "plot 1 2 3"),
        ("@atrium plot 1 2 3", "plot 1 2 3"),
        ("Yo atrium, what's 12% of 4800?", "what's 12% of 4800?"),
        # Mid-sentence @mention is how people address bots in chat.
        ("Could someone — @atrium make a chart of that", "make a chart of that"),
    ],
)
def test_wake_word_is_stripped(text, expected):
    assert strip_wake_word(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "plot 1 2 3",
        "Adrian, can you plot 1 2 3",  # a real name must never wake it
        "the atrium of the building is nice",  # not leading, not @-mentioned
        "",
        "   ",
    ],
)
def test_wake_word_absent(text):
    assert strip_wake_word(text) is None


def test_transcription_variants_still_wake():
    # Speech-to-text mangles the name constantly; a one-edit miss must still land.
    for variant in ["Atrius, plot 1 2 3", "Atriun plot 1 2 3", "Attrium, plot 1 2 3"]:
        assert strip_wake_word(variant) == "plot 1 2 3", variant


def test_bare_name_is_addressed_but_has_no_request():
    result = triage("Atrium?")
    assert result.intent is Intent.DIRECT
    assert "no-request" in result.signals


def test_custom_wake_word():
    assert strip_wake_word("Jarvis, plot 1 2 3", wake_words=("jarvis",)) == "plot 1 2 3"
    assert strip_wake_word("Atrium, plot 1 2 3", wake_words=("jarvis",)) is None


# ---------------------------------------------------------------------------
# Mode classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "plot the Q3 numbers as a line chart",
        "make a bar chart of those figures",
        "write up a summary doc",
        "generate a CSV of the attendees",
        "draft an email to the vendor",
        "build a deck for the review",
        "export that to a spreadsheet",
        "open an issue for the calibration bug",
        "send this to the team in Slack",
        "file a ticket for it",
        "schedule a follow-up for Thursday",
    ],
)
def test_deliverable_mode(text):
    mode, _, _ = classify_mode(text)
    assert mode is Mode.DELIVERABLE, f"{text!r} -> {mode}"


@pytest.mark.parametrize(
    "text",
    [
        "what's 12 percent of 4800?",
        "who was on the call last Tuesday?",
        "how many units did we ship in Q3",
        "why did the calibration drift",
        "remind me what we decided about pricing",
        "tell me the three cohort numbers again",
        "summarize what we just discussed",
        "what did Dana say about the deadline",
    ],
)
def test_answer_mode(text):
    mode, _, _ = classify_mode(text)
    assert mode is Mode.ANSWER, f"{text!r} -> {mode}"


@pytest.mark.parametrize(
    "text,expected",
    [
        ('post "standup moved to 10am" in the chat', "standup moved to 10am"),
        ("send 'we are running 5 late' to the chat", "we are running 5 late"),
        ("say exactly: the build is green", "the build is green"),
        ("type in chat: link coming shortly", "link coming shortly"),
    ],
)
def test_echo_mode_extracts_literal_text(text, expected):
    mode, echo, _ = classify_mode(text)
    assert mode is Mode.ECHO
    assert echo == expected


def test_a_question_about_a_chart_is_not_a_request_to_build_one():
    # The distinction that keeps Atrium from redrawing a chart every time
    # somebody mentions it.
    mode, _, _ = classify_mode("does the chart look right to you?")
    assert mode is Mode.ANSWER


# ---------------------------------------------------------------------------
# Direct address end-to-end
# ---------------------------------------------------------------------------


def test_direct_address_is_immediate_and_carries_the_request():
    result = triage("Atrium, plot 1 2 3 as a line chart")
    assert result.intent is Intent.DIRECT
    assert result.immediate
    assert result.mode is Mode.DELIVERABLE
    assert result.request == "plot 1 2 3 as a line chart"
    assert result.score == 1.0


def test_direct_address_wins_over_every_ambient_veto():
    # "I wonder" would kill an ambient candidate; addressed by name it must not.
    result = triage("Atrium, I wonder what 15% of 200 is")
    assert result.intent is Intent.DIRECT


def test_direct_echo_needs_no_model():
    result = triage('Atrium, post "standup moved to 10am" in the chat')
    assert result.intent is Intent.DIRECT
    assert result.mode is Mode.ECHO
    assert result.echo_text == "standup moved to 10am"


# ---------------------------------------------------------------------------
# Ambient: the precision corpus
# ---------------------------------------------------------------------------

AMBIENT_REQUESTS = [
    "Could you plot the Q3 weekly results for all three cohorts?",
    "Can you write up the calibration fix in the runbook?",
    "Priya, can you make a chart of those numbers before the review?",
    "We need to draft an email to the vendor about the delay.",
    "Let's document the rollback steps somewhere.",
    "Please generate a CSV of everyone who attended.",
    "Someone should file a ticket for the flaky test.",
]

AMBIENT_NOISE = [
    # backchannel
    "yeah", "mhm", "got it", "sounds good", "for sure",
    # discussion with no ask
    "I think the numbers looked fine last quarter.",
    "The chart we saw yesterday was pretty convincing.",
    "That's roughly what I remember from the review.",
    # hypotheticals
    "I wonder if we should switch to TypeScript at some point.",
    "It would be nice to have a dashboard for this eventually.",
    "We could maybe chart that down the road.",
    # already handled
    "I already sent that to the vendor.",
    "That's done, I posted it this morning.",
    # meeting logistics
    "Can you hear me?",
    "You're muted.",
    "Can you see my screen?",
    "One sec, let me share.",
    "Good morning everyone, how are you?",
]


@pytest.mark.parametrize("text", AMBIENT_REQUESTS)
def test_ambient_requests_become_candidates(text):
    result = triage(text)
    assert result.intent is Intent.CANDIDATE, f"{text!r} -> {result.intent} {result.signals}"


@pytest.mark.parametrize("text", AMBIENT_NOISE)
def test_ambient_noise_is_ignored(text):
    result = triage(text)
    assert result.intent is Intent.IGNORE, f"{text!r} -> {result.intent} {result.signals}"


def test_ambient_can_be_switched_off_entirely():
    assert triage("Could you plot the Q3 results?", ambient=False).intent is Intent.IGNORE
    # ...but being addressed by name still works.
    assert triage("Atrium, plot the Q3 results", ambient=False).intent is Intent.DIRECT


def test_noise_corpus_never_reaches_a_model():
    # The headline property: in a normal meeting, almost nothing costs anything.
    reached = [t for t in AMBIENT_NOISE if triage(t).actionable]
    assert reached == []


def test_signals_are_reported_for_explainability():
    result = triage("Could you plot the Q3 results as a chart?")
    assert "request-frame" in result.signals
    assert result.score > 0
