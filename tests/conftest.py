"""Isolated API tests. All demo data is produced from the local synthetic fixture."""

import os
import shutil
import uuid
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from bis.app import create_app
from bis.common import now, uid
from bis.config import Settings
from bis.db import migrate, tx
from bis.demo import seed_cloud, seed_shift

C = "/cloud/v1"
L = "/local/v1"
S = L + "/shifts/SH-DEMO"
P = L + "/player"
D = P + "/driver"
DEVICE = {"x-driver-id": "test-browser-audio"}
STATION = {"Authorization": "Bearer demo-only-station"}


def settings(data, **kwargs):
    # Never read the operator's production accounts or object bucket during tests.
    return Settings(
        _env_file=None,
        **dict(
            dict(
                data=data,
                mode="combined",
                demo=True,
                worker=False,
                station_id="ST1",
                station_key="",
                driver_key="",
                room_id="R1",
                lalal_key="",
                assembly_key="",
                static=None,
                cloud_url=None,
                s3_bucket="",
                upstream=None,
                registry_url=None,
                offline_seconds=86400,
            ),
            **kwargs,
        ),
    )


def closed(app):
    app.state.providers.client.close()
    app.state.cloud.dispose()
    app.state.station.dispose()


def populate(cfg):
    for target in ("station", "cloud"):
        migrate(cfg, target)
    app = create_app(cfg)
    seed_cloud(app)
    assert app.state.sync.sync(True)
    seed_shift(app)
    assert app.state.sync.sync(True)
    return app


@pytest.fixture(scope="session")
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp("template")
    app = populate(settings(path))
    closed(app)
    return path


class Venue:
    def __init__(self, app):
        self.app = app
        self.client = TestClient(app)
        self.cloud = app.state.cloud
        self.station = app.state.station
        self.cfg = app.state.cfg
        self.manager = self.login("manager")
        self.engineer = self.login("sound_engineer")
        self.host = self.login("host")
        self.driver = {**self.host, **DEVICE}
        self.sync()

    def login(self, role):
        data = self.post(C + "/auth/demo", {"role": role}, auth={})
        return {"Authorization": "Bearer " + data["access_token"]}

    def call(
        self, method, path, body=None, *, auth=None, status=None, code=None, key=None, **kwargs
    ):
        headers = dict(self.host if auth is None else auth)
        if key:
            headers["Idempotency-Key"] = key
        r = self.client.request(method, path, headers=headers, json=body, **kwargs)
        assert r.status_code == status if status else r.is_success, (
            method,
            path,
            r.status_code,
            r.text[:350],
        )
        if r.status_code == 204:
            return None
        value = r.json()
        if code:
            assert value["code"] == code, value
        return value

    def get(self, path, **kwargs):
        return self.call("GET", path, **kwargs)

    def post(self, path, body=None, **kwargs):
        return self.call("POST", path, body, **kwargs)

    def admin(self, method, path, body, **kwargs):
        return self.call(
            method, C + path, body, auth=self.manager, key=kwargs.pop("key", uid()), **kwargs
        )

    def sync(self):
        assert self.app.state.sync.sync(force=True)

    def queue(self):
        return self.get(S + "/queue")

    def command(self, kind, request="RQ-13", *, status=None, code=None, **kwargs):
        data = dict(type=kind, command_id=uid(), base_rev=self.queue()["queue_rev"])
        if request:
            data["request_id"] = request
        data.update(kwargs)
        return self.post(S + "/commands", data, status=status, code=code)

    def poll(self, hall=True, preview=True, **kwargs):
        return self.post(D + "/poll", dict(hall=hall, preview=preview), auth=self.driver, **kwargs)[
            "commands"
        ]

    def state(self, channel="HALL"):
        return self.get(P + "/channels/" + channel, auth={**self.host, "x-bis-view": "console"})

    def event(self, kind, cmd=None, *, channel="HALL", status=None, code=None, **kwargs):
        if cmd:
            channel = cmd["channel"]
        current = self.state(channel)
        body = dict(
            event_id=uid(),
            type=kind,
            seq=current["last_event_seq"] + 1,
            at=now(),
            position_ms=25,
            session_id=current["session_id"],
            channel=channel,
        )
        if cmd:
            body["command_id"] = cmd["command_id"]
        body.update(kwargs)
        return self.post(D + "/events", body, auth=self.driver, status=status, code=code)

    def change(self, op, channel="HALL", status=202, **args):
        p = self.state(channel)
        return self.post(
            P + "/channels/" + channel + "/commands",
            dict(
                command_id=uid(),
                session_id=p["session_id"],
                expected_rev=p["channel_rev"],
                op=op,
                args=args,
            ),
            status=status,
        )

    def probe(self, version="DEMO-2"):
        body = dict(probe_id=uid(), version_id=version, manifest_rev="m1")
        result = self.post(L + "/preview/probes", body)
        assert result["ready"], result
        return body

    def preview(self, version="DEMO-2"):
        result = self.post(
            L + "/preview/starts", dict(self.probe(version), command_id=uid()), status=202
        )
        self.event("STARTED", self.poll()[0])
        return result

    def upload(self, *, source="SRC-4", data=None, room="R1", key=None, auth=None, **kwargs):
        if data is None:
            data = (self.cfg.data / "sample.mp3").read_bytes()
        return self.post(
            C + "/jobs",
            files={"file": ("test.mp3", data, "audio/mpeg")},
            data=dict(source_id=source, target_room_id=room),
            key=key or uid(),
            auth=auth,
            **kwargs,
        )

    def tick(self):
        with tx(self.cloud) as db:
            db.run("UPDATE jobs SET next_run=:t", t=now(-10))
        self.app.state.worker.tick()

    def complete(self):
        j = self.upload()
        for _ in range(14):
            self.tick()
            page = self.get(C + j["page_url"])
            if page["state"] == "succeeded":
                return page
        raise AssertionError(page)

    def guest(self):
        token = self.get(S + "/invitation")["qr_token"]
        r = self.post(L + "/guest/sessions", {"qr_token": token}, auth={})
        return {"X-Guest-Context": r["context_id"]}


@contextmanager
def venue(app):
    v = Venue(app)
    try:
        yield v
    finally:
        v.client.close()
        closed(app)


@pytest.fixture
def bar(template, tmp_path):
    path = tmp_path / "test"
    shutil.copytree(template, path)
    with venue(create_app(settings(path))) as service:
        yield service


@pytest.fixture
def postgres(tmp_path):
    dsn = os.environ.get("BIS_TEST_POSTGRES")
    if not dsn:
        pytest.skip("Set BIS_TEST_POSTGRES to a dedicated PostgreSQL test database")
    schema = "bis_test_" + uuid.uuid4().hex
    engine = create_engine(dsn)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE SCHEMA " + schema)
    try:
        url = make_url(dsn).update_query_dict({"options": "-csearch_path=" + schema})
        yield settings(tmp_path, cloud_url=url.render_as_string(hide_password=False))
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
        engine.dispose()
