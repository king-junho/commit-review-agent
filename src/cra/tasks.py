"""작업 등록·활성화와 커밋-작업 연결.

연결 우선순위: 커밋 트레일러 `Task: CRA-<n>` > 저장소 활성 작업 > 연결 안 함.
연결할 작업을 임의로 추측하지 않는다.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from cra.commits import get_or_create_repo

TASK_PREFIX = "CRA-"
_TRAILER_RE = re.compile(r"^task\s*:\s*(?:CRA-)?(\d+)\s*$", re.IGNORECASE)


class TaskError(Exception):
    pass


@dataclass(frozen=True)
class Task:
    id: int
    title: str
    goal: str
    expected: str
    status: str
    created_at: str

    @property
    def key(self) -> str:
        return f"{TASK_PREFIX}{self.id}"


def parse_task_key(value: str) -> int:
    m = re.fullmatch(r"(?:CRA-)?(\d+)", value.strip(), re.IGNORECASE)
    if not m:
        raise TaskError(f"작업 키 형식이 아닙니다: {value} (예: CRA-3)")
    return int(m.group(1))


def task_from_trailer(message: str) -> int | None:
    """메시지 마지막 문단의 `Task: CRA-<n>` 트레일러를 찾는다. 첫 줄(제목)은 대상이 아니다."""
    paragraphs = [p for p in message.strip().split("\n\n") if p.strip()]
    if len(paragraphs) < 2:
        return None
    for line in paragraphs[-1].splitlines():
        m = _TRAILER_RE.match(line.strip())
        if m:
            return int(m.group(1))
    return None


def _row_to_task(row: sqlite3.Row) -> Task:
    return Task(row["id"], row["title"], row["goal"], row["expected"], row["status"], row["created_at"])


def add_task(conn: sqlite3.Connection, title: str, goal: str, expected: str) -> Task:
    for label, value in (("제목", title), ("작업 목적", goal), ("기대 동작", expected)):
        if not value.strip():
            raise TaskError(f"{label}을(를) 입력하세요.")
    with conn:
        cur = conn.execute(
            "INSERT INTO task(title, goal, expected) VALUES (?, ?, ?)",
            (title.strip(), goal.strip(), expected.strip()),
        )
    return get_task(conn, cur.lastrowid)


def get_task(conn: sqlite3.Connection, task_id: int) -> Task:
    row = conn.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise TaskError(f"작업이 없습니다: {TASK_PREFIX}{task_id}")
    return _row_to_task(row)


def list_tasks(conn: sqlite3.Connection) -> list[Task]:
    return [_row_to_task(r) for r in conn.execute("SELECT * FROM task ORDER BY id")]


def start_task(conn: sqlite3.Connection, repo_path: Path, task_id: int) -> Task:
    task = get_task(conn, task_id)
    if task.status != "open":
        raise TaskError(f"종료된 작업입니다: {task.key}")
    with conn:
        repo_id = get_or_create_repo(conn, repo_path)
        conn.execute(
            """
            INSERT INTO repo_active_task(repo_id, task_id) VALUES (?, ?)
            ON CONFLICT(repo_id) DO UPDATE SET task_id = excluded.task_id,
                started_at = strftime('%Y-%m-%dT%H:%M:%SZ','now')
            """,
            (repo_id, task_id),
        )
    return task


def stop_task(conn: sqlite3.Connection, repo_path: Path) -> bool:
    with conn:
        cur = conn.execute(
            "DELETE FROM repo_active_task WHERE repo_id = (SELECT id FROM repo WHERE path = ?)",
            (str(repo_path),),
        )
    return cur.rowcount > 0


def active_task(conn: sqlite3.Connection, repo_path: Path) -> Task | None:
    row = conn.execute(
        """
        SELECT t.* FROM repo_active_task a JOIN repo r ON r.id = a.repo_id JOIN task t ON t.id = a.task_id
        WHERE r.path = ?
        """,
        (str(repo_path),),
    ).fetchone()
    return _row_to_task(row) if row else None


@dataclass(frozen=True)
class LinkResult:
    task: Task | None
    source: str | None  # trailer, active, manual, None
    warning: str | None = None


def auto_link_commit(conn: sqlite3.Connection, commit_id: int, *, newly_collected: bool) -> LinkResult:
    """수집 직후 커밋을 작업에 연결한다.

    - 이미 연결된 커밋은 바꾸지 않는다.
    - 활성 작업 연결은 (1) 새로 수집했고 (2) 작업을 활성화한 뒤에 만든 커밋에만 적용한다.
      작업 시작 전 커밋을 나중에 수집하거나 다시 수집할 때 지금의 활성 작업이 잘못 붙지 않게 하기 위해서다.
    """
    row = conn.execute(
        "SELECT c.repo_id, c.message, c.task_id, c.task_source, c.committed_at, r.path FROM commit_rec c "
        "JOIN repo r ON r.id = c.repo_id WHERE c.id = ?",
        (commit_id,),
    ).fetchone()
    if row["task_id"] is not None:
        return LinkResult(get_task(conn, row["task_id"]), row["task_source"])

    trailer_id = task_from_trailer(row["message"])
    if trailer_id is not None:
        try:
            task = get_task(conn, trailer_id)
        except TaskError:
            return LinkResult(
                None, None, f"트레일러의 작업 {TASK_PREFIX}{trailer_id}이(가) 없어 연결하지 않았습니다."
            )
        _set_link(conn, commit_id, task.id, "trailer")
        return LinkResult(task, "trailer")

    if newly_collected:
        active = conn.execute(
            "SELECT task_id, started_at FROM repo_active_task WHERE repo_id = ?", (row["repo_id"],)
        ).fetchone()
        if active is not None and _parse_ts(row["committed_at"]) >= _parse_ts(active["started_at"]):
            task = get_task(conn, active["task_id"])
            _set_link(conn, commit_id, task.id, "active")
            return LinkResult(task, "active")
    return LinkResult(None, None)


def _parse_ts(value: str) -> datetime:
    """git의 ISO 8601(+09:00)과 SQLite의 UTC(Z) 시각을 비교 가능하게 만든다."""
    return datetime.fromisoformat(value)


def link_commit(conn: sqlite3.Connection, commit_id: int, task_id: int) -> Task:
    task = get_task(conn, task_id)
    _set_link(conn, commit_id, task.id, "manual")
    return task


def _set_link(conn: sqlite3.Connection, commit_id: int, task_id: int, source: str) -> None:
    with conn:
        conn.execute(
            "UPDATE commit_rec SET task_id = ?, task_source = ? WHERE id = ?", (task_id, source, commit_id)
        )
