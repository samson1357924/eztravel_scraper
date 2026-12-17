"""Offline authentication checks using temporary credentials and ASGI requests."""

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import multiprocessing
from pathlib import Path
import sys

from fastapi import Request, Response
import pytest

from backend import auth

PASSWORD = "fixture password 測試"
HOST = "127.0.0.1:8000"
ORIGIN = "http://" + HOST


def request(
    method="POST",
    host=HOST,
    origin=ORIGIN,
    *,
    cookie="",
    csrf="",
    media="application/json",
    extra=(),
):
    headers = [("host", host), ("content-type", media)]
    if origin:
        headers.append(("origin", origin))
    if cookie:
        headers.append(("cookie", cookie))
    if csrf:
        headers.append(("x-csrf-token", csrf))
    headers.extend(extra)
    return Request(
        {
            "type": "http",
            "method": method,
            "headers": [(k.encode(), v.encode()) for k, v in headers],
        }
    )


def login(service, req=None):
    response = Response()
    csrf = service.login(req or request(), response, PASSWORD)
    header = response.headers["set-cookie"]
    assert "HttpOnly" in header and "SameSite=strict" in header and "Path=/" in header
    assert "Domain=" not in header
    assert ("Secure" in header) == bool(service.public_origin)
    return header.split(";")[0], csrf


@pytest.fixture
def service(tmp_path):
    auth.set_password(tmp_path, PASSWORD)
    return auth.Auth(tmp_path)


