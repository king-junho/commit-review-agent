from __future__ import annotations

from pathlib import Path

import pytest

from cra.git_collect import CommitNotFoundError, NotARepoError, collect_commit


def test_root_commit_diffs_against_empty_tree(repo):
    repo.write("a.py", "print('hi')\n")
    sha = repo.commit("첫 커밋\n\n본문 설명")

    info = collect_commit(repo.path, "HEAD")

    assert info.sha == sha
    assert info.parents == ()
    assert info.diff_base == repo.git("hash-object", "-t", "tree", "/dev/null")
    assert info.message == "첫 커밋\n\n본문 설명"
    assert info.subject == "첫 커밋"
    assert [(f.status, f.path, f.additions, f.deletions) for f in info.files] == [("A", "a.py", 1, 0)]
    assert "+print('hi')" in info.diff


def test_modify_counts_and_diff(repo):
    repo.write("a.py", "x = 1\ny = 2\n")
    repo.commit("init")
    repo.write("a.py", "x = 1\ny = 3\nz = 4\n")
    repo.commit("modify")

    info = collect_commit(repo.path, "HEAD")

    (f,) = info.files
    assert (f.status, f.path, f.additions, f.deletions) == ("M", "a.py", 2, 1)
    assert "-y = 2" in info.diff and "+z = 4" in info.diff


def test_rename_is_detected_with_old_path(repo):
    body = "".join(f"line {i}\n" for i in range(20))
    repo.write("old_name.py", body)
    repo.commit("init")
    (repo.path / "pkg").mkdir()
    repo.git("mv", "old_name.py", "pkg/new_name.py")
    repo.commit("rename")

    (f,) = collect_commit(repo.path).files
    assert f.status == "R"
    assert f.old_path == "old_name.py"
    assert f.path == "pkg/new_name.py"


def test_binary_file_has_no_line_counts(repo):
    repo.write("img.bin", bytes(range(256)) * 4)
    repo.commit("binary")

    (f,) = collect_commit(repo.path).files
    assert f.is_binary
    assert f.additions is None and f.deletions is None


def test_merge_commit_uses_first_parent(repo):
    repo.write("base.txt", "base\n")
    repo.commit("base")
    repo.git("checkout", "-q", "-b", "feature")
    repo.write("feature.txt", "feature\n")
    repo.commit("feature")
    repo.git("checkout", "-q", "main")
    repo.write("main.txt", "main\n")
    main_sha = repo.commit("main change")
    repo.git("merge", "-q", "--no-ff", "-m", "merge feature", "feature")

    info = collect_commit(repo.path)

    assert info.is_merge
    assert info.parents[0] == main_sha
    assert info.diff_base == main_sha
    assert [f.path for f in info.files] == ["feature.txt"]


def test_unicode_path_and_message(repo):
    repo.write("문서/설명.md", "한글 내용\n")
    repo.commit("한글 파일 추가")

    info = collect_commit(repo.path)
    assert info.files[0].path == "문서/설명.md"
    assert info.subject == "한글 파일 추가"


def test_short_sha_and_relative_rev(repo):
    repo.write("a", "1\n")
    first = repo.commit("one")
    repo.write("a", "2\n")
    repo.commit("two")

    assert collect_commit(repo.path, first[:7]).sha == first
    assert collect_commit(repo.path, "HEAD~1").sha == first


@pytest.mark.parametrize("rev", ["deadbeef", "no-such-branch", "--output=/tmp/cra-pwn"])
def test_invalid_rev_raises(repo, rev):
    repo.write("a", "1\n")
    repo.commit("one")
    with pytest.raises(CommitNotFoundError):
        collect_commit(repo.path, rev)
    assert not Path("/tmp/cra-pwn").exists()


def test_tree_object_is_not_a_commit(repo):
    repo.write("a", "1\n")
    repo.commit("one")
    tree = repo.git("rev-parse", "HEAD^{tree}")
    with pytest.raises(CommitNotFoundError):
        collect_commit(repo.path, tree)


def test_empty_repo_has_no_head(repo):
    with pytest.raises(CommitNotFoundError):
        collect_commit(repo.path, "HEAD")


def test_not_a_repo(tmp_path):
    with pytest.raises(NotARepoError):
        collect_commit(tmp_path, "HEAD")


def test_missing_directory(tmp_path):
    with pytest.raises(NotARepoError):
        collect_commit(tmp_path / "nope", "HEAD")


def test_subdirectory_resolves_to_toplevel(repo):
    repo.write("sub/a.py", "1\n")
    repo.commit("one")
    info = collect_commit(repo.path / "sub")
    assert info.repo_path == repo.path.resolve()


def test_hook_env_git_dir_is_ignored(repo, tmp_path, monkeypatch):
    """post-commit 훅은 GIT_DIR 등을 설정한 채 실행된다. 다른 저장소를 가리켜도 -C 대상이 우선해야 한다."""
    repo.write("a", "1\n")
    sha = repo.commit("target")

    from tests.conftest import GitRepo

    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other = GitRepo(other_dir)
    other.write("b", "2\n")
    other.commit("other")

    monkeypatch.setenv("GIT_DIR", str(other_dir / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other_dir / ".git" / "index"))
    assert collect_commit(repo.path).sha == sha
