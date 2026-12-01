"""회고 모델 → 로컬 Markdown.

출처 표시를 지킨다: [AI 의견], [직접 실행], [개발자 입력], [개발자 판단].
기록이 없으면 "기록 없음"이라고 쓰고 내용을 채워 넣지 않는다.
"""

from __future__ import annotations

from datetime import datetime

from cra.retro.builder import Retro, RetroFinding, RetroTest

NONE = "_기록 없음_"
_DECISION = {"adopted": "채택", "deferred": "보류", "rejected": "기각"}
_EVIDENCE = {
    "verified": "근거 확인됨",
    "location_mismatch": "근거 있음(위치 다름)",
    "not_found": "근거 코드 없음",
    "file_missing": "파일 없음",
}
_SEMANTIC = {"unreviewed": "미판단", "valid": "타당", "partial": "부분 타당", "invalid": "타당하지 않음"}
_VERDICT = {
    "addressed": "다룸",
    "partially": "일부 다룸",
    "not_addressed": "다루지 않음",
    "unclear": "판단 불가",
}
_RESOLUTION = {"resolved": "해결됨", "unresolved": "미해결", "wont_fix": "고치지 않기로 함"}
_LINK = {"trailer": "트레일러", "active": "활성 작업", "manual": "수동"}


def _ts(value: str | None) -> str:
    """git(+09:00)과 SQLite(Z) 시각을 로컬 시각 하나의 형식으로 표시한다."""
    if not value:
        return "-"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


def _fence(text: str, lang: str = "") -> str:
    ticks = "````" if "```" in text else "```"
    return f"{ticks}{lang}\n{text.rstrip()}\n{ticks}"


def _files(files) -> str:
    parts = []
    for status, path, add, dele in files:
        stat = "binary" if add is None else f"+{add} -{dele}"
        parts.append(f"`{status}` {path} ({stat})")
    return ", ".join(parts) if parts else "변경 파일 없음"


def _test_line(t: RetroTest) -> str:
    if t.source == "executed":
        if t.exit_code is None:
            result = "중단됨"
        else:
            result = f"{'통과' if t.passed else '실패'} (exit {t.exit_code})"
        where = f" @ `{t.head_sha[:12]}`" if t.head_sha else ""
        dirty = " · 커밋 안 된 변경 있는 상태" if t.dirty else ""
        dur = f" · {t.duration_s}s" if t.duration_s is not None else ""
        line = f"- [직접 실행] `{t.command}` → **{result}**{where}{dirty}{dur} ({_ts(t.created_at)})"
    else:
        result = "통과" if t.passed else "실패"
        line = f"- [개발자 입력] `{t.command}` → **{result}** ({_ts(t.created_at)})"
    if t.finding_key:
        line += f" · 대상 {t.finding_key}"
    if t.note:
        line += f"\n  - 메모: {t.note}"
    return line


def _finding_head(f: RetroFinding) -> str:
    v = f.view
    return f"**{v.key}** `{v.file_path}:{v.line_start}-{v.line_end}` [{v.severity}/{v.category}] {v.problem}"


