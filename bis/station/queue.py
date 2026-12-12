"""SA-09/10. Each mutation, receipt, revision and outbox record share one transaction."""

import asyncio
import json
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from ..common import (
    ID,
    Input,
    Label,
    Problem,
    Receipt,
    digest,
    encode,
    now,
    receipt,
    require,
    token,
    uid,
)
from ..db import tx
from .core import (
    binding,
    bump,
    current,
    denial,
    driver_ready,
    emit,
    freshness,
    get_shift,
    get_version,
    guest,
    local,
)
from .player import start_channel

router = APIRouter()


class Open(Input):
    command_id: ID


@router.get("/shifts/current")
def current_shift(request: Request):
    with local(request) as (db, _):
        s = current(db)
        return {"shift_id": s and s["id"], "queue_rev": s and s["queue_rev"]}


@router.post("/shifts")
def open_shift(request: Request, response: Response, body: Open):
    with local(request, write=True) as (db, actor):
        op = Receipt(db, "open:" + actor, actor, body.command_id, body.model_dump())
        if op.previous:
            return op.previous
        require(not current(db), "SHIFT_ALREADY_OPEN", 409)
        key = uid("SH-")
        db.insert("shifts", id=key, opened_at=now(), qr_token=token(), opened_by=actor)
        emit(db, {"id": key}, "shift.opened", key, queue_rev=0)
        response.status_code = 201
        return op.save({"command_id": body.command_id, "shift_id": key, "queue_rev": 0})


@router.get("/shifts/{shift_id}/invitation")
def invitation(request: Request, shift_id: ID):
    with local(request) as (db, _):
        row = get_shift(db, shift_id)
        return {"shift_id": shift_id, "qr_rev": row["qr_rev"], "qr_token": row["qr_token"]}


class Rotate(Open):
    expected_qr_rev: int = Field(ge=1)


@router.post("/shifts/{shift_id}/invitation/rotate")
def rotate(request: Request, shift_id: ID, body: Rotate):
    with local(request, write=True) as (db, actor):
        row = get_shift(db, shift_id, open_only=False)
        op = Receipt(db, "command:" + shift_id, actor, body.command_id, body.model_dump())
        if op.previous:
            return op.previous
        require(not row["closed_at"], "SHIFT_CLOSED", 409)
        require(row["qr_rev"] == body.expected_qr_rev, "STALE_QR", 409)
        db.run(
            "UPDATE shifts SET qr_rev=qr_rev+1,qr_token=:token WHERE id=:i",
            token=token(),
            i=shift_id,
        )
        db.run("DELETE FROM guests WHERE shift_id=:i", i=shift_id)
        return op.save(
            {"shift_id": shift_id, "command_id": body.command_id, "qr_rev": row["qr_rev"] + 1}
        )


class Exchange(Input):
    qr_token: Label


@router.post("/guest/sessions")
def exchange(request: Request, response: Response, body: Exchange):
    cfg = request.app.state.cfg
    with tx(request.app.state.station) as db:
        link = binding(db, cfg)
        require(not freshness(link, cfg), "SESSION_INVALID", 401)
        s = db.one("SELECT * FROM shifts WHERE qr_token=:q AND closed_at IS NULL", q=body.qr_token)
        require(s, "QR_INVALID", 401)
        db.run("DELETE FROM guests WHERE expires_at<=:at", at=now())
        row = db.one(
            "SELECT context_id FROM guests WHERE token_hash=:h AND shift_id=:s AND qr_rev=:r AND expires_at>:t",
            h=digest(request.cookies.get("guest_session", "")),
            s=s["id"],
            r=s["qr_rev"],
            t=now(),
        )
        context_id = row["context_id"] if row else uid("GC-")
        if not row:
            key = token()
            db.insert(
                "guests",
                context_id=context_id,
                token_hash=digest(key),
                shift_id=s["id"],
                qr_rev=s["qr_rev"],
                expires_at=now(cfg.guest_seconds),
            )
            response.set_cookie(
                "guest_session",
                key,
                httponly=True,
                secure=cfg.secure_cookies and not cfg.demo,
                samesite="strict",
                path="/local/v1",
                max_age=cfg.guest_seconds,
            )
        return {"context_id": context_id, "room_name": link["room_name"]}


