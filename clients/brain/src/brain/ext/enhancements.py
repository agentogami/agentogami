"""The platform's shared list of enhancement requests — generic gaps and counts only.

Next round item f (the owner's decisions on 0d6a53d, item 5): "one platform-level list shared
across clients … The client brain requests; the platform prepares. The workspace keeps the
request in the client's words. The shared list holds only the generic gap (no client text,
names or data) and how many workspaces asked for it." Per Harness Engineering SYSTEM-DESIGN
(read-only): UD-02 (a technique that cannot run today gives a reusable platform enhancement
proposal; the brain offers a supported alternative and never claims the capability is ready),
§10 (the resident client brain requests; a bounded platform job prepares), §12 (client
documents and tool outputs stay out of shared records) and §14 (what is shared across clients
is sanitized).

One SQLite file beside the research pack (``<workspaces>/.platform/enhancements.sqlite3``):
a row per gap with the gap's generic description, written by the engine from a closed set
(:func:`known_gaps`), and the number of workspaces that asked. Nothing else is stored: no
workspace id, no time, no client text. The brain tool ``propose_enhancement``
(``clients/brain/src/brain/tools.py``) counts a workspace once per gap; the client's words stay in
that workspace's ``needs/enhancements.md``.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

FILENAME = "enhancements.sqlite3"
_LOCK = threading.Lock()


class EnhancementError(ValueError):
    """A gap outside the closed set, or a description that is not the gap's own."""


def known_gaps() -> dict[str, str]:
    """Every gap any brain tool set can name, with its generic description (from code)."""
    from brain.facts import enhancement_gaps
    out: dict[str, str] = {}
    for tools in (frozenset(), frozenset({"ingest_document"}),
                  frozenset({"record_connection_need"}),
                  frozenset({"ingest_document", "record_connection_need"})):
        out.update(enhancement_gaps(tools))
    return out


class EnhancementList:
    def __init__(self, platform_dir: Path | str) -> None:
        self.path = Path(platform_dir) / FILENAME

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.execute("CREATE TABLE IF NOT EXISTS gaps ("
                     "gap TEXT PRIMARY KEY, description TEXT NOT NULL, "
                     "workspaces INTEGER NOT NULL CHECK (workspaces >= 0))")
        return conn

    def count(self, gap: str) -> None:
        """One more workspace asked for ``gap``. The description is the gap's own."""
        gaps = known_gaps()
        if gap not in gaps:
            raise EnhancementError(f"unknown gap {gap!r}; one of {sorted(gaps)}")
        with _LOCK:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO gaps (gap, description, workspaces) VALUES (?, ?, 1) "
                             "ON CONFLICT(gap) DO UPDATE SET workspaces = workspaces + 1, "
                             "description = excluded.description", (gap, gaps[gap]))
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def counts(self) -> list[dict]:
        """The shared list, most-asked first: [{gap, description, workspaces}]."""
        if not self.path.is_file():
            return []
        conn = self._connect()
        try:
            rows = conn.execute("SELECT gap, description, workspaces FROM gaps "
                                "ORDER BY workspaces DESC, gap").fetchall()
        finally:
            conn.close()
        return [{"gap": g, "description": d, "workspaces": n} for g, d, n in rows]
