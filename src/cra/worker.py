"""큐 작업 처리기. 훅이 넣은 리뷰 작업과 그 뒤의 회고·Notion 작업을 처리한다.

작업별 처리
- review: 커밋 수집·작업 연결 → 리뷰(한도 게이트 경유) → 로컬 회고 갱신 → (Notion 설정 시) notion 작업 등록
  - 이미 성공한 리뷰가 있으면 AI를 부르지 않고 끝낸다(`run_review`의 skipped).
  - 한도 초과: 회복 예정 시각까지 미룬다. 실패로 세지 않고, 그동안 다른 리뷰 작업도 꺼내지 않는다.
  - 로그인 필요: 큐에 그대로 두고 재로그인 안내를 남긴다. 이번 실행에서는 리뷰 작업을 더 꺼내지 않는다.
  - 응답 거부·일시 오류: 5 → 15분 간격으로 재시도, 3회 실패하면 failed.
  - 저장소·커밋을 찾을 수 없음: 바로 failed.
- notion: AI 없이 `sync_task`. 요청 제한·일시 오류·응답 유실은 재시도, 인증·권한·휴지통은 failed.

동시 실행: 작업 점유는 DB의 원자적 UPDATE가 보장한다. 처리 중에는 별도 스레드가 lease를 연장한다.
"""

from __future__ import annotations

import os
import socket
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cra import commits, db, jobs, tasks, tracking
from cra.config import Settings, redact
from cra.git_collect import GitError, collect_commit
from cra.jobs import Job
from cra.retro.builder import build_retro
from cra.retro.render_md import render_markdown
from cra.review import store as review_store
from cra.review.prompt import task_context_text
from cra.review.provider import AuthRequiredError, ProviderError, ReviewProvider
from cra.review.quota import QuotaGate

QUOTA_FALLBACK = timedelta(minutes=15)  # 대기 시각을 알 수 없을 때


@dataclass
class RunReport:
    done: int = 0
    deferred: int = 0
    failed: int = 0
    auth_required: str | None = None  # 재로그인 안내 (있으면 리뷰를 멈춘 상태)
    quota_until: datetime | None = None
    lines: list[str] = field(default_factory=list)

    @property
    def processed(self) -> int:
        return self.done + self.deferred + self.failed


def write_local_retro(
    conn: sqlite3.Connection, home: Path, task_id: int, markdown: str | None = None
) -> Path:
    retro = build_retro(conn, task_id)
    text = markdown or render_markdown(
        retro, generated_at=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    )
    path = home / "retros" / f"{retro.task.key}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def notion_configured(settings: Settings) -> bool:
    return bool(settings.has_notion_token and settings.notion_parent_page_id)


