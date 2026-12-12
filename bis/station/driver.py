"""Authenticated LAN sound engine. Dispatch, application and actual playback are distinct."""

import hmac
import json
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse
from pydantic import Field

from ..common import ID, Input, Label, digest, encode, now, require, uid, utc
from .core import bump, denial, emit, get_shift, get_version, local, media_path, pinned_version
from .player import ACTIVE, Channel, background, channel_row

router = APIRouter(prefix="/player")


def authorized(request):
    cfg = request.app.state.cfg
    proof = request.headers.get("x-driver-key", "")
    device = request.headers.get("x-driver-id", "")
    require(
        16 <= len(device) <= 128
        and (
            cfg.demo
            or (cfg.driver_key and hmac.compare_digest(cfg.driver_key.encode(), proof.encode()))
        ),
        "DRIVER_ACCESS",
        403,
    )
    return digest(device)


def verify_driver(request, db, actor):
    driver = authorized(request)
    require(
        db.value(
            "SELECT 1 FROM driver WHERE actor=:a AND driver_hash=:h AND seen_at>:t",
            a=actor,
            h=driver,
            t=now(-6),
        ),
        "DRIVER_CHANGED",
        409,
    )
    return driver


class Heartbeat(Input):
    hall: bool
    preview: bool


def finish_command(db, key, outcome, reason=None):
    cmd = db.one("SELECT * FROM player_commands WHERE command_id=:i", i=key)
    c = channel_row(db, cmd["channel"])
    result = dict(
        command_id=key,
        channel=c["channel"],
        session_id=cmd["session_id"],
        outcome=outcome,
        channel_rev=c["channel_rev"],
    )
    if reason:
        result["reason"] = reason
    if cmd["channel"] == "PREVIEW":
        result["preview_session_id"] = cmd["session_id"]
    if outcome == "applied" and cmd["op"].startswith("SET_"):
        result["applied_value"] = next(iter(json.loads(cmd["args"]).values()))
    db.run(
        "UPDATE player_commands SET outcome=:o,reason=:r,result=:result WHERE command_id=:i",
        o=outcome,
        r=reason,
        result=encode(result),
        i=key,
    )
    db.run("UPDATE channels SET pending_id=NULL WHERE pending_id=:i", i=key)


@router.post("/driver/poll")
def poll(request: Request, body: Heartbeat):
    device = authorized(request)
    cfg = request.app.state.cfg
    with local(request, write=True) as (db, actor):
        previous = db.one("SELECT * FROM driver")
        if previous and (previous["actor"] != actor or previous["driver_hash"] != device):
            require(previous["seen_at"] <= now(-6), "DRIVER_BUSY", 409)
            require(
                not db.value(
                    "SELECT 1 FROM channels WHERE state IN ('ready','playing','paused','unknown')"
                ),
                "RECONCILE_REQUIRED",
                409,
            )
        db.run(
            """INSERT INTO driver(singleton,actor,driver_hash,seen_at,hall,preview) VALUES(1,:a,:d,:t,:h,:p)
              ON CONFLICT(singleton) DO UPDATE SET actor=:a,driver_hash=:d,seen_at=:t,hall=:h,preview=:p""",
            a=actor,
            d=device,
            t=now(),
            h=int(body.hall),
            p=int(body.preview),
        )
        commands = []
        for c in db.rows("SELECT * FROM channels WHERE pending_id IS NOT NULL"):
            cmd = db.one("SELECT * FROM player_commands WHERE command_id=:i", i=c["pending_id"])
            if cmd["claimed_by"]:
                # No automatic redelivery. The browser retries the same event, never the sound.
                continue
            if cmd["op"] == "START":
                reason = denial(
                    cfg,
                    pinned_version(db, c),
                    "preview" if c["channel"] == "PREVIEW" else "public",
                )
                if not getattr(body, c["channel"].lower()) or reason:
                    reject_start(db, c, reason or "OUTPUT_LOST")
                    continue
            db.run(
                "UPDATE player_commands SET claimed_by=:d WHERE command_id=:i",
                d=device,
                i=cmd["command_id"],
            )
            commands.append(
                dict(
                    command_id=cmd["command_id"],
                    channel=c["channel"],
                    session_id=c["session_id"],
                    version_id=c["version_id"],
                    manifest_rev=c["manifest_rev"],
                    launch_id=c["launch_id"],
                    op=cmd["op"],
                    args=json.loads(cmd["args"]),
                    seq=c["last_event_seq"],
                )
            )
        bg = background(db)
        if bg["enabled"] and (
            not body.hall or denial(cfg, get_version(db, bg["source_id"]), "background")
        ):
            db.run("UPDATE background SET enabled=0,source_id=NULL,revision=revision+1")
            bg = background(db)
        return {"commands": commands, "background": bg}


