"""SA-12/13/14/18. All media is decoded locally before it becomes playable."""

import json
import os
import re
import subprocess
import tempfile
from fractions import Fraction
from functools import cache
from pathlib import Path

import numpy as np
from jsonschema import Draft202012Validator

from .common import Problem, digest, encode, require


@cache
def schema(name):
    return Draft202012Validator(
        json.loads((Path(__file__).parent / "schemas" / f"{name}.json").read_bytes())
    )


def validate_captions(captions, version_id, duration_ms):
    require(schema("captions").is_valid(captions), "CAPTIONS_SCHEMA", 422)
    require(captions["version_id"] == version_id, "CAPTIONS_VERSION", 422)
    require(captions["duration_ms"] == duration_ms, "CAPTIONS_DURATION", 422)
    seen = set()
    prev = 0
    for line in captions["lines"]:
        require(line["line_id"] not in seen, "CAPTIONS_TIMELINE", 422)
        seen.add(line["line_id"])
        for i, w in enumerate(line["words"]):
            a, b = w["start_ms"], w["end_ms"]
            require(
                type(a) is int and type(b) is int and prev <= a < b <= duration_ms,
                "CAPTIONS_TIMELINE",
                422,
                line_id=line["line_id"],
                index=i,
            )
            prev = b


def build_captions(version, duration, words, offset_ms=0):
    require(isinstance(words, list) and words, "EMPTY_TRANSCRIPT", 422)
    lines = []
    prev = 0
    for i, w in enumerate(words):
        require(
            isinstance(w, dict)
            and isinstance(w.get("text"), str)
            and w["text"].strip()
            and type(w.get("start")) is int
            and type(w.get("end")) is int,
            "CAPTIONS_INVALID",
            422,
            index=i,
        )
        start, end = w["start"] + offset_ms, w["end"] + offset_ms
        require(
            0 <= w["start"] and prev <= start < end <= duration, "CAPTIONS_INVALID", 422, index=i
        )
        word = w["text"].strip()
        current = lines[-1]["words"] if lines else []
        if (
            not current
            or len(current) >= 4
            or start - prev >= 1200
            or current[-1]["text"].endswith((".", "!", "?", "…"))
            or sum(len(item["text"]) + 1 for item in current) + len(word) > 32
        ):
            lines.append({"line_id": f"L{len(lines) + 1}", "words": []})
        lines[-1]["words"].append({"text": word, "start_ms": start, "end_ms": end})
        prev = end
    result = {
        "schema_version": "1.0",
        "version_id": version,
        "duration_ms": duration,
        "lines": lines,
    }
    validate_captions(result, version, duration)
    return result


def mp3_frames(data, segments=None):
    """Check all MPEG Layer III frame boundaries, including a truncated last frame.
    A partial final frame is not always reported by the FFmpeg MP3 demuxer.
    """
    end = len(data)
    pos = 0
    while data[pos : pos + 3] == b"ID3":
        require(pos + 10 <= end, "INVALID_MP3", 422)
        size = 0
        for b in data[pos + 6 : pos + 10]:
            require(b < 128, "INVALID_MP3", 422)
            size = size * 128 + b
        pos += 10 + size
    if data[-128:-125] == b"TAG":
        end -= 128
    rate = None
    count = 0
    nominal = {}
    while pos < end:
        header = int.from_bytes(data[pos : pos + 4], "big")
        ver = (header >> 19) & 3
        layer = (header >> 17) & 3
        bitrate = (header >> 12) & 15
        sample = (header >> 10) & 3
        pad = (header >> 9) & 1
        require(
            header >> 21 == 2047 and ver != 1 and layer == 1 and 0 < bitrate < 15 and sample < 3,
            "INVALID_MP3",
            422,
        )
        hz = [44100, 48000, 32000][sample] // {3: 1, 2: 2, 0: 4}[ver]
        if segments is not None and rate != hz:
            segments.append((pos, hz))
        rate = hz
        nominal[hz] = nominal.get(hz, 0) + (1152 if ver == 3 else 576)
        # Bound long, low-bitrate inputs before constructing a per-frame report.
        # Ten seconds of slack easily covers MPEG delay/padding and the Xing frame.
        if count % 1024 == 0:
            require(sum(n / r for r, n in nominal.items()) <= 610, "DURATION_EXCEEDED", 422)
        kbps = (
            [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
            if ver == 3
            else [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
        )[bitrate]
        pos += (144000 if ver == 3 else 72000) * kbps // hz + pad
        count += 1
    require(count > 0 and pos == end, "INVALID_MP3", 422)
    return rate


def segmented_duration(path, segments):
    """Sum decoded packet samples at their original rates, before resampling or rounding."""
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-err_detect",
            "explode",
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            "mp3",
            "-select_streams",
            "a:0",
            "-show_entries",
            "frame=pkt_pos,nb_samples",
            "-of",
            "csv=p=0",
            path,
        ],
        capture_output=True,
        check=True,
        timeout=60,
    )
    require(not probe.stderr, "INVALID_MP3", 422)
    totals = {}
    part = 0
    previous = -1
    for packet in probe.stdout.splitlines():
        pos, samples = map(int, packet.split(b","))
        require(
            pos > previous and pos >= segments[0][0] and 0 < samples <= 1152, "INVALID_MP3", 422
        )
        while part + 1 < len(segments) and pos >= segments[part + 1][0]:
            part += 1
        hz = segments[part][1]
        totals[hz] = totals.get(hz, 0) + samples
        previous = pos
    require(part == len(segments) - 1 and totals, "INVALID_MP3", 422)
    return sum(Fraction(n, r) for r, n in totals.items())


