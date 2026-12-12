"""SA-20. Store original evidence, apply only a continuous prefix, acknowledge after commit."""

import json
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError

from ..common import ID, Input, Problem, digest, encode, now, require, uid, utc
from ..db import tx
from ..retention import check_archived_replay
from .auth import station_access

router = APIRouter()
ID_CHECK = TypeAdapter(ID)
BASE = {"event_id", "station_id", "room_id", "shift_id", "seq", "type", "entity_id", "occurred_at"}
SPECS = {
    "shift.opened": {"queue_rev"},
    "shift.closed": {"queue_rev"},
    "request.submitted": {"queue_rev", "purpose", "channel", "version_id"},
    "request.changed": {"queue_rev", "action"},
    "launch.dispatched": {
        "queue_rev",
        "request_id",
        "version_id",
        "manifest_rev",
        "dispatch_attempt",
    },
    "launch.not_accepted": {
        "queue_rev",
        "request_id",
        "version_id",
        "manifest_rev",
        "dispatch_attempt",
    },
    "performance.started": {
        "queue_rev",
        "request_id",
        "version_id",
        "manifest_rev",
        "purpose",
        "launch_id",
        "started_at",
    },
    "performance.ended": {
        "queue_rev",
        "request_id",
        "version_id",
        "manifest_rev",
        "purpose",
        "launch_id",
        "ended_at",
    },
    "performance.interrupted": {
        "queue_rev",
        "request_id",
        "version_id",
        "manifest_rev",
        "purpose",
        "launch_id",
        "ended_at",
    },
    "search.no_results": {"scope", "field", "result_count"},
    "demand.recorded": {"outcome"},
}


class Batch(Input):
    schema_version: Literal["1.0"]
    station_id: ID
    events: list[dict] = Field(min_length=1, max_length=250)


def validate(e, station):
    def ok(cond):
        require(cond, "INVALID_EVENT", 422)

    kind = e.get("type")
    ok(isinstance(kind, str) and kind in SPECS)
    fields = BASE | SPECS[kind]
    optional = set()
    ok(fields <= e.keys())
    require(
        e["room_id"] == station["room_id"] and e["station_id"] == station["id"],
        "ACCESS_DENIED",
        403,
    )
    ok(type(e["seq"]) is int and 1 <= e["seq"] < 2**63)
    if "queue_rev" in fields:
        ok(type(e["queue_rev"]) is int and 0 <= e["queue_rev"] < 2**31)
    if "dispatch_attempt" in fields:
        ok(type(e["dispatch_attempt"]) is int and e["dispatch_attempt"] > 0)
    if "purpose" in fields:
        ok(e["purpose"] in ("guest", "tech_check"))
    if kind == "request.submitted":
        optional.add("table_ref")
        if e["purpose"] == "guest":
            ok(e["channel"] in ("oral", "qr") and "table_ref" in e)
        else:
            ok(e["channel"] == "console")
    if kind == "request.changed":
        ok(e["action"] in ("CALL", "MOVE", "SKIP", "RETURN", "CANCEL", "REPLAY"))
        if e["action"] in ("MOVE", "RETURN", "REPLAY"):
            fields.add("before_request_id")
        if e["action"] == "REPLAY":
            fields.add("previous_launch_id")
    if kind == "search.no_results":
        ok(
            e["field"] in ("any", "title", "artist", "version", "lyrics")
            and type(e["result_count"]) is int
            and e["result_count"] == 0
            and e["scope"] in ("all", "starter", "venue", "evening")
        )
    if kind == "demand.recorded":
        optional.update(("wanted_artist", "wanted_title", "wanted_version"))
        ok(optional & e.keys() and e["outcome"] in ("requested", "alternative_chosen"))
        if e["outcome"] == "alternative_chosen":
            fields.add("alternative_version_id")
    ok(fields <= e.keys() <= fields | optional)
    for k, v in e.items():
        if k.endswith("_at"):
            if k == "ended_at" and v is None and kind == "performance.interrupted":
                continue
            ok(isinstance(v, str))
            utc(v)
        elif k.endswith("_id") or k == "manifest_rev":
            if k == "before_request_id" and v is None:
                continue
            try:
                ID_CHECK.validate_python(v, strict=True)
            except ValidationError as exc:
                raise Problem(422, "INVALID_EVENT") from exc
        elif k in optional:
            ok(isinstance(v, str) and 0 < len(v.strip()) <= 200)