@router.get("/guest/session")
def check_guest(request: Request):
    with tx(request.app.state.station, read=True) as db:
        return {"expires_at": guest(db, request)["expires_at"]}


Table = Annotated[str, Field(min_length=1, max_length=32, pattern=r"^[^\x00-\x1f]+$")]


class GuestOrder(Input):
    submit_key: ID
    version_id: ID
    table_ref: Table


class Order(Input):
    submit_key: ID
    version_id: ID
    purpose: Literal["guest", "tech_check"]
    table_ref: Table | None = None


def submit(db, cfg, response, s, actor, body, channel):
    op = Receipt(db, "submit:" + s["id"], actor, body.submit_key, body.model_dump())
    if op.previous:
        return op.previous
    require(not s["closed_at"], "SHIFT_CLOSED", 409)
    purpose = "tech_check" if channel == "console" else "guest"
    require(purpose == "tech_check" or body.table_ref, "TABLE_REQUIRED", 400)
    version = get_version(db, body.version_id)
    reason = denial(cfg, version, verify=True)
    require(not reason, "VERSION_UNAVAILABLE", 409)
    order_id = uid("RQ-")
    pos = db.value("SELECT COALESCE(MAX(position),0)+1 FROM requests WHERE shift_id=:s", s=s["id"])
    payload = dict(version_id=body.version_id, purpose=purpose, channel=channel)
    if body.table_ref:
        payload["table_ref"] = body.table_ref
    db.insert(
        "requests",
        id=order_id,
        shift_id=s["id"],
        **payload,
        state="waiting",
        position=pos,
        created_at=now(),
    )
    rev = bump(db, s)
    emit(db, s, "request.submitted", order_id, queue_rev=rev, **payload)
    result = dict(submit_key=body.submit_key, request_id=order_id, result="accepted")
    if channel != "qr":
        result.update(shift_id=s["id"], old_rev=rev - 1, new_rev=rev)
    response.status_code = 201
    return op.save(result)


@router.post("/guest/requests")
def guest_order(request: Request, response: Response, body: GuestOrder):
    with tx(request.app.state.station) as db:
        auth = guest(db, request)
        return submit(
            db,
            request.app.state.cfg,
            response,
            get_shift(db, auth["shift_id"]),
            "guest:" + auth["context_id"],
            body,
            "qr",
        )


@router.get("/guest/requests/receipts/{submit_key}")
def guest_receipt(request: Request, submit_key: ID):
    with tx(request.app.state.station, read=True) as db:
        auth = guest(db, request)
        return receipt(db, "submit:" + auth["shift_id"], submit_key, "guest:" + auth["context_id"])


@router.post("/shifts/{shift_id}/requests")
def staff_order(request: Request, response: Response, shift_id: ID, body: Order):
    with local(request, write=True) as (db, actor):
        return submit(
            db,
            request.app.state.cfg,
            response,
            get_shift(db, shift_id, open_only=False),
            actor,
            body,
            "oral" if body.purpose == "guest" else "console",
        )


def snapshot(request, shift_id, after_rev):
    with local(request) as (db, _):
        s = get_shift(db, shift_id, open_only=False)
        require(
            after_rev is None or after_rev <= s["queue_rev"],
            "REV_AHEAD",
            409,
            current_rev=s["queue_rev"],
        )
        if not s["closed_at"] and after_rev == s["queue_rev"]:
            return None
        rows = db.rows(
            """SELECT r.id AS request_id,r.version_id,r.purpose,r.channel,r.table_ref,r.state,r.last_launch_id,
            p.title,p.artist,p.version_label,p.duration_ms,p.manifest_rev,l.state AS launch_state,f.id AS performance_id,
            CASE WHEN l.call_id=r.call_id THEN 1 ELSE 0 END AS same_call
            FROM requests r JOIN packages p ON p.version_id=r.version_id
            LEFT JOIN launches l ON l.id=r.last_launch_id LEFT JOIN performances f ON f.launch_id=l.id
            WHERE r.shift_id=:s ORDER BY r.position,r.created_at""",
            s=shift_id,
        )
        return dict(
            shift_id=shift_id,
            queue_rev=s["queue_rev"],
            state="closed" if s["closed_at"] else "open",
            opened_at=s["opened_at"],
            waiting=[r for r in rows if r["state"] == "waiting"],
            called=next((r for r in rows if r["state"] == "called"), None),
            playing=next((r for r in rows if r["state"] == "playing"), None),
            skipped=[r for r in rows if r["state"] == "skipped"],
            history=[r for r in rows if r["state"] in ("ended", "interrupted", "cancelled")],
        )


