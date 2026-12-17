"""Single administrator, shared local session store, no proxy header trust."""

import argparse
from contextlib import closing, contextmanager
from getpass import GetPassWarning, getpass
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
from time import time
import warnings

from fastapi import Request, Response


SESSION_SECONDS = 12 * 60 * 60
FAILURE_WINDOW = 5 * 60
MAX_FAILURES = 5
_LOCAL = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::([1-9][0-9]{0,4}))?")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_PUBLIC = re.compile(rf"https://({_LABEL}(?:\.{_LABEL})*)(?::([1-9][0-9]{{0,4}}))?/?")


class AuthError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _public_origin(value: str) -> str:
    match = _PUBLIC.fullmatch(value.lower())
    if not match or len(match[1]) > 253 or int(match[2] or 443) > 65535:
        raise ValueError("請指定單一 HTTPS 來源，例如 https://monitor.example.com")
    port = match[2]
    return "https://" + match[1] + (f":{port}" if port and port != "443" else "")


def validate_bind(
    host: str, public_origin: str | None, *, container_loopback: bool = False
) -> None:
    if container_loopback:
        if host != "0.0.0.0" or public_origin is not None:
            raise ValueError("容器本機模式限 --host 0.0.0.0 且不可設定公開來源。")
        return
    if public_origin is not None:
        _public_origin(public_origin)
    elif host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("非本機監聽需明確設定 --public-origin 及 HTTPS 反向代理。")


def _password_hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024**2, dklen=32
    )


@contextmanager
def _database(data_dir: Path, *, setup: bool = False, timeout: float = 5):
    """Only the local password CLI may create the database."""
    path = data_dir / "web-auth.sqlite3"
    try:
        if setup:
            data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = data_dir.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != os.geteuid()
            or directory.st_mode & 0o077
        ):
            raise PermissionError
        if setup and not path.exists():
            path.touch(mode=0o600, exist_ok=False)
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise PermissionError
        with closing(
            sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, timeout=timeout)
        ) as db:
            with db:
                yield db
    except FileNotFoundError:
        raise AuthError(503, "not_configured", "請先設定管理員密碼。") from None
    except (OSError, sqlite3.Error):
        raise AuthError(503, "auth_unavailable", "無法存取私人登入資料。") from None


def set_password(data_dir: Path, password: str) -> None:
    if not 12 <= len(password) <= 256 or not password.strip():
        raise ValueError("密碼須為 12 至 256 個字元，且不可全為空白。")
    salt = secrets.token_bytes(16)
    digest = _password_hash(password, salt)
    with _database(data_dir, setup=True) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS admin (salt BLOB, digest BLOB)")
        db.execute("CREATE TABLE IF NOT EXISTS failures (occurred INTEGER)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS sessions "
            "(digest BLOB PRIMARY KEY, origin TEXT, expires INTEGER)"
        )
        db.execute("DELETE FROM admin")
        db.execute("INSERT INTO admin VALUES (?, ?)", (salt, digest))
        db.execute("DELETE FROM sessions")
        db.execute("DELETE FROM failures")


def _session_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _csrf(token: str) -> str:
    # The cookie has 256 bits of entropy. Never persist it or the CSRF token.
    return hashlib.sha256(b"csrf:" + token.encode()).hexdigest()