@router.get("/driver/audio/{channel}/{session_id}")
def audio(request: Request, channel: Literal["HALL", "PREVIEW", "BACKGROUND"], session_id: ID):
    cfg = request.app.state.cfg
    with local(request) as (db, actor):
        verify_driver(request, db, actor)
        if channel == "BACKGROUND":
            bg = background(db)
            require(
                bg["enabled"]
                and bg["source_id"] == session_id
                and channel_row(db, "HALL")["state"] not in ACTIVE
            )
            v = get_version(db, session_id)
            operation = "background"
        else:
            c = channel_row(db, channel)
            require(c["session_id"] == session_id and c["state"] in ACTIVE)
            v = pinned_version(db, c)
            require(v["manifest_rev"] == c["manifest_rev"])
            operation = "preview" if channel == "PREVIEW" else "public"
        require(not denial(cfg, v, operation, verify=True), "VERSION_UNAVAILABLE", 409)
        mime = next(
            f["media_type"] for f in json.loads(v["manifest"])["files"] if f["role"] == "minus"
        )
        return FileResponse(media_path(cfg, v) / "minus", media_type=mime)


def hall_event(db, c, kind, at):
    launch = db.one("SELECT * FROM launches WHERE id=:i", i=c["launch_id"])
    require(
        launch
        and launch["version_id"] == c["version_id"]
        and launch["manifest_rev"] == c["manifest_rev"],
        "ATTEMPT_MISMATCH",
        409,
    )
    req = db.one("SELECT * FROM requests WHERE id=:i", i=launch["request_id"])
    require(req["last_launch_id"] == launch["id"], "ATTEMPT_MISMATCH", 409)
    s = get_shift(db, launch["shift_id"])
    fields = dict(
        queue_rev=bump(db, s),
        request_id=req["id"],
        version_id=req["version_id"],
        manifest_rev=c["manifest_rev"],
    )
    if kind == "NOT_ACCEPTED":
        require(launch["state"] in ("dispatch_accepted", "unknown"), "INVALID_STATE", 409)
        db.run("UPDATE launches SET state='not_accepted' WHERE id=:l", l=launch["id"])
        emit(
            db,
            s,
            "launch.not_accepted",
            launch["id"],
            **fields,
            dispatch_attempt=launch["dispatch_attempt"],
        )
        return
    fields.update(launch_id=launch["id"], purpose=req["purpose"])
    if kind == "STARTED":
        require(
            launch["state"] in ("dispatch_accepted", "unknown") and req["state"] == "called",
            "INVALID_STATE",
            409,
        )
        performance_id = uid("PF-")
        db.insert(
            "performances",
            id=performance_id,
            request_id=req["id"],
            launch_id=launch["id"],
            started_at=at,
        )
        state = "playing"
        emit(db, s, "performance.started", performance_id, **fields, started_at=at)
    else:
        require(
            launch["state"] in ("playing", "end_unknown") and req["state"] == "playing",
            "INVALID_STATE",
            409,
        )
        perf = db.one("SELECT * FROM performances WHERE launch_id=:l", l=launch["id"])
        require(at is None or at >= perf["started_at"], "INVALID_EVENT_TIME", 409)
        state = "ended" if kind == "ENDED" else "interrupted"
        db.run(
            "UPDATE performances SET outcome=:o,ended_at=:t WHERE id=:i",
            o=state,
            t=at,
            i=perf["id"],
        )
        emit(db, s, "performance." + state, perf["id"], **fields, ended_at=at)
    db.run("UPDATE launches SET state=:o WHERE id=:i", o=state, i=launch["id"])
    db.run("UPDATE requests SET state=:o WHERE id=:i", o=state, i=req["id"])


