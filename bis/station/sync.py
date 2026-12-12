"""Pull-only station replication. Cloud snapshots never issue playback commands."""

import asyncio
import json
import logging
import threading
import time
from datetime import datetime
from math import ceil

import httpx
from fastapi import APIRouter, Request

from ..common import Input, Problem, bearer, digest, now, require, token, utc
from ..db import tx
from ..retention import apply_archives
from ..rights import check, permission, required
from .cleanup import block, cleanup
from .core import binding, denial, driver_ready, freshness, local
from .install import install, mark_failure

log = logging.getLogger(__name__)
router = APIRouter()


def apply_snapshot(db, cfg, snap):
    require(
        snap["station_id"] == cfg.station_id and snap["room_id"] == cfg.room_id,
        "WRONG_STATION",
        403,
    )
    previous = db.one("SELECT * FROM binding")
    local_last = db.value("SELECT COALESCE(MAX(seq),0) FROM outbox")
    require(
        snap["cloud_last_seq"] <= local_last
        and (not previous or previous["ack_seq"] <= snap["cloud_ack_seq"]),
        "HISTORY_BEHIND",
        409,
    )
    require(db.value("SELECT lifecycle FROM authority") == "active", "STATION_INACTIVE", 409)
    db.run("UPDATE authority SET valid_until=:t", t=utc(snap["valid_until"]))
    require(
        not previous
        or (
            previous["room_id"] == cfg.room_id
            and previous["station_id"] == cfg.station_id
            and previous["venue_id"] == snap["venue_id"]
        ),
        "WRONG_STATION",
        403,
    )
    clock_ok = int(now(-30) <= utc(snap["server_time"]) <= now(30))
    if previous:
        db.run(
            "UPDATE binding SET room_name=:name,synced_at=:t,clock_ok=:ok,last_error=NULL",
            name=snap["room_name"],
            t=now(),
            ok=clock_ok,
        )
    else:
        db.insert(
            "binding",
            singleton=1,
            station_id=cfg.station_id,
            room_id=cfg.room_id,
            room_name=snap["room_name"],
            venue_id=snap["venue_id"],
            synced_at=now(),
            clock_ok=clock_ok,
            secret=token(),
        )
    apply_archives(
        db, snap.get("archives", []), snap["cloud_ack_seq"], previous["ack_seq"] if previous else 0
    )
    db.run("DELETE FROM local_sessions")
    revoked = {r["token_hash"] for r in db.rows("SELECT token_hash FROM local_revocations")}
    for session in snap["sessions"]:
        if session["token_hash"] in revoked:
            continue
        db.insert(
            "local_sessions",
            token_hash=session["token_hash"],
            actor=session["actor"],
            role=session["role"],
            expires_at=session["expires_at"],
        )
    missing = {x["version_id"] for x in db.rows("SELECT version_id FROM packages")}
    for row in snap["packages"]:
        key = row["version_id"]
        missing.discard(key)
        existing = db.one("SELECT * FROM packages WHERE version_id=:v", v=key)
        if existing:
            require(row["assignment_rev"] >= existing["assignment_rev"], "STALE_SNAPSHOT", 409)
            require(
                row["manifest_rev"] != existing["manifest_rev"]
                or row["manifest"] == existing["manifest"],
                "MANIFEST_CHANGED",
                409,
            )
        db.run(
            """INSERT INTO packages(version_id,song_id,title,artist,version_label,kind,manifest_rev,manifest,
            duration_ms,mode,assignment_rev,review,grants_json,installation,venue_pos,playlist)
            VALUES(:version_id,:song_id,:title,:artist,:version_label,:kind,:manifest_rev,:manifest,
            :duration_ms,:mode,:assignment_rev,:review,:grants_json,'requested',:venue_pos,:playlist)
            ON CONFLICT(version_id) DO UPDATE SET mode=:mode,assignment_rev=:assignment_rev,review=:review,
            grants_json=:grants_json,venue_pos=:venue_pos,playlist=:playlist,manifest=:manifest,manifest_rev=:manifest_rev,
            duration_ms=:duration_ms,installation=CASE WHEN installed_rev=:manifest_rev THEN installation ELSE 'requested' END""",
            **row,
        )
        if row["mode"] == "removed" or check(
            json.loads(row["grants_json"]), required(row["kind"], "lyrics")
        ):
            db.run("UPDATE packages SET lyrics=NULL WHERE version_id=:v", v=key)
    for key in missing:
        db.run("UPDATE packages SET mode='removed',lyrics=NULL WHERE version_id=:v", v=key)

    block(db, snap.get("withdrawals", []))


