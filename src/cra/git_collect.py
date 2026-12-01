"""로컬 Git에서 커밋 메시지·변경 파일·diff를 수집한다.

- GitPython 대신 subprocess `git`을 쓴다. 출력 형식(-z, NUL 구분)을 직접 통제하기 위해서다.
- post-commit 훅 안에서도 올바른 저장소를 가리키도록 위치 관련 GIT_* 환경변수를 제거하고 `git -C`를 쓴다.
- diff 기준: 부모가 있으면 첫 번째 부모, 루트 커밋이면 빈 트리.
  merge 커밋은 "첫 번째 부모 대비 이 브랜치에 들어온 변경"으로 본다.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

_LOCATION_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
        "GIT_NAMESPACE",
    }
)


class GitError(Exception):
    """git 명령 실패."""


class NotARepoError(GitError):
    pass


class CommitNotFoundError(GitError):
    pass


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str  # A, M, D, R, C, T
    old_path: str | None = None
    additions: int | None = None  # 바이너리는 None
    deletions: int | None = None
    is_binary: bool = False


@dataclass(frozen=True)
class CommitInfo:
    repo_path: Path
    sha: str
    parents: tuple[str, ...]
    diff_base: str
    author_name: str
    authored_at: str
    committed_at: str
    message: str
    diff: str
    files: tuple[ChangedFile, ...] = field(default_factory=tuple)

    @property
    def is_merge(self) -> bool:
        return len(self.parents) > 1

    @property
    def subject(self) -> str:
        return self.message.splitlines()[0] if self.message else ""


def _git(repo: Path, *args: str, input: bytes | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if k not in _LOCATION_VARS}
    env["GIT_PAGER"] = "cat"
    env["GIT_TERMINAL_PROMPT"] = "0"
    cmd = ["git", "-C", str(repo), "-c", "core.quotepath=false", *args]
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, env=env, input=input)
    except FileNotFoundError as e:
        raise GitError("git 실행 파일을 찾을 수 없습니다.") from e
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", "replace").strip()
        raise GitError(f"git {args[0]} 실패 (exit {result.returncode}): {stderr}")
    return result.stdout


def _text(data: bytes) -> str:
    return data.decode("utf-8", "replace")


def resolve_repo(path: Path | str) -> Path:
    """경로가 속한 작업 트리의 최상위 경로(realpath)를 반환한다."""
    p = Path(path).expanduser()
    if not p.is_dir():
        raise NotARepoError(f"디렉터리가 아닙니다: {p}")
    try:
        top = _text(_git(p, "rev-parse", "--show-toplevel")).strip()
    except GitError as e:
        raise NotARepoError(f"Git 작업 트리가 아닙니다: {p}") from e
    return Path(top).resolve()


def resolve_commit(repo: Path, rev: str) -> str:
    """리비전(브랜치, HEAD~1, 짧은 SHA 등)을 전체 커밋 SHA로 바꾼다."""
    try:
        out = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}")
    except GitError as e:
        raise CommitNotFoundError(f"커밋을 찾을 수 없습니다: {rev}") from e
    return _text(out).strip()


def _empty_tree(repo: Path) -> str:
    # SHA-1/SHA-256 저장소 모두에서 맞는 빈 트리 해시를 얻는다.
    return _text(_git(repo, "hash-object", "-t", "tree", "--stdin", input=b"")).strip()


def _parse_name_status(data: bytes) -> list[tuple[str, str, str | None]]:
    """`diff --name-status -z` 출력 → (status, path, old_path)."""
    tokens = [_text(t) for t in data.split(b"\0") if t != b""]
    out: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(tokens):
        code = tokens[i][0]
        if code in ("R", "C"):
            old, new = tokens[i + 1], tokens[i + 2]
            out.append((code, new, old))
            i += 3
        else:
            out.append((code, tokens[i + 1], None))
            i += 2
    return out


def _parse_numstat(data: bytes) -> dict[str, tuple[int | None, int | None]]:
    """`diff --numstat -z -M` 출력 → {새 경로: (추가, 삭제)}. 바이너리는 (None, None).

    일반: "add\\tdel\\tpath\\0", rename: "add\\tdel\\t\\0old\\0new\\0".
    """
    parts = data.split(b"\0")
    stats: dict[str, tuple[int | None, int | None]] = {}
    i = 0
    while i < len(parts):
        head = parts[i]
        if head == b"":
            i += 1
            continue
        add_s, del_s, path_b = head.split(b"\t", 2)
        if path_b == b"":  # rename/copy: 다음 두 토큰이 old, new
            path_b = parts[i + 2]
            i += 3
        else:
            i += 1
        add = None if add_s == b"-" else int(add_s)
        dele = None if del_s == b"-" else int(del_s)
        stats[_text(path_b)] = (add, dele)
    return stats


def collect_commit(repo_path: Path | str, rev: str = "HEAD") -> CommitInfo:
    repo = resolve_repo(repo_path)
    sha = resolve_commit(repo, rev)

    fmt = "%H%x00%P%x00%an%x00%aI%x00%cI%x00%B"
    raw = _text(_git(repo, "show", "-s", "--no-show-signature", f"--format={fmt}", sha))
    _sha, parents_s, author, authored, committed, message = raw.split("\0", 5)
    parents = tuple(parents_s.split())
    base = parents[0] if parents else _empty_tree(repo)

    diff_args = ("-M", "--no-ext-diff", "--no-textconv", base, sha)
    name_status = _parse_name_status(_git(repo, "diff", "--name-status", "-z", *diff_args))
    numstat = _parse_numstat(_git(repo, "diff", "--numstat", "-z", *diff_args))
    diff = _text(_git(repo, "diff", "--no-color", "--unified=3", *diff_args))

    files = []
    for status, path, old in name_status:
        add, dele = numstat.get(path, (None, None))
        is_binary = path in numstat and add is None
        files.append(ChangedFile(path, status, old, add, dele, is_binary))

    return CommitInfo(
        repo_path=repo,
        sha=sha,
        parents=parents,
        diff_base=base,
        author_name=author,
        authored_at=authored,
        committed_at=committed,
        message=message.rstrip("\n"),
        diff=diff,
        files=tuple(files),
    )


def read_file_at(repo: Path, rev: str, path: str) -> str | None:
    """커밋 시점의 파일 내용. 파일이 없거나 바이너리면 None."""
    try:
        data = _git(repo, "cat-file", "blob", f"{rev}:{path}")
    except GitError:
        return None
    if b"\0" in data[:8000]:
        return None
    return _text(data)
