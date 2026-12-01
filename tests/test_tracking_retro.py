from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from cra import cli, commits, db, feedback, tasks, tracking
from cra.git_collect import collect_commit
from cra.retro.builder import build_retro
from cra.retro.render_md import render_markdown
from cra.review import store
from cra.review.provider import QuotaExceededError, RawReview
from cra.review.quota import QuotaGate
from cra.tracking import TrackingError, feedback_ids_from_trailer

PY = sys.executable
FINDING = {
    "file_path": "calc.py",
    "line_start": 5,
    "line_end": 6,
    "evidence": "def div(a, b):\n    return a / b",
    "problem": "0으로 나누기 처리 없음",
    "reason": "기대 동작과 다름",
    "suggestion": "ValueError 발생",
    "verification": "div(1, 0) 확인",
    "severity": "medium",
    "category": "bug",
}
AFTER = "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n"
FIXED = "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    if b == 0:\n        raise ValueError\n    return a / b\n"


class Stub:
    name = "stub"

    def __init__(self, *items):
        self.items = list(items)

    def review(self, prompt):
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return RawReview("stub", "m", item)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def collect(conn, repo):
    info = collect_commit(repo.path)
    saved = commits.save_commit(conn, info)
    tasks.auto_link_commit(conn, saved.commit_id, newly_collected=saved.created)
    linked, warnings = tracking.auto_link_fixes(conn, saved.commit_id)
    return saved.commit_id, info, linked, warnings


@pytest.fixture
def scenario(conn, repo):
    """작업 → 리뷰된 커밋(F-1) → 후속 커밋(Addresses: F-1)."""
    t = tasks.add_task(conn, "나눗셈", "div 추가", "0이면 ValueError")
    tasks.start_task(conn, repo.path.resolve(), t.id)
    repo.write("calc.py", AFTER)
    repo.commit("feat: div")
    cid, info, _, _ = collect(conn, repo)
    fid = store.run_review(
        conn, Stub(json.dumps({"summary": "div 추가", "findings": [FINDING]})), cid, info
    ).finding_ids[0]
    return t, fid, cid


# ------------------------------------------------------------ 후속 커밋 연결


@pytest.mark.parametrize(
    ("msg", "ids"),
    [
        ("fix\n\nAddresses: F-1, F-3", [1, 3]),
        ("fix\n\nTask: CRA-1\naddresses: f-2 F-2", [2]),
        ("Addresses: F-1", []),
        ("fix\n\nAddresses: none", []),
    ],
)
def test_feedback_ids_from_trailer(msg, ids):
    assert feedback_ids_from_trailer(msg) == ids


def test_trailer_links_fix_commit(conn, repo, scenario):
    _, fid, _ = scenario
    repo.write("calc.py", FIXED)
    repo.commit(f"fix: 0 나누기\n\nAddresses: F-{fid}, F-99")
    _, info, linked, warnings = collect(conn, repo)
    assert linked == [fid]
    assert any("F-99" in w for w in warnings)
    (fc,) = tracking.fix_commits(conn, fid)
    assert fc.sha == info.sha and fc.source == "trailer"
    # 다시 수집해도 중복 연결 없음
    assert collect(conn, repo)[2] == []


def test_cannot_link_finding_to_its_own_commit(conn, scenario):
    _, fid, cid = scenario
    with pytest.raises(TrackingError):
        tracking.link_fix(conn, fid, cid)


# ------------------------------------------------------------ 테스트 실행 기록


def test_execute_pass_and_records_head(repo, conn, scenario):
    r = tracking.execute_command(repo.path, [PY, "-c", "print('ok')"])
    assert (r.exit_code, r.passed, r.dirty) == (0, True, False)
    assert r.head_sha == repo.git("rev-parse", "HEAD")
    assert "ok" in r.output_tail
    rid = tracking.record_executed(conn, r, task_id=scenario[0].id, finding_id=None)
    row = conn.execute("SELECT source, exit_code, passed FROM test_run WHERE id = ?", (rid,)).fetchone()
    assert tuple(row) == ("executed", 0, 1)


def test_execute_failure_dirty_and_redacted(repo):
    repo.write("a", "1\n")
    repo.commit("a")
    repo.write("a", "2\n")  # 커밋 안 된 변경
    code = "import sys; print('token sk-ant-api03-abcdefghijklmnop'); sys.exit(3)"
    r = tracking.execute_command(repo.path, [PY, "-c", code])
    assert (r.exit_code, r.passed, r.dirty) == (3, False, True)
    assert "sk-ant-api03" not in r.output_tail and "[REDACTED]" in r.output_tail


