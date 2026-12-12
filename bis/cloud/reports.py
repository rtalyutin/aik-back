import json
from datetime import datetime
from math import ceil

from fastapi import APIRouter, Request

from ..common import ID, now, require, utc
from ..retention import summary
from .auth import MANAGER, cloud
from .events import cursor

router = APIRouter()


@router.get("/reports/shifts")
def shifts(request: Request):
    with cloud(request, MANAGER) as (db, user):
        return {
            "items": db.rows(
                """SELECT id AS shift_id,station_id,opened_at,closed_at,queue_rev,
                EXISTS(SELECT 1 FROM replacements WHERE old_station_id=station_id) AS retired FROM shift_projection
            WHERE room_id=:r ORDER BY opened_at DESC LIMIT 200""",
                r=user["room_id"],
            )
        }


@router.get("/reports/shifts/{shift_id}")
def report(request: Request, shift_id: ID):
    with cloud(request, MANAGER) as (db, user):
        s = db.one(
            "SELECT * FROM shift_projection WHERE id=:i AND room_id=:r",
            i=shift_id,
            r=user["room_id"],
        )
        require(s)
        st = s["station_id"]
        sync = cursor(db, st)
        events = db.rows(
            """SELECT COALESCE(a.retained_event,c.selected_event,i.payload) AS payload,i.received_at FROM inbox i
                   LEFT JOIN archived_events a ON a.station_id=i.station_id AND a.seq=i.seq
                   LEFT JOIN event_choices c ON c.station_id=i.station_id AND c.seq=i.seq
                   WHERE i.station_id=:st AND i.shift_id=:i AND i.applied=1 ORDER BY i.seq""",
            st=st,
            i=shift_id,
        )
        requests = {}
        demands = []
        empty = 0
        for row in events:
            e = json.loads(row["payload"])
            key = e["entity_id"]
            if e["type"] == "request.submitted" and e["purpose"] == "guest":
                requests[key] = {
                    "request_id": key,
                    "version_id": e["version_id"],
                    "table_ref": e.get("table_ref"),
                    "channel": e["channel"],
                    "state": "waiting",
                    "at": e["occurred_at"],
                }
            if e["type"] == "request.changed" and key in requests:
                requests[key]["state"] = {
                    "CALL": "called",
                    "SKIP": "skipped",
                    "CANCEL": "cancelled",
                }.get(e["action"], "waiting")
            if e["type"].startswith("performance.") and e["request_id"] in requests:
                requests[e["request_id"]]["state"] = e["type"].split(".")[1]
            if e["type"] == "search.no_results":
                empty += 1
            if e["type"] == "demand.recorded":
                demands.append(e)
        versions = {
            r["id"]: r
            for r in db.rows(
                "SELECT v.id,s.title,v.artist,v.version_label,v.kind FROM versions v JOIN songs s ON s.id=v.song_id WHERE v.room_id=:r",
                r=user["room_id"],
            )
        }
        performances = db.rows(
            """SELECT p.*,m.created_at AS manifest_created_at FROM performance_projection p
              JOIN manifest_revisions m ON p.version_id=m.version_id AND p.manifest_rev=m.manifest_rev
              WHERE p.shift_id=:i AND p.purpose='guest' ORDER BY p.started_at""",
            i=shift_id,
        )
        for req in requests.values():
            req["version"] = versions.get(req["version_id"])
        covered = {p["request_id"] for p in performances}
        return dict(
            shift=s,
            cursor=sync,
            complete=bool(
                s["closed_at"] and not sync.get("conflict") and not sync["missing_ranges"]
            ),
            last_received=max((r["received_at"] for r in events), default=None),
            requests=list(requests.values()),
            performances=performances,
            totals=dict(
                orders=len(requests),
                served=len(covered),
                starts=len(performances),
                skipped=sum(r["state"] == "skipped" for r in requests.values()),
                interrupted=sum(p["outcome"] == "interrupted" for p in performances),
                ai_starts=sum(versions[p["version_id"]]["kind"] == "ai" for p in performances),
                empty_searches=empty,
                demands=len(demands),
            ),
            demands=demands,
            financial_source="external",
            archive=summary(db, shift_id),
        )


