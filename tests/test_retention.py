import json

import pytest
from conftest import STATION, C, L, populate, venue

from bis.common import Problem, now, uid
from bis.db import tx
from bis.operations import backup, maintain, restore
from bis.retention import archive_shift, confirm_backups
from bis.station.sync import apply_snapshot

SHIFT = "SH-DEMO"
REPORT = C + "/reports/shifts/" + SHIFT


def close(bar):
    bar.poll()
    bar.command("CALL")
    bar.command("START")
    bar.event("STARTED", bar.poll()[0])
    bar.event("ENDED", position_ms=bar.state()["duration_ms"])
    booking = bar.post(
        L + "/guest/requests",
        dict(submit_key="fresh", table_ref="terrace-Z", version_id="DEMO-3"),
        auth=bar.guest(),
    )
    bar.post(
        L + "/catalog/missing-requests",
        dict(wanted_artist="Sample request", outcome="requested", command_id=uid()),
    )
    for r in ("RQ-14", "RQ-15", booking["request_id"]):
        bar.command("CANCEL", r)
    bar.command("CLOSE_SHIFT", None, keep_skipped_ids=[])
    with tx(bar.station, read=True) as db:
        return [
            json.loads(row["payload"]) for row in db.rows("SELECT payload FROM outbox ORDER BY seq")
        ]


def apply(bar):
    return archive_shift(
        bar.cloud,
        SHIFT,
        now(),
        apply=True,
        operator="DPO",
        evidence="Deletion case 1",
        backups_due_at=now(86400),
    )


def scenario(bar, tmp_path):
    with pytest.raises(Problem, match="SHIFT_NOT_DUE"):
        apply(bar)
    events = close(bar)
    folder = tmp_path / "prior"
    backup(bar.cfg, folder, now(4000))
    with pytest.raises(Problem, match="SHIFT_NOT_DUE"):
        apply(bar)
    bar.sync()
    with pytest.raises(Problem, match="SHIFT_NOT_DUE"):
        archive_shift(bar.cloud, SHIFT, now(-4000))
    plan = archive_shift(bar.cloud, SHIFT, now())
    assert (
        plan["state"] == "dry_run" and plan["performance_count"] == 1 and plan["request_count"] == 4
    )
    with pytest.raises(Problem, match="EVIDENCE_REQUIRED"):
        archive_shift(bar.cloud, SHIFT, now(), apply=True)
    before = bar.get(REPORT, auth=bar.manager)
    assert "terrace-Z" in str(before) and "Sample request" in str(before)
    receipt = apply(bar)
    assert receipt == apply(bar)
    assert not receipt["station_applied_at"] and not receipt["backups_confirmed_at"]
    with pytest.raises(Problem, match="STATION_ARCHIVE_PENDING"):
        confirm_backups(bar.cloud, receipt["id"], "DPO", "rotation")
    batch = dict(schema_version="1.0", station_id="ST1", events=events)
    assert bar.post(C + "/station-events/batches", batch, auth=STATION)["ack_seq"] == len(events)
    edit = next(item for item in events if item.get("table_ref") == "terrace-Z")
    edit["table_ref"] = "changed"
    bar.post(
        C + "/station-events/batches",
        batch,
        auth=STATION,
        status=409,
        code="ARCHIVED_EVENT_CONFLICT",
    )
    bar.sync()
    assert apply(bar)["station_applied_at"]
    after = bar.get(REPORT, auth=bar.manager)
    assert after["totals"] == before["totals"] and after["performances"] == before["performances"]
    assert {r["request_id"] for r in after["requests"]} == {
        r["request_id"] for r in before["requests"]
    }
    assert "Sample request" not in str(after) and all(not r["table_ref"] for r in after["requests"])
    with tx(bar.cloud, read=True) as db:
        for table in ("inbox", "archived_events"):
            records = str(db.rows(f"SELECT * FROM {table}"))
            assert "terrace-Z" not in records and "Sample request" not in records
    with tx(bar.station, read=True) as db:
        for table in ("guests", "demands", "requests", "performances", "launches"):
            assert db.value(f"SELECT COUNT(*) FROM {table}") == 0
        assert db.value("SELECT COUNT(*) FROM outbox") == len(events)
        assert not db.value("SELECT 1 FROM receipts WHERE scope LIKE 'submit:%'")
        assert "terrace-Z" not in str(db.rows("SELECT * FROM outbox"))
    # Before the backup’s local ACK, replay must be exact and user access must be locked.
    destination = tmp_path / "restored"
    restore(bar.cfg, folder, destination)
    cfg = bar.cfg.model_copy(update={"data": destination})
    maintain(cfg, "active", "offline", len(events))
    from bis.db import database

    engine = database(cfg, "station")
    snap = bar.get(C + "/stations/ST1/snapshot", auth=STATION)
    with tx(engine) as db:
        apply_snapshot(db, cfg, snap)
        assert not db.value("SELECT valid_until FROM authority")
        db.run("UPDATE binding SET ack_seq=:n", n=len(events))
        apply_snapshot(db, cfg, snap)
        assert db.value("SELECT COUNT(*) FROM archive_receipts") == 1
        assert db.value("SELECT COUNT(*) FROM requests") == 0
        assert db.value("SELECT valid_until FROM authority")
    engine.dispose()
    assert confirm_backups(bar.cloud, receipt["id"], "DPO", "rotation")["backups_confirmed_at"]
    new = bar.post(L + "/shifts", dict(command_id=uid()))["shift_id"]
    bar.sync()
    assert bar.get(C + "/reports/shifts/" + new, auth=bar.manager)["totals"]["orders"] == 0


