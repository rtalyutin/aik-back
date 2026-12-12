"""SA-14..19 at the HTTP boundary. Transport is mocked only for paid services."""

import json
from collections import Counter
from uuid import UUID

import httpx
import pytest
from conftest import C, L
from test_media import audio

from bis.cloud.providers import Providers, retry_after
from bis.cloud.worker import resolve
from bis.common import Problem, digest, now
from bis.db import tx
from bis.rights import AI


class RecordedProviders:
    def __init__(self, bar):
        self.by_path = Counter()
        self.inputs = []
        self.fail = None
        self.language = "ru"
        self.words = [
            dict(text="Снова", start=0, end=350, confidence=0.98),
            dict(text="свет.", start=360, end=900),
        ]
        self.mp3 = audio(bar.cfg.data / "input.mp3")
        self.vocal = audio(bar.cfg.data / "vocal.flac")
        # A second stem with different bytes, but synchronized on the same timeline.
        self.minus = b""
        import subprocess

        path = bar.cfg.data / "minus.flac"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-i",
                str(bar.cfg.data / "vocal.flac"),
                "-af",
                "volume=0.7",
                str(path),
            ],
            check=True,
        )
        self.minus = path.read_bytes()

    def __call__(self, r):
        path = r.url.path
        self.by_path[path] += 1
        self.inputs.append((path, r.method, r.content))
        if self.fail == path:
            raise httpx.ReadTimeout("test response lost")
        if path == "/api/v1/upload/":
            return httpx.Response(
                200, json=dict(id="src", size=len(r.content), duration=2, expires=2500000000)
            )
        if path == "/api/v1/split/stem_separator/":
            return httpx.Response(200, json=dict(task_id="task1"))
        if path == "/api/v1/check/":
            if self.by_path[path] == 1:
                return httpx.Response(429, headers={"retry-after": "12"})
            if self.by_path[path] == 2:
                return httpx.Response(200, json=dict(result={"task1": {"status": "progress"}}))
            tracks = [
                dict(type="stem", label="vocals", url="https://d.lalal.ai/vocal"),
                dict(type="back", label="no_vocals", url="https://d.lalal.ai/minus"),
            ]
            return httpx.Response(
                200,
                json=dict(
                    result={
                        "task1": {
                            "status": "success",
                            "source_id": "src",
                            "result": {"tracks": tracks},
                        }
                    }
                ),
            )
        if path == "/minus":
            return httpx.Response(200, content=self.minus)
        if path == "/vocal":
            if self.by_path[path] == 1:
                return httpx.Response(502)
            return httpx.Response(200, content=self.vocal)
        if path == "/v2/upload":
            return httpx.Response(
                200, json=dict(upload_url="https://cdn.assemblyai.com/upload/example-voice")
            )
        if path == "/v2/transcript":
            return httpx.Response(200, json={"id": "transcript1"})
        if path == "/v2/transcript/transcript1":
            if self.by_path[path] == 1:
                return httpx.Response(
                    200, json=dict(id="transcript1", status="processing", words=None)
                )
            return httpx.Response(
                200,
                json=dict(
                    id="transcript1",
                    status="completed",
                    language_code=self.language,
                    speech_model_used="assemblyai-stt-3-7",
                    words=self.words,
                ),
            )
        raise AssertionError(path)


@pytest.fixture
def pipeline(bar, request):
    fake = RecordedProviders(bar)
    bar.cfg.demo = False
    bar.cfg.station_key = "demo-only-station"
    bar.cfg.lalal_key = "test-key"
    bar.cfg.assembly_key = "test-project"
    provider = Providers(bar.cfg, transport=httpx.MockTransport(fake))
    bar.app.state.worker.api = provider
    source = bar.admin(
        "POST",
        "/sources",
        dict(
            room_id="R1",
            origin_ref="record#42",
            source_revision="rev2",
            recording="Группа — Снова свет · Тест",
            kind="venue_mp3",
            language_code=getattr(request, "param", None),
            sha256=digest(fake.mp3),
            expected_revision=0,
        ),
    )
    fake.source = source["source_id"]
    fake.grant = bar.admin(
        "POST",
        "/sources/" + fake.source + "/grants",
        dict(
            room_id="R1",
            expected_revision=0,
            operations=sorted(AI),
            territory="RU",
            valid_from=now(-10),
            valid_until=None,
            evidence_ref="licence#42",
            verification_state="confirmed",
        ),
    )
    fake.receipt = bar.upload(source=fake.source, data=fake.mp3)
    fake.status = lambda: bar.get(fake.receipt["status_url"])
    yield fake
    provider.client.close()


def run(bar, provider):
    for _ in range(25):
        state = provider.status()
        if state["state"] not in ("running", "accepted"):
            return state
        bar.tick()
    raise AssertionError(state)


