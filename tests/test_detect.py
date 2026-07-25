from __future__ import annotations

import json

import pytest

from atrium.detect.detector import ActionItemDetector, parse_action_items
from atrium.detect.window import ConversationWindow
from atrium.models import ConversationEvent, EventKind, Source
from atrium.settings import get_settings
from atrium.store import Store

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _event(
    text: str,
    space_id: str = "space1",
    speaker: str = "Alice",
    ts: int | None = None,
) -> ConversationEvent:
    evt = ConversationEvent(
        space_id=space_id,
        source=Source.MEETING_TRANSCRIPT,
        kind=EventKind.UTTERANCE,
        speaker=speaker,
        text=text,
    )
    if ts is not None:
        evt = evt.model_copy(update={"ts": ts})
    return evt


_GOOD_JSON = json.dumps(
    {
        "action_items": [
            {
                "title": "Create Q3 sales chart",
                "brief": "Create a bar chart from the Q3 sales data in data/sales_q3.csv "
                "showing revenue by region.",
                "requester": "Alice",
                "confidence": 0.9,
                "evidence_quotes": ["can you make a chart from the Q3 data?"],
            }
        ]
    }
)


@pytest.fixture
async def store(tmp_path):
    s = Store(tmp_path / "t.db")
    await s.connect()
    yield s
    await s.close()


# ---------------------------------------------------------------------------
# ConversationWindow tests
# ---------------------------------------------------------------------------


def test_should_detect_false_with_no_events():
    w = ConversationWindow("s1")
    assert not w.should_detect(quiet_seconds=8.0, max_events=25)


def test_should_detect_true_after_quiet_period():
    w = ConversationWindow("s1")
    evt = _event("Let's analyze the Q3 report carefully and update the pipeline", ts=1_000_000)
    w.add(evt)
    # Not quiet yet (4 s elapsed)
    assert not w.should_detect(quiet_seconds=8.0, max_events=25, now=1_004_000)
    # Quiet period satisfied (10 s elapsed)
    assert w.should_detect(quiet_seconds=8.0, max_events=25, now=1_010_000)


def test_should_detect_true_at_max_events():
    w = ConversationWindow("s1")
    for i in range(25):
        w.add(_event(f"We should really fix the authentication bug in issue #{i}"))
    assert w.should_detect(quiet_seconds=8.0, max_events=25)


def test_should_detect_false_after_mark_analyzed_no_new_input():
    """Regression: mark_analyzed must prevent re-firing on stale text."""
    w = ConversationWindow("s1")
    evt = _event("Please update the README with the new setup steps", ts=1_000_000)
    w.add(evt)
    now = 1_010_000
    assert w.should_detect(quiet_seconds=8.0, max_events=25, now=now)
    w.mark_analyzed()
    # Same now, no new events — must not re-fire.
    assert not w.should_detect(quiet_seconds=8.0, max_events=25, now=now)


def test_new_events_after_mark_analyzed_re_trigger():
    w = ConversationWindow("s1")
    evt = _event("First substantive message here", ts=1_000_000)
    w.add(evt)
    w.mark_analyzed()
    # New event at t+10s
    evt2 = _event("Second message about updating the config file", ts=1_005_000)
    w.add(evt2)
    assert w.should_detect(quiet_seconds=8.0, max_events=25, now=1_015_000)


def test_backchannel_only_never_triggers():
    w = ConversationWindow("s1")
    for word in ["yeah", "ok", "mhm", "right", "sure", "cool"]:
        w.add(_event(word, ts=1_000_000))
    # Plenty of time elapsed — but no substantive events, so must not trigger.
    assert not w.should_detect(quiet_seconds=8.0, max_events=25, now=2_000_000)


def test_backchannel_updates_quiet_clock_but_does_not_count():
    """Backchannel resets the quiet-time clock without adding to new_count."""
    w = ConversationWindow("s1")
    evt_sub = _event("Can you run the test suite and report results?", ts=1_000_000)
    w.add(evt_sub)
    # Backchannel at t+7s resets clock
    w.add(_event("yeah", ts=1_007_000))
    # At t+9s the clock was reset to t+7s, so only 2s have elapsed — not quiet yet.
    assert not w.should_detect(quiet_seconds=8.0, max_events=25, now=1_009_000)
    # At t+16s we are 9s past the last backchannel — now quiet.
    assert w.should_detect(quiet_seconds=8.0, max_events=25, now=1_016_000)


def test_transcript_renders_speaker_lines():
    w = ConversationWindow("s1")
    w.add(_event("Hello there", speaker="Alice"))
    w.add(_event("How are you doing today", speaker="Bob"))
    t = w.transcript()
    assert "Alice: Hello there" in t
    assert "Bob: How are you doing today" in t


