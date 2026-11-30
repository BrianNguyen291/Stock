"""登入（Google、自行註冊帳號、課程測試帳號）與目前 Streamlit 工作階段的使用者識別。"""

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from dataclasses import dataclass

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

from database import StockDatabase

TEST_SESSION_KEY = "_stock_test_logged_in"
LOCAL_SESSION_KEY = "_stock_local_user"
TEST_USERNAME, TEST_PASSWORD = "test", "1234"
USERNAME_PATTERN = re.compile(r"[a-z0-9_]{3,20}")
MIN_PASSWORD_LENGTH = 8
PBKDF2_ITERATIONS = 200_000


@dataclass(frozen=True)
class Identity:
    provider: str
    subject: str
    email: str | None = None
    display_name: str | None = None


def _test_login_enabled() -> bool:
    """課程展示用的共用測試帳號，所有環境預設開放；設 STOCK_ENABLE_TEST_LOGIN=0 可關閉。"""
    return os.environ.get("STOCK_ENABLE_TEST_LOGIN") != "0"


def current_identity() -> Identity | None:
    user = st.user
    if user.get("is_logged_in"):
        subject = user.get("sub")
        if user.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
            return None
        if not isinstance(subject, str) or not subject.strip():
            return None
        return Identity(
            "google", subject, email=user.get("email"), display_name=user.get("name")
        )
    if _test_login_enabled() and st.session_state.get(TEST_SESSION_KEY):
        return Identity("local_test", "test", display_name="測試帳號")
    username = st.session_state.get(LOCAL_SESSION_KEY)
    if isinstance(username, str) and username:
        return Identity("local", username, display_name=username)
    return None


# ---------- 自行註冊的帳號 ----------

def hash_password(password: str) -> str:
    """PBKDF2-SHA256 加鹽雜湊；資料庫只存雜湊，不存明碼。"""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt, digest = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate.hex(), digest)


def normalize_username(username: str) -> str:
    return str(username or "").strip().lower()


def register_account(username: str, password: str, confirm: str) -> int:
    """建立帳號並回傳使用者 ID；輸入不合規則時拋出 ValueError（訊息可直接顯示）。"""
    username = normalize_username(username)
    if not USERNAME_PATTERN.fullmatch(username):
        raise ValueError("帳號需為 3～20 個英文字母、數字或底線")
    if username == TEST_USERNAME:
        raise ValueError("這個帳號已經有人使用")
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise ValueError(f"密碼至少需要 {MIN_PASSWORD_LENGTH} 個字元")
    if password != confirm:
        raise ValueError("兩次輸入的密碼不一致")
    return StockDatabase().create_local_account(username, hash_password(password))


def check_login(username: str, password: str) -> str | None:
    """帳號密碼正確時回傳登入方式（"test" 或 "local"），否則回傳 None。"""
    username = normalize_username(username)
    if username == TEST_USERNAME:
        return "test" if _test_login_enabled() and password == TEST_PASSWORD else None
    stored = StockDatabase().local_account_password_hash(username)
    return "local" if stored and verify_password(password or "", stored) else None


def _sign_in(kind: str, username: str) -> None:
    st.session_state.pop(TEST_SESSION_KEY, None)
    st.session_state.pop(LOCAL_SESSION_KEY, None)
    if kind == "test":
        st.session_state[TEST_SESSION_KEY] = True
    else:
        st.session_state[LOCAL_SESSION_KEY] = normalize_username(username)


def _sign_out() -> None:
    st.session_state.pop(TEST_SESSION_KEY, None)
    st.session_state.pop(LOCAL_SESSION_KEY, None)


def current_user_id() -> int | None:
    """由目前驗證過的工作階段取得資料庫 ID，訪客回傳 None。"""
    identity = current_identity()
    if identity is None:
        return None
    return StockDatabase().upsert_user(
        identity.provider, identity.subject,
        email=identity.email, display_name=identity.display_name,
    )


def _finish_sign_in(kind: str, username: str, on_success) -> None:
    _sign_in(kind, username)
    try:
        current_user_id()
    except (OSError, sqlite3.Error):
        _sign_out()
        st.error("目前無法載入使用者資料，請稍後再試。")
        return
    if on_success is not None:
        on_success()
    st.rerun()


def _render_login_form(on_success) -> None:
    with st.form("account_login", clear_on_submit=True):
        username = st.text_input("帳號", key="login_username")
        password = st.text_input("密碼", type="password", key="login_password")
        submitted = st.form_submit_button("登入", type="primary", use_container_width=True)
    if not submitted:
        return
    try:
        kind = check_login(username, password)
    except (OSError, sqlite3.Error):
        st.error("目前無法登入，請稍後再試。")
        return
    if kind is None:
        st.error("帳號或密碼錯誤")
        return
    _finish_sign_in(kind, username, on_success)


def _render_register_form(on_success) -> None:
    with st.form("account_register", clear_on_submit=True):
        username = st.text_input("帳號", key="register_username",
                                 help="3～20 個英文字母、數字或底線，不分大小寫")
        password = st.text_input("密碼", type="password", key="register_password",
                                 help=f"至少 {MIN_PASSWORD_LENGTH} 個字元")
        confirm = st.text_input("確認密碼", type="password", key="register_confirm")
        submitted = st.form_submit_button("註冊", type="primary", use_container_width=True)
    if not submitted:
        return
    try:
        register_account(username, password, confirm)
    except ValueError as exc:
        st.error(str(exc))
        return
    except (OSError, sqlite3.Error):
        st.error("目前無法註冊，請稍後再試。")
        return
    _finish_sign_in("local", username, on_success)


def _google_is_configured() -> bool:
    try:
        settings = st.secrets.get("auth", {})
    except StreamlitSecretNotFoundError:
        return False
    google = settings.get("google", {})
    return bool(
        settings.get("redirect_uri") and settings.get("cookie_secret")
        and google.get("client_id") and google.get("client_secret")
        and google.get("server_metadata_url")
    )


def render_logout() -> None:
    if st.user.get("is_logged_in"):
        st.button(
            "登出",
            icon=":material/logout:",
            on_click=st.logout,
            use_container_width=True,
        )
    else:
        st.button(
            "登出",
            icon=":material/logout:",
            on_click=_sign_out,
            use_container_width=True,
        )


def render_auth(on_success=None) -> None:
    """在目前的容器顯示登入狀態，訪客仍可使用公開行情功能。"""
    google_logged_in = bool(st.user.get("is_logged_in"))
    test_login = _test_login_enabled()
    identity = current_identity()
    if identity is None and not google_logged_in:
        if _google_is_configured():
            st.button("使用 Google 登入", on_click=st.login, args=("google",))
        elif not test_login:
            st.caption("Google 登入尚未設定")
        login_tab, register_tab = st.tabs(["登入", "註冊"])
        with login_tab:
            _render_login_form(on_success)
        with register_tab:
            _render_register_form(on_success)
        return

    render_logout()
    try:
        user_id = current_user_id()
    except (OSError, sqlite3.Error):
        st.error("目前無法載入使用者資料，請稍後再試。")
        return
    if user_id is None:
        st.warning("無法識別 Google 帳號，請登出後重新登入。")
    else:
        if google_logged_in:
            st.caption("已使用 Google 登入")
        elif identity.provider == "local_test":
            st.caption("已登入測試帳號 test")
        else:
            st.caption(f"已登入帳號 {identity.subject}")