def reject_start(db, c, reason):
    if c["channel"] == "HALL":
        hall_event(db, c, "NOT_ACCEPTED", now())
    db.run(
        "UPDATE channels SET state='blocked',channel_rev=channel_rev+1,incident=:why WHERE channel=:c",
        why=reason,
        c=c["channel"],
    )
    finish_command(db, c["pending_id"], "rejected", reason)


class Event(Input):
    event_id: ID
    session_id: ID
    channel: Channel
    seq: int = Field(ge=1)
    type: Literal[
        "STARTED",
        "NOT_ACCEPTED",
        "PAUSED",
        "RESUMED",
        "POSITION",
        "SETTINGS",
        "INTERRUPTED",
        "OUTPUT_LOST",
        "ENDED",
        "REJECTED",
    ]
    position_ms: int = Field(ge=0)
    command_id: ID | None = None
    at: Label
    reason: ID | None = None


EVENTS = {
    "START": "STARTED",
    "PAUSE": "PAUSED",
    "RESUME": "RESUMED",
    "SEEK": "POSITION",
    "STOP": "INTERRUPTED",
    "SET_TEMPO": "SETTINGS",
    "SET_KEY": "SETTINGS",
    "SET_GAIN": "SETTINGS",
}


def apply_event(db, c, event):
    b = event
    data = encode(b.model_dump())
    previous = db.one("SELECT payload FROM player_events WHERE event_id=:i", i=b.event_id)
    if previous:
        require(previous["payload"] == data, "KEY_CONFLICT", 409)
        return
    require(b.session_id == c["session_id"], "SESSION_CHANGED", 409)
    require(
        b.seq == c["last_event_seq"] + 1, "EVENT_GAP", 409, expected_seq=c["last_event_seq"] + 1
    )
    require(c["state"] in ACTIVE, "INVALID_STATE", 409)
    at = utc(b.at)
    require(at <= now(10), "CLOCK_UNKNOWN", 409)
    args = {}
    if b.command_id:
        require(c["pending_id"] == b.command_id, "STALE_COMMAND", 409)
        cmd = db.one("SELECT * FROM player_commands WHERE command_id=:i", i=b.command_id)
        require(cmd["claimed_by"] and cmd["session_id"] == b.session_id, "STALE_COMMAND", 409)
        require(
            b.type in {EVENTS[cmd["op"]], "NOT_ACCEPTED" if cmd["op"] == "START" else "REJECTED"},
            "EVENT_MISMATCH",
            409,
        )
        args = json.loads(cmd["args"])
    else:
        require(
            b.type in ("POSITION", "ENDED", "INTERRUPTED", "OUTPUT_LOST")
            and c["state"] in ("playing", "paused"),
            "INVALID_STATE",
            409,
        )
    version = pinned_version(db, c)
    require(b.position_ms <= version["duration_ms"] + 100, "INVALID_POSITION", 409)
    db.insert(
        "player_events",
        event_id=b.event_id,
        session_id=b.session_id,
        seq=b.seq,
        payload=data,
        at_utc=at,
    )
    db.run(
        "UPDATE channels SET last_event_seq=:seq,updated_at=:t,position_ms=:p WHERE channel=:c",
        seq=b.seq,
        t=at,
        p=min(b.position_ms, version["duration_ms"]),
        c=b.channel,
    )
    if b.type == "NOT_ACCEPTED":
        reject_start(db, c, b.reason or "NOT_ACCEPTED")
        return
    if b.type == "REJECTED":
        finish_command(db, b.command_id, "rejected", b.reason or "NOT_APPLIED")
        return
    if b.type == "POSITION" and not b.command_id:
        return
    final = b.type in ("INTERRUPTED", "OUTPUT_LOST", "ENDED")
    if b.channel == "HALL" and (b.type == "STARTED" or final):
        hall_event(db, c, b.type, at)
    elif b.type == "STARTED":
        db.insert(
            "private_plays",
            preview_session_id=b.session_id,
            actor_ref=c["actor"],
            version_id=c["version_id"],
            manifest_rev=c["manifest_rev"],
            started_at=at,
        )
    state = {
        "STARTED": "playing",
        "RESUMED": "playing",
        "PAUSED": "paused",
        "ENDED": "ended",
        "INTERRUPTED": "interrupted",
        "OUTPUT_LOST": "interrupted",
    }.get(b.type, c["state"])
    if b.channel == "PREVIEW" and b.type in ("INTERRUPTED", "OUTPUT_LOST"):
        state = "blocked" if b.type == "OUTPUT_LOST" else "stopped"
    db.run(
        """UPDATE channels SET state=:s,rate=:rate,gain=:gain,semitones=:key,channel_rev=channel_rev+1,
              incident=:issue WHERE channel=:c""",
        s=state,
        rate=args.get("rate", c["rate"]),
        gain=args.get("gain", c["gain"]),
        key=args.get("semitones", c["semitones"]),
        issue=("PREVIEW_OUTPUT" if b.channel == "PREVIEW" else "OUTPUT_LOST")
        if b.type == "OUTPUT_LOST"
        else None,
        c=b.channel,
    )
    if b.command_id:
        finish_command(db, b.command_id, "applied")
    elif final and c["pending_id"]:
        finish_command(db, c["pending_id"], "rejected", "SESSION_ENDED")


