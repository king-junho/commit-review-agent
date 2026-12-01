from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cra import commits, db, feedback, tasks
from cra.cli import app
from cra.feedback import FeedbackError
from cra.git_collect import collect_commit
from cra.review import store
from cra.review.provider import RawReview
from cra.tasks import TaskError, task_from_trailer

runner = CliRunner()
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "review_example.json"


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def _save(conn, repo):
    info = collect_commit(repo.path)
    saved = commits.save_commit(conn, info)
    return saved, tasks.auto_link_commit(conn, saved.commit_id, newly_collected=saved.created)


# ------------------------------------------------------------ 트레일러·작업 연결


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("feat: x\n\nTask: CRA-3", 3),
        ("feat: x\n\n본문\n\nSigned-off-by: a\ntask: 7", 7),
        ("Task: CRA-3", None),  # 제목만 있으면 트레일러가 아님
        ("feat: x\n\nTask: CRA-3\n\n마지막 문단은 본문", None),
        ("feat: x\n\nTask: CRA-abc", None),
    ],
)
def test_task_from_trailer(message, expected):
    assert task_from_trailer(message) == expected


def test_add_task_requires_fields(conn):
    with pytest.raises(TaskError):
        tasks.add_task(conn, "제목", " ", "기대")


def test_trailer_wins_over_active(conn, repo):
    t1 = tasks.add_task(conn, "t1", "g", "e")
    t2 = tasks.add_task(conn, "t2", "g", "e")
    tasks.start_task(conn, repo.path.resolve(), t1.id)
    repo.write("a", "1\n")
    repo.commit(f"x\n\nTask: CRA-{t2.id}")
    _, link = _save(conn, repo)
    assert (link.task.id, link.source) == (t2.id, "trailer")


def test_active_task_links_only_new_commits(conn, repo):
    repo.write("a", "1\n")
    repo.commit("old commit")
    _, link = _save(conn, repo)
    assert link.task is None
    t = tasks.add_task(conn, "t", "g", "e")
    tasks.start_task(conn, repo.path.resolve(), t.id)
    # 예전 커밋을 다시 수집해도 지금 활성 작업이 붙지 않는다
    _, link_again = _save(conn, repo)
    assert link_again.task is None
    repo.write("a", "2\n")
    repo.commit("new commit")
    _, link_new = _save(conn, repo)
    assert (link_new.task.id, link_new.source) == (t.id, "active")


def test_commit_made_before_task_start_is_not_linked(conn, repo):
    repo.write("a", "1\n")
    repo.commit("before start")
    t = tasks.add_task(conn, "t", "g", "e")
    tasks.start_task(conn, repo.path.resolve(), t.id)
    # 작업 시작이 커밋보다 나중인 상황
    with conn:
        conn.execute("UPDATE repo_active_task SET started_at = '2099-01-01T00:00:00Z'")
    _, link = _save(conn, repo)  # 처음 수집하지만 작업 시작 전 커밋
    assert link.task is None


def test_trailer_to_missing_task_warns_and_does_not_guess(conn, repo):
    t = tasks.add_task(conn, "t", "g", "e")
    tasks.start_task(conn, repo.path.resolve(), t.id)
    repo.write("a", "1\n")
    repo.commit("x\n\nTask: CRA-99")
    _, link = _save(conn, repo)
    assert link.task is None and "CRA-99" in link.warning


def test_manual_link_overrides(conn, repo):
    t = tasks.add_task(conn, "t", "g", "e")
    repo.write("a", "1\n")
    repo.commit("x")
    saved, _ = _save(conn, repo)
    tasks.link_commit(conn, saved.commit_id, t.id)
    row = conn.execute("SELECT task_id, task_source FROM commit_rec").fetchone()
    assert tuple(row) == (t.id, "manual")


# ------------------------------------------------------------ 결정·이유·의미 판단


@pytest.fixture
def fid(conn, repo):
    repo.write("calc.py", "def div(a, b):\n    return a / b\n")
    repo.commit("div")
    info = collect_commit(repo.path)
    saved = commits.save_commit(conn, info)

    class P:
        name = "stub"

        def review(self, prompt):
            data = json.loads(EXAMPLE.read_text(encoding="utf-8"))
            data["findings"] = data["findings"][:1]
            data["findings"][0].update(line_start=1, line_end=2)
            return RawReview("stub", None, json.dumps(data))

    return store.run_review(conn, P(), saved.commit_id, info).finding_ids[0]


