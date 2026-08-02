"""MCP server exposing the tutor.

MCP advertises a flat list of tools with no ordering, so a workflow has to be
enforced somewhere other than the tool list. Here it lives in the session's
`phase` column plus the step table in `steps.py`: a tool call returns the
instruction for the current phase and nothing else, and the only way to obtain
the next instruction is to hand back a valid artifact for the current one.

That is the whole design. The model cannot skip a step because it does not have
the text of the next step until it pays for this one — concealment rather than
compliance.

The drill loop adds a second gate on top. `ask_user` suspends mid-call to
collect the learner's answer, so the answer reaches the model as a tool result
it did not author. That suspension is a resolver (`Annotated[..., Resolve(...)]`):
on clients speaking 2026-07-28 or later it becomes a Multi Round-Trip Request —
the call returns `input_required` and resumes when the client retries with
`input_responses` — and on older clients the SDK falls back to a standalone
elicitation mid-call. Same code either way; the protocol is negotiated for us.

Clients supporting neither can still run the loop by asking in chat and passing
the question and answer to `grade_drill` directly. That path loses only the
guarantee that the model didn't write the learner's answer itself.
"""

from __future__ import annotations

import argparse
import hmac
import os
from dataclasses import dataclass
from typing import Annotated, Any

from mcp.server.mcpserver import Elicit, ElicitationResult, MCPServer, Resolve
from pydantic import BaseModel, Field

from . import db, markdown, mastery, scheduler, steps

INSTRUCTIONS = """\
This server runs a structured tutoring workflow. It hands out one instruction at
a time and holds the rest.

Working rules:
- Follow the instruction you were given, then call back. Do not ask what comes
  next, do not plan ahead out loud, and do not tell the user what the later
  steps are — they learn better without knowing what's being set up.
- One question, then stop. In the drill loop, ask exactly one question and wait.
  Never ask a question and answer it in the same message.
- Grade strictly. `correct` means they demonstrated the idea, not that they said
  something adjacent to it. A generous pass pushes the next review weeks out and
  the user quietly loses the concept. When in doubt, `partial`.
- Explain only after a miss, and only then. Plain English, an analogy where it
  genuinely helps, and assume no prior knowledge beyond what they have already
  demonstrated in this session.
- Never mention scheduling. Don't say an element is "due", "overdue", or nearly
  mastered. Knowing a test is coming changes how someone answers it.
- If a tool returns an error, read it and fix the artifact. An error means the
  step is not done, not that you should move on.
"""

mcp = MCPServer("learning", instructions=INSTRUCTIONS)


class DrillAnswer(BaseModel):
    """What the learner types back during a drill."""

    answer: str = Field(description="Your answer, in your own words.")


def _ask(question: str) -> Elicit[DrillAnswer]:
    """Resolver for `ask_user`: put the model's question to the learner.

    Returning an `Elicit` marker hands the round trip to the framework, which
    picks MRTR or standalone elicitation based on the negotiated protocol
    version. `question` is filled from the tool's own argument of that name.
    """
    return Elicit(message=question, schema=DrillAnswer)


# --- workflow ---------------------------------------------------------------


@mcp.tool()
def start_topic(topic: str) -> dict:
    """Begin learning a topic, or rejoin one already in progress.

    Call this first, whenever the user wants to learn or study something.
    Returns the instruction for the current step and nothing about later ones.

    Re-calling this for a topic already underway resumes it rather than starting
    over — mastery is tracked per element, so a second pass would split the
    record rather than double it.

    Args:
        topic: What to learn, e.g. "kafka consumer groups" or "options pricing".
    """
    if not topic.strip():
        return {"error": "Which topic? Ask the user and call again."}

    session = db.start_session(topic)
    return {
        "session_id": session["id"],
        "topic": session["topic_name"],
        "phase": session["phase"],
        "resumed": session.get("resumed", False),
        "instruction": steps.instruction_for(session["phase"], topic=session["topic_name"]),
    }