class Replicator:
    def __init__(self, app):
        self.app = app
        self.cfg = app.state.cfg
        self.engine = app.state.station
        self.lock = threading.Lock()
        self.last = 0
        self.last_pull = 0
        self.snapshot_hash = None
        self.pulling = threading.Lock()
        self.verified = {}
        self.base = "/cloud/v1/stations/" + self.cfg.station_id

    def sync(self, force=False):
        if not self.lock.acquire(blocking=force, timeout=10 if force else -1):
            return False
        try:
            if not force and time.monotonic() - self.last < self.cfg.sync_seconds:
                return False
            self.last = time.monotonic()
            asyncio.run(self.cycle())
            return True
        except Exception as e:
            self.record_error(e)
            return False
        finally:
            self.lock.release()

    def record_error(self, e):
        reason = "CLOUD_UNAVAILABLE"
        if isinstance(e, Problem):
            reason = e.code
        if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (401, 403):
            reason = "ACCESS_DENIED"
        log.warning("station sync: %s (%s)", reason, type(e).__name__)
        with tx(self.engine) as db:
            db.run(
                """UPDATE binding SET last_error=CASE WHEN last_error IN ('HISTORY_BEHIND','ACCESS_DENIED','ACK_INVALID','WRONG_STATION')
            THEN last_error ELSE :e END""",
                e=reason,
            )

    def refresh_if_busy(self):
        """Long installs must not starve leases, revocations and delivery of shift events."""
        if not self.lock.locked() or time.monotonic() - self.last_pull < self.cfg.sync_seconds:
            return False
        if not self.pulling.acquire(blocking=False):
            return False
        try:
            asyncio.run(self.authority_cycle())
            return True
        except Exception as exc:
            self.record_error(exc)
            return False
        finally:
            self.pulling.release()

    async def authority_cycle(self):
        async with self.client() as client:
            await self.pull(client)

    def client(self):
        cfg = self.cfg
        transport = None
        if not cfg.upstream:
            require(cfg.mode == "combined", "UPSTREAM_REQUIRED", 503)
            transport = httpx.ASGITransport(app=self.app)
        return httpx.AsyncClient(
            base_url=cfg.upstream or "http://in-process",
            transport=transport,
            trust_env=bool(cfg.upstream and cfg.upstream.startswith("https://")),
            headers={"Authorization": "Bearer " + cfg.station_secret},
            timeout=30,
        )

    async def pull(self, client):
        cfg = self.cfg
        with tx(self.engine, read=True) as db:
            if db.value("SELECT lifecycle FROM authority") != "active":
                return
            new_station = not db.value("SELECT 1 FROM binding")
            revoked = [
                r["token_hash"]
                for r in db.rows(
                    "SELECT token_hash FROM local_revocations WHERE sent_at IS NULL LIMIT 200"
                )
            ]
        if revoked:
            (
                await client.post(self.base + "/staff-logouts", json={"token_hashes": revoked})
            ).raise_for_status()
            with tx(self.engine) as db:
                for key in revoked:
                    db.run(
                        "UPDATE local_revocations SET sent_at=:t WHERE token_hash=:h",
                        t=now(),
                        h=key,
                    )
        before = time.monotonic()
        response = await client.get(self.base + "/snapshot")
        if response.status_code == 403 and new_station and not cfg.demo:
            # A manager has to authorize this exact station, key hash and room.
            # A restored or previously bound database is never enrolled as a new one.
            (
                await client.post(self.base + "/enroll", json={"room_id": cfg.room_id})
            ).raise_for_status()
            before = time.monotonic()
            response = await client.get(self.base + "/snapshot")
        snap = response.raise_for_status().json()
        measured = now()
        measured_monotonic = time.monotonic()
        half_ms = (time.monotonic() - before) * 500
        offset_ms = (
            datetime.fromisoformat(snap["server_time"]) - datetime.fromisoformat(measured)
        ).total_seconds() * 1000 + half_ms
        with tx(self.engine) as db:
            apply_snapshot(db, cfg, snap)
            db.run(
                """INSERT OR REPLACE INTO clock_sample(singleton,offset_ms,bound_ms,sampled_at)
                VALUES (1,:o,:b,:at)""",
                o=round(offset_ms),
                b=ceil(half_ms) + 1,
                at=measured,
            )
        self.last_pull = measured_monotonic
        self.snapshot_hash = snap["snapshot_hash"]
        await self.flush(client)
        return snap

    async def cycle(self):
        cfg = self.cfg
        async with self.client() as client:
            with self.pulling:
                snap = await self.pull(client)
            if not snap:
                return
            cleanup(self, snap.get("withdrawals", []))
            active = {p["version_id"] for p in snap["packages"]}
            for key in set(self.verified) - active:
                self.verified.pop(key)
            for row in snap["packages"]:
                if self.snapshot_hash != snap["snapshot_hash"]:
                    return
                if permission(row, "install", json.loads(row["grants_json"])):
                    self.verified.pop(row["version_id"], None)
                    continue
                try:
                    await install(self, client, row)
                except (Problem, OSError, ValueError, httpx.HTTPError) as e:
                    mark_failure(self, row, e)
            if self.snapshot_hash != snap["snapshot_hash"]:
                return
            with tx(self.engine, read=True) as db:
                link = binding(db, cfg)
                rows = db.rows("""SELECT p.*,i.verified_at,r.observed_at AS first_ready_at,r.probe_id,r.bound_ms,r.offset_ms,r.discontinuous FROM packages p LEFT JOIN installations i
                    ON p.version_id=i.version_id AND p.manifest_rev=i.manifest_rev LEFT JOIN console_readiness r
                    ON r.version_id=p.version_id AND r.manifest_rev=p.manifest_rev""")
                media_receipts = db.rows("SELECT case_id,state,detail FROM media_receipts")
                keys = {item["version_id"] for item in snap["packages"]}
                items = [
                    dict(
                        version_id=v["version_id"],
                        manifest_rev=v["manifest_rev"],
                        assignment_rev=v["assignment_rev"],
                        installed_at=v["verified_at"] if v["installation"] == "verified" else None,
                        available=not denial(cfg, v),
                        first_ready_at=v["first_ready_at"],
                        sample=(
                            {
                                "probe_id": v["probe_id"],
                                "bound_ms": v["bound_ms"],
                                "offset_ms": v["offset_ms"],
                                "discontinuous": bool(v["discontinuous"]),
                            }
                            if v["first_ready_at"]
                            else None
                        ),
                    )
                    for v in rows
                    if v["version_id"] in keys
                ]
                receipts = [
                    r["archive_id"] for r in db.rows("SELECT archive_id FROM archive_receipts")
                ]
                count = db.value("SELECT COUNT(*) FROM outbox WHERE seq>:n", n=link["ack_seq"])
            ack = await client.put(
                self.base + "/observations",
                json=dict(
                    snapshot_hash=snap["snapshot_hash"],
                    items=items,
                    pending_events=count,
                    archive_ids=receipts,
                    media_receipts=media_receipts,
                    clock_ok=bool(link["clock_ok"]),
                ),
            )
            if ack.status_code == 409 and ack.json().get("code") == "STALE_SNAPSHOT":
                return
            ack.raise_for_status()

    async def flush(self, client):
        cfg = self.cfg
        with tx(self.engine, read=True) as db:
            link = binding(db, cfg)
            batch = [
                json.loads(r["payload"])
                for r in db.rows(
                    "SELECT payload FROM outbox WHERE seq>:n ORDER BY seq LIMIT 200",
                    n=link["ack_seq"],
                )
            ]
            plays = db.rows(
                "SELECT * FROM private_plays WHERE sent=0 ORDER BY started_at LIMIT 100"
            )
        if batch or link["conflict_id"]:
            if link["conflict_id"]:
                response = await client.get(self.base + "/event-cursor")
            else:
                response = await client.post(
                    "/cloud/v1/station-events/batches",
                    json={"schema_version": "1.0", "station_id": cfg.station_id, "events": batch},
                )
            if response.status_code != 409:
                response.raise_for_status()
            ack = response.json()
            require("ack_seq" in ack, "ACK_INVALID", 409)
            with tx(self.engine) as db:
                require(
                    ack["station_id"] == cfg.station_id
                    and link["ack_seq"]
                    <= ack["ack_seq"]
                    <= db.value("SELECT COALESCE(MAX(seq),0) FROM outbox"),
                    "ACK_INVALID",
                    409,
                )
                db.run(
                    "UPDATE binding SET ack_seq=:n,conflict_id=:c",
                    n=ack["ack_seq"],
                    c=ack["conflict"]["conflict_id"]
                    if ack.get("conflict", {}).get("state") == "open"
                    else None,
                )
        for play in plays:
            key = play.pop("preview_session_id")
            play.pop("sent")
            r = await client.put(
                self.base + "/preview-starts/" + key, json={"room_id": cfg.room_id, **play}
            )
            r.raise_for_status()
            with tx(self.engine) as db:
                db.run("UPDATE private_plays SET sent=1 WHERE preview_session_id=:i", i=key)


