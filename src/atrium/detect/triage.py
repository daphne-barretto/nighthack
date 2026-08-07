"""Zero-LLM triage: decide what an utterance is *before* paying for a model call.

This module is the reason Atrium can answer inside a sentence's worth of silence
instead of half a minute. Every utterance used to take the same route — wait for a
pause, ship the rolling window to an extractor model, wait for JSON, then spin up a
fresh agent session. That is the right pipeline for *ambient* work overheard in a
meeting, and completely the wrong one for "Atrium, what's 12% of 4,800?".

So triage runs first, locally, in microseconds, and answers three questions:

``intent``
    Did somebody actually ask for something? ``DIRECT`` means they said the wake
    word, so the request is unambiguous and the text itself is the brief — no
    extractor call, no debounce, no veto. ``CANDIDATE`` means the words look like a
    request but nobody addressed us, so it is worth an extractor pass later.
    ``IGNORE`` is everything else, which in a real meeting is the vast majority.

``mode``
    How expensive is the answer? ``ECHO`` needs no model at all, ``ANSWER`` needs one
    turn with no tools, ``DELIVERABLE`` needs the full agent with a workspace.

``request``
    The text to act on, with the wake word stripped.

Nothing here calls out to anything. That is the point: the decision that keeps
99% of a meeting from reaching a model has to be free, and it has to be
predictable enough to unit-test exhaustively.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

__all__ = [
    "Intent",
    "Mode",
    "Triage",
    "triage",
    "strip_wake_word",
    "DEFAULT_WAKE_WORDS",
]


class Intent(StrEnum):
    """Whether — and how directly — a human asked for something."""

    IGNORE = "ignore"
    """No request signal. Never reaches a model."""

    CANDIDATE = "candidate"
    """Looks like a request but nobody addressed us. Eligible for LLM extraction."""

    DIRECT = "direct"
    """Addressed to Atrium by name. The text *is* the brief — act immediately."""


class Mode(StrEnum):
    """How much machinery the request actually needs."""

    ECHO = "echo"
    """Post a literal string. No model call at all."""

    ANSWER = "answer"
    """Words back into the conversation. One model turn, no tools, no workspace."""

    DELIVERABLE = "deliverable"
    """A file or an external side effect. Needs the full agent."""


@dataclass(slots=True)
class Triage:
    """The verdict for one utterance."""

    intent: Intent
    mode: Mode = Mode.ANSWER
    request: str = ""
    """Text to act on, wake word stripped. Empty when ``intent`` is IGNORE."""

    echo_text: str = ""
    """For ``Mode.ECHO``: the exact string to post, already unquoted."""

    score: float = 0.0
    """How strongly this reads as a request, 0-1. Ambient routing uses it as a gate."""

    signals: list[str] = field(default_factory=list)
    """Which rules fired, for the panel's "why did it do that" line and for tests."""

    @property
    def actionable(self) -> bool:
        return self.intent is not Intent.IGNORE

    @property
    def immediate(self) -> bool:
        """True when this should skip the debounce and the extractor entirely."""
        return self.intent is Intent.DIRECT


# ---------------------------------------------------------------------------
# Wake word
# ---------------------------------------------------------------------------

DEFAULT_WAKE_WORDS: tuple[str, ...] = ("atrium",)

# Speech-to-text mangles an uncommon proper noun constantly. These are the
# renderings observed often enough to be worth accepting outright; anything else
# is caught by the edit-distance check below. Deliberately excludes real names
# like "Adrian" — greeting a colleague must never start an agent.
_WAKE_HOMOPHONES: frozenset[str] = frozenset(
    {"atrium", "atriums", "atrion", "atrion's", "attrium", "atreum", "aitrium"}
)

# "hey atrium", "ok atrium", "hi atrium", "yo atrium" — all common openers.
_WAKE_PREFIX = re.compile(r"^\s*(?:hey|hi|ok|okay|yo|hello)\s+", re.IGNORECASE)