def test_execute_missing_command_and_timeout(repo):
    repo.write("a", "1\n")
    repo.commit("a")
    missing = tracking.execute_command(repo.path, ["definitely-not-a-command-xyz"])
    assert missing.exit_code == 127 and not missing.passed and "찾을 수 없습니다" in missing.note
    slow = tracking.execute_command(repo.path, [PY, "-c", "import time; time.sleep(5)"], timeout=0.5)
    assert slow.exit_code is None and not slow.passed and "시간 초과" in slow.note


def test_execute_requires_command(repo):
    with pytest.raises(TrackingError):
        tracking.execute_command(repo.path, [])


def test_user_reported_has_no_exit_code(conn, scenario):
    t, fid, _ = scenario
    with pytest.raises(TrackingError):
        tracking.record_reported(conn, task_id=t.id, finding_id=fid, command=" ", passed=True, note=None)
    rid = tracking.record_reported(
        conn, task_id=t.id, finding_id=fid, command="브라우저 수동 확인", passed=True, note=None
    )
    assert conn.execute("SELECT exit_code FROM test_run WHERE id = ?", (rid,)).fetchone()[0] is None
    # DB도 개발자 입력에 종료 코드를 허용하지 않는다
    with pytest.raises(sqlite3.IntegrityError), conn:
        conn.execute(
            "INSERT INTO test_run(task_id, source, command, exit_code, passed) "
            "VALUES (?, 'user_reported', 'x', 0, 1)",
            (t.id,),
        )


# ------------------------------------------------------------ AI 수정 확인


def _fix_commit(conn, repo, fid):
    repo.write("calc.py", FIXED)
    repo.commit(f"fix\n\nAddresses: F-{fid}")
    return collect(conn, repo)[0]


def test_fix_check_stored_as_ai_opinion(conn, repo, scenario):
    _, fid, _ = scenario
    fix_cid = _fix_commit(conn, repo, fid)
    out = tracking.run_fix_check(
        conn,
        Stub(json.dumps({"verdict": "addressed", "explanation": "b == 0 검사 추가"})),
        fid,
        fix_cid,
        repo.path,
    )
    assert out.status == "stored" and out.verdict == "addressed"
    assert tracking.current_resolution(conn, fid) is None  # AI 의견은 해결 확인이 아니다


def test_retro_shows_only_latest_ai_check_per_commit(conn, repo, scenario):
    t, fid, _ = scenario
    fix_cid = _fix_commit(conn, repo, fid)
    for verdict in ("partially", "addressed"):
        tracking.run_fix_check(
            conn, Stub(json.dumps({"verdict": verdict, "explanation": verdict})), fid, fix_cid, repo.path
        )
    md = render_markdown(build_retro(conn, t.id), generated_at="T")
    assert md.count("[AI 의견] 수정 확인") == 1 and "다룸 — addressed" in md
    assert conn.execute("SELECT COUNT(*) FROM ai_fix_check").fetchone()[0] == 2


def test_fix_check_requires_linked_commit(conn, repo, scenario):
    _, fid, _ = scenario
    repo.write("other.py", "x\n")
    repo.commit("unrelated")
    cid = collect(conn, repo)[0]
    with pytest.raises(TrackingError, match="연결되지 않은"):
        tracking.run_fix_check(conn, Stub(), fid, cid, repo.path)


def test_fix_check_invalid_and_quota(conn, repo, scenario):
    _, fid, _ = scenario
    fix_cid = _fix_commit(conn, repo, fid)
    bad = tracking.run_fix_check(conn, Stub('{"verdict": "great"}'), fid, fix_cid, repo.path)
    assert bad.status == "invalid_response"
    now = datetime(2026, 11, 20, tzinfo=UTC)
    gate = QuotaGate(conn, now=lambda: now)
    wait = tracking.run_fix_check(
        conn,
        Stub(QuotaExceededError("limit reached", now + timedelta(hours=1))),
        fid,
        fix_cid,
        repo.path,
        gate=gate,
    )
    assert wait.status == "quota_wait"
    assert conn.execute("SELECT COUNT(*) FROM ai_fix_check").fetchone()[0] == 0


# ------------------------------------------------------------ 회고


def test_empty_sections_say_no_record(conn, scenario):
    t, _, _ = scenario
    md = render_markdown(build_retro(conn, t.id), generated_at="T")
    assert md.count("_기록 없음_") >= 4  # 수정, 테스트, 해결 확인, 다음 행동
    assert "결정: 미결정" in md
    assert "통과" not in md  # 기록하지 않은 테스트 결과를 만들지 않는다


