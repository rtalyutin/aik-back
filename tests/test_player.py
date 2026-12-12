from conftest import C, D, L, P, S

from bis.common import now, uid
from bis.db import tx


def playing(bar):
    bar.poll()
    bar.command("CALL")
    receipt = bar.command("START", status=202)
    command = bar.poll()[0]
    bar.event("STARTED", command)
    return receipt, command


def test_simultaneous_channels_and_loss_of_private_output(bar):
    receipt, _ = playing(bar)
    hall = bar.state()
    assert hall["state"] == "playing" and hall["launch_id"] == receipt["launch_id"]
    bar.event("POSITION", position_ms=24000)
    assert bar.state()["channel_rev"] == hall["channel_rev"]
    token = bar.preview()
    baseline = bar.queue()
    for op, args, event in (("SET_KEY", {"semitones": 2}, "SETTINGS"), ("PAUSE", {}, "PAUSED")):
        r = bar.change(op, "PREVIEW", **args)
        assert r["outcome"] == "pending"
        cmd = bar.poll()[0]
        assert cmd["channel"] == "PREVIEW" and not cmd["launch_id"]
        bar.event(event, cmd)
        ack = bar.get(P + "/commands/" + r["command_id"])
        assert ack["outcome"] == "applied"
        if args:
            assert ack["applied_value"] == 2
    private = bar.state("PREVIEW")
    assert private["semitones"] == 2 and private["state"] == "paused"
    assert private["session_id"] == token["preview_session_id"]
    bar.event("OUTPUT_LOST", channel="PREVIEW")
    bar.poll(preview=False)
    assert not bar.state("PREVIEW")["output_ready"]
    assert bar.poll() == []
    assert bar.queue() == baseline
    assert bar.state()["position_ms"] == 24000 and bar.state()["semitones"] == 0
    assert bar.state()["state"] == "playing" and bar.state("PREVIEW")["state"] != "playing"
    bar.sync()
    assert bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)["totals"]["starts"] == 1


def test_confirmed_start_and_delivery_are_distinct_retry_safe(bar):
    bar.poll()
    bar.command("CALL")
    receipt = bar.command("START", status=202, command_id="launch")
    assert bar.queue()["called"]["request_id"] == "RQ-13" and bar.queue()["playing"] is None
    assert bar.get(S + "/receipts/command/launch") == receipt
    key = receipt["launch_id"]
    launch = S + "/launches/" + key
    assert not bar.get(launch)["performance_id"]
    current = bar.poll()[0]
    assert not bar.poll()
    bar.command("START", status=409, code="START_UNRESOLVED")
    bar.command("CLOSE_SHIFT", None, keep_skipped_ids=[], status=409, code="START_UNRESOLVED")
    bar.event("NOT_ACCEPTED", current, reason="AUDIO_CONTEXT")
    bar.command("START", status=409, code="ATTEMPT_MISMATCH")
    assert bar.get(launch)["state"] == "not_accepted"
    retry = bar.command("RETRY_START", launch_id=key, status=202)
    assert retry["launch_id"] == key
    new = bar.poll()[0]
    assert new["session_id"] != current["session_id"]
    bar.event(
        "STARTED", current, status=409, code="SESSION_CHANGED", session_id=current["session_id"]
    )
    t = now()
    args = dict(event_id="event1", at=t, seq=1)
    bar.event("STARTED", new, **args)
    assert bar.get(launch)["dispatch_attempt"] == 2
    rev = bar.queue()["queue_rev"]
    bar.event("STARTED", new, **args)
    assert bar.queue()["queue_rev"] == rev
    assert bar.get(launch)["performance_id"]
    bar.event("STARTED", new, position_ms=99, **args, status=409, code="KEY_CONFLICT")
    bar.sync()
    report = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
    assert not report["cursor"].get("conflict")
    assert len(report["performances"]) == 1


