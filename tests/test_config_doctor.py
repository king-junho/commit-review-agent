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
