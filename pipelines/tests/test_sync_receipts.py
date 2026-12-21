"""Sync receipts: what the ingest jobs say about each try, and that saying it
never changes how a try ends. Everything here is a stand-in: no Kafka, no
Telegram, no Garmin."""

import asyncio
import importlib.util
import json
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

DAGS = Path(__file__).resolve().parents[1] / "dags"
sys.path.insert(0, str(DAGS))

_telethon = types.ModuleType("telethon")
_telethon_errors = types.ModuleType("telethon.errors")
for _name in ("AuthKeyUnregisteredError", "SessionRevokedError", "FloodWaitError"):
    setattr(_telethon_errors, _name, type(_name, (Exception,), {}))
_telethon.errors = _telethon_errors
sys.modules.setdefault("telethon", _telethon)
sys.modules.setdefault("telethon.errors", _telethon_errors)

_garminconnect = types.ModuleType("garminconnect")
for _name in ("GarminConnectTooManyRequestsError", "GarminConnectAuthenticationError",
              "GarminConnectConnectionError"):
    setattr(_garminconnect, _name, type(_name, (Exception,), {}))
gc = sys.modules.setdefault("garminconnect", _garminconnect)

import garmin  # noqa: E402
import sync_receipts as sr  # noqa: E402
import telegram  # noqa: E402

RUN = "scheduled__2026-01-01T00:20:00+00:00"
EXTRACTED = "2026-01-01T00:20:01.000000+00:00"
SECRET_TEXT = "synthetic-private-text-4242"
T0 = datetime(2026, 1, 1, 0, 20, tzinfo=timezone.utc)


class Producer:
    """confluent_kafka.Producer's surface, recording into a shared log."""

    def __init__(self, log=None, produce_error=None, flush_error=None, deliver_error=None, left=0):
        self.log = [] if log is None else log
        self.messages, self.pending = [], []
        self.produce_error, self.flush_error = produce_error, flush_error
        self.deliver_error, self.left = deliver_error, left
        self.polls = 0

    def produce(self, topic, key, value, on_delivery=None):
        if self.produce_error is not None:
            raise self.produce_error
        self.messages.append((topic, key, value))
        self.pending.append(on_delivery)
        self.log.append(("produce", key.decode()))

    def poll(self, _timeout=0):
        self.polls += 1
        return 0

    def flush(self, _timeout=None):
        self.log.append(("flush", None))
        if self.flush_error is not None:
            raise self.flush_error
        for callback in self.pending:
            if callback is not None:
                callback(self.deliver_error, None)
        self.pending = []
        return self.left


def receipts_of(producer):
    return [json.loads(value) for _, key, value in producer.messages if key.startswith(b"sync:")]


def make(producer=None, source="telegram", attempt=1):
    producer = producer or Producer()
    return producer, sr.Receipts(producer, f"raw.{source}", source, RUN, EXTRACTED, attempt)


# --- The receipt -------------------------------------------------------------

def test_receipt_is_an_envelope_like_every_record_and_content_free():
    producer, receipts = make()
    error = RuntimeError(f"Telegram no longer accepts {SECRET_TEXT}")
    assert receipts.send("main", "failed", T0, 7, error) is True
    [(topic, key, value)] = producer.messages
    body = json.loads(value)
    assert topic == "raw.telegram"
    assert key == f"sync:{RUN}/main/1".encode()
    assert body == {
        "source": "telegram", "endpoint": "sync", "extracted_at": EXTRACTED, "run_id": RUN,
        "id": f"{RUN}/main/1",
        "record": {
            "receipt": 1, "account": "main", "try": 1, "status": "failed",
            "started_at": "2026-01-01T00:20:00.000+00:00",
            "finished_at": body["record"]["finished_at"],
            "records": 7, "error_kind": "other",
        },
        "sensitive": False, "sensitive_kinds": [], "sensitive_fingerprints": [],
    }
    finished = datetime.fromisoformat(body["record"]["finished_at"])
    assert finished.tzinfo is not None and finished >= T0
    assert SECRET_TEXT.encode() not in value
    # ods.source_syncs reads this prefix before parsing the JSON.
    assert b'"endpoint": "sync"' in value


