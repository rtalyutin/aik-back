from concurrent.futures import ThreadPoolExecutor

from conftest import C, L, S

from bis.common import uid
from bis.db import tx


def test_qr_session_submit_once_rotate_and_keep_order(bar):
    assert bar.get(L + "/shifts/current") == {"shift_id": "SH-DEMO", "queue_rev": 3}
    bar.post(L + "/guest/sessions", {"qr_token": "invalid"}, auth={}, status=401, code="QR_INVALID")
    invitation = bar.get(S + "/invitation")
    headers = bar.guest()
    assert headers == bar.guest()
    order = dict(version_id="DEMO-2", submit_key="key1", table_ref="05")
    for value in (None, "", " "):
        bar.post(
            L + "/guest/requests",
            {**order, "table_ref": value},
            auth=headers,
            status=400,
            code="TABLE_REQUIRED",
        )
    bar.post(L + "/guest/requests", {**order, "purpose": "tech_check"}, auth=headers, status=400)
    bar.get(L + "/guest/requests/receipts/key1", auth=headers, status=404, code="RECEIPT_NOT_FOUND")
    r = bar.post(L + "/guest/requests", order, auth=headers, status=201)
    assert set(r) == {"submit_key", "request_id", "result"}
    assert r == bar.post(L + "/guest/requests", order, auth=headers, status=200)
    assert r == bar.get(L + "/guest/requests/receipts/key1", auth=headers)
    bar.post(
        L + "/guest/requests",
        {**order, "table_ref": "06"},
        auth=headers,
        status=409,
        code="KEY_CONFLICT",
    )
    assert bar.get(L + "/guest/tickets/key1", auth=headers) == {
        "request_id": r["request_id"],
        "state": "waiting",
    }
    bar.get(S + "/receipts/submit/key1", status=404, code="RECEIPT_NOT_FOUND")
    rotate = {"command_id": "newqr", "expected_qr_rev": invitation["qr_rev"]}
    new = bar.post(S + "/invitation/rotate", rotate)
    assert new["qr_rev"] == invitation["qr_rev"] + 1
    assert new == bar.post(S + "/invitation/rotate", rotate)
    bar.post(
        S + "/invitation/rotate", {**rotate, "command_id": "staleqr"}, status=409, code="STALE_QR"
    )
    bar.post(L + "/guest/sessions", {"qr_token": invitation["qr_token"]}, auth={}, status=401)
    bar.get(L + "/guest/tickets/key1", auth=headers, status=401)
    bar.get(L + "/guest/tickets/key1", auth=bar.guest(), status=404)
    assert (
        bar.queue()["queue_rev"] == 4
        and bar.queue()["waiting"][-1]["request_id"] == r["request_id"]
    )


def test_concurrent_duplicate_and_new_intent(bar):
    order = dict(version_id="DEMO-1", submit_key="single", purpose="guest", table_ref="02")
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: bar.post(S + "/requests", order), range(5)))
    assert len({r["request_id"] for r in results}) == 1
    assert bar.get(S + "/receipts/submit/single") == results[0]
    assert bar.queue()["queue_rev"] == 4
    second = bar.post(S + "/requests", {**order, "submit_key": "again"})
    assert second["request_id"] != results[0]["request_id"]
    assert bar.queue()["queue_rev"] == 5
    with tx(bar.station, read=True) as db:
        assert db.value("SELECT COUNT(*) FROM outbox") == 6


def test_queue_move_skip_cancel_close_and_new_shift(bar):
    bar.get(S + "/queue?after_rev=3&wait_s=0", status=204)
    bar.get(S + "/queue?after_rev=4", status=409, code="REV_AHEAD")
    bar.get(S + "/queue?after_rev=3&wait_s=1000", status=400)
    bar.command("MOVE", before_request_id="RQ-13", status=409, code="INVALID_ANCHOR")
    same = bar.command("MOVE", before_request_id="RQ-14")
    assert same["new_rev"] == 3 and same["result"] == "unchanged"
    first = bar.command("MOVE", "RQ-15", before_request_id="RQ-13", command_id="move")
    assert first["old_rev"] == 3 and first["new_rev"] == 4
    assert bar.queue()["waiting"][0]["request_id"] == "RQ-15"
    assert first == bar.command(
        "MOVE", "RQ-15", before_request_id="RQ-13", command_id="move", base_rev=3
    )
    bar.command("CANCEL", "RQ-15", base_rev=3, status=409, code="STALE_QUEUE")
    bar.command("CALL", "RQ-15", command_id="move", status=409, code="KEY_CONFLICT")
    bar.command("CALL", "RQ-15")
    bar.command("CALL", "RQ-14", status=409, code="CALL_SLOT_BUSY")
    bar.command("RETURN", "RQ-15", before_request_id=None)
    assert bar.queue()["waiting"][-1]["request_id"] == "RQ-15"
    bar.command("SKIP", "RQ-15")
    bar.command("SKIP", "RQ-13")
    bar.command("RETURN", "RQ-13", before_request_id="RQ-14")
    bar.command("CANCEL", "RQ-13")
    bar.command("CANCEL", "RQ-14")
    bar.command("CLOSE_SHIFT", None, keep_skipped_ids=[], status=409, code="REMAINING_REQUESTS")
    before = bar.queue()["queue_rev"]
    close = bar.command("CLOSE_SHIFT", None, keep_skipped_ids=["RQ-15"], command_id="close")
    assert bar.queue()["state"] == "closed"
    assert close == bar.command(
        "CLOSE_SHIFT", None, keep_skipped_ids=["RQ-15"], command_id="close", base_rev=before
    )
    assert bar.get(L + "/shifts/current")["shift_id"] is None
    bar.command("CANCEL", "RQ-15", status=409, code="SHIFT_CLOSED")
    newer = bar.post(L + "/shifts", {"command_id": "open"}, status=201)
    assert newer["queue_rev"] == 0 and newer == bar.post(
        L + "/shifts", {"command_id": "open"}, status=200
    )
    bar.post(L + "/shifts", {"command_id": uid()}, status=409, code="SHIFT_ALREADY_OPEN")
    bar.sync()
    report = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
    assert report["complete"] and report["totals"]["skipped"] == 1


def test_start_denial_without_dispatch(bar):
    bar.command("CALL")
    r = bar.command("START", command_id="start", status=409, code="VERSION_UNAVAILABLE")
    assert r["denial"]["reason"] == "HALL_OUTPUT"
    assert bar.queue()["queue_rev"] == 4
    assert bar.get(S + "/requests/RQ-13/last-start-denial")["command_id"] == "start"
    assert bar.queue()["called"]["last_launch_id"] is None
    bar.get(S + "/receipts/command/start", status=404, code="RECEIPT_NOT_FOUND")


def test_tech_check_is_not_an_order_or_guest_performance(bar):
    bar.post(
        S + "/requests",
        {"purpose": "guest", "submit_key": uid(), "version_id": "DEMO-1"},
        status=400,
        code="TABLE_REQUIRED",
    )
    request = bar.post(
        S + "/requests", {"purpose": "tech_check", "submit_key": uid(), "version_id": "DEMO-1"}
    )
    bar.poll()
    bar.command("CALL", request["request_id"])
    bar.command("START", request["request_id"])
    bar.event("STARTED", bar.poll()[0])
    bar.event("ENDED", position_ms=bar.state()["duration_ms"])
    bar.sync()
    report = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
    assert not report["performances"]
    assert report["totals"]["orders"] == 3
