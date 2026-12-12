"""LALAL.AI v1 and AssemblyAI v2. No access keys or signed URLs in logs."""

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

from ..common import Problem, digest, require


class Later(Exception):
    def __init__(self, wait=0, reason="UPSTREAM_UNAVAILABLE"):
        self.wait = wait
        self.reason = reason


class Uncertain(Exception):
    pass


class ProfileChanged(Uncertain):
    """Never submit, replay or poll a job in an unrelated API project."""


def retry_after(value):
    """Retry-After can be a number of seconds or an HTTP date."""
    try:
        if value.isascii() and value.isdecimal():
            return min(int(value[:12]), 86400)
        return min(
            86400, max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
        )
    except (ValueError, TypeError, OverflowError):
        return 60


def external_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", value):
        raise Uncertain
    return value


class Providers:
    lalal = "https://www.lalal.ai/api/v1"

    def __init__(self, cfg, transport=None):
        self.cfg = cfg
        self.assembly = (
            "https://api.eu.assemblyai.com/v2"
            if cfg.assembly_region == "eu"
            else "https://api.assemblyai.com/v2"
        )
        self.profiles = {
            "separation": {"origin": self.lalal, "credential_ref": digest(cfg.lalal_key)},
            "speech": {
                "origin": self.assembly,
                "region": cfg.assembly_region,
                "project_ref": cfg.assembly_project or digest(cfg.assembly_key),
                "credential_ref": digest(cfg.assembly_key),
            },
        }
        self.client = httpx.Client(
            timeout=httpx.Timeout(45, connect=8), transport=transport, follow_redirects=False
        )
        self.split_auth = {"X-License-Key": cfg.lalal_key}
        self.asr_auth = {"Authorization": cfg.assembly_key}

    def call(self, method, url, **kwargs):
        response = self.client.request(method, url, **kwargs)
        if response.status_code == 429:
            retry = response.headers.get("retry-after", "")
            raise Later(retry_after(retry), "RATE_LIMIT")
        if response.status_code >= 500:
            raise Later()
        if response.status_code in (401, 403, 404):
            raise Uncertain
        if not response.is_success:
            raise Problem(422, "PROVIDER_REJECTED")
        data = response.json()
        if not isinstance(data, dict):
            raise Uncertain
        return data

    def upload_source(self, data):
        r = self.call(
            "POST",
            self.lalal + "/upload/",
            content=data,
            headers={
                **self.split_auth,
                "Content-Type": "application/octet-stream",
                "Content-Disposition": 'attachment; filename="input.mp3"',
            },
        )
        require(r.get("size") == len(data), "SOURCE_MISMATCH", 422)
        return {
            "id": external_id(r.get("id")),
            "size": len(data),
            "duration": r.get("duration"),
            "expires": r.get("expires"),
        }

    def split(self, payload):
        data = self.call(
            "POST", self.lalal + "/split/stem_separator/", headers=self.split_auth, json=payload
        )
        return external_id(data.get("task_id"))

    def tracks(self, task_id, source):
        d = self.call(
            "POST", self.lalal + "/check/", headers=self.split_auth, json={"task_ids": [task_id]}
        )
        task = d.get("result", {}).get(task_id, {})
        state = task.get("status")
        if state == "progress":
            return None
        if state in ("cancelled", "error"):
            if (task.get("error") or {}).get("code") == "server_error":
                raise Later()
            raise Problem(422, "SEPARATION_FAILED")
        if state != "success" or task.get("source_id") != source:
            raise Uncertain
        items = task["result"]["tracks"]
        found = {}
        for name, kind, label in (("vocal", "stem", "vocals"), ("minus", "back", "no_vocals")):
            matches = [t for t in items if t.get("type") == kind and t.get("label") == label]
            if len(matches) != 1:
                raise Later(10, "STEMS_INVALID")
            found[name] = matches[0]["url"]
        return found

    def download(self, url):
        parsed = urlsplit(url)
        require(
            parsed.scheme == "https"
            and parsed.hostname in ("d.lalal.ai", "www.lalal.ai", "lalal.ai")
            and not parsed.username
            and not parsed.password
            and parsed.port in (None, 443),
            "STEMS_INVALID",
            422,
        )
        with self.client.stream("GET", url, headers=self.split_auth) as response:
            if not response.is_success:
                raise Later(10)
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                require(len(data) <= self.cfg.audio_limit_mb * 1024 * 1024, "FILE_TOO_LARGE", 422)
        require(data.startswith(b"fLaC"), "AUDIO_INVALID", 422)
        return bytes(data)

    def upload_vocal(self, vocal):
        result = self.call(
            "POST",
            self.assembly + "/upload",
            headers={**self.asr_auth, "Content-Type": "application/octet-stream"},
            content=vocal,
        )
        url = result["upload_url"]
        require(
            urlsplit(url).scheme == "https"
            and (urlsplit(url).hostname or "").endswith(".assemblyai.com")
            and not urlsplit(url).username
            and not urlsplit(url).password
            and urlsplit(url).port in (None, 443),
            "ASR_UPLOAD_INVALID",
            422,
        )
        return url

    def transcribe(self, payload):
        result = self.call(
            "POST", self.assembly + "/transcript", headers=self.asr_auth, json=payload
        )
        return external_id(result.get("id"))

    def transcript(self, transcript_id, requested_language=None):
        data = self.call(
            "GET",
            self.assembly + "/transcript/" + external_id(transcript_id),
            headers=self.asr_auth,
        )
        if data.get("id") != transcript_id:
            raise Uncertain
        state = data.get("status")
        if state in ("queued", "processing"):
            return None
        if state == "error":
            raise Problem(422, "ASR_FAILED")
        if state != "completed":
            raise Uncertain
        require(data.get("words"), "EMPTY_TRANSCRIPT", 422)
        lang = data.get("language_code") or requested_language
        require(lang, "LANGUAGE_UNDETERMINED", 422)
        require(lang in ("ru", "en"), "UNSUPPORTED_LANGUAGE", 422)
        return data
