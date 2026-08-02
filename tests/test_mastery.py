"""The SM-2 ladder and the mastery gate.

The gate is the pedagogically load-bearing part of this project, so it gets the
most direct tests: cramming must not produce mastery, and spacing must.
"""

from datetime import datetime, timedelta, timezone

import pytest

from learning_mcp import mastery

START = datetime(2026, 8, 1, 9, 0, tzinfo=timezone.utc)


def drill(state, verdict, at):
    return mastery.review(state, verdict, now=at)


class TestMasteryGate:
    def test_three_correct_in_one_sitting_does_not_master(self):
        """Cramming is short-term memory — the whole point of the gate."""
        state = mastery.new_state()
        for minutes in (0, 5, 10):
            state = drill(state, "correct", START + timedelta(minutes=minutes))

        assert state["correct"] == 3
        assert state["spaced_success"] is False
        assert not mastery.is_mastered(state)

    def test_three_correct_with_an_overnight_gap_masters(self):
        state = mastery.new_state()
        state = drill(state, "correct", START)
        state = drill(state, "correct", START + timedelta(hours=25))
        state = drill(state, "correct", START + timedelta(hours=26))

        assert state["spaced_success"] is True
        assert mastery.is_mastered(state)

    def test_spacing_is_measured_between_successes_not_from_the_start(self):
        """A 25-hour-old first attempt doesn't make today's third one spaced."""
        state = mastery.new_state()
        state = drill(state, "correct", START)
        state = drill(state, "correct", START + timedelta(hours=1))
        state = drill(state, "correct", START + timedelta(hours=2))

        assert not mastery.is_mastered(state)

    def test_gap_just_under_the_threshold_does_not_count(self):
        state = mastery.new_state()
        state = drill(state, "correct", START)
        state = drill(state, "correct", START + timedelta(hours=23, minutes=59))
        state = drill(state, "correct", START + timedelta(hours=24))

        assert state["spaced_success"] is False
        assert not mastery.is_mastered(state)

    def test_two_spaced_correct_is_not_enough(self):
        """Spacing alone doesn't master — the count still has to be met."""
        state = mastery.new_state()
        state = drill(state, "correct", START)
        state = drill(state, "correct", START + timedelta(days=2))

        assert state["spaced_success"] is True
        assert state["correct"] == 2
        assert not mastery.is_mastered(state)


class TestIntervals:
    def test_ladder_is_one_day_then_six_then_compounding(self):
        state = drill(mastery.new_state(), "correct", START)
        assert state["interval_days"] == pytest.approx(1.0)

        state = drill(state, "correct", START + timedelta(days=1))
        assert state["interval_days"] == pytest.approx(6.0)

        state = drill(state, "correct", START + timedelta(days=7))
        assert state["interval_days"] == pytest.approx(6.0 * state["ease"])

    def test_due_date_follows_the_interval(self):
        state = drill(mastery.new_state(), "correct", START)
        assert state["due_at"] == (START + timedelta(days=1)).isoformat()

    def test_ease_rises_on_success_and_falls_on_failure(self):
        state = drill(mastery.new_state(), "correct", START)
        assert state["ease"] == pytest.approx(2.6)

        state = drill(state, "incorrect", START + timedelta(days=1))
        assert state["ease"] == pytest.approx(2.4)

    def test_interval_is_capped_so_a_long_streak_cannot_overflow_the_calendar(self):
        """Intervals compound; without a ceiling the date arithmetic blows up."""
        state = mastery.new_state()
        for day in range(40):
            state = drill(state, "correct", START + timedelta(days=day))

        assert state["interval_days"] == pytest.approx(mastery.MAX_INTERVAL_DAYS)
        assert state["due_at"]  # computing it did not raise

    def test_ease_never_falls_below_the_floor(self):
        state = mastery.new_state()
        for day in range(20):
            state = drill(state, "incorrect", START + timedelta(days=day))
        assert state["ease"] == pytest.approx(mastery.MIN_EASE)


class TestLapses:
    def test_incorrect_resets_the_streak_and_revokes_mastery(self):
        state = mastery.new_state()
        state = drill(state, "correct", START)
        state = drill(state, "correct", START + timedelta(hours=25))
        state = drill(state, "correct", START + timedelta(hours=26))
        assert mastery.is_mastered(state)

        state = drill(state, "incorrect", START + timedelta(days=10))

        assert state["correct"] == 0
        assert state["lapses"] == 1
        assert not mastery.is_mastered(state)
        assert state["interval_days"] == pytest.approx(1.0)

    def test_spaced_success_survives_a_lapse(self):
        """You did once retain it overnight; forgetting later doesn't undo that."""
        state = mastery.new_state()
        state = drill(state, "correct", START)
        state = drill(state, "correct", START + timedelta(hours=25))
        assert state["spaced_success"] is True

        state = drill(state, "incorrect", START + timedelta(days=5))
        assert state["spaced_success"] is True

    def test_remastering_after_a_lapse_needs_the_full_count_again(self):
        state = mastery.new_state()
        state = drill(state, "correct", START)
        state = drill(state, "correct", START + timedelta(hours=25))
        state = drill(state, "incorrect", START + timedelta(days=5))

        # spaced_success is already banked, so the count is the only barrier.
        state = drill(state, "correct", START + timedelta(days=6))
        assert not mastery.is_mastered(state)
        state = drill(state, "correct", START + timedelta(days=7))
        assert not mastery.is_mastered(state)
        state = drill(state, "correct", START + timedelta(days=8))
        assert mastery.is_mastered(state)


class TestPartial:
    def test_partial_shortens_the_interval_without_counting_as_a_lapse(self):
        state = mastery.new_state()
        state = drill(state, "correct", START)
        state = drill(state, "correct", START + timedelta(days=1))
        assert state["interval_days"] == pytest.approx(6.0)

        state = drill(state, "partial", START + timedelta(days=7))

        assert state["interval_days"] == pytest.approx(3.0)
        assert state["lapses"] == 0
        assert state["correct"] == 2

    def test_partial_never_schedules_sooner_than_tomorrow(self):
        state = drill(mastery.new_state(), "partial", START)
        assert state["interval_days"] == pytest.approx(1.0)


class TestDrillKind:
    def test_demand_escalates_with_familiarity(self):
        assert mastery.next_drill_kind({"correct": 0}) == "recall"
        assert mastery.next_drill_kind({"correct": 1}) == "explain_back"
        assert mastery.next_drill_kind({"correct": 2}) == "apply"
        assert mastery.next_drill_kind({"correct": 9}) == "apply"


class TestDue:
    def test_never_drilled_is_due_immediately(self):
        assert mastery.is_due(mastery.new_state(), now=START)

    def test_not_due_until_the_interval_elapses(self):
        state = drill(mastery.new_state(), "correct", START)
        assert not mastery.is_due(state, now=START + timedelta(hours=12))
        assert mastery.is_due(state, now=START + timedelta(days=1, seconds=1))


class TestValidation:
    def test_unknown_verdict_is_rejected(self):
        with pytest.raises(ValueError, match="verdict must be one of"):
            mastery.review(mastery.new_state(), "sort-of", now=START)

    def test_review_does_not_mutate_the_input(self):
        state = mastery.new_state()
        drill(state, "correct", START)
        assert state["correct"] == 0
