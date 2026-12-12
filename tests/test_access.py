"""SA-04/06/07/19. Access is checked for each operation and inside every room."""

import pytest
from conftest import STATION, C, L, P, S

from bis.common import digest, now, uid
from bis.db import tx
from bis.rights import STARTER, check

CAT = L + "/catalog"
LIST = CAT + "/versions"
CONSOLE = {"x-bis-view": "console"}


def test_staff_invitation_one_time_and_offline_revocation(bar):
    invitation = dict(
        expected_revision=0, staff_ref="NewHost", role="host", room_id="R1", expires_at=now(60)
    )
    auth = {**bar.manager, **CONSOLE}
    issue = bar.post(C + "/staff-invitations", invitation, auth=auth, key="invite")
    again = bar.post(C + "/staff-invitations", invitation, auth=auth, key="invite")
    assert again["id"] == issue["id"] and "invite_token" not in again
    with tx(bar.cloud, read=True) as db:
        assert issue["invite_token"] not in db.value(
            "SELECT response FROM receipts WHERE op_key='invite'"
        )
        assert db.value(
            "SELECT token_hash FROM staff_invites WHERE id=:i", i=issue["id"]
        ) == digest(issue["invite_token"])
    accept = dict(
        invite_token=issue["invite_token"], display_name="Лена", password="unique karaoke phrase"
    )
    bar.post(C + "/auth/accept-invitation", accept, auth={})
    bar.post(C + "/auth/accept-invitation", accept, auth={}, status=404, code="INVITE_INVALID")
    login = bar.post(C + "/auth/login", dict(login="newHOST", password=accept["password"]), auth={})
    session = {"Authorization": "Bearer " + login["access_token"]}
    user = bar.get(C + "/auth/me", auth=session)
    assert user["role"] == "host"
    bar.post(L + "/connect", auth=session)
    bar.get(S + "/queue", auth=session)
    path = "/staff/" + user["staff_id"] + "/assignments/R1"
    result = bar.admin(
        "PUT", path, dict(expected_revision=1, role="host", state="revoked", valid_until=None)
    )
    assert result["revision"] == 2
    bar.get(C + "/auth/me", auth=session, status=401)
    bar.sync()
    bar.get(L + "/status", auth=session, status=401)
    bar.admin(
        "PUT",
        path,
        dict(expected_revision=1, role="host", state="active", valid_until=None),
        status=409,
        code="STALE",
    )
    second = bar.post(
        C + "/staff-invitations", dict(invitation, staff_ref="Reserve"), auth=auth, key=uid()
    )
    bar.admin(
        "POST",
        "/staff-invitations/" + second["id"] + "/revoke",
        dict(expected_revision=1, reason="Отмена"),
    )
    bar.post(
        C + "/auth/accept-invitation",
        dict(accept, invite_token=second["invite_token"]),
        auth={},
        status=404,
        code="INVITE_INVALID",
    )


def test_least_privilege_and_no_station_credentials_in_api(bar):
    guest = bar.guest()
    for path in (S + "/queue", P + "/channels/HALL", S + "/invitation"):
        bar.get(path, auth=guest, status=401)
        bar.get(path, auth=bar.engineer, status=403)
        bar.get(path, auth=bar.manager, status=401)
    for path in (
        "/sources?room_id=R1",
        "/staff-assignments?room_id=R1",
        "/stations",
        "/reports/shifts",
    ):
        bar.get(C + path, auth=bar.host, status=403)
        bar.get(C + path, auth=bar.engineer, status=403)
        bar.get(C + path, auth=STATION, status=401)
    bar.get(C + "/jobs", auth=bar.manager, status=403)
    bar.get(C + "/stations/ST1/snapshot", auth=bar.manager, status=403)
    info = bar.get(L + "/status", auth=bar.engineer)
    assert "secret" not in info and "token_hash" not in str(info)
    assert "key_hash" not in str(bar.get(C + "/stations", auth=bar.manager))
    bar.call(
        "PUT", L + "/checks", {"hall": True, "screen": False, "preview": True}, auth=bar.engineer
    )
    assert bar.get(L + "/status")["checks"]["actor"] == "demo-sound_engineer"


