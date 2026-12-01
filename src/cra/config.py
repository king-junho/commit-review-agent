"""환경변수 기반 설정. 토큰 값은 이 모듈 밖으로 문자열로 노출하지 않는다."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_HOME = Path.home() / ".local" / "share" / "cra"
DEFAULT_MODEL = "sonnet"

# 설정되어 있으면 Claude Code가 구독 대신 API·외부 공급자로 과금될 수 있는 변수
BILLING_CONFLICT_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
BILLING_CONFLICT_PREFIX = "CLAUDE_CODE_USE_"  # CLAUDE_CODE_USE_BEDROCK, _VERTEX 등

_NOTION_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def load_env_file() -> Path | None:
    """`.env`를 읽는다. 이미 export된 환경변수가 우선한다(override=False).

    `CRA_ENV_FILE`로 경로를 바꿀 수 있다(테스트에서 프로젝트 .env를 읽지 않기 위해 사용).
    """
    path = Path(os.environ.get("CRA_ENV_FILE") or ".env")
    if path.is_file():
        load_dotenv(path, override=False)
        return path
    return None


@dataclass(frozen=True)
class Settings:
    home: Path
    model: str
    notion_parent_page_id: str | None
    has_notion_token: bool

    @property
    def db_path(self) -> Path:
        return self.home / "cra.db"


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    home = Path(env.get("CRA_HOME") or DEFAULT_HOME).expanduser()
    model = env.get("CRA_MODEL") or DEFAULT_MODEL
    return Settings(
        home=home,
        model=model,
        notion_parent_page_id=normalize_notion_id(env.get("NOTION_PARENT_PAGE_ID") or ""),
        has_notion_token=bool(env.get("NOTION_TOKEN")),
    )


def notion_token(env: dict[str, str] | None = None) -> str | None:
    """Notion 클라이언트만 호출한다. 반환값을 로그·예외 메시지에 넣지 않는다."""
    env = os.environ if env is None else env
    return env.get("NOTION_TOKEN") or None


def normalize_notion_id(value: str) -> str | None:
    """대시 포함 UUID 또는 페이지 URL 끝의 32자리 ID를 32자리 hex로 정규화한다."""
    value = value.strip()
    if not value:
        return None
    tail = value.rstrip("/").split("/")[-1].split("?")[0]
    candidate = tail.replace("-", "")[-32:]
    return candidate.lower() if _NOTION_ID_RE.match(candidate) else None


def billing_conflicts(env: dict[str, str] | None = None) -> list[str]:
    env = os.environ if env is None else env
    return sorted(
        k
        for k, v in env.items()
        if v and (k in BILLING_CONFLICT_VARS or k.startswith(BILLING_CONFLICT_PREFIX))
    )


def mask(secret: str | None) -> str:
    """로그에 토큰이 필요하면 이 함수로만 출력한다."""
    if not secret:
        return "(없음)"
    return f"{secret[:4]}…({len(secret)}자)"


_SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"\bntn_[A-Za-z0-9]{6,}"),
    re.compile(r"\bsecret_[A-Za-z0-9]{6,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{10,}"),
]


def redact(text: str) -> str:
    """외부 프로세스 출력 등을 기록하기 전에 토큰처럼 보이는 문자열을 가린다."""
    for pat in _SECRET_PATTERNS:
        text = pat.sub(lambda m: (m.group(1) if m.groups() else "") + "[REDACTED]", text)
    return text