# Punctuation/filler between the name and the actual ask.
_WAKE_TAIL = re.compile(r"^[\s,:;.!?\-–—]+")


def _levenshtein_at_most_one(a: str, b: str) -> bool:
    """True when *a* and *b* differ by at most one edit.

    A full distance matrix is overkill for two short tokens, and the early-exit
    version is what keeps triage in the microsecond range on every utterance.
    """
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la > lb:
        a, b, la, lb = b, a, lb, la
    # a is now the shorter (or equal) string.
    i = j = 0
    seen_edit = False
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        if seen_edit:
            return False
        seen_edit = True
        if la == lb:
            i += 1
        j += 1
    return True


def _is_wake_token(token: str, wake_words: tuple[str, ...]) -> bool:
    cleaned = token.strip("@#,.:;!?'\"").lower()
    if not cleaned:
        return False
    # The homophone list is specific to the name "Atrium" — it must not leak into
    # a deployment that configured a different wake word.
    if "atrium" in {w.lstrip("@").lower() for w in wake_words}:
        if cleaned in _WAKE_HOMOPHONES:
            return True
    for word in wake_words:
        word = word.lstrip("@").lower()
        if cleaned == word:
            return True
        # Only fuzzy-match names long enough that a single edit is unlikely to
        # collide with an ordinary English word.
        if len(word) >= 5 and _levenshtein_at_most_one(cleaned, word):
            return True
    return False


def strip_wake_word(text: str, wake_words: tuple[str, ...] = DEFAULT_WAKE_WORDS) -> str | None:
    """Return the request with the wake word removed, or None if not addressed.

    Handles the three shapes people actually produce:

    * ``"Atrium, plot 1 2 3"``      — spoken, leading address
    * ``"hey atrium plot 1 2 3"``   — spoken, with an opener
    * ``"@atrium plot 1 2 3"``      — typed in chat

    A bare ``"Atrium"`` with nothing after it returns ``""`` — addressed, but with
    no request — which callers treat as a greeting rather than a task.
    """
    if not text or not text.strip():
        return None

    candidate = _WAKE_PREFIX.sub("", text.strip(), count=1)
    tokens = candidate.split(maxsplit=1)
    if not tokens:
        return None

    # An explicit "@name" mention anywhere is unambiguous, even mid-sentence —
    # that is how people address bots in chat.
    if not _is_wake_token(tokens[0], wake_words):
        for word in wake_words:
            mention = "@" + word.lstrip("@").lower()
            idx = text.lower().find(mention)
            if idx != -1:
                rest = text[idx + len(mention) :]
                return _WAKE_TAIL.sub("", rest).strip()
        return None

    rest = tokens[1] if len(tokens) > 1 else ""
    return _WAKE_TAIL.sub("", rest).strip()


# ---------------------------------------------------------------------------
# Request-language signals
# ---------------------------------------------------------------------------

# Somebody is asking a person to do a thing.
_REQUEST_FRAMES = re.compile(
    r"\b("
    r"can you|could you|would you|will you|can we|could we|"
    r"can somebody|can someone|could somebody|could someone|"
    r"please\s+\w+|"
    r"we need to|we should|i need|i'd like|i would like|"
    r"let's|lets|"
    r"go ahead and|"
    r"make sure (?:you|we|to)|"
    r"i'll|i will|i can do|i'll take"
    r")\b",
    re.IGNORECASE,
)

# Verbs that produce something. Presence of one of these is what separates
# "we talked about the chart" from "make the chart".
_PRODUCE_VERBS = re.compile(
    r"\b("
    r"plot|chart|graph|diagram|visuali[sz]e|draw|render|"
    r"write|draft|compose|author|"
    r"create|make|build|generate|produce|assemble|"
    r"summari[sz]e|recap|"
    r"list|enumerate|"
    r"comput|calculat|tally|total|"
    r"analy[sz]e|compare|benchmark|"
    r"export|convert|transform|format|"
    r"document|spec|outline|"
    r"research|look up|find out|dig into|"
    r"review|audit|check"
    r")\w*\b",
    re.IGNORECASE,
)

