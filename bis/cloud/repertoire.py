import json
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import Field

from ..common import ID, Input, Label, Receipt, console, encode, expected, now, require, uid, utc
from ..rights import OPS, PREPARATION, check, grants, permission
from .auth import MANAGER, PREP, audit, cloud
from .erasure import removed

router = APIRouter()


def mutation(db, user, request, body):
    payload = body.model_dump()
    # Preserve receipt fingerprints for sources registered before c017.
    if isinstance(body, Source) and body.language_code is None:
        payload.pop("language_code", None)
    return Receipt(
        db,
        "admin:" + user["venue_id"],
        user["staff_id"],
        request.headers.get("idempotency-key"),
        [user["room_id"], request.method, request.url.path, payload],
    )


def find(db, table, key, user):
    row = db.one(f"SELECT * FROM {table} WHERE id=:key AND room_id=:r", key=key, r=user["room_id"])
    require(row)
    return row


class Source(Input):
    expected_revision: Literal[0]
    kind: Literal["venue_mp3", "supplier_package"]
    origin_ref: Label
    source_revision: Label
    recording: Label
    room_id: ID
    sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    supplier_item_id: Label | None = None
    language_code: Literal["ru", "en"] | None = None


def source_view(db, row, detailed=False):
    evidence = grants(db, row["room_id"], row["id"])
    required = PREPARATION if row["kind"] == "venue_mp3" else {"К.01", "К.06а", "К.06б"}
    return {
        **(
            row
            if detailed
            else {
                k: row[k] for k in ("revision", "kind", "source_revision", "origin_ref", "room_id")
            }
        ),
        **(
            {
                "direct_allowed": row["kind"] == "supplier_package"
                and not check(evidence, {"К.01", "К.02"})
            }
            if detailed
            else {}
        ),
        "source_id": row["id"],
        "verification_state": "confirmed" if not check(evidence, required) else "unconfirmed",
    }


@router.post("/sources")
def register_source(body: Source, request: Request, response: Response):
    with cloud(request, MANAGER, write=True) as (db, user):
        require(body.room_id == user["room_id"])
        require(body.kind == "venue_mp3" or body.language_code is None, "INVALID_SOURCE", 422)
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        require(
            body.sha256 if body.kind == "venue_mp3" else body.supplier_item_id,
            "INVALID_SOURCE",
            422,
        )
        require(
            not db.value(
                """SELECT id FROM sources WHERE room_id=:r AND origin_ref=:ref AND source_revision=:rev""",
                r=body.room_id,
                ref=body.origin_ref,
                rev=body.source_revision,
            ),
            "SOURCE_EXISTS",
            409,
        )
        key = uid("SRC-")
        fields = body.model_dump(exclude={"expected_revision"})
        if body.sha256:
            fields["sha256"] = body.sha256.lower()
        db.insert("sources", id=key, created_at=now(), **fields)
        audit(db, user, "source.register", key, fields)
        response.status_code = 201
        return op.save({"source_id": key, "revision": 1, "verification_state": "unconfirmed"})


@router.get("/sources")
def sources(request: Request, room_id: ID, cursor: ID | None = None):
    with cloud(request, MANAGER) as (db, user):
        require(user["room_id"] == room_id)
        rows = db.rows(
            "SELECT * FROM sources WHERE room_id=:r AND id>:c ORDER BY id LIMIT 101",
            r=room_id,
            c=cursor or "",
        )
        return {
            "items": [source_view(db, row, console(request)) for row in rows[:100]],
            "next_cursor": rows[99]["id"] if len(rows) > 100 else None,
        }


@router.get("/sources/{source_id}")
def source(request: Request, source_id: ID):
    with cloud(request, MANAGER) as (db, user):
        return source_view(db, find(db, "sources", source_id, user), console(request))


@router.get("/upload-sources")
def uploads(request: Request, room_id: ID):
    with cloud(request, *PREP) as (db, user):
        require(room_id == user["room_id"])
        rows = db.rows(
            "SELECT id AS source_id,recording FROM sources WHERE room_id=:r AND kind='venue_mp3' ORDER BY created_at DESC",
            r=room_id,
        )
        return {
            "items": [
                row for row in rows if not check(grants(db, room_id, row["source_id"]), PREPARATION)
            ],
            "next_cursor": None,
        }


class Grant(Input):
    expected_revision: int = Field(ge=0)
    operations: list[Label] = Field(min_length=1, max_length=32)
    room_id: ID
    territory: Label
    valid_from: Label
    valid_until: Label | None
    evidence_ref: Label
    verification_state: Literal["confirmed", "denied", "unconfirmed", "out_of_scope"]
    constraints: dict = Field(default_factory=dict)


class Revoke(Input):
    expected_revision: int = Field(ge=1)
    reason: Label