def test_offline_authority_expiry_clock_and_cached_connect(bar, monkeypatch):
    cfg = bar.cfg
    with tx(bar.station) as db:
        db.run("UPDATE binding SET last_error='CLOUD_UNAVAILABLE',synced_at=:t", t=now(-120))
    with monkeypatch.context() as patch:

        def fail(**_):
            pytest.fail("A valid cached LAN session should not wait for WAN")

        patch.setattr(bar.app.state.sync, "sync", fail)
        assert bar.post(L + "/connect")["offline"]
    bar.command("CALL")
    cfg.demo = False
    cfg.offline_seconds = 0
    bar.get(S + "/queue", status=403, code="SNAPSHOT_EXPIRED")
    cfg.offline_seconds = 150
    assert bar.get(S + "/queue")["called"]["request_id"] == "RQ-13"
    with tx(bar.station) as db:
        db.run("UPDATE authority SET valid_until=:t", t=now(-1))
    bar.get(S + "/queue", status=403, code="SNAPSHOT_EXPIRED")
    with tx(bar.station) as db:
        db.run("UPDATE authority SET valid_until=:t", t=now(800))
        db.run("UPDATE binding SET clock_ok=0")
    bar.get(S + "/queue", status=403, code="CLOCK_UNKNOWN")
    with tx(bar.station) as db:
        db.run("UPDATE binding SET clock_ok=1,last_error='ACCESS_DENIED'")
    bar.get(S + "/queue", status=403, code="STATION_REVOKED")
    with tx(bar.station) as db:
        db.run("UPDATE binding SET last_error=NULL")
        db.run("UPDATE local_sessions SET expires_at=:t", t=now(-1))
    bar.get(S + "/queue", status=401, code="SESSION_INVALID")


def test_grant_revisions_revocation_and_start_are_independent(bar):
    bar.poll()
    bar.command("CALL")
    grant = bar.get(C + "/sources/SRC-1/grants", auth=bar.manager)["items"][0]
    key = "/grants/" + grant["grant_id"]
    revoke = dict(expected_revision=1, reason="Прекращение")
    result = bar.admin("POST", key + "/revoke", revoke, key="revoke")
    assert result["revision"] == 2 and result["state"] == "revoked"
    assert result == bar.admin("POST", key + "/revoke", revoke, key="revoke")
    bar.admin("POST", key + "/revoke", revoke, status=409, code="STALE")
    bar.sync()
    assert len(bar.get(LIST)["items"]) == 2
    error = bar.command("START", status=409, code="VERSION_UNAVAILABLE")
    assert error["denial"]["reason"] == "REVOKED"
    assert bar.poll() == []
    assert bar.queue()["called"]["request_id"] == "RQ-13"
    bar.get(LIST + "/DEMO-1", status=404)
    assert bar.get(C + key, auth=bar.manager)["station_state"] != "pending"
    grant = dict(
        expected_revision=0,
        operations=sorted(STARTER - {"К.ПС"}),
        room_id="R1",
        territory="RU",
        valid_from=now(-60),
        valid_until=now(600),
        evidence_ref="Ответ контрагента",
        verification_state="confirmed",
    )
    bar.admin(
        "POST",
        "/sources/SRC-1/grants",
        dict(grant, territory="another"),
        status=422,
        code="INVALID_CONDITIONS",
    )
    bar.admin("POST", "/sources/SRC-1/grants", dict(grant, valid_until=now(-90)), status=422)
    result = bar.admin("POST", "/sources/SRC-1/grants", grant)
    assert result["verified_operations"] == grant["operations"]
    bar.sync()
    assert len(bar.get(LIST)["items"]) == 3
    with tx(bar.station, read=True) as db:
        assert not db.value("SELECT lyrics FROM packages WHERE version_id='DEMO-1'")
    grant.update(operations=["К.ПС"])
    result = bar.admin("POST", "/sources/SRC-1/grants", dict(grant, constraints={"count": 1}))
    assert not result["verified_operations"]
    bar.admin("POST", "/sources/SRC-1/grants", grant)
    bar.sync()
    with tx(bar.station, read=True) as db:
        assert "синий вечер" in db.value("SELECT lyrics FROM packages WHERE version_id='DEMO-1'")