# Verbs with a side effect outside this process. Always the agent's job.
_SIDE_EFFECT_VERBS = re.compile(
    r"\b("
    r"send|email|e-mail|message|dm|"
    r"post(?!\s+(?:it|that)\s+in\s+(?:the\s+)?chat)|publish|share|upload|"
    r"file|open an issue|open a ticket|create a ticket|create an issue|"
    r"schedule|book|invite|"
    r"commit|push|merge|deploy|"
    r"save to|write to|add to"
    r")\b",
    re.IGNORECASE,
)

# Nouns that only exist as files or external records.
_ARTIFACT_NOUNS = re.compile(
    r"\b("
    r"chart|graph|plot|figure|diagram|image|png|jpe?g|svg|"
    r"csv|tsv|spreadsheet|xlsx?|"
    r"doc|docs|document|report|write-?up|memo|brief|"
    r"deck|slides?|presentation|pptx?|"
    r"pdf|notebook|ipynb|script|"
    r"file|attachment|"
    r"ticket|issue|pr|pull request|"
    r"email|draft"
    r")s?\b",
    re.IGNORECASE,
)

# Question shapes — the cheap path, answered in words.
_QUESTION_WORDS = re.compile(
    r"^\s*(what|whats|what's|who|whos|who's|when|where|why|how|which|whose|"
    r"is|are|was|were|do|does|did|can|could|should|would|will|has|have|had)\b",
    re.IGNORECASE,
)

_ASK_FRAMES = re.compile(
    r"\b(tell me|remind me|what did|what was|what were|how many|how much|"
    r"do we know|any idea|any chance|remind us|catch me up|fill me in)\b",
    re.IGNORECASE,
)

# Musing, not asking. These veto CANDIDATE even when a produce-verb is present,
# which is what stops "we could maybe chart that someday" from starting work.
_HYPOTHETICAL = re.compile(
    r"\b("
    r"i wonder|wondering|what if|maybe we|might be nice|would be nice|"
    r"it'd be nice|it would be cool|would be cool|"
    r"at some point|some day|someday|down the (?:road|line)|"
    r"eventually|in theory|hypothetically|"
    r"we could (?:maybe|possibly|potentially)|"
    r"thinking about|thinking of|kind of want|sort of want"
    r")\b",
    re.IGNORECASE,
)

# Already done. Never re-do work the humans said they finished.
_ALREADY_DONE = re.compile(
    r"\b("
    r"already (?:did|done|sent|posted|wrote|made|built|created|handled|shipped)|"
    r"i (?:did|sent|posted|wrote|made|built|created|handled) (?:that|it|this)|"
    r"that's done|thats done|it's done|its done|all set|taken care of|"
    r"just (?:did|sent|posted|finished) (?:that|it|this)"
    r")\b",
    re.IGNORECASE,
)

# Meeting logistics, not work.
_LOGISTICS = re.compile(
    r"^\s*("
    r"can you hear me|can everyone hear|you're muted|youre muted|"
    r"i'm muted|im muted|sorry i was muted|"
    r"can you see my screen|are you seeing|is my screen|"
    r"one sec|one second|hold on|give me a sec|"
    r"i have to (?:drop|go|run)|i need to drop|gotta run|"
    r"let me share|sharing my screen|"
    r"good morning|good afternoon|good evening|how are you"
    r")\b",
    re.IGNORECASE,
)

# "post 'X' in the chat" / "say exactly: X" — literal text, no model needed.
_ECHO_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:post|send|say|type|write|put|drop)\b[^\"'“”‘’]{0,40}?"
        r"[\"'“‘](?P<text>[^\"'”’]{1,400})[\"'”’]"
        r"[^\"'“”‘’]{0,40}?\b(?:in|to|into)\b[^\"'“”‘’]{0,20}?\bchat\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:post|send|say|type|write|put|drop)\b[^:]{0,40}?\bchat\b\s*:\s*"
        r"(?P<text>.{1,400})$",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bsay\s+exactly\s*:?\s*[\"'“‘]?(?P<text>[^\"'”’]{1,400})[\"'”’]?$",
        re.IGNORECASE,
    ),
)

