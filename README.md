# learning-mcp

An MCP server that teaches you a topic by **enforcing** a pedagogical workflow
instead of suggesting one.

Ask a chat model to "teach me Kafka step by step" and it will agree, then
quietly compress five steps into one. That isn't disobedience — it's what
happens when the whole plan sits in context at once: the model can see step 5
while working step 1, so it hedges step 1 toward the finish and merges anything
it judges redundant.

This server holds the steps instead. The next instruction does not exist in the
model's context until it has handed back a valid artifact for the current one.
Sequencing stops being a request and becomes a data dependency.

## The workflow

```
research  ->  decompose  ->  drill (loop)  ->  done
```

1. **Research** — build a comprehensive, cited picture of the topic.
2. **Decompose** — break it into atomic elements, each with its prerequisites.
   The result is a DAG, not a list.
3. **Drill** — the loop that actually teaches. One element at a time, chosen by
   what's unlocked, due, and weakest.

## What makes it a tutor rather than a quiz

**Retrieval practice over re-reading.** The default action is to ask, wait, and
grade. Explanation is the fallback after a miss, not the main event.

**Escalating demand.** Each element moves `recall` → `explain_back` → `apply` as
it becomes familiar. You have to produce the idea, not recognize it.

**Prerequisites are enforced.** An element is only drillable once everything it
depends on is mastered, so you're never quizzed on consumer groups before
partitions.

**Interleaving comes free.** Once several elements are unlocked, the scheduler
alternates rather than drilling one to exhaustion.

**Spacing, and a gate that resists cramming.** Reviews follow an SM-2 interval
ladder. Mastery additionally requires that one success landed a full day after a
previous one — three right answers in a single sitting is short-term memory, and
the gate says so.

## The answer comes from you, not the model

During a drill the server suspends mid-tool-call to collect your answer, which
then reaches the model as a tool result it did not author. It cannot ask a
question and answer it on your behalf, and the question is recorded verbatim
next to whatever verdict it gives.

That suspension is a resolver (`Annotated[..., Resolve(...)]`). The SDK
negotiates how it travels: on clients speaking MCP 2026-07-28 or later it
becomes a **Multi Round-Trip Request** — the call returns `input_required` and
resumes when the client retries with `input_responses` — and on older clients
it falls back to a standalone elicitation mid-call. Same code either way.

Clients supporting neither can still run the loop by asking in chat and passing
the question and answer to `grade_drill`. That path works fine; it just loses
the guarantee above.

## Install

Requires **MCP SDK 2.0+** — the drill loop uses `MCPServer` and the
`Resolve`/`Elicit` round trip, neither of which exists in the 1.x FastMCP API.

```bash
pip install -e ".[dev]"
```

Register with a client:

```bash
claude mcp add learning -- learning-mcp
```

## Storage

Everything lives under `~/.learn` (override with `LEARN_HOME`). SQLite is the
source of truth; markdown is a projection of it, so a topic stays readable and
greppable without the tool.

```
~/.learn/
  learn.db
  topics/kafka/
    research.md
    elements/01-partitions.md
    progress.md
```

The schema is deliberately graph-shaped — prerequisites and concepts are their
own tables, never JSON on a row — so a Neo4j projection later is an export
rather than a rewrite. `concepts` is global while `elements` are topic-scoped,
which is the seam that will let "partitioning" learned under Kafka count for
itself again under Kinesis.

## Design

The pedagogy lives in `steps.py`, `mastery.py`, and `scheduler.py`, none of
which import `mcp`. That's deliberate: the teaching logic is a plain Python
library that happens to be served over MCP, so it can be unit-tested without a
model in the loop and re-fronted without a rewrite.

`server.py` is a thin adapter. Every advance requires the previous step's
artifact as an argument — the model cannot obtain step N+1 without paying for
step N.

## Development

```bash
pytest
```
