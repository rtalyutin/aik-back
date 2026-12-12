"""SA-13. Exercise both transport routes without a provider or the Internet."""

import json

import httpx
from conftest import STATION, C, L, S

from bis.common import digest, encode, now, uid
from bis.db import tx
from bis.station import install
from bis.station.core import get_version, media_path

BASE = C + "/stations/ST1"
CATALOG = L + "/catalog/versions"


def fixture(bar):
    with tx(bar.station, read=True) as db:
        row = get_version(db, "DEMO-1")
    return json.loads(row["manifest"]), media_path(bar.cfg, row)


def supplier(bar):
    source = bar.admin(
        "POST",
        "/sources",
        dict(
            expected_revision=0,
            kind="supplier_package",
            supplier_item_id="DIRECT-1",
            origin_ref="Договор 65, на носителе",
            source_revision="r1",
            room_id="R1",
            recording="Группа — Контроль · С носителя",
        ),
    )["source_id"]
    path = "/sources/" + source
    bar.admin(
        "POST",
        path + "/grants",
        dict(
            expected_revision=0,
            operations=["К.01", "К.02", "К.03", "К.04", "К.05"],
            room_id="R1",
            territory="RU",
            valid_from=now(-10),
            valid_until=now(86400),
            verification_state="confirmed",
            evidence_ref="Контракт 65",
        ),
    )
    sample, files = fixture(bar)
    captions = json.loads((files / "captions").read_bytes())
    captions["version_id"] = "DIRECT-1"
    sample.update(version_id="DIRECT-1", delivery_kind="direct", locator="external/medium01")
    data = encode(captions).encode()
    for asset in sample["files"]:
        if asset["role"] == "captions":
            asset.update(file_id="file-2", size_bytes=len(data), sha256=digest(data))
    index = json.dumps(sample, ensure_ascii=False, indent=2) + "\n"
    body = dict(index_json=index, trusted_sha256=digest(index), duration_ms=captions["duration_ms"])
    return (
        path + "/direct-index",
        body,
        dict(minus=("minus.mp3", (files / "minus").read_bytes()), captions=("captions.json", data)),
    )


def test_reject_uninstallable_direct_index_before_registration(bar):
    path, body, _ = supplier(bar)
    bar.admin("POST", path, dict(body, duration_ms=600001), status=422)
    for role, attr, value, code in [
        ("minus", "size_bytes", 240 * 1024**2 + 1, "FILE_TOO_LARGE"),
        ("captions", "size_bytes", 2000001, "FILE_TOO_LARGE"),
        ("minus", "media_type", "audio/ogg", "MANIFEST_INVALID"),
    ]:
        bad = json.loads(body["index_json"])
        asset = next(f for f in bad["files"] if f["role"] == role)
        asset[attr] = value
        raw = encode(bad)
        bar.admin(
            "POST",
            path,
            dict(body, index_json=raw, trusted_sha256=digest(raw)),
            status=422,
            code=code,
        )
    # Invalid attempts never consume the only supplier import for this source.
    bar.admin("POST", path, body, status=201)


