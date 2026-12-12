"""Opt-in release check against built Compose images, always in fresh private projects.

Run from aik-back with python -m pytest -q tests/verify_stack.py. The regular
unit/integration suite does not need Docker or a checkout of aik-front.
"""

import json
import os
import secrets
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from bis.common import now, uid
from bis.demo import generate, sample_captions
from bis.media import duration_ms
from bis.rights import STARTER

ROOT = Path(__file__).resolve().parents[1]
C = "/cloud/v1"
L = "/local/v1"
DRIVER = L + "/player/driver"


@pytest.fixture(params=[0, 1800], ids=["online-required", "offline-enabled"])
def stack(request):
    project = uid("bis-qa-")
    # Use only the image tags from the invoking project. Never inherit provider
    # credentials, external storage, published ports, .env or Compose overrides.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("COMPOSE_", "BIS_", "POSTGRES_"))
        or k in {"BIS_IMAGE", "BIS_WEB_IMAGE"}
    }
    env.update(
        POSTGRES_PASSWORD=secrets.token_hex(32),
        BIS_DRIVER_KEY=secrets.token_hex(32),
        BIS_STATION_KEY=secrets.token_hex(32),
        BIS_WEB_PORT="0",
        BIS_WEB_BIND="127.0.0.1",
        BIS_SYNC_SECONDS="2",
        BIS_SECURE_COOKIES="false",  # loopback, HTTP only
    )
    if request.param:  # exercise the actual Compose default in the first test
        env["BIS_OFFLINE_SECONDS"] = str(request.param)

    def compose(*args, password=None):
        result = subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                os.devnull,
                "-p",
                project,
                "-f",
                "docker-compose.yml",
                *args,
            ],
            cwd=ROOT,
            env=env,
            check=True,
            timeout=180,
            capture_output=True,
            text=True,
            input=password + "\n" if password else None,
        )
        return result.stdout.strip()

    try:
        compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "150")
        endpoint = compose("port", "web", "8080")
        assert endpoint.startswith("127.0.0.1:")
        password = secrets.token_hex(24)
        compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "bootstrap",
            "bootstrap",
            "--venue",
            "QA",
            "--name",
            "Проверка",
            "--room-name",
            "Зал",
            "--territory",
            "RU",
            "--time-zone",
            "Europe/Moscow",
            "--login",
            "manager",
            password=password,
        )
        device = json.loads(compose("exec", "-T", "station", "python", "-m", "bis", "station-info"))
        assert set(device) == {"station_id", "room_id", "key_sha256"}
        with httpx.Client(
            base_url="http://" + endpoint,
            headers={"X-BIS-View": "console"},
            timeout=20,
            trust_env=False,
        ) as client:
            yield client, compose, device, password, env["BIS_DRIVER_KEY"], request.param
    finally:
        # The unique project owns only throwaway test volumes.
        compose("down", "--volumes", "--timeout", "10")


def wait_for(fn):
    end = time.monotonic() + 60
    while time.monotonic() < end:
        value = fn()
        if value:
            return value
        time.sleep(0.5)
    pytest.fail(f"Timed out waiting for {fn.__name__}")


def staff(client, device, password):
    def login(name):
        response = client.post(C + "/auth/login", json=dict(login=name, password=password))
        bearer = response.raise_for_status().json()["access_token"]
        return {"Authorization": "Bearer " + bearer}

    manager = login("manager")

    def post(path, body):
        return (
            client.post(C + path, json=body, headers={**manager, "Idempotency-Key": uid()})
            .raise_for_status()
            .json()
        )

    post("/stations/bind", dict(**device, reason="Временный стенд"))
    invite = post(
        "/staff-invitations",
        dict(
            expected_revision=0,
            staff_ref="speaker",
            role="host",
            room_id="R1",
            expires_at=now(3600),
        ),
    )
    client.post(
        C + "/auth/accept-invitation",
        json=dict(invite_token=invite["invite_token"], display_name="Ведущий", password=password),
    ).raise_for_status()
    host = login("speaker")
    client.cookies.clear()  # keep staff authorizations separate, accept only guest cookies below
    return manager, host, post


def supply(client, manager, post):
    audio = generate(0, 180)
    data = sample_captions(0, "SUPPLY-1", duration_ms(audio))
    source = post(
        "/sources",
        dict(
            expected_revision=0,
            room_id="R1",
            kind="supplier_package",
            supplier_item_id=data["version_id"],
            origin_ref="QA",
            source_revision="1",
            recording="Проверка — Тестовая запись · Инструментал",
        ),
    )["source_id"]
    post(
        "/sources/" + source + "/grants",
        dict(
            expected_revision=0,
            room_id="R1",
            territory="RU",
            valid_from=now(-60),
            valid_until=now(7200),
            operations=sorted(STARTER),
            evidence_ref="Синтезировано только для теста",
            verification_state="confirmed",
        ),
    )
    client.post(
        C + "/sources/" + source + "/supply",
        headers={**manager, "Idempotency-Key": uid()},
        files={
            "minus": ("minus.mp3", audio),
            "captions": ("captions.json", json.dumps(data).encode()),
        },
    ).raise_for_status()
    (version,) = client.get(C + "/versions", headers=manager).raise_for_status().json()["items"]
    client.put(
        C + "/rooms/R1/versions/" + version["version_id"] + "/assignment",
        headers={**manager, "Idempotency-Key": uid()},
        json=dict(
            expected_revision=version["assignment_rev"],
            manifest_rev=version["manifest_rev"],
            mode="repertoire",
        ),
    ).raise_for_status()
    return version["version_id"], audio


