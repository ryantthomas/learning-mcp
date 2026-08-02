"""Choosing what to drill next.

Three rules, in strict priority order:

1. **Anything due comes first.** A review that's overdue is actively decaying;
   piling new material on top of rotting material is how curricula fail.
2. **Then new frontier material,** in curriculum order.
3. **Then whatever is weakest,** so a session that has run out of due reviews
   and new elements still does something useful rather than stopping.

Layered on all three is the prerequisite gate: an element is only ever a
candidate once everything it depends on is mastered. That is what turns a pile
of flashcards into a curriculum — and it is also where interleaving comes from
for free, since an unlocked frontier is usually several elements wide and rules
1 and 3 rotate through it rather than drilling one to exhaustion.
"""

from __future__ import annotations

from datetime import datetime, timezone

from . import db, mastery

# An element whose direct prerequisites are all mastered.
#
# Checking only *direct* prereqs is sufficient, not a shortcut: an element is
# never surfaced until its own prereqs are mastered, so `mastered` already
# implies "transitively mastered" by induction. A recursive walk would return
# the same set at more cost.
_FRONTIER_PREDICATE = """
    NOT EXISTS (
        SELECT 1 FROM element_edges g
        JOIN mastery pm ON pm.element_id = g.from_element_id
        WHERE g.to_element_id = e.id AND pm.mastered_at IS NULL
    )
"""

_SELECT = """
    SELECT e.id, e.name, e.explanation, e.position, e.topic_id,
           m.ease, m.interval_days, m.due_at, m.correct, m.lapses,
           m.last_correct_at, m.spaced_success, m.mastered_at
    FROM elements e
    JOIN mastery m ON m.element_id = e.id
    WHERE e.topic_id = ?
"""


def unlocked(topic_id: str) -> list[dict]:
    """Every element currently available to drill, mastered or not."""
    with db.connect() as conn:
        rows = conn.execute(
            f"{_SELECT} AND {_FRONTIER_PREDICATE} ORDER BY e.position", (topic_id,)
        ).fetchall()
        return [dict(row) for row in rows]


def locked(topic_id: str) -> list[dict]:
    """Elements still waiting on a prerequisite — useful for explaining *why*."""
    with db.connect() as conn:
        rows = conn.execute(
            f"{_SELECT} AND NOT ({_FRONTIER_PREDICATE}) ORDER BY e.position",
            (topic_id,),
        ).fetchall()
        return [dict(row) for row in rows]


def next_element(topic_id: str, now: datetime | None = None) -> dict | None:
    """The single best element to drill right now, or None if there's nothing.

    Returns the element row with a `reason` explaining which rule selected it,
    so the tutor can say "this is overdue" rather than presenting an opaque
    choice.
    """
    now = now or datetime.now(timezone.utc)
    now_iso = now.isoformat()
    candidates = unlocked(topic_id)
    if not candidates:
        return None

    # 1. Due reviews, most overdue first.
    due = [c for c in candidates if c["due_at"] is not None and c["due_at"] <= now_iso]
    if due:
        due.sort(key=lambda c: c["due_at"])
        return {**due[0], "reason": "due"}

    # 2. New material, in curriculum order.
    fresh = [c for c in candidates if c["due_at"] is None and not c["mastered_at"]]
    if fresh:
        fresh.sort(key=lambda c: c["position"])
        return {**fresh[0], "reason": "new"}

    # 3. Weakest unmastered element, so a session can keep going productively.
    #    Cramming this way can't manufacture mastery — the 24h spacing gate in
    #    mastery.py still has to be satisfied.
    learning = [c for c in candidates if not c["mastered_at"]]
    if learning:
        learning.sort(key=lambda c: (c["ease"], c["position"]))
        return {**learning[0], "reason": "weakest"}

    # Everything unlocked is mastered and nothing is due yet.
    return None


def next_drill(topic_id: str, now: datetime | None = None) -> dict | None:
    """The next element plus the kind of question it should be asked with."""
    element = next_element(topic_id, now)
    if element is None:
        return None
    state = mastery.state_from_row(element)
    return {
        "element_id": element["id"],
        "name": element["name"],
        "explanation": element["explanation"],
        "kind": mastery.next_drill_kind(state),
        "reason": element["reason"],
        "correct": element["correct"],
        "lapses": element["lapses"],
    }


def is_complete(topic_id: str, now: datetime | None = None) -> bool:
    """True when every element is mastered and nothing is due for review."""
    progress = db.topic_progress(topic_id)
    if not progress["complete"]:
        return False
    return next_element(topic_id, now) is None
