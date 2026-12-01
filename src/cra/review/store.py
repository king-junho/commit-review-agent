"""리뷰 실행 결과(응답 원문, 피드백, 근거 검사)를 저장한다.

- 같은 커밋에 유효한 성공 리뷰가 있으면 provider를 호출하지 않는다(중복 분석 방지).
- `force=True`면 이전 성공 리뷰를 superseded로 표시하고 새로 실행한다. 이전 피드백·결정은 지우지 않는다.
- 응답이 스키마를 어기면 원문과 오류를 `invalid_response`로 남기고 피드백은 저장하지 않는다.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from cra.git_collect import CommitInfo, read_file_at
from cra.review.evidence import EvidenceResult, added_lines_by_file, check_evidence
from cra.review.models import Finding, ReviewResponse
from cra.review.prompt import DEFAULT_MAX_CHARS, build_prompts
from cra.review.provider import (
    InvalidResponseError,
    RawReview,
    ReviewProvider,
    parse_response,
)
from cra.review.quota import QuotaGate, guarded_call


@dataclass(frozen=True)
class ReviewOutcome:
    run_id: int | None
    status: str  # succeeded, invalid_response, skipped, quota_wait
    finding_ids: tuple[int, ...] = ()
    error: str | None = None
    wait_until: datetime | None = None  # quota_wait일 때 회복 예정 시각
    batches: int = 1


def active_run_id(conn: sqlite3.Connection, commit_id: int) -> int | None:
    row = conn.execute(
        "SELECT id FROM review_run WHERE commit_id = ? AND status = 'succeeded' AND superseded = 0",
        (commit_id,),
    ).fetchone()
    return row[0] if row else None


def evaluate_evidence(info: CommitInfo, findings: list[Finding]) -> list[EvidenceResult]:
    added = added_lines_by_file(info.diff)
    cache: dict[str, tuple[str | None, str | None]] = {}
    results = []
    for f in findings:
        if f.file_path not in cache:
            cache[f.file_path] = (
                read_file_at(info.repo_path, info.sha, f.file_path),
                read_file_at(info.repo_path, info.diff_base, f.file_path),
            )
        after, before = cache[f.file_path]
        results.append(
            check_evidence(
                text_after=after,
                text_before=before,
                snippet=f.evidence,
                line_start=f.line_start,
                line_end=f.line_end,
                added_lines=added.get(f.file_path, set()),
            )
        )
    return results


def run_review(
    conn: sqlite3.Connection,
    provider: ReviewProvider,
    commit_id: int,
    info: CommitInfo,
    *,
    task_context: str | None = None,
    force: bool = False,
    gate: QuotaGate | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> ReviewOutcome:
    """커밋을 리뷰한다.

    gate가 있으면 구독 한도 상태를 먼저 확인한다. 차단 중이면 provider를 호출하지 않고 `quota_wait`를 돌려준다.
    한도 초과·인증·기타 provider 오류는 review_run을 만들지 않는다(저장할 응답이 없음).
    diff가 커서 여러 번 호출하는 경우, 하나라도 실패하면 그 리뷰 전체를 저장하지 않는다.
    """
    existing = active_run_id(conn, commit_id)
    if existing is not None and not force:
        return ReviewOutcome(existing, "skipped")

    batches = build_prompts(info, task_context, max_chars=max_chars)
    result = guarded_call(gate, lambda: [provider.review(b.text) for b in batches])
    if result.value is None:
        return ReviewOutcome(None, "quota_wait", error=result.error, wait_until=result.wait_until)
    raws: list[RawReview] = result.value

    raw = (
        raws[0]
        if len(raws) == 1
        else RawReview(
            raws[0].provider,
            raws[0].model,
            json.dumps({"batches": [r.text for r in raws]}, ensure_ascii=False),
        )
    )
    try:
        parsed_list = [parse_response(r.text) for r in raws]
    except InvalidResponseError as e:
        run_id = _insert_run(conn, commit_id, raw, "invalid_response", None, str(e))
        return ReviewOutcome(run_id, "invalid_response", error=str(e))

    omitted = sorted({f for b in batches for f in b.omitted})
    summary = "\n".join(p.summary for p in parsed_list)
    if omitted:
        summary += f"\n(길이 제한으로 일부 diff를 생략하고 리뷰함: {', '.join(omitted)})"
    parsed = ReviewResponse(summary=summary, findings=[f for p in parsed_list for f in p.findings])

    evidence = evaluate_evidence(info, parsed.findings)
    with conn:
        if existing is not None:
            conn.execute("UPDATE review_run SET superseded = 1 WHERE id = ?", (existing,))
        run_id = _insert_run(conn, commit_id, raw, "succeeded", parsed, None, commit=False)
        ids = tuple(
            _insert_finding(conn, run_id, commit_id, f, ev) for f, ev in zip(parsed.findings, evidence)
        )
    return ReviewOutcome(run_id, "succeeded", ids, batches=len(batches))


def _insert_run(
    conn: sqlite3.Connection,
    commit_id: int,
    raw: RawReview,
    status: str,
    parsed: ReviewResponse | None,
    error: str | None,
    *,
    commit: bool = True,
) -> int:
    sql = (
        "INSERT INTO review_run(commit_id, provider, model, status, summary, raw_response, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)"
    )
    params = (commit_id, raw.provider, raw.model, status, parsed.summary if parsed else None, raw.text, error)
    if commit:
        with conn:
            return conn.execute(sql, params).lastrowid
    return conn.execute(sql, params).lastrowid


def _insert_finding(
    conn: sqlite3.Connection, run_id: int, commit_id: int, f: Finding, ev: EvidenceResult
) -> int:
    return conn.execute(
        """
        INSERT INTO finding(run_id, commit_id, file_path, line_start, line_end, evidence, problem, reason,
            suggestion, verification, severity, category, evidence_status, evidence_found_start,
            evidence_found_end, evidence_in_diff)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            commit_id,
            f.file_path,
            f.line_start,
            f.line_end,
            f.evidence,
            f.problem,
            f.reason,
            f.suggestion,
            f.verification,
            f.severity,
            f.category,
            ev.status,
            ev.found_start,
            ev.found_end,
            int(ev.in_diff),
        ),
    ).lastrowid
