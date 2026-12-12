"""One global paid slot. Each step commits its checkpoint before the next effect."""

import json
import logging
import random
import time
from datetime import datetime
from uuid import uuid4

import httpx

from ..common import Problem, digest, encode, now, require, uid
from ..db import tx
from ..media import build_captions, duration_ms, package, validate_alignment
from ..rights import check, grants
from .jobs import publish_version, record_job_state
from .providers import Later, ProfileChanged, Uncertain, external_id

log = logging.getLogger(__name__)
POLL = {"separate_submit": "separate_poll", "asr_submit": "asr_poll"}
LEASE = 180


def retrieve(db, job_id):
    return db.one(
        "SELECT * FROM jobs WHERE id=:id" + (" FOR UPDATE" if db.postgres else ""), id=job_id
    )


def save(db, j, cp, state, stage, error=None, delay=0):
    before = (j["state"], j["stage"], j["error_code"])
    if j["stage"] != stage:
        cp.update(deadline=now(900), retries=0)
    j.update(
        stage=stage,
        state=state,
        updated_at=now(),
        error_code=error,
        checkpoint=encode(cp),
        next_run=now(delay),
    )
    db.run(
        """UPDATE jobs SET stage=:stage,state=:state,updated_at=:updated_at,error_code=:error_code,
        checkpoint=:checkpoint,next_run=:next_run,lease_until=NULL,result_version_id=:result_version_id,
        manifest_rev=:manifest_rev WHERE id=:id AND epoch=:epoch""",
        **j,
    )
    if before != (state, stage, error):
        record_job_state(db, j)


def reconcile(db, j, cp, reason, cfg):
    cp.setdefault("reconcile_deadline", now(cfg.reconcile_seconds))
    save(db, j, cp, "reconciling", j["stage"], reason, cfg.reconcile_seconds)


def resolve(
    engine,
    job_id,
    decision,
    evidence,
    provider_id=None,
    *,
    old_sender_fenced=False,
    operator="operations",
):
    """Operations-only CLI. Require evidence instead of automatically resubmitting."""
    require(evidence.strip(), "EVIDENCE_REQUIRED", 422)
    with tx(engine) as db:
        j = retrieve(db, job_id)
        require(j and j["state"] in ("reconciling", "manual_review"), "INVALID_STATE", 409)
        cp = json.loads(j["checkpoint"])
        attempt = cp.get("intent")
        cp.pop("reconcile_deadline", None)
        cp.update(deadline=now(900), retries=0)
        if decision == "attach":
            require(attempt and provider_id, "ATTEMPT_REQUIRED", 422)
            cp["task_id" if j["stage"] == "separate_submit" else "transcript_id"] = external_id(
                provider_id
            )
            next_stage = POLL[j["stage"]]
        elif decision == "confirmed_not_started":
            require(
                old_sender_fenced and attempt and j["stage"] in POLL, "SENDER_FENCE_REQUIRED", 409
            )
            # Only an explicit finding of non-start plus fencing may allow a fresh paid intent.
            next_stage = j["stage"]
            if next_stage == "separate_submit":
                cp.pop("provider_source_id", None)
            else:
                cp.pop("upload_url", None)
        elif decision == "resume_profile":
            require(
                not attempt and j["error_code"] == "PROVIDER_PROFILE_CHANGED", "INVALID_STATE", 409
            )
            next_stage = j["stage"]
        elif decision == "resume_read":
            require(
                not attempt and j["stage"] in ("separate_poll", "asr_poll", "collect_stems"),
                "INVALID_STATE",
                409,
            )
            next_stage = j["stage"]
        elif decision == "confirmed_terminal":
            next_stage = None
        else:
            raise Problem(422, "INVALID_DECISION")
        if attempt:
            db.run(
                """UPDATE provider_attempts SET state=:state,external_id=:external,resolved_at=:at,evidence=:e WHERE id=:i""",
                state=decision,
                external=provider_id,
                at=now(),
                e=evidence,
                i=attempt,
            )
            cp.pop("intent")
        db.insert(
            "audit_log",
            id=uid(),
            actor=operator,
            room_id=j["room_id"],
            operation="job." + decision,
            object_id=job_id,
            detail=encode(
                {"evidence": evidence, "sender_fenced": old_sender_fenced, "attempt": attempt}
            ),
            created_at=now(),
        )
        save(
            db,
            j,
            cp,
            "running" if next_stage else "failed",
            next_stage or j["stage"],
            None if next_stage else "OPERATOR_CONFIRMED_FAILURE",
        )


