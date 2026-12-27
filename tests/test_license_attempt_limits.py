import pytest
from fastapi import HTTPException, Request

from server import app as service

PASSWORD = "correct-password-123"


def origin(host="203.0.113.10"):
    return Request({"type": "http", "headers": [], "client": (host, 50000)})


def sign_in(password=PASSWORD, host="203.0.113.10", username="demo-user"):
    return service.login(
        service.LoginRequest(username=username, password=password, machine_id="c" * 32), origin(host))


def status_of(call):
    with pytest.raises(HTTPException) as caught:
        call()
    return caught.value.status_code


@pytest.fixture(autouse=True)
def account(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "limits.sqlite3")
    monkeypatch.setattr(service, "OFFLINE_SIGNING_KEY_PATH", tmp_path / "signer.pem")
    monkeypatch.setattr(service, "account_limiter", service.AttemptLimiter(5))
    monkeypatch.setattr(service, "client_limiter", service.AttemptLimiter(30))
    service.init_db()
    now = service.iso(service.utc_now())
    with service.db() as connection:
        connection.execute(
            "INSERT INTO licenses(license_id,key_hash,machine_id,plan,issued_at,created_at) VALUES(?,?,?,?,?,?)",
            ("a" * 32, "b" * 64, "C" * 32, "unlimited", now, now))
        connection.execute(
            "INSERT INTO users(username,username_norm,password_hash,license_id,created_at) VALUES(?,?,?,?,?)",
            ("demo-user", "demo-user", service.password_hasher.hash(PASSWORD), "a" * 32, now))


def test_sixth_guess_is_rejected_even_with_the_right_password():
    assert [status_of(lambda: sign_in("wrong")) for _ in range(5)] == [401] * 5
    with pytest.raises(HTTPException) as caught:
        sign_in()
    assert caught.value.status_code == 429
    assert 1 <= int(caught.value.headers["Retry-After"]) <= service.ATTEMPT_WINDOW_SECONDS + 1


def test_a_stranger_cannot_lock_out_the_owner():
    for _ in range(6):
        status_of(lambda: sign_in("wrong", host="198.51.100.7"))
    assert sign_in()["username"] == "demo-user"


def test_success_clears_previous_failures():
    for _ in range(3):
        for _ in range(4):
            assert status_of(lambda: sign_in("wrong")) == 401
        assert sign_in()["session_token"]


def test_one_client_cannot_spray_many_usernames():
    codes = [status_of(lambda: sign_in("wrong", username=f"user-{i}")) for i in range(31)]
    assert codes == [401] * 30 + [429]


def test_window_expires(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(service.time, "monotonic", lambda: clock[0])
    limiter = service.AttemptLimiter(1, window=60)
    limiter.consume("a")
    assert status_of(lambda: limiter.consume("a")) == 429
    clock[0] += 61
    limiter.consume("a")


def test_tracking_is_bounded():
    limiter = service.AttemptLimiter(1, capacity=3)
    for key in "abcd":
        limiter.consume(key)
    assert list(limiter.entries) == ["b", "c", "d"]


def test_ipv6_addresses_share_their_network():
    assert service.client_address(origin("2001:db8::1")) == service.client_address(origin("2001:db8::ffff"))
    assert service.client_address(origin("2001:db8::1")) != service.client_address(origin("2001:db8:0:1::1"))


def test_temporary_password_guesses_are_limited():
    def change():
        return service.change_temporary_password(service.TemporaryPasswordChangeRequest(
            username="demo-user", temporary_password="wrong-temporary-1", new_password="new-password-1234"), origin())
    assert [status_of(change) for _ in range(6)] == [401] * 5 + [429]


def test_password_is_verified_without_blocking_other_writers(monkeypatch):
    class Hasher:
        def verify(self, *_):
            with service.db() as connection:
                connection.execute("PRAGMA busy_timeout = 0")
                connection.execute("UPDATE users SET last_login_at=NULL")
            return True

    monkeypatch.setattr(service, "password_hasher", Hasher())
    assert sign_in()["session_token"]


def test_password_reset_during_verification_rejects_the_old_password(monkeypatch):
    class Hasher:
        def verify(self, *_):
            with service.db() as connection:
                connection.execute("UPDATE users SET password_hash='replaced'")
            return True

    monkeypatch.setattr(service, "password_hasher", Hasher())
    assert status_of(sign_in) == 401
