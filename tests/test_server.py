"""The MCP surface, and the two properties the whole design rests on.

1. **The gate** — a bad artifact must not advance the phase.
2. **Concealment** — a step's response must not contain any later step's text.

The elicitation round trip is a resolver, so in tests the resolved value is
just an ordinary argument: pass an `AcceptedElicitation` where the framework
would have injected one. That is a real benefit of the resolver design — the
transport is the SDK's problem, not the test's.
"""

import pytest
from mcp.server.mcpserver import AcceptedElicitation, DeclinedElicitation

from learning_mcp import db, markdown, mastery, server, steps
from learning_mcp.server import DrillAnswer

RESEARCH = (
    "# Kafka\n\nKafka is a distributed append-only log. "
    "It exists because point-to-point integrations between services grow "
    "quadratically and become impossible to reason about. " * 12
)

ELEMENTS = [
    {
        "name": "Partitions",
        "explanation": "A topic is split into ordered append-only logs called partitions.",
        "prereqs": [],
    },
    {
        "name": "Consumer groups",
        "explanation": "A set of consumers that between them read every partition exactly once.",
        "prereqs": ["Partitions"],
    },
    {
        "name": "Rebalancing",
        "explanation": "Reassigning partitions across a group when its membership changes.",
        "prereqs": ["Consumer groups"],
    },
]


def answered(text: str) -> AcceptedElicitation:
    return AcceptedElicitation(data=DrillAnswer(answer=text))


def drill_once(session_id, verdict="correct", answer="an answer"):
    """Ask and grade whatever the scheduler offers next."""
    drill = server.next_drill(session_id)
    server.ask_user(session_id, drill["element_id"], "q?", reply=answered(answer))
    server.grade_drill(session_id, drill["element_id"], verdict, answer=answer)
    return drill


def start_drilling():
    started = server.start_topic("kafka")
    server.submit_step(started["session_id"], RESEARCH)
    server.submit_step(started["session_id"], ELEMENTS)
    return started["session_id"]


@pytest.fixture
def drilling():
    """A session advanced all the way to the drill phase."""
    return start_drilling()


class TestGate:
    def test_thin_research_does_not_advance_the_phase(self):
        started = server.start_topic("kafka")
        result = server.submit_step(started["session_id"], "Kafka is a queue.")

        assert result["advanced"] is False
        assert result["phase"] == "research"
        assert "instruction" not in result, "a rejected step must not hand out the next one"
        assert db.get_session(started["session_id"])["phase"] == "research"

    def test_malformed_decomposition_does_not_advance_the_phase(self):
        started = server.start_topic("kafka")
        server.submit_step(started["session_id"], RESEARCH)

        result = server.submit_step(started["session_id"], "Partitions and consumers")

        assert result["advanced"] is False
        assert db.get_session(started["session_id"])["phase"] == "decompose"

    def test_a_cycle_is_caught_and_does_not_advance(self):
        started = server.start_topic("kafka")
        server.submit_step(started["session_id"], RESEARCH)

        cyclic = [
            {"name": "A", "explanation": "x" * 50, "prereqs": []},
            {"name": "B", "explanation": "x" * 50, "prereqs": ["C"]},
            {"name": "C", "explanation": "x" * 50, "prereqs": ["B"]},
        ]
        result = server.submit_step(started["session_id"], cyclic)

        assert result["advanced"] is False
        assert db.get_session(started["session_id"])["phase"] == "decompose"

    def test_cannot_drill_before_decomposing(self):
        started = server.start_topic("kafka")
        assert "error" in server.next_drill(started["session_id"])

    def test_cannot_grade_without_having_asked(self, drilling):
        """A verdict with no question behind it is not evidence of anything."""
        drill = server.next_drill(drilling)

        result = server.grade_drill(drilling, drill["element_id"], "correct")
        assert "error" in result and "No open question" in result["error"]