def test_private_storage_and_cli(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "private"
    with pytest.raises(auth.AuthError, match="管理員密碼"):
        auth.Auth(folder)
    assert not folder.exists()
    monkeypatch.setattr(sys, "argv", ["backend.auth", "--data-dir", str(folder)])
    prompts = iter((PASSWORD, "mismatch", PASSWORD, PASSWORD))
    monkeypatch.setattr(auth, "getpass", lambda prompt: next(prompts))
    with pytest.raises(SystemExit):
        auth.main()
    assert not folder.exists()
    auth.main()
    output = capsys.readouterr()
    assert PASSWORD not in output.out + output.err
    db = folder / "web-auth.sqlite3"
    assert folder.stat().st_mode & 0o777 == 0o700
    assert db.stat().st_mode & 0o777 == 0o600
    service = auth.Auth(folder)
    cookie, csrf = login(service)
    data = db.read_bytes()
    for secret in (PASSWORD, cookie.split("=")[1], csrf):
        assert secret.encode() not in data
    db.chmod(0o644)
    with pytest.raises(auth.AuthError):
        service.require(request(cookie=cookie, csrf=csrf))
    db.chmod(0o600)
    db.rename(folder / "other")
    db.symlink_to("other")
    with pytest.raises(auth.AuthError):
        auth.Auth(folder)
    db.unlink()
    folder.chmod(0o755)
    with pytest.raises(auth.AuthError):
        auth.set_password(folder, PASSWORD)
    assert not db.exists()


@pytest.mark.parametrize("password", ["", "too short", " " * 12, "x" * 257])
def test_invalid_password(tmp_path, password):
    with pytest.raises(ValueError):
        auth.set_password(tmp_path, password)
    assert not list(tmp_path.iterdir())


def test_bind_requires_https():
    for host in ("127.0.0.1", "::1", "localhost"):
        auth.validate_bind(host, None)
    for origin in (
        None,
        "",
        "http://site.test",
        "https://*",
        "https://a@site.test",
        "https://site.test/x",
        "https://site.test:65536",
        "https://site.test?x",
        "https://site.test#x",
        "https://bad name.test",
        "https://site.test:0",
    ):
        with pytest.raises(ValueError):
            auth.validate_bind("0.0.0.0", origin)
    auth.validate_bind("0.0.0.0", "https://example.test:8443")


def test_container_loopback_is_explicit():
    auth.validate_bind("0.0.0.0", None, container_loopback=True)
    for host, origin in (
        ("127.0.0.1", None),
        ("192.0.2.1", None),
        ("0.0.0.0", "https://site.test"),
    ):
        with pytest.raises(ValueError):
            auth.validate_bind(host, origin, container_loopback=True)


def test_origin_and_media_checks(service):
    for req in (
        request(origin=None),
        request(origin="null"),
        request(origin="http://127.0.0.1:8080"),
        request(host="site.test", origin="http://site.test"),
        request(extra=[("host", HOST)]),
        request(extra=[("origin", ORIGIN)]),
        request(host="127.0.0.1.attacker.test", extra=[("x-forwarded-host", HOST)]),
    ):
        with pytest.raises(auth.AuthError) as error:
            service.login(req, Response(), PASSWORD)
        assert error.value.code == "origin"
    for req in (
        request(media="text/plain"),
        request(extra=[("content-type", "application/json")]),
    ):
        with pytest.raises(auth.AuthError) as error:
            service.login(req, Response(), PASSWORD)
        assert error.value.status_code == 415
    hostname = "localhost:5173"
    cookie, csrf = login(service, request(host=hostname, origin="http://" + hostname))
    assert service.require(request("GET", hostname, None, cookie=cookie)) == csrf
    with pytest.raises(auth.AuthError):
        service.require(request("GET", "localhost:8000", None, cookie=cookie))


def test_secure_cookie_and_session_binding(service, tmp_path):
    origin = "https://example.test:8443"
    host = "example.test:8443"
    secure = auth.Auth(tmp_path, origin + "/")
    cookie, csrf = login(secure, request(host=host, origin=origin))
    assert cookie.startswith("__Host-")
    for method in ("POST", "DELETE", "PUT", "PATCH"):
        assert (
            secure.require(request(method, host, origin, cookie=cookie, csrf=csrf))
            == csrf
        )
        for req in (
            request(method, host, None, cookie=cookie, csrf=csrf),
            request(method, host, origin, cookie=cookie),
            request(method, host, origin, cookie=cookie, csrf="wrong"),
            request(
                method,
                host,
                origin,
                cookie=cookie,
                csrf=csrf,
                extra=[("x-csrf-token", csrf)],
            ),
            request(method, host, "http://" + host, cookie=cookie, csrf=csrf),
            request(
                method,
                HOST,
                origin,
                cookie=cookie,
                csrf=csrf,
                extra=[("x-forwarded-host", host)],
            ),
        ):
            with pytest.raises(auth.AuthError) as error:
                secure.require(req)
            assert error.value.status_code == 403
    with pytest.raises(auth.AuthError):
        service.require(
            request("GET", origin=None, cookie=cookie.removeprefix("__Host-"))
        )


def check_in_other_process(folder: Path, cookie: str):
    return auth.Auth(folder).require(request("GET", origin=None, cookie=cookie))


def test_session_rotation_expiry_and_revocation(service, tmp_path, monkeypatch):
    cookie, csrf = login(service)
    with ProcessPoolExecutor(
        max_workers=1, mp_context=multiprocessing.get_context("spawn")
    ) as worker:
        assert (
            worker.submit(check_in_other_process, tmp_path, cookie).result(timeout=20)
            == csrf
        )
    other = auth.Auth(tmp_path)
    replacement, new_csrf = login(other, request(cookie=cookie))
    assert replacement != cookie and new_csrf != csrf
    with pytest.raises(auth.AuthError):
        service.require(request(cookie=cookie, csrf=csrf))
    independent, its_csrf = login(service)
    response = Response()
    service.logout(request(cookie=replacement, csrf=new_csrf), response)
    assert "Max-Age=0" in response.headers["set-cookie"]
    with pytest.raises(auth.AuthError):
        other.require(request(cookie=replacement, csrf=new_csrf))
    assert other.require(request(cookie=independent, csrf=its_csrf)) == its_csrf
    auth.set_password(tmp_path, PASSWORD + "changed")
    with pytest.raises(auth.AuthError):
        other.require(request(cookie=independent, csrf=its_csrf))
    with pytest.raises(auth.AuthError):
        login(service)
    response = Response()
    now = int(auth.time())
    monkeypatch.setattr(auth, "time", lambda: now)
    token = other.login(request(), response, PASSWORD + "changed")
    new_cookie = response.headers["set-cookie"].split(";")[0]
    now += auth.SESSION_SECONDS
    with pytest.raises(auth.AuthError):
        service.require(request(cookie=new_cookie, csrf=token))


def test_global_login_limit_concurrent_and_restart(service, tmp_path, monkeypatch):
    now = int(auth.time())
    monkeypatch.setattr(auth, "time", lambda: now)

    def attempt(index):
        req = request(extra=[("x-forwarded-for", f"192.0.2.{index}")])
        with pytest.raises(auth.AuthError) as error:
            auth.Auth(tmp_path).login(req, Response(), "test wrong password")
        assert "password" not in str(error.value)
        return error.value.status_code

    with ThreadPoolExecutor(max_workers=4) as workers:
        assert sorted(workers.map(attempt, range(7))) == [401] * 5 + [429] * 2
    now += auth.FAILURE_WINDOW - 1
    with pytest.raises(auth.AuthError) as error:
        login(auth.Auth(tmp_path))
    assert error.value.status_code == 429
    now += 1
    login(service)


def test_stdin_password_cli(tmp_path, monkeypatch, capsys):
    from io import BytesIO, TextIOWrapper

    monkeypatch.setattr(
        sys, "argv", ["backend.auth", "--data-dir", str(tmp_path), "--password-stdin"]
    )
    secret = PASSWORD.encode()
    for raw in (b"", secret + b"\nextra", secret + b"\xff", b"x" * 4096):
        monkeypatch.setattr(sys, "stdin", TextIOWrapper(BytesIO(raw)))
        with pytest.raises(SystemExit):
            auth.main()
        assert not list(tmp_path.iterdir())
    monkeypatch.setattr(sys, "stdin", TextIOWrapper(BytesIO(secret + b"\r\n")))
    auth.main()
    output = capsys.readouterr()
    assert PASSWORD not in output.out + output.err
    login(auth.Auth(tmp_path))
