"""Projecting a topic onto disk as markdown.

SQLite is the source of truth; this is a view of it, regenerated wholesale
rather than patched. The reason to have it at all is that the research pass is
the expensive artifact in this whole system, and it should not be trapped
inside a binary file — you want to reread it on a train, grep it, and commit it
next to your notes.

Anything written here is disposable: delete the folder and the next write
rebuilds it from the database.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from . import db, mastery
from .config import topics_dir


def topic_dir(topic_name: str) -> Path:
    d = topics_dir() / db.slugify(topic_name)
    d.mkdir(parents=True, exist_ok=True)
    return d


def write(topic_id: str) -> Path:
    """Regenerate a topic's whole folder. Returns the folder path."""
    topic = db.get_topic(topic_id)
    if topic is None:
        raise ValueError(f"No topic with id {topic_id!r}")

    root = topic_dir(topic["name"])
    elements = db.get_elements(topic_id)

    if topic["research_md"]:
        (root / "research.md").write_text(
            f"# {topic['name']} — research\n\n{topic['research_md'].strip()}\n",
            encoding="utf-8",
        )

    if elements:
        elements_dir = root / "elements"
        elements_dir.mkdir(exist_ok=True)
        # Rebuild from scratch so a re-decomposition doesn't leave orphans behind.
        for stale in elements_dir.glob("*.md"):
            stale.unlink()
        for position, element in enumerate(elements, start=1):
            name = f"{position:02d}-{db.slugify(element['name'])}.md"
            (elements_dir / name).write_text(_element_md(element), encoding="utf-8")

    (root / "progress.md").write_text(
        _progress_md(topic, elements, db.topic_progress(topic_id)), encoding="utf-8"
    )
    return root


def _element_md(element: dict) -> str:
    prereqs = ", ".join(element["prereqs"]) if element["prereqs"] else "none"
    status = mastery.describe(element)
    lines = [
        f"# {element['name']}",
        "",
        element["explanation"].strip(),
        "",
        "## Status",
        "",
        f"- **State:** {status}",
        f"- **Prerequisites:** {prereqs}",
        f"- **Correct in a row:** {element['correct'] or 0}",
        f"- **Lapses:** {element['lapses'] or 0}",
    ]
    if element.get("due_at"):
        lines.append(f"- **Next review:** {_date(element['due_at'])}")
    if element.get("mastered_at"):
        lines.append(f"- **Mastered:** {_date(element['mastered_at'])}")
    return "\n".join(lines) + "\n"


def _progress_md(topic: dict, elements: list[dict], progress: dict) -> str:
    lines = [
        f"# {topic['name']} — progress",
        "",
        f"{progress['mastered']} of {progress['total']} elements mastered"
        f" ({progress['in_progress']} in progress, {progress['untouched']} untouched).",
        "",
        "| Element | State | Next review | Prerequisites |",
        "| --- | --- | --- | --- |",
    ]
    for element in elements:
        state = mastery.describe(element)
        due = _date(element["due_at"]) if element.get("due_at") else "—"
        prereqs = ", ".join(element["prereqs"]) or "—"
        lines.append(f"| {element['name']} | {state} | {due} | {prereqs} |")

    lines += ["", f"_Generated {datetime.now(timezone.utc).date().isoformat()}._"]
    return "\n".join(lines) + "\n"


def _date(timestamp: str) -> str:
    """Dates are enough here — the hour a review falls due is noise to a reader."""
    try:
        return datetime.fromisoformat(timestamp).date().isoformat()
    except ValueError:
        return timestamp
