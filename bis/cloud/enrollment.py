"""SA-06 Ж04–05. A manager authorizes an exact device. Only that device can enroll."""

import hmac

from fastapi import APIRouter, Request, Response
from pydantic import Field

from ..common import ID, Input, Label, bearer, digest, expected, now, require, uid
from ..db import tx
from .auth import MANAGER, audit, cloud
from .repertoire import Revoke, find, mutation

router = APIRouter()
WINDOW_SECONDS = 900


@router.get("/stations")
def stations(request: Request):
    with cloud(request, MANAGER) as (db, user):
        return {
            "items": db.rows(
                """SELECT id,room_id,active,ack_seq,last_seen,bound_at,status,(SELECT not_after FROM station_leases WHERE station_id=s.id) AS lease_until,
                  (SELECT COUNT(*) FROM conflicts c WHERE c.station_id=s.id AND state='open') AS conflicts
                  FROM stations s WHERE room_id=:r ORDER BY bound_at DESC""",
                r=user["room_id"],
            ),
            "invitation": db.one(
                """SELECT id,station_id,revision,expires_at FROM station_invitations
                WHERE room_id=:r AND state='pending' AND expires_at>:at""",
                r=user["room_id"],
                at=now(),
            ),
        }


class Bind(Input):
    room_id: ID
    station_id: ID
    previous_station_id: ID | None = None
    boundary_evidence: Label | None = None
    release_code: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    key_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    reason: Label


def check_predecessor(db, invite):
    """Run both at issue and at claim. The previous device may have synced since issue."""
    previous = invite["previous_station_id"]
    old = db.one(
        "SELECT * FROM stations WHERE room_id=:r AND active=1"
        + (" FOR UPDATE" if db.postgres else ""),
        r=invite["room_id"],
    )
    require((old["id"] if old else None) == previous, "STALE", 409)
    if not old:
        return None
    expiry = db.value("SELECT not_after FROM station_leases WHERE station_id=:i", i=previous)
    answer_hash = db.value(
        "SELECT answer_hash FROM release_challenges WHERE station_id=:i", i=previous
    )
    retired = (
        invite["release_hash"]
        and answer_hash
        and hmac.compare_digest(invite["release_hash"], answer_hash)
    )
    # A never-connected device has no outstanding offline lease.
    require(
        retired or (expiry and expiry <= now(-30)) or (not expiry and not old["last_seen"]),
        "STATION_RELEASE_REQUIRED",
        409,
    )
    require(
        not db.value("SELECT 1 FROM conflicts WHERE station_id=:i AND state='open'", i=previous),
        "EVENT_CONFLICT",
        409,
    )
    incomplete = db.value(
        "SELECT id FROM shift_projection WHERE station_id=:s AND closed_at IS NULL", s=previous
    )
    require(not incomplete or invite["boundary_evidence"], "SHIFT_OPEN", 409)
    return dict(
        last_ack=old["ack_seq"],
        incomplete_shift_id=incomplete,
        proof="local" if retired else ("expired" if expiry else "unused"),
    )


@router.post("/stations/bind")
def invite_station(request: Request, response: Response, body: Bind):
    with cloud(request, MANAGER, write=True) as (db, user):
        require(user["room_id"] == body.room_id)
        require(not request.app.state.cfg.demo, "DEMO_STATION_FIXED", 409)
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        db.run(
            """UPDATE station_invitations SET state='expired',revision=revision+1,resolved_at=:at
           WHERE room_id=:r AND state='pending' AND expires_at<=:at""",
            r=body.room_id,
            at=now(),
        )
        require(
            not db.value(
                "SELECT 1 FROM station_invitations WHERE room_id=:r AND state='pending'",
                r=body.room_id,
            ),
            "STATION_INVITATION_PENDING",
            409,
        )
        require(body.station_id not in (".", ".."), "INVALID_INPUT", 422)
        require(
            not db.value(
                "SELECT 1 FROM stations WHERE id=:s OR key_hash=:h",
                s=body.station_id,
                h=body.key_sha256,
            ),
            "STATION_ID_CONFLICT",
            409,
        )
        invitation = dict(
            id=uid("SI-"),
            room_id=body.room_id,
            station_id=body.station_id,
            previous_station_id=body.previous_station_id,
            reason=body.reason,
            boundary_evidence=body.boundary_evidence,
            release_hash=digest(body.release_code) if body.release_code else None,
            key_hash=body.key_sha256,
            created_by=user["staff_id"],
            created_at=now(),
            expires_at=now(WINDOW_SECONDS),
            state="pending",
        )
        check_predecessor(db, invitation)
        db.insert("station_invitations", **invitation)
        audit(
            db,
            user,
            "station.invite",
            invitation["id"],
            body.model_dump(exclude={"release_code", "key_sha256"}),
        )
        response.status_code = 201
        return op.save(
            {k: invitation[k] for k in ("id", "station_id", "room_id", "expires_at", "state")}
        )


