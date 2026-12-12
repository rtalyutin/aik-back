import json
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import Field

from ..common import ID, Input, Label, bearer, digest, encode, now, require, token, utc
from ..operations import release_proof
from ..rights import check, grants, permission
from .auth import station_access
from .erasure import record
from .repertoire import list_view, versions

router = APIRouter(prefix="/stations")


def catalog(db, st):
    venue_scope = "venue:" + st["venue_id"]
    collections = {venue_scope: list_view(db, venue_scope)}
    collection = collections[venue_scope]["items"]
    shift = db.value(
        "SELECT id FROM shift_projection WHERE station_id=:s AND closed_at IS NULL", s=st["id"]
    )
    if shift:
        collections["shift:" + shift] = list_view(db, "shift:" + shift)
    playlist = collections["shift:" + shift]["items"] if shift else []
    positions = {v: i for i, v in enumerate(collection)}
    order = {v: i for i, v in enumerate(playlist)}
    result = []
    for v in versions(db, st["room_id"]):
        for k in ("station_state", "observed_at", "saved_at"):
            v.pop(k)
        key = v["version_id"]
        v["grants_json"] = encode(grants(db, st["room_id"], v.pop("source_id"), key))
        v.update(
            venue_pos=positions.get(key),
            playlist=encode({shift: order[key]} if key in order else {}),
        )
        result.append(v)
    revisions = {k: v["revision"] for k, v in collections.items() if v["revision"]}
    # Include revisions even when a new list has the same members.
    return result, collections, digest(encode([result, revisions]))


@router.get("/{station_id}/snapshot")
def snapshot(request: Request, station_id: ID):
    with station_access(request, station_id, write=True) as (db, st):
        cfg = request.app.state.cfg
        expires = now(cfg.offline_window or cfg.sync_seconds * 2 + 2)
        db.run(
            """INSERT INTO station_leases(station_id,issued_at,not_after) VALUES (:s,:at,:expiry)
            ON CONFLICT(station_id) DO UPDATE SET issued_at=:at,not_after=CASE WHEN station_leases.not_after>:expiry
              THEN station_leases.not_after ELSE :expiry END""",
            s=station_id,
            at=now(),
            expiry=expires,
        )
        # The challenge changes with every issued snapshot. A manager holding the
        # key fingerprint cannot manufacture a local retirement receipt.
        answer = release_proof(bearer(request), station_id, st["room_id"], expires)
        db.run(
            """INSERT INTO release_challenges(station_id,challenge,answer_hash) VALUES(:s,:c,:h)
           ON CONFLICT(station_id) DO UPDATE SET challenge=:c,answer_hash=:h""",
            s=station_id,
            c=expires,
            h=digest(answer),
        )
        users = db.rows(
            """SELECT t.token_hash,m.staff_id AS actor,m.role,a.idle_until AS expires_at FROM sessions t
            JOIN session_activity a ON a.token_hash=t.token_hash
            JOIN memberships m ON m.staff_id=t.staff_id AND m.room_id=t.room_id
            WHERE t.room_id=:r AND m.state='active' AND m.role IN ('host','sound_engineer')
            AND t.expires_at>:at AND a.idle_until>:at AND (m.valid_until IS NULL OR m.valid_until>=t.expires_at)""",
            r=st["room_id"],
            at=now(),
        )
        items, _, stamp = catalog(db, st)
        return dict(
            station_id=station_id,
            room_id=st["room_id"],
            venue_id=st["venue_id"],
            room_name=st["room_name"],
            server_time=now(),
            valid_until=expires,
            cloud_ack_seq=st["ack_seq"],
            archives=db.rows(
                """SELECT id,shift_id,last_seq,event_chain FROM shift_archives
                          WHERE station_id=:s ORDER BY last_seq""",
                s=station_id,
            ),
            cloud_last_seq=db.value(
                "SELECT COALESCE(MAX(seq),0) FROM inbox WHERE station_id=:s", s=station_id
            ),
            withdrawals=db.rows(
                """SELECT id,object_id AS version_id FROM media_cases
                    WHERE room_id=:r AND subject='version'""",
                r=st["room_id"],
            ),
            sessions=users,
            packages=items,
            snapshot_hash=stamp,
        )


class Revoked(Input):
    token_hashes: list[ID] = Field(min_length=1, max_length=200)


@router.post("/{station_id}/staff-logouts", status_code=204)
def revoke_local(request: Request, station_id: ID, body: Revoked):
    with station_access(request, station_id, write=True) as (db, st):
        for hashed in set(body.token_hashes):
            db.run(
                """DELETE FROM sessions WHERE token_hash=:h AND room_id=:r AND staff_id IN
                    (SELECT staff_id FROM memberships WHERE room_id=:r AND role IN ('host','sound_engineer'))""",
                h=hashed,
                r=st["room_id"],
            )