def test_decide_without_reason_then_supplement(conn, fid):
    v = feedback.decide(conn, fid, "defer", None)
    assert v.decision == "deferred" and v.decision_reason is None
    v = feedback.add_reason(conn, fid, "이번 범위 밖")
    v = feedback.add_reason(conn, fid, "다음 작업에서 처리")
    assert v.decision_reason == "이번 범위 밖\n다음 작업에서 처리"
    v = feedback.add_reason(conn, fid, "교체", replace=True)
    assert v.decision_reason == "교체"


def test_decision_history_is_kept(conn, fid):
    feedback.decide(conn, fid, "defer", "나중에")
    feedback.decide(conn, fid, "adopt", "지금 고치자")
    assert [h["decision"] for h in feedback.decision_history(conn, fid)] == ["deferred", "adopted"]
    assert feedback.get_feedback(conn, fid).decision == "adopted"


def test_reason_requires_decision(conn, fid):
    with pytest.raises(FeedbackError, match="결정이 없습니다"):
        feedback.add_reason(conn, fid, "이유")


def test_bad_inputs(conn, fid):
    with pytest.raises(FeedbackError):
        feedback.decide(conn, fid, "maybe", None)
    with pytest.raises(FeedbackError):
        feedback.judge(conn, fid, "great", None)
    with pytest.raises(FeedbackError):
        feedback.decide(conn, 999, "adopt", None)
    with pytest.raises(FeedbackError):
        feedback.parse_feedback_key("X-1")


def test_semantic_judgement_is_separate_from_evidence(conn, fid):
    before = feedback.get_feedback(conn, fid)
    assert (before.evidence_status, before.semantic_review) == ("verified", "unreviewed")
    v = feedback.judge(conn, fid, "invalid", "예외 전파가 의도된 설계")
    assert (v.evidence_status, v.semantic_review, v.semantic_note) == (
        "verified",
        "invalid",
        "예외 전파가 의도된 설계",
    )


# ------------------------------------------------------------ CLI 전체 흐름


def test_cli_end_to_end(repo, cra_home):
    r = runner.invoke(
        app,
        [
            "task",
            "add",
            "나눗셈",
            "-g",
            "div 추가",
            "-e",
            "0이면 ValueError",
            "--start",
            "--repo",
            str(repo.path),
        ],
    )
    assert r.exit_code == 0, r.output
    assert "CRA-1" in r.output

    repo.write("calc.py", "def add(a, b):\n    return a + b\n")
    repo.commit("init\n\nTask: CRA-1")
    assert runner.invoke(app, ["collect", "--repo", str(repo.path)]).exit_code == 0
    repo.write("calc.py", "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n")
    repo.commit("div 추가")

    r = runner.invoke(app, ["review", "--repo", str(repo.path), "--fixture", str(EXAMPLE)])
    assert r.exit_code == 0, r.output
    assert "피드백 3개" in r.output
    assert "근거 확인/변경줄" in r.output and "근거 없음" in r.output

    r = runner.invoke(app, ["review", "--repo", str(repo.path), "--fixture", str(EXAMPLE)])
    assert "건너뜀" in r.output

    assert runner.invoke(app, ["feedback", "decide", "F-1", "adopt"]).exit_code == 0
    r = runner.invoke(app, ["feedback", "reason", "F-1", "기대 동작에 명시됨"])
    assert "기대 동작에 명시됨" in r.output
    r = runner.invoke(app, ["feedback", "show", "F-1"])
    assert "채택: 기대 동작에 명시됨" in r.output and "의미판단 unreviewed" in r.output

    r = runner.invoke(app, ["task", "show", "CRA-1"])
    assert "커밋     2개" in r.output and "(active)" in r.output and "(trailer)" in r.output

    r = runner.invoke(app, ["feedback", "list", "--task", "CRA-1"])
    assert r.output.count("F-") == 3


def test_cli_invalid_fixture_exits_1(repo, cra_home, tmp_path):
    repo.write("a.py", "1\n")
    repo.commit("x")
    bad = tmp_path / "bad.json"
    bad.write_text('{"summary": "x", "findings": [{"file_path": "a.py"}]}', encoding="utf-8")
    r = runner.invoke(app, ["review", "--repo", str(repo.path), "--fixture", str(bad)])
    assert r.exit_code == 1
    assert "스키마 위반" in r.output


def test_cli_unknown_task_key(cra_home):
    r = runner.invoke(app, ["task", "show", "CRA-42"])
    assert r.exit_code == 2 and "작업이 없습니다" in r.output