class TestConcealment:
    def test_start_topic_reveals_only_the_research_step(self):
        instruction = server.start_topic("kafka")["instruction"].lower()

        assert "step 1" in instruction
        for leaked in ("step 2", "step 3", "atomic element", "next_drill", "grade_drill"):
            assert leaked not in instruction

    def test_decompose_response_does_not_reveal_the_drill_loop(self):
        started = server.start_topic("kafka")
        instruction = server.submit_step(started["session_id"], RESEARCH)["instruction"].lower()

        assert "step 2" in instruction
        for leaked in ("step 3", "next_drill", "grade_drill"):
            assert leaked not in instruction

    def test_the_drill_instruction_only_appears_once_decomposition_is_done(self, drilling):
        assert db.get_session(drilling)["phase"] == "drill"
        assert "next_drill" in steps.instruction_for("drill")


class TestWorkflow:
    def test_research_advances_to_decompose(self):
        started = server.start_topic("kafka")
        result = server.submit_step(started["session_id"], RESEARCH)

        assert result["advanced"] is True
        assert result["phase"] == "decompose"

    def test_decomposition_advances_to_drill_and_builds_the_graph(self, drilling):
        session = db.get_session(drilling)
        elements = db.get_elements(session["topic_id"])

        assert session["phase"] == "drill"
        assert [e["name"] for e in elements] == ["Partitions", "Consumer groups", "Rebalancing"]

    def test_the_first_drill_is_the_only_unlocked_element(self, drilling):
        drill = server.next_drill(drilling)

        assert drill["name"] == "Partitions"
        assert drill["kind"] == "recall"
        assert "Partitions" in drill["instruction"]

    def test_resuming_a_topic_returns_to_its_current_phase(self, drilling):
        again = server.start_topic("kafka")

        assert again["session_id"] == drilling
        assert again["phase"] == "drill"
        assert again["resumed"] is True

    def test_start_topic_needs_a_topic(self):
        assert "error" in server.start_topic("   ")


class TestDrillLoop:
    def test_ask_then_grade_records_the_question_and_answer(self, drilling):
        drill = server.next_drill(drilling)

        asked = server.ask_user(
            drilling,
            drill["element_id"],
            "What is a partition?",
            reply=answered("Ordered logs a topic is split into."),
        )
        assert asked["answer"] == "Ordered logs a topic is split into."

        server.grade_drill(
            drilling, drill["element_id"], "correct", answer=asked["answer"]
        )

        history = db.drill_history(drill["element_id"])
        assert history[0]["question"] == "What is a partition?"
        assert history[0]["answer"] == "Ordered logs a topic is split into."
        assert history[0]["verdict"] == "correct"

    def test_a_declined_answer_is_not_graded(self, drilling):
        drill = server.next_drill(drilling)

        asked = server.ask_user(
            drilling, drill["element_id"], "What is a partition?", reply=DeclinedElicitation()
        )
        assert asked["skipped"] is True

    def test_asking_in_chat_works_when_the_question_is_supplied(self, drilling):
        """The fallback for clients that can't prompt the user at all."""
        drill = server.next_drill(drilling)

        graded = server.grade_drill(
            drilling,
            drill["element_id"],
            "correct",
            question="What is a partition?",
            answer="Ordered append-only logs.",
        )

        assert graded["recorded"] == "correct"
        assert db.drill_history(drill["element_id"])[0]["question"] == "What is a partition?"

    def test_an_empty_question_is_rejected(self, drilling):
        drill = server.next_drill(drilling)
        result = server.ask_user(drilling, drill["element_id"], "  ", reply=answered("x"))
        assert "error" in result

    def test_a_wrong_answer_returns_the_explanation_to_teach_from(self, drilling):
        drill = server.next_drill(drilling)
        server.ask_user(drilling, drill["element_id"], "q?", reply=answered("No idea."))

        graded = server.grade_drill(drilling, drill["element_id"], "incorrect")

        assert graded["explanation"] == ELEMENTS[0]["explanation"]
        assert "explain" in graded["instruction"].lower()

    def test_a_correct_answer_does_not_hand_back_the_explanation(self, drilling):
        drill = server.next_drill(drilling)
        server.ask_user(drilling, drill["element_id"], "q?", reply=answered("Ordered logs."))

        graded = server.grade_drill(drilling, drill["element_id"], "correct")
        assert "explanation" not in graded

    def test_an_unknown_verdict_is_rejected(self, drilling):
        drill = server.next_drill(drilling)
        assert "error" in server.grade_drill(drilling, drill["element_id"], "great")

    def test_prerequisites_hold_across_the_loop(self, drilling):
        """Until Partitions is mastered, it is the only thing ever offered."""
        for _ in range(4):
            assert drill_once(drilling)["name"] == "Partitions"

    def test_the_drill_kind_escalates_as_the_element_is_answered(self, drilling):
        assert drill_once(drilling)["kind"] == "recall"
        assert drill_once(drilling)["kind"] == "explain_back"
        assert drill_once(drilling)["kind"] == "apply"

    def test_a_lapse_sends_the_element_back_to_recall(self, drilling):
        drill_once(drilling)
        drill_once(drilling)
        drill_once(drilling, verdict="incorrect")

        assert server.next_drill(drilling)["kind"] == "recall"