def dispute(db, s, e):
    raw = encode(e)
    if not db.value(
        "SELECT id FROM conflicts WHERE station_id=:s AND seq=:n AND alternative=:raw",
        s=s,
        n=e["seq"],
        raw=raw,
    ):
        db.insert(
            "conflicts",
            id=uid("C-"),
            station_id=s,
            seq=e["seq"],
            alternative=raw,
            state="open",
            created_at=now(),
        )


def last_event(db, e, key, kind):
    row = db.value(
        """SELECT COALESCE(c.selected_event,i.payload) FROM inbox i LEFT JOIN event_choices c
        ON i.station_id=c.station_id AND i.seq=c.seq WHERE i.station_id=:s AND i.shift_id=:shift AND i.applied=1
        AND i.entity_id=:id AND i.kind=:kind ORDER BY i.seq DESC LIMIT 1""",
        s=e["station_id"],
        shift=e["shift_id"],
        id=key,
        kind=kind,
    )
    return json.loads(row) if row else None


def project(db, e):
    s = e["station_id"]
    room = e["room_id"]
    shift = e["shift_id"]
    entity = e["entity_id"]
    kind = e["type"]
    rev = e.get("queue_rev")
    if kind == "shift.opened":
        require(
            entity == shift
            and rev == 0
            and not db.value(
                "SELECT 1 FROM shift_projection WHERE id=:i OR (station_id=:s AND closed_at IS NULL)",
                i=shift,
                s=s,
            )
        )
        db.insert(
            "shift_projection",
            id=shift,
            room_id=room,
            station_id=s,
            opened_at=e["occurred_at"],
            queue_rev=0,
        )
        return
    row = db.one(
        "SELECT * FROM shift_projection WHERE id=:i AND station_id=:s AND room_id=:r",
        i=shift,
        s=s,
        r=room,
    )
    require(row and not row["closed_at"])
    if rev is not None:
        require(rev == row["queue_rev"] + 1)
    if kind == "shift.closed":
        require(
            entity == shift
            and not db.value(
                "SELECT 1 FROM performance_projection WHERE shift_id=:i AND outcome IS NULL",
                i=shift,
            )
        )
        db.run("UPDATE shift_projection SET closed_at=:t WHERE id=:i", i=shift, t=e["occurred_at"])
    if kind == "request.submitted":
        require(not last_event(db, e, entity, kind))
        require(
            db.value("SELECT 1 FROM versions WHERE id=:v AND room_id=:r", v=e["version_id"], r=room)
        )
    if e.get("alternative_version_id"):
        require(
            db.value(
                "SELECT 1 FROM versions WHERE id=:v AND room_id=:r",
                v=e["alternative_version_id"],
                r=room,
            )
        )
    if kind == "request.changed":
        require(last_event(db, e, entity, "request.submitted"))
    if kind.startswith(("launch.", "performance.")):
        req = last_event(db, e, e["request_id"], "request.submitted")
        require(req and req["version_id"] == e["version_id"])
        launch_id = e.get("launch_id", entity)
        dispatch = last_event(db, e, launch_id, "launch.dispatched")
        if kind == "launch.dispatched":
            rejected = last_event(db, e, entity, "launch.not_accepted")
            if dispatch:
                require(
                    rejected
                    and rejected["dispatch_attempt"] == dispatch["dispatch_attempt"]
                    and e["dispatch_attempt"] == dispatch["dispatch_attempt"] + 1
                    and all(
                        e[k] == dispatch[k] for k in ("request_id", "version_id", "manifest_rev")
                    )
                )
            else:
                require(e["dispatch_attempt"] == 1)
            require(
                db.value(
                    "SELECT 1 FROM manifest_revisions WHERE version_id=:v AND manifest_rev=:m AND room_id=:r",
                    v=e["version_id"],
                    m=e["manifest_rev"],
                    r=room,
                )
            )
        else:
            require(
                dispatch
                and all(e[k] == dispatch[k] for k in ("request_id", "version_id", "manifest_rev"))
            )
            perf = db.one("SELECT * FROM performance_projection WHERE launch_id=:l", l=launch_id)
            if kind == "launch.not_accepted":
                require(not perf and e["dispatch_attempt"] == dispatch["dispatch_attempt"])
            else:
                require(req["purpose"] == e["purpose"])
                if kind == "performance.started":
                    rejected = last_event(db, e, launch_id, "launch.not_accepted")
                    require(
                        not rejected or rejected["dispatch_attempt"] < dispatch["dispatch_attempt"]
                    )
                    require(
                        not perf
                        and not db.value(
                            "SELECT 1 FROM performance_projection WHERE performance_id=:i", i=entity
                        )
                    )
                    db.insert(
                        "performance_projection",
                        performance_id=entity,
                        **{
                            k: e[k]
                            for k in (
                                "shift_id",
                                "request_id",
                                "version_id",
                                "manifest_rev",
                                "purpose",
                                "launch_id",
                                "started_at",
                            )
                        },
                    )
                else:
                    require(
                        perf
                        and perf["performance_id"] == entity
                        and perf["shift_id"] == shift
                        and not perf["outcome"]
                    )
                    db.run(
                        "UPDATE performance_projection SET outcome=:o,ended_at=:t WHERE launch_id=:l",
                        o=kind.split(".")[1],
                        t=e["ended_at"],
                        l=launch_id,
                    )
    if rev is not None:
        db.run("UPDATE shift_projection SET queue_rev=:r WHERE id=:i", r=rev, i=shift)


