"""Persistent channel state and command inbox. Only driver events confirm sound."""

import json
from datetime import datetime, timedelta
from math import ceil
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import Field

from ..common import ID, Input, Receipt, console, encode, now, require, uid
from .core import binding, denial, driver_ready, get_version, local, media_path, pinned_version

router = APIRouter()
Channel = Literal["HALL", "PREVIEW"]
ACTIVE = ("playing", "paused", "ready", "unknown")
CAPS = {"gain": [0, 1], "rate": [0.75, 1.25], "semitones": [-6, 6]}


def channel_row(db, channel):
    return db.one("SELECT * FROM channels WHERE channel=:c", c=channel)


def snapshot(db, channel, cfg):
    row = channel_row(db, channel)
    row["recorded_state"] = row["state"]
    link = binding(db, cfg)
    version = pinned_version(db, row)
    ready = driver_ready(db, channel)
    dispatch_stalled = row["pending_id"] and db.value(
        "SELECT 1 FROM player_commands WHERE command_id=:id AND claimed_by IS NOT NULL AND created_at<:start",
        id=row["pending_id"],
        start=now(-40),
    )
    if dispatch_stalled:
        row["incident"] = "RECONCILE_REQUIRED"
    if row["state"] in ACTIVE and (not ready or dispatch_stalled):
        row["incident"] = row["incident"] or "OUTPUT_LOST"
        row["state"] = "unknown"
    if version and row["state"] in ACTIVE:
        row["incident"] = row["incident"] or denial(
            cfg, version, "preview" if channel == "PREVIEW" else "public"
        )
    row.pop("actor")
    return {
        **row,
        "capabilities": CAPS,
        "output_ready": ready,
        "room_id": link["room_id"],
        "station_id": link["station_id"],
        "duration_ms": version["duration_ms"] if version else 0,
        "title": version and version["title"],
        "artist": version and version["artist"],
        "version_label": version and version["version_label"],
    }


def pending(db, actor, channel, session, command_id, op, args):
    require(
        not db.value("SELECT command_id FROM player_commands WHERE command_id=:i", i=command_id),
        "KEY_CONFLICT",
        409,
    )
    db.insert(
        "player_commands",
        command_id=command_id,
        session_id=session,
        actor=actor,
        channel=channel,
        op=op,
        args=encode(args),
        outcome="pending",
        created_at=now(),
    )
    db.run("UPDATE channels SET pending_id=:i WHERE channel=:c", i=command_id, c=channel)
    return command_view(db, actor, command_id)


def command_view(db, actor, key):
    row = db.one("SELECT * FROM player_commands WHERE command_id=:i AND actor=:a", i=key, a=actor)
    require(row, "RECEIPT_NOT_FOUND", 404)
    if row["result"]:
        return json.loads(row["result"])
    result = dict(
        command_id=key, outcome=row["outcome"], channel=row["channel"], session_id=row["session_id"]
    )
    if row["channel"] == "PREVIEW":
        result["preview_session_id"] = row["session_id"]
    return result


def start_channel(db, actor, channel, v, command_id, launch_id=None):
    row = channel_row(db, channel)
    require(row["state"] not in ACTIVE and not row["pending_id"], "CHANNEL_BUSY", 409)
    session = uid("PS-")
    db.run(
        """UPDATE channels SET channel_rev=channel_rev+1,state='ready',session_id=:sid,actor=:actor,
         version_id=:v,manifest_rev=:m,launch_id=:l,position_ms=0,rate=1,semitones=0,last_event_seq=0,
         updated_at=:at,incident=NULL WHERE channel=:c""",
        sid=session,
        actor=actor,
        v=v["version_id"],
        m=v["manifest_rev"],
        l=launch_id,
        at=now(),
        c=channel,
    )
    return pending(db, actor, channel, session, command_id, "START", {"gain": row["gain"]})


@router.get("/player/channels/{channel}")
def read_channel(request: Request, channel: Channel):
    with local(request) as (db, _):
        data = snapshot(db, channel, request.app.state.cfg)
        if not console(request):
            for field in (
                "title",
                "artist",
                "version_label",
                "duration_ms",
                "recorded_state",
                "incident",
                "pending_id",
                "updated_at",
            ):
                data.pop(field, None)
        return data


@router.get("/player/channels/{channel}/captions/{session_id}")
def captions(request: Request, channel: Channel, session_id: ID):
    cfg = request.app.state.cfg
    with local(request) as (db, _):
        row = channel_row(db, channel)
        require(row["session_id"] == session_id and row["state"] in ACTIVE)
        v = pinned_version(db, row)
        require(
            v["manifest_rev"] == row["manifest_rev"]
            and not denial(cfg, v, "preview" if channel == "PREVIEW" else "public", verify=True),
            "VERSION_UNAVAILABLE",
            409,
        )
        return json.loads((media_path(cfg, v) / "captions").read_bytes())