class Auth:
    def __init__(self, data_dir: Path, public_origin: str | None = None):
        self.data_dir = data_dir
        self.public_origin = (
            _public_origin(public_origin) if public_origin is not None else None
        )
        self.cookie = (
            "__Host-eztravel_session" if self.public_origin else "eztravel_session"
        )
        with _database(data_dir) as db:
            if not db.execute("SELECT 1 FROM admin").fetchone():
                raise AuthError(503, "not_configured", "請先設定管理員密碼。")

    def ready(self) -> bool:
        try:
            with _database(self.data_dir, timeout=1) as db:
                db.execute("SELECT digest, origin, expires FROM sessions LIMIT 0")
                db.execute("SELECT occurred FROM failures LIMIT 0")
                rows = db.execute(
                    "SELECT typeof(salt), length(salt), typeof(digest), length(digest) "
                    "FROM admin LIMIT 2"
                ).fetchall()
                return rows == [("blob", 16, "blob", 32)]
        except AuthError:
            return False

    def _origin(self, request: Request) -> str:
        hosts = request.headers.getlist("host")
        host = hosts[0].lower() if len(hosts) == 1 else ""
        if self.public_origin:
            expected = self.public_origin
            valid_host = "https://" + host == expected
        else:
            expected = "http://" + host
            match = _LOCAL.fullmatch(host)
            valid_host = match and int(match[1] or 80) <= 65535
        origins = request.headers.getlist("origin")
        if not valid_host or (
            origins != [expected] and (origins or request.method not in {"GET", "HEAD"})
        ):
            raise AuthError(403, "origin", "請從管理介面的同一來源操作。")
        return expected

    def login(self, request: Request, response: Response, password: str) -> str:
        origin = self._origin(request)
        content_types = request.headers.getlist("content-type")
        if (
            len(content_types) != 1
            or content_types[0].partition(";")[0].strip().lower() != "application/json"
        ):
            raise AuthError(415, "content_type", "登入需要 JSON。")
        with _database(self.data_dir) as db:
            # Serialize expensive checks across processes and make rotation atomic
            # with respect to verification, session issuance and failed attempts.
            db.execute("BEGIN IMMEDIATE")
            now = int(time())
            db.execute(
                "DELETE FROM failures WHERE occurred <= ?", (now - FAILURE_WINDOW,)
            )
            if (
                db.execute("SELECT COUNT(*) FROM failures").fetchone()[0]
                >= MAX_FAILURES
            ):
                raise AuthError(429, "rate_limited", "登入嘗試過多，請稍後再試。")
            row = db.execute("SELECT salt, digest FROM admin").fetchone()
            valid = (
                row
                and len(password) <= 256
                and secrets.compare_digest(_password_hash(password, row[0]), row[1])
            )
            if valid:
                token = secrets.token_hex(32)
                previous = _session_digest(request.cookies.get(self.cookie, ""))
                db.execute(
                    "DELETE FROM sessions WHERE expires <= ? OR digest = ?",
                    (now, previous),
                )
                db.execute(
                    "INSERT INTO sessions VALUES (?, ?, ?)",
                    (_session_digest(token), origin, now + SESSION_SECONDS),
                )
                db.execute("DELETE FROM failures")
            else:
                db.execute("INSERT INTO failures VALUES (?)", (now,))
        if not valid:  # after commit, so the failure counts
            raise AuthError(401, "invalid_credentials", "登入失敗。")
        response.set_cookie(
            self.cookie,
            token,
            max_age=SESSION_SECONDS,
            path="/",
            secure=bool(self.public_origin),
            httponly=True,
            samesite="strict",
        )
        return _csrf(token)

    def require(self, request: Request) -> str:
        origin = self._origin(request)
        token = request.cookies.get(self.cookie, "")
        with _database(self.data_dir) as db:
            row = db.execute(
                "SELECT 1 FROM sessions WHERE digest = ? AND origin = ? AND expires > ?",
                (_session_digest(token), origin, int(time())),
            ).fetchone()
        if not row:
            raise AuthError(401, "unauthorized", "請先登入。")
        csrf = _csrf(token)
        if request.method not in {"GET", "HEAD"}:
            supplied = request.headers.getlist("x-csrf-token")
            if len(supplied) != 1 or not secrets.compare_digest(
                supplied[0].encode(), csrf.encode()
            ):
                raise AuthError(403, "csrf", "請重新載入管理介面。")
        return csrf

    def logout(self, request: Request, response: Response) -> None:
        self.require(request)
        with _database(self.data_dir) as db:
            db.execute(
                "DELETE FROM sessions WHERE digest = ?",
                (_session_digest(request.cookies[self.cookie]),),
            )
        response.delete_cookie(
            self.cookie,
            path="/",
            secure=bool(self.public_origin),
            httponly=True,
            samesite="strict",
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="設定或重設管理員密碼，撤銷所有登入。")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="從管線或私人檔案讀取單行 UTF-8 密碼，不再提示確認。",
    )
    args = parser.parse_args()
    try:
        if args.password_stdin:
            if sys.stdin.isatty():
                parser.error("請透過管線或私人檔案輸入密碼。")
            # 256 UTF-8 characters, optional CRLF and one overflow byte.
            raw = sys.stdin.buffer.read(256 * 4 + 3)
            try:
                password = raw.removesuffix(b"\n").removesuffix(b"\r").decode()
            except UnicodeDecodeError:
                parser.error("密碼必須使用 UTF-8。")
            if "\n" in password or "\r" in password:
                parser.error("請僅輸入一行密碼。")
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                password = getpass("新密碼：")
                if password != getpass("確認新密碼："):
                    parser.error("兩次密碼不符。")
        set_password(args.data_dir, password)
    except (GetPassWarning, EOFError, KeyboardInterrupt):
        parser.error("請使用可隱藏輸入的互動終端機。")
    except (AuthError, ValueError) as exc:
        parser.error(str(exc))
    print("管理員密碼已設定，所有工作階段已撤銷。")


if __name__ == "__main__":
    main()