def advance(db, s):
    ack = db.value("SELECT ack_seq FROM stations WHERE id=:s", s=s)
    while True:
        n = ack + 1
        row = db.one(
            """SELECT COALESCE(c.selected_event,i.payload) AS payload FROM inbox i
                   LEFT JOIN event_choices c ON c.station_id=i.station_id AND c.seq=i.seq
                   WHERE i.station_id=:s AND i.seq=:n""",
            s=s,
            n=n,
        )
        if not row or db.value(
            "SELECT 1 FROM conflicts WHERE station_id=:s AND seq=:n AND state='open'", s=s, n=n
        ):
            break
        item = json.loads(row["payload"])
        try:
            with db.conn.begin_nested():
                project(db, item)
                db.run("UPDATE inbox SET applied=1 WHERE station_id=:s AND seq=:n", s=s, n=n)
        except (Problem, IntegrityError):
            dispute(db, s, item)
            break
        ack = n
    db.run("UPDATE stations SET ack_seq=:n WHERE id=:s", s=s, n=ack)


def cursor(db, s):
    ack = db.value("SELECT ack_seq FROM stations WHERE id=:s", s=s)
    result = {"station_id": s, "ack_seq": ack, "missing_ranges": [], "received_at": now()}
    start = ack + 1
    for row in db.rows(
        "SELECT seq FROM inbox WHERE station_id=:s AND seq>:n ORDER BY seq", s=s, n=ack
    ):
        if row["seq"] > start:
            result["missing_ranges"].append([start, row["seq"] - 1])
        start = row["seq"] + 1
    conflict = db.one(
        """SELECT id AS conflict_id,seq,state FROM conflicts WHERE station_id=:s AND state='open' ORDER BY seq,created_at,id LIMIT 1""",
        s=s,
    )
    if conflict:
        result.update(conflict=conflict, code="EVENT_CONFLICT")
    return result


def accept_events(db, station, body):
    s = station["id"]
    require(body.station_id == s, "ACCESS_DENIED", 403)
    last = 0
    for e in body.events:
        validate(e, station)
        require(e["seq"] > last, "INVALID_SEQUENCE", 422)
        last = e["seq"]
    for e in body.events:
        raw = encode(e)
        if check_archived_replay(db, s, e, raw):
            continue
        old = db.one(
            """SELECT i.payload,c.selected_event FROM inbox i LEFT JOIN event_choices c
                ON c.station_id=i.station_id AND c.seq=i.seq WHERE i.station_id=:s AND (i.seq=:n OR i.event_id=:i)
                ORDER BY CASE WHEN i.seq=:n THEN 0 ELSE 1 END""",
            s=s,
            n=e["seq"],
            i=e["event_id"],
        )
        if old:
            if raw not in (old["payload"], old["selected_event"]):
                dispute(db, s, e)
        else:
            db.insert(
                "inbox",
                **{
                    k: e[k]
                    for k in (
                        "station_id",
                        "seq",
                        "event_id",
                        "room_id",
                        "shift_id",
                        "entity_id",
                    )
                },
                kind=e["type"],
                payload=raw,
                received_at=now(),
            )
    advance(db, s)
    result = cursor(db, s)
    return result


@router.post("/station-events/batches")
def batch(request: Request, response: Response, body: Batch):
    s = body.station_id
    with station_access(request, s, write=True) as (db, station):
        result = accept_events(db, station, body)
        if result.get("conflict"):
            response.status_code = 409
        return result


@router.get("/stations/{station_id}/event-cursor")
def get_cursor(request: Request, station_id: ID):
    with station_access(request, station_id) as (db, _):
        result = cursor(db, station_id)
        if "conflict" not in result:
            previous = db.one(
                "SELECT c.id AS conflict_id,c.seq,c.state FROM event_decisions d JOIN conflicts c ON c.id=d.conflict_id WHERE d.station_id=:s AND c.state='resolved' ORDER BY d.recorded_at DESC LIMIT 1",
                s=station_id,
            )
            if previous:
                result["conflict"] = previous
        return result


