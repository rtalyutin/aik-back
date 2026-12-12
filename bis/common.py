import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StringConstraints

from .db import DB

ID = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9._:-]+$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Input(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, allow_inf_nan=False
    )


def uid(prefix=""):
    return prefix + secrets.token_hex(12)


def token():
    return secrets.token_urlsafe(32)


def now(seconds=0):
    return (
        (datetime.now(UTC) + timedelta(seconds=seconds))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def utc(value: str):
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            raise ValueError
        return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError) as e:
        raise Problem(422, "INVALID_DATE") from e


def encode(data):
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(value: str | bytes):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def console(request: Request) -> bool:
    """Opt-in presentation fields. The default wire format stays compatible with SA-30."""
    return request.headers.get("x-bis-view") == "console"


class Problem(Exception):
    def __init__(self, status, code, **extra):
        super().__init__(code)
        self.status = status
        self.code = code
        self.extra = extra

    def response(self, request: Request):
        data = {"code": self.code, **self.extra}
        if request.url.path.startswith("/cloud/v1/jobs"):
            data = {"code": self.code}
            data.update(
                type=f"urn:karaoke:problem:{self.code.lower()}",
                title=self.code,
                status=self.status,
                correlation_id=request.state.trace,
            )
        elif request.url.path.startswith("/cloud/"):
            data["correlation_id"] = request.state.trace
        return JSONResponse(data, self.status, media_type="application/problem+json")


def require(ok, code="NOT_FOUND", status=404, **extra):
    if not ok:
        raise Problem(status, code, **extra)


def expected(actual, expected_rev, code="STALE_REVISION"):
    require(actual == expected_rev, code, 409, current_revision=actual)


def bearer(request: Request):
    header = request.headers.get("authorization", "")
    return header[7:] if header.lower().startswith("bearer ") else ""


class Receipt:
    """Caller checks authority before looking up an old operation."""

    def __init__(self, db: DB, scope: str, actor: str, key: str, data):
        require(key and len(key) <= 128, "INVALID_INPUT", 400)
        self.db = db
        self.params = {
            "scope": scope,
            "actor": actor,
            "op_key": key,
            "fingerprint": digest(encode(data)),
        }
        db.lock("receipt:" + scope + ":" + key)
        row = db.one("SELECT * FROM receipts WHERE scope=:scope AND op_key=:op_key", **self.params)
        self.previous = None
        if row:
            require(
                row["actor"] == actor and row["fingerprint"] == self.params["fingerprint"],
                "KEY_CONFLICT",
                409,
            )
            self.previous = json.loads(row["response"])

    def save(self, data):
        self.db.insert("receipts", **self.params, response=encode(data), created_at=now())
        return data


def receipt(db, scope, key, actor):
    row = db.one(
        "SELECT response FROM receipts WHERE scope=:s AND op_key=:k AND actor=:a",
        s=scope,
        k=key,
        a=actor,
    )
    require(row, "RECEIPT_NOT_FOUND", 404)
    return json.loads(row["response"])
