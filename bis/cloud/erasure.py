"""D-05. End of use, physical cleanup and third-party receipts are separate facts."""

import json

from ..common import encode, now, require, uid, utc
from ..db import tx


def removed(db, version):
    return bool(
        db.value("SELECT id FROM media_cases WHERE subject='version' AND object_id=:v", v=version)
    )


def status(db, case):
    record = db.one("SELECT * FROM media_cases WHERE id=:c", c=case)
    require(record)
    targets = db.rows(
        "SELECT destination,state,updated_at,evidence,operator FROM media_copies WHERE case_id=:c ORDER BY destination",
        c=case,
    )
    all_done = bool(targets) and all(t["state"] == "confirmed" for t in targets)
    return dict(
        **record,
        copies=targets,
        state="confirmed"
        if all_done
        else "error"
        if any(t["state"] == "error" for t in targets)
        else "pending",
    )


def record(db, case, target, state, actor, evidence):
    require(
        actor and actor.strip() and evidence and evidence.strip() and len(evidence) <= 200,
        "EVIDENCE_REQUIRED",
        422,
    )
    row = db.one("SELECT * FROM media_copies WHERE case_id=:c AND destination=:d", c=case, d=target)
    require(row)
    if row["state"] == "confirmed" or (row["state"] == state and row["evidence"] == evidence):
        return
    at = now()
    db.run(
        """UPDATE media_copies SET state=:s,operator=:o,evidence=:e,updated_at=:t WHERE case_id=:c AND destination=:d""",
        s=state,
        o=actor,
        e=evidence,
        t=at,
        c=case,
        d=target,
    )
    db.insert(
        "media_copy_history",
        id=uid(),
        case_id=case,
        destination=target,
        state=state,
        updated_at=at,
        operator=actor,
        evidence=evidence,
    )


def attest(engine, case, target, state, actor, evidence):
    require(state in ("error", "confirmed"), "INVALID_STATE", 422)
    with tx(engine) as db:
        db.lock("media-case:" + case)
        original = status(db, case)
        require(
            target in {"backups", "lalal", "assembly", "s3-history"}
            or (
                target.startswith("station:")
                and db.value("SELECT id FROM stations WHERE id=:s AND active=0", s=target[8:])
            ),
            "MACHINE_RECEIPT_REQUIRED",
            409,
        )
        if target == "backups" and state == "confirmed":
            require(
                all(
                    t["state"] == "confirmed"
                    for t in original["copies"]
                    if t["destination"] == "cloud" or t["destination"].startswith("station:")
                ),
                "CLEANUP_PENDING",
                409,
            )
        record(db, case, target, state, actor, evidence)
        return status(db, case)


def job_keys(job):
    cp = json.loads(job["checkpoint"])
    keys = {job["input_hash"]}
    for name in ("vocal", "transcript"):
        if cp.get(name):
            keys.add(cp[name])
    # After publication the final minus and captions belong only to the version.
    if not job["result_version_id"]:
        if cp.get("minus"):
            keys.add(cp["minus"])
        keys.update(f["sha256"] for f in cp.get("manifest", {}).get("files", []))
    return keys


def version_keys(row):
    manifest = json.loads(row["manifest"])
    if manifest["delivery_kind"] == "direct":
        return set()
    return {f["sha256"] for f in manifest["files"]}


def identify(db, subject, key):
    if subject == "job":
        row = db.one("SELECT * FROM jobs WHERE id=:i", i=key)
        require(row)
        require(row["state"] in ("failed", "succeeded"), "JOB_NOT_TERMINAL", 409)
        targets = {"cloud", "backups"}
        cp = json.loads(row["checkpoint"])
        if not cp.get("fixture") and row["stage"] != "intake":
            targets.add("lalal")
            if row["stage"] in ("asr_submit", "asr_poll", "build", "publish") or cp.get(
                "transcript_id"
            ):
                targets.add("assembly")
        return row, targets, job_keys(row)
    require(subject == "version", "INVALID_ARGUMENT", 422)
    row = db.one(
        """SELECT v.*,a.mode FROM versions v JOIN assignments a ON a.version_id=v.id AND a.room_id=v.room_id
                    WHERE v.id=:i""",
        i=key,
    )
    require(row)
    require(row["mode"] == "removed", "ASSIGNMENT_ACTIVE", 409)
    targets = {"backups"}
    keys = version_keys(row)
    if keys:
        targets.add("cloud")
    stations = db.rows(
        """SELECT id FROM stations s WHERE room_id=:r AND (active=1 OR EXISTS(
           SELECT 1 FROM observations o WHERE o.station_id=s.id AND o.version_id=:v))""",
        r=row["room_id"],
        v=key,
    )
    targets.update("station:" + s["id"] for s in stations)
    return row, targets, keys