@router.get("/player/commands/{command_id}")
def command(request: Request, command_id: ID, response: Response):
    with local(request) as (db, actor):
        result = command_view(db, actor, command_id)
        if result["outcome"] == "pending":
            response.status_code = 202
        return result


class Probe(Input):
    probe_id: ID
    version_id: ID
    manifest_rev: ID


class Preview(Probe):
    command_id: ID


def preview_denial(db, cfg, body):
    version = get_version(db, body.version_id)
    if not version or version["manifest_rev"] != body.manifest_rev:
        return "NOT_INSTALLED"
    issue = denial(cfg, version, "preview", verify=True)
    if issue:
        return issue
    if not driver_ready(db, "PREVIEW"):
        return "PREVIEW_OUTPUT"
    if channel_row(db, "PREVIEW")["state"] in ACTIVE:
        return "CHANNEL_BUSY"
    return None


@router.post("/preview/probes")
def probe(request: Request, body: Probe):
    with local(request, write=True) as (db, actor):
        reason = preview_denial(db, request.app.state.cfg, body)
        if not reason:
            db.run(
                "INSERT OR IGNORE INTO readiness(version_id,manifest_rev,first_ready_at) VALUES (:v,:r,:at)",
                v=body.version_id,
                r=body.manifest_rev,
                at=now(),
            )
        db.run("DELETE FROM probes WHERE expires_at<=:at", at=now())
        if get_version(db, body.version_id):
            require(
                not db.value("SELECT 1 FROM probes WHERE probe_id=:i", i=body.probe_id),
                "KEY_CONFLICT",
                409,
            )
            db.insert(
                "probes",
                actor=actor,
                **body.model_dump(),
                expires_at=now(20),
                ready=int(not reason),
            )
        return {
            "probe_id": body.probe_id,
            "ready": not reason,
            **({"reason": reason} if reason else {}),
        }


class Observation(Probe):
    station_id: ID
    room_id: ID
    discontinuous: bool


@router.post("/preview/probes/observed")
def observed(request: Request, body: Observation):
    """Bound t1 between a successful probe and the console acknowledging receipt.
    The client never supplies the time. This measurement is independent of START.
    """
    cfg = request.app.state.cfg
    with local(request, write=True) as (db, actor):
        require(
            cfg.station_id == body.station_id and cfg.room_id == body.room_id, "WRONG_STATION", 409
        )
        previous = db.one(
            "SELECT * FROM console_readiness WHERE version_id=:v AND manifest_rev=:m",
            v=body.version_id,
            m=body.manifest_rev,
        )
        if previous and previous["probe_id"] == body.probe_id and previous["actor"] == actor:
            return dict(observed_at=previous["observed_at"])
        until = db.value(
            """SELECT expires_at FROM probes WHERE probe_id=:probe_id AND version_id=:version_id AND actor=:actor
                 AND manifest_rev=:manifest_rev AND ready=1 AND expires_at>:at""",
            **body.model_dump(),
            actor=actor,
            at=now(),
        )
        require(until, "PROBE_REQUIRED", 409)
        if previous:
            return dict(observed_at=previous["observed_at"])
        stamp = db.one("SELECT * FROM clock_sample")
        require(stamp, "CLOCK_UNKNOWN", 409)
        sent = datetime.fromisoformat(until) - timedelta(seconds=20)
        received = datetime.fromisoformat(now())
        require(sent <= received, "CLOCK_UNKNOWN", 409)
        half = (received - sent) / 2
        approx = sent + half + timedelta(milliseconds=stamp["offset_ms"])
        # A stale calibration or a discontinuity never counts as a confirmed 5-minute success.
        gap = body.discontinuous or stamp["sampled_at"] < now(-60) or stamp["sampled_at"] > now(1)
        error_ms = stamp["bound_ms"] + ceil(half.total_seconds() * 1000) + 1
        at = approx.isoformat(timespec="microseconds").replace("+00:00", "Z")
        db.insert(
            "console_readiness",
            version_id=body.version_id,
            manifest_rev=body.manifest_rev,
            probe_id=body.probe_id,
            actor=actor,
            observed_at=at,
            offset_ms=stamp["offset_ms"],
            bound_ms=error_ms,
            discontinuous=int(gap),
        )
        return dict(observed_at=at)