def test_account_less_receipts_have_stable_keys():
    producer, receipts = make(source="garmin", attempt=2)
    assert receipts.send("", "ok", T0, 0) is True
    body = receipts_of(producer)[0]
    assert body["id"] == f"{RUN}/-/2"
    assert body["record"]["account"] == "" and body["record"]["try"] == 2
    assert body["record"]["error_kind"] is None


def test_a_try_less_receipt_is_declined_rather_than_aliased(capsys):
    # Without a try number every try of a run would share one key, so a
    # receipt could stand for a different try: none is sent. The log does
    # not promise the report will show it: a try no receipt speaks for is
    # not seen there at all.
    producer, receipts = make(source="garmin", attempt=None)
    assert receipts.send("", "ok", T0, 0) is False
    assert producer.messages == [] and receipts.failures == 1
    out = capsys.readouterr().out
    assert "try number unknown" in out and sr.UNSEEN in out
    assert "shows this try as unknown" not in out


def test_a_failed_receipt_always_names_a_kind_and_no_other_does():
    producer, receipts = make()
    assert receipts.send("main", "failed", T0, 0) is True  # no exception at hand
    assert receipts.send("work", "ok", T0, 1, TimeoutError()) is True
    assert receipts.send("spare", "partial", T0, 1, TimeoutError()) is True
    records = [b["record"] for b in receipts_of(producer)]
    assert [(r["status"], r["error_kind"]) for r in records] == [
        ("failed", "other"), ("ok", None), ("partial", None)]
    assert all("error_kind" in r for r in records)  # present, null when there is none


@pytest.mark.parametrize("records", [0, 2**32, 2**64 - 1])
def test_counts_keep_their_full_width(records):
    producer, receipts = make()
    assert receipts.send("main", "ok", T0, records) is True
    assert receipts_of(producer)[0]["record"]["records"] == records


@pytest.mark.parametrize("attempt, sent", [(0, True), (2**32 - 1, True), (2**32, False), (True, False)])
def test_try_numbers_outside_the_models_width_are_not_sent(attempt, sent):
    producer, receipts = make(attempt=attempt)
    assert receipts.send("main", "ok", T0, 1) is sent
    assert len(producer.messages) == int(sent)


@pytest.mark.parametrize("error, kind", [
    (None, None),
    (telegram.SessionEnded("ended " + SECRET_TEXT), "auth"),
    (_telethon_errors.AuthKeyUnregisteredError(), "auth"),
    (_telethon_errors.FloodWaitError(SECRET_TEXT), "rate_limited"),
    (gc.GarminConnectTooManyRequestsError(), "rate_limited"),
    (TimeoutError(), "timeout"),
    (ConnectionResetError(), "network"),
    (gc.GarminConnectConnectionError(), "network"),
    (ValueError(SECRET_TEXT), "other"),
])
def test_error_kinds_come_from_the_class_never_the_text(error, kind):
    assert sr.error_kind(error) == kind


def test_error_kind_follows_an_explicit_cause():
    try:
        try:
            raise gc.GarminConnectAuthenticationError(SECRET_TEXT)
        except Exception as e:
            raise RuntimeError("Garmin no longer accepts the saved login") from e
    except RuntimeError as wrapped:
        assert sr.error_kind(wrapped) == "auth"


@pytest.mark.parametrize("account, status", [
    ("Main", "ok"), ("two words", "ok"), ("x" * 65, "ok"), ("main", "done"), ("main", None),
])
def test_bad_account_or_status_is_not_sent_and_does_not_raise(account, status):
    producer, receipts = make()
    assert receipts.send(account, status, T0, 1) is False
    assert producer.messages == [] and receipts.failures == 1