@mcp.tool()
def submit_step(session_id: str, artifact: Any) -> dict:
    """Hand in the current step's work and receive the next instruction.

    This is the only way to advance. The artifact is checked for shape before
    the phase moves, so a thin or malformed submission comes back with a reason
    and the phase is unchanged — fix it and submit again rather than continuing.

    Args:
        session_id: From start_topic.
        artifact: Whatever the current instruction asked you to produce — the
            research markdown as a string, or the decomposition as a list of
            {name, explanation, prereqs} objects.
    """
    session = db.get_session(session_id)
    if session is None:
        return {"error": f"No session {session_id!r}. Call start_topic first."}

    phase = session["phase"]
    problem = steps.validate(phase, artifact)
    if problem:
        # The gate: phase is deliberately not advanced.
        return {"error": problem, "phase": phase, "advanced": False}

    step = steps.STEPS[phase]
    try:
        if phase == "research":
            db.save_research(session["topic_id"], artifact)
        elif phase == "decompose":
            db.save_elements(session["topic_id"], artifact)
    except ValueError as exc:
        return {"error": str(exc), "phase": phase, "advanced": False}

    db.set_phase(session_id, step.next_phase)
    markdown.write(session["topic_id"])

    return {
        "phase": step.next_phase,
        "advanced": True,
        "instruction": steps.instruction_for(step.next_phase, topic=session["topic_name"]),
    }


# --- the drill loop ---------------------------------------------------------


@mcp.tool()
def next_drill(session_id: str) -> dict:
    """Get the next element to drill and the kind of question to ask about it.

    The choice accounts for prerequisites, review schedule and relative
    weakness, so take what you're given rather than picking a topic yourself.
    Returns the element's own explanation for grading against — do not show that
    to the user unless they get the question wrong.

    Args:
        session_id: From start_topic.
    """
    session = db.get_session(session_id)
    if session is None:
        return {"error": f"No session {session_id!r}. Call start_topic first."}
    if session["phase"] not in ("drill", "done"):
        return {
            "error": f"Still in the {session['phase']} phase — finish that first.",
            "instruction": steps.instruction_for(session["phase"], topic=session["topic_name"]),
        }

    drill = scheduler.next_drill(session["topic_id"])
    if drill is None:
        db.set_phase(session_id, "done")
        progress = db.topic_progress(session["topic_id"])
        return {
            "done": True,
            "message": (
                f"Every element in {session['topic_name']} is mastered and nothing "
                f"is due for review. Tell the user they're finished for now."
            ),
            "progress": progress,
        }

    return {
        "element_id": drill["element_id"],
        "name": drill["name"],
        "kind": drill["kind"],
        "instruction": steps.drill_prompt(drill["kind"], drill),
    }


@mcp.tool()
def ask_user(
    session_id: str,
    element_id: str,
    question: str,
    reply: Annotated[ElicitationResult[DrillAnswer], Resolve(_ask)],
) -> dict:
    """Put your drill question to the user and return their answer.

    Prefer this over asking in chat. The answer comes back to you as a tool
    result, which means it is genuinely the user's, and the question is recorded
    verbatim next to whatever verdict you give it.

    If this tool errors because the client can't prompt the user, ask your
    question in the chat instead and pass both `question` and `answer` to
    `grade_drill`.

    Args:
        session_id: From start_topic.
        element_id: From next_drill.
        question: The question, worded exactly as the user should see it.
    """
    element = db.get_element(element_id)
    if element is None:
        return {"error": f"No element {element_id!r}. Call next_drill first."}
    if not question.strip():
        return {"error": "The question is empty."}

    kind = mastery.next_drill_kind(mastery.state_from_row(element))
    drill_id = db.open_drill(element_id, kind, question, session_id=session_id)

    if reply.action != "accept":
        return {
            "drill_id": drill_id,
            "skipped": True,
            "instruction": (
                "The user didn't answer. Don't grade it and don't press — call "
                "next_drill and move to something else."
            ),
        }

    return {
        "drill_id": drill_id,
        "answer": reply.data.answer,
        "instruction": (
            "Grade this against the element's explanation and call grade_drill. "
            "Be strict: adjacent wording without the underlying idea is `partial`."
        ),
    }


