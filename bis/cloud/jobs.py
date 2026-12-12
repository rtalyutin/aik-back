import hashlib
import json
from typing import Literal

from fastapi import APIRouter, Request, Response
from fastapi import UploadFile as ApiFile
from pydantic import Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from ..common import ID, Input, Label, Problem, Receipt, console, digest, encode, now, require, uid
from ..media import check_asset_sizes, duration_ms
from ..rights import PREPARATION, check, grants
from .auth import HOST, MANAGER, PREP, audit, cloud
from .repertoire import assignment, find, invalidate, mutation
from .staging import bind_input, staged

router = APIRouter()


def job_status(j):
    return dict(
        job_id=j["id"],
        page_ref=j["page_ref"],
        page_url="/songs/" + j["page_ref"],
        target_room_id=j["room_id"],
        **{
            k: j[k]
            for k in (
                "state",
                "stage",
                "accepted_at",
                "updated_at",
                "result_version_id",
                "manifest_rev",
                "error_code",
                "correlation_id",
            )
        },
    )


def record_job_state(db, job):
    db.insert(
        "job_events",
        id=uid(),
        job_id=job["id"],
        stage=job["stage"],
        state=job["state"],
        at_utc=job["updated_at"],
        epoch=job.get("epoch", 0),
        error_code=job.get("error_code"),
    )


def upload_operation(db, user, room, source_id, sha, key):
    """A12 is checked for the original room before comparing an accepted upload."""
    require(room == user["room_id"])
    src = find(db, "sources", source_id, user)
    scope = "upload:" + user["venue_id"]
    db.lock("receipt:" + scope + ":" + key)
    original = db.one(
        "SELECT room_id,actor FROM jobs WHERE venue_id=:venue AND upload_key=:key",
        venue=user["venue_id"],
        key=key,
    )
    if original and original["room_id"] != room:
        require(
            db.value(
                """SELECT 1 FROM memberships WHERE room_id=:r AND staff_id=:s
            AND role IN ('host','sound_engineer') AND state='active'
            AND (valid_until IS NULL OR valid_until>:t)""",
                r=original["room_id"],
                s=user["staff_id"],
                t=now(),
            )
        )
    # Preserve the original actor for audit even if a colleague recovers the receipt.
    op = Receipt(
        db, scope, original["actor"] if original else user["staff_id"], key, [room, source_id, sha]
    )
    if not op.previous:
        require(
            src["kind"] == "venue_mp3" and not check(grants(db, room, source_id), PREPARATION),
            "SOURCE_NOT_ALLOWED",
            403,
        )
        require(
            not db.value("SELECT 1 FROM jobs WHERE state NOT IN ('failed','succeeded')"),
            "SLOT_BUSY",
            409,
        )
    return src, op


def intake(request, room, source_id, stream, key):
    sha = hashlib.file_digest(stream, "sha256").hexdigest()
    with cloud(request, *PREP) as (db, user):
        src, op = upload_operation(db, user, room, source_id, sha, key)
        if op.previous:
            return 200, op.previous
    stream.seek(0)
    data = stream.read()
    duration = duration_ms(data, upload=True)
    require(sha == src["sha256"], "SOURCE_MISMATCH", 422)
    with (
        staged(request.app.state, data, sha) as ticket,
        cloud(request, *PREP, write=True) as (db, user),
    ):
        db.lock("global-job-slot")
        src, op = upload_operation(db, user, room, source_id, sha, key)
        bind_input(db, ticket, sha)
        if op.previous:
            return 200, op.previous
        require(sha == src["sha256"], "SOURCE_MISMATCH", 422)
        t = now()
        job = dict(
            id=uid("J-"),
            venue_id=user["venue_id"],
            room_id=room,
            source_id=source_id,
            actor=user["staff_id"],
            page_ref=uid("P-"),
            correlation_id=request.state.trace,
            upload_key=key,
            input_hash=sha,
            accepted_at=t,
            updated_at=t,
            state="accepted",
            stage="intake",
            candidate_id=uid("V-"),
            checkpoint=encode(
                {
                    "duration_ms": duration,
                    "deadline": now(900),
                    "requested_language": src["language_code"],
                }
            ),
            next_run=t,
        )
        db.insert("jobs", **job)
        record_job_state(db, job)
        return 202, op.save(
            dict(
                job_id=job["id"],
                page_ref=job["page_ref"],
                page_url="/songs/" + job["page_ref"],
                status_url="/cloud/v1/jobs/" + job["id"],
                target_room_id=room,
                accepted_at=t,
                correlation_id=job["correlation_id"],
                state="accepted",
            )
        )


