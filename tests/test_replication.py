"""SA-20. Out-of-order delivery, semantic conflict, recovery and browser journal."""

import json

import pytest
from conftest import STATION, C, D, L, P

from bis.cloud.events import resolve_event
from bis.common import Problem, now, uid
from bis.db import tx


def play(bar):
    bar.poll()
    bar.command("CALL")
    bar.command("START")
    bar.event("STARTED", bar.poll()[0])
    bar.event("ENDED", position_ms=bar.state()["duration_ms"])
    with tx(bar.station, read=True) as db:
        return [
            json.loads(row["payload"])
            for row in db.rows("SELECT payload FROM outbox WHERE seq>4 ORDER BY seq")
        ]


def batch(bar, events, **kwargs):
    return bar.post(
        C + "/station-events/batches",
        dict(schema_version="1.0", station_id="ST1", events=events),
        auth=STATION,
        **kwargs,
    )


def cursor(bar):
    return bar.get(C + "/stations/ST1/event-cursor", auth=STATION)


def test_late_delivery_ack_loss_and_old_shift(bar):
    call, dispatch, start, end = play(bar)
    result = batch(bar, [call, start, end])
    assert result["ack_seq"] == 5 and result["missing_ranges"] == [[6, 6]]
    assert batch(bar, [dispatch, start, end])["ack_seq"] == 8
    with tx(bar.cloud, read=True) as db:
        at = db.value("SELECT received_at FROM inbox WHERE seq=7")
    assert batch(bar, [call, dispatch, start, end])["ack_seq"] == 8
    bar.sync()
    assert bar.get(L + "/status")["pending_events"] == 0
    with tx(bar.cloud, read=True) as db:
        assert db.value("SELECT received_at FROM inbox WHERE seq=7") == at
        assert db.value("SELECT COUNT(*) FROM performance_projection") == 1
    bar.command("CANCEL", "RQ-14")
    bar.command("CANCEL", "RQ-15")
    bar.command("CLOSE_SHIFT", None, keep_skipped_ids=[])
    with tx(bar.station, read=True) as db:
        tail = [
            json.loads(r["payload"])
            for r in db.rows("SELECT payload FROM outbox WHERE seq>8 ORDER BY seq")
        ]
    later = dict(
        type="shift.opened",
        entity_id="S2",
        shift_id="S2",
        queue_rev=0,
        room_id="R1",
        seq=12,
        event_id=uid(),
        station_id="ST1",
        occurred_at=now(),
    )
    assert batch(bar, [later])["missing_ranges"] == [[9, 11]]
    assert batch(bar, tail)["ack_seq"] == 12
    a = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
    b = bar.get(C + "/reports/shifts/S2", auth=bar.manager)
    assert a["complete"] and len(a["performances"]) == 1
    assert a["performances"][0]["outcome"] == "ended" and not b["performances"]


def test_reconcile_manifest_dispute_does_not_destroy_original_or_reopen_duplicate(bar):
    call, dispatch, start, end = play(bar)
    mistaken = dict(start, manifest_rev="m2")
    assert batch(bar, [call, mistaken])["missing_ranges"] == [[6, 6]]
    r = batch(bar, [dispatch], status=409, code="EVENT_CONFLICT")
    assert r["ack_seq"] == 6 and r["conflict"]["seq"] == 7
    conflict = r["conflict"]["conflict_id"]
    assert batch(bar, [dispatch], status=409)["conflict"] == r["conflict"]
    bar.sync()
    assert bar.get(L + "/status")["conflict_id"] == conflict
    with pytest.raises(Problem, match="EVIDENCE_REQUIRED"):
        resolve_event(bar.cloud, "ST1", conflict, "res-1", start, "")
    with pytest.raises(Problem, match="INVALID_RESOLUTION"):
        resolve_event(bar.cloud, "ST1", conflict, "res-1", mistaken, "Проверка", "sound")
    result = resolve_event(
        bar.cloud, "ST1", conflict, "res-1", start, "Сверено по квитанции", "sound"
    )
    assert result["ack_seq"] == 8
    assert cursor(bar)["conflict"] == dict(conflict_id=conflict, seq=7, state="resolved")
    assert result == resolve_event(
        bar.cloud, "ST1", conflict, "res-1", start, "Сверено по квитанции", "sound"
    )
    with pytest.raises(Problem, match="KEY_CONFLICT"):
        resolve_event(
            bar.cloud, "ST1", conflict, "res-1", mistaken, "Сверено по квитанции", "sound"
        )
    assert batch(bar, [mistaken, end])["ack_seq"] == 8
    assert batch(bar, [start, end])["ack_seq"] == 8
    bar.sync()
    state = bar.get(L + "/status")
    assert state["ack_seq"] == 8 and not state["conflict_id"]
    with tx(bar.cloud, read=True) as db:
        assert json.loads(db.value("SELECT payload FROM inbox WHERE seq=7"))["manifest_rev"] == "m2"
        assert json.loads(db.value("SELECT selected_event FROM event_choices WHERE seq=7")) == start
        assert db.value("SELECT operator FROM event_decisions") == "sound"
        assert db.value("SELECT manifest_rev FROM performance_projection") == "m1"
    unknown = dict(start, manifest_rev="m3")
    newer = batch(bar, [unknown], status=409)
    assert newer["ack_seq"] == 8 and newer["conflict"]["conflict_id"] != conflict
    new_id = newer["conflict"]["conflict_id"]
    with pytest.raises(Problem, match="IMMUTABLE_HISTORY"):
        resolve_event(bar.cloud, "ST1", new_id, "res-2", unknown, "Проверка")
    assert resolve_event(bar.cloud, "ST1", new_id, "res-2", start, "Проверка")["ack_seq"] == 8