def allowed_asset(db, st, version, revision, file_id):
    row = db.one(
        """SELECT v.*,a.mode,a.revision AS assignment_rev FROM versions v
        JOIN assignments a ON a.version_id=v.id AND a.room_id=v.room_id
        WHERE v.room_id=:r AND v.id=:v AND v.manifest_rev=:m AND a.manifest_rev=:m""",
        r=st["room_id"],
        v=version,
        m=revision,
    )
    require(row)
    manifest = json.loads(row["manifest"])
    require(manifest["delivery_kind"] == "cloud")
    evidence = grants(db, row["room_id"], row["source_id"], version)
    require(not permission(row, "install", evidence), "ACCESS_DENIED", 403)
    asset = next((x for x in manifest["files"] if x["file_id"] == file_id), None)
    require(asset)
    return row, asset


@router.post("/{station_id}/files/{version}/{revision}/{file_id}/tickets")
def issue_ticket(request: Request, station_id: ID, version: ID, revision: ID, file_id: ID):
    with station_access(request, station_id, write=True) as (db, st):
        row, _ = allowed_asset(db, st, version, revision, file_id)
        code = token()
        expires = now(120)
        db.run("DELETE FROM asset_tickets WHERE expires_at<=:at", at=now())
        db.insert(
            "asset_tickets",
            token_hash=digest(code),
            room_id=st["room_id"],
            station_id=station_id,
            version_id=version,
            manifest_rev=revision,
            file_id=file_id,
            assignment_rev=row["assignment_rev"],
            expires_at=expires,
        )
        return {
            "url": f"/cloud/v1/stations/{station_id}/delivery/{code}",
            "file_id": file_id,
            "expires_at": expires,
        }


@router.get("/{station_id}/delivery/{ticket}")
def download(request: Request, station_id: ID, ticket: ID):
    with station_access(request, station_id) as (db, st):
        t = db.one(
            "SELECT * FROM asset_tickets WHERE station_id=:s AND room_id=:r AND token_hash=:h",
            s=station_id,
            r=st["room_id"],
            h=digest(ticket),
        )
        require(t)
        require(t["expires_at"] > now(), "TICKET_EXPIRED", 410)
        row, asset = allowed_asset(db, st, t["version_id"], t["manifest_rev"], t["file_id"])
        require(row["assignment_rev"] == t["assignment_rev"], "STALE_SNAPSHOT", 409)
    return Response(request.app.state.objects.get(asset["sha256"]), media_type=asset["media_type"])


class Sample(Input):
    probe_id: ID
    bound_ms: int = Field(ge=0, le=2_147_483_647)
    offset_ms: int = Field(ge=-2_147_483_648, le=2_147_483_647)
    discontinuous: bool


class Observation(Input):
    version_id: ID
    manifest_rev: ID
    assignment_rev: int
    available: bool
    installed_at: Label | None
    first_ready_at: Label | None
    sample: Sample | None = None


class MediaReceipt(Input):
    case_id: ID
    state: Literal["confirmed", "error", "pending"]
    detail: ID | None


class Ack(Input):
    snapshot_hash: ID
    items: list[Observation]
    pending_events: int = Field(ge=0)
    archive_ids: list[ID] = Field(default_factory=list)
    media_receipts: list[MediaReceipt] = Field(default_factory=list)
    clock_ok: bool