@router.post("/driver/events")
def event(request: Request, body: Event):
    with local(request, write=True) as (db, actor):
        verify_driver(request, db, actor)
        apply_event(db, channel_row(db, body.channel), body)
        return {"event_id": body.event_id, "seq": body.seq}


class EventJournal(Input):
    events: list[Event] = Field(min_length=1, max_length=512)


@router.post("/driver/reconcile")
def reconcile_journal(request: Request, body: EventJournal):
    """Apply facts from the previous engine after its lease expired, without claiming commands."""
    device = authorized(request)
    with local(request, write=True) as (db, actor):
        previous = db.one(
            "SELECT * FROM driver WHERE actor=:a AND driver_hash=:h", a=actor, h=device
        )
        require(previous, "DRIVER_CHANGED", 409)
        require(previous["seen_at"] <= now(-6), "DRIVER_BUSY", 409)
        for item in body.events:
            apply_event(db, channel_row(db, item.channel), item)
        return {"acknowledged": [item.event_id for item in body.events]}


@router.get("/channels/{channel}/events/{session_id}")
def history(request: Request, channel: Channel, session_id: ID, after_seq: int = 0):
    with local(request) as (db, _):
        require(channel_row(db, channel)["session_id"] == session_id, "SESSION_CHANGED", 409)
        return {
            "items": [
                json.loads(r["payload"])
                for r in db.rows(
                    "SELECT payload FROM player_events WHERE session_id=:s AND seq>:n ORDER BY seq LIMIT 200",
                    s=session_id,
                    n=after_seq,
                )
            ]
        }


class Recovery(Input):
    session_id: ID
    expected_rev: int
    result: Literal["not_accepted", "interrupted"]
    evidence: Label


@router.post("/channels/{channel}/recover")
def recover(request: Request, channel: Channel, body: Recovery):
    """The operator first isolates the old device. A timeout alone is not evidence."""
    authorized(request)
    with local(request, write=True) as (db, actor):
        c = channel_row(db, channel)
        require(
            c["session_id"] == body.session_id and c["channel_rev"] == body.expected_rev,
            "SESSION_CHANGED",
            409,
        )
        require(
            not db.value("SELECT 1 FROM driver WHERE seen_at>:t", t=now(-6)), "DRIVER_BUSY", 409
        )
        if body.result == "not_accepted":
            require(c["state"] == "ready", "INVALID_STATE", 409)
            reject_start(db, c, "OPERATOR_CONFIRMED")
        else:
            require(c["state"] in ("paused", "playing"), "INVALID_STATE", 409)
            if channel == "HALL":
                hall_event(db, c, "INTERRUPTED", None)
            db.run(
                "UPDATE channels SET state='interrupted',channel_rev=channel_rev+1 WHERE channel=:c",
                c=channel,
            )
            if c["pending_id"]:
                finish_command(db, c["pending_id"], "unknown", "OUTPUT_LOST")
        db.insert(
            "diagnostics",
            id=uid(),
            at_utc=now(),
            kind="recovery",
            detail=encode({"actor": actor, **body.model_dump()}),
        )
        db.run("DELETE FROM driver")
        db.run("UPDATE background SET enabled=0,source_id=NULL,revision=revision+1 WHERE enabled=1")
        return {"result": body.result}