class Worker:
    def __init__(self, app):
        self.db = app.state.cloud
        self.objects = app.state.objects
        self.cfg = app.state.cfg
        self.api = app.state.providers

    def claim(self):
        with tx(self.db) as db:
            q = """SELECT * FROM jobs WHERE state IN ('accepted','running','reconciling')
                AND next_run<=:at AND (lease_until IS NULL OR lease_until<=:at) LIMIT 1"""
            j = db.one(q + (" FOR UPDATE SKIP LOCKED" if db.postgres else ""), at=now())
            if not j:
                return None
            cp = json.loads(j["checkpoint"])
            if j["state"] == "reconciling":
                save(db, j, cp, "manual_review", j["stage"], j["error_code"])
                return None
            if cp.get("intent"):
                reconcile(db, j, cp, "SUBMIT_UNCERTAIN", self.cfg)
                return None
            j["epoch"] += 1
            db.run(
                "UPDATE jobs SET epoch=:epoch,lease_until=:lease WHERE id=:id",
                epoch=j["epoch"],
                lease=now(LEASE),
                id=j["id"],
            )
            return j, cp

    @staticmethod
    def owned(db, j):
        current = retrieve(db, j["id"])
        return (
            current["epoch"] == j["epoch"]
            and current["state"] in ("running", "accepted")
            and current["lease_until"]
            and current["lease_until"] > now()
        )

    def authorize(self, db, j, ops):
        rights = grants(db, j["room_id"], j["source_id"])
        require(not check(rights, ops), "SOURCE_NOT_ALLOWED", 403)

    def paid(self, j, cp, payload, call):
        with tx(self.db) as db:
            if not self.owned(db, j):
                raise Uncertain
            self.authorize(db, j, {"М.02" if j["stage"] == "separate_submit" else "М.03"})
            attempt = uid("A-")
            db.insert(
                "provider_attempts",
                id=attempt,
                job_id=j["id"],
                stage=j["stage"],
                fingerprint=digest(encode(payload)),
                intent_at=now(),
                state="intent",
            )
            cp["intent"] = attempt
            db.run("UPDATE jobs SET checkpoint=:cp WHERE id=:i", cp=encode(cp), i=j["id"])
        # If this process dies now the next worker can only reconcile, never POST again.
        with tx(self.db) as db:
            if not self.owned(db, j):
                raise Uncertain
            self.authorize(db, j, {"М.02" if j["stage"] == "separate_submit" else "М.03"})
        return call(payload)

    def process(self, j, cp):
        stage = j["stage"]
        store = self.objects
        if now() >= cp["deadline"]:
            if stage.endswith("_poll"):
                raise Uncertain
            raise Problem(422, "STAGE_TIMEOUT")
        with tx(self.db, read=True) as db:
            if stage in ("intake", "separate_submit", "asr_submit", "build", "publish"):
                self.authorize(
                    db,
                    j,
                    {
                        "intake": {"М.01"},
                        "separate_submit": {"М.02"},
                        "asr_submit": {"М.03"},
                        "build": {"М.04", "М.05"},
                        "publish": {"М.06", "М.07"},
                    }[stage],
                )
        demo = self.cfg.data / "sample.mp3"
        if stage == "intake":
            data = store.get(j["input_hash"])
            if self.cfg.demo and demo.exists() and digest(demo.read_bytes()) == j["input_hash"]:
                cp["fixture"] = True
            else:
                require(
                    not self.cfg.demo and self.cfg.lalal_key and self.cfg.assembly_key,
                    "PROVIDERS_NOT_CONFIGURED",
                    422,
                )
                cp["profiles"] = self.api.profiles
                cp["requested_model"] = self.cfg.speech_model
            return "separate_submit", 0
        if cp.get("fixture"):
            return self.fixture(j, cp)
        profile = (
            "separation"
            if stage in ("separate_submit", "separate_poll", "collect_stems")
            else "speech"
        )
        if (
            stage not in ("build", "publish")
            and cp.get("profiles")
            and cp["profiles"][profile] != self.api.profiles[profile]
        ):
            raise ProfileChanged
        if stage == "separate_submit":
            expiry = cp.get("source_receipt", {}).get("expires")
            if "provider_source_id" not in cp or (
                type(expiry) in (float, int) and expiry <= time.time()
            ):
                source = self.api.upload_source(store.get(j["input_hash"]))
                cp["source_receipt"] = source
                cp["provider_source_id"] = source["id"]
                cp["split_key"] = str(uuid4())
                return stage, 0
            payload = {
                "source_id": cp["provider_source_id"],
                "presets": {"stem": "vocals", "encoder_format": "flac"},
                "idempotency_key": cp["split_key"],
            }
            cp["task_id"] = self.paid(j, cp, payload, self.api.split)
            return "separate_poll", 10
        if stage in ("separate_poll", "collect_stems"):
            tracks = self.api.tracks(cp["task_id"], cp["provider_source_id"])
            if not tracks:
                return stage, 10
            if stage == "separate_poll":
                return "collect_stems", 0
            for role in ("minus", "vocal"):
                if role not in cp:
                    data = self.api.download(tracks[role])
                    length = duration_ms(data)
                    cp[role] = store.put(data)
                    cp[role + "_meta"] = {
                        "size": len(data),
                        "duration_ms": length,
                        "type": "audio/flac",
                        "source": cp["provider_source_id"],
                    }
                    if role == "minus":
                        return stage, 3
            validate_alignment(
                store.get(j["input_hash"]), store.get(cp["minus"]), store.get(cp["vocal"])
            )
            cp["aligned"] = True
            return "asr_submit", 0
        if stage == "asr_submit":
            if "upload_url" not in cp:
                cp["upload_url"] = self.api.upload_vocal(store.get(cp["vocal"]))
                cp["asr_input"] = cp["vocal"]
                return stage, 0
            payload = {
                "audio_url": cp["upload_url"],
                "speech_models": [cp.get("requested_model", self.cfg.speech_model)],
                **(
                    {"language_code": cp["requested_language"]}
                    if cp.get("requested_language")
                    else {"language_detection": True}
                ),
                "filter_profanity": False,
                "format_text": False,
            }
            cp["transcript_id"] = self.paid(j, cp, payload, self.api.transcribe)
            return "asr_poll", 5
        if stage == "asr_poll":
            data = self.api.transcript(cp["transcript_id"], cp.get("requested_language"))
            if not data:
                return stage, 5
            build_captions(j["candidate_id"], cp["minus_meta"]["duration_ms"], data["words"])
            normalized = []
            for i, word in enumerate(data["words"]):
                quality = word.get("confidence")
                normalized.append(
                    {
                        "index": i,
                        "text": word["text"],
                        "start": word["start"],
                        "end": word["end"],
                        "confidence": quality
                        if type(quality) in (float, int) and 0 <= quality <= 1
                        else None,
                    }
                )
            cp["asr_response_hash"] = digest(encode(data))
            cp["transcript"] = store.put(encode(normalized).encode())
            cp["language"] = data.get("language_code") or cp.get("requested_language")
            cp["model"] = data.get("speech_model_used")
            return "build", 0
        if stage == "build":
            require(cp["asr_input"] == cp["vocal"] and cp["aligned"], "AUDIO_INVALID", 422)
            minus = store.get(cp["minus"])
            words = json.loads(store.get(cp["transcript"]))
            duration = duration_ms(minus)
            caps = build_captions(j["candidate_id"], duration, words)
            cp["duration_ms"] = duration
            cp["algorithm"] = "bis-lines-v1/G1200-N4-C32"
            cp["warnings"] = []
            if cp.get("requested_language") and cp.get("language") != cp["requested_language"]:
                cp["warnings"].append("LANGUAGE_CHANGED")
            if cp.get("model") and cp["model"] != cp.get("requested_model", self.cfg.speech_model):
                cp["warnings"].append("MODEL_CHANGED")
            if any(
                not isinstance(w.get("confidence"), (float, int)) or not 0.7 <= w["confidence"] <= 1
                for w in words
            ):
                cp["warnings"].append("LOW_CONFIDENCE")
            if any(len(w["text"]) > 32 for w in words):
                cp["warnings"].append("LONG_WORD")
            cp["manifest"] = package(store, j["candidate_id"], minus, caps)
            return "publish", 0
        require(stage == "publish", "INVALID_STAGE", 422)
        for f in cp["manifest"]["files"]:
            store.get(f["sha256"])
        return "done", 0

    def fixture(self, j, cp):
        # Only the bundled synthesized sample can take this no-cost path.
        from ..demo import sample_captions

        stages = [
            "separate_submit",
            "separate_poll",
            "collect_stems",
            "asr_submit",
            "asr_poll",
            "build",
            "publish",
            "done",
        ]
        if j["stage"] == "build":
            caps = sample_captions(3, j["candidate_id"], cp["duration_ms"])
            cp["manifest"] = package(
                self.objects,
                j["candidate_id"],
                self.objects.get(j["input_hash"]),
                caps,
                "audio/mpeg",
            )
            cp["warnings"] = ["FIXTURE"]
        return stages[stages.index(j["stage"]) + 1], 0.5

    def tick(self):
        task = self.claim()
        if not task:
            return False
        j, cp = task
        error = None
        try:
            stage, delay = self.process(j, cp)
        except (
            Problem,
            Later,
            Uncertain,
            httpx.HTTPError,
            ValueError,
            TypeError,
            KeyError,
            OSError,
        ) as exc:
            error = exc
        except Exception as exc:
            log.error("worker %s: %s", j["correlation_id"], type(exc).__name__)
            error = Uncertain()
        with tx(self.db) as db:
            if not self.owned(db, j):
                return False
            if error is not None:
                if isinstance(error, ProfileChanged):
                    reconcile(db, j, cp, "PROVIDER_PROFILE_CHANGED", self.cfg)
                elif cp.get("intent") or isinstance(error, Uncertain):
                    reconcile(
                        db,
                        j,
                        cp,
                        "SUBMIT_UNCERTAIN" if cp.get("intent") else "CHECK_PROVIDER",
                        self.cfg,
                    )
                elif isinstance(error, Problem):
                    save(db, j, cp, "failed", j["stage"], error.code)
                else:
                    cp["retries"] = cp.get("retries", 0) + 1
                    remaining = (
                        datetime.fromisoformat(cp["deadline"]) - datetime.fromisoformat(now())
                    ).total_seconds()
                    if cp["retries"] >= 6 or getattr(error, "wait", 0) >= remaining:
                        reconcile(db, j, cp, "CHECK_PROVIDER", self.cfg)
                    else:
                        delay = max(
                            getattr(error, "wait", 0), min(60, 2 ** cp["retries"]) + random.random()
                        )
                        save(
                            db,
                            j,
                            cp,
                            "running",
                            j["stage"],
                            "PROVIDER_RETRY",
                            min(remaining, delay),
                        )
                return True
            if "intent" in cp:
                db.run(
                    "UPDATE provider_attempts SET state='accepted',external_id=:x,resolved_at=:at WHERE id=:i",
                    x=cp["task_id"] if stage == "separate_poll" else cp["transcript_id"],
                    at=now(),
                    i=cp.pop("intent"),
                )
            if stage == "done":
                db.lock("venue:" + j["venue_id"])
                try:
                    self.authorize(db, j, {"М.04", "М.05", "М.06", "М.07"})
                except Problem as e:
                    save(db, j, cp, "failed", j["stage"], e.code)
                    return True
                src = db.one("SELECT * FROM sources WHERE id=:s", s=j["source_id"])
                publish_version(
                    db,
                    src,
                    j["venue_id"],
                    j["candidate_id"],
                    cp["manifest"],
                    cp["duration_ms"],
                    "ai",
                )
                j.update(result_version_id=j["candidate_id"], manifest_rev="m1")
                save(db, j, cp, "succeeded", "publish")
            else:
                save(db, j, cp, "running", stage, delay=delay)
            return True