def test_full_retro_contents_and_labels(conn, repo, scenario):
    t, fid, _ = scenario
    feedback.decide(conn, fid, "adopt", "기대 동작에 명시")
    fix_cid = _fix_commit(conn, repo, fid)
    tracking.run_fix_check(
        conn, Stub(json.dumps({"verdict": "addressed", "explanation": "검사 추가"})), fid, fix_cid, repo.path
    )
    r = tracking.execute_command(repo.path, [PY, "-c", "print(1)"])
    tracking.record_executed(conn, r, task_id=t.id, finding_id=fid)
    tracking.record_reported(
        conn, task_id=t.id, finding_id=None, command="REPL에서 div(1,0)", passed=True, note="ValueError 확인"
    )
    tracking.resolve(conn, fid, "resolved", "테스트로 확인")
    tracking.add_note(conn, t.id, "next_action", "음수 처리 검토")

    retro = build_retro(conn, t.id)
    md = render_markdown(retro, generated_at="T")
    for needle in [
        "## 1. 작업 목적과 기대 동작",
        "0이면 ValueError",
        "[AI] 요약: div 추가",
        "후속 수정: F-",
        "근거 존재 검사: 근거 확인됨 · 이 커밋의 변경 줄",
        "의미상 정확성 [개발자 판단]: 미판단",
        "**채택** — 기대 동작에 명시",
        "[AI 의견] 수정 확인",
        "[직접 실행]",
        "통과 (exit 0)",
        "[개발자 입력] `REPL에서 div(1,0)` → **통과**",
        "**해결됨** — 테스트로 확인",
        "[개발자 입력] 음수 처리 검토",
    ]:
        assert needle in md, needle
    assert retro.stats["resolved"] == 1 and retro.stats["tests_executed"] == 1
    # 해결된 피드백은 남은 문제에 나오지 않는다
    remaining = md.split("### 남아 있는 문제")[1].split("### 다음 행동")[0]
    assert "_기록 없음_" in remaining


def test_open_items_and_content_key(conn, scenario):
    t, fid, _ = scenario
    k1 = build_retro(conn, t.id).content_key()
    assert build_retro(conn, t.id).content_key() == k1  # 결정적
    feedback.decide(conn, fid, "defer", None)
    retro = build_retro(conn, t.id)
    assert retro.content_key() != k1
    assert retro.findings[0].is_open
    md = render_markdown(retro, generated_at="T")
    assert "_이유 미기록_" in md and "(보류, 해결 확인 없음)" in md
    feedback.decide(conn, fid, "reject", "의도된 동작")
    assert not build_retro(conn, t.id).findings[0].is_open


# ------------------------------------------------------------ CLI


runner = CliRunner()


def test_cli_stage4_flow(repo, cra_home):
    r = runner.invoke(
        cli.app, ["task", "add", "t", "-g", "g", "-e", "e", "--start", "--repo", str(repo.path)]
    )
    assert r.exit_code == 0
    repo.write("calc.py", AFTER)
    repo.commit("feat")
    fixture = cra_home.parent / "fx.json"
    fixture.write_text(json.dumps({"summary": "s", "findings": [FINDING]}), encoding="utf-8")
    assert (
        runner.invoke(cli.app, ["review", "--repo", str(repo.path), "--fixture", str(fixture)]).exit_code == 0
    )

    repo.write("calc.py", FIXED)
    repo.commit("fix\n\nAddresses: F-1")
    r = runner.invoke(cli.app, ["collect", "--repo", str(repo.path)])
    assert "후속수정 F-1" in r.output

    r = runner.invoke(
        cli.app, ["verify", "run", "--feedback", "F-1", "--repo", str(repo.path), "--", PY, "-c", "print(42)"]
    )
    assert r.exit_code == 0, r.output
    assert "[직접 실행] 통과 exit=0" in r.output and "| 42" in r.output
    r = runner.invoke(
        cli.app,
        ["verify", "run", "--task", "CRA-1", "--repo", str(repo.path), "--", PY, "-c", "raise SystemExit(2)"],
    )
    assert r.exit_code == 1 and "실패 exit=2" in r.output

    r = runner.invoke(cli.app, ["verify", "add", "--task", "CRA-1", "-c", "수동 확인", "-r", "pass"])
    assert "[개발자 입력]" in r.output
    assert runner.invoke(cli.app, ["resolve", "F-1", "resolved", "-m", "ok"]).exit_code == 0
    assert runner.invoke(cli.app, ["task", "note", "CRA-1", "next", "문서화"]).exit_code == 0
    assert runner.invoke(cli.app, ["task", "note", "CRA-1", "todo", "x"]).exit_code == 2

    r = runner.invoke(cli.app, ["retro", "build", "CRA-1"])
    assert r.exit_code == 0, r.output
    md = (cra_home / "retros" / "CRA-1.md").read_text(encoding="utf-8")
    assert "실패 (exit 2)" in md and "통과 (exit 0)" in md and "문서화" in md


def test_cli_verify_requires_target(repo, cra_home):
    r = runner.invoke(cli.app, ["verify", "run", "--repo", str(repo.path), "--", PY, "-c", "0"])
    assert r.exit_code == 2
