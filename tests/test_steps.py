"""The step table, its validators, and the concealment property.

The concealment test is the one that matters most: if a step's instruction
leaks what comes next, the model can optimize the current step toward the later
one, which is the exact failure this project exists to prevent.
"""

import pytest

from learning_mcp import steps

VALID_ELEMENTS = [
    {
        "name": "Partitions",
        "explanation": "A topic is split into ordered append-only logs; each one is a partition.",
        "prereqs": [],
    },
    {
        "name": "Consumer groups",
        "explanation": "A set of consumers that between them read every partition exactly once.",
        "prereqs": ["Partitions"],
    },
    {
        "name": "Rebalancing",
        "explanation": "Reassigning partitions across a consumer group when membership changes.",
        "prereqs": ["Consumer groups"],
    },
]


def elements_with(**overrides):
    """A valid decomposition with one element mutated."""
    copy = [dict(element) for element in VALID_ELEMENTS]
    copy[0].update(overrides)
    return copy


class TestConcealment:
    def test_research_instruction_does_not_leak_later_steps(self):
        """Step 1 must not describe steps 2 or 3."""
        research = steps.instruction_for("research", topic="kafka").lower()

        for leaked in ("atomic element", "prereq", "next_drill", "grade_drill", "quiz"):
            assert leaked not in research, f"research instruction leaks {leaked!r}"

    def test_decompose_instruction_does_not_leak_the_drill_loop(self):
        decompose = steps.instruction_for("decompose").lower()

        for leaked in ("next_drill", "grade_drill", "recall", "explain back"):
            assert leaked not in decompose, f"decompose instruction leaks {leaked!r}"

    def test_each_step_names_only_its_own_callback(self):
        for phase in ("research", "decompose"):
            assert "submit_step" in steps.instruction_for(phase, topic="x")


class TestResearchValidator:
    def test_accepts_a_substantial_document(self):
        assert steps.validate("research", "x" * steps.MIN_RESEARCH_CHARS) is None

    def test_rejects_a_thin_document_and_says_why(self):
        error = steps.validate("research", "Kafka is a message queue.")
        assert error is not None
        assert str(steps.MIN_RESEARCH_CHARS) in error

    def test_rejects_a_non_string(self):
        assert steps.validate("research", {"summary": "..."}) is not None

    def test_whitespace_does_not_count_toward_length(self):
        assert steps.validate("research", " " * 5000) is not None


class TestDecomposeValidator:
    def test_accepts_a_well_formed_decomposition(self):
        assert steps.validate("decompose", VALID_ELEMENTS) is None

    def test_rejects_a_non_list(self):
        assert steps.validate("decompose", "Partitions, consumer groups") is not None

    def test_rejects_too_few_elements(self):
        error = steps.validate("decompose", VALID_ELEMENTS[:1])
        assert error is not None and str(steps.MIN_ELEMENTS) in error

    def test_rejects_too_many_elements(self):
        many = [
            {"name": f"E{i}", "explanation": "x" * 50, "prereqs": []}
            for i in range(steps.MAX_ELEMENTS + 1)
        ]
        assert steps.validate("decompose", many) is not None

    def test_rejects_a_missing_name(self):
        assert steps.validate("decompose", elements_with(name="")) is not None

    def test_rejects_duplicate_names(self):
        dupes = [dict(element) for element in VALID_ELEMENTS]
        dupes[1]["name"] = dupes[0]["name"]
        error = steps.validate("decompose", dupes)
        assert error is not None and "unique" in error

    def test_rejects_a_stub_explanation(self):
        error = steps.validate("decompose", elements_with(explanation="It's a log."))
        assert error is not None and "explanation" in error

    def test_rejects_a_self_prerequisite(self):
        error = steps.validate("decompose", elements_with(prereqs=["Partitions"]))
        assert error is not None and "itself" in error

    def test_rejects_an_unknown_prerequisite(self):
        broken = [dict(element) for element in VALID_ELEMENTS]
        broken[1]["prereqs"] = ["Brokers"]
        error = steps.validate("decompose", broken)
        assert error is not None and "Brokers" in error

    def test_rejects_a_graph_with_no_starting_point(self):
        """Every element gated behind another means nothing is ever drillable."""
        circular = [
            {"name": "A", "explanation": "x" * 50, "prereqs": ["B"]},
            {"name": "B", "explanation": "x" * 50, "prereqs": ["C"]},
            {"name": "C", "explanation": "x" * 50, "prereqs": ["A"]},
        ]
        error = steps.validate("decompose", circular)
        assert error is not None and "nowhere to start" in error

    def test_rejects_malformed_prereqs(self):
        assert steps.validate("decompose", elements_with(prereqs="Partitions")) is not None

    def test_missing_prereqs_key_is_treated_as_no_prereqs(self):
        no_key = [
            {"name": "A", "explanation": "x" * 50},
            {"name": "B", "explanation": "x" * 50, "prereqs": ["A"]},
            {"name": "C", "explanation": "x" * 50, "prereqs": ["A"]},
        ]
        assert steps.validate("decompose", no_key) is None


class TestStepTable:
    def test_phases_chain_in_order(self):
        assert steps.STEPS["research"].next_phase == "decompose"
        assert steps.STEPS["decompose"].next_phase == "drill"

    def test_topic_is_interpolated_into_the_research_instruction(self):
        assert "kafka" in steps.instruction_for("research", topic="kafka")

    def test_submitting_during_the_drill_phase_is_rejected(self):
        """The drill loop has its own tools; submit_step has nothing to accept."""
        assert steps.validate("drill", "anything") is not None


class TestDrillPrompts:
    @pytest.mark.parametrize("kind", ["recall", "explain_back", "apply"])
    def test_every_kind_produces_a_prompt_carrying_the_explanation(self, kind):
        prompt = steps.drill_prompt(kind, VALID_ELEMENTS[0])

        assert VALID_ELEMENTS[0]["explanation"] in prompt
        assert VALID_ELEMENTS[0]["name"] in prompt
        assert "grade_drill" in prompt

    def test_prompts_differ_by_kind(self):
        prompts = {
            kind: steps.drill_prompt(kind, VALID_ELEMENTS[0])
            for kind in ("recall", "explain_back", "apply")
        }
        assert len(set(prompts.values())) == 3

    def test_the_explanation_is_marked_as_not_for_the_user(self):
        prompt = steps.drill_prompt("recall", VALID_ELEMENTS[0])
        assert "unless they get it wrong" in prompt

    def test_apply_demands_a_novel_scenario(self):
        assert "novel" in steps.drill_prompt("apply", VALID_ELEMENTS[0])