def test_cursor_integrity_private_search_and_alternative_demand(bar):
    first = bar.get(LIST + "?limit=1")
    cursor = first["next_cursor"]
    following = bar.get(LIST + "?limit=1&cursor=" + cursor)
    assert following["items"][0]["version_id"] != first["items"][0]["version_id"]
    bar.get(LIST + "?limit=1&cursor=" + cursor + "2", status=400, code="INVALID_CURSOR")
    guest = bar.guest()
    bar.get(LIST + "?limit=1&cursor=" + cursor, auth=guest, status=400)
    result = bar.post(
        CAT + "/search", dict(q="синий вечер", field="lyrics", search_id=uid()), auth=guest
    )
    assert "DEMO-1" in [x["version_id"] for x in result["items"]]
    assert "вечер" not in str(result)
    query = dict(q="приватная строка отсутствует", field="lyrics", search_id="missing")
    for _ in range(2):
        assert not bar.post(CAT + "/search", query, auth=guest)["items"]
    bar.post(CAT + "/search", dict(query, q="иное"), auth=guest, status=409, code="KEY_CONFLICT")
    path = CAT + "/missing-requests"
    data = dict(
        command_id="missing",
        wanted_artist="Ансамбль",
        outcome="alternative_chosen",
        alternative_version_id="DEMO-2",
    )
    bar.post(path, data, auth=guest, status=401)
    demand = bar.post(path, data)
    assert demand == bar.post(path, data)
    assert len(bar.get(path)["items"]) == 1
    bar.post(path, dict(command_id=uid(), outcome="requested"), status=422)
    assert len(bar.queue()["waiting"]) == 3
    bar.sync()
    with tx(bar.cloud, read=True) as db:
        payloads = db.rows("SELECT payload FROM inbox WHERE kind='search.no_results'")
        assert len(payloads) == 1 and "приватная" not in str(payloads)
    report = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
    assert report["totals"]["empty_searches"] == 1 and report["totals"]["demands"] == 1
    assert report["demands"][0]["alternative_version_id"] == "DEMO-2"
    path = "/rooms/R1/versions/DEMO-1/assignment"
    change = dict(expected_revision=1, mode="removed", manifest_rev="m1", reason="Архив")
    bar.admin("PUT", path, change)
    bar.admin("PUT", path, change, status=409, code="STALE")
    bar.sync()
    bar.get(LIST + "?limit=1&cursor=" + cursor, status=409, code="CURSOR_STALE")
    bar.get(LIST + "/DEMO-1", status=404)
    assert len(bar.get(LIST + "?scope=venue")["items"]) == 1