@pytest.mark.parametrize("records", [-1, None, True, 1.5, 2**64])
def test_bad_counts_are_not_sent(records):
    producer, receipts = make()
    assert receipts.send("main", "ok", T0, records) is False
    assert producer.messages == []


class BusyProducer(Producer):
    """A full queue on a clock of its own: produce() raises BufferError for
    the first `busy` tries, and poll() and flush() take the time they are
    given, as librdkafka's do when nothing is delivered."""

    def __init__(self, clock, busy, deliver=True):
        super().__init__()
        self.clock, self.busy, self.deliver = clock, busy, deliver
        self.tries, self.waited = 0, []

    def produce(self, topic, key, value, on_delivery=None):
        self.tries += 1
        if self.tries <= self.busy:
            raise BufferError("queue full")
        super().produce(topic, key, value, on_delivery)

    def poll(self, timeout=0):
        self.waited.append(timeout)
        self.clock[0] += timeout
        return super().poll(timeout)

    def flush(self, timeout=None):
        if self.deliver:
            return super().flush(timeout)
        self.waited.append(timeout)
        self.clock[0] += timeout
        return len(self.pending)


def test_a_full_queue_never_holds_up_the_send_and_is_retried_within_the_wait(capsys):
    clock = [0.0]
    producer, receipts = make(BusyProducer(clock, busy=2))
    assert receipts.send("main", "ok", T0, 1) is True  # held for the flush
    assert clock[0] == 0.0 and producer.messages == []
    receipts.flush(5.0)
    assert [b["record"]["account"] for b in receipts_of(producer)] == ["main"]
    assert receipts.undelivered == 0 and 0 < clock[0] <= 5.0


def test_a_queue_that_stays_full_is_given_up_within_the_wait(capsys):
    clock = [0.0]
    producer, receipts = make(BusyProducer(clock, busy=10**6))
    assert receipts.send("main", "ok", T0, 1) is True
    assert clock[0] == 0.0
    receipts.flush(5.0)
    assert producer.messages == [] and receipts.undelivered == 1
    assert clock[0] <= 5.0 and sum(producer.waited) <= 5.0
    out = capsys.readouterr().out
    assert "1 sync receipt(s) not delivered" in out and sr.UNSEEN in out


def test_a_receipt_that_times_out_is_counted_and_the_wait_is_bounded(capsys):
    clock = [0.0]
    producer, receipts = make(BusyProducer(clock, busy=0, deliver=False))
    assert receipts.send("main", "ok", T0, 1) is True
    receipts.flush(5.0)
    assert receipts.undelivered == 1 and clock[0] == 5.0
    assert "shows those tries as unknown" not in capsys.readouterr().out


def test_any_producer_error_is_swallowed():
    producer, receipts = make(Producer(produce_error=RuntimeError("broker gone")))
    assert receipts.send("main", "ok", T0, 1) is False


def test_receipt_delivery_failures_stay_apart_from_the_data():
    data_errors = []
    producer, receipts = make(Producer(deliver_error="synthetic delivery failure"))
    producer.produce("raw.telegram", b"messages:1", b"{}", lambda err, _m: err and data_errors.append(err))
    data_errors.clear()
    receipts.send("main", "ok", T0, 1)
    receipts.flush()  # does not raise
    assert receipts.undelivered >= 1
    assert data_errors == ["synthetic delivery failure"]  # only the data's own callback saw its error


@pytest.mark.parametrize("producer", [
    Producer(flush_error=RuntimeError("broker gone")),
    Producer(left=3),
])
def test_flush_never_raises(producer):
    _, receipts = make(producer)
    receipts.send("main", "ok", T0, 1)
    receipts.flush()


def test_try_number_is_read_defensively():
    assert sr.try_number({"ti": SimpleNamespace(try_number=3)}) == 3
    assert sr.try_number({"ti": SimpleNamespace(try_number=-1)}) is None
    assert sr.try_number({"ti": SimpleNamespace(try_number="3")}) is None
    assert sr.try_number({}) is None