# English lets "chart" be both the thing and the act of making it, so a bare
# keyword hit cannot tell "make a chart" from "the chart looked fine". A
# determiner immediately before one of these words settles it: that is a noun.
_AMBIGUOUS_NOUN_VERBS: frozenset[str] = frozenset(
    {
        "chart", "charts", "plot", "plots", "graph", "graphs",
        "diagram", "diagrams", "document", "documents", "draft", "drafts",
        "review", "reviews", "spec", "specs", "outline", "outlines",
        "list", "lists", "check", "checks", "format", "formats",
        "email", "emails", "message", "messages", "file", "files",
        "recap", "recaps", "share", "shares", "post", "posts",
    }
)

# Determiner, optionally followed by a single adjective ("a line chart"). Kept
# tight on purpose: "the team should plot X" must still read as a verb.
_DETERMINER_BEFORE = re.compile(
    r"\b(?:the|a|an|that|this|those|these|our|your|my|his|her|their|its|another|"
    r"each|every|any|some|no)\s+(?:\w+\s+)?$",
    re.IGNORECASE,
)


def _has_verb_use(text: str, pattern: re.Pattern[str]) -> bool:
    """True when *pattern* matches somewhere it is genuinely being used as a verb."""
    for match in pattern.finditer(text):
        token = match.group(0).lower()
        if token in _AMBIGUOUS_NOUN_VERBS and _DETERMINER_BEFORE.search(text[: match.start()]):
            continue  # "the chart" — a reference, not an instruction
        return True
    return False


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    return [i for i in items if not (i in seen or seen.add(i))]


_BACKCHANNEL: frozenset[str] = frozenset(
    {
        "yeah", "yep", "yes", "no", "nope", "ok", "okay", "mhm", "mm", "mmhmm",
        "uh", "um", "uh huh", "right", "sure", "cool", "nice", "thanks",
        "thank you", "exactly", "got it", "gotcha", "makes sense", "for sure",
        "sounds good", "agreed", "true", "totally", "definitely", "alright",
        "all right", "i see", "interesting", "wow", "hmm", "huh", "oh",
        "perfect", "great", "awesome", "haha", "lol", "yup", "correct",
    }
)

_MIN_REQUEST_CHARS = 3


def _normalize(text: str) -> str:
    return " ".join(text.split())


def _is_backchannel(text: str) -> bool:
    stripped = _normalize(text).lower().strip(".,!?;: ")
    if not stripped:
        return True
    if len(stripped) < _MIN_REQUEST_CHARS:
        return True
    return stripped in _BACKCHANNEL


def _match_echo(text: str) -> str | None:
    for pattern in _ECHO_PATTERNS:
        match = pattern.search(text)
        if match:
            captured = match.group("text").strip().strip("\"'“”‘’").strip()
            if captured:
                return captured
    return None


def classify_mode(text: str) -> tuple[Mode, str, list[str]]:
    """Decide how expensive a request is. Returns ``(mode, echo_text, signals)``.

    Order matters and encodes a cost preference: a literal echo beats a model
    call, and a spoken answer beats spinning up a workspace. Only reach for the
    agent when the request genuinely names a file or an external side effect.
    """
    signals: list[str] = []

    if echo := _match_echo(text):
        return Mode.ECHO, echo, ["echo-literal"]

    has_side_effect = _has_verb_use(text, _SIDE_EFFECT_VERBS)
    has_artifact_noun = bool(_ARTIFACT_NOUNS.search(text))
    has_produce_verb = _has_verb_use(text, _PRODUCE_VERBS)
    is_question = bool(_QUESTION_WORDS.search(text)) or text.rstrip().endswith("?")
    has_ask_frame = bool(_ASK_FRAMES.search(text))

    if has_side_effect:
        signals.append("side-effect-verb")
        return Mode.DELIVERABLE, "", signals

    # "make a chart" is a deliverable; "how does the chart look" is a question.
    # The verb is what separates them, so both have to be present.
    if has_artifact_noun and has_produce_verb:
        signals.extend(["artifact-noun", "produce-verb"])
        return Mode.DELIVERABLE, "", signals

    # A bare artifact noun with no question framing still reads as "I want that
    # file" — e.g. "a line chart of those numbers, please".
    if has_artifact_noun and not is_question and not has_ask_frame:
        signals.append("artifact-noun")
        return Mode.DELIVERABLE, "", signals

    if is_question:
        signals.append("question-form")
    if has_ask_frame:
        signals.append("ask-frame")
    if has_produce_verb:
        signals.append("produce-verb")

    # Everything else is answered in words. This is the cheap default on purpose:
    # the answer path can escalate to the agent when it turns out to need tools,
    # but the agent path can never un-spend the time it took to start.
    return Mode.ANSWER, "", signals


