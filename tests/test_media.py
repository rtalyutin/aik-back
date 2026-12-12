import copy
import subprocess
from pathlib import Path

import pytest
from conftest import settings

from bis.common import Problem
from bis.media import (
    Objects,
    build_captions,
    decode,
    duration_ms,
    mp3_frames,
    package,
    validate_alignment,
    validate_captions,
    validate_manifest,
)


def audio(path: Path, samples=32000, hz=16000, frequency=330):
    # Seekable output retains the gapless delay/padding metadata. No network or real songs.
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:sample_rate={hz}",
            "-af",
            f"atrim=end_sample={samples}",
            "-y",
            str(path),
        ],
        check=True,
        timeout=30,
    )
    return path.read_bytes()


def test_full_decode_and_exact_ten_minute_boundary(tmp_path):
    rate = 16000
    data = audio(tmp_path / "ten.mp3", 600 * rate, rate)
    assert duration_ms(data, upload=True) == 600000
    pcm, hz = decode(data, upload=True)
    assert hz == mp3_frames(data) == rate and len(pcm) == 600 * rate
    longer = audio(tmp_path / "too-long.mp3", 600 * rate + 1, rate)
    with pytest.raises(Problem) as e:
        duration_ms(longer, upload=True)
    assert e.value.code == "DURATION_EXCEEDED"
    for damaged in (
        data[:-1],
        data[45:-1],
        data[:5],
        b"",
        b"ID3" + b"\x00" * 12,
        b"no audio",
        audio(tmp_path / "wrong.wav"),
    ):
        with pytest.raises(Problem) as e:
            duration_ms(damaged, upload=True)
        assert e.value.code == "INVALID_MP3"


def test_alignment_detects_unrelated_or_misaligned_tracks(tmp_path):
    x = audio(tmp_path / "source.mp3")
    stem = audio(tmp_path / "stem.flac")
    validate_alignment(x, stem, stem)
    other = audio(tmp_path / "other.flac", frequency=617)
    with pytest.raises(Problem):
        validate_alignment(x, other, other)
    with pytest.raises(Problem):
        validate_alignment(x, stem, audio(tmp_path / "short.flac", samples=25000))


def words(items):
    return [dict(text=text, start=start, end=end) for text, start, end in items]


def test_timeline_preserves_repetition_punctuation_and_offset():
    data = words(
        [("Свет", 0, 400), ("горит.", 450, 900), ("Свет", 10000, 10400), ("горит.", 10450, 10900)]
    )
    result = build_captions("v", 15000, data)
    assert [line["line_id"] for line in result["lines"]] == ["L1", "L2"]
    assert [w["text"] for r in result["lines"] for w in r["words"]] == [w["text"] for w in data]
    en = words(
        [("Dawn", 800, 1100), ("returns", 1200, 1670), ("we", 3500, 3720), ("sing.", 3800, 4110)]
    )
    lines = build_captions("v", 6000, en, 200)["lines"]
    assert [line["words"][0]["start_ms"] for line in lines] == [1000, 3700]
    assert lines[-1]["words"][-1]["end_ms"] == 4310
    with pytest.raises(Problem):
        build_captions("v", 6000, en, -801)
    result["lines"][1]["line_id"] = "L1"
    with pytest.raises(Problem):
        validate_captions(result, "v", 15000)


@pytest.mark.parametrize(
    "data",
    [
        [],
        [("a", 0, 0)],
        [("a", -1, 10)],
        [("a", 0, 1501)],
        [("a", 1100, 1200), ("b", 100, 200)],
        [("a", 120, 230), ("b", 229, 250)],
        [(" ", 0, 500)],
        [("x", True, 200)],
        [("x", 0, 2.1)],
    ],
)
def test_malformed_transcripts_are_not_silently_repaired(data):
    with pytest.raises(Problem):
        build_captions("v", 1500, words(data))


def test_manifest_and_content_integrity(tmp_path):
    store = Objects(settings(tmp_path))
    song = audio(tmp_path / "minus.flac")
    captions = build_captions("v", 2000, words([("Свет", 0, 100), ("горит.", 100, 2000)]))
    m = package(store, "v", song, captions)
    validate_manifest(m, "v", "m1")
    assert len(m["files"]) == 2 and store.get(m["files"][0]["sha256"]) == song
    with pytest.raises(Problem):
        validate_manifest(m, "v", "m2")
    for patch in (
        dict(file_id=m["files"][0]["file_id"]),
        dict(role="minus"),
        dict(size_bytes=0),
        dict(sha256="invalid"),
        dict(url="not-allowed"),
    ):
        invalid = copy.deepcopy(m)
        invalid["files"][1].update(patch)
        with pytest.raises(Problem):
            validate_manifest(invalid, "v", "m1")
    key = m["files"][0]["sha256"]
    (store.root / key).write_bytes(b"modified")
    with pytest.raises(Problem) as e:
        store.get(key)
    assert e.value.code == "HASH_MISMATCH"


def test_mixed_rate_mp3_duration_is_compared_before_rounding():
    def part(rate, frames):
        # MPEG-2 Layer III CBR without a second stream header at the rate change.
        fragment = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:sample_rate={rate}:duration=1",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "48k",
                "-id3v2_version",
                "0",
                "-write_xing",
                "0",
                "-map_metadata",
                "-1",
                "-f",
                "mp3",
                "pipe:1",
            ],
            timeout=15,
        )
        size = 72000 * 48 // rate
        assert len(fragment) % size == 0
        return (fragment * (1 + frames * size // len(fragment)))[: frames * size]

    # 10,000 packets of 576 samples at each rate: 360 + 240 seconds.
    first = part(16000, 10000)
    second = part(24000, 10001)
    assert duration_ms(first + second[:-144], upload=True) == 600000
    with pytest.raises(Problem, match="DURATION_EXCEEDED"):
        duration_ms(first + second, upload=True)
