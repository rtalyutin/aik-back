"""SA-25. Two separate station data directories and a shared cloud. Same title, different versions."""

import json
from argparse import Namespace

from conftest import STATION, C, L, S, closed, settings
from fastapi.testclient import TestClient

from bis.__main__ import bootstrap
from bis.app import create_app
from bis.common import digest, now, token, uid
from bis.db import migrate, tx
from bis.rights import STARTER
from bis.station.core import media_path


def test_separate_areas(bar, tmp_path, monkeypatch):
    cfg = settings(
        tmp_path / "B",
        demo=False,
        station_id="STB",
        room_id="RB",
        station_key=token(),
        driver_key=token(),
        cloud_url=bar.cfg.db_url("cloud"),
        secure_cookies=False,
    )
    migrate(cfg, "station")
    monkeypatch.setattr("getpass.getpass", lambda _: "a private passphrase")
    args = Namespace(
        venue="VB",
        name="Второй бар",
        room_name="Основной зал",
        login="chief-b",
        territory="RU",
        time_zone="Europe/Moscow",
        registry_url="https://registry.example/B",
    )
    bootstrap(cfg, args)
    app = create_app(cfg)
    # Both processes use the same object store, like the production S3 deployment.
    app.state.objects = bar.app.state.objects
    client = TestClient(app)
    try:

        def login(login_name):
            result = client.post(
                C + "/auth/login", json=dict(login=login_name, password="a private passphrase")
            )
            assert result.status_code == 200
            return {
                "Authorization": "Bearer " + result.json()["access_token"],
                "x-bis-view": "console",
            }

        manager = login("chief-b")

        def admin(path, body, verb="POST"):
            r = client.request(
                verb, C + path, json=body, headers={**manager, "Idempotency-Key": uid()}
            )
            assert r.is_success, r.text
            return r.json()

        inv = admin(
            "/staff-invitations",
            dict(
                expected_revision=0,
                staff_ref="host-b",
                role="host",
                room_id="RB",
                expires_at=now(60),
            ),
        )
        assert client.post(
            C + "/auth/accept-invitation",
            json=dict(
                display_name="Григорий",
                invite_token=inv["invite_token"],
                password="a private passphrase",
            ),
        ).is_success
        host = login("host-b")

        def sync():
            assert app.state.sync.sync(True)

        assert not app.state.sync.sync(True)
        assert (
            admin(
                "/stations/bind",
                dict(
                    room_id="RB",
                    station_id="STB",
                    key_sha256=digest(cfg.station_key),
                    reason="Подключение",
                ),
            )["state"]
            == "pending"
        )
        sync()
        assert client.get(L + "/status", headers=host).json()["packages"] == []
        assert client.get(L + "/status", headers=bar.host).status_code == 401
        assert client.get(S + "/queue", headers=host).status_code == 404
        for path in (
            "/reports/shifts/SH-DEMO",
            "/sources/SRC-1",
            "/sources/SRC-1/grants",
            "/sources?room_id=R1",
            "/rooms/R1/versions/DEMO-1/assignment",
            "/venues/DEMO/collection",
            "/staff-assignments?room_id=R1",
            "/shifts/SH-DEMO/playlist",
        ):
            other = client.get(C + path, headers=manager)
            assert other.status_code == 404 and "Медный" not in other.text, path
        assert client.get(C + "/auth/me", headers=manager).json()["registry_url"].endswith("/B")
        assert bar.get(C + "/auth/me", auth=bar.manager)["registry_url"] is None
        assert not client.get(C + "/versions", headers=manager).json()["items"]
        assert not client.get(C + "/reports/shifts", headers=manager).json()["items"]
        keyb = {"Authorization": "Bearer " + cfg.station_key}
        assert client.get(C + "/stations/ST1/snapshot", headers=keyb).status_code == 404
        assert client.get(C + "/stations/STB/snapshot", headers=STATION).status_code == 404
        with tx(bar.station, read=True) as db:
            row = db.one("SELECT * FROM packages WHERE version_id='DEMO-1'")
            files = media_path(bar.cfg, row)
        file_id = json.loads(row["manifest"])["files"][0]["file_id"]
        assert (
            client.post(
                C + "/stations/STB/files/DEMO-1/m1/" + file_id + "/tickets", headers=keyb
            ).status_code
            == 404
        )
        job = bar.upload()
        for path in (job["page_url"], "/jobs/" + job["job_id"], "/versions/DEMO-1/reviews/current"):
            assert client.get(C + path, headers=host).status_code == 404
        assert not client.get(C + "/jobs", headers=host).json()["items"]
        assert not client.get(C + "/reports/preparation", headers=manager).json()["items"]
        source = admin(
            "/sources",
            dict(
                room_id="RB",
                kind="supplier_package",
                supplier_item_id="item-b",
                source_revision="rev1",
                recording="Полюс 17 — Медный свет · Акустическая",
                expected_revision=0,
                origin_ref="Договор Б №1",
            ),
        )["source_id"]
        bar.get(C + "/sources/" + source, auth=bar.manager, status=404)
        grant = admin(
            "/sources/" + source + "/grants",
            dict(
                expected_revision=0,
                operations=sorted(STARTER),
                room_id="RB",
                territory="RU",
                valid_from=now(-10),
                valid_until=now(3600),
                verification_state="confirmed",
                evidence_ref="Договор Б №1",
            ),
        )
        captions = json.loads((files / "captions").read_bytes())
        captions["version_id"] = "item-b"
        data = {
            "minus": ("minus.mp3", (files / "minus").read_bytes()),
            "captions": ("captions.json", json.dumps(captions)),
        }
        response = client.post(
            C + "/sources/" + source + "/supply",
            files=data,
            headers={**manager, "Idempotency-Key": uid()},
        )
        assert response.status_code == 201, response.text
        other_v = response.json()["version_id"]
        assert other_v != "DEMO-1"
        admin(
            "/rooms/RB/versions/" + other_v + "/assignment",
            dict(expected_revision=1, mode="repertoire", manifest_rev="m1"),
            "PUT",
        )
        sync()
        b = client.post(L + "/shifts", headers=host, json={"command_id": uid()}).json()["shift_id"]
        qr = client.get(L + "/shifts/" + b + "/invitation", headers=host).json()["qr_token"]
        bar.post(L + "/guest/sessions", dict(qr_token=qr), status=401, code="QR_INVALID", auth={})
        original = bar.get(S + "/invitation")["qr_token"]
        assert client.post(L + "/guest/sessions", json=dict(qr_token=original)).status_code == 401
        ctx = client.post(L + "/guest/sessions", json=dict(qr_token=qr)).json()["context_id"]
        guest = {"X-Guest-Context": ctx}
        results = client.get(L + "/catalog/versions", headers=guest).json()["items"]
        assert (
            len(results) == 1
            and results[0]["version_id"] == other_v
            and results[0]["title"] == row["title"]
        )
        order = dict(submit_key="same-key", table_ref="07", version_id=other_v)
        assert (
            client.post(
                L + "/guest/requests", headers=guest, json=dict(order, version_id="DEMO-1")
            ).status_code
            == 409
        )
        assert client.post(L + "/guest/requests", headers=guest, json=order).status_code == 201
        guest_a = bar.guest()
        bar.post(L + "/guest/requests", order, auth=guest_a, status=409)
        bar.post(L + "/guest/requests", dict(order, version_id="DEMO-1"), auth=guest_a)
        sync()
        bar.sync()
        data = client.get(C + "/reports/shifts/" + b, headers=manager).json()
        assert data["totals"]["orders"] == 1 and data["shift"]["station_id"] == "STB"
        assert bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)["totals"]["orders"] == 4
        bar.get(C + "/reports/shifts/" + b, auth=bar.manager, status=404)
        admin(
            "/grants/" + grant["grant_id"] + "/revoke", dict(expected_revision=1, reason="Отзыв Б")
        )
        sync()
        bar.sync()
        assert not client.get(L + "/catalog/versions", headers=guest).json()["items"]
        assert bar.get(L + "/catalog/versions/DEMO-1", auth=guest_a)["title"] == row["title"]
    finally:
        client.close()
        closed(app)
