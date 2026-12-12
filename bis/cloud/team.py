from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import Field

from ..common import ID, Input, Label, console, digest, expected, now, require, token, uid, utc
from ..db import tx
from .auth import MANAGER, audit, cloud, hash_password
from .repertoire import Revoke, find, mutation

router = APIRouter()
Role = Literal["host", "sound_engineer"]


class Invitation(Input):
    expected_revision: Literal[0]
    staff_ref: Label
    role: Role
    room_id: ID
    expires_at: Label


@router.post("/staff-invitations")
def invite(request: Request, response: Response, body: Invitation):
    with cloud(request, MANAGER, write=True) as (db, user):
        require(user["room_id"] == body.room_id)
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        login = body.staff_ref.casefold()
        require(
            not db.value("SELECT id FROM staff WHERE login=:login", login=login),
            "ACCOUNT_EXISTS",
            409,
        )
        expiry = utc(body.expires_at)
        require(now() < expiry, "INVALID_DATE", 422)
        key = token()
        invitation_id = uid("I-")
        db.insert(
            "staff_invites",
            id=invitation_id,
            token_hash=digest(key),
            staff_ref=login,
            room_id=body.room_id,
            role=body.role,
            state="pending",
            revision=1,
            expires_at=expiry,
            created_by=user["staff_id"],
        )
        audit(db, user, "staff.invite", invitation_id, body.model_dump())
        response.status_code = 201
        # The token is shown only once. Never persist its plaintext in a receipt.
        saved = op.save({"id": invitation_id, "revision": 1, "state": "pending"})
        if console(request):
            return {**saved, "invite_token": key}
        response.headers["X-Invite-Token"] = key
        return saved


@router.post("/staff-invitations/{invite_id}/revoke")
def revoke(request: Request, invite_id: ID, body: Revoke):
    with cloud(request, MANAGER, write=True) as (db, user):
        row = find(db, "staff_invites", invite_id, user)
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        expected(row["revision"], body.expected_revision, "STALE")
        require(row["state"] == "pending", "INVALID_STATE", 409)
        db.run(
            "UPDATE staff_invites SET revision=revision+1,state='revoked' WHERE id=:i", i=invite_id
        )
        audit(db, user, "staff.revoke_invite", invite_id, body.model_dump())
        return op.save({"id": invite_id, "revision": row["revision"] + 1, "state": "revoked"})


class Accept(Input):
    model_config = {"str_strip_whitespace": False}
    invite_token: Label
    display_name: Label
    password: str = Field(min_length=12, max_length=512)


@router.post("/auth/accept-invitation")
def accept(request: Request, body: Accept):
    with tx(request.app.state.cloud) as db:
        q = "SELECT * FROM staff_invites WHERE token_hash=:h AND state='pending' AND expires_at>:at"
        row = db.one(
            q + (" FOR UPDATE" if db.postgres else ""), h=digest(body.invite_token), at=now()
        )
        require(row, "INVITE_INVALID", 404)
        require(
            not db.value("SELECT id FROM staff WHERE login=:l", l=row["staff_ref"]),
            "ACCOUNT_EXISTS",
            409,
        )
        staff_id = uid("U-")
        db.insert(
            "staff",
            id=staff_id,
            login=row["staff_ref"],
            password_hash=hash_password.hash(body.password),
            display_name=body.display_name,
        )
        db.insert(
            "memberships",
            staff_id=staff_id,
            room_id=row["room_id"],
            role=row["role"],
            state="active",
            valid_until=row["expires_at"],
        )
        db.run("UPDATE staff_invites SET revision=revision+1,state='used' WHERE id=:i", i=row["id"])
        return {"login": row["staff_ref"], "room_id": row["room_id"]}


class Update(Input):
    expected_revision: int = Field(ge=1)
    role: Role
    state: Literal["active", "revoked"]
    valid_until: Label | None


@router.put("/staff/{staff_id}/assignments/{room_id}")
def assign(request: Request, staff_id: ID, room_id: ID, body: Update):
    with cloud(request, MANAGER, write=True) as (db, user):
        require(user["room_id"] == room_id)
        row = db.one(
            "SELECT * FROM memberships WHERE staff_id=:s AND room_id=:r", s=staff_id, r=room_id
        )
        require(row)
        require(staff_id != user["staff_id"] and row["role"] != "manager", "ACCESS_DENIED", 403)
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        expected(row["revision"], body.expected_revision, "STALE")
        until = utc(body.valid_until) if body.valid_until else None
        db.run(
            """UPDATE memberships SET revision=revision+1,valid_until=:u,role=:role,state=:state
             WHERE room_id=:r AND staff_id=:s""",
            r=room_id,
            s=staff_id,
            u=until,
            role=body.role,
            state=body.state,
        )
        db.run("DELETE FROM sessions WHERE staff_id=:s AND room_id=:r", s=staff_id, r=room_id)
        audit(db, user, "staff.assignment", staff_id, body.model_dump())
        return op.save({"id": staff_id, "revision": row["revision"] + 1, "state": body.state})


@router.get("/staff-assignments")
def assignments(request: Request, room_id: ID):
    with cloud(request, MANAGER) as (db, user):
        require(room_id == user["room_id"])
        rows = db.rows(
            """SELECT staff_id AS id, display_name,login,role,state,revision,valid_until FROM memberships m
                         JOIN staff s ON s.id=m.staff_id WHERE room_id=:r ORDER BY display_name""",
            r=room_id,
        )
        rows += db.rows(
            """SELECT id,staff_ref AS login,role,state,revision,expires_at AS valid_until
                         FROM staff_invites WHERE room_id=:r AND state='pending'""",
            r=room_id,
        )
        if not console(request):
            rows = [{k: row[k] for k in ("id", "revision", "state")} for row in rows]
        return {"items": rows, "next_cursor": None}
