"""SA-04 / SA-07. Independent evidence per operation and exact recording."""

import json

from .common import now

AI = {"М.01", "М.02", "М.03", "М.04", "М.05", "М.06", "М.07", "М.08", "М.09", "М.ПС"}
STARTER = {"К.01", "К.02", "К.03", "К.04", "К.05", "К.06а", "К.06б", "К.06в", "К.ПС"}
EXTRA = {"REFERENCE", "BACKGROUND"}
OPS = AI | STARTER | EXTRA
PREPARATION = {"М.01", "М.02", "М.03", "М.04", "М.05"}


def grants(db, room_id, source_id, version_id=None):
    rows = db.rows(
        """SELECT id,revision,operations,territory,valid_from,valid_until,verification_state,
         limits_json,revoked_reason FROM rights_grants
         WHERE room_id=:r AND (source_id=:s OR version_id=:v) ORDER BY id""",
        r=room_id,
        s=source_id,
        v=version_id,
    )
    return [
        dict(
            id=g["id"],
            revision=g["revision"],
            operations=json.loads(g["operations"]),
            valid_from=g["valid_from"],
            valid_until=g["valid_until"],
            state="revoked" if g["revoked_reason"] else g["verification_state"],
            limits=json.loads(g["limits_json"]),
        )
        for g in rows
    ]


def check(evidence, operations, at=None):
    at = at or now()
    missing = set(operations)
    reasons = set()
    for g in evidence:
        if not (missing & set(g["operations"])):
            continue
        if g["state"] != "confirmed":
            reasons.add("REVOKED" if g["state"] == "revoked" else "RIGHTS_MISSING")
        elif g["valid_until"] and at >= g["valid_until"]:
            reasons.add("EXPIRED")
        elif at < g["valid_from"]:
            reasons.add("NOT_YET_VALID")
        elif g["limits"]:
            # An uncoordinated offline counter cannot spend a shared quota.
            reasons.add("LIMIT_UNCONFIRMED")
        else:
            missing.difference_update(g["operations"])
    if missing:
        return next(
            (
                reason
                for reason in ("REVOKED", "EXPIRED", "NOT_YET_VALID", "LIMIT_UNCONFIRMED")
                if reason in reasons
            ),
            "RIGHTS_MISSING",
        )
    return None


def required(kind, action):
    if kind == "ai":
        return {
            "install": {"М.06"},
            "preview": {"М.06", "М.07"},
            "public": {"М.06", "М.08", "М.09"},
            "lyrics": {"М.ПС"},
            "background": {"М.06", "BACKGROUND"},
        }[action]
    return {
        "install": {"К.02", "К.06в"},
        "preview": {"К.02", "К.03"},
        "public": {"К.02", "К.04", "К.05"},
        "lyrics": {"К.ПС"},
        "background": {"К.02", "BACKGROUND"},
    }[action]


def permission(version, action, evidence):
    if version["mode"] == "removed" or (
        action in ("public", "background") and version["mode"] != "repertoire"
    ):
        return "NOT_ASSIGNED"
    if (
        action in ("public", "background")
        and version["kind"] == "ai"
        and version["review"] != "approved"
    ):
        return "REVIEW_REJECTED" if version["review"] == "rejected" else "REVIEW_REQUIRED"
    if (
        action == "install"
        and version["kind"] == "starter"
        and json.loads(version["manifest"])["delivery_kind"] == "direct"
    ):
        return check(evidence, {"К.01", "К.02"})
    return check(evidence, required(version["kind"], action))
