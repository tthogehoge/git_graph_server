"""OS アカウント認証 (--pam)。HTTP Basic のユーザー名/パスワードを検証する。

Linux/Unix は PAM、Windows は LogonUser。追加パッケージ不要 (ctypes のみ)。
キャッシュは持たない。失敗が続くとクールダウンし、OS への問い合わせを止める
(Windows のアカウントロック等を避けるため)。
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.util
import os
import threading
import time


class AuthError(Exception):
    """認証まわりの環境エラー。メッセージは i18n キー。"""


# 同じユーザーで MAX_FAILS 回失敗すると COOLDOWN_SEC のあいだ OS に問い合わせない。
_MAX_FAILS = 5
_COOLDOWN_SEC = 60
_fail_lock = threading.Lock()
# username.lower() -> {"fails": [monotonic, ...], "blocked_until": monotonic}
_fail_state = {}


def _prune_fails(fails, now):
    window = max(_COOLDOWN_SEC, 120)
    return [t for t in fails if now - t < window]


def _is_rate_limited(username: str) -> bool:
    key = (username or "").lower()
    if not key:
        return False
    now = time.monotonic()
    with _fail_lock:
        st = _fail_state.get(key)
        if not st:
            return False
        if st.get("blocked_until", 0) > now:
            return True
        st["fails"] = _prune_fails(st.get("fails") or [], now)
        if st.get("blocked_until", 0) and st["blocked_until"] <= now:
            st["blocked_until"] = 0
            st["fails"] = []
        if not st["fails"] and not st.get("blocked_until"):
            _fail_state.pop(key, None)
            return False
        return False


def _record_failure(username: str) -> None:
    key = (username or "").lower()
    if not key:
        return
    now = time.monotonic()
    with _fail_lock:
        st = _fail_state.setdefault(key, {"fails": [], "blocked_until": 0})
        st["fails"] = _prune_fails(st.get("fails") or [], now)
        st["fails"].append(now)
        if len(st["fails"]) >= _MAX_FAILS:
            st["blocked_until"] = now + _COOLDOWN_SEC
            st["fails"] = []


def _clear_failures(username: str) -> None:
    key = (username or "").lower()
    if not key:
        return
    with _fail_lock:
        _fail_state.pop(key, None)


def _authenticate_windows(username: str, password: str) -> bool:
    """LogonUserW で資格情報を検証する。得たトークンはすぐ閉じる。"""
    LOGON32_LOGON_NETWORK = 3
    LOGON32_PROVIDER_DEFAULT = 0
    token = ctypes.c_void_p()
    ok = ctypes.windll.advapi32.LogonUserW(
        ctypes.c_wchar_p(username),
        None,
        ctypes.c_wchar_p(password),
        LOGON32_LOGON_NETWORK,
        LOGON32_PROVIDER_DEFAULT,
        ctypes.byref(token),
    )
    if not ok:
        return False
    ctypes.windll.kernel32.CloseHandle(token)
    return True


def _authenticate_pam(username: str, password: str, service: str = "login") -> bool:
    """libpam の pam_authenticate / pam_acct_mgmt で検証する。"""
    libname = ctypes.util.find_library("pam")
    if libname:
        lib = ctypes.CDLL(libname)
    else:
        lib = None
        for candidate in ("libpam.so.0", "libpam.so", "libpam.dylib"):
            try:
                lib = ctypes.CDLL(candidate)
                break
            except OSError:
                continue
        if lib is None:
            raise AuthError("pam_unavailable")

    libc_name = ctypes.util.find_library("c")
    libc = ctypes.CDLL(libc_name) if libc_name else ctypes.CDLL("libc.so.6")
    libc.malloc.restype = ctypes.c_void_p
    libc.malloc.argtypes = [ctypes.c_size_t]
    libc.strdup.restype = ctypes.c_void_p
    libc.strdup.argtypes = [ctypes.c_char_p]
    libc.memset.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t]

    class PamHandle(ctypes.Structure):
        _fields_ = [("handle", ctypes.c_void_p)]

    class PamMessage(ctypes.Structure):
        _fields_ = [("msg_style", ctypes.c_int), ("msg", ctypes.c_char_p)]

    class PamResponse(ctypes.Structure):
        _fields_ = [("resp", ctypes.c_char_p), ("resp_retcode", ctypes.c_int)]

    CONV_FUNC = ctypes.CFUNCTYPE(
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.POINTER(PamMessage)),
        ctypes.POINTER(ctypes.POINTER(PamResponse)),
        ctypes.c_void_p,
    )

    class PamConv(ctypes.Structure):
        _fields_ = [("conv", CONV_FUNC), ("appdata_ptr", ctypes.c_void_p)]

    PAM_SUCCESS = 0
    PAM_PROMPT_ECHO_OFF = 1
    password_bytes = password.encode("utf-8")

    @CONV_FUNC
    def conv(num_msg, msg, resp, appdata_ptr):
        if num_msg <= 0:
            return 1
        size = ctypes.sizeof(PamResponse) * num_msg
        raw = libc.malloc(size)
        if not raw:
            return 1
        libc.memset(raw, 0, size)
        arr = ctypes.cast(raw, ctypes.POINTER(PamResponse))
        for i in range(num_msg):
            style = msg[i].contents.msg_style
            arr[i].resp_retcode = 0
            if style == PAM_PROMPT_ECHO_OFF:
                ptr = libc.strdup(password_bytes)
                arr[i].resp = ctypes.cast(ptr, ctypes.c_char_p)
            else:
                arr[i].resp = None
        resp[0] = arr
        return PAM_SUCCESS

    handle = PamHandle()
    conv_struct = PamConv(conv, None)

    lib.pam_start.restype = ctypes.c_int
    lib.pam_start.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p, ctypes.POINTER(PamConv), ctypes.POINTER(PamHandle)
    ]
    lib.pam_authenticate.restype = ctypes.c_int
    lib.pam_authenticate.argtypes = [PamHandle, ctypes.c_int]
    lib.pam_acct_mgmt.restype = ctypes.c_int
    lib.pam_acct_mgmt.argtypes = [PamHandle, ctypes.c_int]
    lib.pam_end.restype = ctypes.c_int
    lib.pam_end.argtypes = [PamHandle, ctypes.c_int]

    status = lib.pam_start(
        service.encode("ascii"),
        username.encode("utf-8"),
        ctypes.byref(conv_struct),
        ctypes.byref(handle),
    )
    if status != PAM_SUCCESS:
        return False
    try:
        status = lib.pam_authenticate(handle, 0)
        if status != PAM_SUCCESS:
            return False
        status = lib.pam_acct_mgmt(handle, 0)
        return status == PAM_SUCCESS
    finally:
        lib.pam_end(handle, status)


def authenticate(username: str, password: str) -> bool:
    """OS にユーザー名とパスワードを問い合わせる。未対応環境は AuthError。

    連続失敗時は AuthError(\"pam_rate_limited\") を送出し、OS には問い合わせない。
    """
    if not username:
        return False
    if _is_rate_limited(username):
        raise AuthError("pam_rate_limited")
    if os.name == "nt":
        ok = _authenticate_windows(username, password)
    else:
        ok = _authenticate_pam(username, password)
    if ok:
        _clear_failures(username)
        return True
    _record_failure(username)
    if _is_rate_limited(username):
        raise AuthError("pam_rate_limited")
    return False


def parse_basic_auth(header_value: str):
    """Authorization ヘッダから (username, password) を取り出す。不正なら None。"""
    if not header_value or not header_value.startswith("Basic "):
        return None
    try:
        raw = base64.b64decode(header_value[6:].strip(), validate=True)
        text = raw.decode("utf-8")
    except Exception:
        return None
    user, sep, password = text.partition(":")
    if not sep:
        return None
    return user, password


__all__ = ["AuthError", "authenticate", "parse_basic_auth", "_MAX_FAILS", "_COOLDOWN_SEC"]
