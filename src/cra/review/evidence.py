"""근거 코드 존재 검사.

이 검사는 "AI가 인용한 코드가 분석 대상 커밋에 실제로 있는가"만 확인한다.
제안이 옳은지(의미상 정확성)는 판단하지 않는다. 그것은 개발자가 `semantic_review`로 기록한다.

상태
- verified          : 근거가 지정한 줄 범위와 겹치는 위치에서 발견됨
- location_mismatch : 근거는 파일에 있으나 지정한 줄 범위와 다른 곳에 있음
- not_found         : 파일은 있으나 근거 코드가 없음 (환각 가능성)
- file_missing      : 커밋 시점에도, 직전 기준에도 그 파일이 없음

비교 규칙
- 각 줄의 앞뒤 공백을 무시하고 빈 줄은 건너뛴다(들여쓰기·줄바꿈 차이 허용).
- 근거가 한 줄이면 줄의 일부(부분 문자열)와도 일치로 본다. 여러 줄이면 줄 단위로 모두 같아야 한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class EvidenceResult:
    status: str
    found_start: int | None = None
    found_end: int | None = None
    in_diff: bool = False  # 찾은 위치가 이 커밋에서 추가·변경된 줄과 겹치는지


_C_ESCAPES = {
    "n": b"\n",
    "t": b"\t",
    '"': b'"',
    "\\": b"\\",
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "r": b"\r",
    "v": b"\v",
}


def _unquote_path(p: str) -> str:
    """git이 특수문자 경로에 쓰는 C 스타일 따옴표("a\\tb", "\\354\\225...")를 푼다."""
    if not (len(p) >= 2 and p[0] == p[-1] == '"'):
        return p
    s, out, i = p[1:-1], bytearray(), 0
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s):
            nxt = s[i + 1]
            if nxt in "01234567":
                out.append(int(s[i + 1 : i + 4], 8))
                i += 4
                continue
            out += _C_ESCAPES.get(nxt, nxt.encode())
            i += 2
            continue
        out += s[i].encode("utf-8")
        i += 1
    return out.decode("utf-8", "replace")


def _lines(text: str) -> list[str]:
    """git과 같은 기준(\\n)으로 줄을 나눈다. str.splitlines()는 \\f·\\x1c 등에서도 끊어 줄 번호가 어긋난다."""
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [ln.removesuffix("\r") for ln in parts]


def added_lines_by_file(diff: str) -> dict[str, set[int]]:
    """unified diff에서 파일별로 변경 후 파일 기준 추가된 줄 번호를 모은다.

    hunk 헤더의 줄 수만큼만 본문으로 읽는다. 그래야 내용이 "+++ "나 "--- "로 시작하는 줄을
    파일 헤더로 오인하지 않는다.
    """
    result: dict[str, set[int]] = {}
    current: set[int] | None = None
    new_line = old_left = new_left = 0
    for line in _lines(diff):
        if old_left > 0 or new_left > 0:  # hunk 본문
            tag = line[:1]
            if tag == "+":
                if current is not None:
                    current.add(new_line)
                new_line += 1
                new_left -= 1
            elif tag == "-":
                old_left -= 1
            elif tag == "\\":  # "\\ No newline at end of file"
                pass
            else:  # 문맥 줄 (빈 줄 포함)
                new_line += 1
                old_left -= 1
                new_left -= 1
            continue
        if line.startswith("diff --git "):
            current = None
        elif line.startswith("+++ "):
            target = line[4:]
            current = (
                None
                if target == "/dev/null"
                else result.setdefault(_unquote_path(target).removeprefix("b/"), set())
            )
        elif m := _HUNK_RE.match(line):
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_line = int(m.group(3))
            new_left = int(m.group(4)) if m.group(4) is not None else 1
    return result


def _locate(text: str, snippet: str) -> list[tuple[int, int]]:
    """근거가 나타나는 (시작 줄, 끝 줄) 목록. 줄 번호는 1부터."""
    file_lines = [(i, ln.strip()) for i, ln in enumerate(_lines(text), start=1) if ln.strip()]
    snip = [ln.strip() for ln in snippet.splitlines() if ln.strip()]
    if not snip:
        return []
    hits: list[tuple[int, int]] = []
    k = len(snip)
    if k == 1:
        return [(no, no) for no, ln in file_lines if snip[0] in ln]
    for i in range(len(file_lines) - k + 1):
        if all(file_lines[i + j][1] == snip[j] for j in range(k)):
            hits.append((file_lines[i][0], file_lines[i + k - 1][0]))
    return hits


def check_evidence(
    *,
    text_after: str | None,
    text_before: str | None,
    snippet: str,
    line_start: int,
    line_end: int,
    added_lines: set[int],
) -> EvidenceResult:
    """text_after: 커밋 시점 파일 내용, text_before: diff 기준(직전) 파일 내용."""
    if text_after is None:
        # 이 커밋에서 삭제된 파일이면 삭제 전 내용에서 찾는다. 삭제 자체가 변경이므로 in_diff=True.
        if text_before is None:
            return EvidenceResult("file_missing")
        hits = _locate(text_before, snippet)
        if not hits:
            return EvidenceResult("not_found")
        start, end = _pick(hits, line_start, line_end)
        status = "verified" if _overlaps(start, end, line_start, line_end) else "location_mismatch"
        return EvidenceResult(status, start, end, in_diff=True)

    hits = _locate(text_after, snippet)
    if not hits:
        return EvidenceResult("not_found")
    start, end = _pick(hits, line_start, line_end)
    status = "verified" if _overlaps(start, end, line_start, line_end) else "location_mismatch"
    in_diff = any(n in added_lines for n in range(start, end + 1))
    return EvidenceResult(status, start, end, in_diff)


def _overlaps(a1: int, a2: int, b1: int, b2: int) -> bool:
    return a1 <= b2 and b1 <= a2


def _pick(hits: list[tuple[int, int]], line_start: int, line_end: int) -> tuple[int, int]:
    """지정 범위와 겹치는 위치를 우선하고, 없으면 지정 위치에서 가장 가까운 것."""
    for h in hits:
        if _overlaps(h[0], h[1], line_start, line_end):
            return h
    return min(hits, key=lambda h: abs(h[0] - line_start))