def validate_session(request):
    with cloud(request, *PREP):
        pass


@router.post(
    "/jobs",
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["target_room_id", "source_id", "file"],
                        "properties": {
                            "target_room_id": {"type": "string"},
                            "source_id": {"type": "string"},
                            "file": {"type": "string", "format": "binary"},
                        },
                    }
                }
            },
        }
    },
)
async def submit(request: Request, response: Response):
    await run_in_threadpool(validate_session, request)
    key = request.headers.get("idempotency-key", "").strip()
    require(0 < len(key) <= 128, "INVALID_INPUT", 400)
    require(
        request.headers.get("content-type", "").split(";")[0].lower() == "multipart/form-data",
        "UNSUPPORTED_MEDIA_TYPE",
        415,
    )
    limit = request.app.state.cfg.max_upload_mb * 1024 * 1024
    try:
        async with request.form(max_files=1, max_fields=2, max_part_size=512) as form:
            require(
                sorted(form) == ["file", "source_id", "target_room_id"]
                and isinstance(form["file"], UploadFile)
                and all(
                    isinstance(form[k], str) and form[k] for k in ("source_id", "target_room_id")
                ),
                "INVALID_INPUT",
                400,
            )
            upload = form["file"]
            require(upload.size is not None and upload.size <= limit, "FILE_TOO_LARGE", 413)
            room, source = form["target_room_id"], form["source_id"]
            response.status_code, result = await run_in_threadpool(
                intake, request, room, source, upload.file, key
            )
    except (HTTPException, ValueError) as e:
        raise Problem(400, "INVALID_INPUT") from e
    response.headers["Location"] = result["page_url"]
    return result


@router.get("/jobs")
def jobs(request: Request):
    with cloud(request, *PREP) as (db, user):
        rows = db.rows(
            """SELECT j.*,s.recording FROM jobs j JOIN sources s ON s.id=j.source_id
             WHERE j.room_id=:r ORDER BY j.accepted_at DESC LIMIT 100""",
            r=user["room_id"],
        )
        return {"items": [{**job_status(j), "recording": j["recording"]} for j in rows]}


@router.get("/jobs/{job_id}")
def status(request: Request, job_id: ID):
    with cloud(request, *PREP) as (db, user):
        return job_status(find(db, "jobs", job_id, user))


def current_review(db, version):
    row = db.one(
        """SELECT id AS review_id, venue_id,version_id,manifest_rev,actor_ref,decided_at,review_rev,
                  decision,reason_code,reason,reference_ref FROM reviews WHERE version_id=:v ORDER BY review_rev DESC LIMIT 1""",
        v=version,
    )
    return {"review": row, "review_rev": row["review_rev"] if row else 0}


@router.get("/songs/{page_ref}")
def page(request: Request, page_ref: ID):
    with cloud(request, *PREP) as (db, user):
        j = db.one(
            "SELECT * FROM jobs WHERE page_ref=:p AND room_id=:r", p=page_ref, r=user["room_id"]
        )
        require(j)
        src = find(db, "sources", j["source_id"], user)
        v = j["result_version_id"]
        result = {
            **job_status(j),
            "recording": src["recording"],
            "status_url": "/cloud/v1/jobs/" + j["id"],
        }
        if console(request):
            result["first_ready_at"] = db.value(
                "SELECT MIN(observed_at) FROM console_readiness WHERE version_id=:v AND manifest_rev=:m",
                v=v,
                m=j["manifest_rev"],
            )
        if v:
            # Job status always identifies the original result. The console must play
            # and review today's assigned package even after a later repackage.
            if console(request):
                result["manifest_rev"] = find(db, "versions", v, user)["manifest_rev"]
            evidence = grants(db, user["room_id"], src["id"], v)
            result.update(
                **current_review(db, v),
                assignment=assignment(db, user["room_id"], v),
                reference_ref=src["origin_ref"] if not check(evidence, {"REFERENCE"}) else None,
                warnings=json.loads(j["checkpoint"]).get("warnings", []),
                preview=db.one(
                    """SELECT preview_session_id,station_id,started_at FROM preview_starts
                WHERE version_id=:v AND actor_ref=:a AND room_id=:r AND manifest_rev=:m ORDER BY started_at DESC LIMIT 1""",
                    v=v,
                    m=result["manifest_rev"],
                    a=user["staff_id"],
                    r=user["room_id"],
                ),
            )
        return result


