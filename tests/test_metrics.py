from datetime import datetime, timedelta

from conftest import C, L

from bis.cloud.reports import cohort
from bis.common import uid
from bis.db import tx


def test_sa22_control_series_and_uncertainty():
    accepted = "2026-03-26T14:00:00+00:00"

    def stamp(seconds):
        return (datetime.fromisoformat(accepted) + timedelta(seconds=seconds)).isoformat()

    def sample(seconds=None, state="succeeded", error=0, gap=False):
        return dict(
            accepted_at=accepted,
            first_ready_at=stamp(seconds) if seconds else None,
            discontinuous=gap,
            state=state,
            bound_ms=error,
        )

    rows = [sample(t) for t in (180, 270, 300, 340)] + [
        sample(state="failed"),
        sample(state="running"),
    ]
    summary = cohort(rows, stamp(360))
    assert summary["share"] == 0.5 and summary["p50"] == 270 and summary["p95"] == 340
    assert summary["measured"] == 4 and summary["accepted"] == 6 and not summary["preliminary"]
    assert summary["open"] == 1 and summary["failed"] == 1 and summary["late"] == 1
    uncertain = cohort(
        [
            sample(300, error=1),
            sample(100, gap=True),
            sample(301, error=600),
            sample(299, error=1000),
            sample(),
        ],
        stamp(360),
    )
    assert uncertain["uncertain"] == 2 and uncertain["late"] == 1 and uncertain["within"] == 1
    assert uncertain["missing"] == 1 and uncertain["measured"] == 3
    assert cohort([sample(state="running")], stamp(120))["preliminary"]
    assert cohort([], stamp(120))["share"] is None


def test_console_ack_required_and_start_separate(bar):
    page = bar.complete()
    v = page["result_version_id"]
    path = C + "/reports/preparation"
    bar.sync()
    bar.poll()
    probe = bar.probe(v)
    bar.sync()
    stats = bar.get(path, auth=bar.manager)
    assert stats["summary"]["accepted"] == 1 and stats["summary"]["measured"] == 0
    assert stats["items"][0]["installed_at"] and not stats["items"][0]["first_ready_at"]
    data = dict(probe, room_id="R1", station_id="ST1", discontinuous=False)
    obs = L + "/preview/probes/observed"
    bar.post(obs, dict(data, station_id="ST2"), status=409, code="WRONG_STATION")
    bar.post(obs, dict(data, probe_id=uid()), status=409, code="PROBE_REQUIRED")
    bar.post(obs, data, auth=bar.engineer, status=403)
    result = bar.post(obs, data)
    assert bar.post(obs, data) == result
    bar.sync()
    measured = bar.get(path, auth=bar.manager)
    item = measured["items"][0]
    assert item["first_ready_at"] == result["observed_at"] and item["probe_id"] == data["probe_id"]
    assert item["bound_ms"] > 0 and item["lower_seconds"] < item["upper_seconds"]
    assert item["stages"] and measured["summary"]["within"] == 1
    assert not item["first_played_at"] and not item["first_review_at"]
    bar.get(path + "?since=invalid", auth=bar.manager, status=422)
    assert bar.get(path + "?since=2030-01-01T00:00:00Z", auth=bar.manager)["items"] == []
    with tx(bar.station, read=True) as db:
        assert not db.value("SELECT COUNT(*) FROM private_plays")