@router.get("/shifts/{shift_id}/queue")
async def queue(
    request: Request,
    shift_id: ID,
    after_rev: int | None = Query(None, ge=0),
    wait_s: int = Query(0, ge=0, le=25),
):
    deadline = monotonic() + wait_s
    while True:
        result = await run_in_threadpool(snapshot, request, shift_id, after_rev)
        if result is not None:
            return result
        if monotonic() >= deadline or await request.is_disconnected():
            return Response(status_code=204)
        await asyncio.sleep(min(0.35, max(0, deadline - monotonic())))


class Base(Open):
    base_rev: int = Field(ge=0)


class Single(Base):
    type: Literal["CALL", "SKIP", "CANCEL", "START"]
    request_id: ID


class Move(Base):
    type: Literal["MOVE", "RETURN"]
    request_id: ID
    before_request_id: ID | None


class Replay(Base):
    type: Literal["REPLAY"]
    request_id: ID
    previous_launch_id: ID
    before_request_id: ID | None


class Retry(Base):
    type: Literal["RETRY_START"]
    request_id: ID
    launch_id: ID


class Close(Base):
    type: Literal["CLOSE_SHIFT"]
    keep_skipped_ids: list[ID]


Command = Annotated[Single | Move | Replay | Retry | Close, Field(discriminator="type")]


def close_shift(db, s, body):
    rows = db.rows("SELECT id,state FROM requests WHERE shift_id=:s", s=s["id"])
    require(
        not db.value(
            """SELECT id FROM launches WHERE shift_id=:s
            AND state IN ('unknown','end_unknown','dispatch_accepted')""",
            s=s["id"],
        ),
        "START_UNRESOLVED",
        409,
    )
    require(not any(r["state"] == "playing" for r in rows), "ACTIVE_PERFORMANCE", 409)
    require(
        not any(r["state"] in ("waiting", "called") for r in rows)
        and sorted(body.keep_skipped_ids)
        == sorted(r["id"] for r in rows if r["state"] == "skipped"),
        "REMAINING_REQUESTS",
        409,
    )
    db.run("UPDATE shifts SET closed_at=:t WHERE id=:i", t=now(), i=s["id"])
    db.run("DELETE FROM guests WHERE shift_id=:i", i=s["id"])
    emit(db, s, "shift.closed", s["id"], queue_rev=bump(db, s))


def reorder(db, s, row, b):
    if b.type == "REPLAY":
        require(row["last_launch_id"] == b.previous_launch_id, "ATTEMPT_MISMATCH", 409)
    before = b.before_request_id
    queue = [
        r["id"]
        for r in db.rows(
            "SELECT id FROM requests WHERE shift_id=:s AND state='waiting' ORDER BY position",
            s=s["id"],
        )
    ]
    updated = [key for key in queue if key != row["id"]]
    require(before is None or before in updated, "INVALID_ANCHOR", 409)
    updated.insert(updated.index(before) if before else len(updated), row["id"])
    if updated == queue:
        return False
    # Free the positive key space without breaking the uniqueness invariant.
    db.run(
        "UPDATE requests SET position=-position WHERE shift_id=:s AND state='waiting'", s=s["id"]
    )
    for pos, key in enumerate(updated, 1):
        db.run(
            "UPDATE requests SET position=:p,state='waiting',call_id=NULL WHERE id=:id",
            p=pos,
            id=key,
        )
    return True