@router.get("/versions/{version}/reviews/current")
def read_review(request: Request, version: ID):
    with cloud(request, *PREP) as (db, user):
        find(db, "versions", version, user)
        return current_review(db, version)


class Review(Input):
    page_ref: ID
    room_id: ID
    station_id: ID
    manifest_rev: ID
    preview_session_id: ID
    expected_review_rev: int = Field(ge=0)
    decision: Literal["approved", "rejected"]
    reference_ref: Label | None = None
    reason_code: (
        Literal[
            "WRONG_WORDS",
            "WORDS_MISSING",
            "RESIDUAL_VOCAL",
            "ENTRY_TIMING",
            "CAPTIONS_READABILITY",
            "AUDIO_QUALITY",
            "OTHER",
        ]
        | None
    ) = None
    reason: Label | None = None


@router.post("/versions/{version}/reviews")
def review(request: Request, response: Response, version: ID, body: Review):
    with cloud(request, HOST, write=True) as (db, user):
        require(body.room_id == user["room_id"])
        row = find(db, "versions", version, user)
        require(
            db.value(
                "SELECT id FROM jobs WHERE page_ref=:p AND result_version_id=:v AND room_id=:r",
                p=body.page_ref,
                v=version,
                r=body.room_id,
            )
        )
        op = mutation(db, user, request, body)
        if op.previous:
            return op.previous
        rev = current_review(db, version)["review_rev"]
        require(rev == body.expected_review_rev, "REVIEW_STALE", 409, current_revision=rev)
        play = db.one(
            """SELECT * FROM preview_starts WHERE station_id=:s AND preview_session_id=:p AND room_id=:r""",
            s=body.station_id,
            p=body.preview_session_id,
            r=body.room_id,
        )
        require(play, "PREVIEW_UNCONFIRMED", 409)
        require(
            play["actor_ref"] == user["staff_id"]
            and play["version_id"] == version
            and row["manifest_rev"] == body.manifest_rev == play["manifest_rev"],
            "PREVIEW_MISMATCH",
            409,
        )
        if body.decision == "approved":
            src = find(db, "sources", row["source_id"], user)
            require(
                src["origin_ref"] == body.reference_ref
                and not check(grants(db, body.room_id, src["id"], version), {"REFERENCE"}),
                "REFERENCE_REQUIRED",
                422,
            )
        else:
            require(body.reason and body.reason_code, "REASON_REQUIRED", 422)
        db.insert(
            "reviews",
            id=uid("RV-"),
            venue_id=user["venue_id"],
            version_id=version,
            actor_ref=user["staff_id"],
            review_rev=rev + 1,
            decided_at=now(),
            **body.model_dump(exclude={"expected_review_rev", "page_ref", "room_id"}),
        )
        invalidate(db, body.room_id, version=version)
        response.status_code = 201
        return op.save(current_review(db, version)["review"])


def publish_version(
    db, src, venue, version, manifest, duration, kind, mode="preview", song_id=None
):
    artist, sep, song = src["recording"].partition(" — ")
    title, _, label = (song if sep else artist).partition(" · ")
    if not song_id:
        song_id = uid("S-")
        db.insert("songs", id=song_id, title=title.strip() or src["recording"], venue_id=venue)
    else:
        require(db.value("SELECT 1 FROM songs WHERE id=:s AND venue_id=:v", s=song_id, v=venue))
    db.insert(
        "versions",
        id=version,
        song_id=song_id,
        source_id=src["id"],
        room_id=src["room_id"],
        artist=artist.strip() if sep and artist.strip() else "Исполнитель не указан",
        version_label=label.strip() or src["source_revision"],
        kind=kind,
        manifest_rev=manifest["manifest_rev"],
        duration_ms=duration,
        manifest=encode(manifest),
        created_at=now(),
    )
    db.insert(
        "manifest_revisions",
        version_id=version,
        manifest_rev=manifest["manifest_rev"],
        room_id=src["room_id"],
        manifest=encode(manifest),
        duration_ms=duration,
        created_at=now(),
    )
    db.insert(
        "assignments",
        id=uid("A-"),
        room_id=src["room_id"],
        version_id=version,
        mode=mode,
        revision=1,
        manifest_rev=manifest["manifest_rev"],
        saved_at=now(),
    )


