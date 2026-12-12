from conftest import C, L, populate, settings, venue
from sqlalchemy import inspect

from bis.db import database, migrate, tx


def cycle(cfg, target):
    engine = database(cfg, target)
    expected = (
        {
            "staff",
            "jobs",
            "assignments",
            "stations",
            "rights_grants",
            "observations",
            "event_choices",
        }
        if target == "cloud"
        else {"requests", "launches", "outbox", "channels", "player_commands", "readiness"}
    )
    try:
        for i in range(2):
            migrate(cfg, target)
            migrate(cfg, target)
            assert expected <= set(inspect(engine).get_table_names())
            with tx(engine) as db:
                assert db.value("SELECT COUNT(*) FROM alembic_" + target) == 1
            if i == 0:
                migrate(cfg, target, "base")
                assert not expected.intersection(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_clean_demo_and_local_migrations(tmp_path):
    cfg = settings(tmp_path)
    for target in ("station", "cloud"):
        cycle(cfg, target)


def test_postgres_cloud_and_sqlite_station(postgres):
    cycle(postgres, "cloud")
    with venue(populate(postgres)) as bar:
        assert len(bar.get(C + "/versions", auth=bar.manager)["items"]) == 3
        bar.poll()
        bar.command("CALL")
        bar.command("START")
        bar.event("STARTED", bar.poll()[0])
        bar.event("ENDED", position_ms=bar.state()["duration_ms"])
        bar.sync()
        data = bar.get(C + "/reports/shifts/SH-DEMO", auth=bar.manager)
        assert data["totals"]["served"] == 1 and data["totals"]["starts"] == 1
        job = bar.complete()
        bar.sync()
        v = job["result_version_id"]
        bar.poll()
        probe = bar.probe(v)
        bar.post(
            L + "/preview/probes/observed",
            dict(probe, room_id="R1", station_id="ST1", discontinuous=False),
        )
        bar.preview(v)
        bar.sync()
        view = bar.get(C + job["page_url"])
        assert view["preview"]["station_id"] == "ST1"
        assert bar.get(C + "/reports/preparation", auth=bar.manager)["items"][0]["first_ready_at"]
        assert (
            bar.admin("PUT", "/venues/DEMO/collection", dict(items=[v], expected_revision=1))[
                "revision"
            ]
            == 2
        )