def cohort(rows, cutoff):
    """SA-22. Count unique accepted jobs, including failures and right-censored attempts."""
    at = datetime.fromisoformat(cutoff)
    durations = []
    totals = dict(accepted=len(rows), within=0, late=0, uncertain=0, failed=0, open=0, missing=0)
    preliminary = False
    for row in rows:
        t0 = datetime.fromisoformat(row["accepted_at"])
        age = (at - t0).total_seconds()
        preliminary |= age < 300
        t1 = row["first_ready_at"]
        delta = (datetime.fromisoformat(t1) - t0).total_seconds() if t1 else None
        row.update(ready_seconds=delta, lower_seconds=None, upper_seconds=None)
        if delta is not None:
            err = (row["bound_ms"] or 0) / 1000
            low, high = delta - err, delta + err
            row.update(lower_seconds=low, upper_seconds=high)
            if row["discontinuous"] or delta < 0 or high > age + err:
                result = "uncertain"
            else:
                durations.append(delta)
                result = "within" if high <= 300 else "late" if low > 300 else "uncertain"
        elif row["state"] == "failed":
            result = "failed"
        elif row["state"] != "succeeded":
            result = "open"
        else:
            result = "missing"
        row["measurement"] = result
        totals[result] += 1
    durations.sort()

    def percentile(p):
        return durations[ceil(p * len(durations)) - 1] if durations else None

    return dict(
        **totals,
        measured=len(durations),
        preliminary=preliminary,
        as_of=cutoff,
        share=totals["within"] / len(rows) if rows else None,
        p50=percentile(0.5),
        p95=percentile(0.95),
    )


@router.get("/reports/preparation")
def metrics(request: Request, since: str | None = None, until: str | None = None):
    begin = utc(since) if since else None
    end = utc(until) if until else None
    require(not (begin and end) or begin < end, "INVALID_DATE", 422)
    with cloud(request, MANAGER) as (db, user):
        rows = db.rows(
            """WITH samples AS (
            SELECT x.*,ROW_NUMBER() OVER(PARTITION BY x.version_id,x.manifest_rev ORDER BY x.observed_at,x.station_id) AS priority
            FROM console_readiness x JOIN versions v ON v.id=x.version_id WHERE v.room_id=:r
        )
        SELECT j.id AS job_id,j.accepted_at,j.updated_at,j.state,j.error_code,j.result_version_id,j.correlation_id,
            j.manifest_rev,s.recording,x.station_id,x.probe_id,x.offset_ms,x.bound_ms,x.discontinuous,x.observed_at AS first_ready_at,
            (SELECT MIN(installed_at) FROM observations o WHERE o.version_id=j.result_version_id AND o.manifest_rev=j.manifest_rev) AS installed_at,
            (SELECT MIN(started_at) FROM preview_starts p WHERE p.version_id=j.result_version_id AND p.manifest_rev=j.manifest_rev) AS first_played_at,
            (SELECT MIN(decided_at) FROM reviews a WHERE a.version_id=j.result_version_id AND a.manifest_rev=j.manifest_rev) AS first_review_at
        FROM jobs j JOIN sources s ON j.source_id=s.id LEFT JOIN samples x ON j.result_version_id=x.version_id
        AND x.manifest_rev=j.manifest_rev AND x.priority=1 WHERE j.room_id=:r AND j.accepted_at>=:start AND j.accepted_at<:end
        ORDER BY j.accepted_at DESC""",
            r=user["room_id"],
            start=begin or "",
            end=end or "9999-12-31T23:59:59.999999Z",
        )
        history = db.rows(
            """SELECT e.job_id,e.stage,e.state,e.epoch,e.at_utc,e.error_code FROM job_events e JOIN jobs j ON e.job_id=j.id
             WHERE j.room_id=:r AND j.accepted_at>=:start AND j.accepted_at<:end ORDER BY e.at_utc""",
            r=user["room_id"],
            start=begin or "",
            end=end or "9999-12-31T23:59:59.999999Z",
        )
        stages = {}
        for h in history:
            stages.setdefault(h.pop("job_id"), []).append(h)
        for row in rows:
            row["stages"] = stages.get(row["job_id"], [])
        return {"items": rows, "since": begin, "until": end, "summary": cohort(rows, now())}