def render_markdown(r: Retro, *, generated_at: str) -> str:
    t = r.task
    out: list[str] = [
        f"# 회고: {t.key} {t.title}",
        "",
        (
            f"> cra가 로컬 기록으로 생성 ({generated_at}). AI가 작성한 부분은 [AI]로 표시했다. "
            "테스트 결과는 [직접 실행]과 [개발자 입력]을 구분한다."
        ),
        "",
        "## 1. 작업 목적과 기대 동작",
        "",
        f"- 목적: {t.goal}",
        f"- 기대 동작: {t.expected}",
        f"- 상태: {t.status}",
        "",
        "## 2. 관련 커밋과 변경 요약",
        "",
    ]
    if not r.commits:
        out.append(NONE)
    for c in r.commits:
        link = _LINK.get(c.link_source or "", "작업 연결 없음(후속 수정으로 포함)")
        role = f" · 후속 수정: {', '.join(c.fixes_for)}" if c.fixes_for else ""
        out.append(f"- `{c.sha[:12]}` {c.subject} ({_ts(c.committed_at)}, {link}){role}")
        out.append(f"  - 변경: {_files(c.files)}")
        if c.review_status == "reviewed":
            for line in (c.review_summary or "").splitlines():
                out.append(f"  - [AI] 요약: {line}")
        elif c.review_status == "invalid_response":
            out.append("  - 리뷰: AI 응답이 검증을 통과하지 못해 저장하지 않음")
        else:
            out.append("  - 리뷰: 아직 리뷰하지 않음")
    out += ["", "## 3. AI 피드백과 근거", ""]
    if not r.findings:
        out.append(NONE)
    for f in r.findings:
        v = f.view
        found = ""
        if v.evidence_status == "location_mismatch":
            found = f", 실제 {v.evidence_found_start}-{v.evidence_found_end}줄"
        scope = "이 커밋의 변경 줄" if v.evidence_in_diff else "변경 줄 밖(주변 코드)"
        out += [
            f"### {v.key} [{v.severity}/{v.category}] {v.problem}",
            "",
            f"- 위치: `{v.file_path}:{v.line_start}-{v.line_end}` (커밋 `{v.commit_sha[:12]}`)",
            f"- 근거 존재 검사: {_EVIDENCE[v.evidence_status]}{found} · {scope}",
            f"- 의미상 정확성 [개발자 판단]: {_SEMANTIC[v.semantic_review]}"
            + (f" — {v.semantic_note}" if v.semantic_note else ""),
            "- [AI] 근거 코드:",
            "",
            _fence(v.evidence),
            "",
            f"- [AI] 문제 이유: {v.reason}",
            f"- [AI] 개선안: {v.suggestion}",
            f"- [AI] 확인 방법: {v.verification}",
            "",
        ]

    out += ["## 4. 채택·보류한 내용과 판단 이유", ""]
    if not r.findings:
        out.append(NONE)
    for f in r.findings:
        if not f.decisions:
            out.append(f"- {_finding_head(f)}\n  - 결정: 미결정")
            continue
        cur = f.decisions[-1]
        reason = cur.reason or "_이유 미기록_"
        out.append(f"- {_finding_head(f)}\n  - 결정 [개발자 판단]: **{_DECISION[cur.decision]}** — {reason}")
        if len(f.decisions) > 1:
            hist = " → ".join(f"{_DECISION[d.decision]}({_ts(d.decided_at)})" for d in f.decisions)
            out.append(f"  - 결정 이력: {hist}")

    out += ["", "## 5. 실제 수정 내용", ""]
    fixed = [f for f in r.findings if f.fixes]
    if not fixed:
        out.append(NONE)
    for f in fixed:
        out.append(f"- {_finding_head(f)}")
        for fc in f.fixes:
            out.append(f"  - 후속 커밋 `{fc.sha[:12]}` {fc.subject} ({_LINK[fc.source]} 연결)")
            out.append(f"    - 변경: {_files(fc.files)}")
        latest = {ch.commit_sha: ch for ch in f.ai_checks}  # 커밋별 최신 의견만 (이력은 DB에 남음)
        for ch in latest.values():
            out.append(
                f"  - [AI 의견] 수정 확인 `{ch.commit_sha[:12]}`: {_VERDICT[ch.verdict]} — {ch.explanation}"
            )

    out += ["", "## 6. 검증 방법과 확인 결과", ""]
    out.append("### 테스트·검증 기록")
    out.append("")
    out += [_test_line(x) for x in r.tests] or [NONE]
    out += ["", "### 해결 확인 [개발자 판단]", ""]
    resolved_any = False
    for f in r.findings:
        if f.resolution:
            resolved_any = True
            note = f" — {f.resolution_note}" if f.resolution_note else ""
            out.append(f"- {f.view.key}: **{_RESOLUTION[f.resolution]}**{note}")
    if not resolved_any:
        out.append(NONE)

    out += ["", "## 7. 남아 있는 문제와 다음 행동", "", "### 남아 있는 문제", ""]
    open_items = [f for f in r.findings if f.is_open]
    lines = [f"- [개발자 입력] {n}" for n in r.remaining_notes]
    for f in open_items:
        state = _DECISION.get(f.decisions[-1].decision, "") if f.decisions else "미결정"
        res = f", {_RESOLUTION[f.resolution]}" if f.resolution else ", 해결 확인 없음"
        lines.append(f"- {_finding_head(f)} ({state}{res})")
    out += lines or [NONE]
    out += ["", "### 다음 행동", ""]
    out += [f"- [개발자 입력] {n}" for n in r.next_actions] or [NONE]
    if r.other_notes:
        out += ["", "### 기타 메모", ""] + [f"- {n}" for n in r.other_notes]

    s = r.stats
    out += [
        "",
        "---",
        "",
        (
            f"집계(DB 기록 기준): 커밋 {s['commits']} · 피드백 {s['findings']} "
            f"(채택 {s['adopted']}, 보류 {s['deferred']}, 기각 {s['rejected']}, 미결정 {s['undecided']}) · "
            f"해결 확인 {s['resolved']} · 테스트 직접 실행 {s['tests_executed']}, 개발자 입력 {s['tests_reported']}"
        ),
        "",
    ]
    return "\n".join(out)
