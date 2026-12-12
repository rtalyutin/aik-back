"""SA-14. The input becomes durable before acceptance, with cleanup after a crash."""

import logging
from contextlib import contextmanager

from sqlalchemy.exc import SQLAlchemyError

from ..common import Problem, now, require, uid
from ..db import tx
from .erasure import shared_keys

log = logging.getLogger(__name__)


@contextmanager
def staged(state, data, sha):
    """Keep a claim on the hash while doing storage I/O outside the acceptance transaction."""
    ticket = uid("IN-")
    with tx(state.cloud) as db:
        db.lock("global-job-slot")
        db.insert(
            "staged_inputs", ticket=ticket, input_hash=sha, created_at=now(), purge_after=now(3600)
        )
    try:
        try:
            stored = state.objects.put(data)
        except Exception as exc:
            log.warning("input storage: %s", type(exc).__name__)
            raise Problem(503, "SERVICE_UNAVAILABLE") from exc
        require(stored == sha, "SERVICE_UNAVAILABLE", 503)
        yield ticket
    except Exception:
        # A lost commit reply may also mean the Job exists. The marker was removed
        # atomically with the Job. Never delete the object in the request path.
        try:
            with tx(state.cloud) as db:
                db.run(
                    "UPDATE staged_inputs SET purge_after=:at WHERE ticket=:t", at=now(), t=ticket
                )
        except SQLAlchemyError:
            log.warning("input cleanup deferred to the lease deadline")
        raise


def bind_input(db, ticket, sha):
    result = db.run("DELETE FROM staged_inputs WHERE ticket=:t AND input_hash=:h", t=ticket, h=sha)
    require(result.rowcount == 1, "SERVICE_UNAVAILABLE", 503)


def clean_inputs(engine, objects):
    """Work on one hash per tick. Recheck every reference under the same lock as erasure."""
    with tx(engine, read=True) as db:
        if not db.value("SELECT 1 FROM staged_inputs WHERE purge_after<=:t LIMIT 1", t=now()):
            return
    with tx(engine) as db:
        db.lock("global-job-slot")
        if db.value("SELECT 1 FROM jobs WHERE state NOT IN ('succeeded','failed')"):
            return
        sha = db.value(
            """SELECT input_hash FROM staged_inputs GROUP BY input_hash
        HAVING MAX(purge_after)<=:at ORDER BY MAX(purge_after),input_hash LIMIT 1""",
            at=now(),
        )
        if not sha:
            return
        if sha not in shared_keys(db, include_staged=False):
            try:
                objects.delete(sha)
            except Exception as exc:
                log.warning("staged input cleanup: %s", type(exc).__name__)
                db.run(
                    """UPDATE staged_inputs SET failures=failures+1,purge_after=:next
                       WHERE input_hash=:h""",
                    next=now(300),
                    h=sha,
                )
                return
        db.run("DELETE FROM staged_inputs WHERE input_hash=:h", h=sha)