@router.put("/{station_id}/observations")
def observations(request: Request, station_id: ID, body: Ack):
    with station_access(request, station_id, write=True) as (db, st):
        rows, lists, stamp = catalog(db, st)
        require(stamp == body.snapshot_hash, "STALE_SNAPSHOT", 409)
        known = {x["version_id"]: x for x in rows}
        require(
            len(body.items) == len(known) and {v.version_id for v in body.items} == set(known),
            "INCOMPLETE_OBSERVATIONS",
            422,
        )
        at = now()
        for archive_id in body.archive_ids:
            db.run(
                """UPDATE shift_archives SET station_applied_at=:t WHERE station_id=:s AND id=:id AND station_applied_at IS NULL""",
                t=at,
                s=station_id,
                id=archive_id,
            )
        for receipt in body.media_receipts:
            target = "station:" + station_id
            if db.value(
                """SELECT 1 FROM media_copies x JOIN media_cases m ON m.id=x.case_id
                 WHERE x.case_id=:c AND x.destination=:d AND m.room_id=:r AND m.subject='version'""",
                c=receipt.case_id,
                d=target,
                r=st["room_id"],
            ):
                record(
                    db,
                    receipt.case_id,
                    target,
                    receipt.state,
                    station_id,
                    receipt.detail or "STATION_CONFIRMED",
                )
        available = set()
        applied_grants = {}
        for item in body.items:
            row = known.get(item.version_id)
            require(
                row
                and row["manifest_rev"] == item.manifest_rev
                and row["assignment_rev"] == item.assignment_rev,
                "STALE_SNAPSHOT",
                409,
            )
            allowed = (
                item.available
                and body.clock_ok
                and item.installed_at
                and not permission(row, "public", json.loads(row["grants_json"]))
            )
            if allowed:
                available.add(item.version_id)
            for g in json.loads(row["grants_json"]):
                applied_grants[g["id"]] = g
            db.run(
                """UPDATE assignments SET observed_at=:at,observed_manifest_rev=:m,observed_assignment_rev=:rev,
                station_state=:state WHERE room_id=:r AND version_id=:v AND revision=:rev AND manifest_rev=:m""",
                at=at,
                m=item.manifest_rev if item.installed_at else None,
                rev=item.assignment_rev,
                r=st["room_id"],
                v=item.version_id,
                state="available" if allowed else "applied_blocked",
            )
            db.run(
                """INSERT INTO observations(station_id,version_id,manifest_rev,installed_at,first_ready_at)
                VALUES(:s,:v,:m,:i,:t) ON CONFLICT(station_id,version_id,manifest_rev) DO UPDATE SET
                installed_at=COALESCE(observations.installed_at,:i),first_ready_at=COALESCE(observations.first_ready_at,:t)""",
                s=station_id,
                v=item.version_id,
                m=item.manifest_rev,
                i=utc(item.installed_at) if item.installed_at else None,
                t=utc(item.first_ready_at) if item.first_ready_at else None,
            )
            if item.sample and item.first_ready_at:
                db.run(
                    """INSERT INTO console_readiness(station_id,version_id,manifest_rev,probe_id,observed_at,offset_ms,bound_ms,discontinuous)
                    VALUES(:s,:v,:m,:p,:t,:o,:b,:d) ON CONFLICT(station_id,version_id,manifest_rev) DO NOTHING""",
                    s=station_id,
                    v=item.version_id,
                    m=item.manifest_rev,
                    p=item.sample.probe_id,
                    t=utc(item.first_ready_at),
                    o=item.sample.offset_ms,
                    b=item.sample.bound_ms,
                    d=int(item.sample.discontinuous or not body.clock_ok),
                )
        for scope, members in lists.items():
            if members["revision"]:
                db.run(
                    """INSERT INTO list_observations(station_id,scope,revision,state,observed_at) VALUES(:s,:k,:rev,:state,:t)
                    ON CONFLICT(station_id,scope) DO UPDATE SET revision=:rev,state=:state,observed_at=:t""",
                    s=station_id,
                    k=scope,
                    rev=members["revision"],
                    t=at,
                    state="available" if set(members["items"]) <= available else "applied_blocked",
                )
        for key, g in applied_grants.items():
            db.run(
                """INSERT INTO grant_observations(station_id,grant_id,revision,state,observed_at) VALUES(:s,:k,:rev,:state,:t)
                ON CONFLICT(station_id,grant_id) DO UPDATE SET revision=:rev,state=:state,observed_at=:t""",
                s=station_id,
                k=key,
                rev=g["revision"],
                t=at,
                state="applied_blocked"
                if check([g], set(g["operations"])) or not body.clock_ok
                else "available",
            )
        db.run(
            "UPDATE stations SET last_seen=:t,status=:status WHERE id=:s",
            t=at,
            s=station_id,
            status=encode(
                {
                    "pending_events": body.pending_events,
                    "clock_ok": body.clock_ok,
                    "versions": len(rows),
                }
            ),
        )
        return {"station_id": station_id, "observed_at": at}


class PreviewFact(Input):
    actor_ref: ID
    room_id: ID
    version_id: ID
    manifest_rev: ID
    started_at: Label


@router.put("/{station_id}/preview-starts/{session_id}")
def preview_fact(request: Request, station_id: ID, session_id: ID, body: PreviewFact):
    with station_access(request, station_id, write=True) as (db, st):
        require(st["room_id"] == body.room_id)
        require(
            db.value(
                "SELECT version_id FROM manifest_revisions WHERE version_id=:v AND room_id=:r AND manifest_rev=:m",
                v=body.version_id,
                r=body.room_id,
                m=body.manifest_rev,
            )
        )
        require(
            db.value(
                "SELECT 1 FROM memberships WHERE staff_id=:a AND room_id=:r",
                a=body.actor_ref,
                r=body.room_id,
            )
        )
        data = dict(station_id=station_id, preview_session_id=session_id, **body.model_dump())
        data["started_at"] = utc(body.started_at)
        prev = db.one(
            "SELECT * FROM preview_starts WHERE station_id=:s AND preview_session_id=:i",
            s=station_id,
            i=session_id,
        )
        if prev:
            require(prev == data, "KEY_CONFLICT", 409)
        else:
            db.insert("preview_starts", **data)
        return {"preview_session_id": session_id}