class Worker:
    def __init__(
        self,
        conn: sqlite3.Connection,
        settings: Settings,
        *,
        provider_factory: Callable[[], ReviewProvider],
        notion_factory: Callable[[], tuple[object, str]] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        log: Callable[[str], None] = print,
        owner: str | None = None,
        heartbeat: float | None = 120.0,  # 초. None이면 lease 연장 스레드를 쓰지 않음(테스트)
    ):
        self.conn = conn
        self.settings = settings
        self.provider_factory = provider_factory
        self.notion_factory = notion_factory
        self.now = now
        self._log = log
        self.owner = owner or f"{socket.gethostname()}:{os.getpid()}"
        self.heartbeat = heartbeat

    def log(self, msg: str) -> None:
        self._log(redact(msg))

    # ------------------------------------------------------------ 루프

    def kinds(self, report: RunReport) -> tuple[str, ...]:
        out = []
        st = QuotaGate(self.conn, now=self.now).status()
        blocked = st.blocked_until is not None and st.blocked_until > self.now()
        if blocked:
            report.quota_until = st.blocked_until
        if not blocked and report.auth_required is None:
            out.append("review")
        out.append("notion")
        return tuple(out)

    def run(self, max_jobs: int | None = None) -> RunReport:
        """꺼낼 수 있는 작업이 없을 때까지 처리한다."""
        report = RunReport()
        while max_jobs is None or report.processed < max_jobs:
            job = jobs.claim(self.conn, self.owner, self.kinds(report), now=self.now())
            if job is None:
                break
            outcome = self.process(job, report)
            if outcome == "done":
                report.done += 1
            elif outcome == "failed":
                report.failed += 1
            else:
                report.deferred += 1
        return report

    def process(self, job: Job, report: RunReport) -> str:
        if job.claims > jobs.MAX_CLAIMS:
            jobs.fail(
                self.conn, job, self.owner, "처리 중 worker가 반복해서 중단되어 멈췄습니다", now=self.now()
            )
            self.log(f"실패     job {job.id} {job.target}: 반복 중단")
            return "failed"
        with self._lease_keeper(job):
            try:
                if job.kind == "review":
                    return self._review(job, report)
                return self._notion(job)
            except Exception as e:  # noqa: BLE001 - 예상하지 못한 오류도 다음 작업 처리를 막지 않는다
                msg = f"{type(e).__name__}: {e}"
                state = jobs.retry_or_fail(self.conn, job, self.owner, redact(msg), now=self.now())
                self.log(f"오류     job {job.id} {job.target}: {msg} → {state}")
                return "failed" if state == "failed" else "deferred"

    @contextmanager
    def _lease_keeper(self, job: Job) -> Iterator[None]:
        """처리하는 동안 별도 연결로 lease를 주기적으로 연장한다 (리뷰는 수십 분 걸릴 수 있음)."""
        if not self.heartbeat:
            yield
            return
        stop = threading.Event()

        def loop() -> None:
            conn = db.connect(self.settings.db_path)
            try:
                while not stop.wait(self.heartbeat):
                    jobs.renew(conn, job.id, self.owner)
            finally:
                conn.close()

        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=5)

    # ------------------------------------------------------------ review

    def _review(self, job: Job, report: RunReport) -> str:
        conn, now = self.conn, self.now()
        try:
            info = collect_commit(Path(job.repo_path), job.sha)
        except GitError as e:
            jobs.fail(conn, job, self.owner, f"커밋을 읽을 수 없습니다: {e}", now=now)
            self.log(f"실패     job {job.id} {job.target}: {e}")
            return "failed"
        saved = commits.save_commit(conn, info)
        link = tasks.auto_link_commit(conn, saved.commit_id, newly_collected=saved.created)
        if link.warning:
            self.log(f"경고     {job.target}: {link.warning}")
        fixed, warnings = tracking.auto_link_fixes(conn, saved.commit_id)
        for w in warnings:
            self.log(f"경고     {job.target}: {w}")
        if fixed:
            self.log(f"연결     {job.target} → 후속수정 " + ", ".join(f"F-{i}" for i in fixed))

        task_id = conn.execute("SELECT task_id FROM commit_rec WHERE id = ?", (saved.commit_id,)).fetchone()[
            0
        ]
        ctx = None
        if task_id is not None:
            t = tasks.get_task(conn, task_id)
            ctx = task_context_text(t.title, t.goal, t.expected)

        try:
            outcome = review_store.run_review(
                conn,
                self.provider_factory(),
                saved.commit_id,
                info,
                task_context=ctx,
                gate=QuotaGate(conn, now=self.now),
            )
        except AuthRequiredError as e:
            msg = redact(str(e))
            jobs.defer(
                conn, job, self.owner, until=None, reason="auth", error=msg, count_attempt=False, now=now
            )
            report.auth_required = msg
            self.log(
                f"로그인   job {job.id} {job.target}: 재로그인이 필요해 리뷰를 멈춥니다. 작업은 큐에 남습니다.\n{msg}"
            )
            return "deferred"
        except ProviderError as e:
            state = jobs.retry_or_fail(conn, job, self.owner, redact(str(e)), now=now)
            self.log(f"실패     job {job.id} {job.target}: {e} → {state}")
            return "failed" if state == "failed" else "deferred"
        except sqlite3.IntegrityError:
            # 다른 프로세스(수동 cra review 등)가 같은 커밋 리뷰를 먼저 저장함
            if review_store.active_run_id(conn, saved.commit_id) is None:
                raise
            outcome = review_store.ReviewOutcome(review_store.active_run_id(conn, saved.commit_id), "skipped")

        if outcome.status == "quota_wait":
            until = outcome.wait_until or (now + QUOTA_FALLBACK)
            jobs.defer(
                conn,
                job,
                self.owner,
                until=until,
                reason="quota",
                error=outcome.error,
                count_attempt=False,
                now=now,
            )
            report.quota_until = until
            self.log(f"한도대기 job {job.id} {job.target}: {until.astimezone():%m-%d %H:%M}까지 미룹니다")
            return "deferred"
        if outcome.status == "invalid_response":
            state = jobs.retry_or_fail(conn, job, self.owner, f"응답 검증 실패: {outcome.error}", now=now)
            self.log(f"거부     job {job.id} {job.target}: 응답 검증 실패 (run={outcome.run_id}) → {state}")
            return "failed" if state == "failed" else "deferred"

        result = (
            f"skipped run={outcome.run_id}"
            if outcome.status == "skipped"
            else f"succeeded run={outcome.run_id} findings={len(outcome.finding_ids)}"
        )
        if not jobs.complete(conn, job, self.owner, result, now=now):
            self.log(
                f"경고     job {job.id}: lease를 잃어 결과 상태를 반영하지 못했습니다 (리뷰 자체는 저장됨)"
            )
        self.log(f"완료     job {job.id} {job.target}: {result}")
        if task_id is not None:
            path = write_local_retro(conn, self.settings.home, task_id)
            self.log(f"회고     {path}")
            if notion_configured(self.settings) and self.notion_factory is not None:
                jobs.enqueue_notion(conn, task_id, now=now)
        return "done"

    # ------------------------------------------------------------ notion

    def _notion(self, job: Job) -> str:
        from cra.notion.client import (
            NotionAccessError,
            NotionAuthError,
            NotionError,
            NotionRequestError,
        )
        from cra.notion.sync import PageMissingError, sync_task

        conn, now = self.conn, self.now()
        if self.notion_factory is None or not notion_configured(self.settings):
            jobs.fail(conn, job, self.owner, "NOTION_TOKEN 또는 NOTION_PARENT_PAGE_ID가 없습니다", now=now)
            return "failed"
        client, parent = self.notion_factory()
        try:
            r = sync_task(conn, client, job.task_id, parent)
        except (NotionAuthError, NotionAccessError, NotionRequestError, PageMissingError) as e:
            jobs.fail(conn, job, self.owner, f"{type(e).__name__}: {e}", now=now)
            self.log(f"실패     job {job.id} {job.target} Notion: {e}")
            return "failed"
        except NotionError as e:  # 요청 제한, 일시 오류, 응답 유실 → 다음에 기존 생성물을 확인하고 재시도
            state = jobs.retry_or_fail(conn, job, self.owner, f"{type(e).__name__}: {e}", now=now)
            self.log(f"실패     job {job.id} {job.target} Notion: {e} → {state}")
            return "failed" if state == "failed" else "deferred"
        finally:
            close = getattr(client, "close", None)
            if close:
                close()
        write_local_retro(conn, self.settings.home, job.task_id, r.markdown)
        jobs.complete(conn, job, self.owner, f"{r.status} {r.page_url or r.page_id}", now=now)
        self.log(
            f"Notion   job {job.id} {job.target}: {r.status} {r.page_url or r.page_id} (요청 {r.requests}회)"
        )
        return "done"


def drain(home: Path, worker: Worker, *, max_jobs: int | None = None) -> RunReport | None:
    """잠금을 잡고 큐를 비운다. 다른 worker가 잠금을 갖고 있으면 None.

    잠금을 푼 뒤 꺼낼 작업이 남았는지 다시 확인한다. 훅이 작업을 넣고 띄운 worker가 잠금을 못 얻어 끝난 경우에도
    지금 worker가 그 작업을 이어서 처리해, 작업이 다음 트리거까지 방치되지 않게 한다.
    """
    from cra.hook import worker_lock

    total: RunReport | None = None
    while True:
        with worker_lock(home) as got:
            if not got:
                return total
            report = worker.run(
                max_jobs=None if max_jobs is None else max_jobs - (total.processed if total else 0)
            )
        if total is None:
            total = report
        else:
            total.done += report.done
            total.deferred += report.deferred
            total.failed += report.failed
            total.auth_required = report.auth_required or total.auth_required
            total.quota_until = report.quota_until or total.quota_until
        if max_jobs is not None and total.processed >= max_jobs:
            return total
        if not jobs.has_ready(worker.conn, worker.kinds(total), now=worker.now()):
            return total
