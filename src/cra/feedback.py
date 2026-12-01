"""피드백 조회, 개발자 결정(채택·보류·기각)과 이유 보충, 의미상 정확성 판단."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

FEEDBACK_PREFIX = "F-"
DECISIONS = {"adopt": "adopted", "defer": "deferred", "reject": "rejected"}
SEMANTIC = ("valid", "partial", "invalid", "unreviewed")


class FeedbackError(Exception):
    pass


def parse_feedback_key(value: str) -> int:
    m = re.fullmatch(r"(?:F-)?(\d+)", value.strip(), re.IGNORECASE)
    if not m:
        raise FeedbackError(f"피드백 키 형식이 아닙니다: {value} (예: F-3)")
    return int(m.group(1))


@dataclass(frozen=True)
class FeedbackView:
    id: int
    commit_sha: str
    task_id: int | None
    file_path: str
    line_start: int
    line_end: int
    evidence: str
    problem: str
    reason: str
    suggestion: str
    verification: str
    severity: str
    category: str
    evidence_status: str
    evidence_found_start: int | None
    evidence_found_end: int | None
    evidence_in_diff: bool
    semantic_review: str
    semantic_note: str | None
    decision: str | None
    decision_reason: str | None
    superseded: bool

    @property
    def key(self) -> str:
        return f"{FEEDBACK_PREFIX}{self.id}"


_SELECT = """
SELECT f.*, c.sha AS commit_sha, c.task_id AS task_id, r.superseded AS superseded,
       d.decision AS decision, d.reason AS decision_reason
FROM finding f
JOIN commit_rec c ON c.id = f.commit_id
JOIN review_run r ON r.id = f.run_id
LEFT JOIN decision d ON d.id = (SELECT MAX(id) FROM decision WHERE finding_id = f.id)
"""


def _view(row: sqlite3.Row) -> FeedbackView:
    return FeedbackView(
        id=row["id"],
        commit_sha=row["commit_sha"],
        task_id=row["task_id"],
        file_path=row["file_path"],
        line_start=row["line_start"],
        line_end=row["line_end"],
        evidence=row["evidence"],
        problem=row["problem"],
        reason=row["reason"],
        suggestion=row["suggestion"],
        verification=row["verification"],
        severity=row["severity"],
        category=row["category"],
        evidence_status=row["evidence_status"],
        evidence_found_start=row["evidence_found_start"],
        evidence_found_end=row["evidence_found_end"],
        evidence_in_diff=bool(row["evidence_in_diff"]),
        semantic_review=row["semantic_review"],
        semantic_note=row["semantic_note"],
        decision=row["decision"],
        decision_reason=row["decision_reason"],
        superseded=bool(row["superseded"]),
    )


def get_feedback(conn: sqlite3.Connection, finding_id: int) -> FeedbackView:
    row = conn.execute(_SELECT + " WHERE f.id = ?", (finding_id,)).fetchone()
    if row is None:
        raise FeedbackError(f"피드백이 없습니다: {FEEDBACK_PREFIX}{finding_id}")
    return _view(row)


def list_feedback(
    conn: sqlite3.Connection,
    *,
    task_id: int | None = None,
    commit_id: int | None = None,
    include_superseded: bool = False,
) -> list[FeedbackView]:
    where, params = [], []
    if task_id is not None:
        where.append("c.task_id = ?")
        params.append(task_id)
    if commit_id is not None:
        where.append("f.commit_id = ?")
        params.append(commit_id)
    if not include_superseded:
        where.append("r.superseded = 0")
    sql = _SELECT + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY f.id"
    return [_view(r) for r in conn.execute(sql, params)]


def decide(conn: sqlite3.Connection, finding_id: int, action: str, reason: str | None) -> FeedbackView:
    """결정을 이력으로 추가한다. 이유는 비워 두고 나중에 `add_reason`으로 보충할 수 있다."""
    if action not in DECISIONS:
        raise FeedbackError(f"결정은 {', '.join(DECISIONS)} 중 하나여야 합니다.")
    get_feedback(conn, finding_id)
    with conn:
        conn.execute(
            "INSERT INTO decision(finding_id, decision, reason) VALUES (?, ?, ?)",
            (finding_id, DECISIONS[action], (reason or "").strip() or None),
        )
    return get_feedback(conn, finding_id)


def add_reason(
    conn: sqlite3.Connection, finding_id: int, reason: str, *, replace: bool = False
) -> FeedbackView:
    """현재 결정의 이유를 보충한다. 기본은 기존 이유 뒤에 덧붙인다."""
    reason = reason.strip()
    if not reason:
        raise FeedbackError("이유를 입력하세요.")
    row = conn.execute(
        "SELECT id, reason FROM decision WHERE finding_id = ? ORDER BY id DESC LIMIT 1", (finding_id,)
    ).fetchone()
    if row is None:
        raise FeedbackError(
            f"{FEEDBACK_PREFIX}{finding_id}에 결정이 없습니다. 먼저 decide로 채택·보류를 정하세요."
        )
    new = reason if replace or not row["reason"] else f"{row['reason']}\n{reason}"
    with conn:
        conn.execute(
            "UPDATE decision SET reason = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id = ?",
            (new, row["id"]),
        )
    return get_feedback(conn, finding_id)


def judge(conn: sqlite3.Connection, finding_id: int, verdict: str, note: str | None) -> FeedbackView:
    """개발자가 판단한 제안의 의미상 정확성. 근거 존재 검사와 별개다."""
    if verdict not in SEMANTIC:
        raise FeedbackError(f"판단은 {', '.join(SEMANTIC)} 중 하나여야 합니다.")
    get_feedback(conn, finding_id)
    with conn:
        conn.execute(
            "UPDATE finding SET semantic_review = ?, semantic_note = ? WHERE id = ?",
            (verdict, (note or "").strip() or None, finding_id),
        )
    return get_feedback(conn, finding_id)


def decision_history(conn: sqlite3.Connection, finding_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT decision, reason, decided_at, updated_at FROM decision WHERE finding_id = ? ORDER BY id",
            (finding_id,),
        )
    )