def test_minimisation_replay_and_backup(bar, tmp_path):
    scenario(bar, tmp_path)


def test_postgres_archive(postgres, tmp_path):
    with venue(populate(postgres)) as bar:
        scenario(bar, tmp_path)


def media(bar, subject, key, **kwargs):
    from bis.cloud.erasure import erase

    return erase(
        bar.cloud,
        bar.app.state.objects,
        subject,
        key,
        operator="dpo",
        evidence="Removal reference",
        due_at=now(14400),
        **kwargs,
    )


def copy_state(case, target):
    return next(t["state"] for t in case["copies"] if t["destination"] == target)


def test_pinned_media_never_deleted_and_reinstall_blocked(bar):
    from bis.cloud.erasure import attest
    from bis.station.core import get_version, media_path

    version = "DEMO-1"
    path = "/rooms/R1/versions/" + version + "/assignment"
    with tx(bar.station, read=True) as db:
        location = media_path(bar.cfg, get_version(db, version))
    with pytest.raises(Problem, match="ASSIGNMENT_ACTIVE"):
        media(bar, "version", version, apply=True)
    bar.poll()
    bar.command("CALL")
    bar.command("START")
    bar.event("STARTED", bar.poll()[0])
    duration = bar.state()["duration_ms"]
    bar.admin(
        "PUT",
        path,
        dict(mode="removed", expected_revision=1, manifest_rev="m1", reason="Withdrawal"),
    )
    dry = media(bar, "version", version)
    assert dry["state"] == "dry_run" and dry["object_count"] == 2
    case = media(bar, "version", version, apply=True)
    assert copy_state(case, "cloud") == "confirmed"
    bar.admin(
        "PUT",
        path,
        dict(mode="repertoire", expected_revision=2, manifest_rev="m1"),
        status=409,
        code="MEDIA_REMOVED",
    )
    bar.sync()
    assert (location / "minus").is_file()
    assert copy_state(media(bar, "version", version), "station:ST1") == "pending"
    with pytest.raises(Problem, match="MACHINE_RECEIPT_REQUIRED"):
        attest(bar.cloud, case["id"], "station:ST1", "confirmed", "dpo", "manual")
    with pytest.raises(Problem, match="CLEANUP_PENDING"):
        attest(bar.cloud, case["id"], "backups", "confirmed", "dpo", "manual")
    bar.event("ENDED", position_ms=duration)
    bar.sync()
    assert not location.exists()
    assert copy_state(media(bar, "version", version), "station:ST1") == "confirmed"
    assert (
        attest(bar.cloud, case["id"], "backups", "confirmed", "dpo", "receipt")["state"]
        == "confirmed"
    )
    assert media(bar, "version", version, apply=True)["state"] == "confirmed"
    assert bar.get(REPORT, auth=bar.manager)["totals"]["starts"] == 1
    bar.get(L + "/catalog/versions/DEMO-1", status=404)


def test_shared_object_is_preserved_through_storage_failure(bar, monkeypatch):
    # The demo MP3 is also used as an accompaniment. Keep it until both cases exist.
    job = bar.complete()
    bar.sync()
    key = job["job_id"]
    version = job["result_version_id"]
    assert media(bar, "job", key)["shared_count"] == 1
    assert copy_state(media(bar, "job", key, apply=True), "cloud") == "shared"
    objects = bar.app.state.objects
    with tx(bar.cloud, read=True) as db:
        sha = db.value("SELECT input_hash FROM jobs WHERE id=:i", i=key)
    assert objects.get(sha)
    bar.admin(
        "PUT",
        "/rooms/R1/versions/" + version + "/assignment",
        dict(mode="removed", expected_revision=1, manifest_rev="m1", reason="Withdrawal"),
    )
    real = objects.delete

    def failure(_):
        raise OSError("test I/O failure")

    monkeypatch.setattr(objects, "delete", failure)
    original = media(bar, "version", version, apply=True)
    assert original["state"] == "error"
    monkeypatch.setattr(objects, "delete", real)
    retried = media(bar, "version", version, apply=True)
    assert retried["id"] == original["id"] and copy_state(retried, "cloud") == "confirmed"
    assert copy_state(media(bar, "job", key, apply=True), "cloud") == "confirmed"
    with pytest.raises(FileNotFoundError):
        objects.get(sha)