@router.post("/preview/starts")
def preview(request: Request, body: Preview, response: Response):
    with local(request, write=True) as (db, actor):
        op = Receipt(db, "player", actor, body.command_id, body.model_dump())
        if op.previous:
            result = command_view(db, actor, body.command_id)
            response.status_code = 202 if result["outcome"] == "pending" else 200
            return result
        match = db.value(
            """SELECT 1 FROM probes WHERE probe_id=:probe_id AND version_id=:version_id AND actor=:actor
              AND manifest_rev=:manifest_rev AND ready=1 AND expires_at>:t""",
            actor=actor,
            t=now(),
            **body.model_dump(),
        )
        require(match, "PROBE_REQUIRED", 409)
        reason = preview_denial(db, request.app.state.cfg, body)
        if not reason:
            db.run(
                "INSERT OR IGNORE INTO readiness(version_id,manifest_rev,first_ready_at) VALUES (:v,:r,:at)",
                v=body.version_id,
                r=body.manifest_rev,
                at=now(),
            )
        require(not reason, reason, 409)
        db.run("DELETE FROM probes WHERE probe_id=:i", i=body.probe_id)
        response.status_code = 202
        return op.save(
            start_channel(db, actor, "PREVIEW", get_version(db, body.version_id), body.command_id)
        )


class Change(Input):
    command_id: ID
    session_id: ID
    expected_rev: int = Field(ge=0)
    op: Literal["PAUSE", "RESUME", "STOP", "SEEK", "SET_GAIN", "SET_TEMPO", "SET_KEY"]
    args: dict[str, float | int]


def validate_change(db, c, b):
    require(c["session_id"] == b.session_id, "STALE_SESSION", 409)
    require(
        c["channel_rev"] == b.expected_rev, "STALE_CHANNEL", 409, current_revision=c["channel_rev"]
    )
    require(not c["pending_id"], "COMMAND_PENDING", 409)
    require(c["state"] in ("paused", "playing"), "INVALID_STATE", 409)
    require(b.op != "RESUME" or c["state"] == "paused", "INVALID_STATE", 409)
    require(b.op != "PAUSE" or c["state"] == "playing", "INVALID_STATE", 409)
    key = {
        "SEEK": "position_ms",
        "SET_GAIN": "gain",
        "SET_TEMPO": "rate",
        "SET_KEY": "semitones",
    }.get(b.op)
    require(set(b.args) == ({key} if key else set()), "INVALID_ARGUMENT", 422)
    if key:
        value = b.args[key]
        if key in ("position_ms", "semitones"):
            require(type(value) is int, "INVALID_ARGUMENT", 422)
        if key == "position_ms":
            require(
                0 <= value < pinned_version(db, c)["duration_ms"],
                "INVALID_ARGUMENT",
                422,
            )
        else:
            require(CAPS[key][0] <= value <= CAPS[key][1], "UNSUPPORTED_SETTING", 422)


@router.post("/player/channels/{channel}/commands")
def change(request: Request, body: Change, channel: Channel, response: Response):
    with local(request, write=True) as (db, actor):
        op = Receipt(db, "player", actor, body.command_id, [channel, body.model_dump()])
        if op.previous:
            result = command_view(db, actor, body.command_id)
            response.status_code = 202 if result["outcome"] == "pending" else 200
            return result
        row = channel_row(db, channel)
        validate_change(db, row, body)
        if body.op not in ("STOP", "PAUSE"):
            require(driver_ready(db, channel), "OUTPUT_LOST", 409)
            reason = denial(
                request.app.state.cfg,
                pinned_version(db, row),
                "preview" if channel == "PREVIEW" else "public",
            )
            require(not reason, reason, 409)
        result = pending(db, actor, channel, body.session_id, body.command_id, body.op, body.args)
        response.status_code = 202
        return op.save(result)


class Background(Input):
    command_id: ID
    expected_rev: int = Field(ge=0)
    enabled: bool
    source_id: ID | None = None


def background(db):
    row = db.one("SELECT enabled,source_id,revision FROM background")
    row["enabled"] = bool(row["enabled"])
    return row


@router.get("/player/background")
def get_background(request: Request):
    with local(request) as (db, _):
        return background(db)


@router.put("/player/background")
def set_background(request: Request, body: Background):
    with local(request, write=True) as (db, actor):
        op = Receipt(db, "player", actor, body.command_id, body.model_dump())
        if op.previous:
            return op.previous
        require(body.expected_rev == background(db)["revision"], "STALE", 409)
        require(bool(body.source_id) == body.enabled, "INVALID_ARGUMENT", 422)
        if body.enabled:
            require(channel_row(db, "HALL")["state"] not in ACTIVE, "CHANNEL_BUSY", 409)
            require(driver_ready(db, "HALL"), "HALL_OUTPUT", 409)
            require(
                not denial(
                    request.app.state.cfg,
                    get_version(db, body.source_id),
                    "background",
                    verify=True,
                ),
                "VERSION_UNAVAILABLE",
                409,
            )
        db.run(
            "UPDATE background SET enabled=:enabled,source_id=:s,revision=revision+1",
            enabled=int(body.enabled),
            s=body.source_id,
        )
        return op.save(background(db))
