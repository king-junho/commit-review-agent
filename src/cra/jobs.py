"""작업 큐 (SQLite `job` 테이블). 훅은 넣기만 하고, worker가 원자적으로 꺼내 처리한다.

- 같은 저장소·커밋의 리뷰 작업은 `dedupe_key`로 한 번만 들어간다. 끝난 작업을 다시 넣어도 무시한다.
- Notion 작업은 작업(task)마다 하나다. 내용이 바뀌어 다시 요청하면 큐로 되돌리고, 실행 중이면 끝난 뒤 한 번 더 돈다.
- 꺼내기는 UPDATE ... RETURNING 한 문장이라 두 worker가 같은 작업을 동시에 잡지 않는다.
  lease가 만료된 running 작업(worker가 죽은 경우)은 다른 worker가 다시 꺼낸다.
- 상태를 바꿀 때는 lease 주인인지 확인한다. lease를 잃은 worker의 결과는 반영하지 않는다.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = {"review": 3, "notion": 5}
MAX_CLAIMS = 20
RETRY_MINUTES = (5, 15, 60)


def fmt(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    repo_path: str | None
    sha: str | None
    task_id: int | None
    state: str
    not_before: datetime | None
    wait_reason: str | None
    attempts: int
    claims: int
    lease_owner: str | None
    last_error: str | None
    result: str | None
    updated_at: str

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> Job:
        return cls(
            r["id"],
            r["kind"],
            r["repo_path"],
            r["sha"],
            r["task_id"],
            r["state"],
            _parse(r["not_before"]),
            r["wait_reason"],
            r["attempts"],
            r["claims"],
            r["lease_owner"],
            r["last_error"],
            r["result"],
            r["updated_at"],
        )

    @property
    def target(self) -> str:
        if self.kind == "review":
            return f"{Path(self.repo_path or '').name}@{(self.sha or '')[:12]}"
        return f"CRA-{self.task_id}"


def _now() -> datetime:
    return datetime.now(UTC)


def enqueue_review(conn: sqlite3.Connection, repo_path: Path, sha: str) -> tuple[int, bool]:
    """(job_id, 새로 넣었는지). 이미 있으면(끝났어도) 그대로 둔다."""
    key = f"review:{repo_path}:{sha}"
    with conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO job(kind, dedupe_key, repo_path, sha, state) "
            "VALUES ('review', ?, ?, ?, 'queued')",
            (key, str(repo_path), sha),
        )
        job_id = conn.execute("SELECT id FROM job WHERE dedupe_key = ?", (key,)).fetchone()[0]
    return job_id, cur.rowcount == 1


def enqueue_notion(conn: sqlite3.Connection, task_id: int, now: datetime | None = None) -> int:
    """회고가 바뀌었을 때 호출한다. 대기 중이면 재시도 간격을 유지하고, 실행 중이면 끝난 뒤 한 번 더 돈다."""
    ts = fmt(now or _now())
    with conn:
        conn.execute(
            """
            INSERT INTO job(kind, dedupe_key, task_id, state, updated_at)
            VALUES ('notion', ?, ?, 'queued', ?)
            ON CONFLICT(dedupe_key) DO UPDATE SET
                rerun      = CASE WHEN job.state = 'running' THEN 1 ELSE 0 END,
                attempts   = CASE WHEN job.state IN ('done', 'failed') THEN 0 ELSE job.attempts END,
                not_before = CASE WHEN job.state IN ('done', 'failed') THEN NULL ELSE job.not_before END,
                wait_reason = CASE WHEN job.state IN ('done', 'failed') THEN NULL ELSE job.wait_reason END,
                state      = CASE WHEN job.state = 'running' THEN 'running' ELSE 'queued' END,
                updated_at = excluded.updated_at
            """,
            (f"notion:{task_id}", task_id, ts),
        )
        return conn.execute("SELECT id FROM job WHERE dedupe_key = ?", (f"notion:{task_id}",)).fetchone()[0]


def claim(
    conn: sqlite3.Connection,
    owner: str,
    kinds: tuple[str, ...],
    *,
    now: datetime | None = None,
    lease: timedelta = LEASE,
) -> Job | None:
    """꺼낼 수 있는 가장 오래된 작업 하나를 점유한다."""
    if not kinds:
        return None
    now = now or _now()
    ts = fmt(now)
    marks = ",".join("?" * len(kinds))
    with conn:
        row = conn.execute(
            f"""
            UPDATE job SET state = 'running', lease_owner = ?, lease_until = ?, claims = claims + 1,
                           updated_at = ?
            WHERE id = (
                SELECT id FROM job
                WHERE kind IN ({marks}) AND (
                    (state = 'queued' AND (not_before IS NULL OR not_before <= ?))
                    OR (state = 'running' AND lease_until <= ?))
                ORDER BY id LIMIT 1)
            RETURNING *
            """,
            (owner, fmt(now + lease), ts, *kinds, ts, ts),
        ).fetchone()
    return Job.from_row(row) if row else None


def renew(
    conn: sqlite3.Connection,
    job_id: int,
    owner: str,
    *,
    now: datetime | None = None,
    lease: timedelta = LEASE,
) -> bool:
    now = now or _now()
    with conn:
        cur = conn.execute(
            "UPDATE job SET lease_until = ? WHERE id = ? AND lease_owner = ? AND state = 'running'",
            (fmt(now + lease), job_id, owner),
        )
    return cur.rowcount == 1


def _finish(conn: sqlite3.Connection, job: Job, owner: str, now: datetime, **fields) -> bool:
    fields.update(lease_owner=None, lease_until=None, updated_at=fmt(now))
    sets = ", ".join(f"{k} = ?" for k in fields)
    with conn:
        cur = conn.execute(
            f"UPDATE job SET {sets} WHERE id = ? AND lease_owner = ? AND state = 'running'",
            (*fields.values(), job.id, owner),
        )
        if cur.rowcount == 1 and fields.get("state") in ("done", "failed"):
            # 실행 중에 다시 요청된(rerun=1) Notion 작업은 끝난 뒤 최신 내용으로 한 번 더 돈다.
            # 실패로 끝났어도 그 뒤에 내용이 바뀌었으므로 enqueue_notion과 같이 큐로 되돌린다(이전 오류는 남김).
            conn.execute(
                "UPDATE job SET state = 'queued', rerun = 0, attempts = 0, not_before = NULL, "
                "wait_reason = NULL WHERE id = ? AND rerun = 1",
                (job.id,),
            )
    return cur.rowcount == 1


def complete(conn, job: Job, owner: str, result: str, *, now: datetime | None = None) -> bool:
    return _finish(
        conn,
        job,
        owner,
        now or _now(),
        state="done",
        result=result,
        last_error=None,
        not_before=None,
        wait_reason=None,
    )


def defer(
    conn,
    job: Job,
    owner: str,
    *,
    until: datetime | None,
    reason: str,
    error: str | None,
    count_attempt: bool,
    now: datetime | None = None,
) -> bool:
    """다시 큐로 돌린다. 한도·로그인 대기는 실패 횟수에 넣지 않는다."""
    return _finish(
        conn,
        job,
        owner,
        now or _now(),
        state="queued",
        not_before=fmt(until) if until else None,
        wait_reason=reason,
        last_error=error[:1000] if error else None,
        attempts=job.attempts + (1 if count_attempt else 0),
        rerun=0,  # 큐로 돌아가면 다음 실행에서 최신 내용을 읽으므로 따로 한 번 더 돌 필요 없음
    )


def fail(conn, job: Job, owner: str, error: str, *, now: datetime | None = None) -> bool:
    return _finish(conn, job, owner, now or _now(), state="failed", last_error=error[:1000], not_before=None)


def retry_or_fail(conn, job: Job, owner: str, error: str, *, now: datetime | None = None) -> str:
    """일시 오류: 간격을 두고 재시도, 한도를 넘으면 failed. 반환: 'retry' 또는 'failed'."""
    now = now or _now()
    attempts = job.attempts + 1
    if attempts >= MAX_ATTEMPTS[job.kind]:
        fail(conn, job, owner, f"{attempts}회 실패: {error}", now=now)
        return "failed"
    wait = timedelta(minutes=RETRY_MINUTES[min(attempts, len(RETRY_MINUTES)) - 1])
    defer(conn, job, owner, until=now + wait, reason="retry", error=error, count_attempt=True, now=now)
    return "retry"


def retry_failed(conn: sqlite3.Connection, job_id: int | None = None) -> int:
    """failed 작업을 다시 큐에 넣는다 (예: 재로그인·토큰 수정 뒤)."""
    sql = (
        "UPDATE job SET state = 'queued', attempts = 0, claims = 0, not_before = NULL, wait_reason = NULL "
        "WHERE state = 'failed'"
    )
    with conn:
        if job_id is None:
            return conn.execute(sql).rowcount
        return conn.execute(sql + " AND id = ?", (job_id,)).rowcount


def wake(conn: sqlite3.Connection, reason: str) -> int:
    """대기 중인 작업을 바로 꺼낼 수 있게 한다 (예: cra quota clear, 재로그인 뒤)."""
    with conn:
        return conn.execute(
            "UPDATE job SET not_before = NULL WHERE state = 'queued' AND wait_reason = ?", (reason,)
        ).rowcount


def list_jobs(conn: sqlite3.Connection, *, include_done: bool = False, limit: int = 50) -> list[Job]:
    where = "" if include_done else "WHERE state != 'done'"
    rows = conn.execute(f"SELECT * FROM job {where} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [Job.from_row(r) for r in rows]


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {r[0]: r[1] for r in conn.execute("SELECT state, COUNT(*) FROM job GROUP BY state")}


def has_ready(conn: sqlite3.Connection, kinds: tuple[str, ...], *, now: datetime | None = None) -> bool:
    if not kinds:
        return False
    ts = fmt(now or _now())
    marks = ",".join("?" * len(kinds))
    row = conn.execute(
        f"""SELECT 1 FROM job WHERE kind IN ({marks}) AND (
              (state = 'queued' AND (not_before IS NULL OR not_before <= ?))
              OR (state = 'running' AND lease_until <= ?)) LIMIT 1""",
        (*kinds, ts, ts),
    ).fetchone()
    return row is not None
