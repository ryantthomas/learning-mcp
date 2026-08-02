"""The step table — the only place workflow prompts live.

This module is the actual product. Everything else is plumbing that makes sure
these instructions arrive one at a time, in order, and only after the previous
step produced something real.

Two properties are deliberate and worth preserving if you edit this file:

**Each instruction is self-contained.** A step never refers to what comes next,
because the model receiving it must not be able to optimize step 1 toward step
3. If you find yourself writing "later you'll need to...", that belongs in the
later step.

**Validators are structural, never semantic.** They check shape — is this a
list, does it have the required keys, is it long enough to be plausible — and
never quality. Quality is the model's job; the validator's job is to make
skipping a step fail loudly rather than silently.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

PHASES = ("research", "decompose", "drill", "done")

MIN_RESEARCH_CHARS = 800
MIN_ELEMENTS = 3
MAX_ELEMENTS = 40
MIN_EXPLANATION_CHARS = 40


@dataclass(frozen=True)
class Step:
    """One phase of the workflow.

    `validator` returns an error string when the artifact is unacceptable, or
    None when it passes. A non-None return must leave the session's phase
    unchanged — that is the gate.
    """

    name: str
    instruction: str
    validator: Callable[[Any], str | None]
    next_phase: str


# --- instructions -----------------------------------------------------------

RESEARCH_INSTRUCTION = """\
STEP 1 of this workflow: research.

Build a comprehensive picture of **{topic}**. Use your web search and fetch
tools — do not write this from memory alone, and say so plainly if you could
not verify something.

Cover, in this order:

1. **What problem it exists to solve.** What was painful before this existed?
   A reader who doesn't know why something was invented can't tell which of its
   features are essential and which are incidental.
2. **The core mental model.** The two or three ideas that, once held, make the
   rest follow. Be concrete about how the pieces relate.
3. **The mechanics.** How it actually works, in enough detail to reason about
   behaviour rather than recite vocabulary.
4. **Common misconceptions.** Specifically, things a beginner reliably gets
   wrong. These are worth more than another paragraph of definitions.
5. **Where the edges are.** What it's bad at, what it doesn't do, what people
   commonly reach for it for and shouldn't.

Write it as markdown, cite sources inline as links, and aim for depth over
breadth — this is the substrate everything after it is built from, so a thin
research pass produces a thin curriculum.

Do not begin instructing the user yet, and do not summarize this back to them
conversationally. Produce the document.

When it is finished, call `submit_step` with the full markdown as `artifact`.
"""

DECOMPOSE_INSTRUCTION = """\
STEP 2 of this workflow: decompose.

Break the research into **atomic elements** — the smallest units of
understanding the user has to individually possess. This is the step that turns
a document into a curriculum, so it deserves real thought.

Rules for a good element:

- **One idea.** If an element can be half-understood, it's two elements.
- **Testable in isolation.** You must be able to write a question whose answer
  demonstrates this specific understanding and not merely adjacent vocabulary.
- **Named as a concept, not a chapter.** "Consumer group rebalancing" is an
  element; "Chapter 3: Consumers" is not.
- **Explained in your own words.** The `explanation` is what gets shown when
  the user gets it wrong, so write it as the clearest short account you can,
  assuming zero prior knowledge and using an analogy where one genuinely helps.

For each element also list its **prereqs**: the other elements in this same set
that must be understood first. Be honest and minimal — a prereq means genuinely
cannot be understood without, not merely related to. These form a dependency
graph, so:

- Elements with no prereqs are where the user starts. There must be at least one.
- Do not create cycles. If two elements each need the other, they are one
  element, or there is a third element underneath both.
- Order does not matter; the graph gets sorted for you.

Aim for {min_elements}-{max_elements} elements. Fewer means they aren't atomic;
many more usually means the topic needs splitting.

Call `submit_step` with `artifact` as a list of objects:

    [
      {{"name": "...", "explanation": "...", "prereqs": []}},
      {{"name": "...", "explanation": "...", "prereqs": ["the first one"]}}
    ]

`prereqs` must contain exact `name` values from this same list.
"""

DRILL_INSTRUCTION = """\
STEP 3 of this workflow: drill.

The curriculum is built. From here the loop is:

1. Call `next_drill` to get one element and the kind of question to ask.
2. Ask the user that question and wait for their answer.
3. Call `grade_drill` with your verdict.
4. Repeat.

Standing rules for this phase, which matter more than anything else you do here:

- **Ask, then wait.** Do not ask a question and answer it yourself, and do not
  ask two at once. One question, then stop talking.
- **Grade strictly.** A generous pass is a disservice — it schedules the
  element far into the future and the user loses it. If they produced the right
  words without the underlying idea, that is `partial`, not `correct`.
- **Explain only after a miss.** On a wrong or partial answer, give the element's
  explanation in plain English, with an analogy, assuming no prior knowledge
  beyond what they have already demonstrated. Then move on — do not immediately
  re-ask the same question, it will come back on its own schedule.
- **Never reveal the schedule.** Don't tell the user an element is "due" or
  that they're near mastery. Knowing the test is coming changes how they answer.

