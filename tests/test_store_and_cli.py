from __future__ import annotations

import json

from typer.testing import CliRunner

from cra import commits, db
from cra.cli import app
from cra.git_collect import collect_commit

runner = CliRunner()


def test_migrate_is_idempotent(tmp_path):
    path = tmp_path / "x.db"
    db.connect(path).close()
    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    conn.close()


def test_save_commit_once_and_roundtrip(repo, tmp_path):
    repo.write("a.py", "1\n")
    repo.write("b.py", "2\n")
    repo.commit("two files")
    info = collect_commit(repo.path)
    conn = db.connect(tmp_path / "x.db")

    first = commits.save_commit(conn, info)
    second = commits.save_commit(conn, info)

    assert first.created and not second.created
    assert first.commit_id == second.commit_id
    assert conn.execute("SELECT COUNT(*) FROM commit_rec").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM commit_file").fetchone()[0] == 2
    assert commits.load_commit(conn, info.repo_path, info.sha) == info


def test_cli_collect_then_show(repo, cra_home):
    repo.write("a.py", "print(1)\n")
    sha = repo.commit("feat: add a")

    r1 = runner.invoke(app, ["collect", "--repo", str(repo.path)])
    assert r1.exit_code == 0, r1.output
    assert "새로 저장" in r1.output
    assert (cra_home / "cra.db").exists()

    r2 = runner.invoke(app, ["collect", "--repo", str(repo.path)])
    assert "이미 저장됨" in r2.output

    r3 = runner.invoke(app, ["show-commit", "--repo", str(repo.path), "--diff"])
    assert r3.exit_code == 0
    assert sha in r3.output and "+print(1)" in r3.output


def test_cli_collect_json(repo, cra_home):
    repo.write("a.py", "1\n")
    repo.commit("json")
    r = runner.invoke(app, ["collect", "--repo", str(repo.path), "--json"])
    data = json.loads(r.output)
    assert data["files"][0]["path"] == "a.py"
    assert data["stored"]["created"] is True


def test_cli_bad_commit_exits_2_and_stores_nothing(repo, cra_home):
    repo.write("a", "1\n")
    repo.commit("one")
    r = runner.invoke(app, ["collect", "--repo", str(repo.path), "--commit", "nope"])
    assert r.exit_code == 2
    assert "커밋을 찾을 수 없습니다" in r.output
    assert not (cra_home / "cra.db").exists()


def test_cli_show_uncollected_commit(repo, cra_home):
    repo.write("a", "1\n")
    repo.commit("one")
    r = runner.invoke(app, ["show-commit", "--repo", str(repo.path)])
    assert r.exit_code == 1
    assert "먼저 cra collect" in r.output