def launch(db, cfg, actor, s, row, b, prior, response):
    channel = db.one("SELECT * FROM channels WHERE channel='HALL'")
    require(channel["state"] != "unknown" and not channel["pending_id"], "START_UNRESOLVED", 409)
    require(channel["state"] not in ("playing", "paused", "ready"), "CHANNEL_BUSY", 409)
    version = get_version(db, row["version_id"])
    retry = b.type == "RETRY_START"
    same = (
        prior
        and prior["state"] == "not_accepted"
        and prior["call_id"] == row["call_id"]
        and prior["manifest_rev"] == version["manifest_rev"]
    )
    if retry:
        require(same and prior["id"] == b.launch_id, "ATTEMPT_MISMATCH", 409)
    else:
        require(not same, "ATTEMPT_MISMATCH", 409)
    reason = denial(cfg, version, verify=True)
    if not reason and not driver_ready(db, "HALL"):
        reason = "HALL_OUTPUT"
    if reason:
        diagnostic = {
            "request_id": row["id"],
            "command_id": b.command_id,
            "denial": {"reason": reason, "checked_at": now()},
        }
        db.run("UPDATE requests SET denial=:d WHERE id=:i", d=encode(diagnostic), i=row["id"])
        # Return, rather than raise, to commit the host-only diagnostic without bumping the queue.
        return Problem(409, "VERSION_UNAVAILABLE", denial=diagnostic["denial"])
    key = prior["id"] if retry else uid("L-")
    attempt = prior["dispatch_attempt"] + 1 if retry else 1
    fields = dict(
        request_id=row["id"],
        version_id=row["version_id"],
        manifest_rev=version["manifest_rev"],
        dispatch_attempt=attempt,
    )
    if retry:
        db.run(
            "UPDATE launches SET state='dispatch_accepted',dispatch_attempt=:a WHERE id=:i",
            a=attempt,
            i=key,
        )
    else:
        db.insert(
            "launches",
            id=key,
            shift_id=s["id"],
            call_id=row["call_id"],
            **fields,
            state="dispatch_accepted",
            created_at=now(),
        )
        db.run("UPDATE requests SET last_launch_id=:l WHERE id=:id", l=key, id=row["id"])
    db.run("UPDATE background SET enabled=0,source_id=NULL,revision=revision+1 WHERE enabled=1")
    start_channel(db, actor, "HALL", version, b.command_id, key)
    emit(db, s, "launch.dispatched", key, queue_rev=bump(db, s), **fields)
    response.status_code = 202
    return key


ALLOWED = {
    "CALL": {"waiting"},
    "SKIP": {"waiting", "called"},
    "CANCEL": {"waiting", "called", "skipped"},
    "MOVE": {"waiting"},
    "RETURN": {"called", "skipped"},
    "REPLAY": {"ended", "interrupted"},
    "START": {"called"},
    "RETRY_START": {"called"},
}