def grant_view(g, db=None):
    g = dict(g)
    g["grant_id"] = g.pop("id")
    g["operations"] = json.loads(g["operations"])
    g["constraints"] = json.loads(g.pop("limits_json"))
    g["state"] = "revoked" if g.pop("revoked_reason") else g["verification_state"]
    g["verified_operations"] = (
        g["operations"] if not check([{**g, "limits": g["constraints"]}], g["operations"]) else []
    )
    for key in ("source_id", "version_id"):
        if not g[key]:
            g.pop(key)
    g["station_state"] = "pending"
    if db:
        observation = db.one(
            """SELECT o.state AS station_state,o.observed_at FROM grant_observations o JOIN stations st
            ON o.station_id=st.id AND st.active=1 WHERE o.grant_id=:id AND o.revision=:rev""",
            id=g["grant_id"],
            rev=g["revision"],
        )
        if observation:
            g.update(observation)
    return g


@router.get("/grants/{grant_id}")
def get_grant(request: Request, grant_id: ID):
    with cloud(request, MANAGER) as (db, user):
        return grant_view(find(db, "rights_grants", grant_id, user), db)


@router.get("/sources/{source_id}/grants")
def source_grants(request: Request, source_id: ID):
    with cloud(request, MANAGER) as (db, user):
        find(db, "sources", source_id, user)
        rows = db.rows(
            "SELECT * FROM rights_grants WHERE source_id=:s ORDER BY saved_at DESC", s=source_id
        )
        return {"items": [grant_view(g, db) for g in rows], "next_cursor": None}


@router.get("/grants")
def list_grants(request: Request):
    with cloud(request, MANAGER) as (db, user):
        return {
            "items": [
                grant_view(g, db)
                for g in db.rows(
                    "SELECT * FROM rights_grants WHERE room_id=:r ORDER BY saved_at DESC",
                    r=user["room_id"],
                )
            ],
            "next_cursor": None,
        }


def invalidate(db, room, source=None, version=None):
    db.run(
        """UPDATE assignments SET station_state='pending',observed_at=NULL,observed_manifest_rev=NULL,observed_assignment_rev=NULL
        WHERE room_id=:r AND (version_id=:v OR version_id IN (SELECT id FROM versions WHERE source_id=:s))""",
        r=room,
        v=version,
        s=source,
    )


def write_grant(request, response, body, key, table):
    with cloud(request, MANAGER, write=True) as (db, user):
        obj = find(db, table, key, user)
        require(body.room_id == user["room_id"])
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        editing = table == "rights_grants"
        expected(obj["revision"] if editing else 0, body.expected_revision, "STALE")
        require(not obj.get("revoked_reason"), "GRANT_REVOKED", 409)
        start = utc(body.valid_from)
        end = utc(body.valid_until) if body.valid_until else None
        require(
            (not end or start < end)
            and body.territory == user["territory"]
            and set(body.operations) <= OPS
            and len(set(body.operations)) == len(body.operations),
            "INVALID_CONDITIONS",
            422,
        )
        fields = dict(
            operations=encode(body.operations),
            territory=body.territory,
            valid_from=start,
            valid_until=end,
            evidence_ref=body.evidence_ref,
            verification_state=body.verification_state,
            limits_json=encode(body.constraints),
            saved_at=now(),
        )
        if editing:
            grant_id = key
            db.run(
                """UPDATE rights_grants SET revision=revision+1,operations=:operations,territory=:territory,
                    valid_from=:valid_from,valid_until=:valid_until,evidence_ref=:evidence_ref,
                    verification_state=:verification_state,limits_json=:limits_json,saved_at=:saved_at WHERE id=:id""",
                id=key,
                **fields,
            )
        else:
            grant_id = uid("G-")
            db.insert(
                "rights_grants",
                id=grant_id,
                room_id=body.room_id,
                revision=1,
                source_id=key if table == "sources" else None,
                version_id=key if table == "versions" else None,
                **fields,
            )
            response.status_code = 201
        result = grant_view(find(db, "rights_grants", grant_id, user))
        invalidate(db, body.room_id, result.get("source_id"), result.get("version_id"))
        audit(db, user, "grant.save", grant_id, result)
        return op.save(result)


@router.post("/sources/{source_id}/grants")
def grant_source(request: Request, response: Response, source_id: ID, body: Grant):
    return write_grant(request, response, body, source_id, "sources")


@router.post("/versions/{version_id}/grants")
def grant_version(request: Request, response: Response, version_id: ID, body: Grant):
    return write_grant(request, response, body, version_id, "versions")


@router.patch("/grants/{grant_id}")
def modify_grant(request: Request, response: Response, grant_id: ID, body: Grant):
    return write_grant(request, response, body, grant_id, "rights_grants")