def test_ai_preview_proof_and_review_are_distinct_from_publication(bar):
    page = bar.complete()
    v = page["result_version_id"]
    public = "/rooms/R1/versions/" + v + "/assignment"
    review = C + "/versions/" + v + "/reviews"
    change = dict(expected_revision=1, mode="repertoire", manifest_rev="m1")
    bar.sync()
    guest = bar.guest()
    bar.get(LIST + "/" + v, auth=guest, status=404)
    bar.admin("PUT", public, change, status=409, code="REVIEW_REQUIRED")
    body = dict(
        page_ref=page["page_ref"],
        room_id="R1",
        station_id="ST1",
        manifest_rev="m1",
        preview_session_id="unproven",
        expected_review_rev=0,
        decision="approved",
    )
    bar.post(review, body, key=uid(), status=409, code="PREVIEW_UNCONFIRMED")
    bar.poll()
    bar.preview(v)
    bar.sync()
    page = bar.get(C + page["page_url"])
    body["preview_session_id"] = page["preview"]["preview_session_id"]
    bar.post(review, body, key=uid(), status=422, code="REFERENCE_REQUIRED")
    body["reference_ref"] = page["reference_ref"]
    bar.post(review, body, key=uid(), auth=bar.engineer, status=403)
    accepted = bar.post(review, body, key="approve")
    assert accepted == bar.post(review, body, key="approve")
    bar.post(review, body, key="stale", status=409, code="REVIEW_STALE")
    bar.sync()
    bar.get(LIST + "/" + v, auth=guest, status=404)
    bar.admin("PUT", public, change)
    bar.get(LIST + "/" + v, auth=guest, status=404)
    bar.sync()
    assert bar.get(LIST + "/" + v, auth=guest)["version_id"] == v
    denied = dict(
        body,
        expected_review_rev=1,
        decision="rejected",
        reason_code="ENTRY_TIMING",
        reason="Раннее вступление",
    )
    bar.post(review, denied, key="deny")
    bar.sync()
    bar.get(LIST + "/" + v, auth=guest, status=404)
    bar.admin("PUT", public, dict(change, expected_revision=2), status=409, code="REVIEW_REJECTED")


@pytest.mark.parametrize(
    "reason,data",
    [
        ("EXPIRED", dict(valid_until=now(-30))),
        ("NOT_YET_VALID", dict(valid_from=now(60))),
        ("LIMIT_UNCONFIRMED", dict(limits={"quota": 0})),
        ("RIGHTS_MISSING", dict(state="unconfirmed")),
    ],
)
def test_evidence_no_silent_fallback(reason, data):
    grant = dict(
        state="confirmed",
        limits={},
        valid_from=now(-300),
        valid_until=now(600),
        operations=["К.03"],
    )
    assert check([{**grant, **data}], {"К.03"}) == reason
    assert check([{**grant, **data}, grant], {"К.03"}) is None


def test_local_logout_is_immediate_and_replayed_before_fresh_snapshot(bar):
    from bis.station.sync import apply_snapshot

    old = bar.get(C + "/stations/ST1/snapshot", auth=STATION)
    bar.post(L + "/auth/logout", status=204)
    bar.post(L + "/auth/logout", status=204)
    bar.get(L + "/status", status=401, code="SESSION_INVALID")
    assert bar.get(C + "/auth/me")["role"] == "host"
    with tx(bar.station) as db:
        apply_snapshot(db, bar.cfg, old)
    bar.get(L + "/status", status=401)
    bar.sync()
    bar.get(C + "/auth/me", status=401)
    assert bar.get(L + "/status", auth=bar.engineer)["actor"] == "demo-sound_engineer"
    with tx(bar.station, read=True) as db:
        assert db.value("SELECT COUNT(*) FROM local_revocations WHERE sent_at IS NOT NULL") == 1


def test_background_polls_do_not_extend_inactivity_or_absolute_expiry(bar):
    key = digest(bar.host["Authorization"].split(" ")[1])
    with tx(bar.cloud) as db:
        end = now(180)
        db.run("UPDATE sessions SET expires_at=:t WHERE token_hash=:h", t=end, h=key)
        db.run("UPDATE session_activity SET idle_until=:t WHERE token_hash=:h", t=now(60), h=key)
    original = bar.get(C + "/auth/me")
    bar.sync()
    bar.poll()
    bar.get(C + "/jobs")
    assert bar.get(C + "/auth/me")["idle_until"] == original["idle_until"] < end
    assert bar.post(C + "/auth/activity") == dict(expires_at=end, idle_until=end)
    with tx(bar.cloud) as db:
        db.run("UPDATE session_activity SET idle_until=:t WHERE token_hash=:h", t=now(-1), h=key)
    bar.post(C + "/auth/activity", status=401)
    bar.sync()
    bar.get(L + "/status", status=401)
    bar.get(C + "/auth/me", status=401)
