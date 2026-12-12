import json
import sqlite3
from argparse import Namespace
from contextlib import closing

import pytest
from conftest import STATION, C, L, S, settings
from fastapi.testclient import TestClient

from bis.__main__ import bootstrap
from bis.app import create_app
from bis.cloud.events import recover_events
from bis.common import Problem, digest, now, token
from bis.db import database, migrate, tx
from bis.operations import backup, maintain, restore, verify_backup
from bis.station.sync import apply_snapshot


def test_empty_schema_does_not_boot(tmp_path):
    cfg = settings(tmp_path, mode="cloud", demo=False)
    app = create_app(cfg)
    try:
        assert TestClient(app).get("/health").json()["code"] == "MIGRATIONS_REQUIRED"
        migrate(cfg, "cloud", "c002")
        with pytest.raises(Problem, match="MIGRATIONS_REQUIRED"), TestClient(app):
            pass
        migrate(cfg, "cloud")
        with TestClient(app) as client:
            assert client.get("/health").json() == {"ok": True, "mode": "cloud", "demo": False}
            assert client.post(C + "/auth/demo", json={"role": "manager"}).status_code == 404
    finally:
        app.state.providers.client.close()
        app.state.cloud.dispose()


def test_bootstrap_controls_venue_time_zone_registry_and_credential(tmp_path, monkeypatch):
    cfg = settings(tmp_path, demo=False, mode="cloud", station_key=token())
    migrate(cfg, "cloud")
    monkeypatch.setattr("getpass.getpass", lambda _: "an operator password")
    args = Namespace(
        venue="VB",
        name="Бар Б",
        room_name="Зал 2",
        login="chef",
        territory="RU",
        time_zone="Moon/Sea",
        registry_url=None,
    )
    with pytest.raises(Problem, match="INVALID_TIME_ZONE"):
        bootstrap(cfg, args)
    args.time_zone = "Asia/Vladivostok"
    args.registry_url = "javascript:invalid"
    with pytest.raises(Problem, match="INVALID_REGISTRY_URL"):
        bootstrap(cfg, args)
    args.registry_url = "https://registry.example/test"
    bootstrap(cfg, args)
    with TestClient(create_app(cfg)) as client:
        for login in ("chef", "someone"):
            assert (
                client.post(
                    C + "/auth/login", json=dict(login=login, password="incorrect")
                ).status_code
                == 401
            )
        r = client.post(C + "/auth/login", json=dict(login="CHEF", password="an operator password"))
        assert r.status_code == 200
        auth = {"Authorization": "Bearer " + r.json()["access_token"]}
        me = client.get(C + "/auth/me", headers=auth).json()
        assert me["registry_url"] == args.registry_url and me["time_zone"] == args.time_zone
        assert me["room_id"] == "R1" and me["venue_id"] == "VB"
        device = {"Authorization": "Bearer " + cfg.station_key}
        path = C + "/stations/ST1"
        assert client.get(path + "/snapshot", headers=device).status_code == 403
        assert (
            client.post(path + "/enroll", headers=device, json={"room_id": "R1"}).status_code == 403
        )
        grant = client.post(
            C + "/stations/bind",
            headers={**auth, "Idempotency-Key": "first"},
            json=dict(
                room_id="R1", station_id="ST1", key_sha256=digest(cfg.station_key), reason="Монтаж"
            ),
        )
        assert grant.status_code == 201 and grant.json()["state"] == "pending"
        assert client.post(path + "/enroll", headers=device, json={"room_id": "R1"}).is_success
        assert client.get(path + "/snapshot", headers=device).json()["packages"] == []
        assert client.post(C + "/auth/logout", headers=auth).status_code == 204
        assert client.get(C + "/auth/me", headers=auth).status_code == 401


