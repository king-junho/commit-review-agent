"""cra CLI 진입점. 인자 처리와 출력만 담당하고 로직은 각 모듈에 둔다."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

import typer

from cra import commits, db, doctor, feedback, jobs, tasks, tracking
from cra.config import load_env_file, load_settings
from cra.feedback import FeedbackError, FeedbackView
from cra.git_collect import CommitInfo, GitError, collect_commit, resolve_commit, resolve_repo
from cra.retro.builder import build_retro
from cra.retro.render_md import render_markdown
from cra.review import store as review_store
from cra.review.claude_code import ClaudeCodeProvider, review_json_schema
from cra.review.models import FixCheckResponse
from cra.review.prompt import task_context_text
from cra.review.provider import AuthRequiredError, FixtureProvider, ProviderError
from cra.review.quota import QuotaGate
from cra.tasks import TaskError
from cra.tracking import TrackingError

app = typer.Typer(help="커밋 AI 리뷰·개선 추적·Notion 회고 도구", no_args_is_help=True)
task_app = typer.Typer(help="작업(목적·기대 동작) 관리", no_args_is_help=True)
fb_app = typer.Typer(help="AI 피드백 조회·결정·판단", no_args_is_help=True)
app.add_typer(task_app, name="task")
app.add_typer(fb_app, name="feedback")

RepoOpt = typer.Option(Path("."), "--repo", "-r", help="대상 Git 저장소 경로")
CommitOpt = typer.Option("HEAD", "--commit", "-c", help="커밋 리비전 (SHA, HEAD~1, 브랜치 등)")


@app.callback()
def _main() -> None:
    load_env_file()


def _fail(msg: str, code: int = 2) -> None:
    typer.echo(f"오류: {msg}", err=True)
    raise typer.Exit(code)


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    conn = db.connect(load_settings().db_path)
    try:
        yield conn
    except (TaskError, FeedbackError, GitError, TrackingError) as e:
        _fail(str(e))
    finally:
        conn.close()


def _collect_and_link(
    conn: sqlite3.Connection, repo: Path, rev: str, info: CommitInfo | None = None
) -> tuple[int, CommitInfo, bool]:
    info = info or collect_commit(repo, rev)
    saved = commits.save_commit(conn, info)
    link = tasks.auto_link_commit(conn, saved.commit_id, newly_collected=saved.created)
    if link.warning:
        typer.echo(f"경고: {link.warning}", err=True)
    fixed, warnings = tracking.auto_link_fixes(conn, saved.commit_id)
    for w in warnings:
        typer.echo(f"경고: {w}", err=True)
    if fixed:
        typer.echo("후속수정 " + ", ".join(f"F-{i}" for i in fixed) + "에 이 커밋을 연결했습니다 (트레일러)")
    return saved.commit_id, info, saved.created


def _after_input(conn: sqlite3.Connection, task_id: int | None) -> None:
    """개발자 입력(결정·판단·검증·해결·메모) 뒤: 로컬 회고를 갱신하고, Notion이 설정돼 있으면 반영을 예약한다.

    Notion 반영은 큐에 넣고 백그라운드 worker가 처리한다(AI 호출 없음). 실패해도 입력은 이미 저장되어 있다.
    """
    if task_id is None:
        return
    from cra import hook as hk
    from cra.worker import notion_configured, write_local_retro

    settings = load_settings()
    try:
        write_local_retro(conn, settings.home, task_id)
    except OSError as e:
        typer.echo(f"경고: 로컬 회고를 쓰지 못했습니다: {e}", err=True)
    if not notion_configured(settings):
        return
    job_id = jobs.enqueue_notion(conn, task_id)
    pid = hk.spawn_worker(settings.home)
    typer.echo(
        f"         Notion 반영 예약 (job {job_id}"
        + (", 백그라운드 처리 중)" if pid else ", cra worker run --once로 처리)")
    )


# ---------------------------------------------------------------- 환경·수집


@app.command("doctor")
def doctor_cmd() -> None:
    """실행 환경을 점검한다. 토큰 값은 출력하지 않는다(토큰 유효성·페이지 권한은 cra notion check)."""
    checks = doctor.run_checks(load_settings())
    mark = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}
    for c in checks:
        typer.echo(f"[{mark[c.level]}] {c.name}: {c.detail}")
    if any(c.level == "fail" for c in checks):
        raise typer.Exit(1)


def _print_commit(info: CommitInfo, *, show_diff: bool) -> None:
    typer.echo(f"저장소   {info.repo_path}")
    typer.echo(f"커밋     {info.sha}")
    if info.is_merge:
        typer.echo(f"         merge 커밋: 첫 번째 부모 {info.parents[0][:12]} 대비 변경")
    elif not info.parents:
        typer.echo("         루트 커밋: 빈 트리 대비 변경")
    typer.echo(f"작성자   {info.author_name}  ({info.authored_at})")
    typer.echo("메시지")
    for line in info.message.splitlines() or [""]:
        typer.echo(f"  {line}")
    typer.echo(f"변경 파일 {len(info.files)}개")
    for f in info.files:
        stat = "binary" if f.is_binary else f"+{f.additions} -{f.deletions}"
        name = f"{f.old_path} -> {f.path}" if f.old_path else f.path
        typer.echo(f"  {f.status}  {name}  ({stat})")
    if show_diff:
        typer.echo("diff")
        typer.echo(info.diff)
    else:
        typer.echo(f"diff     {len(info.diff.splitlines())}줄 (--diff로 출력)")


def _print_link(conn: sqlite3.Connection, commit_id: int) -> None:
    row = conn.execute("SELECT task_id, task_source FROM commit_rec WHERE id = ?", (commit_id,)).fetchone()
    if row["task_id"] is None:
        typer.echo(
            "작업     연결 없음 (트레일러 없음, 활성 작업 시작 후 커밋 아님 — cra task link로 수동 연결)"
        )
    else:
        source = {"trailer": "트레일러", "active": "활성 작업", "manual": "수동 연결"}[row["task_source"]]
        typer.echo(f"작업     {tasks.TASK_PREFIX}{row['task_id']} ({source})")


@app.command()
def collect(
    repo: Path = RepoOpt,
    commit: str = CommitOpt,
    show_diff: bool = typer.Option(False, "--diff", help="diff 전체 출력"),
    as_json: bool = typer.Option(False, "--json", help="JSON으로 출력"),
) -> None:
    """커밋의 메시지·변경 파일·diff를 수집해 로컬 DB에 저장하고 작업에 연결한다."""
    try:
        info = collect_commit(repo, commit)
    except GitError as e:
        _fail(str(e))
    with _db() as conn:
        commit_id, info, created = _collect_and_link(conn, repo, commit, info)
        if as_json:
            data = asdict(info)
            data["repo_path"] = str(info.repo_path)
            data["stored"] = {"commit_id": commit_id, "created": created}
            typer.echo(json.dumps(data, ensure_ascii=False, indent=2))
            return
        _print_commit(info, show_diff=show_diff)
        _print_link(conn, commit_id)
        state = "새로 저장" if created else "이미 저장됨 (변경 없음)"
        typer.echo(f"저장     {state}  commit_id={commit_id}  db={load_settings().db_path}")


@app.command("show-commit")
def show_commit(
    repo: Path = RepoOpt, commit: str = CommitOpt, show_diff: bool = typer.Option(False, "--diff")
) -> None:
    """로컬 DB에 저장된 커밋을 조회한다 (git을 다시 읽지 않음)."""
    try:
        repo_path = resolve_repo(repo)
        sha = resolve_commit(repo_path, commit)
    except GitError as e:
        _fail(str(e))
    with _db() as conn:
        info = commits.load_commit(conn, repo_path, sha)
        if info is None:
            _fail(f"저장된 커밋이 없습니다: {sha[:12]} (먼저 cra collect 실행)", code=1)
        _print_commit(info, show_diff=show_diff)
        _print_link(conn, commits.commit_id_for(conn, repo_path, sha))


# ---------------------------------------------------------------- 작업


@task_app.command("add")
def task_add(
    title: str = typer.Argument(..., help="작업 제목"),
    goal: str = typer.Option(..., "--goal", "-g", help="작업 목적"),
    expected: str = typer.Option(..., "--expected", "-e", help="기대 동작"),
    start: bool = typer.Option(False, "--start", help="등록 후 --repo 저장소의 활성 작업으로 지정"),
    repo: Path = RepoOpt,
) -> None:
    """작업을 등록한다."""
    with _db() as conn:
        task = tasks.add_task(conn, title, goal, expected)
        typer.echo(f"등록     {task.key}  {task.title}")
        if start:
            repo_path = resolve_repo(repo)
            tasks.start_task(conn, repo_path, task.id)
            typer.echo(f"활성     {repo_path} 의 새 커밋은 {task.key}에 연결됩니다 (트레일러가 우선)")


@task_app.command("list")
def task_list() -> None:
    with _db() as conn:
        for t in tasks.list_tasks(conn):
            n = conn.execute("SELECT COUNT(*) FROM commit_rec WHERE task_id = ?", (t.id,)).fetchone()[0]
            typer.echo(f"{t.key:<8} [{t.status}] {t.title}  (커밋 {n})")


@task_app.command("show")
def task_show(key: str) -> None:
    with _db() as conn:
        t = tasks.get_task(conn, tasks.parse_task_key(key))
        typer.echo(f"{t.key}  {t.title}  [{t.status}]")
        typer.echo(f"목적     {t.goal}")
        typer.echo(f"기대동작 {t.expected}")
        rows = conn.execute(
            "SELECT c.sha, c.message, c.task_source FROM commit_rec c WHERE c.task_id = ? ORDER BY c.committed_at",
            (t.id,),
        ).fetchall()
        typer.echo(f"커밋     {len(rows)}개")
        for r in rows:
            subject = r["message"].splitlines()[0] if r["message"] else ""
            typer.echo(f"  {r['sha'][:12]}  {subject}  ({r['task_source']})")


@task_app.command("start")
def task_start(key: str, repo: Path = RepoOpt) -> None:
    """저장소의 활성 작업을 지정한다."""
    with _db() as conn:
        repo_path = resolve_repo(repo)
        t = tasks.start_task(conn, repo_path, tasks.parse_task_key(key))
        typer.echo(f"활성     {repo_path} → {t.key} {t.title}")


@task_app.command("stop")
def task_stop(repo: Path = RepoOpt) -> None:
    with _db() as conn:
        repo_path = resolve_repo(repo)
        typer.echo("활성 작업 해제" if tasks.stop_task(conn, repo_path) else "활성 작업이 없습니다")


@task_app.command("link")
def task_link(key: str, repo: Path = RepoOpt, commit: str = CommitOpt) -> None:
    """커밋을 작업에 수동으로 연결한다 (기존 연결을 덮어씀)."""
    with _db() as conn:
        commit_id, _info, _ = _collect_and_link(conn, repo, commit)
        t = tasks.link_commit(conn, commit_id, tasks.parse_task_key(key))
        typer.echo(f"연결     {commit_id=} → {t.key}")


# ---------------------------------------------------------------- 리뷰


def _task_context(conn: sqlite3.Connection, commit_id: int) -> str | None:
    row = conn.execute("SELECT task_id FROM commit_rec WHERE id = ?", (commit_id,)).fetchone()
    if row["task_id"] is None:
        return None
    t = tasks.get_task(conn, row["task_id"])
    return task_context_text(t.title, t.goal, t.expected)


def _local(dt) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z") if dt else "알 수 없음"


@app.command()
def review(
    repo: Path = RepoOpt,
    commit: str = CommitOpt,
    fixture: Path | None = typer.Option(
        None, "--fixture", exists=True, dir_okay=False, help="실제 AI 대신 예제 응답 JSON 사용"
    ),
    force: bool = typer.Option(False, "--force", help="이미 리뷰한 커밋도 다시 분석 (이전 결과는 보존)"),
    wait: bool = typer.Option(False, "--wait", help="한도 초과 시 회복될 때까지 기다렸다가 자동 재시도"),
) -> None:
    """커밋을 리뷰하고 피드백과 근거 검사 결과를 저장한다.

    기본은 로컬 Claude Code(Pro 구독)로 분석한다. 종료 코드: 0 성공·건너뜀, 1 응답 거부·실패,
    3 한도 대기 중(--wait 없이), 4 재로그인 필요.
    """
    settings = load_settings()
    with _db() as conn:
        commit_id, info, _ = _collect_and_link(conn, repo, commit)
        if fixture is not None:
            provider, gate = FixtureProvider(fixture), None
        else:
            provider = ClaudeCodeProvider(settings.model, settings.home / "claude_workdir")
            gate = QuotaGate(conn)
        ctx = _task_context(conn, commit_id)
        while True:
            try:
                outcome = review_store.run_review(
                    conn, provider, commit_id, info, task_context=ctx, force=force, gate=gate
                )
            except AuthRequiredError as e:
                typer.echo(f"재로그인 필요: {e}", err=True)
                raise typer.Exit(4) from e
            except ProviderError as e:
                typer.echo(f"실패     {e}", err=True)
                raise typer.Exit(1) from e
            if outcome.status != "quota_wait":
                break
            typer.echo(
                f"한도대기 구독 한도 초과 상태입니다. 회복 예정: {_local(outcome.wait_until)}", err=True
            )
            if outcome.error:
                typer.echo(f"         메시지: {outcome.error}", err=True)
            if not wait:
                typer.echo("         --wait를 주면 회복될 때까지 기다렸다가 재시도합니다.", err=True)
                raise typer.Exit(3)
            sleep_until(outcome.wait_until)

        if outcome.status == "skipped":
            typer.echo(f"건너뜀   이미 리뷰한 커밋입니다 (run={outcome.run_id}). 다시 하려면 --force")
            return
        if outcome.status == "invalid_response":
            typer.echo(
                f"거부     응답 검증 실패 (run={outcome.run_id}, 원문 보관): {outcome.error}", err=True
            )
            raise typer.Exit(1)
        model = conn.execute(
            "SELECT provider, model FROM review_run WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        typer.echo(
            f"리뷰     run={outcome.run_id}  provider={model['provider']} model={model['model'] or '-'}"
            f"  호출 {outcome.batches}회  피드백 {len(outcome.finding_ids)}개"
        )
        summary = conn.execute("SELECT summary FROM review_run WHERE id = ?", (outcome.run_id,)).fetchone()[0]
        for line in (summary or "").splitlines():
            typer.echo(f"요약     {line}")
        for fid in outcome.finding_ids:
            _print_feedback_line(feedback.get_feedback(conn, fid))


def sleep_until(until, *, step: float = 60.0, clock=None, sleeper=None) -> None:
    """맥북 잠자기에도 정확하도록 짧게 자며 벽시계 시각을 다시 확인한다."""
    import time
    from datetime import UTC, datetime

    clock = clock or (lambda: datetime.now(UTC))
    sleeper = sleeper or time.sleep
    target = until or clock()
    while (remaining := (target - clock()).total_seconds()) > 0:
        sleeper(min(step, remaining))


quota_app = typer.Typer(help="구독 한도 대기 상태", no_args_is_help=True)
app.add_typer(quota_app, name="quota")


@quota_app.command("status")
def quota_status() -> None:
    with _db() as conn:
        st = QuotaGate(conn).status()
        if st.blocked_until is None:
            typer.echo("정상     한도 차단 없음")
            return
        src = {"message": "응답의 리셋 시각", "backoff": "추정(백오프)"}.get(st.reset_source, st.reset_source)
        typer.echo(f"차단     회복 예정 {_local(st.blocked_until)} ({src}), 연속 {st.consecutive_limits}회")
        if st.probe_until:
            typer.echo(f"시험호출 진행 중 (점유 기한 {_local(st.probe_until)})")
        if st.last_message:
            typer.echo(f"메시지   {st.last_message}")


@quota_app.command("clear")
def quota_clear() -> None:
    """한도 대기 상태를 수동으로 해제한다 (회복을 직접 확인했을 때)."""
    with _db() as conn:
        QuotaGate(conn).record_success()
        n = jobs.wake(conn, "quota")
        typer.echo(
            "해제     한도 대기 상태를 지웠습니다" + (f" (대기 작업 {n}개를 바로 처리 가능)" if n else "")
        )


# ---------------------------------------------------------------- 피드백

_EVIDENCE_LABEL = {
    "verified": "근거 확인",
    "location_mismatch": "근거 위치 다름",
    "not_found": "근거 없음",
    "file_missing": "파일 없음",
}
_DECISION_LABEL = {"adopted": "채택", "deferred": "보류", "rejected": "기각", None: "미결정"}


def _print_feedback_line(v: FeedbackView) -> None:
    ev = _EVIDENCE_LABEL[v.evidence_status]
    if v.evidence_status == "location_mismatch":
        ev += f"(실제 {v.evidence_found_start}-{v.evidence_found_end})"
    diff_mark = "변경줄" if v.evidence_in_diff else "주변코드"
    old = " [이전 리뷰]" if v.superseded else ""
    typer.echo(
        f"  {v.key:<6} {v.severity:<6} {v.file_path}:{v.line_start}-{v.line_end}  "
        f"{ev}/{diff_mark}  의미:{v.semantic_review}  결정:{_DECISION_LABEL[v.decision]}{old}"
    )
    typer.echo(f"         {v.problem}")


@fb_app.command("list")
def fb_list(
    task: str | None = typer.Option(None, "--task", "-t", help="작업 키 (예: CRA-1)"),
    include_old: bool = typer.Option(False, "--all", help="--force로 대체된 이전 리뷰도 표시"),
) -> None:
    with _db() as conn:
        task_id = tasks.parse_task_key(task) if task else None
        items = feedback.list_feedback(conn, task_id=task_id, include_superseded=include_old)
        if not items:
            typer.echo("피드백이 없습니다")
        for v in items:
            _print_feedback_line(v)


@fb_app.command("show")
def fb_show(key: str) -> None:
    with _db() as conn:
        fid = feedback.parse_feedback_key(key)
        v = feedback.get_feedback(conn, fid)
        typer.echo(f"{v.key}  [{v.severity}/{v.category}]  커밋 {v.commit_sha[:12]}")
        typer.echo(f"위치     {v.file_path}:{v.line_start}-{v.line_end}")
        found = (
            f" (실제 {v.evidence_found_start}-{v.evidence_found_end})"
            if v.evidence_found_start is not None
            else ""
        )
        typer.echo(
            f"근거검사 {_EVIDENCE_LABEL[v.evidence_status]}{found}, "
            f"{'이 커밋의 변경 줄' if v.evidence_in_diff else '변경 줄 밖'}"
        )
        typer.echo("근거")
        for line in v.evidence.splitlines():
            typer.echo(f"  | {line}")
        typer.echo(f"문제     {v.problem}")
        typer.echo(f"이유     {v.reason}")
        typer.echo(f"개선안   {v.suggestion}")
        typer.echo(f"확인방법 {v.verification}")
        typer.echo(
            f"의미판단 {v.semantic_review}"
            + (f" — {v.semantic_note}" if v.semantic_note else "")
            + "  (개발자 판단, 근거 검사와 별개)"
        )
        history = feedback.decision_history(conn, fid)
        if not history:
            typer.echo("결정     미결정")
        for h in history:
            reason = h["reason"] or "(이유 미기록 — feedback reason으로 보충)"
            typer.echo(f"결정     {h['decided_at']} {_DECISION_LABEL[h['decision']]}: {reason}")


@fb_app.command("decide")
def fb_decide(
    key: str,
    action: str = typer.Argument(..., help="adopt | defer | reject"),
    reason: str | None = typer.Option(None, "--reason", "-m", help="판단 이유 (나중에 보충 가능)"),
) -> None:
    """피드백을 채택·보류·기각한다. 결정은 이력으로 남는다."""
    with _db() as conn:
        v = feedback.decide(conn, feedback.parse_feedback_key(key), action, reason)
        typer.echo(
            f"{v.key} → {_DECISION_LABEL[v.decision]}" + ("" if v.decision_reason else "  (이유 미기록)")
        )
        _after_input(conn, v.task_id)


@fb_app.command("reason")
def fb_reason(
    key: str,
    text: str,
    replace: bool = typer.Option(False, "--replace", help="덧붙이지 않고 교체"),
) -> None:
    """현재 결정의 이유를 보충한다."""
    with _db() as conn:
        v = feedback.add_reason(conn, feedback.parse_feedback_key(key), text, replace=replace)
        typer.echo(f"{v.key} 이유: {v.decision_reason}")
        _after_input(conn, v.task_id)


@fb_app.command("judge")
def fb_judge(
    key: str,
    verdict: str = typer.Argument(..., help="valid | partial | invalid | unreviewed"),
    note: str | None = typer.Option(None, "--note", "-m"),
) -> None:
    """제안의 의미상 정확성을 개발자가 판단해 기록한다."""
    with _db() as conn:
        v = feedback.judge(conn, feedback.parse_feedback_key(key), verdict, note)
        typer.echo(f"{v.key} 의미판단: {v.semantic_review}")
        _after_input(conn, v.task_id)


# ---------------------------------------------------------------- 후속 수정·검증·해결

fix_app = typer.Typer(help="피드백과 후속(수정) 커밋 연결, AI 수정 확인", no_args_is_help=True)
verify_app = typer.Typer(help="테스트·검증 결과 기록 (직접 실행 / 개발자 입력 구분)", no_args_is_help=True)
retro_app = typer.Typer(help="회고 생성", no_args_is_help=True)
app.add_typer(fix_app, name="fix")
app.add_typer(verify_app, name="verify")
app.add_typer(retro_app, name="retro")


@fix_app.command("link")
def fix_link(key: str, repo: Path = RepoOpt, commit: str = CommitOpt) -> None:
    """피드백에 후속 커밋을 수동으로 연결한다. (커밋 메시지 트레일러 `Addresses: F-1`로도 자동 연결됨)"""
    with _db() as conn:
        commit_id, info, _ = _collect_and_link(conn, repo, commit)
        fid = feedback.parse_feedback_key(key)
        created = tracking.link_fix(conn, fid, commit_id)
        typer.echo(f"{'연결' if created else '이미 연결됨'}     F-{fid} ← {info.sha[:12]} {info.subject}")
        if created:
            _after_input(conn, tracking.task_for_finding(conn, fid))


@fix_app.command("check")
def fix_check(
    key: str,
    repo: Path = RepoOpt,
    commit: str = CommitOpt,
    wait: bool = typer.Option(False, "--wait", help="한도 초과 시 회복까지 기다렸다가 재시도"),
) -> None:
    """후속 커밋이 피드백을 다루는지 AI 의견을 받아 기록한다 (구독 한도 사용). 해결 확인을 대신하지 않는다."""
    settings = load_settings()
    with _db() as conn:
        commit_id, info, _ = _collect_and_link(conn, repo, commit)
        fid = feedback.parse_feedback_key(key)
        provider = ClaudeCodeProvider(
            settings.model, settings.home / "claude_workdir", json_schema=review_json_schema(FixCheckResponse)
        )
        gate = QuotaGate(conn)
        while True:
            try:
                out = tracking.run_fix_check(conn, provider, fid, commit_id, info.repo_path, gate=gate)
            except AuthRequiredError as e:
                typer.echo(f"재로그인 필요: {e}", err=True)
                raise typer.Exit(4) from e
            except ProviderError as e:
                typer.echo(f"실패     {e}", err=True)
                raise typer.Exit(1) from e
            if out.status != "quota_wait":
                break
            typer.echo(f"한도대기 회복 예정: {_local(out.wait_until)}", err=True)
            if not wait:
                raise typer.Exit(3)
            sleep_until(out.wait_until)
        if out.status == "invalid_response":
            typer.echo(f"거부     AI 응답 검증 실패: {out.error}", err=True)
            raise typer.Exit(1)
        typer.echo(
            f"[AI 의견] F-{fid} ← {info.sha[:12]}: {out.verdict}  (해결 확인은 cra resolve로 직접 기록)"
        )
        _after_input(conn, tracking.task_for_finding(conn, fid))


@verify_app.command("run", context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def verify_run(
    ctx: typer.Context,
    task: str | None = typer.Option(None, "--task", "-t"),
    fb: str | None = typer.Option(None, "--feedback", "-f", help="특정 피드백의 확인용이면 지정"),
    repo: Path = RepoOpt,
    timeout: float = typer.Option(1800, "--timeout", help="초"),
) -> None:
    """`--` 뒤의 명령을 저장소에서 직접 실행하고 종료 코드와 출력 일부를 기록한다.

    예: cra verify run --task CRA-1 -- uv run pytest -q
    """
    argv = [a for a in ctx.args if a != "--"]
    with _db() as conn:
        fid = feedback.parse_feedback_key(fb) if fb else None
        task_id = (
            tasks.parse_task_key(task) if task else (tracking.task_for_finding(conn, fid) if fid else None)
        )
        if task_id is None and fid is None:
            _fail("--task 또는 --feedback을 지정하세요.")
        if task_id is not None:
            tasks.get_task(conn, task_id)
        repo_path = resolve_repo(repo)
        typer.echo(f"실행     {' '.join(argv)}  (cwd={repo_path})")
        r = tracking.execute_command(repo_path, argv, timeout=timeout)
        rid = tracking.record_executed(conn, r, task_id=task_id, finding_id=fid)
        tail = r.output_tail.strip().splitlines()[-15:]
        for line in tail:
            typer.echo(f"  | {line}")
        result = "중단" if r.exit_code is None else ("통과" if r.passed else "실패")
        dirty = " (커밋 안 된 변경 있음)" if r.dirty else ""
        typer.echo(
            f"기록     test_run={rid} [직접 실행] {result} exit={r.exit_code} "
            f"HEAD={r.head_sha[:12] if r.head_sha else '-'}{dirty} {r.duration_s}s"
        )
        if r.note:
            typer.echo(f"         {r.note}")
        _after_input(conn, task_id)
        if not r.passed:
            raise typer.Exit(1)


@verify_app.command("add")
def verify_add(
    command: str = typer.Option(..., "--command", "-c", help="어떻게 확인했는지 (명령 또는 수동 절차)"),
    result: str = typer.Option(..., "--result", "-r", help="pass | fail"),
    task: str | None = typer.Option(None, "--task", "-t"),
    fb: str | None = typer.Option(None, "--feedback", "-f"),
    note: str | None = typer.Option(None, "--note", "-m"),
) -> None:
    """개발자가 직접 확인한 결과를 [개발자 입력]으로 기록한다."""
    if result not in ("pass", "fail"):
        _fail("--result는 pass 또는 fail입니다.")
    with _db() as conn:
        fid = feedback.parse_feedback_key(fb) if fb else None
        task_id = (
            tasks.parse_task_key(task) if task else (tracking.task_for_finding(conn, fid) if fid else None)
        )
        if task_id is None and fid is None:
            _fail("--task 또는 --feedback을 지정하세요.")
        rid = tracking.record_reported(
            conn, task_id=task_id, finding_id=fid, command=command, passed=result == "pass", note=note
        )
        typer.echo(
            f"기록     test_run={rid} [개발자 입력] {'통과' if result == 'pass' else '실패'}: {command}"
        )
        _after_input(conn, task_id)


@app.command("resolve")
def resolve_cmd(
    key: str,
    status: str = typer.Argument(..., help="resolved | unresolved | wont_fix"),
    note: str | None = typer.Option(None, "--note", "-m"),
) -> None:
    """피드백의 해결 여부를 개발자가 확인해 기록한다."""
    with _db() as conn:
        fid = feedback.parse_feedback_key(key)
        tracking.resolve(conn, fid, status, note)
        typer.echo(f"F-{fid} 해결 확인: {status}")
        _after_input(conn, tracking.task_for_finding(conn, fid))


@task_app.command("note")
def task_note(
    key: str,
    kind: str = typer.Argument(..., help="remaining(남은 문제) | next(다음 행동) | note"),
    text: str = typer.Argument(...),
) -> None:
    """회고에 들어갈 남은 문제·다음 행동·메모를 기록한다."""
    if kind not in tracking.NOTE_KINDS:
        _fail("종류는 remaining, next, note 중 하나입니다.")
    with _db() as conn:
        t = tasks.get_task(conn, tasks.parse_task_key(key))
        tracking.add_note(conn, t.id, tracking.NOTE_KINDS[kind], text)
        typer.echo(f"{t.key} 메모 추가 ({kind})")
        _after_input(conn, t.id)


@retro_app.command("build")
def retro_build(
    key: str,
    out: Path | None = typer.Option(None, "--out", help="저장 경로 (기본: CRA_HOME/retros/CRA-n.md)"),
    show: bool = typer.Option(False, "--print", help="내용을 출력"),
) -> None:
    """로컬 기록으로 회고 Markdown을 만든다. AI를 호출하지 않는다."""
    from datetime import datetime

    settings = load_settings()
    with _db() as conn:
        retro = build_retro(conn, tasks.parse_task_key(key))
        text = render_markdown(retro, generated_at=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"))
        path = out or settings.home / "retros" / f"{retro.task.key}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if show:
            typer.echo(text)
        typer.echo(f"회고     {path}  (content={retro.content_key()[:12]})")


# ---------------------------------------------------------------- Notion

notion_app = typer.Typer(help="Notion 회고 저장·갱신·재시도 (AI 호출 없음)", no_args_is_help=True)
app.add_typer(notion_app, name="notion")


def _notion_client():
    from cra.config import notion_token
    from cra.notion.client import NotionClient

    settings = load_settings()
    if not settings.notion_parent_page_id:
        _fail("NOTION_PARENT_PAGE_ID가 없거나 형식이 틀렸습니다 (32자리 ID 또는 페이지 URL).")
    token = notion_token()
    if not token:
        _fail("NOTION_TOKEN이 설정되지 않았습니다. .env 또는 환경변수에 넣으세요.")
    return NotionClient(token), settings.notion_parent_page_id


def _notion_exit(e: Exception) -> None:
    from cra.notion.client import NotionAccessError, NotionAuthError, NotionUncertainError

    typer.echo(f"Notion 실패: {e}", err=True)
    if isinstance(e, NotionUncertainError):
        typer.echo(
            "         처리 여부를 알 수 없어 중단했습니다. 같은 명령을 다시 실행하면 기존 페이지를 먼저 찾습니다.",
            err=True,
        )
    typer.echo(
        "         로컬 회고와 분석 결과는 그대로 남아 있습니다. AI를 다시 부르지 않고 재시도할 수 있습니다.",
        err=True,
    )
    raise typer.Exit(4 if isinstance(e, (NotionAuthError, NotionAccessError)) else 1)


@notion_app.command("check")
def notion_check() -> None:
    """토큰과 부모 페이지 접근 권한을 실제 API로 확인한다 (읽기만 함)."""
    from cra.notion.client import NotionError

    client, parent = _notion_client()
    try:
        page = client.retrieve_page(parent)
        n = sum(1 for _ in client.list_children(parent))
    except NotionError as e:
        _notion_exit(e)
    finally:
        client.close()
    title = "".join(
        t.get("plain_text", "") for t in (page.get("properties", {}).get("title", {}) or {}).get("title", [])
    )
    typer.echo(
        f"정상     부모 페이지 접근 가능: {title or parent}  (하위 블록 {n}개, Notion-Version 2026-03-11)"
    )


@notion_app.command("sync")
def notion_sync(
    key: str | None = typer.Argument(None, help="작업 키. 생략하고 --all을 주면 변경·실패한 작업 전체"),
    all_: bool = typer.Option(False, "--all", help="동기화가 필요한 모든 작업"),
    force: bool = typer.Option(False, "--force", help="내용이 같아도 자동 생성 영역을 다시 씀"),
    recreate: bool = typer.Option(False, "--recreate", help="연결된 페이지가 삭제됐으면 새로 만듦"),
) -> None:
    """회고를 로컬에 저장한 뒤 Notion에 반영한다. 실패해도 로컬 기록은 유지되고, 다시 실행하면 재시도한다."""
    from cra.notion.client import NotionError
    from cra.notion.sync import sync_task, tasks_needing_sync

    if not key and not all_:
        _fail("작업 키를 주거나 --all을 쓰세요.")
    settings = load_settings()
    client, parent = _notion_client()
    failed = 0
    try:
        with _db() as conn:
            ids = tasks_needing_sync(conn) if all_ and not key else [tasks.parse_task_key(key)]
            if not ids:
                typer.echo("동기화할 작업이 없습니다")
            for task_id in ids:
                t = tasks.get_task(conn, task_id)
                try:
                    r = sync_task(conn, client, task_id, parent, force=force, recreate=recreate)
                except NotionError as e:
                    failed += 1
                    if len(ids) == 1:
                        _notion_exit(e)
                    typer.echo(f"실패     {t.key}: {e}", err=True)
                    continue
                from cra.worker import write_local_retro

                write_local_retro(conn, settings.home, task_id, r.markdown)
                label = {"created": "생성", "updated": "갱신", "unchanged": "변경 없음"}[r.status]
                typer.echo(f"{label:<6}   {t.key}  {r.page_url or r.page_id}  (요청 {r.requests}회)")
    finally:
        client.close()
    if failed:
        raise typer.Exit(1)


@notion_app.command("status")
def notion_status() -> None:
    """작업별 Notion 동기화 상태 (로컬 기록만 읽음)."""
    from cra.notion.sync import get_state
    from cra.retro.builder import build_retro as _build

    with _db() as conn:
        for t in tasks.list_tasks(conn):
            st = get_state(conn, t.id)
            if st is None:
                typer.echo(f"{t.key:<8} 미동기화")
                continue
            changed = st["state"] == "synced" and st["content_key"] != _build(conn, t.id).content_key()
            state = "synced(로컬 변경 있음)" if changed else st["state"]
            typer.echo(
                f"{t.key:<8} {state:<20} {st['page_url'] or '-'}  마지막 {st['last_synced_at'] or '-'}"
            )
            if st["last_error"]:
                typer.echo(f"         오류: {st['last_error']}")


# ---------------------------------------------------------------- 자동화 (훅·큐·worker)

hook_app = typer.Typer(help="post-commit 훅 설치·제거", no_args_is_help=True)
queue_app = typer.Typer(help="분석 작업 큐 조회·재시도", no_args_is_help=True)
worker_app = typer.Typer(help="큐 작업 처리 (리뷰 → 로컬 회고 → Notion)", no_args_is_help=True)
app.add_typer(hook_app, name="hook")
app.add_typer(queue_app, name="queue")
app.add_typer(worker_app, name="worker")


@app.command()
def enqueue(
    repo: Path = RepoOpt,
    commit: str = CommitOpt,
    hook: bool = typer.Option(False, "--hook", help="훅 모드: 어떤 오류도 exit 0, 결과는 로그에만 기록"),
    spawn: bool = typer.Option(True, "--spawn/--no-spawn", help="--hook일 때 worker를 백그라운드로 실행"),
) -> None:
    """커밋 리뷰 작업을 큐에 넣는다. AI는 부르지 않는다 (같은 커밋은 한 번만 들어감)."""
    from datetime import datetime

    from cra import hook as hk

    settings = load_settings()
    try:
        repo_path = resolve_repo(repo)
        sha = resolve_commit(repo_path, commit)
        conn = db.connect(settings.db_path)
        try:
            job_id, created = jobs.enqueue_review(conn, repo_path, sha)
        finally:
            conn.close()
        msg = f"{'등록' if created else '이미 있음'} job {job_id} {repo_path.name}@{sha[:12]}"
        pid = hk.spawn_worker(settings.home) if hook and spawn and created else None
    except Exception as e:
        if not hook:
            if isinstance(e, GitError):
                _fail(str(e))
            raise
        msg, pid = f"실패 {type(e).__name__}: {e}", None
    if hook:
        from cra.config import redact

        line = f"{datetime.now().astimezone():%Y-%m-%d %H:%M:%S} {msg}" + (
            f" worker pid={pid}" if pid else ""
        )
        try:
            with open(hk.log_path(settings.home, "hook"), "a", encoding="utf-8") as f:
                f.write(redact(line) + "\n")
        except OSError:
            pass
        return
    typer.echo(msg)


@hook_app.command("install")
def hook_install(
    repo: Path = RepoOpt,
    spawn: bool = typer.Option(
        True, "--spawn/--no-spawn", help="커밋 뒤 worker를 백그라운드로 실행 (끄면 큐에 넣기만 함)"
    ),
) -> None:
    """대상 저장소에 post-commit 훅을 설치한다. 다른 도구의 훅은 덮어쓰지 않는다."""
    from cra import hook as hk

    settings = load_settings()
    try:
        repo_path = resolve_repo(repo)
        env = hk.current_env(settings.home)
        path, updated = hk.install(repo_path, env, spawn=spawn)
    except (GitError, hk.HookError) as e:
        _fail(str(e))
    typer.echo(f"{'갱신' if updated else '설치'}     {path}")
    typer.echo(f"         Python {env.python}")
    typer.echo(
        f"         CRA_HOME {env.home}  .env {env.env_file}{'' if env.env_file.is_file() else ' (없음)'}"
    )
    if env.claude_dir is None:
        typer.echo("경고: claude 실행 파일을 PATH에서 찾지 못했습니다. worker 리뷰가 실패합니다.", err=True)
    if hk.is_shared_hooks_dir(repo_path):
        typer.echo(
            "경고: core.hooksPath가 저장소 밖을 가리킵니다. 같은 경로를 쓰는 모든 저장소에 적용됩니다.",
            err=True,
        )
    typer.echo(
        "         커밋하면 큐에 등록"
        + (" 후 worker가 백그라운드로 리뷰합니다." if spawn else "만 합니다 (cra worker run).")
    )
    typer.echo(f"         로그: {settings.home / 'logs'}")


@hook_app.command("uninstall")
def hook_uninstall(repo: Path = RepoOpt) -> None:
    """cra가 설치한 post-commit 훅만 지운다."""
    from cra import hook as hk

    try:
        path = hk.uninstall(resolve_repo(repo))
    except GitError as e:
        _fail(str(e))
    typer.echo(f"제거     {path}" if path else "cra 훅이 없습니다 (다른 도구의 훅은 건드리지 않음)")


@hook_app.command("status")
def hook_status(repo: Path = RepoOpt) -> None:
    from cra import hook as hk

    try:
        state, path = hk.hook_state(resolve_repo(repo))
    except GitError as e:
        _fail(str(e))
    typer.echo({"none": "없음    ", "cra": "설치됨  ", "other": "다른 훅 "}[state] + f" {path}")


def _make_worker(conn: sqlite3.Connection, fixture: Path | None, log):
    from cra.worker import Worker, notion_configured

    settings = load_settings()
    if fixture is not None:
        provider_factory = lambda: FixtureProvider(fixture)
    else:
        provider_factory = lambda: ClaudeCodeProvider(settings.model, settings.home / "claude_workdir")

    def notion_factory():
        from cra.config import notion_token
        from cra.notion.client import NotionClient

        return NotionClient(notion_token() or ""), settings.notion_parent_page_id

    return Worker(
        conn,
        settings,
        provider_factory=provider_factory,
        notion_factory=notion_factory if notion_configured(settings) else None,
        log=log,
    )


@worker_app.command("run")
def worker_run(
    once: bool = typer.Option(False, "--once", help="꺼낼 작업이 없으면 끝냄 (훅·launchd용)"),
    poll: float = typer.Option(30.0, "--poll", help="상주 모드에서 큐 확인 간격(초)"),
    max_jobs: int | None = typer.Option(None, "--max-jobs", help="이번 실행에서 처리할 최대 작업 수"),
    fixture: Path | None = typer.Option(
        None, "--fixture", exists=True, dir_okay=False, help="실제 AI 대신 예제 응답 JSON 사용 (시험용)"
    ),
) -> None:
    """큐를 비울 때까지 작업을 처리한다. 다른 worker가 처리 중이면 바로 끝낸다(--once).

    종료 코드: 0 정상(한도 대기 포함), 4 재로그인 필요.
    """
    import time
    from datetime import datetime

    from cra.worker import drain

    settings = load_settings()

    def log(msg: str) -> None:
        stamp = f"{datetime.now().astimezone():%m-%d %H:%M:%S}"
        for i, line in enumerate(msg.splitlines() or [""]):
            typer.echo(f"{stamp if i == 0 else ' ' * len(stamp)} {line}")

    last_auth = None
    with _db() as conn:
        worker = _make_worker(conn, fixture, log)
        while True:
            report = drain(settings.home, worker, max_jobs=max_jobs)
            if report is None:
                if once:
                    log("다른 worker가 처리 중이라 끝냅니다")
                    return
            else:
                if report.processed or once:
                    c = jobs.counts(conn)
                    log(
                        f"처리 {report.processed}건 (완료 {report.done}, 미룸 {report.deferred}, 실패 {report.failed})"
                        f" · 큐 대기 {c.get('queued', 0)}, 실패 {c.get('failed', 0)}"
                    )
                if report.quota_until:
                    log(f"한도 대기 중: {_local(report.quota_until)} 이후 다시 처리합니다")
                if report.auth_required and report.auth_required != last_auth:
                    log("재로그인 필요: 리뷰 작업은 큐에 남아 있습니다. 로그인 뒤 자동으로 이어집니다.")
                last_auth = report.auth_required
                if once:
                    if report.auth_required:
                        raise typer.Exit(4)
                    return
            try:
                time.sleep(max(1.0, poll))
            except KeyboardInterrupt:
                return


@worker_app.command("plist")
def worker_plist(
    interval: int = typer.Option(600, "--interval", help="실행 간격(초)"),
) -> None:
    """launchd LaunchAgent 설정을 출력한다. 한도 대기 작업을 회복 뒤 자동으로 처리하게 한다."""
    from cra import hook as hk

    settings = load_settings()
    env = hk.current_env(settings.home)
    typer.echo(hk.launchd_plist(env, interval=interval).decode(), nl=False)


_JOB_STATE = {"queued": "대기", "running": "실행중", "done": "완료", "failed": "실패"}
_WAIT = {"quota": "한도", "auth": "재로그인", "retry": "재시도"}


@queue_app.command("list")
def queue_list(all_: bool = typer.Option(False, "--all", help="완료된 작업도 표시")) -> None:
    with _db() as conn:
        rows = jobs.list_jobs(conn, include_done=all_)
        if not rows:
            typer.echo("작업 없음")
        for j in rows:
            state = _JOB_STATE[j.state]
            if j.state == "queued" and j.wait_reason:
                when = f" {_local(j.not_before)}까지" if j.not_before else ""
                state += f"({_WAIT[j.wait_reason]}{when})"
            typer.echo(f"{j.id:>4} {j.kind:<6} {j.target:<28} {state}  시도 {j.attempts}")
            if j.result and j.state == "done":
                typer.echo(f"       결과: {j.result}")
            if j.last_error and j.state != "done":
                typer.echo(f"       오류: {j.last_error.splitlines()[0]}")


@queue_app.command("retry")
def queue_retry(
    job_id: int | None = typer.Argument(None, help="작업 번호. 생략하면 실패한 작업 전체"),
) -> None:
    """실패한 작업을 다시 큐에 넣는다 (재로그인, 토큰·권한 수정 뒤)."""
    with _db() as conn:
        n = jobs.retry_failed(conn, job_id)
    typer.echo(f"재등록   {n}개")


if __name__ == "__main__":
    app()
