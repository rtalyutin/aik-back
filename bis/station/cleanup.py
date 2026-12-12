"""SA-13/D-05. Act only on cloud withdrawal records for the bound station."""

import os

from ..common import Problem, digest, now, require
from ..db import tx


def block(db, items):
    """Mark the withdrawal within the snapshot transaction, before touching the disk."""
    for item in items:
        version = item["version_id"]
        row = db.one("SELECT mode FROM packages WHERE version_id=:v", v=version)
        require(not row or row["mode"] == "removed", "STALE_SNAPSHOT", 409)
        db.run(
            "UPDATE packages SET installation='removed',detail='MEDIA_REMOVED',lyrics=NULL WHERE version_id=:v",
            v=version,
        )
        db.run(
            """INSERT OR IGNORE INTO media_receipts(version_id,case_id,state,updated_at)
                    VALUES (:v,:c,'pending',:t)""",
            v=version,
            c=item["id"],
            t=now(),
        )
    require(
        not db.value("""SELECT 1 FROM packages p JOIN media_receipts r ON r.version_id=p.version_id
                              WHERE p.mode!='removed'"""),
        "STALE_SNAPSHOT",
        409,
    )


def remove_files(folder):
    # Never follow paths from a supplier. Reject unexpected entries for an operator.
    require(not folder.is_symlink() and not folder.parent.is_symlink(), "UNSAFE_PATH", 409)
    if not folder.exists():
        return
    require(
        all(
            p.name in ("minus", "captions") and not p.is_symlink() and p.is_file()
            for p in folder.iterdir()
        ),
        "UNEXPECTED_FILES",
        409,
    )
    for name in ("minus", "captions"):
        (folder / name).unlink(missing_ok=True)
    folder.rmdir()
    fd = os.open(folder.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def cleanup(sync, items):
    for item in items:
        version = item["version_id"]
        sync.verified.pop(version, None)
        with tx(sync.engine, read=True) as db:
            pinned = db.value(
                """SELECT 1 FROM channels WHERE version_id=:v AND
                (state IN ('ready','playing','paused','unknown') OR pending_id IS NOT NULL)""",
                v=version,
            )
            hashes = {
                digest(p["manifest"])
                for p in db.rows(
                    """SELECT manifest FROM package_history WHERE version_id=:v
                    UNION SELECT manifest FROM packages WHERE version_id=:v""",
                    v=version,
                )
            }
            hashes.update(
                r["manifest_hash"]
                for r in db.rows(
                    "SELECT manifest_hash FROM install_journal WHERE version_id=:v", v=version
                )
            )
        detail = None
        if pinned:
            state, detail = "pending", "PACKAGE_PINNED"
        else:
            try:
                for key in hashes:
                    require(
                        len(key) == 64 and all(n in "0123456789abcdef" for n in key),
                        "UNSAFE_PATH",
                        409,
                    )
                    for name in (key, ".staging-" + key):
                        remove_files(sync.cfg.data / "installed" / name)
                state = "confirmed"
            except (OSError, Problem) as e:
                state, detail = "error", e.code if isinstance(e, Problem) else "STORAGE_ERROR"
        with tx(sync.engine) as db:
            db.run(
                """UPDATE media_receipts SET state=:s,detail=:d,updated_at=:t WHERE version_id=:v
                 AND (state!=:s OR COALESCE(detail,'')!=COALESCE(:d,''))""",
                s=state,
                d=detail,
                t=now(),
                v=version,
            )