def test_the_helper_never_names_the_scheduler():
    # The scheduler parses every file in the folder that names it.
    assert "airflow" not in (DAGS / "sync_receipts.py").read_text().lower()


# --- Telegram ----------------------------------------------------------------

class TelegramRaw:
    def __init__(self, log, sequence=1):
        self.log = log
        self.counts = {}
        self.producer = Producer(log)
        self.extracted_at = EXTRACTED
        self.sequence = sequence
        self.flush_error = False

    def add(self, endpoint, n):
        self.counts[endpoint] = self.counts.get(endpoint, 0) + n

    def flush(self):
        if self.flush_error:
            raise telegram._DeliveryUnconfirmed("Kafka delivery not confirmed")
        self.log.append(("flush-data", self.sequence))


class Variables:
    def __init__(self):
        self.values = {}

    def get(self, key, default=None, **_):
        return self.values.get(key, default)

    def set(self, key, value, **_):
        self.values[key] = value


@pytest.fixture
def telegram_run(monkeypatch):
    log, raws = [], []
    outcomes = {
        "main": ("ok", 3),
        "work": ("raise", telegram.SessionEnded(f"Telegram no longer accepts {SECRET_TEXT}")),
        "spare": ("partial", 2),
    }

    async def fake_sync(raw, account, session_key, state, save, started):
        kind, value = outcomes[account]
        if kind == "raise":
            raw.add("chats", 1)
            raise value
        raw.add("messages", value)
        save({"1": value})
        return kind == "ok"

    def make_raw(_run_id, _extracted_at):
        raw = TelegramRaw(log, sequence=len(raws) + 1)
        raws.append(raw)
        return raw

    monkeypatch.setattr(telegram, "_Raw", make_raw)
    monkeypatch.setattr(telegram, "_sync", fake_sync)
    monkeypatch.setattr(telegram, "Variable", Variables())
    found = {"main": "TELEGRAM_SESSION", "work": "TELEGRAM_SESSION_WORK", "spare": "TELEGRAM_SESSION_SPARE"}
    return log, found, raws


def test_one_receipt_per_account_once_its_records_are_delivered(telegram_run, capsys):
    log, found, raws = telegram_run
    failed = telegram._read_accounts(RUN, found, 1, time.monotonic())
    assert failed == ["work"]
    bodies = [body for raw in raws for body in receipts_of(raw.producer)]
    assert [(b["record"]["account"], b["record"]["status"], b["record"]["records"],
             b["record"]["error_kind"]) for b in bodies] == [
        ("main", "ok", 3, None), ("work", "failed", 1, "auth"), ("spare", "partial", 2, None)]
    # Each receipt follows its account's delivered records; the receipts are
    # waited on together once every account was read.
    assert log == [("flush-data", 1), ("produce", f"sync:{RUN}/main/1"),
                   ("flush-data", 2), ("produce", f"sync:{RUN}/work/1"),
                   ("flush-data", 3), ("produce", f"sync:{RUN}/spare/1"),
                   ("flush", None), ("flush", None), ("flush", None)]
    assert all(SECRET_TEXT not in json.dumps(b) for b in bodies)
    captured = capsys.readouterr()
    assert "work: sync failed (auth)" in captured.out
    assert SECRET_TEXT not in captured.out + captured.err


def test_undelivered_records_mean_no_receipt_for_that_account(telegram_run, monkeypatch):
    _, found, raws = telegram_run
    make_raw = telegram._Raw

    def one_undelivered(*args):
        raw = make_raw(*args)
        raw.flush_error = raw.sequence == 2
        return raw

    monkeypatch.setattr(telegram, "_Raw", one_undelivered)
    assert telegram._read_accounts(RUN, found, 1, time.monotonic()) == ["work"]
    assert [b["record"]["account"] for raw in raws for b in receipts_of(raw.producer)] == ["main", "spare"]


