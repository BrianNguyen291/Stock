from unittest.mock import Mock

from streamlit.testing.v1 import AppTest

import auth


def test_google_login_and_logout_use_current_session(monkeypatch, tmp_path):
    user = dict(
        is_logged_in=False, iss="https://accounts.google.com", sub="google-user",
        email="person@example.com",
    )
    login = Mock()
    logout = Mock(side_effect=lambda: user.update(is_logged_in=False))
    monkeypatch.setattr(auth.st, "user", user)
    monkeypatch.setattr(auth.st, "login", login)
    monkeypatch.setattr(auth.st, "logout", logout)
    monkeypatch.setenv("STOCK_DB_PATH", str(tmp_path / "auth.sqlite3"))

    app = AppTest.from_string(
    "from auth import render_auth\nrender_auth()",
    default_timeout=30,
    )
    app.secrets["auth"] = {
        "redirect_uri": "http://localhost:8501/oauth2callback",
        "cookie_secret": "test-only",
        "google": {
            "client_id": "test-client",
            "client_secret": "test-only",
            "server_metadata_url": "https://accounts.google.com/.well-known/openid-configuration",
        },
    }
    app.run()
    assert not app.exception
    app.button[0].click().run()
    login.assert_called_once_with("google")
    assert auth.current_user_id() is None

    user["is_logged_in"] = True
    app.run()
    assert not app.exception
    assert auth.current_user_id() is not None
    assert app.button[0].label == "登出"
    app.button[0].click().run()
    logout.assert_called_once()
    assert auth.current_user_id() is None
    assert app.button[0].label == "使用 Google 登入"


def test_incomplete_or_non_google_identity_has_no_user_id(monkeypatch):
    user = dict(is_logged_in=True, iss="https://accounts.google.com")
    monkeypatch.setattr(auth.st, "user", user)
    database = Mock()
    monkeypatch.setattr(auth, "StockDatabase", database)
    assert auth.current_user_id() is None
    user.update(iss="https://other.example.com", sub="some-subject")
    assert auth.current_user_id() is None
    database.assert_not_called()


def test_guest_can_use_sidebar_before_google_is_configured(monkeypatch):
    monkeypatch.setenv("STOCK_ENABLE_TEST_LOGIN", "0")
    monkeypatch.setattr(auth.st, "user", {})
    monkeypatch.setattr(auth.st, "secrets", {})
    app = AppTest.from_string(
    "from auth import render_auth\nrender_auth()",
    default_timeout=30,
    ).run()
    assert not app.exception
    assert app.caption[0].value == "Google 登入尚未設定"


def test_test_login_rejects_wrong_password_and_logs_out(monkeypatch, tmp_path):
    monkeypatch.setattr(auth.st, "user", {})
    monkeypatch.setattr(auth.st, "secrets", {})
    monkeypatch.delenv("STOCK_ENABLE_TEST_LOGIN", raising=False)
    monkeypatch.setenv("STOCK_DB_PATH", str(tmp_path / "local.sqlite3"))
    app = AppTest.from_string(
    "from auth import render_auth\nrender_auth()", default_timeout=30
    ).run()
    app.text_input[0].set_value("test")
    app.text_input[1].set_value("wrong")
    app.button[0].click().run()
    assert app.error[0].value == "帳號或密碼錯誤"
    app.text_input[0].set_value("test")
    app.text_input[1].set_value("1234")
    app.button[0].click().run()
    assert not app.exception
    assert app.caption[0].value == "已登入測試帳號 test"
    app.button[0].click().run()
    assert app.button[0].label == "登入"


def test_test_login_is_on_by_default_including_azure(monkeypatch):
    monkeypatch.delenv("STOCK_ENABLE_TEST_LOGIN", raising=False)
    monkeypatch.setenv("WEBSITE_SITE_NAME", "stock")
    assert auth._test_login_enabled()


def test_test_login_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("STOCK_ENABLE_TEST_LOGIN", "0")
    assert not auth._test_login_enabled()


# ---------- 註冊與一般帳號登入 ----------

import pytest

from database import StockDatabase


