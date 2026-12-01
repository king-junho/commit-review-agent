from __future__ import annotations

import json

import httpx
import pytest
from typer.testing import CliRunner

from cra import cli, commits, db, feedback, tasks
from cra.git_collect import collect_commit
from cra.notion import blocks as nb
from cra.notion.client import (
    NotionAccessError,
    NotionAuthError,
    NotionClient,
    NotionRateLimitError,
    NotionTransientError,
    NotionUncertainError,
)
from cra.notion.sync import PageMissingError, get_state, sync_task, tasks_needing_sync
from cra.review import store
from cra.review.provider import RawReview
from tests.fake_notion import TOKEN, FakeNotion

PARENT = "0123456789abcdef0123456789abcdef"
FINDING = {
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


class Stub:
    name = "stub"

    def __init__(self, text):
        self.text = text

    def review(self, prompt):
        return RawReview("stub", "m", self.text)


@pytest.fixture
def fake():
    return FakeNotion(PARENT)


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def client(fake, sleeps):
    c = NotionClient(TOKEN, transport=fake.transport(), min_interval=0, sleep=sleeps.append)
    yield c
    c.close()


@pytest.fixture
def conn(tmp_path, repo):
    c = db.connect(tmp_path / "t.db")
    t = tasks.add_task(c, "노션 테스트", "목적", "기대")
    tasks.start_task(c, repo.path.resolve(), t.id)
    repo.write("a.py", "x = 1\n")
    repo.commit("feat: a")
    info = collect_commit(repo.path)
    saved = commits.save_commit(c, info)
    tasks.auto_link_commit(c, saved.commit_id, newly_collected=True)
    store.run_review(c, Stub(json.dumps({"summary": "요약", "findings": [FINDING]})), saved.commit_id, info)
    yield c
    c.close()


def containers(fake, page_id):
    return [b for b in fake.page_blocks(page_id) if nb.is_container(b)]


# ------------------------------------------------------------ 생성·갱신·중복 방지


def test_first_sync_creates_page_with_marker_and_sections(conn, client, fake):
    r = sync_task(conn, client, 1, PARENT, generated_at="T1")
    assert r.status == "created"
    (page,) = fake.child_pages()
    assert page["child_page"]["title"] == "[CRA-1] 노션 테스트"
    top = [nb.plain(b) for b in fake.page_blocks(r.page_id)]
    assert top[:2] == [nb.MEMO_HEADING, nb.MEMO_HINT]
    assert top[3] == nb.ANCHOR_TEXT and top[4].startswith(nb.CONTAINER_PREFIX)
    body = "\n".join(fake.texts(containers(fake, r.page_id)[0]["id"]))
    for needle in ("1. 작업 목적과 기대 동작", "F-1", "x = 1", "7. 남아 있는 문제와 다음 행동", "기록 없음"):
        assert needle in body
    st = get_state(conn, 1)
    assert (st["state"], st["page_id"], st["page_url"]) == ("synced", r.page_id, r.page_url)


def test_unchanged_content_skips_body_requests(conn, client, fake):
    sync_task(conn, client, 1, PARENT)
    fake.log.clear()
    r = sync_task(conn, client, 1, PARENT)
    assert r.status == "unchanged"
    assert fake.log == [("GET", f"/pages/{r.page_id}")]  # 페이지 존재 확인만


def test_update_replaces_only_container_and_keeps_user_content(conn, client, fake):
    r = sync_task(conn, client, 1, PARENT)
    blocks = fake.page_blocks(r.page_id)
    fake.user_writes(r.page_id, "내가 쓴 메모", after=blocks[1]["id"])
    fake.user_writes(r.page_id, "페이지 끝 메모")
    feedback.decide(conn, 1, "defer", "다음 작업에서")

    r2 = sync_task(conn, client, 1, PARENT)
    assert r2.status == "updated" and r2.page_id == r.page_id
    texts = [nb.plain(b) for b in fake.page_blocks(r.page_id)]
    assert "내가 쓴 메모" in texts and "페이지 끝 메모" in texts
    assert len(containers(fake, r.page_id)) == 1
    assert "다음 작업에서" in "\n".join(fake.texts(containers(fake, r.page_id)[0]["id"]))
    assert len(fake.child_pages()) == 1


def test_lost_create_response_does_not_duplicate_page(conn, client, fake):
    fake.fail("POST", r"^/pages$", "drop_after")  # 생성은 됐지만 응답을 못 받음
    with pytest.raises(NotionUncertainError):
        sync_task(conn, client, 1, PARENT)
    assert get_state(conn, 1)["state"] == "creating"
    assert len(fake.child_pages()) == 1

    r = sync_task(conn, client, 1, PARENT)
    assert r.status == "updated"  # 기존 페이지를 찾아서 사용
    assert len(fake.child_pages()) == 1
    assert get_state(conn, 1)["state"] == "synced"


def test_create_failed_before_processing_then_retry_creates_once(conn, client, fake):
    fake.fail("POST", r"^/pages$", "drop_before")
    with pytest.raises(NotionUncertainError):
        sync_task(conn, client, 1, PARENT)
    assert fake.child_pages() == []
    assert sync_task(conn, client, 1, PARENT).status == "created"
    assert len(fake.child_pages()) == 1


def test_interrupted_body_append_does_not_duplicate_content(conn, client, fake):
    r = sync_task(conn, client, 1, PARENT)
    feedback.decide(conn, 1, "adopt", None)
    fake.fail("PATCH", r"^/blocks/.+/children$", "drop_after")  # 새 컨테이너 추가 응답 유실
    with pytest.raises(NotionUncertainError):
        sync_task(conn, client, 1, PARENT)
    assert get_state(conn, 1)["state"] == "failed"
    sync_task(conn, client, 1, PARENT)
    assert len(containers(fake, r.page_id)) == 1
    body = fake.texts(containers(fake, r.page_id)[0]["id"])
    assert sum("1. 작업 목적과 기대 동작" in t for t in body) == 1


def test_local_state_lost_finds_existing_page(conn, client, fake, tmp_path):
    sync_task(conn, client, 1, PARENT)
    with conn:
        conn.execute("DELETE FROM notion_sync")
    assert sync_task(conn, client, 1, PARENT).status == "updated"
    assert len(fake.child_pages()) == 1


def test_trashed_page_requires_recreate(conn, client, fake):
    r = sync_task(conn, client, 1, PARENT)
    fake._remove(r.page_id)
    with pytest.raises(PageMissingError):
        sync_task(conn, client, 1, PARENT)
    assert get_state(conn, 1)["state"] == "page_missing"
    r2 = sync_task(conn, client, 1, PARENT, recreate=True)
    assert r2.status == "created" and r2.page_id != r.page_id


def test_anchor_deleted_by_user_is_restored(conn, client, fake):
    r = sync_task(conn, client, 1, PARENT)
    anchor = next(b for b in fake.page_blocks(r.page_id) if nb.is_anchor(b))
    fake._remove(anchor["id"])
    sync_task(conn, client, 1, PARENT, force=True)
    assert any(nb.is_anchor(b) for b in fake.page_blocks(r.page_id))
    assert len(containers(fake, r.page_id)) == 1


# ------------------------------------------------------------ 오류·요청 제한


def test_rate_limit_waits_retry_after(conn, client, fake, sleeps):
    fake.fail("POST", r"^/pages$", (429, {"Retry-After": "2"}))
    assert sync_task(conn, client, 1, PARENT).status == "created"
    assert 2.0 in sleeps


def test_rate_limit_exhausted(fake, sleeps):
    c = NotionClient(TOKEN, transport=fake.transport(), min_interval=0, sleep=sleeps.append, max_retries=2)
    for _ in range(3):
        fake.fail("GET", r"^/pages/", (429, {"Retry-After": "999"}))
    with pytest.raises(NotionRateLimitError):
        c.retrieve_page(PARENT)
    assert sleeps == [60.0, 60.0]  # Retry-After 상한


def test_auth_error_keeps_local_data_and_hides_token(conn, fake, sleeps):
    bad = NotionClient(
        "ntn_wrongtoken_zzzzzzzzzzzz", transport=fake.transport(), min_interval=0, sleep=sleeps.append
    )
    with pytest.raises(NotionAuthError) as e:
        sync_task(conn, bad, 1, PARENT)
    st = get_state(conn, 1)
    assert st["state"] == "failed" and "NotionAuthError" in st["last_error"]
    for text in (str(e.value), st["last_error"], repr(bad)):
        assert "ntn_wrongtoken" not in text and TOKEN not in text
    assert conn.execute("SELECT COUNT(*) FROM finding").fetchone()[0] == 1  # 로컬 분석 결과 유지


def test_access_error_has_connection_hint(conn, client, fake):
    fake.fail("GET", r"^/blocks/.+/children$", 403)
    with pytest.raises(NotionAccessError, match="Connections"):
        sync_task(conn, client, 1, PARENT)


def test_server_error_policy_by_method(fake, sleeps):
    c = NotionClient(TOKEN, transport=fake.transport(), min_interval=0, sleep=sleeps.append, max_retries=2)
    fake.fail("GET", r"^/pages/", 500)
    assert c.retrieve_page(PARENT)["id"] == PARENT  # 읽기는 재시도
    fake.fail("POST", r"^/pages$", 500)
    with pytest.raises(NotionUncertainError):  # 쓰기는 재시도하지 않음
        c.create_page(PARENT, "x", [])
    assert sum(1 for m, p in fake.log if m == "POST") == 1
    for _ in range(3):
        fake.fail("GET", r"^/pages/", 503)
    with pytest.raises(NotionTransientError):
        c.retrieve_page(PARENT)


def test_conflict_is_retried(fake, sleeps):
    c = NotionClient(TOKEN, transport=fake.transport(), min_interval=0, sleep=sleeps.append)
    fake.fail("PATCH", r"children$", 409)
    assert c.append_children(PARENT, [nb.paragraph("x")])


def test_missing_token_rejected():
    with pytest.raises(NotionAuthError):
        NotionClient("")


def test_throttle_spaces_requests(fake):
    naps = []
    t = [0.0]
    c = NotionClient(
        TOKEN, transport=fake.transport(), min_interval=0.35, sleep=naps.append, clock=lambda: t[0]
    )
    c.retrieve_page(PARENT)
    c.retrieve_page(PARENT)
    assert naps == [0.35]


# ------------------------------------------------------------ 긴 문서


def test_long_document_is_split_within_limits(conn, client, fake, repo):
    long_evidence = "\n".join(f"line_{i} = {'v' * 80}" for i in range(400))  # 3만 자 이상
    repo.write("b.py", long_evidence + "\n")
    repo.commit("feat: b")
    info = collect_commit(repo.path)
    saved = commits.save_commit(conn, info)
    tasks.auto_link_commit(conn, saved.commit_id, newly_collected=True)
    many = [
        dict(
            FINDING,
            file_path="b.py",
            line_start=i + 1,
            line_end=i + 1,
            evidence=f"line_{i} = {'v' * 80}",
            problem=f"문제 {i} " + "설명 " * 500,
        )
        for i in range(60)
    ]
    many.append(dict(FINDING, file_path="b.py", line_start=1, line_end=400, evidence=long_evidence))
    store.run_review(conn, Stub(json.dumps({"summary": "긴 요약", "findings": many})), saved.commit_id, info)

    r = sync_task(conn, client, 1, PARENT)
    assert fake.max_children_per_request <= 100
    patches = [p for m, p in fake.log if m == "PATCH"]
    assert len(patches) > 2  # 컨테이너 + 본문 여러 번
    body = "\n".join(fake.texts(containers(fake, r.page_id)[0]["id"]))
    assert "F-61" in body and "생략, 로컬 회고 참조" in body


def test_markdown_to_blocks_subset():
    md = "# 제목은 제외\n## 섹션\n- 항목 **굵게** `코드` _기록 없음_\n  - 자식\n    - 손자\n```\ncode line\n```\n> 인용\n---\n문단 file_path_name"
    bl = nb.markdown_to_blocks(md)
    assert [b["type"] for b in bl] == [
        "heading_2",
        "bulleted_list_item",
        "code",
        "quote",
        "divider",
        "paragraph",
    ]
    rt = bl[1]["bulleted_list_item"]["rich_text"]
    assert {"bold": True} in [r.get("annotations") for r in rt] and {"code": True} in [
        r.get("annotations") for r in rt
    ]
    kids = bl[1]["bulleted_list_item"]["children"]
    assert [nb.plain(k) for k in kids] == ["자식", "· 손자"]
    assert "annotations" not in bl[-1]["paragraph"]["rich_text"][0]  # 식별자 속 _는 기울임 아님


def test_rich_text_chunking():
    rt = nb.rich_text("a" * 4500)
    assert [len(r["text"]["content"]) for r in rt] == [2000, 2000, 500]
    many = nb.rich_text(" ".join(f"**b{i}**" for i in range(150)))
    assert len(many) == 100 and "생략" in many[-1]["text"]["content"]


# ------------------------------------------------------------ 대상 선택·CLI


def test_tasks_needing_sync(conn, client):
    assert tasks_needing_sync(conn) == [1]
    sync_task(conn, client, 1, PARENT)
    assert tasks_needing_sync(conn) == []
    feedback.judge(conn, 1, "valid", None)
    assert tasks_needing_sync(conn) == [1]


runner = CliRunner()


def test_cli_notion_sync_and_status(repo, cra_home, monkeypatch, fake):
    monkeypatch.setenv("NOTION_TOKEN", TOKEN)
    monkeypatch.setenv("NOTION_PARENT_PAGE_ID", PARENT)
    monkeypatch.setattr(
        cli,
        "_notion_client",
        lambda: (
            NotionClient(TOKEN, transport=fake.transport(), min_interval=0, sleep=lambda s: None),
            PARENT,
        ),
    )
    runner.invoke(cli.app, ["task", "add", "t", "-g", "g", "-e", "e"])
    r = runner.invoke(cli.app, ["notion", "sync", "CRA-1"])
    assert r.exit_code == 0, r.output
    assert "생성" in r.output and (cra_home / "retros" / "CRA-1.md").exists()
    assert "동기화할 작업이 없습니다" in runner.invoke(cli.app, ["notion", "sync", "--all"]).output
    s = runner.invoke(cli.app, ["notion", "status"])
    assert "synced" in s.output and "notion.so" in s.output

    fake.fail("GET", r"^/pages/", 403)
    r = runner.invoke(cli.app, ["notion", "sync", "CRA-1"])
    assert r.exit_code == 4 and "로컬 회고와 분석 결과는 그대로" in r.output
    assert "오류: NotionAccessError" in runner.invoke(cli.app, ["notion", "status"]).output


def test_cli_requires_config(cra_home, monkeypatch):
    r = runner.invoke(cli.app, ["notion", "sync", "CRA-1"])
    assert r.exit_code == 2 and "NOTION_PARENT_PAGE_ID" in r.output


def test_httpx_transport_error_type_is_reported_without_url_secret(fake, sleeps):
    c = NotionClient(TOKEN, transport=fake.transport(), min_interval=0, sleep=sleeps.append, max_retries=1)
    fake.fail("GET", r"^/pages/", "drop_before")
    fake.fail("GET", r"^/pages/", "drop_before")
    with pytest.raises(NotionTransientError) as e:
        c.retrieve_page(PARENT)
    assert "ConnectError" in str(e.value)
    assert isinstance(e.value.__cause__, httpx.ConnectError)
