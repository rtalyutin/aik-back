"""Response fixtures from SA-14 and SA-30 v1.1.0, without the SPA extension header."""

import json
from pathlib import Path

from conftest import C, L, P
from jsonschema import Draft202012Validator

from bis.common import now, uid
from bis.db import tx


def validate(group, name, body):
    root = json.loads((Path(__file__).parent / "contracts" / (group + ".json")).read_text())
    root["$ref"] = "#/components/schemas/" + name
    Draft202012Validator(root, format_checker=Draft202012Validator.FORMAT_CHECKER).validate(body)


def test_manager_contract(bar):
    def get(path):
        return bar.get(C + path, auth=bar.manager)

    for row in get("/sources?room_id=R1")["items"]:
        validate("manager", "Source", row)
    validate("manager", "Source", get("/sources/SRC-4"))
    for grant in get("/sources/SRC-4/grants")["items"]:
        validate("manager", "Grant", grant)
        validate("manager", "Grant", get("/grants/" + grant["grant_id"]))
    validate("manager", "Assignment", get("/rooms/R1/versions/DEMO-1/assignment"))
    validate("manager", "Members", get("/venues/DEMO/collection"))
    validate("manager", "Members", get("/shifts/SH-DEMO/playlist"))
    for entry in get("/staff-assignments?room_id=R1")["items"]:
        validate("manager", "StaffAssignment", entry)
    validate("manager", "Problem", bar.get(C + "/sources?room_id=R1", status=403))
    invite = dict(
        expected_revision=0, staff_ref="alina", role="host", room_id="R1", expires_at=now(60)
    )
    validate("manager", "StaffInvite", invite)
    validate("manager", "StaffAssignment", bar.admin("POST", "/staff-invitations", invite))


def test_jobs_contract_at_every_stage(bar):
    data = bar.upload()
    validate("job", "Receipt", data)
    for _ in range(14):
        result = bar.get(C + "/jobs/" + data["job_id"])
        validate("job", "JobStatus", result)
        if result["state"] == "succeeded":
            break
        bar.tick()
    assert result["state"] == "succeeded"
    validate("job", "Problem", bar.get(C + "/jobs/not-found", status=404))
    with tx(bar.cloud, read=True) as db:
        events = db.rows("SELECT state,stage FROM job_events WHERE job_id=:job", job=data["job_id"])
        assert len(events) >= 5


def test_local_player_contract(bar):
    validate("player", "Snapshot", bar.get(P + "/channels/HALL"))
    validate("player", "Background", bar.get(P + "/background"))
    validate("player", "Problem", bar.get(P + "/commands/missing", status=404))
    bar.poll()
    probe = dict(probe_id=uid(), version_id="DEMO-1", manifest_rev="m1")
    validate("player", "Probe", bar.post(L + "/preview/probes", probe))
    op = uid()
    start = bar.post(L + "/preview/starts", dict(probe, command_id=op))
    validate("player", "PendingReceipt", start)
    bar.event("STARTED", bar.poll()[0])
    validate("player", "StoredReceipt", bar.get(P + "/commands/" + op))
    validate("player", "Snapshot", bar.get(P + "/channels/PREVIEW"))
    pause = bar.change("PAUSE", "PREVIEW")
    validate("player", "PendingReceipt", pause)
    bar.event("PAUSED", bar.poll()[0])
    validate("player", "StoredReceipt", bar.get(P + "/commands/" + pause["command_id"]))