def _decode(data: bytes, *, upload=False, resample=None):
    """Decode a seekable input so gapless MP3 padding is honored. Return mono PCM."""
    failure = "INVALID_MP3" if upload else "AUDIO_INVALID"
    require(data, failure, 422)
    segments = []
    if upload:
        mp3_frames(data, segments)
    try:
        with tempfile.NamedTemporaryFile() as f:
            f.write(data)
            f.flush()
            info = json.loads(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-protocol_whitelist",
                        "file",
                        "-format_whitelist",
                        "mp3,flac,wav",
                        "-select_streams",
                        "a",
                        "-show_entries",
                        "stream=codec_name,sample_rate",
                        "-of",
                        "json",
                        f.name,
                    ],
                    stderr=subprocess.DEVNULL,
                    timeout=12,
                )
            )
            require(len(info["streams"]) == 1, failure, 422)
            stream = info["streams"][0]
            require(not upload or stream["codec_name"] == "mp3", failure, 422)
            rate = resample or int(stream["sample_rate"])
            require(8000 <= rate <= 96000, failure, 422)
            duration = segmented_duration(f.name, segments) if len(segments) > 1 else None
            pcm = subprocess.check_output(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-nostdin",
                    "-xerror",
                    "-protocol_whitelist",
                    "file",
                    "-format_whitelist",
                    "mp3,flac,wav",
                    "-i",
                    f.name,
                    "-map",
                    "0:a:0",
                    "-ac",
                    "1",
                    "-ar",
                    str(rate),
                    "-t",
                    "601",
                    "-f",
                    "s16le",
                    "pipe:1",
                ],
                stderr=subprocess.DEVNULL,
                timeout=60,
            )
    except (subprocess.SubprocessError, KeyError, ValueError) as e:
        raise Problem(422, failure) from e
    samples = np.frombuffer(pcm, dtype="<i2")
    require(len(samples) > 0, failure, 422)
    length = duration or Fraction(len(samples), rate)
    require(length <= 600, "DURATION_EXCEEDED", 422)
    if not upload:
        require(samples.any(), failure, 422)
    return samples, rate, int(length * 1000 + Fraction(1, 2))


def decode(data: bytes, *, upload=False, resample=None):
    return _decode(data, upload=upload, resample=resample)[:2]


def duration_ms(data, *, upload=False):
    return _decode(data, upload=upload)[2]