class TestStatusAndResume:
    def test_status_reports_locked_elements(self, drilling):
        result = server.status(drilling)
        states = {e["name"]: e["state"] for e in result["elements"]}

        assert states["Partitions"] == "not started"
        assert states["Consumer groups"] == "locked"
        assert result["progress"]["total"] == 3

    def test_an_attempted_and_failed_element_reads_as_learning_not_untouched(self, drilling):
        """A lapse resets `correct`, which must not read as 'never tried'."""
        drill_once(drilling, verdict="incorrect")

        states = {e["name"]: e["state"] for e in server.status(drilling)["elements"]}
        assert states["Partitions"] == "learning"

        text = (markdown.topic_dir("kafka") / "progress.md").read_text(encoding="utf-8")
        assert "| Partitions | learning |" in text

    def test_resume_is_empty_before_anything_is_due(self, drilling):
        assert server.resume()["due"] == []

    def test_resume_says_so_when_there_are_no_topics_at_all(self):
        assert "No topics yet" in server.resume()["message"]

    def test_resume_surfaces_a_topic_once_a_review_falls_due(self, drilling):
        """The cross-session entry point: come back later, find what's decaying."""
        drill = drill_once(drilling)
        # Backdate the review so it is due now, as if a day had passed.
        element = db.get_element(drill["element_id"])
        db.update_mastery(
            drill["element_id"],
            {**mastery.state_from_row(element), "due_at": "2020-01-01T00:00:00+00:00"},
        )

        due = server.resume()["due"]

        assert len(due) == 1
        assert due[0]["topic"] == "kafka"
        assert due[0]["session_id"] == drilling
        assert due[0]["elements_due"] == 1

    def test_a_finished_topic_reports_done(self, drilling):
        """Mastering everything ends the loop.

        Mastery is forced directly here rather than drilled: the 24h spacing
        gate means no amount of answering inside one test can produce it, which
        is the gate working, not a problem with the test.
        """
        topic_id = db.get_session(drilling)["topic_id"]
        far_future = "2099-01-01T00:00:00+00:00"
        for element in db.get_elements(topic_id):
            db.update_mastery(
                element["id"],
                {
                    **mastery.new_state(),
                    "correct": 3,
                    "spaced_success": True,
                    "mastered_at": "2026-08-01T00:00:00+00:00",
                    "due_at": far_future,
                },
            )

        result = server.next_drill(drilling)

        assert result["done"] is True
        assert db.get_session(drilling)["phase"] == "done"
        assert result["progress"]["complete"] is True

    def test_unknown_session_is_reported_not_raised(self):
        assert "error" in server.status("nope")
        assert "error" in server.next_drill("nope")
        assert "error" in server.submit_step("nope", RESEARCH)


class TestMarkdownMirror:
    def test_research_and_elements_are_written_to_disk(self, drilling):
        root = markdown.topic_dir("kafka")

        assert (root / "research.md").exists()
        assert (root / "progress.md").exists()
        assert (root / "elements" / "01-partitions.md").exists()

    def test_element_files_carry_the_explanation_and_prereqs(self, drilling):
        text = (markdown.topic_dir("kafka") / "elements" / "02-consumer-groups.md").read_text(
            encoding="utf-8"
        )

        assert ELEMENTS[1]["explanation"] in text
        assert "Partitions" in text

    def test_progress_updates_after_grading(self, drilling):
        drill_once(drilling)
        text = (markdown.topic_dir("kafka") / "progress.md").read_text(encoding="utf-8")
        assert "learning" in text