@mcp.tool()
def grade_drill(
    session_id: str,
    element_id: str,
    verdict: str,
    answer: str | None = None,
    question: str | None = None,
    notes: str | None = None,
) -> dict:
    """Record how the user did, and schedule when the element comes back.

    A question has to exist before a verdict can attach to it: either you asked
    through `ask_user`, or you asked in chat and pass `question` and `answer`
    here. Grading an element you never actually asked about is rejected.

    Args:
        session_id: From start_topic.
        element_id: The element that was drilled.
        verdict: "correct", "partial", or "incorrect". See the standing rules on
            strictness — when genuinely torn, "partial" is the honest answer.
        answer: What the user said, in their words.
        question: Only when you asked in chat instead of through ask_user.
        notes: What they missed, in a phrase. Worth filling in — it's the only
            record of *how* they were wrong.
    """
    if verdict not in mastery.VERDICTS:
        return {"error": f"verdict must be one of {list(mastery.VERDICTS)}"}

    session = db.get_session(session_id)
    if session is None:
        return {"error": f"No session {session_id!r}."}

    element = db.get_element(element_id)
    if element is None:
        return {"error": f"No element {element_id!r}."}

    open_drill = db.open_drill_for(element_id)
    if open_drill is None:
        if not question:
            return {
                "error": (
                    "No open question for that element. Either call ask_user, or "
                    "pass the `question` you asked in chat — a verdict with no "
                    "question behind it isn't evidence of anything."
                )
            }
        kind = mastery.next_drill_kind(mastery.state_from_row(element))
        drill_id = db.open_drill(element_id, kind, question, session_id=session_id)
        open_drill = {"id": drill_id}

    db.close_drill(open_drill["id"], verdict, answer=answer, notes=notes)

    state = mastery.review(mastery.state_from_row(element), verdict)
    db.update_mastery(element_id, state)
    markdown.write(session["topic_id"])

    progress = db.topic_progress(session["topic_id"])
    response = {
        "recorded": verdict,
        "element": element["name"],
        "mastered": mastery.is_mastered(state),
        "progress": f"{progress['mastered']}/{progress['total']} mastered",
    }

    if verdict != "correct":
        response["instruction"] = (
            "Explain this element to the user now, in plain English with an "
            "analogy if one helps. Then call next_drill — do not re-ask the same "
            "question, it will come back on its own."
        )
        response["explanation"] = element["explanation"]
    else:
        response["instruction"] = (
            "Acknowledge briefly and call next_drill. Don't over-praise and don't "
            "mention scheduling."
        )
    return response


# --- orientation ------------------------------------------------------------


@mcp.tool()
def status(session_id: str) -> dict:
    """Where this topic stands: phase, mastery counts, and what's still locked.

    Useful for orienting mid-session or after a break. Report it to the user as
    progress, not as a schedule — don't read out due dates.

    Args:
        session_id: From start_topic.
    """
    session = db.get_session(session_id)
    if session is None:
        return {"error": f"No session {session_id!r}."}

    elements = db.get_elements(session["topic_id"])
    locked = {e["name"] for e in scheduler.locked(session["topic_id"])}

    return {
        "topic": session["topic_name"],
        "phase": session["phase"],
        "progress": db.topic_progress(session["topic_id"]),
        "elements": [
            {
                "name": element["name"],
                "state": (
                    "locked"
                    if element["name"] in locked and not element["mastered"]
                    else mastery.describe(element)
                ),
                "prereqs": element["prereqs"],
            }
            for element in elements
        ],
    }


@mcp.tool()
def resume() -> dict:
    """List topics with elements due for review right now.

    Call this when the user opens a session without naming a topic, or asks what
    they should study. Reviewing something about to decay beats starting
    something new, so offer these before suggesting a fresh topic.
    """
    due = db.topics_with_due_elements()
    if not due:
        overall = db.stats()
        return {
            "due": [],
            "message": (
                "Nothing is due for review."
                if overall["topics"]
                else "No topics yet — ask the user what they'd like to learn."
            ),
            "stats": overall,
        }

    return {
        "due": [
            {
                "topic": row["topic_name"],
                "session_id": row["session_id"],
                "elements_due": row["due_count"],
            }
            for row in due
        ],
        "instruction": (
            "Offer these to the user. When they pick one, call next_drill with "
            "that session_id — the research and decomposition are already done."
        ),
    }


# --- workflow entry point ---------------------------------------------------