@router.post("/grants/{grant_id}/revoke")
def revoke(request: Request, grant_id: ID, body: Revoke):
    with cloud(request, MANAGER, write=True) as (db, user):
        row = find(db, "rights_grants", grant_id, user)
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        expected(row["revision"], body.expected_revision, "STALE")
        require(not row["revoked_reason"], "GRANT_REVOKED", 409)
        db.run(
            "UPDATE rights_grants SET revision=revision+1,revoked_reason=:why,saved_at=:at WHERE id=:id",
            why=body.reason,
            at=now(),
            id=grant_id,
        )
        invalidate(db, user["room_id"], row["source_id"], row["version_id"])
        audit(db, user, "grant.revoke", grant_id, body.model_dump())
        return op.save(
            {**grant_view(find(db, "rights_grants", grant_id, user)), "station_state": "pending"}
        )


def versions(db, room):
    return db.rows(
        """SELECT v.id AS version_id,v.source_id,v.kind,v.song_id,s.title,v.artist,v.version_label,v.duration_ms,
        v.manifest_rev,v.manifest,a.mode,a.revision AS assignment_rev,a.station_state,a.observed_at,a.saved_at,
        (SELECT decision FROM reviews r WHERE r.version_id=v.id ORDER BY review_rev DESC LIMIT 1) AS review
        FROM versions v JOIN songs s ON s.id=v.song_id JOIN assignments a ON a.version_id=v.id AND a.room_id=v.room_id
        WHERE v.room_id=:r ORDER BY v.created_at DESC, v.id""",
        r=room,
    )


@router.get("/versions")
def repertoire(request: Request):
    with cloud(request, MANAGER) as (db, user):
        rows = versions(db, user["room_id"])
        for row in rows:
            row["erased"] = removed(db, row["version_id"])
            row["delivery_kind"] = json.loads(row.pop("manifest"))["delivery_kind"]
            evidence = grants(db, user["room_id"], row["source_id"], row["version_id"])
            row["denial"] = permission({**row, "mode": "repertoire"}, "public", evidence)
        return {"items": rows}


def assignment(db, room, version):
    row = db.one(
        """SELECT id AS assignment_id,revision,mode,manifest_rev,saved_at,station_state,observed_at,
           observed_manifest_rev,observed_assignment_rev,reason FROM assignments WHERE room_id=:r AND version_id=:v""",
        r=room,
        v=version,
    )
    require(row)
    if row["reason"] is None:
        row.pop("reason")
    return row


@router.get("/rooms/{room}/versions/{version}/assignment")
def read_assignment(request: Request, room: ID, version: ID):
    with cloud(request, MANAGER) as (db, user):
        require(room == user["room_id"])
        return assignment(db, room, version)


class Assignment(Input):
    expected_revision: int = Field(ge=0)
    mode: Literal["repertoire", "preview", "removed"]
    manifest_rev: ID
    reason: Label | None = None


@router.put("/rooms/{room}/versions/{version}/assignment")
def assign(request: Request, room: ID, version: ID, body: Assignment):
    with cloud(request, MANAGER, write=True) as (db, user):
        require(room == user["room_id"])
        row = find(db, "versions", version, user)
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        require(not removed(db, version), "MEDIA_REMOVED", 409)
        current = assignment(db, room, version)
        expected(current["revision"], body.expected_revision, "STALE")
        require(row["manifest_rev"] == body.manifest_rev, "REVISION_MISMATCH", 409)
        require(body.mode != "removed" or body.reason, "REASON_REQUIRED", 422)
        if body.mode == "repertoire":
            review = db.value(
                "SELECT decision FROM reviews WHERE version_id=:id ORDER BY review_rev DESC LIMIT 1",
                id=version,
            )
            denial = permission(
                {**row, "mode": body.mode, "review": review},
                "public",
                grants(db, room, row["source_id"], version),
            )
            require(not denial, denial, 409)
        db.run(
            """UPDATE assignments SET revision=revision+1,mode=:mode,reason=:reason,saved_at=:at,
            station_state='pending',observed_at=NULL,observed_manifest_rev=NULL,observed_assignment_rev=NULL WHERE room_id=:r AND version_id=:v""",
            mode=body.mode,
            reason=body.reason,
            at=now(),
            r=room,
            v=version,
        )
        audit(db, user, "assignment.save", version, body.model_dump())
        return op.save(assignment(db, room, version))


class Members(Input):
    expected_revision: int = Field(ge=0)
    items: list[ID] = Field(max_length=10000)