def test_broken_receipts_never_change_the_run(telegram_run, monkeypatch):
    _, found, _ = telegram_run
    monkeypatch.setattr(telegram, "Receipts", lambda _producer, *args: sr.Receipts(
        Producer(produce_error=RuntimeError("gone")), *args))
    assert telegram._read_accounts(RUN, found, 1, time.monotonic()) == ["work"]
    assert telegram.Variable.values == {"telegram_sync": '{"1": 3}', "telegram_sync_spare": '{"1": 2}'}


class Dialog:
    def __init__(self, chat_id, last):
        self.id, self.is_user = chat_id, True
        self.entity = SimpleNamespace(bot=False)
        self.message = SimpleNamespace(id=last)
        self.date = T0


class Client:
    def __init__(self, dialogs, authorized=True):
        self.dialogs, self.authorized = dialogs, authorized

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def is_user_authorized(self):
        return self.authorized

    async def iter_dialogs(self):
        for d in self.dialogs:
            yield d

    async def iter_messages(self, entity, reverse=True, min_id=0, max_id=None, offset_date=None):
        for i in range(min_id + 1, 4):
            yield SimpleNamespace(id=i, edit_date=None)


def run_sync(monkeypatch, client, budget_spent):
    monkeypatch.setattr(telegram, "_client", lambda key: client)
    monkeypatch.setattr(telegram, "chat_record", lambda d: {"id": d.id})
    monkeypatch.setattr(telegram, "message_record", lambda chat, m: {"id": m.id})
    raw = TelegramRaw([])
    raw.send = lambda endpoint, rid, record: raw.add(endpoint, 1)
    started = time.monotonic() - (telegram.BUDGET.total_seconds() + 1 if budget_spent else 0)
    return asyncio.run(telegram._sync(raw, "main", "TELEGRAM_SESSION", {}, lambda s: None, started))


def test_sync_says_whether_it_finished_or_left_work_for_the_next_run(monkeypatch):
    assert run_sync(monkeypatch, Client([Dialog(1, 3)]), budget_spent=False) is True
    assert run_sync(monkeypatch, Client([Dialog(1, 3)]), budget_spent=True) is False


def test_an_ended_session_is_still_a_runtime_error_with_the_same_words(monkeypatch):
    with pytest.raises(telegram.SessionEnded, match="Telegram no longer accepts TELEGRAM_SESSION") as caught:
        run_sync(monkeypatch, Client([], authorized=False), budget_spent=False)
    assert isinstance(caught.value, RuntimeError)


