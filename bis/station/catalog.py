import hmac
import json
import re
import unicodedata
from typing import Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import Field

from ..common import ID, Input, Label, Receipt, encode, now, require, uid
from ..db import tx
from ..rights import check, required
from .core import binding, card, current, denial, emit, get_version, guest, host, local

router = APIRouter(prefix="/catalog")
Scope = Literal["all", "starter", "venue", "evening"]


def normalize(s):
    return " ".join(
        re.findall(r"[^\W_]+", unicodedata.normalize("NFC", s).lower().replace("ё", "е"))
    )


class Search(Input):
    scope: Scope = "all"
    limit: int = Field(default=20, ge=1, le=50)
    cursor: str | None = None
    search_id: ID
    q: Label
    field: Literal["any", "title", "artist", "version", "lyrics"] = "any"


def context(db, request):
    if request.headers.get("x-guest-context"):
        actor = "guest:" + guest(db, request)["context_id"]
    else:
        actor = host(db, request)
    shift = current(db)
    require(shift, "SHIFT_CLOSED", 409)
    return actor, shift


def rank(row, query, field, scope, shift_id):
    playlist = json.loads(row["playlist"])
    if (
        (scope == "starter" and row["kind"] != "starter")
        or (scope == "evening" and shift_id not in playlist)
        or (scope == "venue" and row["venue_pos"] is None)
    ):
        return None
    fields = [normalize(row[k]) for k in ("title", "artist", "version_label")]
    order = playlist[shift_id] if scope == "evening" else 0
    base = (order, *fields, row["version_id"])
    if not query:
        return (0, *base)
    lyrics = row["lyrics"] or ""
    if check(json.loads(row["grants_json"]), required(row["kind"], "lyrics")):
        lyrics = ""
    scores = []
    for i, (name, value) in enumerate(
        zip(("title", "artist", "version", "lyrics"), [*fields, lyrics], strict=True)
    ):
        if field in ("any", name) and f" {query} " in f" {value} ":
            scores.append(i if i < 3 and query == value else i + 3)
    return (min(scores), *base) if scores else None


def page(request, scope, limit, cursor, search=None):
    cfg = request.app.state.cfg
    with tx(request.app.state.station, read=search is None) as db:
        actor, shift = context(db, request)
        secret = binding(db, cfg)["secret"].encode()

        def sign(data):
            return hmac.digest(secret, encode(data).encode(), "sha256").hex()

        query = normalize(search.q) if search else ""
        require(not search or query, "INVALID_QUERY", 422)
        field = search.field if search else "any"
        ctx = [actor, shift["id"], scope, limit, field, query, search.search_id if search else None]
        op = None
        if search:
            op = Receipt(
                db, "search:" + shift["id"] + ":" + actor, actor, search.search_id, sign(ctx)
            )
            require(not cursor or op.previous, "INVALID_CURSOR", 400)
        ranked = []
        for row in db.rows(
            "SELECT * FROM packages WHERE mode='repertoire' AND installation='verified'"
        ):
            if not denial(cfg, row):
                key = rank(row, query, field, scope, shift["id"])
                if key:
                    ranked.append((key, card(row)))
        ranked.sort(key=lambda pair: pair[0])
        snapshot = sign([ctx, [k for k, _ in ranked]])
        start = 0
        if cursor:
            parts = cursor.split(".")
            require(
                len(parts) == 3
                and parts[0].isdecimal()
                and len(parts[0]) <= 10
                and parts[2].isascii()
                and hmac.compare_digest(sign([ctx, *parts[:2]]), parts[2]),
                "INVALID_CURSOR",
                400,
            )
            require(parts[1] == snapshot, "CURSOR_STALE", 409)
            start = int(parts[0])
        if op and not op.previous:
            if not ranked:
                emit(
                    db,
                    shift,
                    "search.no_results",
                    search.search_id,
                    scope=scope,
                    field=field,
                    result_count=0,
                )
            op.save({"recorded": True})
        nxt = None
        end = start + limit
        if end < len(ranked):
            nxt = f"{end}.{snapshot}." + sign([ctx, str(end), snapshot])
        return {"items": [r for _, r in ranked[start:end]], "next_cursor": nxt}


@router.get("/versions")
def browse(
    request: Request,
    scope: Scope = "all",
    limit: int = Query(20, ge=1, le=50),
    cursor: str | None = None,
):
    require(set(request.query_params) <= {"scope", "limit", "cursor"}, "INVALID_QUERY", 422)
    return page(request, scope, limit, cursor)


@router.post("/search")
def search(request: Request, body: Search):
    return page(request, body.scope, body.limit, body.cursor, body)


@router.get("/versions/{version_id}")
def detail(request: Request, version_id: ID):
    require(not request.query_params, "INVALID_QUERY", 422)
    with tx(request.app.state.station, read=True) as db:
        context(db, request)
        version = get_version(db, version_id)
        require(not denial(request.app.state.cfg, version), "VERSION_NOT_AVAILABLE", 404)
        return card(version)


class Demand(Input):
    command_id: ID
    wanted_title: Label | None = None
    wanted_artist: Label | None = None
    wanted_version: Label | None = None
    outcome: Literal["requested", "alternative_chosen"]
    alternative_version_id: ID | None = None


@router.post("/missing-requests")
def missing(request: Request, response: Response, body: Demand):
    with local(request, write=True) as (db, actor):
        shift = current(db)
        require(shift, "SHIFT_CLOSED", 409)
        data = body.model_dump(exclude_none=True, exclude={"command_id"})
        op = Receipt(db, "demand:" + shift["id"], actor, body.command_id, data)
        if op.previous:
            return op.previous
        require(
            any((body.wanted_artist, body.wanted_title, body.wanted_version))
            and bool(body.alternative_version_id) == (body.outcome == "alternative_chosen"),
            "INVALID_INPUT",
            422,
        )
        if body.alternative_version_id:
            require(
                not denial(request.app.state.cfg, get_version(db, body.alternative_version_id)),
                "VERSION_UNAVAILABLE",
                409,
            )
        key = uid("D-")
        db.insert("demands", id=key, shift_id=shift["id"], details=encode(data), created_at=now())
        emit(db, shift, "demand.recorded", key, **data)
        response.status_code = 201
        return op.save({"demand_id": key})


@router.get("/missing-requests")
def demands(request: Request):
    with local(request) as (db, _):
        shift = current(db)
        require(shift, "SHIFT_CLOSED", 409)
        return {
            "items": [
                {"demand_id": row["id"], **json.loads(row["details"])}
                for row in db.rows(
                    "SELECT * FROM demands WHERE shift_id=:s ORDER BY created_at DESC",
                    s=shift["id"],
                )
            ]
        }


@router.get("/durations")
def durations(request: Request):
    with tx(request.app.state.station, read=True) as db:
        context(db, request)
        return {
            r["version_id"]: r["duration_ms"]
            for r in db.rows(
                "SELECT * FROM packages WHERE mode='repertoire' AND installation='verified'"
            )
            if not denial(request.app.state.cfg, r)
        }