def shared_keys(db, ignore_subject=None, ignore_id=None, *, include_staged=True):
    retained = set()
    if include_staged:
        retained.update(
            r["input_hash"] for r in db.rows("SELECT DISTINCT input_hash FROM staged_inputs")
        )
    for (
        row
    ) in db.rows("""SELECT id,input_hash,result_version_id,checkpoint FROM jobs j WHERE NOT EXISTS(
        SELECT 1 FROM media_cases c WHERE c.subject='job' AND c.object_id=j.id)"""):
        if ignore_subject != "job" or row["id"] != ignore_id:
            retained.update(job_keys(row))
    for row in db.rows("""SELECT id,manifest FROM versions v WHERE NOT EXISTS(
        SELECT 1 FROM media_cases c WHERE c.subject='version' AND c.object_id=v.id)"""):
        if ignore_subject != "version" or row["id"] != ignore_id:
            retained.update(version_keys(row))
    return retained


def erase(engine, objects, subject, key, *, apply=False, operator="", evidence="", due_at=None):
    """First commit the decision and stop distribution. Storage cleanup is restartable."""
    with tx(engine, read=not apply) as db:
        row, targets, keys = identify(db, subject, key)
        if "cloud" in targets and objects.bucket:
            targets.add("s3-history")
        if apply:
            db.lock("venue:" + db.value("SELECT venue_id FROM rooms WHERE id=:i", i=row["room_id"]))
            row, targets_now, keys = identify(db, subject, key)
            targets.update(targets_now)
        case = db.value(
            "SELECT id FROM media_cases WHERE subject=:s AND object_id=:i", s=subject, i=key
        )
        if not apply:
            if case:
                return status(db, case)
            return dict(
                state="dry_run",
                room_id=row["room_id"],
                subject=subject,
                object_id=key,
                targets=sorted(targets),
                object_count=len(keys),
                shared_count=len(keys & shared_keys(db, subject, key)),
            )
        require(
            operator.strip() and evidence.strip() and len(evidence) <= 200 and due_at,
            "EVIDENCE_REQUIRED",
            422,
        )
        if not case:
            case = uid("ER-")
            db.insert(
                "media_cases",
                id=case,
                subject=subject,
                room_id=row["room_id"],
                object_id=key,
                operator=operator,
                evidence=evidence,
                due_at=utc(due_at),
                created_at=now(),
            )
            for target in targets:
                db.insert(
                    "media_copies",
                    case_id=case,
                    destination=target,
                    state="pending",
                    updated_at=now(),
                )
            if subject == "job":
                cp = json.loads(row["checkpoint"])
                cp.pop("upload_url", None)
                db.run("UPDATE jobs SET checkpoint=:p WHERE id=:i", p=encode(cp), i=key)
        if not keys:
            return status(db, case)
    # Keep all writers outside the check/delete window, including a new intake
    # of identical bytes. The worker keeps its slot until the terminal commit.
    with tx(engine) as db:
        db.lock("global-job-slot")
        db.lock("media-case:" + case)
        current = status(db, case)
        if any(
            t["destination"] == "cloud" and t["state"] == "confirmed" for t in current["copies"]
        ):
            return current
        if db.value("SELECT 1 FROM jobs WHERE state NOT IN ('succeeded','failed')"):
            record(db, case, "cloud", "pending", operator, "ACTIVE_WORKER")
            return status(db, case)
        shared = shared_keys(db)
        try:
            for item in sorted(keys - shared):
                objects.delete(item)
        except Exception as error:
            record(db, case, "cloud", "error", operator, "STORAGE_" + type(error).__name__[:80])
        else:
            if keys & shared:
                record(db, case, "cloud", "shared", operator, "REFERENCE_RETAINED")
            else:
                record(db, case, "cloud", "confirmed", operator, "OBJECTS_ABSENT")
        return status(db, case)