def load_wired(monkeypatch, name, context):
    """The job file again, with the decorators keeping the task functions."""
    tasks = {}

    class Node:
        def __rshift__(self, other):
            return other

    def task(*_a, **_kw):
        def wrap(f):
            tasks[f.__name__] = f
            return lambda *a, **k: Node()
        return wrap

    sdk = types.ModuleType("airflow.sdk")
    sdk.task = task
    sdk.dag = lambda *a, **kw: (lambda f: f)
    sdk.Variable = Variables()
    sdk.get_current_context = lambda: context
    pendulum = types.ModuleType("pendulum")
    pendulum.datetime = lambda *a, **kw: None
    pendulum.duration = lambda **kw: None
    monkeypatch.setitem(sys.modules, "airflow", types.ModuleType("airflow"))
    monkeypatch.setitem(sys.modules, "airflow.sdk", sdk)
    monkeypatch.setitem(sys.modules, "pendulum", pendulum)
    spec = importlib.util.spec_from_file_location(f"{name}_wired", DAGS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, tasks


def test_telegram_task_sends_and_flushes_receipts_before_it_fails(monkeypatch):
    context = {"run_id": RUN, "ti": SimpleNamespace(try_number=2)}
    module, tasks = load_wired(monkeypatch, "telegram", context)
    log = []
    raws = [TelegramRaw(log), TelegramRaw(log)]
    pending = iter(raws)
    monkeypatch.setattr(module, "_Raw", lambda _run_id, _extracted_at: next(pending))
    monkeypatch.setattr(module, "accounts", lambda: {"main": "TELEGRAM_SESSION", "work": "TELEGRAM_SESSION_WORK"})

    async def fake_sync(raw, account, *_):
        if account == "work":
            raise TimeoutError()
        return True

    monkeypatch.setattr(module, "_sync", fake_sync)
    with pytest.raises(RuntimeError, match="accounts not read: work"):
        tasks["sync"]()
    bodies = [body for raw in raws for body in receipts_of(raw.producer)]
    assert [(b["record"]["account"], b["record"]["try"], b["record"]["status"], b["record"]["error_kind"])
            for b in bodies] == [("main", 2, "ok", None), ("work", 2, "failed", "timeout")]
    assert log[-1] == ("flush", None)  # the receipts' own flush, before the failure is raised


# --- Garmin ------------------------------------------------------------------

class GarminRaw:
    def __init__(self, run_id, log):
        self.log = log
        self.counts = {}
        self._producer = Producer(log)
        self._extracted_at = EXTRACTED
        self._run_id = run_id

    def send(self, endpoint, rid, record, **_):
        self.counts[endpoint] = self.counts.get(endpoint, 0) + 1

    def flush(self):
        self.log.append(("flush-data", None))


@pytest.fixture
def garmin_run(monkeypatch):
    log, saved = [], []
    raws = []

    class Account:
        def __init__(self):
            if fail.get("login"):
                raise fail["login"]

        def save(self):
            if fail.get("save"):
                raise fail["save"]
            saved.append(True)

        def call(self, fn, *args):
            return None

    def day(g, raw, d):
        if fail.get("day"):
            raise fail["day"]
        raw.send("daily/summary", d.isoformat(), {})
        return True

    def make_raw(run_id):
        raws.append(GarminRaw(run_id, log))
        return raws[-1]

    fail = {}
    monkeypatch.setattr(garmin, "_Garmin", Account)
    monkeypatch.setattr(garmin, "_Raw", make_raw)
    monkeypatch.setattr(garmin, "_day", day)
    monkeypatch.setattr(garmin, "_activities", lambda *a: None)
    monkeypatch.setattr(garmin, "SNAPSHOTS", {})
    variables = Variables()
    variables.values[garmin.BACKFILL] = {"next": "2026-01-01", "empty": 0, "done": True}
    monkeypatch.setattr(garmin, "Variable", variables)

    def run():
        garmin._sync_run(RUN, 1)
        return raws[-1]

    return run, fail, log, saved, raws


def only_receipt(raws):
    [body] = receipts_of(raws[-1]._producer)
    return body["record"]


def test_garmin_ok_run_sends_one_receipt_after_its_records(garmin_run):
    run, fail, log, saved, raws = garmin_run
    raw = run()
    record = only_receipt(raws)
    assert (record["account"], record["status"], record["records"], record["error_kind"]) == (
        "", "ok", garmin.DAYS_AGAIN + 1, None)
    assert saved == [True]
    first_receipt = log.index(("produce", f"sync:{RUN}/-/1"))
    assert ("flush-data", None) in log[:first_receipt]
    assert raw.counts == {"daily/summary": garmin.DAYS_AGAIN + 1}


def test_garmin_rate_limit_is_a_failed_receipt_and_the_run_still_fails(garmin_run):
    run, fail, log, saved, raws = garmin_run
    fail["day"] = gc.GarminConnectTooManyRequestsError(SECRET_TEXT)
    with pytest.raises(RuntimeError, match="too many requests"):
        run()
    record = only_receipt(raws)
    assert (record["status"], record["error_kind"]) == ("failed", "rate_limited")
    assert saved == [True]


def test_garmin_refused_login_is_a_failed_receipt(garmin_run):
    run, fail, log, saved, raws = garmin_run
    try:
        raise gc.GarminConnectAuthenticationError(SECRET_TEXT)
    except Exception as cause:
        wrapped = RuntimeError("Garmin no longer accepts the saved login")
        wrapped.__cause__ = cause
    fail["login"] = wrapped
    with pytest.raises(RuntimeError, match="no longer accepts"):
        run()
    record = only_receipt(raws)
    assert (record["status"], record["error_kind"], record["records"]) == ("failed", "auth", 0)
    assert saved == []  # nothing logged in, nothing to save - as before


def test_garmin_unsaved_tokens_are_not_an_ok_receipt(garmin_run):
    run, fail, log, saved, raws = garmin_run
    fail["save"] = OSError("synthetic")
    with pytest.raises(OSError):
        run()
    assert only_receipt(raws)["status"] == "failed"


def test_garmin_broken_receipts_never_change_the_run(garmin_run, monkeypatch):
    run, fail, log, saved, raws = garmin_run
    def broken(*_a, **_k):
        raise RuntimeError("broker gone")

    monkeypatch.setattr(Producer, "produce", broken)
    monkeypatch.setattr(Producer, "flush", broken)
    run()  # no exception: the data's own flush is GarminRaw's, which works
    assert saved == [True]


def test_garmin_unreadable_saved_state_is_a_failed_receipt_and_still_fails(garmin_run, monkeypatch):
    run, fail, log, saved, raws = garmin_run

    def unreadable(*_a, **_k):
        raise ValueError(SECRET_TEXT)

    monkeypatch.setattr(garmin.Variable, "get", unreadable)
    with pytest.raises(ValueError):
        run()
    record = only_receipt(raws)
    assert (record["status"], record["error_kind"], record["records"]) == ("failed", "other", 0)
    assert SECRET_TEXT not in json.dumps(receipts_of(raws[-1]._producer))
    assert saved == []  # nothing logged in yet, nothing to save


class QueueProducer:
    """confluent_kafka.Producer as production builds it: flush() returns how
    many messages are left in the whole queue, receipts included."""

    hold_receipts = False
    built = []

    def __init__(self, _config):
        self.messages, self.pending = [], []
        QueueProducer.built.append(self)

    def produce(self, topic, key, value, on_delivery=None):
        self.messages.append((topic, key, value))
        self.pending.append((key, on_delivery))

    def poll(self, _timeout=0):
        return 0

    def flush(self, _timeout=None):
        held = []
        for key, callback in self.pending:
            if QueueProducer.hold_receipts and key.startswith(b"sync:"):
                held.append((key, callback))
            elif callback is not None:
                callback(None, None)
        self.pending = held
        return len(held)


@pytest.mark.parametrize("hold", [False, True])
def test_a_receipt_stuck_in_one_accounts_queue_never_fails_the_next(monkeypatch, hold):
    # The review's case: main delivers a record, its receipt stays queued,
    # and the next account delivers nothing. Each account has a producer of
    # its own (built where production builds it), so the next flush counts
    # only its own queue.
    module, _ = load_wired(monkeypatch, "telegram", {})
    QueueProducer.hold_receipts, QueueProducer.built = hold, []
    monkeypatch.setitem(sys.modules, "confluent_kafka", SimpleNamespace(Producer=QueueProducer))
    reads = []

    async def read(raw, account, *_):
        reads.append(account)
        if account == "main":
            raw.send("messages", "1/1", {"id": 1})
        return True

    monkeypatch.setattr(module, "_sync", read)
    found = {"main": "TELEGRAM_SESSION", "second": "TELEGRAM_SESSION_SECOND"}
    assert module._read_accounts(RUN, found, 1, time.monotonic()) == []
    assert reads == ["main", "second"]
    assert [b["record"]["account"] for p in QueueProducer.built for b in receipts_of(p)] == ["main", "second"]
    assert [len(p.pending) for p in QueueProducer.built] == ([1, 1] if hold else [0, 0])


@pytest.mark.parametrize("stuck", ["unconfirmed", "queue_full"])
def test_waiting_on_a_receipt_never_spends_the_next_accounts_budget(monkeypatch, capsys, stuck):
    # main's records are confirmed with two seconds of the run's budget
    # left, and its receipt cannot be delivered: the broker confirms nothing
    # in the time given, or the queue has no room for it. The next account
    # still reads in those two seconds; the receipts then share one
    # bounded wait. The clock is the task's own, moved only by the stand-ins.
    module, tasks = load_wired(monkeypatch, "telegram", {"run_id": RUN, "ti": SimpleNamespace(try_number=2)})
    clock = [0.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    QueueProducer.hold_receipts, QueueProducer.built = False, []

    class Broker(QueueProducer):
        def stuck(self, key=b"sync:"):
            return self is QueueProducer.built[0] and key.startswith(b"sync:")

        def produce(self, topic, key, value, on_delivery=None):
            if stuck == "queue_full" and self.stuck(key):
                raise BufferError("queue full")
            super().produce(topic, key, value, on_delivery)

        def poll(self, timeout=0):
            clock[0] += timeout
            return 0

        def flush(self, timeout=None):
            if stuck == "unconfirmed" and self.stuck() and any(k.startswith(b"sync:") for k, _ in self.pending):
                clock[0] += timeout
                return len(self.pending)
            return super().flush(timeout)

    class First(Client):
        async def __aexit__(self, *_):
            clock[0] = module.BUDGET.total_seconds() - 2
            return False

    monkeypatch.setitem(sys.modules, "confluent_kafka", SimpleNamespace(Producer=Broker))
    monkeypatch.setattr(module, "accounts", lambda: {"main": "first", "other": "second"})
    monkeypatch.setattr(module, "_client", lambda key: First([]) if key == "first" else Client([Dialog(1, 3)]))
    monkeypatch.setattr(module, "chat_record", lambda d: {"id": d.id})
    monkeypatch.setattr(module, "message_record", lambda _chat, m: {"id": m.id})
    tasks["sync"]()  # a receipt never fails the task
    main, other = QueueProducer.built
    assert module.Variable.get("telegram_sync_other") == '{"1": 3}'
    assert [key for _, key, _ in other.messages if key.startswith(b"messages:")] == [
        b"messages:other:1/1", b"messages:other:1/2", b"messages:other:1/3"]
    [receipt] = receipts_of(other)
    assert (receipt["record"]["status"], receipt["record"]["records"]) == ("ok", 4)
    assert not other.pending
    # main's receipt was given up within the wait, and the wait was bounded.
    if stuck == "queue_full":
        assert receipts_of(main) == []
    else:
        assert len(receipts_of(main)) == 1 and len(main.pending) == 1
    read = module.BUDGET.total_seconds() - 2
    assert read < clock[0] <= read + module.RECEIPT_WAIT
    out = capsys.readouterr().out
    assert "budget spent" not in out
    assert f"telegram: 1 sync receipt(s) not delivered; {sr.UNSEEN}" in out


def test_telegram_unreadable_saved_state_is_a_failed_receipt(monkeypatch):
    module, _ = load_wired(monkeypatch, "telegram", {})
    QueueProducer.hold_receipts, QueueProducer.built = False, []
    monkeypatch.setitem(sys.modules, "confluent_kafka", SimpleNamespace(Producer=QueueProducer))
    monkeypatch.setattr(module.Variable, "get", lambda *_a, **_k: "{")
    assert module._read_accounts(RUN, {"main": "TELEGRAM_SESSION"}, 1, time.monotonic()) == ["main"]
    [body] = [b for p in QueueProducer.built for b in receipts_of(p)]
    assert (body["record"]["status"], body["record"]["error_kind"]) == ("failed", "other")


def test_garmin_task_passes_run_and_try(monkeypatch):
    context = {"run_id": RUN, "ti": SimpleNamespace(try_number=3)}
    module, tasks = load_wired(monkeypatch, "garmin", context)
    seen = []
    monkeypatch.setattr(module, "_sync_run", lambda run_id, attempt: seen.append((run_id, attempt)))
    tasks["sync"]()
    assert seen == [(RUN, 3)]
