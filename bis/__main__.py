import argparse
import getpass
import json
import os
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import uvicorn

from .app import create_app
from .cloud.auth import hash_password
from .cloud.erasure import attest, erase
from .cloud.events import recover_events, resolve_event
from .cloud.worker import resolve
from .common import digest, require, uid
from .config import Settings
from .db import database, migrate, tx
from .media import Objects
from .operations import backup, maintain, restore, verify_backup
from .retention import archive_shift, confirm_backups


def bootstrap(cfg, args):
    try:
        ZoneInfo(args.time_zone)
    except (ZoneInfoNotFoundError, ValueError):
        require(False, "INVALID_TIME_ZONE", 422)
    registry = args.registry_url or cfg.registry_url
    if registry:
        parsed = urlparse(registry)
        require(
            parsed.scheme == "https"
            and parsed.hostname
            and not parsed.username
            and not parsed.password,
            "INVALID_REGISTRY_URL",
            422,
        )
    engine = database(cfg, "cloud")
    with tx(engine) as db:
        require(not db.value("SELECT 1 FROM rooms WHERE id=:r", r=cfg.room_id), "ROOM_EXISTS", 409)
        password = getpass.getpass("Пароль управляющего (от 12 символов): ")
        require(len(password) >= 12, "WEAK_PASSWORD", 422)
        if not db.value("SELECT 1 FROM venues WHERE id=:v", v=args.venue):
            db.insert("venues", id=args.venue, name=args.name)
            db.insert(
                "venue_settings",
                venue_id=args.venue,
                time_zone=args.time_zone,
                registry_url=registry,
            )
        db.insert(
            "rooms",
            id=cfg.room_id,
            name=args.room_name,
            territory=args.territory,
            venue_id=args.venue,
        )
        staff = uid("U-")
        db.insert(
            "staff",
            id=staff,
            login=args.login.casefold(),
            password_hash=hash_password.hash(password),
            display_name=args.login,
        )
        db.insert(
            "memberships", room_id=cfg.room_id, staff_id=staff, state="active", role="manager"
        )
    engine.dispose()