def test_backup_has_no_media_credentials_or_reusable_qr(bar, tmp_path):
    invitation = bar.get(S + "/invitation")["qr_token"]
    bar.guest()
    bar.poll()
    bar.command("CALL")
    folder = tmp_path / "backup"
    with pytest.raises(Problem, match="INVALID_DATE"):
        backup(bar.cfg, folder, now(-1))
    meta = backup(bar.cfg, folder, now(600))
    assert meta["last_seq"] == 5 and meta["ack_seq"] == 4 and not meta["media_included"]
    assert meta == verify_backup(folder)
    assert {p.name for p in folder.iterdir()} == {"station.sqlite3", "inventory.json"}
    with closing(sqlite3.connect(folder / "station.sqlite3")) as db:
        for table in ("guests", "local_sessions", "driver", "probes", "checks"):
            assert not db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
        assert not db.execute("SELECT 1 FROM packages WHERE lyrics IS NOT NULL").fetchone()
        assert db.execute("SELECT qr_token FROM shifts").fetchone()[0] != invitation
        assert db.execute("SELECT state FROM requests WHERE id='RQ-13'").fetchone()[0] == "called"
    with pytest.raises(Problem, match="DESTINATION_EXISTS"):
        restore(bar.cfg, folder, bar.cfg.data)
    cfg = bar.cfg.model_copy(update={"room_id": "other"})
    with pytest.raises(Problem, match="WRONG_STATION"):
        restore(cfg, folder, tmp_path / "other")
    cfg = bar.cfg.model_copy(update={"data": tmp_path / "clone"})
    assert restore(cfg, folder, cfg.data)["state"] == "quarantine"
    clone = database(cfg, "station")
    try:
        snap = bar.get(C + "/stations/ST1/snapshot", auth=STATION)
        with pytest.raises(Problem, match="STATION_INACTIVE"), tx(clone) as db:
            apply_snapshot(db, cfg, snap)
        with pytest.raises(Problem, match="HISTORY_BEHIND"):
            maintain(cfg, "active", "Журнал", 6)
        maintain(cfg, "active", "Сверено по журналу", 5)
        bar.command("CANCEL")
        bar.sync()
        snap = bar.get(C + "/stations/ST1/snapshot", auth=STATION)
        with pytest.raises(Problem, match="HISTORY_BEHIND"), tx(clone) as db:
            apply_snapshot(db, cfg, snap)
        with tx(clone, read=True) as db:
            assert db.value("SELECT valid_until FROM authority") is None
    finally:
        clone.dispose()
    with (folder / "station.sqlite3").open("ab") as file:
        file.write(b"incomplete")
    with pytest.raises(Problem, match="HASH_MISMATCH"):
        verify_backup(folder)


def test_maintenance_rotates_authority_and_requires_new_snapshot(bar):
    qr = bar.get(S + "/invitation")["qr_token"]
    result = maintain(bar.cfg, "maintenance", "Обновление")
    bar.get(L + "/status", status=403, code="STATION_MAINTENANCE")
    maintain(bar.cfg, "active", "Сверена версия", result["last_seq"])
    bar.get(L + "/status", status=403, code="SNAPSHOT_EXPIRED")
    bar.sync()
    assert bar.get(S + "/invitation")["qr_token"] != qr
    bar.poll()
    bar.command("CALL")
    bar.command("START")
    with pytest.raises(Problem, match="ACTIVE_PERFORMANCE"):
        maintain(bar.cfg, "maintenance", "Обновление")


NEW_DEVICE_KEY = token()


def claim(bar, secret=NEW_DEVICE_KEY, **kwargs):
    return bar.post(
        C + "/stations/ST2/enroll",
        {"room_id": "R1"},
        auth={"Authorization": "Bearer " + secret},
        **kwargs,
    )


def replacement(bar):
    bar.cfg.station_key = bar.cfg.station_secret
    bar.cfg.demo = False
    return dict(
        room_id="R1",
        previous_station_id="ST1",
        station_id="ST2",
        key_sha256=digest(NEW_DEVICE_KEY),
        reason="Замена",
    )


def test_retire_needs_closed_shift_ack_and_latest_proof(bar):
    action = replacement(bar)
    with pytest.raises(Problem, match="SHIFT_OPEN"):
        maintain(bar.cfg, "retired", "Снятие")
    for nr in ("RQ-13", "RQ-14", "RQ-15"):
        bar.command("CANCEL", nr)
    bar.command("CLOSE_SHIFT", None, keep_skipped_ids=[])
    with pytest.raises(Problem, match="PENDING_EVENTS"):
        maintain(bar.cfg, "retired", "Снятие")
    bar.sync()
    bar.admin("POST", "/stations/bind", action, status=409, code="STATION_RELEASE_REQUIRED")
    bar.admin(
        "POST",
        "/stations/bind",
        {**action, "release_code": "0" * 64},
        status=409,
        code="STATION_RELEASE_REQUIRED",
    )
    proof = maintain(bar.cfg, "retired", "Снятие")
    with pytest.raises(Problem, match="INVALID_STATE"):
        maintain(bar.cfg, "active", "Повтор", proof["last_seq"])
    action["release_code"] = proof["release_code"]
    invite = bar.admin("POST", "/stations/bind", action)
    assert invite["station_id"] == "ST2" and invite["state"] == "pending"
    claim(bar, token(), status=403)
    assert claim(bar) == claim(bar) == {"station_id": "ST2", "room_id": "R1"}
    bar.get(C + "/stations/ST1/snapshot", auth=STATION, status=403)
    bar.get(L + "/status", status=403, code="STATION_RETIRED")
    with tx(bar.cloud, read=True) as db:
        assert db.value("SELECT COUNT(*) FROM stations WHERE active=1") == 1
        assert db.value("SELECT proof FROM replacements") == "local"
        assert action["release_code"] not in db.value(
            "SELECT detail FROM audit_log WHERE operation='station.bind'"
        )