def test_transcript_limit():
    w = ConversationWindow("s1")
    for i in range(5):
        w.add(_event(f"Message number {i}"))
    lines = w.transcript(limit=3).splitlines()
    assert len(lines) == 3
    assert "Message number 4" in lines[-1]


def test_recent_speakers_order():
    w = ConversationWindow("s1")
    w.add(_event("hello there", speaker="Alice"))
    w.add(_event("good morning", speaker="Bob"))
    w.add(_event("how are you", speaker="Alice"))  # duplicate
    assert w.recent_speakers() == ["Alice", "Bob"]


# ---------------------------------------------------------------------------
# parse_action_items tests
# ---------------------------------------------------------------------------


def test_parse_clean_json():
    items = parse_action_items(_GOOD_JSON, "s1")
    assert len(items) == 1
    assert items[0].title == "Create Q3 sales chart"
    assert items[0].confidence == 0.9
    assert items[0].space_id == "s1"


def test_parse_fenced_json():
    fenced = f"```json\n{_GOOD_JSON}\n```"
    items = parse_action_items(fenced, "s1")
    assert len(items) == 1
    assert items[0].title == "Create Q3 sales chart"


def test_parse_json_with_leading_prose():
    prose = f"Here is the analysis:\n\n{_GOOD_JSON}\n\nLet me know if you need more."
    items = parse_action_items(prose, "s1")
    assert len(items) == 1


def test_parse_bare_list():
    bare = json.dumps(
        [
            {
                "title": "Fix login bug",
                "brief": "Fix the authentication bug in src/auth.py that causes login failures.",
                "requester": "Bob",
                "confidence": 0.8,
                "evidence_quotes": ["the login is broken"],
            }
        ]
    )
    items = parse_action_items(bare, "s1")
    assert len(items) == 1
    assert items[0].title == "Fix login bug"


def test_parse_malformed_returns_empty():
    assert parse_action_items("", "s1") == []
    assert parse_action_items("   ", "s1") == []
    assert parse_action_items("not json at all!!!", "s1") == []
    assert parse_action_items("{broken json", "s1") == []


def test_parse_confidence_clamping():
    raw = json.dumps(
        {
            "action_items": [
                {
                    "title": "Deploy the service",
                    "brief": "Deploy the user-service to production using the deploy.sh script.",
                    "requester": "Alice",
                    "confidence": 1.5,  # over 1.0
                    "evidence_quotes": [],
                }
            ]
        }
    )
    items = parse_action_items(raw, "s1")
    assert items[0].confidence == 1.0

    raw2 = json.dumps(
        {
            "action_items": [
                {
                    "title": "Deploy the service",
                    "brief": "Deploy the user-service to production.",
                    "requester": "Alice",
                    "confidence": -0.3,  # below 0.0
                    "evidence_quotes": [],
                }
            ]
        }
    )
    items2 = parse_action_items(raw2, "s1")
    assert items2[0].confidence == 0.0


def test_parse_missing_title_skipped():
    raw = json.dumps(
        {
            "action_items": [
                {"title": "", "brief": "Something", "requester": "X", "confidence": 0.9},
                {"brief": "Also no title", "requester": "Y", "confidence": 0.8},
                {
                    "title": "Valid item",
                    "brief": "Valid brief with enough context.",
                    "requester": "Z",
                    "confidence": 0.7,
                },
            ]
        }
    )
    items = parse_action_items(raw, "s1")
    assert len(items) == 1
    assert items[0].title == "Valid item"


def test_parse_missing_brief_skipped():
    raw = json.dumps(
        {
            "action_items": [
                {"title": "Something", "brief": "", "requester": "X", "confidence": 0.9},
            ]
        }
    )
    assert parse_action_items(raw, "s1") == []


# ---------------------------------------------------------------------------
# ActionItemDetector tests
# ---------------------------------------------------------------------------


async def test_confidence_filter(store):
    low_conf = json.dumps(
        {
            "action_items": [
                {
                    "title": "Vague thing maybe",
                    "brief": "Do something vague with some file somewhere.",
                    "requester": "Alice",
                    "confidence": 0.3,  # below default 0.6
                    "evidence_quotes": [],
                }
            ]
        }
    )

    async def stub(_t: str) -> str:
        return low_conf

    detector = ActionItemDetector(store=store, extract_fn=stub)
    settings = get_settings()
    for i in range(settings.max_events_before_detect):
        result = await detector.offer(
            _event(f"We should probably update the authentication system at some point {i}")
        )
    assert result == []


