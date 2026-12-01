"""Notion 공식 REST API 클라이언트 (httpx 직접 호출, Notion-Version 2026-03-11).

재시도 규칙
- 429/529(rate_limited, service_overload): 요청이 처리되지 않았으므로 `Retry-After`(최대 60초)만큼 기다렸다 재시도.
- 409(conflict_error): 저장되지 않았으므로 재시도.
- 읽기·삭제(GET/DELETE): 네트워크 오류, 5xx도 백오프 재시도(멱등).
- 생성·추가(POST/PATCH): 네트워크 오류나 5xx면 처리됐는지 알 수 없다. 재시도하면 중복될 수 있으므로
  `NotionUncertainError`를 던진다. 호출자(sync)가 기존 생성 여부를 확인한 뒤 다시 시도한다.
- 401/403/404/400은 재시도하지 않는다.

토큰은 요청 헤더에만 쓰고 예외 메시지·repr에 넣지 않는다.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator

import httpx

from cra.config import redact

NOTION_VERSION = "2026-03-11"
BASE_URL = "https://api.notion.com/v1"
MAX_RETRY_AFTER = 60.0


class NotionError(Exception):
    def __init__(self, message: str, *, status: int | None = None, code: str | None = None):
        super().__init__(redact(message))
        self.status = status
        self.code = code


class NotionAuthError(NotionError):
    """401: 토큰이 없거나 잘못됨."""


class NotionAccessError(NotionError):
    """403/404: integration이 해당 페이지에 연결되지 않았거나 페이지가 없음."""


class NotionRequestError(NotionError):
    """400: 요청 형식 오류(본문이 너무 김 등). 재시도해도 같다."""


class NotionRateLimitError(NotionError):
    """429/529가 재시도 한도를 넘김. 나중에 다시 시도하면 된다."""


class NotionTransientError(NotionError):
    """읽기 요청의 일시 오류가 재시도 한도를 넘김."""


class NotionUncertainError(NotionError):
    """생성·추가 요청의 응답을 받지 못함. 실제로 처리됐을 수 있다."""


ACCESS_HINT = (
    "Notion 페이지 메뉴(···) → Connections에서 이 integration을 추가했는지, "
    "NOTION_PARENT_PAGE_ID가 맞는지 확인하세요."
)
AUTH_HINT = "NOTION_TOKEN이 올바른지 확인하세요 (https://www.notion.so/profile/integrations)."


class NotionClient:
    def __init__(
        self,
        token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        base_url: str = BASE_URL,
        max_retries: int = 5,
        timeout: float = 30.0,
        min_interval: float = 0.35,  # 평균 약 3회/초 이하로 보낸다
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not token:
            raise NotionAuthError("NOTION_TOKEN이 설정되지 않았습니다. " + AUTH_HINT)
        self._http = httpx.Client(
            base_url=base_url,
            transport=transport,
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {token}",
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
            },
        )
        self.max_retries = max_retries
        self.min_interval = min_interval
        self._sleep = sleep
        self._clock = clock
        self._last = None
        self.request_count = 0

    def __repr__(self) -> str:
        return f"NotionClient(version={NOTION_VERSION})"

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------ 저수준

    def _throttle(self) -> None:
        if self._last is not None and self.min_interval > 0:
            wait = self.min_interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()

    def request(
        self, method: str, path: str, *, json: dict | None = None, params: dict | None = None
    ) -> dict:
        idempotent = method in ("GET", "DELETE")
        attempt = 0
        while True:
            attempt += 1
            self._throttle()
            self.request_count += 1
            try:
                resp = self._http.request(method, path, json=json, params=params)
            except httpx.TransportError as e:
                if not idempotent:
                    raise NotionUncertainError(
                        f"{method} {path} 응답을 받지 못했습니다: {type(e).__name__}"
                    ) from e
                if attempt > self.max_retries:
                    raise NotionTransientError(f"{method} {path} 네트워크 오류: {type(e).__name__}") from e
                self._sleep(min(2**attempt, 30))
                continue

            if resp.status_code < 300:
                return resp.json() if resp.content else {}

            body = _error_body(resp)
            code, message = body.get("code"), body.get("message") or resp.text[:300]
            status = resp.status_code
            if status in (429, 529):
                if attempt > self.max_retries:
                    raise NotionRateLimitError(
                        f"요청 제한이 계속됩니다 ({code}). 잠시 뒤 다시 시도하세요.", status=status, code=code
                    )
                self._sleep(_retry_after(resp, body, attempt))
                continue
            if status == 409 and attempt <= self.max_retries:
                self._sleep(min(2**attempt, 30))
                continue
            if status == 401:
                raise NotionAuthError(f"인증 실패 ({code}): {message}. {AUTH_HINT}", status=status, code=code)
            if status in (403, 404):
                raise NotionAccessError(
                    f"접근 불가 ({code}): {message}. {ACCESS_HINT}", status=status, code=code
                )
            if status == 400:
                raise NotionRequestError(f"요청 오류 ({code}): {message}", status=status, code=code)
            if status >= 500:
                if not idempotent:
                    raise NotionUncertainError(
                        f"{method} {path} 서버 오류 {status}: 처리 여부를 알 수 없습니다",
                        status=status,
                        code=code,
                    )
                if attempt <= self.max_retries:
                    self._sleep(min(2**attempt, 30))
                    continue
                raise NotionTransientError(f"서버 오류 {status} ({code})", status=status, code=code)
            raise NotionError(f"예상하지 못한 응답 {status} ({code}): {message}", status=status, code=code)

    # ------------------------------------------------------------ API

    def retrieve_page(self, page_id: str) -> dict:
        return self.request("GET", f"/pages/{page_id}")

    def create_page(self, parent_page_id: str, title: str, children: list[dict]) -> dict:
        return self.request(
            "POST",
            "/pages",
            json={
                "parent": {"type": "page_id", "page_id": parent_page_id},
                "properties": {"title": {"title": [{"type": "text", "text": {"content": title[:2000]}}]}},
                "children": children[:100],
            },
        )

    def list_children(self, block_id: str) -> Iterator[dict]:
        cursor = None
        while True:
            params = {"page_size": 100}
            if cursor:
                params["start_cursor"] = cursor
            data = self.request("GET", f"/blocks/{block_id}/children", params=params)
            yield from data.get("results", [])
            if not data.get("has_more"):
                return
            cursor = data.get("next_cursor")

    def append_children(self, block_id: str, children: list[dict], *, after: str | None = None) -> list[dict]:
        if not 0 < len(children) <= 100:
            raise ValueError("한 번에 1~100개 블록만 추가할 수 있습니다")
        body: dict = {"children": children}
        if after:
            body["position"] = {"type": "after_block", "after_block": {"id": after}}
        return self.request("PATCH", f"/blocks/{block_id}/children", json=body).get("results", [])

    def delete_block(self, block_id: str) -> None:
        try:
            self.request("DELETE", f"/blocks/{block_id}")
        except NotionAccessError as e:
            if e.status != 404:  # 이미 없으면 삭제된 것으로 본다
                raise


def _error_body(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _retry_after(resp: httpx.Response, body: dict, attempt: int) -> float:
    raw = resp.headers.get("Retry-After") or (body.get("additional_data") or {}).get("retry_after")
    try:
        return min(max(float(raw), 0.5), MAX_RETRY_AFTER)
    except (TypeError, ValueError):
        return min(2.0**attempt, MAX_RETRY_AFTER)
