"""SA-14. Idempotency is per venue. Cleanup must survive a failed final transaction."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from conftest import C, populate, venue

from bis.cloud.staging import clean_inputs, staged
from bis.common import digest, now, uid
from bis.db import tx


def test_upload_key_survives_an_authorized_handoff_and_expired_grant(bar, monkeypatch):
    key = uid()
    accepted = bar.upload(auth=bar.engineer, key=key, status=202)
    with tx(bar.cloud) as db:
        db.run("UPDATE rights_grants SET valid_until=:t WHERE source_id='SRC-4'", t=now(-1))

    def unexpected(_):
        raise AssertionError("A repeat must not write another input")

    monkeypatch.setattr(bar.app.state.objects, "put", unexpected)
    assert bar.upload(auth=bar.host, key=key, status=200) == accepted
    bar.upload(auth=bar.host, key=key, status=409, data=b"other", code="KEY_CONFLICT")
    bar.upload(auth=bar.manager, key=key, status=403, code="ACCESS_DENIED")
    bar.upload(status=403, code="SOURCE_NOT_ALLOWED")
    with tx(bar.cloud, read=True) as db:
        assert db.value("SELECT actor FROM jobs") == "demo-sound_engineer"
        assert db.value("SELECT COUNT(*) FROM jobs") == 1
        assert db.value("SELECT COUNT(*) FROM staged_inputs") == 0


def test_upload_key_hidden_from_room_outside_scope(bar):
    key = uid()
    bar.upload(auth=bar.engineer, key=key, status=202)
    with tx(bar.cloud) as db:
        db.insert("rooms", id="R2", venue_id="DEMO", name="Запасной зал", territory="RU")
        db.insert("memberships", room_id="R2", staff_id="demo-host", state="active", role="host")
        db.insert(
            "sources",
            id="SRC-22",
            room_id="R2",
            kind="venue_mp3",
            origin_ref="test",
            source_revision="r",
            recording="Запись",
            created_at=now(),
        )
        db.run("UPDATE sessions SET room_id='R2' WHERE staff_id='demo-host'")
        db.run("UPDATE memberships SET state='revoked' WHERE staff_id='demo-host' AND room_id='R1'")
    result = bar.upload(room="R2", source="SRC-22", key=key, status=404, code="NOT_FOUND")
    assert not ({"job_id", "target_room_id", "page_url"} & set(result))
    with tx(bar.cloud) as db:
        db.run("UPDATE memberships SET state='active' WHERE staff_id='demo-host' AND room_id='R1'")
    bar.upload(room="R2", source="SRC-22", key=key, status=409, code="KEY_CONFLICT")


def test_storage_error_before_acceptance_and_repeated_cleanup(bar, monkeypatch):
    objects = bar.app.state.objects
    put = objects.put
    delete = objects.delete

    def lost(data):
        put(data)
        raise TimeoutError()

    monkeypatch.setattr(objects, "put", lost)
    bar.upload(status=503, code="SERVICE_UNAVAILABLE")
    with tx(bar.cloud) as db:
        sha = db.value("SELECT input_hash FROM staged_inputs")
        assert sha
        assert not db.value("SELECT COUNT(*) FROM jobs")
        assert not db.value("SELECT COUNT(*) FROM receipts WHERE scope='upload:DEMO'")
    assert objects.get(sha)

    def unavailable(_):
        raise OSError("offline")

    monkeypatch.setattr(objects, "delete", unavailable)
    clean_inputs(bar.cloud, objects)
    with tx(bar.cloud) as db:
        assert db.value("SELECT failures FROM staged_inputs") == 1
        db.run("UPDATE staged_inputs SET purge_after=:t", t=now(-1))
    monkeypatch.setattr(objects, "delete", delete)
    clean_inputs(bar.cloud, objects)
    clean_inputs(bar.cloud, objects)
    assert not (objects.root / sha).exists()
    with tx(bar.cloud, read=True) as db:
        assert not db.value("SELECT COUNT(*) FROM staged_inputs")


def test_revoke_while_storage_write_is_in_flight(bar, monkeypatch):
    # This transaction could not proceed if S3 I/O held the SQLite writer lock.
    put = bar.app.state.objects.put

    def during(data):
        result = put(data)
        with tx(bar.cloud) as db:
            db.run("UPDATE rights_grants SET revoked_reason='changed' WHERE source_id='SRC-4'")
        return result

    monkeypatch.setattr(bar.app.state.objects, "put", during)
    bar.upload(status=403, code="SOURCE_NOT_ALLOWED")
    with tx(bar.cloud, read=True) as db:
        assert not db.value("SELECT COUNT(*) FROM jobs")
        assert db.value("SELECT COUNT(*) FROM staged_inputs") == 1
    clean_inputs(bar.cloud, bar.app.state.objects)
    with tx(bar.cloud, read=True) as db:
        assert not db.value("SELECT COUNT(*) FROM staged_inputs")


def test_cleanup_preserves_shared_hash_and_other_live_upload(bar):
    objects = bar.app.state.objects
    with tx(bar.cloud) as db:
        manifest = json.loads(db.value("SELECT manifest FROM versions WHERE id='DEMO-1'"))
        sha = manifest["files"][0]["sha256"]
        db.insert(
            "staged_inputs",
            ticket="orphan",
            input_hash=sha,
            created_at=now(-200),
            purge_after=now(-1),
        )
    clean_inputs(bar.cloud, objects)
    assert objects.get(sha)
    raw = b"staged-but-not-linked"
    sha = digest(raw)
    with pytest.raises(RuntimeError):
        with staged(bar.app.state, raw, sha):
            with tx(bar.cloud) as db:
                db.insert(
                    "staged_inputs",
                    ticket="older",
                    input_hash=sha,
                    created_at=now(-200),
                    purge_after=now(-1),
                )
            clean_inputs(bar.cloud, objects)
            assert objects.get(sha) == raw
            raise RuntimeError("rollback")
    clean_inputs(bar.cloud, objects)
    assert not (objects.root / sha).exists()


@pytest.mark.parametrize("same_key", [True, False])
def test_competing_uploads_on_postgres(postgres, same_key, monkeypatch):
    with venue(populate(postgres)) as bar:
        rendezvous = Barrier(2, timeout=20)
        objects = bar.app.state.objects
        put = objects.put
        raw = (bar.cfg.data / "sample.mp3").read_bytes()
        key = uid()

        def together(data):
            result = put(data)
            rendezvous.wait()
            return result

        monkeypatch.setattr(objects, "put", together)

        def upload(i):
            return bar.client.post(
                C + "/jobs",
                headers={
                    **(bar.host if i else bar.engineer),
                    "Idempotency-Key": key if same_key or i else uid(),
                },
                files={"file": (f"source-{i}.mp3", raw)},
                data={"target_room_id": "R1", "source_id": "SRC-4"},
            )

        with ThreadPoolExecutor(2) as pool:
            responses = sorted(pool.map(upload, [0, 1]), key=lambda r: r.status_code)
        if same_key:
            assert [r.status_code for r in responses] == [200, 202]
            assert responses[0].json() == responses[1].json()
        else:
            assert [r.status_code for r in responses] == [202, 409]
            assert responses[1].json()["code"] == "SLOT_BUSY"
            assert "job_id" not in responses[1].json()
        with tx(bar.cloud) as db:
            assert db.value("SELECT COUNT(*) FROM jobs") == 1
            assert db.value("SELECT COUNT(*) FROM staged_inputs") == int(not same_key)
            db.run("UPDATE jobs SET state='failed'")
        clean_inputs(bar.cloud, objects)
        with tx(bar.cloud, read=True) as db:
            assert not db.value("SELECT COUNT(*) FROM staged_inputs")
        assert objects.get(digest(raw)) == raw