def main():
    parser = argparse.ArgumentParser(description="БИС")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("serve", "demo"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--host", default="127.0.0.1")
        cmd.add_argument("--port", default=8100, type=int)
    sub.add_parser("station-info", help="Коды зала и станции и SHA-256 машинного ключа")
    mig = sub.add_parser("migrate")
    mig.add_argument("target", choices=["cloud", "station", "both"], default="both", nargs="?")
    setup = sub.add_parser("bootstrap")
    setup.add_argument("--venue", required=True)
    setup.add_argument("--name", required=True)
    setup.add_argument("--room-name", required=True)
    setup.add_argument("--territory", required=True)
    setup.add_argument("--login", required=True)
    setup.add_argument("--time-zone", required=True, help="IANA, например Europe/Moscow")
    setup.add_argument("--registry-url")
    save = sub.add_parser("backup-station")
    save.add_argument("--out", type=Path, required=True)
    save.add_argument("--expires-at", required=True)
    check = sub.add_parser("verify-backup")
    check.add_argument("--folder", type=Path, required=True)
    load = sub.add_parser("restore-station")
    load.add_argument("--folder", type=Path, required=True)
    load.add_argument("--out", type=Path, required=True)
    state = sub.add_parser("station-state")
    state.add_argument("target", choices=["maintenance", "active", "retired"])
    state.add_argument("--evidence", required=True)
    state.add_argument("--expected-seq", type=int)
    media = sub.add_parser("erase-media", help="План выбытия медиа. Изменения только при --apply")
    media.add_argument("subject", choices=["job", "version"])
    media.add_argument("object_id")
    media.add_argument("--operator", default=getpass.getuser())
    media.add_argument("--evidence", default="")
    media.add_argument("--due-at")
    media.add_argument("--apply", action="store_true")
    proof = sub.add_parser("record-erasure")
    proof.add_argument("case_id")
    proof.add_argument("target")
    proof.add_argument("state", choices=["confirmed", "error"])
    proof.add_argument("--operator", default=getpass.getuser())
    proof.add_argument("--evidence", required=True)
    archival = sub.add_parser("archive-shift", help="План очистки. Применяется только при --apply")
    archival.add_argument("shift_id")
    archival.add_argument("--before", required=True)
    archival.add_argument("--apply", action="store_true")
    archival.add_argument("--operator", default=getpass.getuser())
    archival.add_argument("--evidence", default="")
    archival.add_argument("--backups-due-at")
    confirm = sub.add_parser("confirm-backup-rotation")
    confirm.add_argument("archive_id")
    confirm.add_argument("--operator", default=getpass.getuser())
    confirm.add_argument("--evidence", required=True)
    job = sub.add_parser("resolve-job")
    job.add_argument("job_id")
    job.add_argument(
        "decision",
        choices=[
            "attach",
            "resume_read",
            "resume_profile",
            "confirmed_terminal",
            "confirmed_not_started",
        ],
    )
    job.add_argument("--evidence", required=True)
    job.add_argument("--provider-id")
    job.add_argument("--old-sender-fenced", action="store_true")
    job.add_argument("--operator", default=os.getenv("BIS_OPERATOR") or getpass.getuser())
    inspect = sub.add_parser("inspect-job")
    inspect.add_argument("job_id")
    event = sub.add_parser("resolve-event")
    for flag in ("station", "conflict", "key", "evidence", "file"):
        event.add_argument("--" + flag, required=True)
    recovery = sub.add_parser("recover-events")
    for flag in ("key", "evidence", "file"):
        recovery.add_argument("--" + flag, required=True)
    for operation in (event, recovery):
        operation.add_argument("--operator", default=os.getenv("BIS_OPERATOR") or getpass.getuser())
    args = parser.parse_args()
    cfg = Settings(demo=False)
    if args.action == "station-info":
        require(cfg.mode != "cloud" and len(cfg.station_key) >= 32, "WEAK_STATION_KEY", 422)
        print(
            json.dumps(
                dict(
                    room_id=cfg.room_id,
                    station_id=cfg.station_id,
                    key_sha256=digest(cfg.station_key),
                ),
                indent=2,
            )
        )
        return
    if args.action == "demo":
        cfg = Settings(
            _env_file=None,
            mode="combined",
            data=Path("var/demo"),
            cloud_url=None,
            upstream=None,
            demo=True,
            s3_bucket="",
            station_id="ST1",
            room_id="R1",
            station_key="",
            worker=True,
            registry_url=None,
            lalal_key="",
            assembly_key="",
            static=cfg.static,
        )
    if args.action in ("demo", "migrate"):
        target = getattr(args, "target", "both")
        for db in ("cloud", "station"):
            if target in ("both", db):
                migrate(cfg, db)
                print(db, "→ head")
    if args.action in ("serve", "demo"):
        uvicorn.run(create_app(cfg), host=args.host, port=args.port, access_log=False)
    elif args.action == "erase-media":
        print(
            json.dumps(
                erase(
                    database(cfg, "cloud"),
                    Objects(cfg),
                    args.subject,
                    args.object_id,
                    apply=args.apply,
                    operator=args.operator,
                    evidence=args.evidence,
                    due_at=args.due_at,
                )
            )
        )
    elif args.action == "record-erasure":
        print(
            json.dumps(
                attest(
                    database(cfg, "cloud"),
                    args.case_id,
                    args.target,
                    args.state,
                    args.operator,
                    args.evidence,
                )
            )
        )
    elif args.action == "archive-shift":
        print(
            json.dumps(
                archive_shift(
                    database(cfg, "cloud"),
                    args.shift_id,
                    args.before,
                    apply=args.apply,
                    evidence=args.evidence,
                    operator=args.operator,
                    backups_due_at=args.backups_due_at,
                )
            )
        )
    elif args.action == "confirm-backup-rotation":
        print(
            json.dumps(
                confirm_backups(
                    database(cfg, "cloud"), args.archive_id, args.operator, args.evidence
                )
            )
        )
    elif args.action == "backup-station":
        print(json.dumps(backup(cfg, args.out, args.expires_at), ensure_ascii=False, indent=2))
    elif args.action == "verify-backup":
        print(json.dumps(verify_backup(args.folder), ensure_ascii=False, indent=2))
    elif args.action == "restore-station":
        print(json.dumps(restore(cfg, args.folder, args.out), ensure_ascii=False))
    elif args.action == "station-state":
        print(
            json.dumps(
                maintain(cfg, args.target, args.evidence, args.expected_seq), ensure_ascii=False
            )
        )
    elif args.action == "bootstrap":
        bootstrap(cfg, args)
    elif args.action == "inspect-job":
        with tx(database(cfg, "cloud"), read=True) as db:
            job_status = db.one(
                "SELECT id,state,stage,error_code,correlation_id,updated_at FROM jobs WHERE id=:i",
                i=args.job_id,
            )
            require(job_status)
            checkpoint = json.loads(
                db.value("SELECT checkpoint FROM jobs WHERE id=:i", i=args.job_id)
            )
            # Non-secret subset only. Never print provider URLs carrying tokens.
            job_status["providers"] = {
                name: {
                    field: profile[field]
                    for field in ("origin", "region", "project_ref")
                    if field in profile
                }
                for name, profile in checkpoint.get("profiles", {}).items()
            }
            attempts = db.rows(
                "SELECT id,stage,fingerprint,external_id,intent_at,state,resolved_at FROM provider_attempts WHERE job_id=:i ORDER BY intent_at",
                i=args.job_id,
            )
            print(
                json.dumps({"job": job_status, "attempts": attempts}, ensure_ascii=False, indent=2)
            )
    elif args.action == "resolve-job":
        resolve(
            database(cfg, "cloud"),
            args.job_id,
            args.decision,
            args.evidence,
            args.provider_id,
            old_sender_fenced=args.old_sender_fenced,
            operator=args.operator,
        )
    elif args.action == "recover-events":
        print(
            recover_events(
                database(cfg, "cloud"),
                json.loads(Path(args.file).read_bytes()),
                args.key,
                args.evidence,
                args.operator,
            )
        )
    elif args.action == "resolve-event":
        print(
            resolve_event(
                database(cfg, "cloud"),
                args.station,
                args.conflict,
                args.key,
                json.loads(Path(args.file).read_bytes()),
                args.evidence,
                args.operator,
            )
        )


if __name__ == "__main__":
    main()
