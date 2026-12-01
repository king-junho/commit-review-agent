"""작업 회고 → Notion 페이지 동기화. AI를 호출하지 않는다.

멱등성
- 페이지: 제목 앞 마커 `[CRA-n]`. 생성 요청 전에 로컬 상태를 `creating`으로 저장하고, 페이지 ID가 없으면
  부모 페이지의 child_page 목록에서 마커로 먼저 찾는다. 생성 응답을 못 받았어도 다음 시도에서 중복 생성하지 않는다.
- 본문: 자동 생성 영역의 toggle 컨테이너만 교체한다. 교체 전에 페이지에 남은 cra 컨테이너를 모두 지우므로,
  추가 요청이 중간에 끊겨도 다음 시도에서 본문이 중복되지 않는다. 사용자가 쓴 블록은 건드리지 않는다.
- 내용 해시(`content_key`)가 마지막 반영분과 같으면 본문 요청을 보내지 않는다.

실패해도 로컬 회고·분석 결과는 그대로 두고, 상태와 마스킹된 오류만 `notion_sync`에 남긴다.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from cra.notion import blocks as nb
from cra.notion.client import NotionAccessError, NotionClient, NotionError, NotionUncertainError
from cra.retro.builder import build_retro
from cra.retro.render_md import render_markdown


class PageMissingError(NotionError):
    """연결된 회고 페이지가 휴지통에 있거나 사라짐."""


@dataclass(frozen=True)
class SyncResult:
    status: str  # created, updated, unchanged
    page_id: str
    page_url: str | None
    requests: int
    markdown: str


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


def get_state(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM notion_sync WHERE task_id = ?", (task_id,)).fetchone()


def _save(conn: sqlite3.Connection, task_id: int, marker: str, **fields) -> None:
    fields["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    with conn:
        conn.execute(
            "INSERT INTO notion_sync(task_id, marker, state) VALUES (?, ?, 'creating') "
            "ON CONFLICT(task_id) DO NOTHING",
            (task_id, marker),
        )
        sets = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE notion_sync SET {sets} WHERE task_id = ?", (*fields.values(), task_id))


def find_page_by_marker(client: NotionClient, parent_id: str, marker: str) -> str | None:
    """부모 페이지 바로 아래에서 마커로 시작하는 회고 페이지를 찾는다. 여러 개면 가장 먼저 만든 것."""
    hits = []
    for b in client.list_children(parent_id):
        if b.get("type") != "child_page" or b.get("in_trash"):
            continue
        title = (b.get("child_page") or {}).get("title", "")
        if title == marker or title.startswith(marker + " "):
            hits.append(b)
    if not hits:
        return None
    return min(hits, key=lambda b: b.get("created_time", ""))["id"]


def sync_task(
    conn: sqlite3.Connection,
    client: NotionClient,
    task_id: int,
    parent_id: str,
    *,
    force: bool = False,
    recreate: bool = False,
    generated_at: str | None = None,
) -> SyncResult:
    retro = build_retro(conn, task_id)
    marker = f"[{retro.task.key}]"
    shown_at = generated_at or datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    md = render_markdown(retro, generated_at=shown_at)
    key = retro.content_key()
    start = client.request_count
    st = get_state(conn, task_id)
    _save(conn, task_id, marker, attempts=(st["attempts"] if st else 0) + 1)

    try:
        page_id, page_url, created = _ensure_page(
            conn, client, task_id, marker, retro.task.title, parent_id, recreate
        )
        st = get_state(conn, task_id)
        if not (created or force) and st["content_key"] == key and st["container_block_id"]:
            _save(conn, task_id, marker, state="synced", last_error=None)
            return SyncResult("unchanged", page_id, page_url, client.request_count - start, md)

        _replace_container(conn, client, task_id, marker, page_id, nb.container_title(shown_at), md)
        _save(conn, task_id, marker, state="synced", content_key=key, last_synced_at=_now(), last_error=None)
        return SyncResult(
            "created" if created else "updated", page_id, page_url, client.request_count - start, md
        )
    except NotionError as e:
        st = get_state(conn, task_id)
        # 생성 요청의 응답 유실만 creating으로 남긴다(다음 시도에서 기존 페이지를 먼저 찾는다는 표시).
        if isinstance(e, PageMissingError):
            keep = "page_missing"
        elif isinstance(e, NotionUncertainError) and not st["page_id"]:
            keep = "creating"
        else:
            keep = "failed"
        _save(conn, task_id, marker, state=keep, last_error=f"{type(e).__name__}: {e}"[:1000])
        raise


def _ensure_page(
    conn, client: NotionClient, task_id: int, marker: str, title: str, parent_id: str, recreate: bool
) -> tuple[str, str | None, bool]:
    st = get_state(conn, task_id)
    if st["page_id"]:
        try:
            page = client.retrieve_page(st["page_id"])
        except NotionAccessError as e:
            if e.status != 404:
                raise
            page = None
        if page is not None and not page.get("in_trash"):
            return st["page_id"], page.get("url") or st["page_url"], False
        if not recreate:
            _save(conn, task_id, marker, state="page_missing")
            raise PageMissingError(
                "연결된 회고 페이지가 휴지통에 있거나 접근할 수 없습니다. 휴지통에서 복원하거나 --recreate로 새로 만드세요."
            )
        _save(
            conn,
            task_id,
            marker,
            page_id=None,
            page_url=None,
            anchor_block_id=None,
            container_block_id=None,
            content_key=None,
            state="creating",
        )

    found = find_page_by_marker(client, parent_id, marker)
    if found:
        page = client.retrieve_page(found)
        _save(
            conn,
            task_id,
            marker,
            page_id=found,
            page_url=page.get("url"),
            state="created",
            anchor_block_id=None,
            container_block_id=None,
        )
        return found, page.get("url"), False

    _save(conn, task_id, marker, state="creating")  # 요청 전에 기록 → 응답 유실 시 다음에 먼저 탐색
    page = client.create_page(parent_id, f"{marker} {title}", nb.page_skeleton())
    _save(conn, task_id, marker, page_id=page["id"], page_url=page.get("url"), state="created")
    return page["id"], page.get("url"), True


def _replace_container(
    conn, client: NotionClient, task_id: int, marker: str, page_id: str, title: str, md: str
) -> None:
    children = list(client.list_children(page_id))
    anchor = next((b["id"] for b in children if nb.is_anchor(b)), None)
    if anchor is None:  # 사용자가 지웠으면 페이지 끝에 다시 만든다
        anchor = client.append_children(page_id, [nb.heading(2, nb.ANCHOR_TEXT)])[0]["id"]
    _save(conn, task_id, marker, anchor_block_id=anchor)

    for b in children:  # 이전 컨테이너와, 끊긴 시도에서 남았을 수 있는 컨테이너를 모두 지운다
        if nb.is_container(b):
            client.delete_block(b["id"])
    _save(conn, task_id, marker, container_block_id=None)

    created = client.append_children(page_id, [nb.toggle(title)], after=anchor)
    container = next((b["id"] for b in created if nb.is_container(b)), None)
    if container is None:
        container = next(b["id"] for b in client.list_children(page_id) if nb.is_container(b))
    _save(conn, task_id, marker, container_block_id=container)

    body = [
        nb.paragraph("이 토글은 `cra notion sync` 때 통째로 교체됩니다. 직접 쓴 내용은 토글 밖에 두세요.")
    ]
    body += nb.markdown_to_blocks(md)
    for batch in nb.batches(body):
        client.append_children(container, batch)


def tasks_needing_sync(conn: sqlite3.Connection) -> list[int]:
    """동기화 기록이 없거나, 실패했거나, 회고 내용이 바뀐 작업."""
    out = []
    for (task_id,) in conn.execute("SELECT id FROM task ORDER BY id"):
        st = get_state(conn, task_id)
        if (
            st is None
            or st["state"] != "synced"
            or st["content_key"] != build_retro(conn, task_id).content_key()
        ):
            out.append(task_id)
    return out
