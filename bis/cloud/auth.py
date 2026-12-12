from contextlib import contextmanager
from typing import Literal

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import APIRouter, Request, Response
from pydantic import Field

from ..common import ID, Input, Label, Problem, bearer, digest, encode, now, require, token, uid
from ..db import DB, tx

router = APIRouter()
MANAGER = "manager"
HOST = "host"
ENGINEER = "sound_engineer"
PREP = (HOST, ENGINEER)
hash_password = PasswordHasher()


def principal(db: DB, request: Request, roles=()):
    credential = bearer(request) or request.cookies.get("staff_session", "")
    user = db.one(
        """SELECT m.room_id,m.staff_id,m.role,s.display_name,r.name AS room_name,
        r.territory,r.venue_id,v.name AS venue_name,t.expires_at,a.idle_until
        FROM sessions t JOIN session_activity a ON a.token_hash=t.token_hash JOIN memberships m ON m.staff_id=t.staff_id AND m.room_id=t.room_id
        JOIN staff s ON s.id=m.staff_id JOIN rooms r ON r.id=m.room_id JOIN venues v ON v.id=r.venue_id
        WHERE t.token_hash=:h AND t.expires_at>:at AND a.idle_until>:at AND m.state='active'
        AND (m.valid_until IS NULL OR m.valid_until>:at)""",
        h=digest(credential),
        at=now(),
    )
    require(user, "SESSION_INVALID", 401)
    require(not roles or user["role"] in roles, "ACCESS_DENIED", 403)
    return user


@contextmanager
def cloud(request: Request, *roles, write=False):
    with tx(request.app.state.cloud, read=not write) as db:
        user = principal(db, request, roles)
        if write:
            db.lock("venue:" + user["venue_id"])
            user = principal(db, request, roles)
        yield db, user


@contextmanager
def station_access(request: Request, station_id: str | None = None, write=False):
    with tx(request.app.state.cloud, read=not write) as db:
        q = """SELECT s.*, r.venue_id, r.name AS room_name, r.territory FROM stations s
             JOIN rooms r ON r.id=s.room_id WHERE s.key_hash=:h AND s.active=1"""
        credential = bearer(request)
        require(credential, "SESSION_INVALID", 401)
        if write:
            q += " FOR UPDATE OF s" if db.postgres else ""
        station = db.one(q, h=digest(credential))
        require(station, "ACCESS_DENIED", 403)
        require(not station_id or station["id"] == station_id)
        yield db, station


def audit(db, user, operation, object_id, detail):
    db.insert(
        "audit_log",
        id=uid(),
        actor=user["staff_id"],
        room_id=user["room_id"],
        operation=operation,
        object_id=object_id,
        detail=encode(detail),
        created_at=now(),
    )


class Login(Input):
    model_config = {"str_strip_whitespace": False}
    login: Label
    password: str = Field(min_length=1, max_length=512)
    room_id: ID | None = None


class DemoLogin(Input):
    role: Literal["host", "manager", "sound_engineer"]


def session(db, request, response, staff_id, room):
    cfg = request.app.state.cfg
    options = db.rows(
        """SELECT m.room_id,m.role,r.name,v.name AS venue_name,m.valid_until
        FROM memberships m JOIN rooms r ON r.id=m.room_id JOIN venues v ON r.venue_id=v.id
        WHERE staff_id=:s AND state='active' AND (valid_until IS NULL OR valid_until>:at)""",
        s=staff_id,
        at=now(),
    )
    require(options, "ACCESS_DENIED", 403)
    if room is None and len(options) > 1:
        return {"rooms": options}
    chosen = next((x for x in options if not room or room == x["room_id"]), None)
    require(chosen, "ACCESS_DENIED", 403)
    secret = token()
    until = now(cfg.session_seconds)
    expires = min(until, chosen["valid_until"] or until)
    db.insert(
        "sessions",
        token_hash=digest(secret),
        staff_id=staff_id,
        room_id=chosen["room_id"],
        expires_at=expires,
    )
    db.insert(
        "session_activity",
        token_hash=digest(secret),
        idle_until=min(expires, now(cfg.idle_seconds)),
        updated_at=now(),
    )
    response.set_cookie(
        "staff_session",
        secret,
        httponly=True,
        secure=cfg.secure_cookies and not cfg.demo,
        samesite="strict",
        path="/cloud/v1",
        max_age=cfg.session_seconds,
    )
    # Bearer clients keep their own per-tab session for the LAN API.
    return {
        "access_token": secret,
        "expires_at": expires,
        "room_id": chosen["room_id"],
        "role": chosen["role"],
    }


@router.post("/auth/login")
def login(request: Request, response: Response, body: Login):
    with tx(request.app.state.cloud, read=True) as db:
        staff = db.one("SELECT * FROM staff WHERE login=:login", login=body.login.casefold())
    try:
        # Keep the cost similar for unknown accounts.
        hash_password.verify(
            staff["password_hash"] if staff else request.app.state.dummy_hash, body.password
        )
    except VerificationError as e:
        raise Problem(401, "BAD_CREDENTIALS") from e
    require(staff, "BAD_CREDENTIALS", 401)
    with tx(request.app.state.cloud) as db:
        return session(db, request, response, staff["id"], body.room_id)


@router.post("/auth/demo")
def demo_login(request: Request, response: Response, body: DemoLogin):
    require(request.app.state.cfg.demo)
    with tx(request.app.state.cloud) as db:
        return session(db, request, response, "demo-" + body.role, request.app.state.cfg.room_id)


@router.get("/auth/me")
def me(request: Request):
    with cloud(request) as (db, user):
        config = db.one(
            "SELECT registry_url,time_zone FROM venue_settings WHERE venue_id=:v",
            v=user["venue_id"],
        )
        return {**user, **(config or {"registry_url": None, "time_zone": "UTC"})}


@router.post("/auth/activity")
def activity(request: Request):
    # Only explicit foreground activity extends inactivity, never the absolute deadline.
    with cloud(request, write=True) as (db, user):
        end = min(user["expires_at"], now(request.app.state.cfg.idle_seconds))
        db.run(
            "UPDATE session_activity SET idle_until=:u,updated_at=:t WHERE token_hash=:h",
            u=end,
            t=now(),
            h=digest(bearer(request) or request.cookies.get("staff_session", "")),
        )
        return {"idle_until": end, "expires_at": user["expires_at"]}


@router.post("/auth/logout", status_code=204)
def logout(request: Request, response: Response):
    with tx(request.app.state.cloud) as db:
        db.run(
            "DELETE FROM sessions WHERE token_hash=:h",
            h=digest(bearer(request) or request.cookies.get("staff_session", "")),
        )
    response.delete_cookie("staff_session", path="/cloud/v1")
