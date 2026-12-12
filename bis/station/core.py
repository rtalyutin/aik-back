import json
from contextlib import contextmanager

from ..common import bearer, digest, encode, now, require, uid
from ..db import tx
from ..rights import permission


def binding(db, settings):
    row = db.one("""SELECT b.*,a.valid_until,a.lifecycle FROM binding b JOIN authority a
          ON a.singleton=b.singleton WHERE b.singleton=1""")
    require(
        row and row["station_id"] == settings.station_id and row["room_id"] == settings.room_id,
        "STATION_UNAVAILABLE",
        503,
    )
    return row


def freshness(link, settings):
    if link["lifecycle"] != "active":
        return "STATION_" + link["lifecycle"].upper()
    if link["last_error"] in ("HISTORY_BEHIND", "ACK_INVALID", "WRONG_STATION"):
        return link["last_error"]
    if not link["clock_ok"] or link["synced_at"] > now(5):
        return "CLOCK_UNKNOWN"
    if link["last_error"] == "ACCESS_DENIED":
        return "STATION_REVOKED"
    # Without a configured D-03 window only a fresh online snapshot is usable.
    age = settings.offline_window or (0 if link["last_error"] else settings.sync_seconds * 2 + 2)
    if (
        not link.get("valid_until")
        or link["valid_until"] <= now()
        or link["synced_at"] <= now(-age)
    ):
        return "SNAPSHOT_EXPIRED"
    return None


def host(db, request, engineer=False):
    link = binding(db, request.app.state.cfg)
    reason = freshness(link, request.app.state.cfg)
    require(not reason, reason, 403)
    principal = db.one(
        "SELECT * FROM local_sessions WHERE token_hash=:h AND expires_at>:at",
        h=digest(bearer(request)),
        at=now(),
    )
    require(principal, "SESSION_INVALID", 401)
    require(
        principal["role"] == "host" or (engineer and principal["role"] == "sound_engineer"),
        "ACCESS_DENIED",
        403,
    )
    return principal["actor"]


def guest(db, request):
    link = binding(db, request.app.state.cfg)
    require(not freshness(link, request.app.state.cfg), "SESSION_INVALID", 401)
    auth = db.one(
        """SELECT g.* FROM guests g JOIN shifts s ON g.shift_id=s.id AND g.qr_rev=s.qr_rev
        WHERE g.token_hash=:h AND g.context_id=:c AND g.expires_at>:at AND s.closed_at IS NULL""",
        h=digest(request.cookies.get("guest_session", "")),
        c=request.headers.get("x-guest-context", ""),
        at=now(),
    )
    require(auth, "SESSION_INVALID", 401)
    return auth


@contextmanager
def local(request, *, write=False, engineer=False):
    with tx(request.app.state.station, read=not write) as db:
        yield db, host(db, request, engineer)


def get_shift(db, shift_id, *, open_only=True):
    row = db.one("SELECT * FROM shifts WHERE id=:i", i=shift_id)
    require(row)
    require(not open_only or not row["closed_at"], "SHIFT_CLOSED", 409)
    return row


def current(db):
    return db.one("SELECT * FROM shifts WHERE closed_at IS NULL")


def bump(db, shift):
    db.run("UPDATE shifts SET queue_rev=queue_rev+1 WHERE id=:s", s=shift["id"])
    shift["queue_rev"] += 1
    return shift["queue_rev"]


def emit(db, shift, kind, entity, **payload):
    station = db.one("SELECT room_id,station_id FROM binding WHERE singleton=1")
    event_id = uid("EV-")
    seq = db.value("SELECT COALESCE(MAX(seq),0)+1 FROM outbox")
    event = dict(
        **station,
        event_id=event_id,
        seq=seq,
        shift_id=shift["id"],
        occurred_at=now(),
        type=kind,
        entity_id=entity,
        **payload,
    )
    db.insert("outbox", seq=seq, event_id=event_id, shift_id=shift["id"], payload=encode(event))


def get_version(db, version_id):
    return db.one("SELECT * FROM packages WHERE version_id=:v", v=version_id)


def pinned_version(db, channel):
    """Playback retains its immutable package while the next packaging revision arrives."""
    current = get_version(db, channel["version_id"])
    if not current or current["manifest_rev"] == channel["manifest_rev"]:
        return current
    pinned = db.one(
        "SELECT * FROM package_history WHERE version_id=:v AND manifest_rev=:m",
        v=channel["version_id"],
        m=channel["manifest_rev"],
    )
    if not pinned:
        return None
    return {
        **current,
        **pinned,
        "installation": "verified",
        "installed_rev": pinned["manifest_rev"],
    }


def media_path(cfg, version):
    return cfg.data / "installed" / digest(version["manifest"])


def denial(cfg, version, action="public", *, verify=False):
    if not version:
        return "NOT_ASSIGNED"
    if version["installation"] != "verified" or version["installed_rev"] != version["manifest_rev"]:
        return "NOT_INSTALLED"
    problem = permission(version, action, json.loads(version["grants_json"]))
    if problem:
        return problem
    path = media_path(cfg, version)
    for file in json.loads(version["manifest"])["files"]:
        asset = path / file["role"]
        try:
            if asset.stat().st_size != file["size_bytes"] or (
                verify and digest(asset.read_bytes()) != file["sha256"]
            ):
                return "NOT_INSTALLED"
        except OSError:
            return "NOT_INSTALLED"
    return None


def driver_ready(db, channel):
    row = db.one("SELECT * FROM driver WHERE seen_at>:at", at=now(-6))
    return bool(row and row[channel.lower()])


def card(version):
    return {k: version[k] for k in ("song_id", "version_id", "title", "artist", "version_label")}
