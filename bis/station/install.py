"""SA-13. Durable partial downloads, exact-index validation and atomic publication."""

import asyncio
import json
import os
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Request, UploadFile

from ..common import ID, Problem, digest, now, require, uid, utc
from ..db import tx
from ..media import (
    check_asset_sizes,
    duration_ms,
    validate_captions,
    validate_manifest,
    write_atomic,
)
from ..rights import check, permission, required
from .catalog import normalize
from .core import binding, freshness, get_version, local, media_path

router = APIRouter()


def valid_file(path, asset):
    return (
        not path.is_symlink()
        and path.is_file()
        and path.stat().st_size == asset["size_bytes"]
        and digest(path.read_bytes()) == asset["sha256"]
    )


def signature(path):
    return tuple(
        (
            (path / name).stat().st_mtime_ns,
            (path / name).stat().st_ctime_ns,
            (path / name).stat().st_size,
        )
        for name in ("minus", "captions")
    )


def verify_package(path, row):
    try:
        captions = json.loads((path / "captions").read_bytes())
    except ValueError as exc:
        raise Problem(422, "CAPTIONS_SCHEMA") from exc
    payload = (path / "minus").read_bytes()
    mime = next(
        f["media_type"] for f in json.loads(row["manifest"])["files"] if f["role"] == "minus"
    )
    detected = (
        "audio/flac"
        if payload.startswith(b"fLaC")
        else "audio/wav"
        if payload.startswith(b"RIFF")
        else "audio/mpeg"
    )
    require(detected == mime, "AUDIO_INVALID", 422)
    length = duration_ms(payload)
    require(length == row["duration_ms"], "AUDIO_INVALID", 422)
    validate_captions(captions, row["version_id"], length)
    return captions


async def download(client, base, key, rev, file):
    url = f"{base}/files/{key}/{rev}/{file['file_id']}/tickets"
    for _ in range(2):
        permit = (await client.post(url)).raise_for_status().json()
        locator = urlsplit(permit["url"])
        require(
            permit["file_id"] == file["file_id"]
            and not locator.scheme
            and not locator.netloc
            and locator.path.startswith(base + "/delivery/"),
            "MANIFEST_INVALID",
            422,
        )
        if utc(permit["expires_at"]) <= now():
            continue
        async with client.stream("GET", permit["url"]) as response:
            if response.status_code == 410:
                continue
            response.raise_for_status()
            output = bytearray()
            async for block in response.aiter_bytes():
                require(len(output) + len(block) <= file["size_bytes"], "HASH_MISMATCH", 422)
                output.extend(block)
            return bytes(output)
    raise Problem(410, "TICKET_EXPIRED")


def journal(db, row, state, detail=None):
    db.run(
        """INSERT INTO install_journal(version_id,manifest_rev,manifest_hash,started_at,updated_at,state,detail)
         VALUES(:v,:m,:h,:t,:t,:state,:d)
         ON CONFLICT(version_id,manifest_rev) DO UPDATE SET updated_at=:t,state=:state,detail=:d""",
        v=row["version_id"],
        m=row["manifest_rev"],
        h=digest(row["manifest"]),
        t=now(),
        state=state,
        d=detail,
    )


def validate_current(db, row, cfg):
    current = get_version(db, row["version_id"])
    require(
        current
        and current["manifest"] == row["manifest"]
        and current["assignment_rev"] == row["assignment_rev"]
        and current["grants_json"] == row["grants_json"],
        "STALE_SNAPSHOT",
        409,
    )
    require(
        not permission(current, "install", json.loads(current["grants_json"])), "ACCESS_DENIED", 403
    )
    reason = freshness(binding(db, cfg), cfg)
    require(not reason, reason, 403)


def mark_failure(replicator, row, exc):
    code = exc.code if isinstance(exc, Problem) else "INSTALL_FAILED"
    if isinstance(exc, OSError) and exc.errno == 28:
        code = "NO_SPACE"
    with tx(replicator.engine) as db:
        journal(db, row, "waiting_retry", code)
        db.run(
            """UPDATE packages SET installation='waiting_retry',detail=:e
           WHERE version_id=:v AND manifest_rev=:m AND assignment_rev=:a AND mode!='removed'""",
            e=code,
            v=row["version_id"],
            m=row["manifest_rev"],
            a=row["assignment_rev"],
        )
    replicator.verified.pop(row["version_id"], None)