def list_view(db, scope, room=None):
    row = db.one("SELECT revision,items FROM lists WHERE scope=:s", s=scope)
    state = None
    if row and room:
        state = db.value(
            """SELECT o.state FROM list_observations o JOIN stations st ON o.station_id=st.id AND st.active=1
             WHERE o.scope=:s AND o.revision=:rev AND st.room_id=:r""",
            s=scope,
            rev=row["revision"],
            r=room,
        )
    return {
        "revision": row["revision"] if row else 0,
        "items": json.loads(row["items"]) if row else [],
        "station_state": state or ("pending" if row else "unknown"),
    }


def members(request, scope, body=None):
    with cloud(request, MANAGER, write=body is not None) as (db, user):
        if scope.startswith("venue:"):
            require(scope == "venue:" + user["venue_id"])
        else:
            require(
                db.value(
                    "SELECT 1 FROM shift_projection WHERE id=:s AND room_id=:r",
                    s=scope[6:],
                    r=user["room_id"],
                )
            )
        previous = list_view(db, scope, user["room_id"])
        if body is None:
            return previous
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        expected(previous["revision"], body.expected_revision, "STALE")
        allowed = {row["version_id"] for row in versions(db, user["room_id"])}
        require(
            len(body.items) == len(set(body.items)) and set(body.items) <= allowed,
            "INVALID_MEMBERS",
            422,
        )
        db.run(
            """INSERT INTO lists(scope,revision,items,saved_at) VALUES (:s,1,:i,:t)
             ON CONFLICT(scope) DO UPDATE SET revision=lists.revision+1,items=:i,saved_at=:t""",
            s=scope,
            i=encode(body.items),
            t=now(),
        )
        audit(db, user, "members.save", scope, body.model_dump())
        return op.save(list_view(db, scope))


@router.get("/venues/{venue_id}/collection")
def collection(request: Request, venue_id: ID):
    return members(request, "venue:" + venue_id)


@router.put("/venues/{venue_id}/collection")
def save_collection(request: Request, venue_id: ID, body: Members):
    return members(request, "venue:" + venue_id, body)


@router.get("/shifts/{shift_id}/playlist")
def playlist(request: Request, shift_id: ID):
    return members(request, "shift:" + shift_id)


@router.put("/shifts/{shift_id}/playlist")
def save_playlist(request: Request, shift_id: ID, body: Members):
    return members(request, "shift:" + shift_id, body)


class Repackage(Input):
    expected_revision: int = Field(ge=1)
    manifest_rev: ID


@router.get("/versions/{version}/manifests")
def history(request: Request, version: ID):
    with cloud(request, MANAGER) as (db, user):
        find(db, "versions", version, user)
        rows = db.rows(
            """SELECT manifest_rev,created_at,duration_ms FROM manifest_revisions
               WHERE version_id=:v AND room_id=:room ORDER BY created_at DESC""",
            v=version,
            room=user["room_id"],
        )
        return {"items": rows}


@router.post("/versions/{version}/manifests")
def repackage(request: Request, version: ID, body: Repackage):
    """The client cannot replace audio or captions by changing the package index."""
    from ..media import validate_manifest

    with cloud(request, MANAGER, write=True) as (db, user):
        row = find(db, "versions", version, user)
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        room = user["room_id"]
        require(not removed(db, version), "MEDIA_REMOVED", 409)
        current = assignment(db, room, version)
        require(
            current["revision"] == body.expected_revision,
            "STALE",
            409,
            current_revision=current["revision"],
        )
        manifest = json.loads(row["manifest"])
        require(manifest["delivery_kind"] == "cloud", "DIRECT_INDEX_REQUIRED", 422)
        require(current["manifest_rev"] != body.manifest_rev, "INVALID_ARGUMENT", 422)
        rev = body.manifest_rev
        manifest.update(manifest_rev=rev, locator=f"packs/{version}/{rev}/manifest")
        validate_manifest(manifest, version, rev)
        previous = db.value(
            "SELECT manifest FROM manifest_revisions WHERE version_id=:v AND manifest_rev=:m",
            v=version,
            m=rev,
        )
        if previous:
            require(previous == encode(manifest), "MANIFEST_CHANGED", 409)
        else:
            db.insert(
                "manifest_revisions",
                version_id=version,
                manifest_rev=rev,
                room_id=room,
                manifest=encode(manifest),
                duration_ms=row["duration_ms"],
                created_at=now(),
            )
        db.run(
            "UPDATE versions SET manifest_rev=:m,manifest=:doc WHERE id=:v",
            m=rev,
            doc=encode(manifest),
            v=version,
        )
        db.run(
            """UPDATE assignments SET manifest_rev=:m,revision=revision+1,saved_at=:t
                WHERE version_id=:v AND room_id=:r""",
            m=rev,
            t=now(),
            v=version,
            r=room,
        )
        invalidate(db, room, version=version)
        audit(db, user, "manifest.select", version, body.model_dump())
        return op.save(assignment(db, room, version))
