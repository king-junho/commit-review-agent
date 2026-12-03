"""6단계: 큐, worker, post-commit 훅. 실제 claude·Notion은 호출하지 않는다."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cra import cli, db, jobs, tasks
from cra import hook as hk
from cra.config import Settings
from cra.notion.client import NotionClient
from cra.notion.sync import get_state
from cra.review.provider import AuthRequiredError, ProviderError, QuotaExceededError, RawReview
from cra.review.quota import RESET_MARGIN, QuotaGate
from cra.worker import Worker, drain
from tests.fake_notion import TOKEN, FakeNotion

T0 = datetime(2026, 11, 21, 3, 0, tzinfo=UTC)
PARENT = "0123456789abcdef0123456789abcdef"
REVIEW = json.dumps(
    {
        "summary": "요약",
        "findings": [
            {
                "file_path": "a.py",
                "line_start": 1,
                "line_end": 1,
                "evidence": "x = 1",
                "problem": "문제",
                "reason": "이유",
                "suggestion": "개선안",
                "verification": "확인",
                "severity": "low",
                "category": "readability",
            }
        ],
    }
)


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


class Provider:
    """호출마다 items의 다음 동작을 수행한다: 문자열이면 응답, 예외면 발생."""

    name = "stub"

    def __init__(self, *items):
        self.items = list(items)
        self.calls = 0

    def review(self, prompt):
        self.calls += 1
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, Exception):
            raise item
        return RawReview("stub", "m", item)


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


@pytest.fixture
def settings(home):
    return Settings(home=home, model="sonnet", notion_parent_page_id=None, has_notion_token=False)


@pytest.fixture
def conn(settings):
    c = db.connect(settings.db_path)
    yield c
    c.close()


def make_worker(conn, settings, provider, clock, notion=None, logs=None):
    return Worker(
        conn,
        settings,
        provider_factory=lambda: provider,
        notion_factory=notion,
        now=clock,
        log=(logs.append if logs is not None else lambda m: None),
        owner="w1",
        heartbeat=None,
    )


def commit(repo, name="a.py", text="x = 1\n", msg="feat: a"):
    repo.write(name, text)
    return repo.commit(msg)


def job_row(conn, job_id):
    return conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()


# ------------------------------------------------------------ 큐


def test_enqueue_same_commit_once_even_after_done(conn, repo):
    sha = commit(repo)
    path = repo.path.resolve()
    a, created_a = jobs.enqueue_review(conn, path, sha)
    b, created_b = jobs.enqueue_review(conn, path, sha)
    assert a == b and created_a and not created_b
    job = jobs.claim(conn, "w", ("review",), now=T0)
    jobs.complete(conn, job, "w", "ok", now=T0)
    _, again = jobs.enqueue_review(conn, path, sha)
    assert not again and job_row(conn, a)["state"] == "done"


def test_claim_is_exclusive_and_expired_lease_is_reclaimed(conn, settings, repo):
    jobs.enqueue_review(conn, repo.path.resolve(), commit(repo))
    other = db.connect(settings.db_path)  # 다른 worker 프로세스 역할
    first = jobs.claim(conn, "w1", ("review",), now=T0)
    assert first is not None
    assert jobs.claim(other, "w2", ("review",), now=T0 + timedelta(minutes=5)) is None
    # w1이 죽어 lease가 만료되면 w2가 회수한다
    stolen = jobs.claim(other, "w2", ("review",), now=T0 + jobs.LEASE + timedelta(seconds=1))
    assert stolen.id == first.id and stolen.claims == 2
    # lease를 잃은 w1의 결과는 반영되지 않는다
    assert not jobs.complete(conn, first, "w1", "late", now=T0 + timedelta(minutes=11))
    assert jobs.complete(other, stolen, "w2", "ok", now=T0 + timedelta(minutes=12))
    other.close()


def test_renew_extends_lease_only_for_owner(conn, repo):
    jobs.enqueue_review(conn, repo.path.resolve(), commit(repo))
    job = jobs.claim(conn, "w1", ("review",), now=T0)
    assert not jobs.renew(conn, job.id, "w2", now=T0)
    assert jobs.renew(conn, job.id, "w1", now=T0 + timedelta(minutes=9))
    assert jobs.claim(conn, "w2", ("review",), now=T0 + timedelta(minutes=11)) is None


def test_notion_enqueue_while_running_reruns_after(conn):
    t = tasks.add_task(conn, "t", "g", "e")
    jid = jobs.enqueue_notion(conn, t.id, now=T0)
    job = jobs.claim(conn, "w", ("notion",), now=T0)
    assert jobs.enqueue_notion(conn, t.id, now=T0) == jid  # 실행 중에 회고가 또 바뀜
    jobs.complete(conn, job, "w", "ok", now=T0)
    assert job_row(conn, jid)["state"] == "queued"
    job = jobs.claim(conn, "w", ("notion",), now=T0)
    jobs.complete(conn, job, "w", "ok", now=T0)
    assert job_row(conn, jid)["state"] == "done"


def test_notion_fail_while_rerun_requeues_with_latest_content(conn):
    t = tasks.add_task(conn, "t", "g", "e")
    jid = jobs.enqueue_notion(conn, t.id, now=T0)
    job = jobs.claim(conn, "w", ("notion",), now=T0)
    jobs.enqueue_notion(conn, t.id, now=T0)  # 처리 중에 회고가 바뀜 → rerun=1
    jobs.fail(conn, job, "w", "요청 오류 (본문이 너무 김)", now=T0)
    row = job_row(conn, jid)
    assert (row["state"], row["rerun"], row["attempts"]) == ("queued", 0, 0)  # 바뀐 내용으로 다시 시도
    assert "본문이 너무 김" in row["last_error"]  # 이전 오류는 남김

    job = jobs.claim(conn, "w", ("notion",), now=T0)
    jobs.fail(conn, job, "w", "같은 오류", now=T0)
    assert job_row(conn, jid)["state"] == "failed"  # 그 뒤 새 요청이 없으면 그대로 실패


def test_notion_defer_while_rerun_does_not_run_extra_time(conn):
    t = tasks.add_task(conn, "t", "g", "e")
    jid = jobs.enqueue_notion(conn, t.id, now=T0)
    job = jobs.claim(conn, "w", ("notion",), now=T0)
    jobs.enqueue_notion(conn, t.id, now=T0)  # rerun=1
    assert jobs.retry_or_fail(conn, job, "w", "rate limited", now=T0) == "retry"
    row = job_row(conn, jid)
    assert (row["state"], row["rerun"]) == ("queued", 0)  # 재시도 때 최신 내용을 읽으므로 예약 불필요

    job = jobs.claim(conn, "w", ("notion",), now=T0 + timedelta(minutes=6))
    jobs.complete(conn, job, "w", "ok", now=T0 + timedelta(minutes=6))
    assert job_row(conn, jid)["state"] == "done"  # 쓸데없이 한 번 더 돌지 않음


def test_review_fail_is_final(conn, repo):
    sha = commit(repo)
    jid, _ = jobs.enqueue_review(conn, repo.path.resolve(), sha)
    job = jobs.claim(conn, "w", ("review",), now=T0)
    jobs.fail(conn, job, "w", "커밋 없음", now=T0)
    assert job_row(conn, jid)["state"] == "failed"


# ------------------------------------------------------------ worker: 리뷰


def test_worker_reviews_links_task_and_writes_local_retro(conn, settings, repo):
    t = tasks.add_task(conn, "작업", "목적", "기대")
    sha = commit(repo, msg=f"feat: a\n\nTask: {t.key}")
    jid, _ = jobs.enqueue_review(conn, repo.path.resolve(), sha)
    p = Provider(REVIEW)
    report = make_worker(conn, settings, p, Clock()).run()
    assert (report.done, report.failed, p.calls) == (1, 0, 1)
    row = job_row(conn, jid)
    assert row["state"] == "done" and "findings=1" in row["result"]
    assert conn.execute("SELECT COUNT(*) FROM finding").fetchone()[0] == 1
    retro = settings.home / "retros" / f"{t.key}.md"
    assert retro.is_file() and "문제" in retro.read_text()
    # Notion 미설정이면 notion 작업을 만들지 않는다
    assert conn.execute("SELECT COUNT(*) FROM job WHERE kind = 'notion'").fetchone()[0] == 0


def test_already_reviewed_commit_does_not_call_ai(conn, settings, repo):
    sha = commit(repo)
    p = Provider(REVIEW)
    jobs.enqueue_review(conn, repo.path.resolve(), sha)
    make_worker(conn, settings, p, Clock()).run()
    # 수동으로 다시 넣어도(--force 없는 경로) AI 호출 없음
    conn.execute("UPDATE job SET state = 'queued'")
    conn.commit()
    make_worker(conn, settings, p, Clock()).run()
    assert p.calls == 1
    assert "skipped" in conn.execute("SELECT result FROM job").fetchone()[0]


def test_quota_defers_without_counting_and_blocks_other_reviews(conn, settings, repo):
    clock = Clock()
    reset = T0 + timedelta(hours=2)
    a = commit(repo, "a.py", "x = 1\n", "feat: a")
    b = commit(repo, "b.py", "y = 2\n", "feat: b")
    ja, _ = jobs.enqueue_review(conn, repo.path.resolve(), a)
    jb, _ = jobs.enqueue_review(conn, repo.path.resolve(), b)
    p = Provider(QuotaExceededError("usage limit reached", reset), REVIEW)
    w = make_worker(conn, settings, p, clock)
    report = w.run()
    assert p.calls == 1  # 두 번째 작업은 꺼내지 않음
    assert report.deferred == 1 and report.quota_until == reset + RESET_MARGIN
    ra, rb = job_row(conn, ja), job_row(conn, jb)
    assert (ra["state"], ra["wait_reason"], ra["attempts"]) == ("queued", "quota", 0)
    assert rb["state"] == "queued" and rb["claims"] == 0
    assert conn.execute("SELECT COUNT(*) FROM review_run").fetchone()[0] == 0

    clock.advance(hours=1)
    assert w.run().processed == 0 and p.calls == 1  # 아직 회복 전

    clock.advance(hours=1, minutes=2)
    report = w.run()
    assert report.done == 2 and p.calls == 3
    assert QuotaGate(conn, now=clock).status().blocked_until is None


def test_auth_error_keeps_job_queued_and_stops_reviews(conn, settings, repo):
    a = commit(repo, "a.py", "x = 1\n", "feat: a")
    b = commit(repo, "b.py", "y = 2\n", "feat: b")
    ja, _ = jobs.enqueue_review(conn, repo.path.resolve(), a)
    jobs.enqueue_review(conn, repo.path.resolve(), b)
    p = Provider(AuthRequiredError("로그인이 만료되었습니다.\nclaude auth login --claudeai"))
    report = make_worker(conn, settings, p, Clock()).run()
    assert p.calls == 1 and "claude auth login" in report.auth_required
    row = job_row(conn, ja)
    assert (row["state"], row["wait_reason"], row["attempts"]) == ("queued", "auth", 0)
    # 한도 상태와 섞지 않는다
    assert QuotaGate(conn).status().blocked_until is None
    # 재로그인 뒤 다음 실행에서 이어서 처리
    p2 = Provider(REVIEW)
    assert make_worker(conn, settings, p2, Clock()).run().done == 2


def test_provider_error_retries_with_backoff_then_fails(conn, settings, repo):
    clock = Clock()
    jid, _ = jobs.enqueue_review(conn, repo.path.resolve(), commit(repo))
    p = Provider(ProviderError("boom"))
    w = make_worker(conn, settings, p, clock)
    w.run()
    row = job_row(conn, jid)
    assert (row["state"], row["wait_reason"], row["attempts"]) == ("queued", "retry", 1)
    assert w.run().processed == 0  # 5분 대기 중
    clock.advance(minutes=6)
    w.run()
    clock.advance(minutes=16)
    w.run()
    row = job_row(conn, jid)
    assert row["state"] == "failed" and "3회 실패" in row["last_error"] and p.calls == 3
    assert jobs.retry_failed(conn) == 1 and job_row(conn, jid)["state"] == "queued"


def test_invalid_response_is_retried_not_saved_as_review(conn, settings, repo):
    jid, _ = jobs.enqueue_review(conn, repo.path.resolve(), commit(repo))
    make_worker(conn, settings, Provider('{"summary": 1}'), Clock()).run()
    assert job_row(conn, jid)["wait_reason"] == "retry"
    assert conn.execute("SELECT status FROM review_run").fetchone()[0] == "invalid_response"


def test_missing_commit_fails_immediately(conn, settings, repo):
    commit(repo)
    jid, _ = jobs.enqueue_review(conn, repo.path.resolve(), "0" * 40)
    p = Provider(REVIEW)
    assert make_worker(conn, settings, p, Clock()).run().failed == 1
    assert job_row(conn, jid)["state"] == "failed" and p.calls == 0


def test_unexpected_exception_does_not_stop_other_jobs(conn, settings, repo):
    a = commit(repo, "a.py", "x = 1\n", "feat: a")
    b = commit(repo, "b.py", "y = 2\n", "feat: b")
    jobs.enqueue_review(conn, repo.path.resolve(), a)
    jobs.enqueue_review(conn, repo.path.resolve(), b)
    p = Provider(RuntimeError("예상 못함 ntn_secretsecretsecret"), REVIEW)
    report = make_worker(conn, settings, p, Clock()).run()
    assert (report.deferred, report.done) == (1, 1)
    err = conn.execute("SELECT last_error FROM job WHERE wait_reason = 'retry'").fetchone()[0]
    assert "RuntimeError" in err and "ntn_secret" not in err


def test_repeatedly_crashing_job_is_stopped(conn, settings, repo):
    jid, _ = jobs.enqueue_review(conn, repo.path.resolve(), commit(repo))
    conn.execute("UPDATE job SET claims = ?", (jobs.MAX_CLAIMS,))
    conn.commit()
    p = Provider(REVIEW)
    make_worker(conn, settings, p, Clock()).run()
    assert job_row(conn, jid)["state"] == "failed" and p.calls == 0


# ------------------------------------------------------------ worker: Notion


@pytest.fixture
def notion_settings(home):
    return Settings(home=home, model="sonnet", notion_parent_page_id=PARENT, has_notion_token=True)


def test_review_then_notion_job_creates_page(conn, notion_settings, repo):
    fake = FakeNotion(PARENT)
    t = tasks.add_task(conn, "노션", "목적", "기대")
    jobs.enqueue_review(conn, repo.path.resolve(), commit(repo, msg=f"feat\n\nTask: {t.key}"))

    def factory():
        return NotionClient(TOKEN, transport=fake.transport(), min_interval=0, sleep=lambda s: None), PARENT

    report = make_worker(conn, notion_settings, Provider(REVIEW), Clock(), notion=factory).run()
    assert report.done == 2
    assert len(fake.child_pages()) == 1 and get_state(conn, t.id)["state"] == "synced"
    assert "created" in conn.execute("SELECT result FROM job WHERE kind = 'notion'").fetchone()[0]


def test_notion_rate_limit_retries_and_auth_fails(conn, notion_settings):
    fake = FakeNotion(PARENT)
    t = tasks.add_task(conn, "노션", "목적", "기대")
    clock = Clock()

    def factory():
        c = NotionClient(
            TOKEN, transport=fake.transport(), min_interval=0, sleep=lambda s: None, max_retries=0
        )
        return c, PARENT

    jid = jobs.enqueue_notion(conn, t.id, now=clock())
    fake.fail("GET", r"/blocks/.*/children", 429)
    w = make_worker(conn, notion_settings, Provider(REVIEW), clock, notion=factory)
    w.run()
    assert job_row(conn, jid)["wait_reason"] == "retry" and not fake.child_pages()
    clock.advance(minutes=6)
    w.run()
    assert job_row(conn, jid)["state"] == "done" and len(fake.child_pages()) == 1

    bad = lambda: (NotionClient("ntn_wrongtoken_xxxxxxxx", transport=fake.transport()), PARENT)
    jobs.enqueue_notion(conn, t.id, now=clock())
    make_worker(conn, notion_settings, Provider(REVIEW), clock, notion=bad).run()
    row = job_row(conn, jid)
    assert row["state"] == "failed" and "NotionAuthError" in row["last_error"]
    assert "ntn_wrong" not in row["last_error"]


# ------------------------------------------------------------ 잠금


def test_drain_returns_none_when_another_worker_holds_lock(conn, settings, repo):
    jobs.enqueue_review(conn, repo.path.resolve(), commit(repo))
    p = Provider(REVIEW)
    w = make_worker(conn, settings, p, Clock())
    with hk.worker_lock(settings.home) as got:
        assert got
        assert drain(settings.home, w) is None
    assert p.calls == 0
    assert drain(settings.home, w).done == 1


# ------------------------------------------------------------ 훅


def hook_env(home: Path, tmp_path: Path, python: str = sys.executable) -> hk.HookEnv:
    return hk.HookEnv(python, home, tmp_path / "absent.env", None)


def git_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def test_hook_enqueues_on_commit_without_ai(repo, home, tmp_path, settings):
    path, updated = hk.install(repo.path, hook_env(home, tmp_path), spawn=False)
    assert not updated and os.access(path, os.X_OK)
    sha = commit(repo)
    c = db.connect(settings.db_path)
    rows = c.execute("SELECT sha, state, kind FROM job").fetchall()
    assert [tuple(r) for r in rows] == [(sha, "queued", "review")]
    assert c.execute("SELECT COUNT(*) FROM review_run").fetchone()[0] == 0
    c.close()
    assert "등록" in (home / "logs" / "hook.log").read_text()


def test_hook_never_blocks_commit_even_if_cra_is_broken(repo, home, tmp_path):
    hk.install(repo.path, hook_env(home, tmp_path, python="/nonexistent/python"), spawn=False)
    sha = commit(repo)  # check=True: 커밋이 실패하면 예외
    assert len(sha) == 40


def test_hook_disable_env(repo, home, tmp_path, settings):
    hk.install(repo.path, hook_env(home, tmp_path), spawn=False)
    repo.write("a.py", "x\n")
    repo.git("add", "-A")
    subprocess.run(
        ["git", "-C", str(repo.path), "commit", "-qm", "m"],
        check=True,
        env={**git_env(), "CRA_HOOK_DISABLE": "1"},
    )
    assert (
        not settings.db_path.exists()
        or db.connect(settings.db_path).execute("SELECT COUNT(*) FROM job").fetchone()[0] == 0
    )


def test_hook_does_not_overwrite_foreign_hook_and_uninstall_only_ours(repo, home, tmp_path):
    hooks = hk.hooks_dir(repo.path)
    hooks.mkdir(parents=True, exist_ok=True)
    foreign = hooks / "post-commit"
    foreign.write_text("#!/bin/sh\necho other\n")
    with pytest.raises(hk.HookError, match="덮어쓰지 않았습니다"):
        hk.install(repo.path, hook_env(home, tmp_path))
    assert hk.uninstall(repo.path) is None and foreign.read_text().startswith("#!/bin/sh\necho other")
    foreign.unlink()
    hk.install(repo.path, hook_env(home, tmp_path))
    _, updated = hk.install(repo.path, hook_env(home, tmp_path))  # 다시 설치하면 갱신
    assert updated and hk.uninstall(repo.path) == foreign and not foreign.exists()


def test_hook_respects_core_hooks_path(repo, home, tmp_path):
    repo.git("config", "core.hooksPath", ".githooks")
    path, _ = hk.install(repo.path, hook_env(home, tmp_path))
    assert path == (repo.path / ".githooks" / "post-commit").resolve()
    assert not hk.is_shared_hooks_dir(repo.path)


def test_hook_script_pins_env_and_quotes_paths(tmp_path):
    env = hk.HookEnv("/a b/python", Path("/h o/me"), Path("/p/.env"), "/c d/bin")
    text = hk.render_hook(env, spawn=True)
    assert "'/a b/python' -m cra enqueue --hook" in text and "--no-spawn" not in text
    assert "CRA_HOME='/h o/me'" in text and "CRA_ENV_FILE=/p/.env" in text
    assert "PATH='/c d/bin':\"$PATH\"" in text and text.rstrip().endswith("exit 0")
    assert "--no-spawn" in hk.render_hook(env, spawn=False)


def test_spawn_worker_detaches_and_strips_git_env(monkeypatch, home):
    seen = {}

    class FakePopen:
        def __init__(self, args, **kw):
            seen.update(args=args, **kw)
            self.pid = 123

    monkeypatch.setattr(hk.subprocess, "Popen", FakePopen)
    monkeypatch.delenv("CRA_NO_SPAWN")
    monkeypatch.setenv("GIT_INDEX_FILE", "/x/index")
    assert hk.spawn_worker(home) == 123
    assert seen["args"][1:] == ["-m", "cra", "worker", "run", "--once"]
    assert seen["start_new_session"] and "GIT_INDEX_FILE" not in seen["env"]


def test_launchd_plist_runs_once_with_pinned_env(tmp_path):
    import plistlib

    env = hk.HookEnv("/venv/python", tmp_path, tmp_path / ".env", "/opt/claude/bin")
    data = plistlib.loads(hk.launchd_plist(env, interval=300))
    assert data["ProgramArguments"] == ["/venv/python", "-m", "cra", "worker", "run", "--once"]
    assert data["StartInterval"] == 300 and data["EnvironmentVariables"]["PATH"].startswith("/opt/claude/bin")
    assert "NOTION_TOKEN" not in data["EnvironmentVariables"]


# ------------------------------------------------------------ CLI


def test_cli_enqueue_worker_queue_end_to_end(repo, cra_home, tmp_path):
    fixture = tmp_path / "r.json"
    fixture.write_text(REVIEW, encoding="utf-8")
    commit(repo)
    r = CliRunner()
    out = r.invoke(cli.app, ["enqueue", "-r", str(repo.path)])
    assert out.exit_code == 0 and "등록" in out.output
    out = r.invoke(cli.app, ["enqueue", "-r", str(repo.path)])
    assert "이미 있음" in out.output
    out = r.invoke(cli.app, ["worker", "run", "--once", "--fixture", str(fixture)])
    assert out.exit_code == 0, out.output
    assert "완료 1" in out.output
    out = r.invoke(cli.app, ["queue", "list", "--all"])
    assert "완료" in out.output and "findings=1" in out.output


def test_cli_enqueue_hook_mode_never_fails(tmp_path, cra_home):
    out = CliRunner().invoke(cli.app, ["enqueue", "--hook", "--no-spawn", "-r", str(tmp_path)])
    assert out.exit_code == 0
    assert "실패" in (cra_home / "logs" / "hook.log").read_text()


def test_cli_quota_clear_wakes_deferred_jobs(conn, settings, repo, monkeypatch):
    monkeypatch.setenv("CRA_HOME", str(settings.home))
    jid, _ = jobs.enqueue_review(conn, repo.path.resolve(), commit(repo))
    p = Provider(QuotaExceededError("limit", T0 + timedelta(hours=3)))
    make_worker(conn, settings, p, Clock()).run()
    assert job_row(conn, jid)["not_before"] is not None
    out = CliRunner().invoke(cli.app, ["quota", "clear"])
    assert "대기 작업 1개" in out.output and job_row(conn, jid)["not_before"] is None


# ------------------------------------------------------------ 개발자 입력 뒤 반영


@pytest.fixture
def reviewed(repo, cra_home, tmp_path):
    """리뷰까지 끝난 작업 하나 (CLI 경로)."""
    fixture = tmp_path / "r.json"
    fixture.write_text(REVIEW, encoding="utf-8")
    r = CliRunner()
    assert r.invoke(cli.app, ["task", "add", "t", "--goal", "g", "--expected", "e"]).exit_code == 0
    commit(repo, msg="feat: a\n\nTask: CRA-1")
    out = r.invoke(cli.app, ["review", "-r", str(repo.path), "--fixture", str(fixture)])
    assert out.exit_code == 0, out.output
    return r


def test_developer_input_refreshes_local_retro_without_notion(reviewed, cra_home):
    retro = cra_home / "retros" / "CRA-1.md"
    out = reviewed.invoke(cli.app, ["feedback", "decide", "F-1", "defer", "-m", "영향 판단 보류"])
    assert out.exit_code == 0 and "Notion" not in out.output
    assert "영향 판단 보류" in retro.read_text()
    c = db.connect(cra_home / "cra.db")
    assert c.execute("SELECT COUNT(*) FROM job WHERE kind = 'notion'").fetchone()[0] == 0
    c.close()


def test_developer_input_queues_notion_when_configured(reviewed, cra_home, monkeypatch):
    monkeypatch.setenv("NOTION_TOKEN", TOKEN)
    monkeypatch.setenv("NOTION_PARENT_PAGE_ID", PARENT)
    for args in (
        ["feedback", "decide", "F-1", "adopt"],
        ["feedback", "judge", "F-1", "valid"],
        ["verify", "add", "-c", "수동 확인", "-r", "pass", "-f", "F-1"],
        ["resolve", "F-1", "resolved"],
        ["task", "note", "CRA-1", "next", "다음 행동"],
    ):
        out = reviewed.invoke(cli.app, args)
        assert out.exit_code == 0 and "Notion 반영 예약" in out.output, (args, out.output)
    c = db.connect(cra_home / "cra.db")
    rows = c.execute("SELECT state, task_id FROM job WHERE kind = 'notion'").fetchall()
    assert [tuple(r) for r in rows] == [("queued", 1)]  # 여러 번 입력해도 작업은 하나
    c.close()
    assert "다음 행동" in (cra_home / "retros" / "CRA-1.md").read_text()


def test_no_spawn_env_disables_background_worker(monkeypatch, home):
    called = []
    monkeypatch.setattr(hk.subprocess, "Popen", lambda *a, **k: called.append(1))
    assert hk.spawn_worker(home) is None and not called


def test_log_rotates_when_large(home):
    p = hk.log_path(home, "worker")
    p.write_text("x" * 200)
    assert hk.log_path(home, "worker", max_bytes=100) == p
    assert not p.exists() and (p.parent / "worker.log.1").stat().st_size == 200


def test_doctor_reports_queue_state(conn, settings, repo):
    from cra.doctor import check_queue

    jobs.enqueue_review(conn, repo.path.resolve(), commit(repo))
    make_worker(conn, settings, Provider(AuthRequiredError("만료")), Clock()).run()
    c = check_queue(settings)
    assert c.level == "warn" and "재로그인 대기 1건" in c.detail
