"""SA-23. Local operations tooling. No public endpoint can issue a release proof or restore data."""

import hmac
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from .common import encode, now, require, token, uid, utc
from .db import database, tx
from .media import write_atomic


def release_proof(secret, station, room, challenge):
    return hmac.digest(
        secret.encode(), encode(["bis-release-v1", station, room, challenge]).encode(), "sha256"
    ).hex()


def maintain(cfg, target, evidence, expected_seq=None):
    """Stop new commands before maintenance. Retirement is permanent for this identity."""
    require(bool(evidence.strip()), "EVIDENCE_REQUIRED", 422)
    engine = database(cfg, "station")
    try:
        with tx(engine) as db:
            link = db.one("SELECT * FROM binding")
            require(
                link and link["station_id"] == cfg.station_id and link["room_id"] == cfg.room_id,
                "WRONG_STATION",
                409,
            )
            old = db.value("SELECT lifecycle FROM authority")
            last = db.value("SELECT COALESCE(MAX(seq),0) FROM outbox")
            if target == "active":
                require(old in ("maintenance", "quarantine"), "INVALID_STATE", 409)
                require(expected_seq == last and last >= link["ack_seq"], "HISTORY_BEHIND", 409)
            else:
                require(
                    target in ("maintenance", "retired") and old in ("active", "maintenance"),
                    "INVALID_STATE",
                    409,
                )
                require(
                    not db.value(
                        "SELECT 1 FROM channels WHERE state IN ('playing','paused','ready','unknown') OR pending_id IS NOT NULL"
                    ),
                    "ACTIVE_PERFORMANCE",
                    409,
                )
                require(not db.value("SELECT enabled FROM background"), "BACKGROUND_ACTIVE", 409)
                if target == "retired":
                    require(
                        not db.value("SELECT 1 FROM shifts WHERE closed_at IS NULL"),
                        "SHIFT_OPEN",
                        409,
                    )
                    require(
                        last == link["ack_seq"] and not link["conflict_id"], "PENDING_EVENTS", 409
                    )
                    require(cfg.station_secret, "STATION_KEY_REQUIRED", 422)
                    challenge = db.value("SELECT valid_until FROM authority")
                    require(challenge, "STATION_UNAVAILABLE", 409)
            db.run(
                "UPDATE authority SET lifecycle=:state,reason=:why,changed_at=:at,valid_until=CASE WHEN :state='active' THEN NULL ELSE valid_until END",
                state=target,
                why=evidence,
                at=now(),
            )
            db.run("DELETE FROM local_sessions")
            db.run("DELETE FROM guests")
            db.run("DELETE FROM checks")
            db.run("DELETE FROM probes")
            db.run("DELETE FROM driver")
            db.run(
                "UPDATE shifts SET qr_rev=qr_rev+1,qr_token=:qr WHERE closed_at IS NULL", qr=token()
            )
            db.insert(
                "diagnostics",
                id=uid(),
                at_utc=now(),
                kind=target,
                detail=encode({"previous": old, "seq": last, "reason": evidence}),
            )
            result = dict(station_id=cfg.station_id, state=target, last_seq=last)
            if target == "retired":
                result["release_code"] = release_proof(
                    cfg.station_secret, cfg.station_id, cfg.room_id, challenge
                )
            return result
    finally:
        engine.dispose()


def readonly(path):
    require(path.is_file() and not path.is_symlink(), "BACKUP_NOT_FOUND", 404)
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def checksum(path):
    import hashlib

    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def inventory(conn):
    conn.row_factory = sqlite3.Row
    require(conn.execute("PRAGMA integrity_check").fetchall()[0][0] == "ok", "BACKUP_INVALID", 422)
    require(not conn.execute("PRAGMA foreign_key_check").fetchall(), "BACKUP_INVALID", 422)
    info = conn.execute(
        "SELECT station_id,room_id,venue_id,ack_seq,conflict_id FROM binding"
    ).fetchone()
    require(info, "STATION_UNAVAILABLE", 409)
    count, last = conn.execute("SELECT COUNT(*),COALESCE(MAX(seq),0) FROM outbox").fetchone()
    require(count == last and info["ack_seq"] <= last, "HISTORY_BEHIND", 409)
    packages = conn.execute(
        "SELECT version_id,manifest_rev,installed_rev,installation FROM packages ORDER BY version_id"
    )
    return dict(
        **dict(info),
        last_seq=last,
        packages=[dict(item) for item in packages],
        schema=conn.execute("SELECT version_num FROM alembic_station").fetchone()[0],
    )