@router.post("/auth/logout", status_code=204)
def logout_local(request: Request):
    require(bearer(request), "SESSION_INVALID", 401)
    hashed = digest(bearer(request))
    with tx(request.app.state.station) as db:
        db.run(
            """INSERT OR IGNORE INTO local_revocations(token_hash,logged_out_at)
                   SELECT token_hash,:t FROM local_sessions WHERE token_hash=:h""",
            t=now(),
            h=hashed,
        )
        db.run("DELETE FROM local_sessions WHERE token_hash=:h", h=hashed)


@router.post("/connect")
def connect(request: Request):
    state = request.app.state
    require(bearer(request), "SESSION_INVALID", 401)
    # The background pull is independent of every console tab. A valid local session
    # can reconnect during an outage without waiting for the cloud timeout.
    try:
        return status(request)
    except Problem as ex:
        if ex.code not in (
            "SESSION_INVALID",
            "STATION_UNAVAILABLE",
            "SNAPSHOT_EXPIRED",
            "CLOCK_UNKNOWN",
        ):
            raise
    state.sync.sync(force=True)
    return status(request)


@router.post("/sync")
def sync_now(request: Request):
    with local(request, engineer=True):
        pass
    request.app.state.sync.sync(force=True)
    return status(request)


@router.get("/status")
def status(request: Request):
    cfg = request.app.state.cfg
    with local(request, engineer=True) as (db, actor):
        info = binding(db, cfg)
        info.pop("secret")
        count = db.value("SELECT COUNT(*) FROM outbox WHERE seq>:n", n=info["ack_seq"])
        return dict(
            **info,
            pending_events=count,
            actor=actor,
            offline_seconds=cfg.offline_window,
            hall_ready=driver_ready(db, "HALL"),
            preview_ready=driver_ready(db, "PREVIEW"),
            checks=db.one("SELECT * FROM checks"),
            offline=bool(info["last_error"]),
            freshness=freshness(info, cfg),
            packages=db.rows("""SELECT version_id,title,artist,version_label,duration_ms,
                    manifest_rev,installation,mode,detail,kind,json_extract(manifest,'$.delivery_kind') as delivery_kind FROM packages WHERE mode!='removed' ORDER BY title"""),
        )


class Checks(Input):
    hall: bool
    preview: bool
    screen: bool


@router.put("/checks")
def checks(request: Request, body: Checks):
    with local(request, write=True, engineer=True) as (db, actor):
        db.run(
            """INSERT OR REPLACE INTO checks(singleton,actor,checked_at,hall,preview,screen)
                  VALUES(1,:a,:t,:h,:p,:s)""",
            a=actor,
            t=now(),
            h=int(body.hall),
            p=int(body.preview),
            s=int(body.screen),
        )
        return db.one("SELECT * FROM checks")
