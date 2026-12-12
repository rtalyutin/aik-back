"""SA-06/D-05. Operator-approved shift minimisation, with separate copy receipts.

No scheduled deletion and no implicit retention period. An installation restored
from a previous snapshot receives the same tombstones before authorisation.
"""

import hmac
import json

from .common import digest, encode, now, require, token, uid, utc
from .db import tx


def chain(rows):
    # Compare opaque event IDs and order on both sides, never a table or a guest ID.
    return digest(encode([[row["seq"], row["event_id"]] for row in rows]))


def fingerprint(key, raw):
    return hmac.digest(key.encode(), raw.encode(), "sha256").hex()


def check_archived_replay(db, station, e, raw):
    previous = db.one(
        """SELECT a.comparison_key,x.fingerprint,x.selected_fingerprint FROM archived_events x
            JOIN shift_archives a ON a.id=x.archive_id JOIN inbox i ON i.station_id=x.station_id AND i.seq=x.seq
            WHERE x.station_id=:s AND (x.seq=:n OR i.event_id=:id)""",
        s=station,
        n=e["seq"],
        id=e["event_id"],
    )
    if previous:
        proof = fingerprint(previous["comparison_key"], raw)
        require(
            proof in (previous["fingerprint"], previous["selected_fingerprint"]),
            "ARCHIVED_EVENT_CONFLICT",
            409,
        )
        return True
    require(
        not db.value("SELECT 1 FROM shift_archives WHERE shift_id=:i", i=e["shift_id"]),
        "SHIFT_ARCHIVED",
        409,
    )
    return False


def summary(db, shift_id):
    return db.one(
        """SELECT id,shift_id,station_id,created_at,station_applied_at,backups_due_at,backups_confirmed_at,
       event_count,request_count,performance_count,demand_count FROM shift_archives WHERE shift_id=:i""",
        i=shift_id,
    )


def archive_shift(
    engine, shift_id, before, *, apply=False, operator="", evidence="", backups_due_at=None
):
    """Dry run by default. Check closure, ACK, event references and conflicts again in the write."""
    cutoff = utc(before)
    require(cutoff <= now(), "INVALID_DATE", 422)
    with tx(engine, read=not apply) as db:
        shift = db.one("SELECT * FROM shift_projection WHERE id=:i", i=shift_id)
        require(shift)
        station = shift["station_id"]
        query = "SELECT ack_seq FROM stations WHERE id=:s"
        if db.postgres and apply:
            query += " FOR UPDATE"
        ack = db.value(query, s=station)
        found = summary(db, shift_id)
        if found:
            return dict(state="archived", **found)
        require(shift["closed_at"] and shift["closed_at"] < cutoff, "SHIFT_NOT_DUE", 409)
        require(
            not db.value("SELECT 1 FROM conflicts WHERE station_id=:s AND state='open'", s=station),
            "EVENT_CONFLICT",
            409,
        )
        rows = db.rows(
            """SELECT i.seq,i.event_id,i.payload,i.applied,c.selected_event
                        FROM inbox i LEFT JOIN event_choices c ON c.station_id=i.station_id AND c.seq=i.seq
                        WHERE i.station_id=:s AND i.shift_id=:i ORDER BY i.seq""",
            s=station,
            i=shift_id,
        )
        require(
            rows and all(r["applied"] for r in rows) and rows[-1]["seq"] <= ack, "AWAITING_ACK", 409
        )
        events = [json.loads(r["selected_event"] or r["payload"]) for r in rows]
        require(
            events[0]["type"] == "shift.opened"
            and events[-1]["type"] == "shift.closed"
            and all(e["shift_id"] == shift_id for e in events),
            "INCOMPLETE_HISTORY",
            409,
        )
        requests = {e["entity_id"] for e in events if e["type"] == "request.submitted"}
        performances = db.rows(
            "SELECT request_id,performance_id,outcome FROM performance_projection WHERE shift_id=:i",
            i=shift_id,
        )
        require(
            all(p["request_id"] in requests and p["outcome"] for p in performances),
            "INCOMPLETE_HISTORY",
            409,
        )
        require(
            {e["entity_id"] for e in events if e["type"] == "performance.started"}
            == {p["performance_id"] for p in performances},
            "INCOMPLETE_HISTORY",
            409,
        )
        counts = dict(
            event_count=len(rows),
            request_count=len(requests),
            performance_count=len(performances),
            demand_count=sum(e["type"] == "demand.recorded" for e in events),
        )
        if not apply:
            return dict(state="dry_run", shift_id=shift_id, station_id=station, **counts)
        require(
            operator.strip() and evidence.strip() and len(evidence) <= 200 and backups_due_at,
            "EVIDENCE_REQUIRED",
            422,
        )
        due = utc(backups_due_at)
        require(due >= now(), "INVALID_DATE", 422)
        case = uid("ARC-")
        secret = token()
        db.insert(
            "shift_archives",
            id=case,
            shift_id=shift_id,
            station_id=station,
            room_id=shift["room_id"],
            created_at=now(),
            cutoff=cutoff,
            backups_due_at=due,
            evidence=evidence,
            operator=operator,
            last_seq=rows[-1]["seq"],
            event_chain=chain(rows),
            comparison_key=secret,
            **counts,
        )
        placeholder = encode(dict(archive_id=case))
        for row, event in zip(rows, events, strict=True):
            for field in ("table_ref", "wanted_title", "wanted_artist", "wanted_version"):
                event.pop(field, None)
            number = row["seq"]
            db.insert(
                "archived_events",
                station_id=station,
                seq=number,
                archive_id=case,
                retained_event=encode(event),
                fingerprint=fingerprint(secret, row["payload"]),
                selected_fingerprint=fingerprint(secret, row["selected_event"] or row["payload"]),
            )
            db.run(
                "UPDATE inbox SET payload=:p WHERE station_id=:s AND seq=:n",
                s=station,
                n=number,
                p=placeholder,
            )
            db.run(
                "UPDATE event_choices SET selected_event=:p WHERE station_id=:s AND seq=:n",
                s=station,
                n=number,
                p=placeholder,
            )
            # Distinct markers retain the conflict key even for multiple variants.
            db.run(
                "UPDATE conflicts SET alternative=:p || id WHERE station_id=:s AND seq=:n",
                s=station,
                n=number,
                p=case + ":",
            )
        require(
            db.value("SELECT COUNT(*) FROM archived_events WHERE archive_id=:c", c=case)
            == len(rows),
            "INCOMPLETE_HISTORY",
            409,
        )
        return dict(state="archived", **summary(db, shift_id))