def backup(cfg, destination: Path, expires):
    """Online SQLite Backup API accounts for the live WAL. Keep operational data only."""
    destination = destination.absolute()
    until = utc(expires)
    require(until > now(), "INVALID_DATE", 422)
    require(not destination.exists(), "DESTINATION_EXISTS", 409)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as tmp:
        folder = Path(tmp) / "copy"
        folder.mkdir(mode=0o700)
        target = folder / "station.sqlite3"
        with (
            closing(readonly(cfg.data / "station.sqlite3")) as source,
            closing(sqlite3.connect(target)) as dst,
        ):
            source.backup(dst, pages=128)
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.execute("PRAGMA secure_delete=ON")
            # No reusable credentials or licensed lyric index in an operational backup.
            with dst:
                for table in ("guests", "local_sessions", "probes", "driver", "checks"):
                    dst.execute("DELETE FROM " + table)
                dst.execute("UPDATE authority SET lifecycle='quarantine',valid_until=NULL")
                dst.execute("UPDATE binding SET secret=?,clock_ok=0", (token(),))
                dst.execute("UPDATE packages SET lyrics=NULL")
                dst.execute("UPDATE background SET enabled=0,source_id=NULL,revision=revision+1")
                for row in dst.execute("SELECT id FROM shifts").fetchall():
                    dst.execute(
                        "UPDATE shifts SET qr_token=?,qr_rev=qr_rev+1 WHERE id=?", (token(), row[0])
                    )
            dst.execute("VACUUM")
            meta = inventory(dst)
        require(
            meta["station_id"] == cfg.station_id and meta["room_id"] == cfg.room_id,
            "WRONG_STATION",
            409,
        )
        os.chmod(target, 0o600)
        meta.update(
            captured_at=now(), expires_at=until, sha256=checksum(target), media_included=False
        )
        write_atomic(folder / "inventory.json", encode(meta).encode())
        verify_backup(folder)
        folder.rename(destination)
    return meta


def verify_backup(folder):
    source = folder / "station.sqlite3"
    meta = json.loads((folder / "inventory.json").read_bytes())
    require(utc(meta["expires_at"]) > now(), "BACKUP_EXPIRED", 409)
    require(checksum(source) == meta["sha256"], "HASH_MISMATCH", 422)
    with closing(readonly(source)) as db:
        fields = inventory(db)
        require(all(meta[k] == v for k, v in fields.items()), "BACKUP_INVALID", 422)
        require(
            db.execute("SELECT lifecycle FROM authority").fetchone()[0] == "quarantine",
            "BACKUP_INVALID",
            422,
        )
    return meta


def restore(cfg, folder: Path, destination: Path):
    """Restore only to a new directory, without enabling offline grants, QR or playback."""
    meta = verify_backup(folder)
    require(
        meta["station_id"] == cfg.station_id and meta["room_id"] == cfg.room_id,
        "WRONG_STATION",
        409,
    )
    require(not destination.exists(), "DESTINATION_EXISTS", 409)
    destination.mkdir(parents=True, mode=0o700)
    target = destination / "station.sqlite3"
    with (
        closing(readonly(folder / "station.sqlite3")) as source,
        closing(sqlite3.connect(target)) as dst,
    ):
        source.backup(dst)
        require(inventory(dst)["last_seq"] == meta["last_seq"], "BACKUP_INVALID", 422)
    os.chmod(target, 0o600)
    return dict(station_id=meta["station_id"], last_seq=meta["last_seq"], state="quarantine")
