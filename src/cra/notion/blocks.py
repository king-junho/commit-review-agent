"""회고 Markdown(render_md 출력) → Notion 블록.

로컬 회고와 Notion 회고가 같은 내용이 되도록 render_md의 출력만 변환한다(지원 문법은 render_md가 쓰는 것뿐).
- `## / ###` 제목, `- ` 목록(들여쓴 하위 목록은 한 단계 자식으로), ``` 코드, `>` 인용, `---` 구분선, 문단
- 인라인: **굵게**, `코드`, _기울임_
- Notion 제한: text 2000자, rich_text 100개, 블록 자식 100개. 넘으면 자르고 "(생략, 로컬 회고 참조)"를 붙인다.

페이지 구조
  ✍️ 개발자 메모 (heading)      ← 최초 생성 때만 만들고 이후 건드리지 않음
  (안내 문단)
  ───
  🤖 자동 생성 영역 (cra)       ← anchor. 이 바로 뒤에 컨테이너를 둔다
  ▸ 🤖 cra 자동 회고 · 시각     ← 컨테이너 toggle. 갱신 때 통째로 삭제 후 다시 만든다
"""

from __future__ import annotations

import json
import re

TEXT_LIMIT = 2000
RICH_TEXT_LIMIT = 100
CHILDREN_LIMIT = 100
CODE_CHAR_LIMIT = 8000
OMITTED = " …(생략, 로컬 회고 참조)"

MEMO_HEADING = "✍️ 개발자 메모"
MEMO_HINT = "이 영역은 cra가 수정하지 않습니다. 자유롭게 작성하세요. 아래 자동 생성 영역의 토글은 동기화 때 교체됩니다."
ANCHOR_TEXT = "🤖 자동 생성 영역 (cra)"
CONTAINER_PREFIX = "🤖 cra 자동 회고"

_INLINE_RE = re.compile(r"(\*\*[^*\n]+\*\*|`[^`\n]+`|(?<!\w)_[^_\n]+_(?!\w))")


def _chunks(text: str, size: int = TEXT_LIMIT) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


def rich_text(text: str) -> list[dict]:
    items: list[dict] = []
    for token in _INLINE_RE.split(text):
        if not token:
            continue
        ann = {}
        if token.startswith("**") and token.endswith("**") and len(token) > 4:
            token, ann = token[2:-2], {"bold": True}
        elif token.startswith("`") and token.endswith("`") and len(token) > 2:
            token, ann = token[1:-1], {"code": True}
        elif token.startswith("_") and token.endswith("_") and len(token) > 2:
            token, ann = token[1:-1], {"italic": True}
        for part in _chunks(token):
            item = {"type": "text", "text": {"content": part}}
            if ann:
                item["annotations"] = ann
            items.append(item)
    if len(items) > RICH_TEXT_LIMIT:
        items = items[: RICH_TEXT_LIMIT - 1] + [{"type": "text", "text": {"content": OMITTED}}]
    return items


def plain(block: dict) -> str:
    """블록의 표시 텍스트 (API 응답의 plain_text 또는 요청용 content)."""
    body = block.get(block.get("type", ""), {})
    return "".join(
        r.get("plain_text") or r.get("text", {}).get("content", "") for r in body.get("rich_text", [])
    )


def _block(kind: str, text: str, **extra) -> dict:
    return {"object": "block", "type": kind, kind: {"rich_text": rich_text(text), **extra}}


def heading(level: int, text: str) -> dict:
    return _block(f"heading_{level}", text)


def paragraph(text: str) -> dict:
    return _block("paragraph", text)


def divider() -> dict:
    return {"object": "block", "type": "divider", "divider": {}}


def code(text: str) -> dict:
    if len(text) > CODE_CHAR_LIMIT:
        text = text[:CODE_CHAR_LIMIT] + "\n" + OMITTED.strip()
    parts = [{"type": "text", "text": {"content": c}} for c in _chunks(text)]
    return {"object": "block", "type": "code", "code": {"rich_text": parts, "language": "plain text"}}


def toggle(text: str) -> dict:
    return _block("toggle", text)


def page_skeleton() -> list[dict]:
    return [heading(2, MEMO_HEADING), paragraph(MEMO_HINT), divider(), heading(2, ANCHOR_TEXT)]


def container_title(generated_at: str) -> str:
    return f"{CONTAINER_PREFIX} · {generated_at}"


def is_anchor(block: dict) -> bool:
    return block.get("type") == "heading_2" and plain(block).strip() == ANCHOR_TEXT


def is_container(block: dict) -> bool:
    return block.get("type") == "toggle" and plain(block).startswith(CONTAINER_PREFIX)


def markdown_to_blocks(md: str) -> list[dict]:
    """render_md 출력 → 블록 목록 (최상위 블록 + 한 단계 자식). 첫 `# ` 제목은 페이지 제목이므로 뺀다."""
    blocks: list[dict] = []
    last_bullet: dict | None = None
    lines = md.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if m := re.match(r"^(`{3,})", stripped):
            fence = m.group(1)
            body = []
            i += 1
            while i < len(lines) and lines[i].strip() != fence:
                body.append(lines[i])
                i += 1
            blocks.append(code("\n".join(body)))
            last_bullet = None
        elif not stripped:
            pass
        elif line.startswith("# "):
            last_bullet = None
        elif line.startswith("### "):
            blocks.append(heading(3, line[4:]))
            last_bullet = None
        elif line.startswith("## "):
            blocks.append(heading(2, line[3:]))
            last_bullet = None
        elif stripped == "---":
            blocks.append(divider())
            last_bullet = None
        elif line.startswith("> "):
            blocks.append(_block("quote", line[2:]))
            last_bullet = None
        elif line.startswith("- "):
            last_bullet = _block("bulleted_list_item", line[2:])
            blocks.append(last_bullet)
        elif re.match(r"^ {2,}- ", line) and last_bullet is not None:
            depth = (len(line) - len(line.lstrip(" "))) // 2
            text = ("· " * (depth - 1)) + line.lstrip(" ")[2:]  # 2단계 이상은 들여쓰기 표시로 평탄화
            children = last_bullet["bulleted_list_item"].setdefault("children", [])
            if len(children) < CHILDREN_LIMIT - 1:
                children.append(_block("bulleted_list_item", text))
            elif len(children) == CHILDREN_LIMIT - 1:
                children.append(paragraph(OMITTED.strip()))
        else:
            blocks.append(paragraph(stripped))
            last_bullet = None
        i += 1
    return blocks


MAX_PAYLOAD_BYTES = 400_000  # Notion 제한 500KB보다 여유 있게


def batches(blocks: list[dict], size: int = CHILDREN_LIMIT) -> list[list[dict]]:
    """한 요청에 블록 100개 이하, 자식 포함 1000개 미만, 약 400KB 이하가 되도록 나눈다."""
    out: list[list[dict]] = []
    cur: list[dict] = []
    weight = nbytes = 0
    for b in blocks:
        w = 1 + len(b.get(b["type"], {}).get("children", []))
        n = len(json.dumps(b, ensure_ascii=False).encode())
        if cur and (len(cur) >= size or weight + w > 900 or nbytes + n > MAX_PAYLOAD_BYTES):
            out.append(cur)
            cur, weight, nbytes = [], 0, 0
        cur.append(b)
        weight += w
        nbytes += n
    if cur:
        out.append(cur)
    return out