def test_direct_only_index_leaves_the_room(bar):
    files = set((bar.cfg.data / "objects").rglob("*"))
    path, body, media = supplier(bar)
    bar.admin(
        "POST",
        path,
        dict(body, index_json=body["index_json"].strip()),
        status=422,
        code="INDEX_MISMATCH",
    )
    key = uid()
    first = bar.admin("POST", path, body, key=key, status=201)
    assert first == bar.admin("POST", path, body, key=key)
    assert first == {"version_id": "DIRECT-1", "manifest_rev": "m1"}
    bar.post(BASE + "/files/DIRECT-1/m1/file-2/tickets", auth=STATION, status=404)
    bar.admin(
        "PUT",
        "/rooms/R1/versions/DIRECT-1/assignment",
        dict(expected_revision=1, mode="repertoire", manifest_rev="m1"),
    )
    status = bar.post(L + "/sync")
    row = next(p for p in status["packages"] if p["version_id"] == "DIRECT-1")
    assert row["detail"] == "DIRECT_MEDIA_REQUIRED" and row["delivery_kind"] == "direct"
    bar.get(CATALOG + "/DIRECT-1", status=404)
    endpoint = L + "/packages/DIRECT-1/m1/direct"
    bar.post(
        endpoint,
        auth=bar.engineer,
        files=dict(media, minus=("wrong", b"1234")),
        status=422,
        code="HASH_MISMATCH",
    )
    bar.get(CATALOG + "/DIRECT-1", status=404)
    for _ in range(2):
        assert bar.post(endpoint, auth=bar.engineer, files=media)["installation"] == "verified"
        bar.sync()
    assert bar.get(CATALOG + "/DIRECT-1")["title"] == "Контроль"
    bar.post(endpoint, files=dict(media, captions=("broken", b"{}")), status=422)
    bar.get(CATALOG + "/DIRECT-1")
    assert set((bar.cfg.data / "objects").rglob("*")) == files
    with tx(bar.cloud, read=True) as db:
        assert db.value("SELECT COUNT(*) FROM jobs") == 0
        assert (
            db.value("SELECT trusted_index_sha256 FROM direct_supplies") == body["trusted_sha256"]
        )
    with tx(bar.station, read=True) as db:
        assert db.value("SELECT count(*) FROM installations WHERE version_id='DIRECT-1'") == 1
        assert not db.value("SELECT lyrics FROM packages WHERE version_id='DIRECT-1'")


def test_scoped_delivery_rechecks_authorization(bar):
    sample, files = fixture(bar)
    asset = sample["files"][0]
    endpoint = BASE + "/files/DEMO-1/m1/" + asset["file_id"] + "/tickets"
    grant = bar.post(endpoint, auth=STATION)
    url = grant["url"]
    assert grant["file_id"] == asset["file_id"] and grant["expires_at"] > now()
    assert bar.client.get(url, headers=STATION).content == (files / asset["role"]).read_bytes()
    assert bar.client.get(url, headers=bar.host).status_code in (401, 403, 404)
    with tx(bar.cloud) as db:
        db.run("UPDATE asset_tickets SET expires_at=:t", t=now(-1))
    bar.get(url, auth=STATION, status=410, code="TICKET_EXPIRED")
    renew = bar.post(endpoint, auth=STATION)["url"]
    with tx(bar.cloud) as db:
        db.run("UPDATE assignments SET revision=revision+1 WHERE version_id='DEMO-1'")
    bar.get(renew, auth=STATION, status=409, code="STALE_SNAPSHOT")
    fresh = bar.post(endpoint, auth=STATION)["url"]
    grant_id = bar.get(C + "/sources/SRC-1/grants", auth=bar.manager)["items"][0]["grant_id"]
    bar.admin(
        "POST",
        "/grants/" + grant_id + "/revoke",
        dict(expected_revision=1, reason="Документ отозван"),
    )
    bar.get(fresh, auth=STATION, status=403)
    bar.post(endpoint, auth=STATION, status=403)


def test_interrupted_install_resumes_verified_files(bar, monkeypatch):
    manifest, dest = fixture(bar)
    # Force repair from cloud using the same index. Power loss during second transfer.
    (dest / "minus").write_bytes(b"damaged")
    received = []
    real = install.download

    async def download(client, base, key, rev, file):
        received.append(file["role"])
        if len(received) == 2:
            raise httpx.ReadError("offline")
        return await real(client, base, key, rev, file)

    monkeypatch.setattr(install, "download", download)
    bar.sync()
    bar.get(CATALOG + "/DEMO-1", status=404)
    stage = dest.with_name(".staging-" + dest.name)
    assert (stage / manifest["files"][0]["role"]).is_file()
    assert (dest / "minus").read_bytes() == b"damaged"
    bar.app.state.sync.verified.clear()
    bar.sync()
    assert not stage.exists()
    assert received == ["minus", "captions", "captions"]
    assert bar.get(CATALOG + "/DEMO-1")["version_id"] == "DEMO-1"
    with tx(bar.station, read=True) as db:
        assert db.value("SELECT state FROM install_journal WHERE version_id='DEMO-1'") == "verified"
        assert db.value("SELECT COUNT(*) FROM install_files WHERE version_id='DEMO-1'") == 2


