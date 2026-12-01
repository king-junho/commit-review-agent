"""수집한 커밋을 SQLite에 저장·조회한다. 같은 저장소·커밋은 한 번만 저장한다."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from cra.git_collect import ChangedFile, CommitInfo


@dataclass(frozen=True)
class SaveResult:
    commit_id: int
    created: bool  # False면 이미 저장되어 있던 커밋


def get_or_create_repo(conn: sqlite3.Connection, repo_path: Path) -> int:
    conn.execute("INSERT OR IGNORE INTO repo(path) VALUES (?)", (str(repo_path),))
    return conn.execute("SELECT id FROM repo WHERE path = ?", (str(repo_path),)).fetchone()[0]


def save_commit(conn: sqlite3.Connection, info: CommitInfo) -> SaveResult:
    """커밋 내용은 불변이므로 이미 있으면 다시 쓰지 않는다."""
    with conn:
        repo_id = get_or_create_repo(conn, info.repo_path)
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO commit_rec
              (repo_id, sha, parents, diff_base, author_name, authored_at, committed_at, message, diff)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo_id,
                info.sha,
                " ".join(info.parents),
                info.diff_base,
                info.author_name,
                info.authored_at,
                info.committed_at,
                info.message,
                info.diff,
            ),
        )
        created = cur.rowcount == 1
        commit_id = conn.execute(
            "SELECT id FROM commit_rec WHERE repo_id = ? AND sha = ?", (repo_id, info.sha)
        ).fetchone()[0]
        if created:
            conn.executemany(
                """
                INSERT INTO commit_file
                  (commit_id, path, old_path, status, additions, deletions, is_binary)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (commit_id, f.path, f.old_path, f.status, f.additions, f.deletions, int(f.is_binary))
                    for f in info.files
                ],
            )
    return SaveResult(commit_id, created)


def commit_id_for(conn: sqlite3.Connection, repo_path: Path, sha: str) -> int | None:
    row = conn.execute(
        "SELECT c.id FROM commit_rec c JOIN repo r ON r.id = c.repo_id WHERE r.path = ? AND c.sha = ?",
        (str(repo_path), sha),
    ).fetchone()
    return row[0] if row else None


def load_commit(conn: sqlite3.Connection, repo_path: Path, sha: str) -> CommitInfo | None:
    row = conn.execute(
        """
        SELECT c.* FROM commit_rec c JOIN repo r ON r.id = c.repo_id
        WHERE r.path = ? AND c.sha = ?
        """,
        (str(repo_path), sha),
    ).fetchone()
    if row is None:
        return None
    files = tuple(
        ChangedFile(
            path=f["path"],
            status=f["status"],
            old_path=f["old_path"],
            additions=f["additions"],
            deletions=f["deletions"],
            is_binary=bool(f["is_binary"]),
        )
        for f in conn.execute("SELECT * FROM commit_file WHERE commit_id = ? ORDER BY id", (row["id"],))
    )
    return CommitInfo(
        repo_path=repo_path,
        sha=row["sha"],
        parents=tuple(row["parents"].split()),
        diff_base=row["diff_base"],
        author_name=row["author_name"],
        authored_at=row["authored_at"],
        committed_at=row["committed_at"],
        message=row["message"],
        diff=row["diff"],
        files=files,
    )
