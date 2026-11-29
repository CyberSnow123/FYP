"""Every error leaves the API in the standard shape, and leaks nothing."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from nigehban_contracts import ErrorBody, ErrorCode

from app.core.errors import ApiError


def _check(res, status: int, code: ErrorCode) -> dict:
    assert res.status_code == status
    body = ErrorBody.model_validate(res.json())  # exactly {"error": {"code", "message"}}
    assert body.error.code == code
    return res.json()["error"]


def test_unknown_route_is_not_found(client: TestClient):
    err = _check(client.get("/api/does-not-exist"), 404, ErrorCode.NOT_FOUND)
    assert "does-not-exist" not in err["message"]


def test_wrong_method_uses_the_same_shape(client: TestClient):
    _check(client.delete("/api/health"), 405, ErrorCode.NOT_FOUND)


def test_unexpected_exception_is_a_500_without_details(app: FastAPI, client: TestClient, caplog):
    @app.get("/api/_boom")
    def boom() -> None:
        raise RuntimeError(r"secret detail at C:\Users\someone\file.py")

    res = client.get("/api/_boom")
    _check(res, 500, ErrorCode.INTERNAL_ERROR)
    assert "secret" not in res.text and "Traceback" not in res.text and "C:" not in res.text
    assert "secret detail" in caplog.text  # the traceback is logged, not returned


def test_api_error_is_rendered(app: FastAPI, client: TestClient):
    @app.get("/api/_teapot")
    def teapot() -> None:
        raise ApiError(409, ErrorCode.INVALID_TRANSITION, "Cannot do that.")

    err = _check(client.get("/api/_teapot"), 409, ErrorCode.INVALID_TRANSITION)
    assert err["message"] == "Cannot do that."


def test_query_validation_error_names_the_field_only(app: FastAPI, client: TestClient):
    @app.get("/api/_page")
    def page(page: int = 1) -> dict:
        return {"page": page}

    res = client.get("/api/_page", params={"page": "abc-secret"})
    err = _check(res, 422, ErrorCode.VALIDATION_ERROR)
    assert err["message"].startswith("page:")
    assert "abc-secret" not in res.text


def test_health_still_works_with_handlers(client: TestClient):
    assert client.get("/api/health").status_code == 200


def test_broken_json_names_the_body_not_an_offset(client):
    res = client.post(
        "/api/auth/login",
        content=b'{"username": "a", "password": ',  # cut off mid-document
        headers={"Content-Type": "application/json"},
    )
    assert res.status_code == 422
    assert res.json()["error"]["message"].startswith("body: ")


# ---- centralised handling without a database -------------------------------------------
# These build the app without the test-DB fixtures, so they run even when Postgres is down.

import logging  # noqa: E402

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from pydantic import BaseModel  # noqa: E402
from sqlalchemy.exc import IntegrityError, OperationalError  # noqa: E402
from sqlalchemy.exc import TimeoutError as PoolTimeoutError  # noqa: E402

from app.db.session import get_db, make_engine  # noqa: E402
from app.main import create_app  # noqa: E402

DB_SECRET = "postgresql+psycopg://nigehban:hunter2@db.internal:5432/nigehban"
SQL_SECRET = "SELECT password_hash FROM users WHERE username = %(u)s"
ORIGIN = "http://localhost:5173"


@pytest.fixture
def bare_app() -> FastAPI:
    return create_app()


@pytest.fixture
def bare_client(bare_app: FastAPI) -> TestClient:
    # raise_server_exceptions stays on: a handled error must not be re-raised to the server.
    return TestClient(bare_app)


def _leaks_nothing(res) -> None:
    for secret in ("hunter2", "db.internal", "password_hash", "SELECT", "Traceback", "psycopg"):
        assert secret not in res.text, secret


def _records(caplog, name: str = "nigehban.api") -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == name]


@pytest.mark.parametrize(
    "exc",
    [
        OperationalError(SQL_SECRET, {"u": "x"}, Exception(f"could not connect to {DB_SECRET}")),
        PoolTimeoutError("QueuePool limit of size 5 overflow 10 reached"),
    ],
    ids=["operational", "pool-timeout"],
)
def test_database_unavailable_is_a_503(bare_app, bare_client, caplog, exc):
    @bare_app.get("/api/_db_down")
    def db_down() -> None:
        raise exc

    res = bare_client.get("/api/_db_down")
    err = _check(res, 503, ErrorCode.DATABASE_UNAVAILABLE)
    assert err["message"] == "The database is temporarily unavailable. Please try again."
    _leaks_nothing(res)
    [record] = _records(caplog)  # logged once, with the traceback
    assert record.levelno == logging.ERROR and record.exc_info is not None


def test_unreachable_database_on_a_real_route_is_a_503(bare_app, bare_client, caplog):
    # Nothing listens on port 1, so the first query fails to connect.
    engine = make_engine("postgresql+psycopg://nigehban:hunter2@127.0.0.1:1/nigehban")

    def _get_db():
        from sqlalchemy.orm import Session

        with Session(engine) as session:
            yield session

    bare_app.dependency_overrides[get_db] = _get_db
    res = bare_client.post("/api/auth/login", json={"username": "admin", "password": "x" * 12})
    _check(res, 503, ErrorCode.DATABASE_UNAVAILABLE)
    _leaks_nothing(res)
    assert "127.0.0.1" not in res.text
    assert len(_records(caplog)) == 1


def test_other_database_errors_are_a_generic_500(bare_app, bare_client, caplog):
    @bare_app.get("/api/_db_bug")
    def db_bug() -> None:
        raise IntegrityError(SQL_SECRET, {"u": "x"}, Exception("duplicate key"))

    res = bare_client.get("/api/_db_bug")
    _check(res, 500, ErrorCode.INTERNAL_ERROR)
    _leaks_nothing(res)
    assert len(_records(caplog)) == 1


def test_unexpected_error_is_logged_once_and_not_reraised(bare_app, bare_client, caplog):
    @bare_app.get("/api/_crash")
    def crash() -> None:
        raise KeyError("token=abc123")

    res = bare_client.get("/api/_crash")  # would raise here if the server saw the exception
    err = _check(res, 500, ErrorCode.INTERNAL_ERROR)
    assert err["message"] == "Something went wrong on the server."
    assert "abc123" not in res.text
    [record] = _records(caplog)
    assert record.exc_info is not None and record.exc_info[0] is KeyError


def test_unexpected_500_keeps_cors_headers(bare_app, bare_client):
    @bare_app.get("/api/_crash")
    def crash() -> None:
        raise RuntimeError("boom")

    res = bare_client.get("/api/_crash", headers={"Origin": ORIGIN})
    assert res.status_code == 500
    assert res.headers.get("access-control-allow-origin") == ORIGIN


def test_http_exception_keeps_its_status(bare_app, bare_client, caplog):
    @bare_app.get("/api/_forbidden")
    def nope() -> None:
        raise HTTPException(status_code=403, detail="internal reason")

    res = bare_client.get("/api/_forbidden")
    _check(res, 403, ErrorCode.FORBIDDEN)
    assert "internal reason" not in res.text
    assert _records(caplog) == []  # expected answers are not logged as errors


def test_missing_bearer_token_is_still_a_401_with_header(bare_client):
    res = bare_client.get("/api/auth/me")
    _check(res, 401, ErrorCode.UNAUTHORIZED)
    assert res.headers["WWW-Authenticate"] == "Bearer"


def test_body_validation_error_is_structured(bare_app, bare_client):
    class Payload(BaseModel):
        count: int

    @bare_app.post("/api/_payload")
    def payload(body: Payload) -> dict:
        return body.model_dump()

    res = bare_client.post("/api/_payload", json={"count": "not-a-number-secret"})
    err = _check(res, 422, ErrorCode.VALIDATION_ERROR)
    assert err["message"].startswith("count:")
    assert "not-a-number-secret" not in res.text


def test_successful_responses_are_unchanged(bare_app, bare_client):
    @bare_app.get("/api/_ok")
    def ok() -> dict:
        return {"value": 1}

    assert bare_client.get("/api/_ok").json() == {"value": 1}