@router.post("/station-invitations/{invitation_id}/revoke")
def revoke_station(request: Request, invitation_id: ID, body: Revoke):
    with cloud(request, MANAGER, write=True) as (db, user):
        row = find(db, "station_invitations", invitation_id, user)
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        expected(row["revision"], body.expected_revision, "STALE")
        require(row["state"] == "pending" and row["expires_at"] > now(), "INVITE_INVALID", 409)
        db.run(
            """UPDATE station_invitations SET state='revoked',resolved_at=:at,revision=revision+1
                WHERE id=:i""",
            i=row["id"],
            at=now(),
        )
        audit(db, user, "station.revoke_invitation", row["id"], body.model_dump())
        return op.save({"id": row["id"], "state": "revoked", "revision": row["revision"] + 1})


class Device(Input):
    room_id: ID


@router.post("/stations/{station_id}/enroll")
def enroll(request: Request, station_id: ID, body: Device):
    cfg = request.app.state.cfg
    secret = bearer(request)
    require(not cfg.demo and len(secret) >= 32, "ACCESS_DENIED", 403)
    params = dict(s=station_id, r=body.room_id, h=digest(secret))
    result = {"station_id": station_id, "room_id": body.room_id}
    with tx(request.app.state.cloud) as db:
        venue = db.value("SELECT venue_id FROM rooms WHERE id=:r", r=body.room_id)
        require(venue, "ACCESS_DENIED", 403)
        db.lock("venue:" + venue)
        # A client retry after a lost response confirms the same active binding only.
        if db.value(
            "SELECT 1 FROM stations WHERE id=:s AND room_id=:r AND key_hash=:h AND active=1",
            **params,
        ):
            return result
        row = db.one(
            """SELECT i.* FROM station_invitations i JOIN memberships m
          ON m.staff_id=i.created_by AND m.room_id=i.room_id
          WHERE i.station_id=:s AND i.room_id=:r AND i.key_hash=:h AND i.state='pending'
          AND i.expires_at>:at AND m.role='manager' AND m.state='active'
          AND (m.valid_until IS NULL OR m.valid_until>:at)""",
            **params,
            at=now(),
        )
        require(row, "ACCESS_DENIED", 403)
        previous = row["previous_station_id"]
        replacement = check_predecessor(db, row)
        at = now()
        changed = db.run(
            """UPDATE station_invitations SET state='consumed',resolved_at=:at,revision=revision+1
            WHERE id=:i AND state='pending' AND expires_at>:at""",
            i=row["id"],
            at=at,
        )
        require(changed.rowcount == 1, "ACCESS_DENIED", 403)
        if replacement:
            db.run("UPDATE stations SET active=0 WHERE id=:s", s=previous)
            db.run(
                """UPDATE assignments SET station_state='unknown',observed_at=NULL,
              observed_assignment_rev=NULL,observed_manifest_rev=NULL WHERE room_id=:r""",
                r=body.room_id,
            )
        db.insert(
            "stations", id=station_id, room_id=body.room_id, key_hash=params["h"], bound_at=at
        )
        if replacement:
            db.insert(
                "replacements",
                old_station_id=previous,
                new_station_id=station_id,
                room_id=body.room_id,
                actor=row["created_by"],
                reason=row["reason"],
                boundary_evidence=row["boundary_evidence"],
                changed_at=at,
                **replacement,
            )
        audit(
            db,
            dict(staff_id=row["created_by"], room_id=body.room_id),
            "station.bind",
            station_id,
            dict(invitation_id=row["id"], previous_station_id=previous),
        )
        return result
