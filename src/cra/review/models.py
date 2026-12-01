"""AI 리뷰 응답 스키마. FixtureProvider와 3단계 ClaudeCodeProvider가 같은 스키마로 검증한다.

모델이 만든 JSON을 그대로 믿지 않는다. 필드 누락, 알 수 없는 필드, 잘못된 줄 범위는 응답 전체를 거부한다.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    file_path: str = Field(min_length=1, description="저장소 루트 기준 상대 경로")
    line_start: int = Field(ge=1, description="변경 후 파일 기준 시작 줄 (1부터)")
    line_end: int = Field(ge=1, description="변경 후 파일 기준 끝 줄")
    evidence: str = Field(
        min_length=1, description="근거 코드. 변경 후 파일에 있는 그대로 인용하고 diff 기호(+/-)는 빼야 한다"
    )
    problem: str = Field(min_length=1, description="무엇이 문제인지")
    reason: str = Field(min_length=1, description="왜 문제인지")
    suggestion: str = Field(min_length=1, description="개선안")
    verification: str = Field(min_length=1, description="개선 후 확인 방법")
    severity: Literal["high", "medium", "low"]
    category: str = Field(min_length=1, description="예: bug, security, performance, readability, design")

    @field_validator("file_path")
    @classmethod
    def _relative_path(cls, v: str) -> str:
        v = v.removeprefix("./")
        if v.startswith(("/", "a/", "b/")) or ".." in v.split("/"):
            raise ValueError("저장소 기준 상대 경로여야 합니다 (절대경로, a/·b/ 접두어, .. 금지)")
        return v

    @model_validator(mode="after")
    def _line_range(self) -> Finding:
        if self.line_end < self.line_start:
            raise ValueError("line_end는 line_start보다 작을 수 없습니다")
        return self


class ReviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    summary: str = Field(min_length=1, description="변경 요약")
    findings: list[Finding] = Field(description="개선 후보. 문제가 없으면 빈 배열")


class FixCheckResponse(BaseModel):
    """AI의 수정 확인 응답. 개발자의 해결 확인이나 테스트 결과를 대신하지 않는다."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    verdict: Literal["addressed", "partially", "not_addressed", "unclear"] = Field(
        description="후속 커밋의 diff가 피드백을 다루는지에 대한 판단"
    )
    explanation: str = Field(min_length=1, description="판단 근거. diff의 어느 부분을 보고 판단했는지")