def confirm_backups(engine, case, operator, evidence):
    require(
        operator.strip() and evidence.strip() and len(evidence) <= 200, "EVIDENCE_REQUIRED", 422
    )
    with tx(engine) as db:
        record = db.one("SELECT * FROM shift_archives WHERE id=:c", c=case)
        require(record)
        require(record["station_applied_at"], "STATION_ARCHIVE_PENDING", 409)
        db.run(
            """UPDATE shift_archives SET backups_confirmed_at=:t,backup_evidence=:ref,backup_operator=:by
             WHERE id=:c AND backups_confirmed_at IS NULL""",
            c=case,
            t=now(),
            ref=evidence,
            by=operator,
        )
        return summary(db, record["shift_id"])


def apply_archives(db, items, cloud_ack, local_ack):
    for item in items:
        shift = item["shift_id"]
        if db.value("SELECT 1 FROM archive_receipts WHERE archive_id=:a", a=item["id"]):
            continue
        rows = db.rows("SELECT seq,event_id FROM outbox WHERE shift_id=:i ORDER BY seq", i=shift)
        last = item["last_seq"]
        require(
            rows
            and rows[-1]["seq"] == last
            and last <= cloud_ack
            and chain(rows) == item["event_chain"]
            and db.value("SELECT closed_at FROM shifts WHERE id=:i", i=shift),
            "HISTORY_BEHIND",
            409,
        )
        # Lost ACKs must first complete their ordinary, byte-exact replay. A restored
        # station is kept quarantined by its lifecycle and fresh cloud lease.
        if last > local_ack:
            db.run("UPDATE authority SET valid_until=NULL")
            continue
        require(
            not db.value(
                """SELECT 1 FROM launches WHERE shift_id=:i AND state NOT IN
                    ('ended','interrupted','not_accepted')""",
                i=shift,
            ),
            "START_UNRESOLVED",
            409,
        )
        db.run(
            "DELETE FROM performances WHERE request_id IN (SELECT id FROM requests WHERE shift_id=:i)",
            i=shift,
        )
        db.run(
            """UPDATE channels SET launch_id=NULL
            WHERE launch_id IN (SELECT id FROM launches WHERE shift_id=:i)
            AND state NOT IN ('ready','playing','paused','unknown') AND pending_id IS NULL""",
            i=shift,
        )
        for table in ("launches", "requests", "guests", "demands"):
            db.run(f"DELETE FROM {table} WHERE shift_id=:i", i=shift)
        search = "search:" + shift + ":"
        db.run(
            """DELETE FROM receipts WHERE scope IN (:sub,:cmd,:dem) OR substr(scope,1,:n)=:search""",
            sub="submit:" + shift,
            cmd="command:" + shift,
            dem="demand:" + shift,
            n=len(search),
            search=search,
        )
        db.run(
            "UPDATE outbox SET payload=:p WHERE shift_id=:i",
            p=encode({"archive_id": item["id"]}),
            i=shift,
        )
        db.insert(
            "archive_receipts",
            shift_id=shift,
            archive_id=item["id"],
            last_seq=last,
            applied_at=now(),
            event_count=len(rows),
            event_chain=item["event_chain"],
        )
