"""Sync receipts: a small, content-free record of each try of an ingest job.

An ingest job writes one receipt per account per try to its own topic,
endpoint `sync`, once that account's records were delivered: whether the
try finished (`ok`), stopped on purpose with work left for the next run
(`partial`) or failed, when it started and finished by the job's clock, how
many records it delivered and, for a failure, a kind from a fixed list -
never the error's text, which can quote what was read. ods.source_syncs
reads them and ods.source_freshness sums them up (pipelines/freshness.md).

They exist because the newest row says little: a chat nobody wrote in for a
week is not a broken sync, and a job that stopped running leaves the same
newest row as one that ran and found nothing.

Telemetry never decides how an ingest run ends: sending or flushing a
receipt cannot raise, and a receipt's delivery errors are counted apart
from the data's. A receipt is sent only after the last flush of the records
it speaks for, on that producer: Telegram gives each account a producer of
its own, so a receipt still queued never counts against another account's
records, and Garmin has one account and sends its receipt last. Where no
producer could be built, or the records were not confirmed, there is no
receipt: a missing receipt reads as "unknown", never as "ok" or "failed".
A try without a try number sends none either (see Receipts.send).

This file is imported by the ingest jobs and is not one itself, which is why
it never mentions the scheduler by name: the scheduler parses only files
that do (sensitive.py beside it is the same).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

ENDPOINT = "sync"
VERSION = 1
STATUSES = ("ok", "partial", "failed")
ERROR_KINDS = ("auth", "rate_limited", "timeout", "network", "delivery", "other")

# Exception class name -> kind. The class is looked up along its own
# hierarchy, then along explicit causes (`raise ... from e`); nothing of the
# message is read.
_KINDS = {
    "SessionEnded": "auth",
    "AuthKeyUnregisteredError": "auth",
    "SessionRevokedError": "auth",
    "GarminConnectAuthenticationError": "auth",
    "FloodWaitError": "rate_limited",
    "GarminConnectTooManyRequestsError": "rate_limited",
    "TimeoutError": "timeout",
    "GarminConnectConnectionError": "network",
    "ConnectionError": "network",
    "KafkaException": "delivery",
}
# An account is its Secret key's suffix, lower-cased (telegram.py, accounts()).
_ACCOUNT = re.compile(r"[a-z0-9._-]{0,64}")
_TRIES = 3


def error_kind(error: BaseException | None) -> str | None:
    """The kind of a failure, from the fixed list; None when there was none."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        for cls in type(error).__mro__:
            if cls.__name__ in _KINDS:
                return _KINDS[cls.__name__]
        error = error.__cause__
    return "other" if seen else None


def try_number(context) -> int | None:
    """Which try of the task this is, or None when it cannot be told."""
    try:
        n = context["ti"].try_number
    except Exception:
        return None
    return n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else None


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def receipt(source: str, run_id: str, extracted_at: str, account: str, attempt: int | None,
            status: str, started_at: datetime, finished_at: datetime, records: int,
            error: BaseException | None = None) -> dict:
    """The envelope every record has, sensitive.py's flags included and clear."""
    if status not in STATUSES:
        raise ValueError("unknown status")
    if not isinstance(account, str) or not _ACCOUNT.fullmatch(account):
        raise ValueError("unexpected account name")
    if not isinstance(records, int) or isinstance(records, bool) or records < 0:
        raise ValueError("records must be a count")
    rid = f"{run_id}/{account or '-'}/{'-' if attempt is None else attempt}"
    return {
        "source": source,
        "endpoint": ENDPOINT,
        "extracted_at": extracted_at,
        "run_id": run_id,
        "id": rid,
        "record": {
            "receipt": VERSION,
            "account": account,
            "try": attempt,
            "status": status,
            "started_at": _iso(started_at),
            "finished_at": _iso(finished_at),
            "records": records,
            "error_kind": error_kind(error),
        },
        "sensitive": False,
        "sensitive_kinds": [],
        "sensitive_fingerprints": [],
    }


class Receipts:
    """Sends receipts on a job's own producer, minding their deliveries alone."""

    def __init__(self, producer, topic: str, source: str, run_id: str, extracted_at: str,
                 attempt: int | None):
        self._producer = producer
        self._topic = topic
        self._source = source
        self._run_id = run_id
        self._extracted_at = extracted_at
        self._attempt = attempt
        self._errors = 0
        self.sent = 0
        self.failures = 0
        self.undelivered = 0

    def _delivered(self, err, _msg) -> None:
        if err is not None:
            self._errors += 1

    def send(self, account: str, status: str, started_at: datetime, records: int,
             error: BaseException | None = None) -> bool:
        """Queues one receipt; True if queued. Never raises.

        A try without a number is declined: every such try of a run would
        share one key, so its receipt could stand for another try."""
        if self._attempt is None:
            self.failures += 1
            print(f"{self._source}: try number unknown, so no sync receipt; "
                  "the freshness report shows this try as unknown")
            return False
        try:
            body = receipt(self._source, self._run_id, self._extracted_at, account, self._attempt,
                           status, started_at, datetime.now(timezone.utc), records, error)
            value = json.dumps(body, ensure_ascii=False).encode()
            key = f"{ENDPOINT}:{body['id']}".encode()
            for _ in range(_TRIES):
                try:
                    self._producer.produce(self._topic, key=key, value=value,
                                           on_delivery=self._delivered)
                    break
                except BufferError:
                    self._producer.poll(1)
            else:
                raise BufferError("queue full")
            self._producer.poll(0)
        except Exception as e:
            self.failures += 1
            print(f"{self._source}: sync receipt not sent ({type(e).__name__}); "
                  "the freshness report shows this try as unknown")
            return False
        self.sent += 1
        return True

    def flush(self, timeout: float = 10.0) -> None:
        """Waits for the receipts' delivery, at most `timeout`. Never raises."""
        try:
            left = self._producer.flush(timeout)
        except Exception as e:
            self.undelivered = self.sent
            print(f"{self._source}: sync receipts not confirmed ({type(e).__name__})")
            return
        self.undelivered = min(self.sent, (left if isinstance(left, int) else 0) + self._errors)
        if self.undelivered:
            print(f"{self._source}: {self.undelivered} sync receipt(s) not delivered; "
                  "the freshness report shows those tries as unknown")