def test_structural_rejection_is_atomic_and_private(bar):
    call, dispatch, start, end = play(bar)
    batch(bar, [call, dict(dispatch, room_id="foreign")], status=403)
    batch(bar, [call, dict(dispatch, seq=True)], status=422)
    batch(bar, [call, dict(dispatch, table_ref="03")], status=422)
    batch(bar, [call, dict(dispatch, dispatch_attempt=0)], status=422)
    batch(bar, [dispatch, call], status=422)
    event = dict(
        type="search.no_results",
        entity_id="search1",
        shift_id="SH-DEMO",
        scope="all",
        field="title",
        result_count=0,
        room_id="R1",
        seq=6,
        event_id=uid(),
        station_id="ST1",
        occurred_at=now(),
    )
    batch(bar, [call, dict(event, q="частный запрос")], status=422)
    assert cursor(bar)["ack_seq"] == 4
    with tx(bar.cloud, read=True) as db:
        assert db.value("SELECT COUNT(*) FROM inbox") == 4


def test_reused_event_id_requires_the_actual_missing_event_and_operator(bar):
    call, dispatch, start, end = play(bar)
    collision = dict(dispatch, event_id=call["event_id"])
    r = batch(bar, [call, collision], status=409)
    assert r["ack_seq"] == 5
    conflict = r["conflict"]["conflict_id"]
    with pytest.raises(Problem, match="EVENT_MISMATCH"):
        resolve_event(bar.cloud, "ST1", conflict, "proof", dispatch, "Сверено")
    batch(bar, [dispatch, start, end], status=409)
    assert resolve_event(bar.cloud, "ST1", conflict, "proof", dispatch, "Сверено")["ack_seq"] == 8
    assert batch(bar, [collision])["ack_seq"] == 8


def test_driver_replays_journal_after_lost_ack_without_redispatch(bar):
    bar.poll()
    bar.command("CALL")
    bar.command("START")
    cmd = bar.poll()[0]
    state = bar.state()
    event = dict(
        event_id=uid(),
        session_id=state["session_id"],
        seq=1,
        type="STARTED",
        position_ms=12,
        at=now(),
        channel="HALL",
        command_id=cmd["command_id"],
    )
    bar.post(D + "/events", event, auth=bar.driver)
    journal = dict(
        events=[
            event,
            dict(event, event_id=uid(), seq=2, type="INTERRUPTED", position_ms=60, command_id=None),
        ]
    )
    bar.post(D + "/reconcile", journal, auth=bar.driver, status=409, code="DRIVER_BUSY")
    with tx(bar.station) as db:
        db.run("UPDATE driver SET seen_at=:time", time=now(-10))
    bar.post(
        D + "/reconcile",
        journal,
        auth={**bar.driver, "x-driver-id": "another-browser-device"},
        status=409,
        code="DRIVER_CHANGED",
    )
    result = bar.post(D + "/reconcile", journal, auth=bar.driver)
    assert result["acknowledged"] == [x["event_id"] for x in journal["events"]]
    assert result == bar.post(D + "/reconcile", journal, auth=bar.driver)
    assert bar.poll() == []
    assert len(bar.get(P + "/channels/HALL/events/" + state["session_id"])["items"]) == 2
    with tx(bar.station, read=True) as db:
        assert db.value("SELECT COUNT(*) FROM performances") == 1
    bar.sync()
    report = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
    assert report["totals"]["starts"] == 1 and report["totals"]["interrupted"] == 1
