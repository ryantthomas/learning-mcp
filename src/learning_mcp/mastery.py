"""SM-2 scheduling plus a mastery gate.

Two separate ideas live here and it is worth keeping them apart:

**Scheduling** answers *when should this come back?* — the SM-2 interval ladder,
where each success pushes the next review further out and each failure collapses
it to tomorrow.

**Mastery** answers *is this actually learned?* — and deliberately does not
trust a run of correct answers alone. Three right answers inside one sitting is
short-term memory, not retention, so the gate additionally requires that at
least one success landed a full day after a previous one. That single condition
is what stops the tool from congratulating you for cramming.

Every function here is pure: state in, new state out, clock injected. There is
no database and no model call, so the pedagogy can be tested exactly.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

VERDICTS = ("correct", "partial", "incorrect")

DEFAULT_EASE = 2.5
MIN_EASE = 1.3
EASE_ON_CORRECT = 0.1
EASE_ON_PARTIAL = -0.15
EASE_ON_INCORRECT = -0.2

FIRST_INTERVAL_DAYS = 1.0
SECOND_INTERVAL_DAYS = 6.0
# Intervals compound, so without a ceiling a long correct streak overflows the
# date arithmetic. A year out is functionally "you know this" anyway.
MAX_INTERVAL_DAYS = 365.0

MASTERY_CORRECT_THRESHOLD = 3
SPACING_HOURS = 24


def new_state() -> dict:
    """A never-drilled element: due immediately, no history."""
    return {
        "ease": DEFAULT_EASE,
        "interval_days": 0.0,
        "due_at": None,
        "correct": 0,
        "lapses": 0,
        "last_correct_at": None,
        "spaced_success": False,
        "mastered_at": None,
    }


def review(state: dict, verdict: str, now: datetime | None = None) -> dict:
    """Apply one drill result and return the new state.

    Args:
        state: Current mastery state (from `new_state` or the database).
        verdict: One of "correct", "partial", "incorrect".
        now: Injected clock. Defaults to the current UTC time.

    Returns a new dict; the input is not mutated.
    """
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {VERDICTS}, got {verdict!r}")

    now = now or datetime.now(timezone.utc)
    state = {**new_state(), **state}

    if verdict == "correct":
        return _on_correct(state, now)
    if verdict == "partial":
        return _on_partial(state, now)
    return _on_incorrect(state, now)


def _on_correct(state: dict, now: datetime) -> dict:
    previous_success = _parse(state["last_correct_at"])
    correct = state["correct"] + 1
    ease = _clamp_ease(state["ease"] + EASE_ON_CORRECT)

    # The classic SM-2 ladder: overnight, then most of a week, then compounding.
    if correct == 1:
        interval = FIRST_INTERVAL_DAYS
    elif correct == 2:
        interval = SECOND_INTERVAL_DAYS
    else:
        interval = max(state["interval_days"], FIRST_INTERVAL_DAYS) * ease
    interval = min(interval, MAX_INTERVAL_DAYS)

    # A success is "spaced" only relative to the previous success. Two right
    # answers ten minutes apart prove nothing about tomorrow.
    spaced = state["spaced_success"] or (
        previous_success is not None
        and (now - previous_success) >= timedelta(hours=SPACING_HOURS)
    )

    mastered_at = state["mastered_at"]
    if mastered_at is None and correct >= MASTERY_CORRECT_THRESHOLD and spaced:
        mastered_at = now.isoformat()

    return {
        "ease": ease,
        "interval_days": interval,
        "due_at": (now + timedelta(days=interval)).isoformat(),
        "correct": correct,
        "lapses": state["lapses"],
        "last_correct_at": now.isoformat(),
        "spaced_success": spaced,
        "mastered_at": mastered_at,
    }


def _on_partial(state: dict, now: datetime) -> dict:
    """Half-right: bring it back sooner, but don't call it a failure.

    A partial does not advance the mastery count and does not count as a lapse.
    It buys a shorter interval and a small ease penalty — the element is shaky,
    not gone.
    """
    interval = max(state["interval_days"] * 0.5, FIRST_INTERVAL_DAYS)
    return {
        **state,
        "ease": _clamp_ease(state["ease"] + EASE_ON_PARTIAL),
        "interval_days": interval,
        "due_at": (now + timedelta(days=interval)).isoformat(),
    }


def _on_incorrect(state: dict, now: datetime) -> dict:
    """A lapse resets the streak and revokes mastery.

    Un-mastering on a miss is the honest behaviour: if you couldn't produce it,
    you don't currently have it, and it belongs back in the rotation. What
    survives is `spaced_success` — that you once retained it overnight is a fact
    about the past and doesn't stop being true.
    """
    return {
        **state,
        "ease": _clamp_ease(state["ease"] + EASE_ON_INCORRECT),
        "interval_days": FIRST_INTERVAL_DAYS,
        "due_at": (now + timedelta(days=FIRST_INTERVAL_DAYS)).isoformat(),
        "correct": 0,
        "lapses": state["lapses"] + 1,
        "mastered_at": None,
    }


def state_from_row(row: dict) -> dict:
    """Pull mastery state out of a database row.

    SQLite has no boolean type, so `spaced_success` comes back as 0/1 and needs
    coercing before it round-trips through `review`.
    """
    state = {key: row.get(key) for key in new_state() if key in row}
    state["spaced_success"] = bool(row.get("spaced_success"))
    return {**new_state(), **{k: v for k, v in state.items() if v is not None}}


def is_mastered(state: dict) -> bool:
    return state.get("mastered_at") is not None


def describe(state: dict) -> str:
    """Human-readable state: "mastered", "learning", or "not started".

    A lapse resets the correct count, so `correct` alone would report an element
    the learner has attempted and got wrong as untouched — which reads as the
    tool having forgotten they tried.
    """
    if is_mastered(state):
        return "mastered"
    if (state.get("correct") or 0) > 0 or (state.get("lapses") or 0) > 0:
        return "learning"
    return "not started"


def is_due(state: dict, now: datetime | None = None) -> bool:
    """Never-drilled elements are due immediately."""
    if state.get("due_at") is None:
        return True
    now = now or datetime.now(timezone.utc)
    return _parse(state["due_at"]) <= now


def next_drill_kind(state: dict) -> str:
    """Escalate the demand as the element gets more familiar.

    Recognition first, then production, then transfer. Asking someone to apply
    a concept they can't yet recall tests nothing but their patience; asking
    them to merely recall one they've already explained back wastes a review.
    """
    correct = state.get("correct", 0)
    if correct == 0:
        return "recall"
    if correct == 1:
        return "explain_back"
    return "apply"


def _clamp_ease(ease: float) -> float:
    return max(MIN_EASE, ease)


def _parse(timestamp: str | None) -> datetime | None:
    if timestamp is None:
        return None
    parsed = datetime.fromisoformat(timestamp)
    # Tolerate naive timestamps from older rows rather than crashing a review.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