def resolve_event(
    engine, station_id, conflict_id, resolution_key, selected, evidence, operator="ops"
):
    """Operations-only. Applied history cannot be changed by this command."""
    require(evidence.strip() and resolution_key and operator.strip(), "EVIDENCE_REQUIRED", 422)
    fingerprint = digest(encode([station_id, conflict_id, selected, evidence, operator]))
    with tx(engine) as db:
        db.lock("resolution:" + resolution_key)
        prior = db.one(
            "SELECT * FROM event_decisions WHERE resolution_key=:key", key=resolution_key
        )
        if prior:
            require(prior["fingerprint"] == fingerprint, "KEY_CONFLICT", 409)
            return json.loads(prior["result"])
        st = db.one(
            "SELECT * FROM stations WHERE id=:s" + (" FOR UPDATE" if db.postgres else ""),
            s=station_id,
        )
        require(st)
        validate(selected, st)
        n = selected["seq"]
        item = db.one(
            "SELECT * FROM conflicts WHERE station_id=:s AND id=:i AND seq=:n",
            s=station_id,
            i=conflict_id,
            n=n,
        )
        require(item)
        details = encode(
            dict(key=resolution_key, selected=selected, evidence=evidence, operator=operator)
        )
        if item["state"] == "resolved":
            require(item["resolution"] == details, "KEY_CONFLICT", 409)
            return cursor(db, station_id)
        src = db.one("SELECT * FROM inbox WHERE station_id=:s AND seq=:n", s=station_id, n=n)
        require(
            src
            and src["event_id"] == selected["event_id"]
            and src["entity_id"] == selected["entity_id"]
            and src["shift_id"] == selected["shift_id"]
            and src["kind"] == selected["type"],
            "EVENT_MISMATCH",
            409,
        )
        if src["applied"]:
            chosen = db.value(
                "SELECT selected_event FROM event_choices WHERE station_id=:s AND seq=:n",
                s=station_id,
                n=n,
            )
            require((chosen or src["payload"]) == encode(selected), "IMMUTABLE_HISTORY", 409)
        else:
            require(n == st["ack_seq"] + 1, "RESOLVE_PREFIX_FIRST", 409)
            db.insert(
                "event_choices",
                station_id=station_id,
                seq=n,
                conflict_id=conflict_id,
                resolution_key=resolution_key,
                selected_event=encode(selected),
                evidence_ref=evidence,
                decided_at=now(),
            )
        db.run(
            "UPDATE conflicts SET state='resolved',resolution=:d,resolved_at=:t WHERE station_id=:s AND seq=:n AND state='open'",
            d=details,
            t=now(),
            s=station_id,
            n=n,
        )
        advance(db, station_id)
        result = cursor(db, station_id)
        require(result["ack_seq"] >= n, "INVALID_RESOLUTION", 409)
        db.insert(
            "event_decisions",
            resolution_key=resolution_key,
            station_id=station_id,
            conflict_id=conflict_id,
            fingerprint=fingerprint,
            recorded_at=now(),
            operator=operator,
            result=encode(result),
        )
        return result


def recover_events(engine, batch, key, evidence, operator):
    """Import the retired station's original journal into its own room only. No new credentials."""
    require(evidence.strip() and key and operator.strip(), "EVIDENCE_REQUIRED", 422)
    body = Batch.model_validate(batch)
    fingerprint = digest(encode([body.model_dump(), evidence, operator]))
    with tx(engine) as db:
        db.lock("recovery:" + key)
        prior = db.one("SELECT * FROM recovery_batches WHERE id=:k", k=key)
        if prior:
            require(prior["fingerprint"] == fingerprint, "KEY_CONFLICT", 409)
            return json.loads(prior["result"])
        st = db.one(
            """SELECT s.*,r.changed_at FROM stations s JOIN replacements r ON s.id=r.old_station_id
              WHERE s.id=:s AND s.room_id=r.room_id AND s.active=0"""
            + (" FOR UPDATE OF s" if db.postgres else ""),
            s=body.station_id,
        )
        require(st, "STATION_NOT_RETIRED", 409)
        for event in body.events:
            validate(event, st)
            require(utc(event["occurred_at"]) <= st["changed_at"], "AFTER_RETIREMENT", 409)
        result = accept_events(db, st, body)
        db.insert(
            "recovery_batches",
            id=key,
            station_id=st["id"],
            fingerprint=fingerprint,
            recorded_at=now(),
            operator=operator,
            evidence=evidence,
            result=encode(result),
        )
        return result
