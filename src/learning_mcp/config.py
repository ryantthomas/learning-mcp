"""Where learning history lives on disk.

Everything sits under one directory so the whole record is portable and
backup-able, and — because topics are also written out as markdown — greppable
and git-friendly. Override with the LEARN_HOME environment variable.
"""

from __future__ import annotations

import os
from pathlib import Path


def learn_home() -> Path:
    raw = os.environ.get("LEARN_HOME")
    home = Path(raw).expanduser() if raw else Path.home() / ".learn"
    home.mkdir(parents=True, exist_ok=True)
    return home


def db_path() -> Path:
    return learn_home() / "learn.db"


def topics_dir() -> Path:
    d = learn_home() / "topics"
    d.mkdir(parents=True, exist_ok=True)
    return d
