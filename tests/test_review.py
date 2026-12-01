from __future__ import annotations

import json

import pytest

from cra import commits, db
from cra.git_collect import collect_commit
from cra.review import store
from cra.review.evidence import added_lines_by_file, check_evidence
from cra.review.provider import InvalidResponseError, RawReview, parse_response


def finding(**over):
    base = {
        "file_path": "calc.py",
        "line_start": 5,
        "line_end": 6,
        "evidence": "def div(a, b):\n    return a / b",
        "problem": "0으로 나누기",
        "reason": "예외 전파",
        "suggestion": "검사 추가",
        "verification": "div(1, 0) 호출",
        "severity": "medium",
        "category": "bug",
    }
    base.update(over)
    return base


def response(*findings, summary="요약"):
    return json.dumps({"summary": summary, "findings": list(findings)}, ensure_ascii=False)


# ------------------------------------------------------------ 스키마 검증


def test_valid_response_parses():
    r = parse_response(response(finding()))
    assert r.findings[0].file_path == "calc.py"


def test_empty_findings_is_valid():
    assert parse_response(response()).findings == []


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("not json", "JSON이 아닙니다"),
        ('{"summary": "x"}', "findings"),
        (response(finding(unknown="x")), "unknown"),
        (response(finding(line_start=7, line_end=3)), "line_end"),
        (response(finding(severity="critical")), "severity"),
        (response(finding(line_start=0)), "line_start"),
        (response(finding(file_path="/etc/passwd")), "상대 경로"),
        (response(finding(file_path="b/calc.py")), "상대 경로"),
        (response(finding(file_path="../x.py")), "상대 경로"),
        (response(finding(evidence="   ")), "evidence"),
        ('[{"summary": "x"}]', "(root)"),
    ],
)
def test_invalid_responses_rejected(text, needle):
    with pytest.raises(InvalidResponseError, match=None) as e:
        parse_response(text)
    assert needle in str(e.value)


# ------------------------------------------------------------ diff 파서


def test_added_lines_by_file():
    diff = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
        "@@ -1,3 +1,4 @@\n a\n-b\n+B\n+C\n c\n"
        "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
    )
    assert added_lines_by_file(diff) == {"x.py": {2, 3}}


def test_content_that_looks_like_header_is_not_misparsed():
    # 추가된 줄의 내용이 "++ b/evil"이면 diff에서는 "+++ b/evil"로 보인다.
    diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -0,0 +1,2 @@\n+++ b/evil\n+second\n"
    assert added_lines_by_file(diff) == {"x": {1, 2}}


def test_no_newline_marker_and_single_line_hunks():
    diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n\\ No newline at end of file\n+new\n"
    assert added_lines_by_file(diff) == {"x": {1}}


# ------------------------------------------------------------ 근거 검사

AFTER = "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n"


def ev(snippet, start, end, *, after=AFTER, before=None, added=frozenset({3, 4, 5, 6})):
    return check_evidence(
        text_after=after,
        text_before=before,
        snippet=snippet,
        line_start=start,
        line_end=end,
        added_lines=set(added),
    )


def test_verified_in_diff():
    r = ev("def div(a, b):\n    return a / b", 5, 6)
    assert (r.status, r.found_start, r.found_end, r.in_diff) == ("verified", 5, 6, True)


def test_verified_ignores_indentation_and_blank_lines():
    assert ev("def div(a, b):\n\n  return a / b  ", 5, 6).status == "verified"


def test_single_line_fragment_matches():
    assert ev("a / b", 6, 6).status == "verified"


def test_location_mismatch_reports_actual_lines():
    r = ev("return a / b", 1, 1)
    assert (r.status, r.found_start) == ("location_mismatch", 6)


def test_context_code_outside_diff():
    r = ev("def add(a, b):", 1, 1)
    assert r.status == "verified" and not r.in_diff


def test_hallucinated_evidence_not_found():
    assert ev("return round(a / b, 2)", 6, 6).status == "not_found"