@router.post("/shifts/{shift_id}/commands")
def command(request: Request, response: Response, shift_id: ID, body: Command):
    b = body
    with local(request, write=True) as (db, actor):
        s = get_shift(db, shift_id, open_only=False)
        op = Receipt(db, "command:" + shift_id, actor, b.command_id, b.model_dump())
        if op.previous:
            if "launch_id" in op.previous:
                response.status_code = 202
            return op.previous
        require(not s["closed_at"], "SHIFT_CLOSED", 409)
        require(s["queue_rev"] == b.base_rev, "STALE_QUEUE", 409, current_rev=s["queue_rev"])
        result = dict(
            command_id=b.command_id,
            type=b.type,
            shift_id=shift_id,
            old_rev=s["queue_rev"],
            result="applied",
        )
        if b.type == "CLOSE_SHIFT":
            close_shift(db, s, b)
        else:
            row = db.one(
                "SELECT * FROM requests WHERE id=:i AND shift_id=:s", i=b.request_id, s=shift_id
            )
            require(row)
            result["target_id"] = row["id"]
            prior = db.one("SELECT * FROM launches WHERE id=:i", i=row["last_launch_id"])
            require(
                not prior or prior["state"] not in ("dispatch_accepted", "unknown", "end_unknown"),
                "START_UNRESOLVED",
                409,
            )
            require(row["state"] in ALLOWED[b.type], "INVALID_STATE", 409)
            data = {}
            if b.type in ("START", "RETRY_START"):
                key = launch(db, request.app.state.cfg, actor, s, row, b, prior, response)
                if isinstance(key, Problem):
                    return key.response(request)
                result.update(launch_id=key, result="dispatch_accepted")
            elif b.type in ("MOVE", "RETURN", "REPLAY"):
                if not reorder(db, s, row, b):
                    result["result"] = "unchanged"
                data["before_request_id"] = b.before_request_id
                if b.type == "REPLAY":
                    data["previous_launch_id"] = b.previous_launch_id
            else:
                if b.type == "CALL":
                    require(
                        not db.value(
                            "SELECT id FROM requests WHERE shift_id=:s AND state='called'",
                            s=shift_id,
                        ),
                        "CALL_SLOT_BUSY",
                        409,
                    )
                state = {"CALL": "called", "SKIP": "skipped", "CANCEL": "cancelled"}[b.type]
                db.run(
                    "UPDATE requests SET state=:state,position=NULL,call_id=:c WHERE id=:i",
                    state=state,
                    c=b.command_id if state == "called" else None,
                    i=row["id"],
                )
            if result["result"] == "applied":
                emit(
                    db,
                    s,
                    "request.changed",
                    row["id"],
                    queue_rev=bump(db, s),
                    action=b.type,
                    **data,
                )
        return op.save({**result, "new_rev": s["queue_rev"]})


@router.get("/shifts/{shift_id}/receipts/{kind}/{key}")
def host_receipt(request: Request, shift_id: ID, kind: Literal["command", "submit"], key: ID):
    with local(request) as (db, actor):
        get_shift(db, shift_id, open_only=False)
        return receipt(db, kind + ":" + shift_id, key, actor)


@router.get("/shifts/{shift_id}/launches/{launch_id}")
def find_launch(request: Request, shift_id: ID, launch_id: ID):
    with local(request) as (db, _):
        row = db.one(
            """SELECT l.id AS launch_id,l.shift_id,l.request_id,l.version_id,l.manifest_rev,l.state,
           l.dispatch_attempt,p.id AS performance_id,p.started_at,p.ended_at FROM launches l
           LEFT JOIN performances p ON l.id=p.launch_id WHERE l.id=:i AND l.shift_id=:s""",
            i=launch_id,
            s=shift_id,
        )
        require(row)
        if row["state"] in ("dispatch_accepted", "playing"):
            from .player import snapshot as player_snapshot

            player = player_snapshot(db, "HALL", request.app.state.cfg)
            if player["state"] == "unknown" or player["launch_id"] != launch_id:
                row["state"] = "unknown" if not row["performance_id"] else "end_unknown"
        return row


@router.get("/shifts/{shift_id}/requests/{request_id}/last-start-denial")
def last_denial(request: Request, shift_id: ID, request_id: ID):
    with local(request) as (db, _):
        row = db.one(
            "SELECT denial FROM requests WHERE id=:i AND shift_id=:s", i=request_id, s=shift_id
        )
        require(row)
        return json.loads(row["denial"]) if row["denial"] else Response(status_code=204)


@router.get("/guest/tickets/{submit_key}")
def ticket(request: Request, submit_key: ID):
    with tx(request.app.state.station, read=True) as db:
        auth = guest(db, request)
        data = receipt(db, "submit:" + auth["shift_id"], submit_key, "guest:" + auth["context_id"])
        row = db.one(
            """SELECT state FROM requests WHERE id=:i AND shift_id=:s""",
            i=data["request_id"],
            s=auth["shift_id"],
        )
        require(row)
        return {"request_id": data["request_id"], "state": row["state"]}