async def test_dedupe_same_item_twice(store):
    """Offering an equivalent action item in a second cycle returns nothing."""
    call_count = 0

    async def stub(_t: str) -> str:
        nonlocal call_count
        call_count += 1
        return _GOOD_JSON

    detector = ActionItemDetector(store=store, extract_fn=stub)
    settings = get_settings()
    space = "space_dedupe"

    # First cycle: fill up max_events
    result1: list = []
    for i in range(settings.max_events_before_detect):
        result1 = await detector.offer(
            _event(f"Please generate a chart of Q3 sales by region, iteration {i}", space_id=space)
        )
    assert len(result1) == 1, "first cycle should return one item"

    # Second cycle: same stub returns the same item — dedupe must suppress it
    result2: list = []
    for i in range(settings.max_events_before_detect):
        result2 = await detector.offer(
            _event(f"Another Q3 chart request round {i}", space_id=space)
        )
    assert result2 == [], "second cycle must be suppressed by dedupe"
    assert call_count == 2


async def test_extract_fn_exception_returns_empty(store):
    async def boom(_t: str) -> str:
        raise RuntimeError("model timeout")

    detector = ActionItemDetector(store=store, extract_fn=boom)
    settings = get_settings()
    result: list = []
    for i in range(settings.max_events_before_detect):
        result = await detector.offer(
            _event(f"We need to update the pipeline configuration file immediately {i}")
        )
    # Must not propagate; must return [].
    assert result == []


async def test_full_happy_path(store):
    """Feed enough events to trigger detection; verify item is persisted and returned."""

    async def stub(_t: str) -> str:
        return _GOOD_JSON

    detector = ActionItemDetector(store=store, extract_fn=stub)
    settings = get_settings()
    space = "space_happy"

    result: list = []
    for i in range(settings.max_events_before_detect):
        result = await detector.offer(
            _event(
                f"Can you please create a chart from the Q3 sales data in data/sales_q3.csv {i}",
                space_id=space,
            )
        )

    assert len(result) == 1
    item = result[0]
    assert item.title == "Create Q3 sales chart"
    assert item.space_id == space
    assert item.confidence == 0.9

    # Verify the item is in the store (dedupe key should be present)
    from_db = await store.recent_dedupe_keys(space, since_ms=0)
    assert item.dedupe_key() in from_db


async def test_concurrent_space_isolation(store):
    """Events from different spaces maintain separate windows."""
    calls: list[str] = []

    async def stub(transcript: str) -> str:
        calls.append(transcript)
        return json.dumps(
            {
                "action_items": [
                    {
                        "title": f"Task for space {'A' if 'spaceA' in transcript else 'B'}",
                        "brief": "Detailed task description with all necessary context.",
                        "requester": "Alice",
                        "confidence": 0.85,
                        "evidence_quotes": ["do this now"],
                    }
                ]
            }
        )

    detector = ActionItemDetector(store=store, extract_fn=stub)
    settings = get_settings()

    results_a: list = []
    results_b: list = []
    for i in range(settings.max_events_before_detect):
        results_a = await detector.offer(
            _event(f"spaceA update the config file with new credentials {i}", space_id="spaceA")
        )
        results_b = await detector.offer(
            _event(f"spaceB run the test suite and fix failures {i}", space_id="spaceB")
        )

    assert len(results_a) == 1
    assert len(results_b) == 1
    assert results_a[0].space_id == "spaceA"
    assert results_b[0].space_id == "spaceB"


# ---------------------------------------------------------------------------
# Telling the model what it already found
# ---------------------------------------------------------------------------


async def test_known_titles_are_sent_to_the_model_on_later_passes(store):
    """The window is cumulative, so later passes must name what was already captured.

    Without this the model re-reads old conversation and re-proposes the same work in
    fresh wording, which the exact-match dedupe cannot catch.
    """
    prompts: list[str] = []

    async def stub(text: str) -> str:
        prompts.append(text)
        return _GOOD_JSON

    detector = ActionItemDetector(store=store, extract_fn=stub)
    settings = get_settings()
    space = "space_known_titles"

    for i in range(settings.max_events_before_detect):
        await detector.offer(_event(f"Please chart the Q3 sales by region {i}", space_id=space))
    for i in range(settings.max_events_before_detect):
        await detector.offer(_event(f"Still talking about Q3 {i}", space_id=space))

    assert len(prompts) == 2
    assert "ALREADY CAPTURED" not in prompts[0], "nothing captured yet on the first pass"
    assert "ALREADY CAPTURED" in prompts[1]
    assert "Create Q3 sales chart" in prompts[1]


def test_known_items_block_is_omitted_when_nothing_captured():
    from atrium.detect.detector import _with_known_items

    assert _with_known_items("Alice: hello", []) == "Alice: hello"


def test_known_items_block_lists_every_title():
    from atrium.detect.detector import _with_known_items

    out = _with_known_items("Alice: hello", ["Write the runbook", "Post to Slack"])
    assert "Alice: hello" in out
    assert "- Write the runbook" in out
    assert "- Post to Slack" in out