def test_end_to_end_adapters_with_transient_reads(bar, pipeline):
    p = pipeline
    initial = bar.queue()
    result = run(bar, p)
    assert result["state"] == "succeeded", result
    assert p.inputs[0][2] == p.mp3
    split = json.loads(p.inputs[1][2])
    assert split["presets"] == {"stem": "vocals", "encoder_format": "flac"}
    assert UUID(split["idempotency_key"]).version == 4
    assert p.by_path["/minus"] == 1 and p.by_path["/vocal"] == 2
    assert p.by_path["/api/v1/split/stem_separator/"] == p.by_path["/v2/transcript"] == 1
    assert next(x[2] for x in p.inputs if x[0] == "/v2/upload") == p.vocal != p.minus
    asr = json.loads(next(x[2] for x in p.inputs if x[0] == "/v2/transcript"))
    assert asr["language_detection"] and "language_code" not in asr
    assert asr["speech_models"] == ["assemblyai-stt-3-7"]
    bar.sync()
    page = bar.get(C + result["page_url"])
    assert page["warnings"] == ["LOW_CONFIDENCE"]
    assert page["assignment"]["mode"] == "preview" and page["reference_ref"] is None
    assert bar.queue() == initial
    assert all(
        x["version_id"] != result["result_version_id"]
        for x in bar.get(L + "/catalog/versions")["items"]
    )
    with tx(bar.cloud, read=True) as db:
        cp = json.loads(db.value("SELECT checkpoint FROM jobs"))
        assert cp["vocal"] == cp["asr_input"] == digest(p.vocal)
        assert cp["minus"] == digest(p.minus)
        assert db.value("SELECT COUNT(*) FROM provider_attempts WHERE state='accepted'") == 2


@pytest.mark.parametrize(
    "endpoint,external",
    [("/api/v1/split/stem_separator/", "task1"), ("/v2/transcript", "transcript1")],
)
def test_uncertain_paid_post_keeps_slot_until_evidence(bar, pipeline, endpoint, external):
    p = pipeline
    p.fail = endpoint
    state = run(bar, p)
    assert state["state"] == "reconciling" and state["error_code"] == "SUBMIT_UNCERTAIN"
    bar.tick()
    assert p.status()["state"] == "manual_review"
    for _ in range(3):
        bar.tick()
    assert p.by_path[endpoint] == 1
    assert bar.upload(source=p.source, data=p.mp3, status=409, code="SLOT_BUSY")
    with pytest.raises(Problem):
        resolve(bar.cloud, state["job_id"], "attach", "", external)
    with pytest.raises(Problem):
        resolve(bar.cloud, state["job_id"], "confirmed_not_started", "unfenced")
    p.fail = None
    resolve(bar.cloud, state["job_id"], "attach", "provider receipt", external)
    assert run(bar, p)["state"] == "succeeded"
    assert p.by_path[endpoint] == 1


def test_worker_lease_race_and_crash_with_durable_intent(bar, pipeline):
    bar.tick()
    bar.tick()
    worker = bar.app.state.worker
    j, cp = worker.claim()
    assert not worker.claim()
    with tx(bar.cloud) as db:
        db.run("UPDATE jobs SET lease_until=:t", t=now(-5))
    newer, newcp = worker.claim()
    assert newer["epoch"] > j["epoch"]
    sent = []
    from bis.cloud.providers import Uncertain

    with pytest.raises(Uncertain):
        worker.paid(j, cp, {}, lambda payload: sent.append(payload))
    worker.paid(newer, newcp, {"one": "operation"}, lambda payload: sent.append(payload))
    assert len(sent) == 1
    with tx(bar.cloud) as db:
        db.run("UPDATE jobs SET lease_until=:t", t=now(-5))
    assert not worker.claim()
    assert pipeline.status()["state"] == "reconciling"
    resolve(
        bar.cloud,
        j["id"],
        "confirmed_not_started",
        "no request in provider records, old worker stopped",
        old_sender_fenced=True,
    )
    assert run(bar, pipeline)["state"] == "succeeded"
    with tx(bar.cloud, read=True) as db:
        assert (
            db.value("SELECT COUNT(*) FROM provider_attempts WHERE state='confirmed_not_started'")
            == 1
        )


@pytest.mark.parametrize(
    "lang,words,code",
    [
        ("ru", [], "EMPTY_TRANSCRIPT"),
        ("fr", None, "UNSUPPORTED_LANGUAGE"),
        (None, None, "LANGUAGE_UNDETERMINED"),
        ("en", [{"text": "x", "start": 100, "end": 10}], "CAPTIONS_INVALID"),
    ],
)
def test_final_errors_do_not_publish(bar, pipeline, lang, words, code):
    pipeline.language = lang
    if words is not None:
        pipeline.words = words
    result = run(bar, pipeline)
    assert result["state"] == "failed" and result["error_code"] == code
    assert not result["result_version_id"]
    assert bar.queue()["queue_rev"] == 3