def test_pause_seek_session_fence_replay_and_normal_end(bar):
    receipt, cmd = playing(bar)
    old = bar.state()
    bar.command("CLOSE_SHIFT", None, keep_skipped_ids=[], status=409, code="ACTIVE_PERFORMANCE")
    bar.change("RESUME", status=409)
    bar.change("SEEK", position_ms=old["duration_ms"], status=422)
    bar.change("SET_GAIN", gain=1.5, status=422)
    bar.change("SET_KEY", semitones=0.5, status=422)
    bar.change("SET_TEMPO", rate=0, status=422)
    bar.event("POSITION", seq=3, status=409, code="EVENT_GAP")
    for op, params, expected in (
        ("PAUSE", {}, "PAUSED"),
        ("SEEK", {"position_ms": 0}, "POSITION"),
        ("RESUME", {}, "RESUMED"),
        ("SET_TEMPO", {"rate": 0.95}, "SETTINGS"),
    ):
        bar.change(op, **params)
        bar.change("STOP", status=409)
        bar.event(expected, bar.poll()[0], position_ms=params.get("position_ms", 1533))
        assert bar.state()["session_id"] == cmd["session_id"]
        if op == "SEEK":
            assert bar.state()["position_ms"] == 0
    bar.event("ENDED", position_ms=old["duration_ms"])
    assert bar.queue()["playing"] is None
    bar.command("REPLAY", previous_launch_id="wrong", before_request_id=None, status=409)
    bar.command("REPLAY", previous_launch_id=receipt["launch_id"], before_request_id="RQ-14")
    assert bar.queue()["waiting"][0]["request_id"] == "RQ-13"
    again, _ = playing(bar)
    assert again["launch_id"] != receipt["launch_id"]
    current = bar.state()
    bar.event("POSITION", session_id=cmd["session_id"], status=409, code="SESSION_CHANGED")
    bar.post(
        P + "/channels/HALL/commands",
        dict(
            command_id=uid(),
            session_id=cmd["session_id"],
            expected_rev=old["channel_rev"],
            op="STOP",
            args={},
        ),
        status=409,
        code="STALE_SESSION",
    )
    assert bar.state() == current
    bar.change("STOP")
    bar.event("INTERRUPTED", bar.poll()[0])
    bar.sync()
    data = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
    assert data["totals"]["served"] == 1 and data["totals"]["starts"] == 2
    assert data["totals"]["interrupted"] == 1 and data["totals"]["orders"] == 3


def test_privacy_and_output_verification(bar):
    bar.post(D + "/poll", dict(hall=True, preview=True), status=403, code="DRIVER_ACCESS")
    bar.poll(preview=False)
    info = {"probe_id": "bad", "version_id": "DEMO-2", "manifest_rev": "m1"}
    assert bar.post(L + "/preview/probes", info)["reason"] == "PREVIEW_OUTPUT"
    bar.poll()
    bar.post(L + "/preview/starts", dict(info, command_id="p1"), status=409, code="PROBE_REQUIRED")
    probe = bar.probe()
    bar.post(
        L + "/preview/starts",
        dict(probe, version_id="DEMO-1", command_id="p2"),
        status=409,
        code="PROBE_REQUIRED",
    )
    good = dict(probe, command_id="p3")
    result = bar.post(L + "/preview/starts", good, status=202)
    assert result == bar.post(L + "/preview/starts", good, status=202)
    first = bar.poll()[0]
    other = {**bar.driver, "x-driver-id": "another-browser-tab"}
    bar.post(D + "/poll", dict(hall=True, preview=True), auth=other, status=409, code="DRIVER_BUSY")
    audio = D + "/audio/PREVIEW/" + first["session_id"]
    denied = bar.client.get(audio, headers=other)
    assert denied.status_code == 409 and denied.json()["code"] == "DRIVER_CHANGED"
    assert bar.client.get(audio, headers=bar.driver).headers["content-type"] == "audio/mpeg"
    bar.event("STARTED", first)
    assert bar.state()["session_id"] is None
    assert bar.post(L + "/preview/starts", good, status=200)["outcome"] == "applied"
    bar.get(P + "/channels/HALL/captions/" + first["session_id"], status=404)


def test_background_stops_before_public_dispatch(bar):
    bar.poll()
    initial = bar.get(P + "/background")
    body = dict(command_id="bg", expected_rev=initial["revision"], enabled=True, source_id="DEMO-1")
    assert bar.call("PUT", P + "/background", body)["enabled"]
    bar.preview()
    assert bar.get(P + "/background")["enabled"]
    bar.command("CALL")
    bar.command("START")
    assert not bar.get(P + "/background")["enabled"]
    assert bar.client.get(D + "/audio/BACKGROUND/DEMO-1", headers=bar.driver).status_code != 200
    bar.call(
        "PUT",
        P + "/background",
        {**body, "command_id": uid(), "expected_rev": bar.get(P + "/background")["revision"]},
        status=409,
        code="CHANNEL_BUSY",
    )


def test_abandoned_driver_does_not_repeat_audio(bar):
    playing(bar)
    with tx(bar.station) as db:
        db.run("UPDATE driver SET seen_at=:t", t=now(-10))
    other = {**bar.driver, "x-driver-id": "next-browser-audio"}
    bar.post(
        D + "/poll",
        dict(hall=True, preview=False),
        auth=other,
        status=409,
        code="RECONCILE_REQUIRED",
    )
    current = bar.state()
    assert current["state"] == "unknown"
    bar.post(
        P + "/channels/HALL/recover",
        dict(
            session_id=current["session_id"],
            expected_rev=current["channel_rev"],
            result="interrupted",
            evidence="Old output isolated at mixer",
        ),
        auth=other,
    )
    assert not bar.queue()["playing"]
    assert bar.queue()["history"][0]["state"] == "interrupted"
    assert not bar.post(D + "/poll", dict(hall=True, preview=False), auth=other)["commands"]
    bar.sync()
    r = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
    assert r["totals"]["interrupted"] == 1 and r["performances"][0]["ended_at"] is None
