from __future__ import annotations

import json
from pathlib import Path
from subprocess import CompletedProcess

from cra import config
from cra.config import billing_conflicts, load_settings, mask, normalize_notion_id
from cra.doctor import check_claude_login, run_checks

ID = "0123456789abcdef0123456789abcdef"


def test_defaults():
    s = load_settings({})
    assert s.model == "sonnet"
    assert s.home == config.DEFAULT_HOME
    assert s.notion_parent_page_id is None and not s.has_notion_token


def test_notion_id_normalization():
    assert normalize_notion_id(ID) == ID
    assert normalize_notion_id("01234567-89ab-cdef-0123-456789abcdef") == ID
    assert normalize_notion_id(f"https://www.notion.so/ws/Retro-{ID}?pvs=4") == ID
    assert normalize_notion_id("not-an-id") is None
    assert normalize_notion_id("") is None


def test_billing_conflicts_detected_and_empty_ignored():
    env = {"ANTHROPIC_API_KEY": "x", "CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_AUTH_TOKEN": "", "HOME": "/h"}
    assert billing_conflicts(env) == ["ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK"]


def test_mask_never_reveals_full_secret():
    secret = "ntn_abcdefghijklmnopqrstuvwxyz"
    assert secret not in mask(secret)
    assert mask(None) == "(없음)"


def _runner(payload):
    return lambda cmd: CompletedProcess(cmd, 0, json.dumps(payload), "")


def _which(name):
    return f"/usr/bin/{name}"


def test_claude_login_states():
    ok = check_claude_login(
        _runner({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}), _which
    )
    assert ok.level == "ok" and "pro" in ok.detail
    assert check_claude_login(_runner({"loggedIn": False}), _which).level == "fail"
    assert check_claude_login(_runner({"loggedIn": True, "authMethod": "api_key"}), _which).level == "fail"
    assert check_claude_login(lambda c: CompletedProcess(c, 1, "garbage", ""), _which).level == "fail"
    assert check_claude_login(_runner({}), lambda n: None).level == "fail"


def test_doctor_does_not_print_token(tmp_path: Path):
    token = "ntn_supersecretvalue123456"
    env = {"CRA_HOME": str(tmp_path), "NOTION_TOKEN": token, "NOTION_PARENT_PAGE_ID": ID}
    checks = run_checks(
        load_settings(env), env, _runner({"loggedIn": True, "authMethod": "claude.ai"}), _which
    )
    text = " ".join(c.detail for c in checks)
    assert token not in text
    assert all(c.level == "ok" for c in checks)


def test_doctor_fails_on_api_key(tmp_path: Path):
    env = {"CRA_HOME": str(tmp_path), "ANTHROPIC_API_KEY": "sk-ant-xxx"}
    checks = run_checks(
        load_settings(env), env, _runner({"loggedIn": True, "authMethod": "claude.ai"}), _which
    )
    fail = [c for c in checks if c.level == "fail"]
    assert [c.name for c in fail] == ["구독 전용 실행"]
    assert "sk-ant-xxx" not in fail[0].detail


# ---------------------------------------------------------------- .env 위치 (실행 폴더와 무관)


def _fake_project(tmp_path: Path, model: str) -> Path:
    root = tmp_path / "cra-project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    (root / ".env").write_text(f"CRA_MODEL={model}\n")
    return root


def _target_repo_with_decoy_env(tmp_path: Path) -> Path:
    target = tmp_path / "target-repo"
    target.mkdir()
    (target / ".env").write_text("CRA_MODEL=from-target-repo\n")
    return target


def test_default_env_file_is_project_root_not_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv("CRA_ENV_FILE")
    monkeypatch.chdir(tmp_path)
    assert config.default_env_file() == Path(__file__).resolve().parents[1] / ".env"
    assert config.env_file_path() == Path(__file__).resolve().parents[1] / ".env"


def test_load_env_file_from_other_directory_reads_project_env(tmp_path, monkeypatch):
    import os

    root = _fake_project(tmp_path, "from-project")
    monkeypatch.setattr(config, "_PROJECT_ROOT", root)
    monkeypatch.delenv("CRA_ENV_FILE")
    monkeypatch.chdir(_target_repo_with_decoy_env(tmp_path))

    assert config.load_env_file() == root / ".env"
    assert os.environ["CRA_MODEL"] == "from-project"  # 대상 저장소의 .env는 읽지 않음


def test_installed_package_falls_back_to_cra_home_not_cwd(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_PROJECT_ROOT", tmp_path / "site-packages")  # pyproject.toml 없음
    monkeypatch.delenv("CRA_ENV_FILE")
    monkeypatch.chdir(_target_repo_with_decoy_env(tmp_path))
    assert config.env_file_path() == (config.DEFAULT_HOME / ".env").resolve()


def test_cra_env_file_override_is_made_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRA_ENV_FILE", "custom.env")
    assert config.env_file_path() == (tmp_path / "custom.env").resolve()


def test_hook_pins_project_env_even_when_installed_from_target_repo(tmp_path, monkeypatch):
    from cra import hook as hk

    root = _fake_project(tmp_path, "from-project")
    monkeypatch.setattr(config, "_PROJECT_ROOT", root)
    monkeypatch.delenv("CRA_ENV_FILE")
    monkeypatch.chdir(_target_repo_with_decoy_env(tmp_path))

    env = hk.current_env(tmp_path / "home")
    assert env.env_file == (root / ".env").resolve()
    assert f"CRA_ENV_FILE={env.env_file}" in hk.render_hook(env, spawn=False)