def validate_alignment(source, minus, vocal):
    """Use only the zero-offset two-stem profile. Compare early/late signal,
    not just duration. Reject uncertain or drifting material for manual review.
    """
    x, y, z = (decode(data, resample=8000)[0].astype(np.float32) for data in (source, minus, vocal))
    require(len(y) == len(z) and abs(len(x) - len(y)) <= 400, "AUDIO_INVALID", 422)
    n = min(len(x), len(y))
    require(n >= 1600, "AUDIO_INVALID", 422)
    for part in (slice(0, n // 2), slice(n // 2, n)):
        a = x[part]
        b = y[part] + z[part]
        scale = float(np.linalg.norm(a) * np.linalg.norm(b))
        require(scale > 0 and float(a @ b) / scale > 0.70, "AUDIO_INVALID", 422)


def write_atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
            fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            Path(f.name).unlink(missing_ok=True)


class Objects:
    """Immutable SHA-256 object names. No client-controlled filesystem paths."""

    def __init__(self, cfg):
        self.root = cfg.data / "objects"
        self.bucket = cfg.s3_bucket
        if self.bucket:
            import boto3

            self.s3 = boto3.client("s3", endpoint_url=cfg.s3_endpoint)

    def put(self, data: bytes):
        key = digest(data)
        if self.bucket:
            from botocore.exceptions import ClientError

            try:
                self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, IfNoneMatch="*")
            except ClientError as exc:
                if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                    raise
                # The same hash already exists. The read below must still prove its contents.
        else:
            write_atomic(self.root / key, data)
        self.get(key)
        return key

    def delete(self, key):
        require(len(key) == 64 and all(c in "0123456789abcdef" for c in key), "INVALID_OBJECT", 422)
        if self.bucket:
            from botocore.exceptions import ClientError

            self.s3.delete_object(Bucket=self.bucket, Key=key)
            try:
                self.s3.head_object(Bucket=self.bucket, Key=key)
            except ClientError as error:
                if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                    return
                raise
            raise Problem(409, "DELETE_NOT_CONFIRMED")
        path = self.root / key
        require(not path.is_symlink() and not self.root.is_symlink(), "UNSAFE_PATH", 409)
        path.unlink(missing_ok=True)
        if self.root.is_dir():
            fd = os.open(self.root, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        require(not path.exists(), "DELETE_NOT_CONFIRMED", 409)

    def get(self, key):
        require(len(key) == 64 and all(c in "0123456789abcdef" for c in key), "INVALID_OBJECT", 422)
        if self.bucket:
            stream = self.s3.get_object(Bucket=self.bucket, Key=key)["Body"]
            try:
                data = stream.read()
            finally:
                stream.close()
        else:
            data = (self.root / key).read_bytes()
        require(digest(data) == key, "HASH_MISMATCH", 422)
        return data


def package(objects, version, minus, captions, mime="audio/flac"):
    duration = duration_ms(minus)
    validate_captions(captions, version, duration)
    files = []
    for role, content, media_type in (
        ("minus", minus, mime),
        ("captions", encode(captions).encode(), "application/json"),
    ):
        sha = objects.put(content)
        files.append(
            dict(
                role=role,
                file_id=role + "-" + sha[:24],
                size_bytes=len(content),
                media_type=media_type,
                sha256=sha,
            )
        )
    manifest = dict(
        schema_version="1.0",
        version_id=version,
        manifest_rev="m1",
        delivery_kind="cloud",
        locator=f"packs/{version}/m1/manifest",
        files=files,
    )
    require(schema("manifest").is_valid(manifest), "MANIFEST_INVALID", 422)
    return manifest


def check_asset_sizes(manifest, audio_limit_mb):
    require(
        all(
            f["size_bytes"]
            <= (2_000_000 if f["role"] == "captions" else audio_limit_mb * 1024 * 1024)
            for f in manifest["files"]
        ),
        "FILE_TOO_LARGE",
        422,
    )


def validate_manifest(manifest, version, rev):
    require(
        schema("manifest").is_valid(manifest)
        and manifest["version_id"] == version
        and manifest["manifest_rev"] == rev
        and len({f["file_id"] for f in manifest["files"]}) == 2
        and all(
            re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", f["file_id"])
            and type(f["size_bytes"]) is int
            and (
                f["role"] == "captions"
                or f["media_type"] in ("audio/mpeg", "audio/flac", "audio/wav")
            )
            for f in manifest["files"]
        )
        and not any(
            x in (".", "..") for x in [version, rev, *[f["file_id"] for f in manifest["files"]]]
        ),
        "MANIFEST_INVALID",
        422,
    )
