"""Isolated test venue. Audio is synthesized locally, text comes from the supplied v3.1 prototype."""

import json
import subprocess
from pathlib import Path

import numpy as np

from .cloud.auth import hash_password
from .cloud.jobs import publish_version
from .common import digest, encode, now, token, uid
from .db import tx
from .media import duration_ms, package, write_atomic
from .rights import AI, EXTRA, STARTER
from .station.core import bump, emit

TRACKS = json.loads(Path(__file__).with_name("demo_catalog.json").read_bytes())


def sample_captions(index, version, duration):
    track = TRACKS[index]
    v = track["verses"]
    refrain = track["refrain"]
    first = refrain + v[:8] + refrain
    last = v[8:] + refrain + v[:4] + refrain
    if duration > 210000:
        last[8:8] = v[4:8]
    if duration > 230000:
        last += refrain
    lines = []
    for start, end, section in ((12000, 100000, first), (112000, duration - 4000, last)):
        step = (end - start) / len(section)
        for i, line in enumerate(section):
            words = line.split()
            unit = step / len(words)
            lines.append(
                {
                    "line_id": f"L{len(lines) + 1}",
                    "words": [
                        dict(
                            text=word,
                            start_ms=round(start + i * step + j * unit),
                            end_ms=round(start + i * step + (j + 0.93) * unit),
                        )
                        for j, word in enumerate(words)
                    ],
                }
            )
    return {"schema_version": "1.0", "version_id": version, "duration_ms": duration, "lines": lines}


def generate(index, duration):
    hz = 24000
    beat = round(hz * 60 / [96, 110, 82, 102][index])
    loop = np.zeros(beat * 32)
    rng = np.random.default_rng(216 + index)
    progression = [(45, 0), (41, 1), (48, 1), (43, 1), (45, 0), (41, 1), (50, 0), (43, 1)]
    for i, (root, major) in enumerate(progression):
        root += index
        chord = [root + 12, root + 15 + major, root + 19, root + 22]
        for j in range(8):
            start = beat * 4 * i + beat * j // 2
            n = min(len(loop) - start, beat * 2)
            t = np.arange(n) / hz

            def osc(note, t=t):
                return np.sin(2 * np.pi * 440 * (2 ** ((note - 69) / 12)) * t)

            motif = [0, 1, 2, 1, 3, 2, 1, 2][j]
            x = (osc(chord[motif]) + 0.28 * osc(chord[motif] + 12)) * np.exp(-5 * t) * 0.18
            if j % 2 == 0:
                x += osc(root - 12) * np.exp(-4 * t) * 0.3
            if j % 4 == 0:
                x += 0.28 * np.sin(2 * np.pi * (52 * t - 2.8 * np.exp(-38 * t))) * np.exp(-17 * t)
            if j == 0:
                x += (
                    sum(osc(note) for note in chord)
                    * 0.055
                    * np.sin(t * np.pi / (2 * beat / hz)) ** 2
                )
            x += (
                rng.standard_normal(n)
                * np.exp(-t * (23 if j % 4 == 2 else 115))
                * (0.09 if j % 4 == 2 else 0.045)
            )
            loop[start : start + n] += x * np.minimum(1, t * 300) * np.minimum(1, (n / hz - t) * 50)
    samples = np.resize(loop, hz * duration)
    samples[-hz * 3 :] *= np.linspace(1, 0, hz * 3)
    raw = (np.tanh(samples) * 27000).astype("<i2").tobytes()
    with __import__("tempfile").TemporaryDirectory() as tmp:
        path = Path(tmp) / "song.mp3"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "s16le",
                "-ar",
                str(hz),
                "-ac",
                "1",
                "-i",
                "pipe:0",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "80k",
                str(path),
            ],
            input=raw,
            check=True,
        )
        return path.read_bytes()


def seed_cloud(app):
    cfg = app.state.cfg
    if not cfg.demo or cfg.mode != "combined" or cfg.upstream or cfg.s3_bucket:
        raise ValueError("Demo requires an isolated combined installation without S3")
    with tx(app.state.cloud) as db:
        db.lock("bootstrap")
        if db.value("SELECT COUNT(*) FROM venues"):
            if (
                not db.value("SELECT 1 FROM venues WHERE id='DEMO'")
                or db.value("SELECT COUNT(*) FROM venues") != 1
            ):
                raise ValueError("Use a separate database for demo")
            return
        room = cfg.room_id
        db.insert("venues", id="DEMO", name="Демо · Бис")
        db.insert("rooms", id=room, name="Основной зал", venue_id="DEMO", territory="RU")
        db.insert(
            "stations",
            id=cfg.station_id,
            room_id=room,
            key_hash=digest(cfg.station_secret),
            bound_at=now(),
        )
        for role, name in (
            ("host", "Администратор"),
            ("manager", "Управляющий"),
            ("sound_engineer", "Звукорежиссёр"),
        ):
            db.insert(
                "staff",
                id="demo-" + role,
                login=role,
                password_hash=hash_password.hash(token()),
                display_name=name,
            )
            db.insert(
                "memberships", room_id=room, staff_id="demo-" + role, state="active", role=role
            )
        for i, track in enumerate(TRACKS):
            data = generate(i, track["duration"])
            duration = duration_ms(data, upload=True)
            version = f"DEMO-{i + 1}"
            src = dict(
                id=f"SRC-{i + 1}",
                room_id=room,
                kind="venue_mp3" if i == 3 else "supplier_package",
                source_revision="1",
                recording=f"{track['artist']} — {track['title']} · {track['label']}",
                origin_ref=f"Образец БИС №{i + 1}",
                sha256=digest(data),
                supplier_item_id=version if i != 3 else None,
                created_at=now(),
            )
            db.insert("sources", **src)
            db.insert(
                "rights_grants",
                id=uid("G-"),
                room_id=room,
                source_id=src["id"],
                revision=1,
                operations=encode(sorted((AI if i == 3 else STARTER) | EXTRA)),
                territory="RU",
                valid_from=now(-3600),
                evidence_ref="Только учебный пример",
                verification_state="confirmed",
                limits_json="{}",
                saved_at=now(),
            )
            if i == 3:
                write_atomic(cfg.data / "sample.mp3", data)
                continue
            caps = sample_captions(i, version, duration)
            manifest = package(app.state.objects, version, data, caps, "audio/mpeg")
            publish_version(db, src, "DEMO", version, manifest, duration, "starter", "repertoire")
        db.insert(
            "lists",
            scope="venue:DEMO",
            items=encode(["DEMO-1", "DEMO-3"]),
            revision=1,
            saved_at=now(),
        )


def seed_shift(app):
    with tx(app.state.station) as db:
        if db.value("SELECT COUNT(*) FROM shifts"):
            return
        shift = {"id": "SH-DEMO", "queue_rev": 0}
        db.insert(
            "shifts", id=shift["id"], opened_at=now(), qr_token=token(), opened_by="demo-host"
        )
        emit(db, shift, "shift.opened", shift["id"], queue_rev=0)
        for i, (table, source) in enumerate((("07", "qr"), ("04", "qr"), ("12", "oral")), 1):
            order = dict(version_id=f"DEMO-{i}", purpose="guest", channel=source, table_ref=table)
            key = f"RQ-{12 + i}"
            db.insert(
                "requests",
                id=key,
                shift_id=shift["id"],
                state="waiting",
                position=i,
                created_at=now(),
                **order,
            )
            emit(db, shift, "request.submitted", key, queue_rev=bump(db, shift), **order)