def _login_page(monkeypatch, tmp_path):
    monkeypatch.setattr(auth.st, "user", {})
    monkeypatch.setattr(auth.st, "secrets", {})
    monkeypatch.delenv("STOCK_ENABLE_TEST_LOGIN", raising=False)
    monkeypatch.setenv("STOCK_DB_PATH", str(tmp_path / "accounts.sqlite3"))
    return AppTest.from_string("from auth import render_auth" + chr(10) + "render_auth()", default_timeout=30).run()


def _register(app, username, password, confirm=None):
    app.text_input(key="register_username").set_value(username)
    app.text_input(key="register_password").set_value(password)
    app.text_input(key="register_confirm").set_value(password if confirm is None else confirm)
    app.button[1].click().run()


def _login(app, username, password):
    app.text_input(key="login_username").set_value(username)
    app.text_input(key="login_password").set_value(password)
    app.button[0].click().run()


def test_login_page_has_login_and_register_tabs(monkeypatch, tmp_path):
    app = _login_page(monkeypatch, tmp_path)
    assert not app.exception
    assert [tab.label for tab in app.tabs] == ["登入", "註冊"]
    assert [button.label for button in app.button] == ["登入", "註冊"]


def test_register_logs_in_then_account_can_log_back_in(monkeypatch, tmp_path):
    app = _login_page(monkeypatch, tmp_path)
    _register(app, "Alice_01", "secret-pass")
    assert not app.exception
    assert app.caption[0].value == "已登入帳號 alice_01"  # 帳號不分大小寫，一律存小寫

    app.button[0].click().run()  # 登出
    _login(app, "alice_01", "wrong-pass")
    assert app.error[0].value == "帳號或密碼錯誤"
    _login(app, "ALICE_01", "secret-pass")
    assert app.caption[0].value == "已登入帳號 alice_01"

    database = StockDatabase()
    stored = database.local_account_password_hash("alice_01")
    assert stored.startswith("pbkdf2_sha256$") and "secret-pass" not in stored


@pytest.mark.parametrize("username, password, confirm, message", [
    ("ab", "secret-pass", None, "帳號需為 3～20 個英文字母、數字或底線"),
    ("有中文", "secret-pass", None, "帳號需為 3～20 個英文字母、數字或底線"),
    ("test", "secret-pass", None, "這個帳號已經有人使用"),
    ("bob", "short", None, "密碼至少需要 8 個字元"),
    ("bob", "secret-pass", "other-pass", "兩次輸入的密碼不一致"),
])
def test_invalid_registration_shows_reason(monkeypatch, tmp_path, username, password, confirm, message):
    app = _login_page(monkeypatch, tmp_path)
    _register(app, username, password, confirm)
    assert app.error[0].value == message
    assert auth.LOCAL_SESSION_KEY not in app.session_state


def test_duplicate_username_is_rejected(monkeypatch, tmp_path):
    app = _login_page(monkeypatch, tmp_path)
    _register(app, "carol", "secret-pass")
    app.button[0].click().run()  # 登出
    _register(app, "Carol", "another-pass")
    assert app.error[0].value == "這個帳號已經有人使用"


def test_test_account_still_logs_in_through_the_same_form(monkeypatch, tmp_path):
    app = _login_page(monkeypatch, tmp_path)
    _login(app, "test", "1234")
    assert app.caption[0].value == "已登入測試帳號 test"
    assert app.session_state[auth.TEST_SESSION_KEY] is True


def test_test_account_is_refused_when_test_login_is_disabled(monkeypatch, tmp_path):
    app = _login_page(monkeypatch, tmp_path)
    monkeypatch.setenv("STOCK_ENABLE_TEST_LOGIN", "0")
    _login(app, "test", "1234")
    assert app.error[0].value == "帳號或密碼錯誤"


def test_password_hash_round_trip():
    stored = auth.hash_password("secret-pass")
    assert auth.verify_password("secret-pass", stored)
    assert not auth.verify_password("secret-pasS", stored)
    assert not auth.verify_password("secret-pass", "garbage")
    assert auth.hash_password("secret-pass") != stored  # 每次加不同的鹽