@router.post("/sources/{source_id}/supply")
def supply(request: Request, response: Response, source_id: ID, minus: ApiFile, captions: ApiFile):
    from ..media import package

    with cloud(request, MANAGER) as (db, user):
        src = find(db, "sources", source_id, user)
        require(
            src["kind"] == "supplier_package"
            and not check(grants(db, user["room_id"], source_id), {"К.01", "К.06а", "К.06б"}),
            "SOURCE_NOT_ALLOWED",
            403,
        )
    limit = request.app.state.cfg.audio_limit_mb * 1024 * 1024
    audio = minus.file.read(limit + 1)
    raw = captions.file.read(2_000_001)
    require(len(audio) <= limit and len(raw) <= 2_000_000, "FILE_TOO_LARGE", 413)
    try:
        text = json.loads(raw)
    except ValueError as e:
        raise Problem(422, "CAPTIONS_SCHEMA") from e
    require(
        isinstance(text, dict) and text.get("version_id") == src["supplier_item_id"],
        "CAPTIONS_VERSION",
        422,
    )
    key = request.headers.get("idempotency-key")
    query = [source_id, digest(audio), digest(raw)]
    version = uid("V-")
    text["version_id"] = version
    mime = (
        "audio/flac"
        if audio.startswith(b"fLaC")
        else "audio/wav"
        if audio.startswith(b"RIFF")
        else "audio/mpeg"
    )
    with cloud(request, MANAGER, write=True) as (db, user):
        find(db, "sources", source_id, user)
        op = Receipt(db, "supply:" + user["venue_id"], user["staff_id"], key, query)
        if op.previous:
            return op.previous
        require(
            not check(grants(db, user["room_id"], source_id), {"К.01", "К.06а", "К.06б"}),
            "SOURCE_NOT_ALLOWED",
            403,
        )
        require(
            not db.value("SELECT 1 FROM versions WHERE source_id=:s", s=source_id),
            "ALREADY_IMPORTED",
            409,
        )
        db.lock("global-job-slot")
        manifest = package(request.app.state.objects, version, audio, text, mime)
        publish_version(
            db, src, user["venue_id"], version, manifest, text["duration_ms"], "starter"
        )
        audit(db, user, "supply.accept", version, query)
        response.status_code = 201
        return op.save({"version_id": version, "manifest_rev": "m1"})


class DirectIndex(Input):
    model_config = {"str_strip_whitespace": False}
    index_json: str = Field(min_length=2, max_length=32768)
    trusted_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    duration_ms: int = Field(gt=0, le=600000, strict=True)


@router.post("/sources/{source_id}/direct-index")
def direct_supply(request: Request, response: Response, source_id: ID, body: DirectIndex):
    """Only the supplier's independently attested index may enter cloud storage."""
    from pydantic import TypeAdapter, ValidationError

    from ..media import validate_manifest
    from . import repertoire

    with cloud(request, MANAGER, write=True) as (db, user):
        src = find(db, "sources", source_id, user)
        op = repertoire.mutation(db, user, request, body)
        if op.previous:
            return op.previous
        require(
            src["kind"] == "supplier_package"
            and not check(grants(db, user["room_id"], source_id), {"К.01", "К.02"}),
            "SOURCE_NOT_ALLOWED",
            403,
        )
        require(
            not db.value("SELECT 1 FROM versions WHERE source_id=:s", s=source_id),
            "ALREADY_IMPORTED",
            409,
        )
        require(digest(body.index_json) == body.trusted_sha256, "INDEX_MISMATCH", 422)
        try:
            manifest = json.loads(body.index_json)
            require(
                isinstance(manifest, dict) and manifest.get("delivery_kind") == "direct",
                "MANIFEST_INVALID",
                422,
            )
            key = TypeAdapter(ID).validate_python(src["supplier_item_id"])
            rev = TypeAdapter(ID).validate_python(manifest.get("manifest_rev"))
            validate_manifest(manifest, key, rev)
            check_asset_sizes(manifest, request.app.state.cfg.audio_limit_mb)
        except (ValueError, ValidationError) as e:
            raise Problem(422, "MANIFEST_INVALID") from e
        require(not db.value("SELECT 1 FROM versions WHERE id=:key", key=key), "DATA_CONFLICT", 409)
        publish_version(db, src, user["venue_id"], key, manifest, body.duration_ms, "starter")
        db.insert(
            "direct_supplies",
            version_id=key,
            source_id=source_id,
            trusted_index_sha256=body.trusted_sha256,
            received_by=user["staff_id"],
            received_at=now(),
        )
        audit(db, user, "supply.direct", key, dict(source_id=source_id, hash=body.trusted_sha256))
        response.status_code = 201
        return op.save({"version_id": key, "manifest_rev": rev})
