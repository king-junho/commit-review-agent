"""테스트용 메모리 Notion 서버 (httpx.MockTransport). 이 프로젝트가 쓰는 엔드포인트만 흉내 낸다."""

from __future__ import annotations

import itertools
import json
import re
import uuid

import httpx

TOKEN = "ntn_testtoken_abcdefghijklmnop"


def _rt_response(rich: list[dict]) -> list[dict]:
    out = []
    for r in rich:
        content = r.get("text", {}).get("content", "")
        out.append({**r, "plain_text": content})
    return out


class FakeNotion:
    def __init__(self, parent_id: str = "0123456789abcdef0123456789abcdef"):
        self.parent_id = parent_id
        self.blocks: dict[str, dict] = {}
        self.children: dict[str, list[str]] = {parent_id: []}
        self.pages: dict[str, dict] = {parent_id: {"id": parent_id, "title": "회고 모음", "in_trash": False}}
        self.failures: list[tuple[str, str, object]] = []  # (method, path 정규식, 동작)
        self.log: list[tuple[str, str]] = []
        self._clock = itertools.count()
        self.max_rich_text = 0
        self.max_children_per_request = 0

    # ------------------------------------------------------------ 실패 주입

    def fail(self, method: str, path_re: str, action) -> None:
        """action: int 상태 코드 | (상태, 헤더) | "drop_after"(처리 후 응답 유실) | "drop_before"."""
        self.failures.append((method, path_re, action))

    def _take_failure(self, method: str, path: str):
        for i, (m, p, action) in enumerate(self.failures):
            if m == method and re.search(p, path):
                del self.failures[i]
                return action
        return None

    # ------------------------------------------------------------ 상태 조회 (테스트용)

    def child_pages(self, parent: str | None = None) -> list[dict]:
        parent = parent or self.parent_id
        return [
            self.blocks[c] for c in self.children.get(parent, []) if self.blocks[c]["type"] == "child_page"
        ]

    def page_blocks(self, page_id: str) -> list[dict]:
        return [self.blocks[c] for c in self.children.get(page_id, [])]

    def texts(self, block_id: str) -> list[str]:
        out = []
        for c in self.children.get(block_id, []):
            b = self.blocks[c]
            body = b.get(b["type"], {})
            out.append("".join(r.get("plain_text", "") for r in body.get("rich_text", [])))
            out += ["  " + t for t in self.texts(c)]
        return out

    # ------------------------------------------------------------ 처리

    def _new_block(self, parent: str, req: dict) -> dict:
        bid = str(uuid.uuid4())
        kind = req["type"]
        body = dict(req.get(kind, {}))
        kids = body.pop("children", [])
        if "rich_text" in body:
            self.max_rich_text = max(self.max_rich_text, len(body["rich_text"]))
            for r in body["rich_text"]:
                assert len(r["text"]["content"]) <= 2000, "text.content 2000자 초과"
            body["rich_text"] = _rt_response(body["rich_text"])
        block = {
            "object": "block",
            "id": bid,
            "type": kind,
            kind: body,
            "in_trash": False,
            "created_time": f"2026-01-01T00:00:{next(self._clock):02d}Z",
            "has_children": bool(kids),
        }
        self.blocks[bid] = block
        self.children[bid] = []
        assert len(kids) <= 100
        for k in kids:
            assert "children" not in k.get(k["type"], {}), "요청 안의 중첩은 한 단계까지만 사용"
            self.children[bid].append(self._new_block(bid, k)["id"])
        return block

    def _remove(self, bid: str) -> None:
        b = self.blocks[bid]
        b["in_trash"] = True
        if bid in self.pages:
            self.pages[bid]["in_trash"] = True
        for lst in self.children.values():
            if bid in lst:
                lst.remove(bid)

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Notion-Version"] == "2026-03-11"
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return httpx.Response(
                401,
                json={
                    "object": "error",
                    "status": 401,
                    "code": "unauthorized",
                    "message": "API token is invalid.",
                },
            )
        method, path = request.method, request.url.path.removeprefix("/v1")
        self.log.append((method, path))
        action = self._take_failure(method, path)
        if action == "drop_before":
            raise httpx.ConnectError("boom", request=request)
        if isinstance(action, (int, tuple)):
            status, headers = action if isinstance(action, tuple) else (action, {})
            code = {
                400: "validation_error",
                403: "restricted_resource",
                404: "object_not_found",
                409: "conflict_error",
                429: "rate_limited",
                500: "internal_server_error",
            }.get(status, "x")
            return httpx.Response(
                status,
                headers=headers,
                json={"object": "error", "status": status, "code": code, "message": code},
            )
        resp = self._dispatch(method, path, request)
        if action == "drop_after":
            raise httpx.ReadTimeout("lost", request=request)
        return resp

    def _dispatch(self, method: str, path: str, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        if method == "POST" and path == "/pages":
            parent = body["parent"]["page_id"]
            if parent not in self.pages:
                return httpx.Response(
                    404, json={"object": "error", "code": "object_not_found", "message": "x"}
                )
            title = body["properties"]["title"]["title"][0]["text"]["content"]
            block = self._new_block(parent, {"type": "child_page", "child_page": {}})
            block["child_page"] = {"title": title}
            pid = block["id"]
            self.children[parent].append(pid)
            self.pages[pid] = {"id": pid, "title": title, "in_trash": False}
            for k in body.get("children", []):
                self.children[pid].append(self._new_block(pid, k)["id"])
            return httpx.Response(200, json=self._page(pid))
        if m := re.fullmatch(r"/pages/([^/]+)", path):
            pid = m.group(1)
            if method == "GET":
                if pid not in self.pages:
                    return httpx.Response(
                        404, json={"object": "error", "code": "object_not_found", "message": "x"}
                    )
                return httpx.Response(200, json=self._page(pid))
        if m := re.fullmatch(r"/blocks/([^/]+)/children", path):
            bid = m.group(1)
            if bid not in self.children or (bid in self.blocks and self.blocks[bid]["in_trash"]):
                return httpx.Response(
                    404, json={"object": "error", "code": "object_not_found", "message": "x"}
                )
            if method == "GET":
                ids = self.children[bid]
                start = int(request.url.params.get("start_cursor") or 0)
                size = int(request.url.params.get("page_size") or 100)
                page = ids[start : start + size]
                more = start + size < len(ids)
                return httpx.Response(
                    200,
                    json={
                        "object": "list",
                        "results": [self.blocks[i] for i in page],
                        "has_more": more,
                        "next_cursor": str(start + size) if more else None,
                    },
                )
            if method == "PATCH":
                kids = body["children"]
                assert 1 <= len(kids) <= 100
                self.max_children_per_request = max(self.max_children_per_request, len(kids))
                new = [self._new_block(bid, k) for k in kids]
                pos = body.get("position")
                lst = self.children[bid]
                if pos and pos["type"] == "after_block":
                    idx = lst.index(pos["after_block"]["id"]) + 1
                    lst[idx:idx] = [b["id"] for b in new]
                else:
                    lst.extend(b["id"] for b in new)
                return httpx.Response(200, json={"object": "list", "results": new})
        if m := re.fullmatch(r"/blocks/([^/]+)", path):
            bid = m.group(1)
            if method == "DELETE":
                if bid not in self.blocks or self.blocks[bid]["in_trash"]:
                    return httpx.Response(
                        404, json={"object": "error", "code": "object_not_found", "message": "x"}
                    )
                self._remove(bid)
                return httpx.Response(200, json={**self.blocks[bid], "in_trash": True})
        return httpx.Response(400, json={"object": "error", "code": "invalid_request_url", "message": path})

    def _page(self, pid: str) -> dict:
        p = self.pages[pid]
        return {
            "object": "page",
            "id": pid,
            "url": f"https://www.notion.so/{pid.replace('-', '')}",
            "in_trash": p["in_trash"],
            "properties": {"title": {"title": [{"plain_text": p["title"], "text": {"content": p["title"]}}]}},
        }

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def user_writes(self, page_id: str, text: str, after: str | None = None) -> str:
        """사용자가 페이지에 직접 문단을 쓴 상황."""
        block = self._new_block(
            page_id,
            {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": text}}]}},
        )
        lst = self.children[page_id]
        if after:
            lst.insert(lst.index(after) + 1, block["id"])
        else:
            lst.append(block["id"])
        return block["id"]
