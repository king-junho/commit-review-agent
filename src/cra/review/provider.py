"""리뷰 provider 인터페이스, 오류 종류, 응답 검증.

provider는 프롬프트를 받아 "응답 원문 문자열"만 돌려준다. 파싱·검증은 `parse_response`가 한곳에서 하므로
어떤 provider든 같은 기준으로 거부된다. 원문은 DB에 보관해 AI 재호출 없이 재검증할 수 있다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from cra.review.models import ReviewResponse


class InvalidResponseError(Exception):
    """AI 응답이 JSON이 아니거나 스키마를 따르지 않는다. (응답 원문은 저장한다)"""


class ProviderError(Exception):
    """provider 호출 실패. 응답이 없으므로 review_run을 만들지 않는다."""


class QuotaExceededError(ProviderError):
    """구독 사용 한도 초과. 기다리면 회복된다."""

    def __init__(self, message: str, reset_at: datetime | None):
        super().__init__(message)
        self.reset_at = reset_at  # 응답에서 읽은 리셋 시각 (없으면 None → 백오프)


class AuthRequiredError(ProviderError):
    """미로그인·로그인 만료·구독이 아닌 인증. 기다려도 해결되지 않는다."""


@dataclass(frozen=True)
class RawReview:
    provider: str
    model: str | None
    text: str


class ReviewProvider(Protocol):
    name: str

    def review(self, prompt: str) -> RawReview: ...


class FixtureProvider:
    """미리 준비한 JSON 파일을 응답으로 돌려준다. 실제 AI를 호출하지 않는다."""

    name = "fixture"

    def __init__(self, path: Path):
        self.path = path

    def review(self, prompt: str) -> RawReview:
        return RawReview(self.name, None, self.path.read_text(encoding="utf-8"))


def parse_response(text: str) -> ReviewResponse:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise InvalidResponseError(f"JSON이 아닙니다: {e.msg} (줄 {e.lineno})") from e
    try:
        return ReviewResponse.model_validate(data)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['msg']}" for err in e.errors()
        )
        raise InvalidResponseError(f"스키마 위반: {problems}") from e