Call `next_drill` now.
"""


def drill_prompt(kind: str, element: dict) -> str:
    """The exact instruction for one drill, given its escalation level."""
    name = element["name"]
    body = {
        "recall": (
            f"Ask the user a direct question that tests whether they can recall "
            f"and state what **{name}** is. Do not give them options and do not "
            f"hint. Their answer should have to contain the idea itself."
        ),
        "explain_back": (
            f"Ask the user to explain **{name}** back to you in their own words, "
            f"as if teaching someone who has never heard of it. You are looking "
            f"for the underlying idea, not the textbook phrasing — if they can "
            f"only reproduce the definition verbatim, that is `partial`."
        ),
        "apply": (
            f"Pose a concrete, novel scenario the user has not seen, which cannot "
            f"be resolved without correctly applying **{name}**. Ask what happens, "
            f"or what they would do, and why. Recognizing that the concept is "
            f"relevant is not enough — they have to use it correctly."
        ),
    }[kind]

    return f"""{body}

Ask this now, in one message, then stop and wait for their answer.

When they reply, call `grade_drill` with one of:
  correct   — they demonstrated the idea, not just adjacent words
  partial   — right direction, missing or muddled on something load-bearing
  incorrect — they don't have it yet

For reference while grading, this element was defined as:

    {element['explanation']}

Do not paste that explanation to the user unless they get it wrong.
"""


# --- validators -------------------------------------------------------------


def _validate_research(artifact: Any) -> str | None:
    if not isinstance(artifact, str):
        return "Research must be submitted as a markdown string."
    if len(artifact.strip()) < MIN_RESEARCH_CHARS:
        return (
            f"That research is {len(artifact.strip())} characters, which is too "
            f"thin to decompose into a curriculum (need at least "
            f"{MIN_RESEARCH_CHARS}). Go deeper — particularly on mechanics and "
            f"common misconceptions — and submit again."
        )
    return None


def _validate_decomposition(artifact: Any) -> str | None:
    if not isinstance(artifact, list):
        return "The decomposition must be a list of element objects."
    if len(artifact) < MIN_ELEMENTS:
        return (
            f"Only {len(artifact)} element(s). A topic worth learning decomposes "
            f"into at least {MIN_ELEMENTS}; if it genuinely doesn't, it is one "
            f"element of a larger topic."
        )
    if len(artifact) > MAX_ELEMENTS:
        return (
            f"{len(artifact)} elements is more than one curriculum. Either these "
            f"aren't atomic, or the topic should be split and learned in parts."
        )

    names: set[str] = set()
    for index, element in enumerate(artifact):
        where = f"element {index + 1}"
        if not isinstance(element, dict):
            return f"{where} is not an object with name/explanation/prereqs."

        name = element.get("name")
        if not isinstance(name, str) or not name.strip():
            return f"{where} is missing a name."
        if name in names:
            return f"Two elements are both named {name!r}; names must be unique."
        names.add(name)

        explanation = element.get("explanation")
        if not isinstance(explanation, str) or len(explanation.strip()) < MIN_EXPLANATION_CHARS:
            return (
                f"{name!r} needs a real explanation (at least "
                f"{MIN_EXPLANATION_CHARS} characters). This is the text shown "
                f"when the user gets it wrong, so a stub makes the tutor useless."
            )

        prereqs = element.get("prereqs", [])
        if not isinstance(prereqs, list) or not all(isinstance(p, str) for p in prereqs):
            return f"{name!r} has a malformed prereqs list; it must be a list of names."
        if name in prereqs:
            return f"{name!r} lists itself as its own prerequisite."

    unknown = {
        prereq
        for element in artifact
        for prereq in element.get("prereqs", [])
        if prereq not in names
    }
    if unknown:
        return (
            f"These prereqs don't match any element name: {sorted(unknown)}. "
            f"Prereqs must reference elements in this same decomposition."
        )

    if not any(not element.get("prereqs") for element in artifact):
        return (
            "Every element has a prerequisite, so there is nowhere to start. "
            "At least one element must have an empty prereqs list."
        )

    return None


# --- the table --------------------------------------------------------------

STEPS: dict[str, Step] = {
    "research": Step(
        name="research",
        instruction=RESEARCH_INSTRUCTION,
        validator=_validate_research,
        next_phase="decompose",
    ),
    "decompose": Step(
        name="decompose",
        instruction=DECOMPOSE_INSTRUCTION,
        validator=_validate_decomposition,
        next_phase="drill",
    ),
}


def instruction_for(phase: str, **context: Any) -> str:
    """The instruction text for a phase, with context interpolated."""
    if phase == "drill":
        return DRILL_INSTRUCTION
    if phase == "done":
        return "This topic is fully mastered and nothing is due for review."
    step = STEPS[phase]
    return step.instruction.format(
        topic=context.get("topic", "the topic"),
        min_elements=MIN_ELEMENTS,
        max_elements=MAX_ELEMENTS,
    )


def validate(phase: str, artifact: Any) -> str | None:
    """Structural check for a submitted artifact. None means it passes."""
    step = STEPS.get(phase)
    if step is None:
        return f"Nothing to submit during the {phase!r} phase."
    return step.validator(artifact)
