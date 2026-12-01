"""post-commit 훅 설치, worker 백그라운드 실행·단일 실행 잠금, launchd 설정 생성.

훅은 큐에 작업을 넣고(필요하면 worker를 백그라운드로 띄우고) 항상 exit 0으로 끝난다. 커밋을 막거나 늦추지 않는다.
훅 안에서는 이 프로젝트의 .env 경로, CRA_HOME, Python 경로를 설치할 때 값으로 고정한다.
커밋하는 위치(IDE, 다른 저장소)의 .env나 PATH에 따라 동작이 달라지지 않게 하기 위해서다.
"""

from __future__ import annotations

import fcntl
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from cra.git_collect import _git

HOOK_MARK = "# cra-hook"
HOOK_NAME = "post-commit"
LAUNCHD_LABEL = "com.cra.worker"


class HookError(Exception):
    pass


@dataclass(frozen=True)
class HookEnv:
    python: str  # 이 프로젝트 가상환경의 Python
    home: Path  # CRA_HOME
    env_file: Path  # 이 프로젝트 .env (없어도 고정해 대상 저장소의 .env를 읽지 않게 함)
    claude_dir: str | None  # claude 실행 파일 위치 (IDE 등 PATH가 다른 환경 대비)


def current_env(home: Path) -> HookEnv:
    env_file = Path(os.environ.get("CRA_ENV_FILE") or ".env").resolve()
    claude = shutil.which("claude")
    return HookEnv(sys.executable, home.resolve(), env_file, str(Path(claude).parent) if claude else None)


def hooks_dir(repo: Path) -> Path:
    """`core.hooksPath`를 반영한 훅 디렉터리."""
    p = Path(_git(repo, "rev-parse", "--git-path", "hooks").decode().strip())
    return (p if p.is_absolute() else repo / p).resolve()


def render_hook(env: HookEnv, *, spawn: bool) -> str:
    q = shlex.quote
    path = f'PATH={q(env.claude_dir)}:"$PATH" ' if env.claude_dir else ""
    args = "--hook" + ("" if spawn else " --no-spawn")
    return f"""#!/bin/sh
{HOOK_MARK}: 커밋을 분석 큐에 넣기만 한다. 실패해도 커밋에 영향 없음. 제거: cra hook uninstall
# 잠시 끄기: CRA_HOOK_DISABLE=1 git commit ...
[ -n "$CRA_HOOK_DISABLE" ] && exit 0
top=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
sha=$(git rev-parse HEAD 2>/dev/null) || exit 0
{path}CRA_HOME={q(str(env.home))} CRA_ENV_FILE={q(str(env.env_file))} \\
  {q(env.python)} -m cra enqueue {args} --repo "$top" --commit "$sha" </dev/null >/dev/null 2>&1 || true
exit 0
"""


def hook_state(repo: Path) -> tuple[str, Path]:
    """('none' | 'cra' | 'other', 경로)."""
    path = hooks_dir(repo) / HOOK_NAME
    if not path.exists():
        return "none", path
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "other", path
    return ("cra" if HOOK_MARK in text else "other"), path


def install(repo: Path, env: HookEnv, *, spawn: bool = True) -> tuple[Path, bool]:
    """(경로, 기존 cra 훅을 갱신했는지). 다른 도구의 훅이 있으면 덮어쓰지 않는다."""
    state, path = hook_state(repo)
    if state == "other":
        raise HookError(
            f"이미 다른 post-commit 훅이 있어 덮어쓰지 않았습니다: {path}\n"
            "그 훅 끝에 아래 줄을 직접 추가하세요:\n"
            f'  {shlex.quote(env.python)} -m cra enqueue --hook --repo "$(git rev-parse --show-toplevel)" '
            '--commit "$(git rev-parse HEAD)" </dev/null >/dev/null 2>&1 || true'
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".cra-tmp")
    tmp.write_text(render_hook(env, spawn=spawn), encoding="utf-8")
    tmp.chmod(0o755)
    tmp.replace(path)
    (env.home / "logs").mkdir(parents=True, exist_ok=True)
    return path, state == "cra"


def uninstall(repo: Path) -> Path | None:
    state, path = hook_state(repo)
    if state != "cra":
        return None
    path.unlink()
    return path


def is_shared_hooks_dir(repo: Path) -> bool:
    """core.hooksPath가 저장소 밖을 가리키면 다른 저장소에도 같은 훅이 적용된다."""
    git_dir = Path(_git(repo, "rev-parse", "--absolute-git-dir").decode().strip()).resolve()
    hd = hooks_dir(repo)
    return not (hd.is_relative_to(git_dir) or hd.is_relative_to(repo.resolve()))


# ---------------------------------------------------------------- worker 실행


LOG_MAX_BYTES = 1_000_000  # 넘으면 <이름>.log.1 로 넘기고 새로 시작 (이전 것 1개만 보관)


def log_path(home: Path, name: str, *, max_bytes: int = LOG_MAX_BYTES) -> Path:
    p = home / "logs" / f"{name}.log"
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        if p.stat().st_size > max_bytes:
            p.replace(p.with_name(p.name + ".1"))
    except OSError:
        pass
    return p


def clean_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """훅이 넘긴 GIT_DIR 등을 worker에 물려주지 않는다."""
    env = dict(os.environ if env is None else env)
    return {k: v for k, v in env.items() if not k.startswith("GIT_")}


def spawn_disabled() -> bool:
    """`CRA_NO_SPAWN=1`이면 백그라운드 worker를 띄우지 않는다 (테스트, 상주 worker만 쓰고 싶을 때)."""
    return os.environ.get("CRA_NO_SPAWN", "") not in ("", "0")


def spawn_worker(home: Path) -> int | None:
    """worker를 백그라운드로 한 번 실행한다(큐가 빌 때까지). 커밋 프로세스와 분리한다."""
    if spawn_disabled():
        return None
    with open(log_path(home, "worker"), "ab") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "cra", "worker", "run", "--once"],
            cwd=home,
            env=clean_env(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            close_fds=True,
        )
    return proc.pid


@contextmanager
def worker_lock(home: Path) -> Iterator[bool]:
    """동시에 큐를 비우는 worker를 하나로 제한한다. 잠금을 못 얻으면 False."""
    home.mkdir(parents=True, exist_ok=True)
    fd = os.open(home / "worker.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def launchd_plist(env: HookEnv, *, interval: int = 600) -> bytes:
    """주기적으로 `cra worker run --once`를 실행하는 LaunchAgent. 한도 대기 작업을 회복 후 다시 처리한다."""
    path_entries = [
        p for p in (env.claude_dir, "/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin") if p
    ]
    data = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [env.python, "-m", "cra", "worker", "run", "--once"],
        "EnvironmentVariables": {
            "CRA_HOME": str(env.home),
            "CRA_ENV_FILE": str(env.env_file),
            "PATH": ":".join(dict.fromkeys(path_entries)),
        },
        "WorkingDirectory": str(env.home),
        "StartInterval": interval,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": str(env.home / "logs" / "worker.log"),
        "StandardErrorPath": str(env.home / "logs" / "worker.log"),
    }
    return plistlib.dumps(data)
