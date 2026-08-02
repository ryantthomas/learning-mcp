"""The prerequisite frontier and drill selection.

The graph under test is a diamond, which is the shape that catches the two
mistakes worth catching: unlocking a node when only *one* of its parents is
mastered, and treating the prereq check as transitive when it isn't.

        A
       / \\
      B   C
       \\ /
        D
"""

from datetime import datetime, timedelta, timezone

import pytest

from learning_mcp import db, mastery, scheduler

NOW = datetime(2026, 8, 1, 9, 0, tzinfo=timezone.utc)

DIAMOND = [
    {"name": "A", "explanation": "the root", "prereqs": []},
    {"name": "B", "explanation": "left branch", "prereqs": ["A"]},
    {"name": "C", "explanation": "right branch", "prereqs": ["A"]},
    {"name": "D", "explanation": "the join", "prereqs": ["B", "C"]},
]


@pytest.fixture
def topic():
    session = db.start_session("graphs")
    db.save_elements(session["topic_id"], DIAMOND)
    return session["topic_id"]


def by_name(topic_id):
    return {e["name"]: e["id"] for e in db.get_elements(topic_id)}


def master(element_id, at=NOW):
    """Force an element to mastered without walking the whole SM-2 ladder."""
    db.update_mastery(
        element_id,
        {
            **mastery.new_state(),
            "correct": 3,
            "spaced_success": True,
            "last_correct_at": at.isoformat(),
            "mastered_at": at.isoformat(),
            "due_at": (at + timedelta(days=30)).isoformat(),
            "interval_days": 30.0,
        },
    )


def set_due(element_id, due_at, correct=1):
    db.update_mastery(
        element_id,
        {
            **mastery.new_state(),
            "correct": correct,
            "interval_days": 1.0,
            "due_at": due_at.isoformat(),
            "last_correct_at": (due_at - timedelta(days=1)).isoformat(),
        },
    )


class TestFrontier:
    def test_only_the_root_is_unlocked_initially(self, topic):
        assert [e["name"] for e in scheduler.unlocked(topic)] == ["A"]
        assert sorted(e["name"] for e in scheduler.locked(topic)) == ["B", "C", "D"]

    def test_mastering_the_root_unlocks_both_branches_but_not_the_join(self, topic):
        ids = by_name(topic)
        master(ids["A"])

        assert sorted(e["name"] for e in scheduler.unlocked(topic)) == ["A", "B", "C"]
        assert [e["name"] for e in scheduler.locked(topic)] == ["D"]

    def test_one_parent_is_not_enough_to_unlock_the_join(self, topic):
        ids = by_name(topic)
        master(ids["A"])
        master(ids["B"])

        assert "D" not in [e["name"] for e in scheduler.unlocked(topic)]

    def test_both_parents_unlock_the_join(self, topic):
        ids = by_name(topic)
        for name in ("A", "B", "C"):
            master(ids[name])

        assert "D" in [e["name"] for e in scheduler.unlocked(topic)]

    def test_never_offers_a_locked_element(self, topic):
        for _ in range(5):
            drill = scheduler.next_drill(topic, now=NOW)
            assert drill["name"] == "A", "only A is reachable until A is mastered"