def triage(
    text: str,
    *,
    wake_words: tuple[str, ...] = DEFAULT_WAKE_WORDS,
    ambient: bool = True,
) -> Triage:
    """Classify one utterance without calling anything.

    ``ambient=False`` restricts Atrium to explicit address only — no overhearing.
    Some rooms want that, and it makes the false-positive rate exactly zero.
    """
    raw = _normalize(text)
    if not raw:
        return Triage(Intent.IGNORE, signals=["empty"])

    # --- addressed by name: unambiguous, act now ---------------------------
    stripped = strip_wake_word(raw, wake_words)
    if stripped is not None:
        if not stripped:
            # "Atrium?" on its own — a greeting, not a task.
            return Triage(
                Intent.DIRECT,
                mode=Mode.ANSWER,
                request="Someone said your name but did not ask for anything yet.",
                score=1.0,
                signals=["wake-word", "no-request"],
            )
        mode, echo, mode_signals = classify_mode(stripped)
        return Triage(
            Intent.DIRECT,
            mode=mode,
            request=stripped,
            echo_text=echo,
            score=1.0,
            signals=_dedupe(["wake-word", *mode_signals]),
        )

    if not ambient:
        return Triage(Intent.IGNORE, signals=["ambient-disabled"])

    # --- overheard: much higher bar ----------------------------------------
    if _is_backchannel(raw):
        return Triage(Intent.IGNORE, signals=["backchannel"])

    if _LOGISTICS.search(raw):
        return Triage(Intent.IGNORE, signals=["logistics"])

    if _ALREADY_DONE.search(raw):
        return Triage(Intent.IGNORE, signals=["already-done"])

    if _HYPOTHETICAL.search(raw):
        return Triage(Intent.IGNORE, signals=["hypothetical"])

    signals: list[str] = []
    score = 0.0

    if _REQUEST_FRAMES.search(raw):
        signals.append("request-frame")
        score += 0.45
    if _has_verb_use(raw, _PRODUCE_VERBS):
        signals.append("produce-verb")
        score += 0.3
    if _has_verb_use(raw, _SIDE_EFFECT_VERBS):
        signals.append("side-effect-verb")
        score += 0.3
    if _ARTIFACT_NOUNS.search(raw):
        signals.append("artifact-noun")
        score += 0.2
    if _ASK_FRAMES.search(raw):
        signals.append("ask-frame")
        score += 0.25
    if raw.rstrip().endswith("?"):
        signals.append("question-mark")
        score += 0.15

    # A verb with nothing asking for it is just narration ("I plotted it
    # yesterday"). Require either a request frame or a concrete noun alongside.
    if not signals or score < 0.4:
        return Triage(Intent.IGNORE, score=score, signals=signals or ["no-signal"])

    mode, echo, mode_signals = classify_mode(raw)
    return Triage(
        Intent.CANDIDATE,
        mode=mode,
        request=raw,
        echo_text=echo,
        score=min(1.0, score),
        signals=_dedupe([*signals, *mode_signals]),
    )