@mcp.prompt()
def learn(topic: str = "") -> str:
    """Learn a topic properly, end to end."""
    opening = (
        f"I want to learn: {topic}."
        if topic
        else "Ask me what I want to learn, or call resume to see what's due."
    )
    return f"""\
{opening}

Use the learning server. Call start_topic and follow the instruction it gives
you, then call back for the next one. Don't plan the whole session up front —
you'll be told each step when you get to it.

Throughout: ask one question at a time and wait for my answer, grade me
strictly, and explain things only after I've got them wrong.
"""


# --- running it -------------------------------------------------------------
#
# Two ways to run:
#
#   learning-mcp                                   stdio, for a local client
#   learning-mcp --transport streamable-http ...    HTTP, for a hosted instance
#
# Auth applies only to the HTTP transport. stdio is a subprocess of the client
# and exposes nothing to the network, so a token there would be theatre.

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class Launch:
    """A validated decision about how to run. Separated from actually running so
    the fail-closed rule below can be tested without opening a socket."""

    transport: str
    host: str
    port: int
    token: str | None


class BearerAuthMiddleware:
    """Require `Authorization: Bearer <token>` on every HTTP request.

    Deliberately not the SDK's `token_verifier`: that path requires full
    `AuthSettings` (OAuth issuer and resource-server URLs) because it implements
    an OAuth resource server. This instance has exactly one user and one shared
    secret, and advertising OAuth metadata that doesn't work would be worse than
    not advertising it.

    Note this is enough for Claude Code and other CLI clients, which can send a
    custom header. It is NOT enough for claude.ai custom connectors, whose UI
    only accepts OAuth — that needs a real authorization server.
    """

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}"

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        presented = headers.get(b"authorization", b"").decode("latin-1")
        # Constant-time: a timing oracle on a bearer token is a real leak.
        if not hmac.compare_digest(presented, self.expected):
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b'Bearer realm="learning-mcp"'),
                ],
            })
            await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
            return

        await self.app(scope, receive, send)


def plan_launch(argv: list[str] | None = None, env: dict[str, str] | None = None) -> Launch:
    """Parse arguments and environment into a validated launch decision.

    Exits with an error rather than starting an unauthenticated server on a
    public interface. That case is silent and severe — an open URL is a
    read/write handle on someone's entire learning history — so it fails closed
    instead of warning.
    """
    env = os.environ if env is None else env

    parser = argparse.ArgumentParser(
        prog="learning-mcp",
        description="An MCP server that teaches a topic through an enforced workflow.",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=env.get("LEARNING_MCP_TRANSPORT", "stdio"),
        help="stdio (default) for a local client; streamable-http to serve over the network.",
    )
    parser.add_argument(
        "--host",
        default=env.get("LEARNING_MCP_HOST", env.get("HOST", "127.0.0.1")),
        help="Interface to bind. Default 127.0.0.1. Use 0.0.0.0 in a container.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(env.get("LEARNING_MCP_PORT", env.get("PORT", "8000"))),
        help="Port to bind. Default 8000. Honours $PORT, which most hosts inject.",
    )
    args = parser.parse_args(argv)

    token = env.get("LEARNING_MCP_TOKEN") or None

    if args.transport == "streamable-http" and args.host not in LOOPBACK_HOSTS and not token:
        parser.error(
            f"refusing to serve on {args.host} without authentication.\n"
            "  Anyone who finds the URL could read and rewrite your learning history.\n"
            "  Set LEARNING_MCP_TOKEN to a long random string, or bind 127.0.0.1 for\n"
            "  local testing."
        )

    return Launch(transport=args.transport, host=args.host, port=args.port, token=token)


def build_http_app(token: str | None = None) -> Any:
    """The ASGI app, with auth wrapped around it when a token is configured.

    `stateless_http=True` is safe here and wanted: sessions live in SQLite rows
    rather than an in-memory map, and MRTR carries its resume state in the
    request payload — so a restarted or replaced instance picks up where the
    last one left off.
    """
    app = mcp.streamable_http_app(stateless_http=True)
    return BearerAuthMiddleware(app, token) if token else app


def main(argv: list[str] | None = None) -> None:
    launch = plan_launch(argv)

    if launch.transport == "stdio":
        mcp.run()
        return

    import uvicorn

    uvicorn.run(build_http_app(launch.token), host=launch.host, port=launch.port)


if __name__ == "__main__":
    main()
