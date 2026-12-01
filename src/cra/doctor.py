"""실행 환경 점검. 값이 비밀인 항목은 존재 여부만 보고한다."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from cra.config import Settings, billing_conflicts

Level = Literal["ok", "warn", "fail"]


@dataclass(frozen=True)
class Check:
    name: str
    level: Level
    detail: str


Runner = Callable[[list[str]], subprocess.CompletedProcess]


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)


def check_claude_login(run: Runner = _default_runner, which=shutil.which) -> Check:
    exe = which("claude")
    if not exe:
        return Check("Claude Code", "fail", "claude 실행 파일이 없습니다. Claude Code를 설치하세요.")
    try:
        proc = run([exe, "auth", "status"])
        status = json.loads(proc.stdout)
    except (ValueError, subprocess.TimeoutExpired, OSError):
        return Check(
            "Claude Code", "fail", "로그인 상태를 읽지 못했습니다. `claude auth status`를 직접 확인하세요."
        )
    if not status.get("loggedIn"):
        return Check(
            "Claude Code", "fail", "로그인되어 있지 않습니다. `claude auth login --claudeai`로 로그인하세요."
        )
    if status.get("authMethod") != "claude.ai":
        return Check(
            "Claude Code",
            "fail",
            f"구독 로그인이 아닙니다(authMethod={status.get('authMethod')}). `claude auth login --claudeai`",
        )
    plan = status.get("subscriptionType") or "?"
    expires = status.get("loginExpiresAt") or "?"
    return Check("Claude Code", "ok", f"claude.ai 로그인, 플랜={plan}, 로그인 만료={expires}")


def run_checks(
    settings: Settings, env: dict[str, str] | None = None, run: Runner = _default_runner, which=shutil.which
) -> list[Check]:
    env = os.environ if env is None else env
    checks: list[Check] = []

    checks.append(
        Check("git", "ok", which("git") or "") if which("git") else Check("git", "fail", "git이 없습니다.")
    )
    checks.append(check_claude_login(run, which))

    conflicts = billing_conflicts(env)
    if conflicts:
        checks.append(
            Check("구독 전용 실행", "fail", "API·외부 공급자 변수를 해제하세요: " + ", ".join(conflicts))
        )
    else:
        checks.append(Check("구독 전용 실행", "ok", "API 과금 관련 환경변수 없음"))

    model_level: Level = "ok" if settings.model == "sonnet" else "warn"
    checks.append(Check("모델", model_level, f"CRA_MODEL={settings.model} (확정 기본값: sonnet)"))

    try:
        settings.home.mkdir(parents=True, exist_ok=True)
        writable = os.access(settings.home, os.W_OK)
    except OSError:
        writable = False
    checks.append(
        Check(
            "데이터 위치",
            "ok" if writable else "fail",
            f"{settings.home}" + ("" if writable else " (쓰기 불가)"),
        )
    )

    checks.append(
        Check(
            "NOTION_TOKEN",
            "ok" if settings.has_notion_token else "warn",
            "설정됨" if settings.has_notion_token else "미설정 (Notion 회고 저장에 필요)",
        )
    )
    raw_parent = env.get("NOTION_PARENT_PAGE_ID") or ""
    if settings.notion_parent_page_id:
        checks.append(Check("NOTION_PARENT_PAGE_ID", "ok", settings.notion_parent_page_id))
    elif raw_parent:
        checks.append(
            Check("NOTION_PARENT_PAGE_ID", "warn", "형식 오류: 32자리 ID 또는 페이지 URL을 넣으세요")
        )
    else:
        checks.append(Check("NOTION_PARENT_PAGE_ID", "warn", "미설정 (Notion 회고 저장에 필요)"))
    checks.append(check_queue(settings))
    return checks


def check_queue(settings: Settings) -> Check:
    """자동화 큐 상태. DB가 없으면(아직 한 번도 안 씀) 건너뛴다."""
    if not settings.db_path.exists():
        return Check("작업 큐", "ok", "아직 기록 없음")
    from cra import db, jobs

    conn = db.connect(settings.db_path)
    try:
        c = jobs.counts(conn)
        auth = conn.execute(
            "SELECT COUNT(*) FROM job WHERE state = 'queued' AND wait_reason = 'auth'"
        ).fetchone()[0]
        quota = conn.execute(
            "SELECT COUNT(*) FROM job WHERE state = 'queued' AND wait_reason = 'quota'"
        ).fetchone()[0]
    finally:
        conn.close()
    detail = f"대기 {c.get('queued', 0)}, 실행중 {c.get('running', 0)}, 실패 {c.get('failed', 0)}, 완료 {c.get('done', 0)}"
    notes = []
    if auth:
        notes.append(f"재로그인 대기 {auth}건 (claude auth login --claudeai)")
    if quota:
        notes.append(f"한도 대기 {quota}건")
    if c.get("failed"):
        notes.append("실패 작업은 cra queue list로 원인 확인 후 cra queue retry")
    level: Level = "warn" if (auth or c.get("failed")) else "ok"
    return Check("작업 큐", level, detail + ("" if not notes else " · " + " · ".join(notes)))