def test_repackage_during_unacknowledged_live_performance(bar, monkeypatch):
    _, old = fixture(bar)
    bar.poll()
    bar.command("CALL")
    bar.command("START")
    bar.event("STARTED", bar.poll()[0])
    path = "/versions/DEMO-1/manifests"
    cmd = dict(expected_revision=1, manifest_rev="m2")
    key = uid()
    selected = bar.admin("POST", path, cmd, key=key)
    assert selected["revision"] == 2
    assert selected == bar.admin("POST", path, cmd, key=key)
    bar.admin("POST", path, cmd, status=409, code="STALE")
    assert len(bar.get(C + path, auth=bar.manager)["items"]) == 2
    real = install.download

    async def down(client, base, key, rev, file):
        if rev == "m2" and file["role"] == "captions":
            raise httpx.ReadError("outage")
        return await real(client, base, key, rev, file)

    monkeypatch.setattr(install, "download", down)
    bar.sync()
    bar.get(CATALOG + "/DEMO-1", status=404)
    assert (old / "minus").is_file()
    assert bar.state()["manifest_rev"] == "m1" and bar.state()["state"] == "playing"
    assert (
        bar.get(L + "/player/channels/HALL/captions/" + bar.state()["session_id"])["version_id"]
        == "DEMO-1"
    )
    monkeypatch.setattr(install, "download", real)
    bar.sync()
    assert bar.state()["manifest_rev"] == "m1"
    bar.get(CATALOG + "/DEMO-1")
    bar.event("ENDED", position_ms=bar.state()["duration_ms"])
    bar.sync()
    report = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
    assert report["totals"]["starts"] == 1 and report["performances"][0]["manifest_rev"] == "m1"
    assert report["performances"][0]["manifest_created_at"]
    bar.admin("POST", path, dict(expected_revision=2, manifest_rev="m1"))
    bar.sync()
    with tx(bar.station, read=True) as db:
        assert db.value("SELECT COUNT(*) FROM installations WHERE version_id='DEMO-1'") == 2
        assert get_version(db, "DEMO-1")["installed_rev"] == "m1"


def test_repair_does_not_remove_active_directory(bar):
    _, dest = fixture(bar)
    bar.poll()
    bar.preview("DEMO-1")
    (dest / "minus").write_bytes(b"damaged")
    bar.sync()
    with tx(bar.station, read=True) as db:
        assert get_version(db, "DEMO-1")["detail"] == "PACKAGE_PINNED"
    assert (dest / "minus").read_bytes() == b"damaged"
    bar.event("ENDED", channel="PREVIEW", position_ms=bar.state("PREVIEW")["duration_ms"])
    bar.sync()
    assert (dest / "minus").read_bytes() != b"damaged"


def test_slow_download_does_not_delay_revocation_or_queue_events(bar, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    sync = bar.app.state.sync
    _, dest = fixture(bar)
    (dest / "minus").write_bytes(b"damage")
    started = Event()
    finish = Event()
    real = install.download
    fetched = []

    async def slow(client, base, key, rev, file):
        data = await real(client, base, key, rev, file)
        fetched.append(file["role"])
        started.set()
        assert finish.wait(timeout=15)
        return data

    monkeypatch.setattr(install, "download", slow)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(sync.sync, True)
        assert started.wait(timeout=10)
        try:
            bar.post(
                S + "/requests",
                dict(submit_key=uid(), version_id="DEMO-2", purpose="guest", table_ref="03"),
            )
            grant_id = bar.get(C + "/sources/SRC-1/grants", auth=bar.manager)["items"][0][
                "grant_id"
            ]
            bar.admin(
                "POST",
                "/grants/" + grant_id + "/revoke",
                dict(reason="terminated", expected_revision=1),
            )
            sync.last_pull = 0
            assert sync.refresh_if_busy()
            assert not sync.refresh_if_busy()
            assert bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)["totals"]["orders"] == 4
            bar.get(CATALOG + "/DEMO-1", status=404)
        finally:
            finish.set()
        assert future.result()
        assert fetched == ["minus"] and (dest / "minus").read_bytes() == b"damage"