def test_revoke_before_provider_submit(bar, pipeline):
    bar.tick()
    bar.admin(
        "POST",
        "/grants/" + pipeline.grant["grant_id"] + "/revoke",
        dict(reason="expired document", expected_revision=1),
    )
    state = run(bar, pipeline)
    assert state["state"] == "failed" and not pipeline.inputs


def test_retry_after():
    assert retry_after("120") == 120
    assert retry_after("unparseable") == 60
    assert retry_after("Sat, 01 Jan 2000 01:00:00 GMT") == 0


def test_erasure_requires_separate_provider_evidence(bar, pipeline):
    from bis.cloud.erasure import attest, erase
    from bis.common import Problem

    kwargs = dict(operator="dpo", evidence="policy memo", due_at=now(21600), apply=True)
    key = pipeline.receipt["job_id"]
    with pytest.raises(Problem, match="JOB_NOT_TERMINAL"):
        erase(bar.cloud, bar.app.state.objects, "job", key, **kwargs)
    job = run(bar, pipeline)
    assert job["state"] == "succeeded"
    result = erase(bar.cloud, bar.app.state.objects, "job", key, **kwargs)
    copies = {t["destination"]: t["state"] for t in result["copies"]}
    assert copies == dict(cloud="confirmed", assembly="pending", lalal="pending", backups="pending")
    case = result["id"]
    assert attest(bar.cloud, case, "assembly", "error", "dpo", "refusal")["state"] == "error"
    assert (
        attest(bar.cloud, case, "assembly", "confirmed", "dpo", "expiry receipt")["state"]
        == "pending"
    )
    assert (
        attest(bar.cloud, case, "lalal", "confirmed", "dpo", "vendor proof")["state"] == "pending"
    )
    assert (
        attest(bar.cloud, case, "backups", "confirmed", "dpo", "rotation")["state"] == "confirmed"
    )
    with tx(bar.cloud, read=True) as db:
        cp = json.loads(db.value("SELECT checkpoint FROM jobs WHERE id=:i", i=key))
        assert not cp.get("upload_url")
    bar.sync()
    assert bar.app.state.objects.get(cp["minus"]) == pipeline.minus
    with pytest.raises(FileNotFoundError):
        bar.app.state.objects.get(cp["vocal"])


@pytest.mark.parametrize("pipeline,returned", [("ru", None), ("ru", "en")], indirect=["pipeline"])
def test_explicit_language_and_different_result(bar, pipeline, returned):
    pipeline.language = returned
    result = run(bar, pipeline)
    assert result["state"] == "succeeded"
    payload = json.loads(next(x[2] for x in pipeline.inputs if x[0] == "/v2/transcript"))
    assert payload["language_code"] == "ru" and "language_detection" not in payload
    with tx(bar.cloud, read=True) as db:
        cp = json.loads(db.value("SELECT checkpoint FROM jobs"))
        assert cp["language"] == (returned or "ru")
        assert ("LANGUAGE_CHANGED" in cp["warnings"]) == (returned == "en")


def test_wrong_speech_region_blocks_all_io_until_restored(bar, pipeline):
    worker = bar.app.state.worker
    for _ in range(25):
        if pipeline.status()["stage"] == "asr_poll":
            break
        bar.tick()
    assert pipeline.by_path["/v2/transcript"] == 1
    original = worker.api
    calls = len(pipeline.inputs)
    worker.api = Providers(
        bar.cfg.model_copy(update=dict(assembly_region="eu", assembly_project="another")),
        transport=httpx.MockTransport(pipeline),
    )
    try:
        assert worker.api.assembly == "https://api.eu.assemblyai.com/v2"
        state = run(bar, pipeline)
        assert state["state"] == "reconciling" and state["error_code"] == "PROVIDER_PROFILE_CHANGED"
        assert len(pipeline.inputs) == calls
        resolve(bar.cloud, state["job_id"], "resume_profile", "operator verification")
        assert run(bar, pipeline)["state"] == "reconciling"
        assert len(pipeline.inputs) == calls
    finally:
        worker.api.client.close()
        worker.api = original
    resolve(bar.cloud, state["job_id"], "resume_profile", "restored")
    assert run(bar, pipeline)["state"] == "succeeded"
    assert pipeline.by_path["/v2/transcript"] == 1
    with tx(bar.cloud, read=True) as db:
        cp = db.value("SELECT checkpoint FROM jobs")
        assert "test-project" not in cp and "test-key" not in cp