async def install(replicator, client, row, supplied=None):
    """The station's single writer lock covers cloud sync and manual/direct intake."""
    cfg = replicator.cfg
    key, rev = row["version_id"], row["manifest_rev"]
    dest = media_path(cfg, row)
    searchable = not check(json.loads(row["grants_json"]), required(row["kind"], "lyrics"))
    if supplied is None and dest.exists() and replicator.verified.get(key):
        try:
            if replicator.verified[key] == (dest, signature(dest), searchable):
                return
        except FileNotFoundError:
            pass
    manifest = json.loads(row["manifest"])
    validate_manifest(manifest, key, rev)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    files = manifest["files"]
    check_asset_sizes(manifest, cfg.audio_limit_mb)
    if supplied is not None:
        require(manifest["delivery_kind"] == "direct", "INVALID_SOURCE", 422)
        for f in files:
            payload = supplied[f["role"]]
            require(
                len(payload) == f["size_bytes"] and digest(payload) == f["sha256"],
                "HASH_MISMATCH",
                422,
            )
    if not all(valid_file(dest / f["role"], f) for f in files):
        require(
            manifest["delivery_kind"] == "cloud" or supplied is not None,
            "DIRECT_MEDIA_REQUIRED",
            409,
        )
        stage = dest.with_name(".staging-" + dest.name)
        require(not stage.is_symlink() and not dest.is_symlink(), "INSTALL_FAILED", 422)
        stage.mkdir(exist_ok=True, mode=0o700)
        missing = sum(f["size_bytes"] for f in files if not valid_file(stage / f["role"], f))
        require(shutil.disk_usage(dest.parent).free > missing + 1024**2, "NO_SPACE", 409)
        with tx(replicator.engine) as db:
            validate_current(db, row, cfg)
            journal(db, row, "fetching")
        for f in files:
            with tx(replicator.engine, read=True) as db:
                validate_current(db, row, cfg)
            path = stage / f["role"]
            if not valid_file(path, f):
                data = (
                    supplied[f["role"]]
                    if supplied is not None
                    else await download(client, replicator.base, key, rev, f)
                )
                require(
                    len(data) == f["size_bytes"] and digest(data) == f["sha256"],
                    "HASH_MISMATCH",
                    422,
                )
                write_atomic(path, data)
                require(valid_file(path, f), "HASH_MISMATCH", 422)
            with tx(replicator.engine) as db:
                db.run(
                    """INSERT OR REPLACE INTO install_files(version_id,manifest_rev,file_id,sha256,size_bytes,verified_at)
                     VALUES (:v,:r,:file_id,:sha256,:size_bytes,:at)""",
                    v=key,
                    r=rev,
                    at=now(),
                    **f,
                )
        with tx(replicator.engine) as db:
            journal(db, row, "verifying")
        captions = verify_package(stage, row)
        with tx(replicator.engine) as db:
            validate_current(db, row, cfg)
            journal(db, row, "staged")
            # A damaged directory is never taken away from an active or unresolved session.
            require(
                not db.value(
                    """SELECT 1 FROM channels WHERE version_id=:v AND manifest_rev=:m
                  AND state IN ('ready','playing','paused','unknown')""",
                    v=key,
                    m=rev,
                ),
                "PACKAGE_PINNED",
                409,
            )
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            if dest.exists():
                os.rename(dest, Path(tmp) / "damaged")
            os.rename(stage, dest)
            fd = os.open(dest.parent, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    else:
        # Handles a crash after the directory rename, before the SQLite commit.
        captions = verify_package(dest, row)
    lyrics = (
        normalize(" ".join(w["text"] for line in captions["lines"] for w in line["words"]))
        if searchable
        else None
    )
    with tx(replicator.engine) as db:
        validate_current(db, row, cfg)
        db.run(
            """INSERT OR IGNORE INTO installations(id,version_id,manifest_rev,verified_at,location)
                   VALUES(:i,:v,:m,:t,:loc)""",
            i=uid("IN-"),
            v=key,
            m=rev,
            t=now(),
            loc=dest.name,
        )
        db.run(
            """INSERT OR IGNORE INTO package_history(version_id,manifest_rev,manifest,duration_ms)
              VALUES (:version_id,:manifest_rev,:manifest,:duration_ms)""",
            **row,
        )
        db.run(
            """UPDATE packages SET installed_rev=:m,installation='verified',detail=NULL,lyrics=:l
                      WHERE version_id=:v""",
            v=key,
            m=rev,
            l=lyrics,
        )
        journal(db, row, "verified")
    replicator.verified[key] = (dest, signature(dest), searchable)


@router.post("/packages/{version}/{revision}/direct")
def direct(request: Request, version: ID, revision: ID, minus: UploadFile, captions: UploadFile):
    state = request.app.state
    sync = state.sync
    with local(request, engineer=True) as (db, _):
        row = get_version(db, version)
        require(
            row
            and row["manifest_rev"] == revision
            and json.loads(row["manifest"])["delivery_kind"] == "direct"
        )
        validate_current(db, row, state.cfg)
    data = {
        "minus": minus.file.read(state.cfg.audio_limit_mb * 1024 * 1024 + 1),
        "captions": captions.file.read(2_000_001),
    }
    require(sync.lock.acquire(timeout=10), "SYNC_BUSY", 409)
    try:
        try:
            asyncio.run(install(sync, None, row, data))
        except (Problem, OSError, ValueError, httpx.HTTPError) as exc:
            with tx(sync.engine, read=True) as db:
                installed = get_version(db, version)["installation"] == "verified"
            if not installed:
                mark_failure(sync, row, exc)
            if isinstance(exc, Problem):
                raise
            raise Problem(422, "INSTALL_FAILED") from exc
        return {"version_id": version, "manifest_rev": revision, "installation": "verified"}
    finally:
        sync.lock.release()