class TestPriority:
    def test_due_review_beats_new_material(self, topic):
        ids = by_name(topic)
        master(ids["A"])
        # B is overdue; C has never been touched.
        set_due(ids["B"], NOW - timedelta(days=2))

        drill = scheduler.next_drill(topic, now=NOW)
        assert drill["name"] == "B"
        assert drill["reason"] == "due"

    def test_most_overdue_comes_first(self, topic):
        ids = by_name(topic)
        master(ids["A"])
        set_due(ids["B"], NOW - timedelta(days=1))
        set_due(ids["C"], NOW - timedelta(days=5))

        assert scheduler.next_drill(topic, now=NOW)["name"] == "C"

    def test_new_material_follows_curriculum_order(self, topic):
        ids = by_name(topic)
        master(ids["A"])

        drill = scheduler.next_drill(topic, now=NOW)
        assert drill["reason"] == "new"
        assert drill["name"] == "B", "B precedes C by position"

    def test_falls_back_to_the_weakest_when_nothing_is_due(self, topic):
        ids = by_name(topic)
        master(ids["A"])
        # Both touched, both scheduled well into the future.
        for name, ease in (("B", 2.8), ("C", 1.6)):
            db.update_mastery(
                ids[name],
                {
                    **mastery.new_state(),
                    "correct": 2,
                    "ease": ease,
                    "interval_days": 10.0,
                    "due_at": (NOW + timedelta(days=10)).isoformat(),
                    "last_correct_at": NOW.isoformat(),
                },
            )

        drill = scheduler.next_drill(topic, now=NOW)
        assert drill["reason"] == "weakest"
        assert drill["name"] == "C", "lower ease means shakier"

    def test_returns_none_when_everything_is_mastered_and_nothing_is_due(self, topic):
        for element_id in by_name(topic).values():
            master(element_id)

        assert scheduler.next_drill(topic, now=NOW) is None
        assert scheduler.is_complete(topic, now=NOW)

    def test_mastered_elements_return_when_their_review_falls_due(self, topic):
        """Mastery isn't permanent — that's the point of spacing."""
        ids = by_name(topic)
        for element_id in ids.values():
            master(element_id)

        later = NOW + timedelta(days=31)
        drill = scheduler.next_drill(topic, now=later)

        assert drill is not None
        assert drill["reason"] == "due"
        assert not scheduler.is_complete(topic, now=later)


class TestDrillKind:
    def test_kind_escalates_as_the_element_is_answered(self, topic):
        ids = by_name(topic)
        assert scheduler.next_drill(topic, now=NOW)["kind"] == "recall"

        set_due(ids["A"], NOW - timedelta(days=1), correct=1)
        assert scheduler.next_drill(topic, now=NOW)["kind"] == "explain_back"

        set_due(ids["A"], NOW - timedelta(days=1), correct=2)
        assert scheduler.next_drill(topic, now=NOW)["kind"] == "apply"


class TestDecomposition:
    def test_elements_are_stored_prereqs_first(self, topic):
        names = [e["name"] for e in db.get_elements(topic)]
        assert names.index("A") < names.index("B") < names.index("D")
        assert names.index("C") < names.index("D")

    def test_prereq_names_round_trip(self, topic):
        elements = {e["name"]: e for e in db.get_elements(topic)}
        assert sorted(elements["D"]["prereqs"]) == ["B", "C"]
        assert elements["A"]["prereqs"] == []

    def test_a_cycle_is_rejected(self):
        session = db.start_session("cyclic")
        with pytest.raises(ValueError, match="cycle"):
            db.save_elements(
                session["topic_id"],
                [
                    {"name": "X", "explanation": "x", "prereqs": ["Y"]},
                    {"name": "Y", "explanation": "y", "prereqs": ["X"]},
                ],
            )

    def test_an_unknown_prereq_is_rejected(self):
        session = db.start_session("dangling")
        with pytest.raises(ValueError, match="not one of the elements"):
            db.save_elements(
                session["topic_id"],
                [{"name": "X", "explanation": "x", "prereqs": ["nonexistent"]}],
            )

    def test_duplicate_names_are_rejected(self):
        session = db.start_session("dupes")
        with pytest.raises(ValueError, match="unique"):
            db.save_elements(
                session["topic_id"],
                [
                    {"name": "X", "explanation": "one", "prereqs": []},
                    {"name": "X", "explanation": "two", "prereqs": []},
                ],
            )

    def test_empty_decomposition_is_rejected(self):
        session = db.start_session("empty")
        with pytest.raises(ValueError, match="at least one element"):
            db.save_elements(session["topic_id"], [])


class TestSessions:
    def test_relearning_a_topic_resumes_rather_than_forking(self):
        first = db.start_session("kafka")
        second = db.start_session("kafka")

        assert second["id"] == first["id"]
        assert second["resumed"] is True

    def test_progress_counts_mastered_elements(self, topic):
        ids = by_name(topic)
        master(ids["A"])

        progress = db.topic_progress(topic)
        assert progress["total"] == 4
        assert progress["mastered"] == 1
        assert progress["complete"] is False

    def test_resume_surfaces_topics_with_due_elements(self, topic):
        ids = by_name(topic)
        set_due(ids["A"], NOW - timedelta(days=3))

        due = db.topics_with_due_elements(now=NOW.isoformat())
        assert len(due) == 1
        assert due[0]["topic_name"] == "graphs"
        assert due[0]["due_count"] == 1
