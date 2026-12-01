"""Claude Code CLI를 headless로 실행하는 리뷰 provider (Pro 구독 전용).

- API 키 경로는 없다. 자식 프로세스 환경에서 API·외부 공급자 변수를 제거하고 `forceLoginMethod=claudeai`로 고정한다.
- `--bare`는 쓰지 않는다(OAuth를 읽지 않아 구독 로그인이 적용되지 않음).
- 도구·MCP·사용자 설정을 모두 끄고, 분석 대상 저장소 밖의 빈 작업 디렉터리에서 실행한다.
- 실패는 세 가지로 구분한다: 한도 초과(QuotaExceededError, 기다리면 회복), 인증 문제(AuthRequiredError,
  재로그인 필요), 그 밖의 실패(ProviderError).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel

from cra.config import BILLING_CONFLICT_PREFIX, BILLING_CONFLICT_VARS, redact
from cra.review.models import ReviewResponse
from cra.review.provider import AuthRequiredError, ProviderError, QuotaExceededError, RawReview

RELOGIN_HINT = "터미널에서 `claude auth login --claudeai`로 Pro 계정에 다시 로그인하세요."

DEFAULT_QUOTA_PATTERNS = (
    r"usage limit",
    r"limit (?:has been |was )?reached",
    r"rate[ _-]?limit",
    r"out of (?:extra )?usage",
    r"too many requests",
    r"(?:5-hour|weekly|session) limit",
)
DEFAULT_AUTH_PATTERNS = (
    r"not logged in",
    r"/login",
    r"invalid api key",
    r"authentication",
    r"oauth token (?:has )?expired",
    r"credentials? (?:have |has )?expired",
    r"unauthorized",
)
_UNSUPPORTED_SCHEMA_KEYS = {"minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems", "title"}


def quota_patterns(env: dict[str, str] | None = None) -> list[re.Pattern[str]]:
    """기본 패턴 + `CRA_QUOTA_PATTERNS`(정규식, `||`로 구분)."""
    env = os.environ if env is None else env
    extra = [p for p in (env.get("CRA_QUOTA_PATTERNS") or "").split("||") if p.strip()]
    return [re.compile(p, re.IGNORECASE) for p in (*DEFAULT_QUOTA_PATTERNS, *extra)]


_AUTH_RES = [re.compile(p, re.IGNORECASE) for p in DEFAULT_AUTH_PATTERNS]


def review_json_schema(model: type[BaseModel] = ReviewResponse) -> str:
    """Pydantic 스키마를 $ref 없이 펼치고, 구조화 출력이 지원하지 않을 수 있는 제약을 뺀다.

    뺀 제약(최소 길이 등)은 응답을 받은 뒤 Pydantic이 다시 검증한다.
    """
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def inline(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return inline(defs[node["$ref"].split("/")[-1]])
            return {k: inline(v) for k, v in node.items() if k not in _UNSUPPORTED_SCHEMA_KEYS}
        if isinstance(node, list):
            return [inline(v) for v in node]
        return node

    return json.dumps(inline(schema), ensure_ascii=False)


def child_env(env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if env is None else env)
    for key in list(env):
        if key in BILLING_CONFLICT_VARS or key.startswith(BILLING_CONFLICT_PREFIX):
            del env[key]
    return env


# ---------------------------------------------------------------- 리셋 시각 파싱

_MONTHS = {
    m: i
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1
    )
}
_EPOCH_RE = re.compile(r"\|(\d{10})\b")
_RELATIVE_RE = re.compile(
    r"(?:resets?|try again|retry)\s+in\s+(?:(\d+)\s*(?:hours?|hrs?|h)\b)?\s*(?:(\d+)\s*(?:minutes?|mins?|m)\b)?",
    re.IGNORECASE,
)
_CLOCK_RE = re.compile(
    r"resets?\s+(?:at\s+|on\s+)?(?:([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(?:at\s+)?)?"
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)


def parse_reset_time(message: str, now: datetime, local_tz=None) -> datetime | None:
    """한도 메시지에서 리셋 시각을 찾는다. 확실하지 않으면 None(→ 백오프)."""
    if m := _EPOCH_RE.search(message):
        return datetime.fromtimestamp(int(m.group(1)), UTC)
    if (m := _RELATIVE_RE.search(message)) and (m.group(1) or m.group(2)):
        return now + timedelta(hours=int(m.group(1) or 0), minutes=int(m.group(2) or 0))
    m = _CLOCK_RE.search(message)
    if not m or not (m.group(4) or m.group(5)):  # "resets 3"처럼 모호하면 무시
        return None
    month_s, day_s, hour_s, minute_s, ampm, tz_s = m.groups()
    tz = local_tz or datetime.now().astimezone().tzinfo
    if tz_s:
        try:
            tz = ZoneInfo(tz_s.strip())
        except (ZoneInfoNotFoundError, ValueError):
            pass
    hour, minute = int(hour_s), int(minute_s or 0)
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    local_now = now.astimezone(tz)
    if month_s:
        month = _MONTHS.get(month_s[:3].lower())
        if month is None:
            return None
        cand = local_now.replace(
            month=month, day=int(day_s), hour=hour, minute=minute, second=0, microsecond=0
        )
        if cand < local_now - timedelta(days=1):
            cand = cand.replace(year=cand.year + 1)
    else:
        cand = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if cand <= local_now:
            cand += timedelta(days=1)
    return cand.astimezone(UTC)


# ---------------------------------------------------------------- 결과 분류


def _matches(text: str, pats) -> bool:
    return any(p.search(text) for p in pats)


def classify_result(
    returncode: int, stdout: str, stderr: str, *, now: datetime, env: dict[str, str] | None = None
) -> tuple[str, str | None]:
    """`claude -p --output-format json` 결과 → (응답 JSON 텍스트, 실제 모델명). 실패면 예외."""
    qpats = quota_patterns(env)
    try:
        data = json.loads(stdout) if stdout.strip() else None
    except json.JSONDecodeError:
        data = None

    if isinstance(data, dict) and data.get("type") == "result":
        model = next(iter(data.get("modelUsage") or {}), None)
        if not data.get("is_error") and data.get("subtype") == "success":
            if data.get("structured_output") is not None:
                return json.dumps(data["structured_output"], ensure_ascii=False), model
            return str(data.get("result") or ""), model
        message = redact(str(data.get("result") or data.get("subtype") or "알 수 없는 오류"))
        status = data.get("api_error_status")
        if status == 429 or _matches(message, qpats):
            raise QuotaExceededError(message, parse_reset_time(message, now))
        if status in (401, 403) or _matches(message, _AUTH_RES):
            raise AuthRequiredError(f"{message}\n{RELOGIN_HINT}")
        raise ProviderError(f"Claude 실행 실패 (subtype={data.get('subtype')}, status={status}): {message}")

    message = redact((stderr or "") + "\n" + (stdout or "")).strip()[:2000]
    if _matches(message, qpats):
        raise QuotaExceededError(message, parse_reset_time(message, now))
    if _matches(message, _AUTH_RES):
        raise AuthRequiredError(f"{message}\n{RELOGIN_HINT}")
    raise ProviderError(f"Claude 응답을 해석하지 못했습니다 (exit {returncode}): {message or '(출력 없음)'}")


# ---------------------------------------------------------------- provider

Runner = Callable[..., subprocess.CompletedProcess]


class ClaudeCodeProvider:
    name = "claude_code"

    def __init__(
        self,
        model: str,
        workdir: Path,
        *,
        runner: Runner = subprocess.run,
        which: Callable[[str], str | None] = shutil.which,
        timeout: float = 900,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        json_schema: str | None = None,
    ):
        self.model = model
        self.json_schema = json_schema or review_json_schema()
        self.workdir = workdir
        self._run = runner
        self._which = which
        self.timeout = timeout
        self._now = now

    def _base(self, exe: str) -> list[str]:
        return [exe, "--setting-sources", "", "--settings", '{"forceLoginMethod":"claudeai"}']

    def check_auth(self, exe: str, env: dict[str, str]) -> None:
        """생성 호출 전에 로그인 상태를 확인한다(한도를 소모하지 않음)."""
        try:
            proc = self._run(
                [*self._base(exe), "auth", "status"],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
                cwd=self.workdir,
                check=False,
            )
            status = json.loads(proc.stdout)
        except (ValueError, subprocess.TimeoutExpired, OSError) as e:
            raise ProviderError("Claude 로그인 상태를 확인하지 못했습니다.") from e
        if not status.get("loggedIn"):
            raise AuthRequiredError(f"Claude Code에 로그인되어 있지 않습니다.\n{RELOGIN_HINT}")
        if status.get("authMethod") != "claude.ai":
            raise AuthRequiredError(
                f"구독 로그인이 아닙니다 (authMethod={status.get('authMethod')}).\n{RELOGIN_HINT}"
            )
        expires = status.get("loginExpiresAt")
        if expires:
            try:
                if datetime.fromisoformat(expires) <= self._now():
                    raise AuthRequiredError(f"로그인이 만료되었습니다 ({expires}).\n{RELOGIN_HINT}")
            except ValueError:
                pass

    def review(self, prompt: str) -> RawReview:
        exe = self._which("claude")
        if not exe:
            raise ProviderError("claude 실행 파일이 없습니다. Claude Code를 설치하세요.")
        self.workdir.mkdir(parents=True, exist_ok=True)
        env = child_env()
        self.check_auth(exe, env)
        cmd = [
            *self._base(exe),
            "-p",
            "--output-format",
            "json",
            "--json-schema",
            self.json_schema,
            "--tools",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--no-session-persistence",
            "--model",
            self.model,
        ]
        try:
            proc = self._run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env=env,
                cwd=self.workdir,
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            raise ProviderError(f"Claude 실행이 {int(self.timeout)}초 안에 끝나지 않아 중단했습니다.") from e
        text, used_model = classify_result(proc.returncode, proc.stdout, proc.stderr, now=self._now())
        return RawReview(self.name, used_model or self.model, text)
