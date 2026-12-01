"""DB에 기록된 사실만 모아 회고 모델을 만든다. 추론·요약·수치 생성은 하지 않는다.

로컬 Markdown(4단계)과 Notion 블록(5단계)이 같은 모델을 렌더링한다.
`content_key()`는 생성 시각을 뺀 내용으로 만들어, 내용이 같으면 Notion 갱신을 건너뛸 수 있게 한다.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass, field

from cra.feedback import FeedbackView, decision_history, list_feedback
from cra.tasks import Task, get_task
from cra.tracking import FixCommit, current_resolution, fix_commits


@dataclass(frozen=True)
class RetroCommit:
    sha: str
    subject: str
    committed_at: str
    link_source: str | None
    files: tuple[tuple[str, str, int | None, int | None], ...]
    review_status: str  # reviewed, invalid_response, not_reviewed
    review_summary: str | None  # AI가 작성한 변경 요약
    fixes_for: tuple[str, ...]  # 이 커밋이 후속 수정으로 연결된 피드백 키


@dataclass(frozen=True)
class RetroDecision:
    decision: str
    reason: str | None
    decided_at: str


@dataclass(frozen=True)
class RetroCheck:
    commit_sha: str
    verdict: str
    explanation: str
    model: str | None
    created_at: str


@dataclass(frozen=True)
class RetroTest:
    id: int
    finding_key: str | None
    source: str  # executed, user_reported
    command: str
    exit_code: int | None
    passed: bool
    head_sha: str | None
    dirty: bool | None
    duration_s: float | None
    note: str | None
    output_tail: str | None
    created_at: str


@dataclass(frozen=True)
class RetroFinding:
    view: FeedbackView
    decisions: tuple[RetroDecision, ...]
    fixes: tuple[FixCommit, ...]
    ai_checks: tuple[RetroCheck, ...]
    tests: tuple[RetroTest, ...]
    resolution: str | None  # resolved, unresolved, wont_fix
    resolution_note: str | None

    @property
    def is_open(self) -> bool:
        """남은 문제로 볼지: 기각·해결·안 고침으로 닫히지 않은 것."""
        if self.resolution in ("resolved", "wont_fix"):
            return False
        current = self.decisions[-1].decision if self.decisions else None
        return current != "rejected" or self.resolution == "unresolved"


@dataclass(frozen=True)
class Retro:
    task: Task
    commits: tuple[RetroCommit, ...]
    findings: tuple[RetroFinding, ...]
    tests: tuple[RetroTest, ...]  # 작업 전체의 테스트 기록 (피드백별 기록 포함)
    remaining_notes: tuple[str, ...]
    next_actions: tuple[str, ...]
    other_notes: tuple[str, ...]
    stats: dict = field(default_factory=dict)  # DB에서 센 개수만

    def content_key(self) -> str:
        data = json.dumps(asdict(self), ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(data.encode()).hexdigest()


def _tests(conn: sqlite3.Connection, where: str, params: tuple) -> tuple[RetroTest, ...]:
    rows = conn.execute(f"SELECT * FROM test_run WHERE {where} ORDER BY id", params).fetchall()
    return tuple(
        RetroTest(
            id=r["id"],
            finding_key=f"F-{r['finding_id']}" if r["finding_id"] else None,
            source=r["source"],
            command=r["command"],
            exit_code=r["exit_code"],
            passed=bool(r["passed"]),
            head_sha=r["head_sha"],
            dirty=None if r["dirty"] is None else bool(r["dirty"]),
            duration_s=r["duration_s"],
            note=r["note"],
            output_tail=r["output_tail"],
            created_at=r["created_at"],
        )
        for r in rows
    )


def build_retro(conn: sqlite3.Connection, task_id: int) -> Retro:
    task = get_task(conn, task_id)

    fixes_by_commit: dict[str, list[str]] = {}
    for r in conn.execute(
        """
        SELECT c.sha, l.finding_id FROM fix_link l JOIN commit_rec c ON c.id = l.commit_id
        JOIN finding f ON f.id = l.finding_id JOIN commit_rec fc ON fc.id = f.commit_id
        WHERE fc.task_id = ? OR c.task_id = ? ORDER BY l.finding_id
        """,
        (task_id, task_id),
    ):
        fixes_by_commit.setdefault(r["sha"], []).append(f"F-{r['finding_id']}")

    commit_rows = conn.execute(
        """
        SELECT c.* FROM commit_rec c
        WHERE c.task_id = ? OR c.id IN (
            SELECT l.commit_id FROM fix_link l JOIN finding f ON f.id = l.finding_id
            JOIN commit_rec fc ON fc.id = f.commit_id WHERE fc.task_id = ?)
        ORDER BY c.committed_at, c.id
        """,
        (task_id, task_id),
    ).fetchall()
    commits = []
    for c in commit_rows:
        run = conn.execute(
            """
            SELECT status, summary FROM review_run WHERE commit_id = ?
            ORDER BY (status = 'succeeded' AND superseded = 0) DESC, id DESC LIMIT 1
            """,
            (c["id"],),
        ).fetchone()
        status = (
            "not_reviewed" if run is None else ("reviewed" if run["status"] == "succeeded" else run["status"])
        )
        files = tuple(
            (f["status"], f["path"], f["additions"], f["deletions"])
            for f in conn.execute("SELECT * FROM commit_file WHERE commit_id = ? ORDER BY id", (c["id"],))
        )
        commits.append(
            RetroCommit(
                sha=c["sha"],
                subject=c["message"].splitlines()[0] if c["message"] else "",
                committed_at=c["committed_at"],
                link_source=c["task_source"],
                files=files,
                review_status=status,
                review_summary=run["summary"] if run is not None and status == "reviewed" else None,
                fixes_for=tuple(fixes_by_commit.get(c["sha"], ())),
            )
        )

    findings = []
    for v in list_feedback(conn, task_id=task_id):
        decisions = tuple(
            RetroDecision(h["decision"], h["reason"], h["decided_at"]) for h in decision_history(conn, v.id)
        )
        checks = tuple(
            RetroCheck(r["sha"], r["verdict"], r["explanation"], r["model"], r["created_at"])
            for r in conn.execute(
                "SELECT a.*, c.sha FROM ai_fix_check a JOIN commit_rec c ON c.id = a.commit_id "
                "WHERE a.finding_id = ? ORDER BY a.id",
                (v.id,),
            )
        )
        res = current_resolution(conn, v.id)
        findings.append(
            RetroFinding(
                view=v,
                decisions=decisions,
                fixes=tuple(fix_commits(conn, v.id)),
                ai_checks=checks,
                tests=_tests(conn, "finding_id = ?", (v.id,)),
                resolution=res["status"] if res else None,
                resolution_note=res["note"] if res else None,
            )
        )

    finding_ids = tuple(f.view.id for f in findings)
    placeholders = ",".join("?" * len(finding_ids)) or "NULL"
    tests = _tests(conn, f"task_id = ? OR finding_id IN ({placeholders})", (task_id, *finding_ids))

    notes = conn.execute(
        "SELECT kind, text FROM task_note WHERE task_id = ? ORDER BY id", (task_id,)
    ).fetchall()

    def by(kind: str) -> tuple[str, ...]:
        return tuple(n["text"] for n in notes if n["kind"] == kind)

    stats = {
        "commits": len(commits),
        "findings": len(findings),
        "adopted": sum(1 for f in findings if f.decisions and f.decisions[-1].decision == "adopted"),
        "deferred": sum(1 for f in findings if f.decisions and f.decisions[-1].decision == "deferred"),
        "rejected": sum(1 for f in findings if f.decisions and f.decisions[-1].decision == "rejected"),
        "undecided": sum(1 for f in findings if not f.decisions),
        "resolved": sum(1 for f in findings if f.resolution == "resolved"),
        "tests_executed": sum(1 for t in tests if t.source == "executed"),
        "tests_reported": sum(1 for t in tests if t.source == "user_reported"),
    }
    return Retro(
        task, tuple(commits), tuple(findings), tests, by("remaining"), by("next_action"), by("note"), stats
    )