def test_multiline_requires_contiguous_lines():
    assert ev("def add(a, b):\n    return a / b", 1, 2).status == "not_found"


def test_file_missing():
    assert ev("x", 1, 1, after=None, before=None).status == "file_missing"


def test_deleted_file_checked_against_before():
    r = ev("old code", 1, 1, after=None, before="old code\n")
    assert r.status == "verified" and r.in_diff


def test_form_feed_does_not_shift_line_numbers():
    text = "a\x0cb\nc\n"  # str.splitlines()였다면 3줄로 셌을 것
    r = ev("c", 2, 2, after=text, added={2})
    assert (r.status, r.found_start) == ("verified", 2)


# ------------------------------------------------------------ 리뷰 저장


class StubProvider:
    name = "stub"

    def __init__(self, *texts):
        self.texts = list(texts)
        self.calls = 0

    def review(self, prompt):
        self.calls += 1
        return RawReview(self.name, "test-model", self.texts.pop(0))


@pytest.fixture
def calc_commit(repo, tmp_path):
    repo.write("calc.py", "def add(a, b):\n    return a + b\n")
    repo.commit("init")
    repo.write("calc.py", AFTER)
    repo.commit("div 추가")
    info = collect_commit(repo.path)
    conn = db.connect(tmp_path / "t.db")
    saved = commits.save_commit(conn, info)
    yield conn, saved.commit_id, info
    conn.close()


def test_run_review_stores_findings_with_evidence(calc_commit):
    conn, cid, info = calc_commit
    text = response(finding(), finding(evidence="return round(a / b, 2)", line_start=6, line_end=6))
    out = store.run_review(conn, StubProvider(text), cid, info)
    assert out.status == "succeeded" and len(out.finding_ids) == 2
    rows = conn.execute("SELECT evidence_status, evidence_in_diff FROM finding ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("verified", 1), ("not_found", 0)]
    raw = conn.execute("SELECT raw_response, model FROM review_run").fetchone()
    assert raw["raw_response"] == text and raw["model"] == "test-model"


def test_same_commit_not_reviewed_twice(calc_commit):
    conn, cid, info = calc_commit
    p = StubProvider(response(finding()), response())
    store.run_review(conn, p, cid, info)
    out = store.run_review(conn, p, cid, info)
    assert out.status == "skipped" and p.calls == 1


def test_force_supersedes_but_keeps_old_findings(calc_commit):
    conn, cid, info = calc_commit
    p = StubProvider(response(finding()), response(finding(severity="high")))
    first = store.run_review(conn, p, cid, info)
    second = store.run_review(conn, p, cid, info, force=True)
    assert second.status == "succeeded" and second.run_id != first.run_id
    assert conn.execute("SELECT COUNT(*) FROM finding").fetchone()[0] == 2
    assert store.active_run_id(conn, cid) == second.run_id


def test_invalid_response_kept_raw_without_findings_then_retry_allowed(calc_commit):
    conn, cid, info = calc_commit
    p = StubProvider("garbage", response(finding()))
    bad = store.run_review(conn, p, cid, info)
    assert bad.status == "invalid_response" and "JSON" in bad.error
    row = conn.execute("SELECT status, raw_response FROM review_run WHERE id = ?", (bad.run_id,)).fetchone()
    assert tuple(row) == ("invalid_response", "garbage")
    assert conn.execute("SELECT COUNT(*) FROM finding").fetchone()[0] == 0
    # 실패한 리뷰는 "이미 리뷰함"으로 치지 않는다
    assert store.run_review(conn, p, cid, info).status == "succeeded"


def test_finding_for_file_not_in_repo(calc_commit):
    conn, cid, info = calc_commit
    out = store.run_review(conn, StubProvider(response(finding(file_path="nope.py"))), cid, info)
    status = conn.execute("SELECT evidence_status FROM finding WHERE id = ?", out.finding_ids).fetchone()[0]
    assert status == "file_missing"
