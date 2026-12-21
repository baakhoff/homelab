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
records, and Garmin has one account and sends its receipt last. Sending
never waits: a receipt the queue has no room for is held, and only
Receipts.flush waits - for room, then for delivery - within the time it is
given. Where no producer could be built, or the records were not
confirmed, there is no receipt. A try without a try number sends none
either (see Receipts.send). The report can only judge the tries it has a
receipt for: a try with none is not seen at all, so a missing receipt is
never read as "ok" or "failed".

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
# The widths ods.source_syncs keeps (try_number UInt32, records UInt64):
# anything wider is refused here rather than cut down there.
_MAX_TRY = 2**32 - 1
_MAX_RECORDS = 2**64 - 1
# How a lost receipt is described in the job's log: the report has nothing
# to show for such a try, so the log never promises that it shows one.
UNSEEN = "the freshness report cannot see a try whose receipt it never got"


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
    if not isinstance(records, int) or isinstance(records, bool) or not 0 <= records <= _MAX_RECORDS:
        raise ValueError("records must be a count")
    if attempt is not None and (not isinstance(attempt, int) or isinstance(attempt, bool)
                                or not 0 <= attempt <= _MAX_TRY):
        raise ValueError("try out of range")
    # Always there: the failure's kind ("other" when none was at hand), and
    # null for any other status.
    kind = (error_kind(error) or "other") if status == "failed" else None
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
            "error_kind": kind,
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
        self._held = []  # (key, value) the producer's queue had no room for yet
        self.sent = 0  # handed to the producer
        self.failures = 0
        self.undelivered = 0

    def _delivered(self, err, _msg) -> None:
        if err is not None:
            self._errors += 1

    def _offer(self) -> set:
        """Hands held receipts to the producer while its queue has room,
        never waiting; returns the keys it refused outright."""
        refused = set()
        while self._held:
            key, value = self._held[0]
            try:
                self._producer.produce(self._topic, key=key, value=value, on_delivery=self._delivered)
            except BufferError:
                break  # no room yet: kept for flush()
            except Exception as e:
                self._held.pop(0)
                refused.add(key)
                self.failures += 1
                print(f"{self._source}: sync receipt not sent ({type(e).__name__}); {UNSEEN}")
                continue
            self._held.pop(0)
            self.sent += 1
        try:
            self._producer.poll(0)
        except Exception:
            pass
        return refused

    def send(self, account: str, status: str, started_at: datetime, records: int,
             error: BaseException | None = None) -> bool:
        """Queues one receipt, never waiting and never raising; True unless
        it was refused. One the queue has no room for is held for flush().

        A try without a number is declined: every such try of a run would
        share one key, so its receipt could stand for another try."""
        if self._attempt is None:
            self.failures += 1
            print(f"{self._source}: try number unknown, so no sync receipt; {UNSEEN}")
            return False
        try:
            body = receipt(self._source, self._run_id, self._extracted_at, account, self._attempt,
                           status, started_at, datetime.now(timezone.utc), records, error)
            value = json.dumps(body, ensure_ascii=False).encode()
            key = f"{ENDPOINT}:{body['id']}".encode()
        except Exception as e:
            self.failures += 1
            print(f"{self._source}: sync receipt not sent ({type(e).__name__}); {UNSEEN}")
            return False
        self._held.append((key, value))
        return key not in self._offer()

    def flush(self, timeout: float = 10.0) -> None:
        """Waits at most `timeout` seconds in all - for room for any held
        receipt, then for delivery - and counts what is still not delivered
        in `undelivered`. Never raises."""
        left_time = max(0.0, float(timeout))
        try:
            while self._held and left_time > 0:
                step = min(1.0, left_time)
                self._producer.poll(step)
                left_time -= step
                self._offer()
            left = self._producer.flush(left_time) if self.sent else 0
        except Exception as e:
            self.undelivered = self.sent + len(self._held)
            print(f"{self._source}: sync receipts not confirmed ({type(e).__name__}); {UNSEEN}")
            return
        queued = min(self.sent, (left if isinstance(left, int) else 0) + self._errors)
        self.undelivered = queued + len(self._held)
        if self.undelivered:
            print(f"{self._source}: {self.undelivered} sync receipt(s) not delivered; {UNSEEN}")
