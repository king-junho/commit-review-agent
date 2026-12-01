from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest


class GitRepo:
    """테스트용 임시 Git 저장소."""

    def __init__(self, path: Path):
        self.path = path
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Tester")
        self.git("config", "user.email", "tester@example.invalid")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(
            ["git", "-C", str(self.path), *args], check=True, capture_output=True, text=True, env=env
        ).stdout.strip()

    def write(self, rel: str, content: str | bytes) -> None:
        p = self.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path_factory, monkeypatch: pytest.MonkeyPatch):
    """프로젝트 .env와 사용자 환경변수가 테스트에 섞이지 않게 한다."""
    monkeypatch.setenv("CRA_ENV_FILE", str(tmp_path_factory.mktemp("noenv") / "absent.env"))
    monkeypatch.setenv("CRA_NO_SPAWN", "1")  # 테스트에서 실제 백그라운드 worker를 띄우지 않는다
    for key in ("CRA_HOME", "CRA_MODEL", "NOTION_TOKEN", "NOTION_PARENT_PAGE_ID"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def repo(tmp_path: Path) -> GitRepo:
    d = tmp_path / "repo"
    d.mkdir()
    return GitRepo(d)


@pytest.fixture
def cra_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "cra_home"
    monkeypatch.setenv("CRA_HOME", str(home))
    return home