def test_replacement_after_expiry_allows_only_audited_old_tail(bar):
    action = replacement(bar)
    bar.command("CANCEL")
    with tx(bar.station, read=True) as db:
        event = json.loads(db.value("SELECT payload FROM outbox WHERE seq=5"))
    batch = dict(schema_version="1.0", station_id="ST1", events=[event])
    with pytest.raises(Problem, match="STATION_NOT_RETIRED"):
        recover_events(bar.cloud, batch, "key", "Акт", "support")
    with tx(bar.cloud) as db:
        db.run("UPDATE station_leases SET not_after=:t", t=now(-60))
    bar.admin("POST", "/stations/bind", action, status=409, code="SHIFT_OPEN")
    action["boundary_evidence"] = "Звук выключен. Незакрытая SH-DEMO, акт 1."
    bar.admin("POST", "/stations/bind", action)
    claim(bar)
    bar.post(C + "/station-events/batches", batch, auth=STATION, status=403)
    result = recover_events(bar.cloud, batch, "key", "Акт", "support")
    assert result["ack_seq"] == 5
    assert recover_events(bar.cloud, batch, "key", "Акт", "support") == result
    with pytest.raises(Problem, match="KEY_CONFLICT"):
        recover_events(bar.cloud, batch, "key", "Другой акт", "support")
    event["room_id"] = "another"
    with pytest.raises(Problem, match="ACCESS_DENIED"):
        recover_events(bar.cloud, batch, "new", "Акт", "support")
    event.update(room_id="R1", occurred_at=now(60))
    with pytest.raises(Problem, match="AFTER_RETIREMENT"):
        recover_events(bar.cloud, batch, "new", "Акт", "support")
    report = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
    assert not report["complete"]
    assert bar.get(C + "/reports/shifts", auth=bar.manager)["items"][0]["retired"]


def test_station_invitation_expiry_revocation_and_renewed_old_lease(bar):
    action = replacement(bar)
    action["boundary_evidence"] = "Зафиксировано аварийное завершение"
    with tx(bar.cloud) as db:
        db.run("UPDATE station_leases SET not_after=:t", t=now(-60))
    invite = bar.admin("POST", "/stations/bind", action, key="owner")
    assert invite == bar.admin("POST", "/stations/bind", action, key="owner")
    view = bar.get(C + "/stations", auth=bar.manager)
    assert view["invitation"]["id"] == invite["id"]
    assert action["key_sha256"] not in json.dumps(view)
    bar.admin("POST", "/stations/bind", action, status=409, code="STATION_INVITATION_PENDING")
    cancel = "/station-invitations/" + invite["id"] + "/revoke"
    bar.admin("POST", cancel, dict(expected_revision=1, reason="Монтаж отменён"))
    claim(bar, status=403)
    invite = bar.admin("POST", "/stations/bind", action)
    with tx(bar.cloud) as db:
        db.run(
            "UPDATE station_invitations SET expires_at=:at WHERE id=:i", at=now(-1), i=invite["id"]
        )
    claim(bar, status=403)
    assert bar.get(C + "/stations", auth=bar.manager)["invitation"] is None
    bar.admin("POST", "/stations/bind", action)
    # The previous machine has obtained a new lease between approval and enrollment.
    bar.get(C + "/stations/ST1/snapshot", auth=STATION)
    claim(bar, status=409, code="STATION_RELEASE_REQUIRED")
    with tx(bar.cloud, read=True) as db:
        assert db.value("SELECT id FROM stations WHERE active=1") == "ST1"
        assert db.value("SELECT COUNT(*) FROM station_invitations WHERE state='pending'") == 1
        assert not db.value("SELECT 1 FROM replacements")