def test_wan_and_replay(stack):
    client, compose, device, password, key, window = stack
    assert client.get("/health").raise_for_status().json()["demo"] is False
    assert client.post(C + "/auth/demo", json={"role": "host"}).status_code == 404
    manager, host, post = staff(client, device, password)
    version, audio = supply(client, manager, post)
    driver = {**host, "X-Driver-ID": uid(), "X-Driver-Key": key}

    def status():
        return client.get(L + "/status", headers=host)

    def installed():
        result = status()
        if result.status_code in (401, 403, 503):
            return False
        info = result.raise_for_status().json()
        assert info["offline_seconds"] == window
        return any(
            p["version_id"] == version
            and p["installation"] == "verified"
            and p["mode"] == "repertoire"
            for p in info["packages"]
        )

    def flushed():
        result = status()
        if result.status_code == 403 and result.json()["code"] == "SNAPSHOT_EXPIRED":
            return False
        info = result.raise_for_status().json()
        return info if not info["offline"] and not info["pending_events"] else None

    def local(path, body=None, *, auth=host):
        result = client.request("GET" if body is None else "POST", path, headers=auth, json=body)
        return result.raise_for_status().json()

    wait_for(installed)
    shift = local(L + "/shifts", {"command_id": uid()})["shift_id"]
    prefix = L + "/shifts/" + shift

    def order():
        qr = local(prefix + "/invitation")["qr_token"]
        guest = local(L + "/guest/sessions", {"qr_token": qr}, auth={})
        context = {"X-Guest-Context": guest["context_id"]}
        body = dict(version_id=version, table_ref="23", submit_key=uid())
        receipt = local(L + "/guest/requests", body, auth=context)
        assert receipt == local(L + "/guest/requests", body, auth=context)
        return receipt["request_id"]

    def command(kind, request_id, rev):
        return dict(command_id=uid(), type=kind, request_id=request_id, base_rev=rev)

    def offline():
        response = status()
        if window:
            return response.raise_for_status().json()["last_error"] == "CLOUD_UNAVAILABLE"
        return response.status_code == 403 and response.json()["code"] == "SNAPSHOT_EXPIRED"

    if not window:
        request_id = order()
        queue = local(prefix + "/queue")
    before = wait_for(flushed)
    pending = 0
    compose("stop", "cloud")
    wait_for(offline)
    if not window:
        result = client.post(
            prefix + "/commands", headers=host, json=command("CALL", request_id, queue["queue_rev"])
        )
        assert result.status_code == 403 and result.json()["code"] == "SNAPSHOT_EXPIRED"
    else:
        request_id = order()
        poll = dict(hall=True, preview=False)
        local(DRIVER + "/poll", poll, auth=driver)
        for action in ("CALL", "START"):
            rev = local(prefix + "/queue")["queue_rev"]
            launch = local(prefix + "/commands", command(action, request_id, rev))
        (message,) = local(DRIVER + "/poll", poll, auth=driver)["commands"]
        session = message["session_id"]
        served = client.get(DRIVER + "/audio/HALL/" + session, headers=driver)
        assert served.raise_for_status().content == audio
        common = dict(channel="HALL", session_id=session)
        local(
            DRIVER + "/events",
            dict(
                **common,
                event_id=uid(),
                type="STARTED",
                seq=1,
                at=now(),
                position_ms=0,
                command_id=message["command_id"],
            ),
            auth=driver,
        )
        assert local(prefix + "/queue")["playing"]["request_id"] == request_id
        duration = local(L + "/player/channels/HALL")["duration_ms"]
        local(
            DRIVER + "/events",
            dict(**common, event_id=uid(), type="ENDED", seq=2, at=now(), position_ms=duration),
            auth=driver,
        )
        assert local(prefix + "/queue")["playing"] is None
        delayed = local(L + "/status")
        pending = delayed["pending_events"]
        assert pending == 5 and delayed["ack_seq"] == before["ack_seq"]

    compose("start", "cloud")
    after = wait_for(flushed)
    assert after["ack_seq"] == before["ack_seq"] + pending
    report = client.get(C + "/reports/shifts/" + shift, headers=manager).raise_for_status().json()
    if window:
        (performance,) = report["performances"]
        assert performance["launch_id"] == launch["launch_id"] and performance["outcome"] == "ended"
    else:
        restored = local(prefix + "/queue")
        assert (
            restored["queue_rev"] == queue["queue_rev"] and restored["waiting"] == queue["waiting"]
        )
        assert report["performances"] == []
