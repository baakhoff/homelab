"""Exercise the real Telegram task with synthetic Telegram and Kafka clients."""

import sys
from types import SimpleNamespace

import pytest

from test_sync_receipts import Client, Dialog, Producer, RUN, load_wired, receipts_of

PRIVATE_MARKER = "synthetic-private-exception-text"


@pytest.mark.parametrize("failure", [
    "callback", "flush_error", "flush_timeout", "produce_error", "constructor", "final_flush",
    "receipt_timeout",
])
def test_sync_isolates_account_producers_and_preserves_acknowledged_progress(monkeypatch, capsys, failure):
    module, tasks = load_wired(monkeypatch, "telegram", {"run_id": RUN, "ti": SimpleNamespace(try_number=2)})
    attempted, acknowledged, mixed_flushes = [], [], []
    built = 0

    class AccountProducer(Producer):
        def __init__(self, _config):
            nonlocal built
            built += 1
            self.first = built == 1
            if self.first and failure == "constructor":
                raise RuntimeError(PRIVATE_MARKER)
            super().__init__()

        def produce(self, topic, key, value, on_delivery=None):
            if self.first and failure == "produce_error" and key == b"messages:1/3":
                raise RuntimeError(PRIVATE_MARKER)
            super().produce(topic, key, value, on_delivery)

        def flush(self, _timeout=None):
            pending = self.messages[-len(self.pending):] if self.pending else []
            keys = [key for _, key, _ in pending]
            if self.first and b"messages:1/3" in keys:
                if failure == "flush_error":
                    raise RuntimeError(PRIVATE_MARKER)
                if failure == "flush_timeout":
                    return len(keys)
            if self.first and failure == "final_flush" and b"chats:1" in keys:
                return len(keys)
            if self.first and failure == "receipt_timeout" and any(k.startswith(b"sync:") for k in keys):
                return len(keys)
            if any(k.startswith(b"sync:") for k in keys) and any(not k.startswith(b"sync:") for k in keys):
                mixed_flushes.append(keys)
            for (_, key, _), callback in zip(pending, self.pending):
                if self.first and failure == "callback" and key == b"messages:1/3":
                    callback(RuntimeError(PRIVATE_MARKER), None)
                else:
                    callback(None, None)
                    acknowledged.append(key)
            self.pending.clear()
            return 0

    def producer(config):
        instance = AccountProducer(config)
        producers.append(instance)
        return instance

    def client(key):
        attempted.append(key)
        last = 1 if key == "session-one" and failure == "final_flush" else 3
        return Client([Dialog(1, last)])

    producers = []
    monkeypatch.setitem(sys.modules, "confluent_kafka", SimpleNamespace(Producer=producer))
    monkeypatch.setattr(module, "accounts", lambda: {"main": "session-one", "other": "session-two"})
    monkeypatch.setattr(module, "_client", client)
    monkeypatch.setattr(module, "chat_record", lambda d: {"id": d.id})
    monkeypatch.setattr(module, "message_record", lambda _chat, m: {"id": m.id})
    monkeypatch.setattr(module, "SAVE_EVERY", 1)
    module.Variable.set("telegram_sync", '{"1": 1}')
    module.Variable.set("telegram_sync_other", '{"1": 1}')

    task_error = None
    try:
        tasks["sync"]()
    except RuntimeError as exc:
        task_error = str(exc)
    assert attempted == (["session-two"] if failure == "constructor" else ["session-one", "session-two"])
    assert task_error == (None if failure == "receipt_timeout" else "accounts not read: main - see the lines above")
    assert mixed_flushes == []  # a receipt follows a flush of only that account's data
    assert module.Variable.get("telegram_sync_other") == '{"1": 3}'
    expected_main = 3 if failure == "receipt_timeout" else 1 if failure in ("constructor", "final_flush") else 2
    assert module.Variable.get("telegram_sync") == f'{{"1": {expected_main}}}'
    assert b"messages:other:1/3" in acknowledged
    rows = [body for p in producers for body in receipts_of(p) if b"sync:" + body["id"].encode() in acknowledged]
    expected = [("other", "ok", 3, None)]
    if failure == "produce_error":
        expected.insert(0, ("main", "failed", 2, "other"))
    assert [(r["account"], r["status"], r["records"], r["error_kind"]) for r in (b["record"] for b in rows)] == expected
    assert all(b["record"]["try"] == 2 for b in rows)
    if expected_main == 2:
        assert b"messages:1/2" in acknowledged and b"messages:1/3" not in acknowledged
    captured = capsys.readouterr()
    for text in (PRIVATE_MARKER, "session-one", "session-two"):
        assert text not in repr(rows) + captured.out + captured.err + str(task_error)


def test_photos_isolates_delivery_failure_and_does_not_save_unacknowledged_media(monkeypatch, capsys):
    module, tasks = load_wired(monkeypatch, "telegram", {"run_id": RUN})
    monkeypatch.setenv("IMMICH_TELEGRAM_API_KEY", "synthetic-key")
    monkeypatch.setattr(module, "accounts", lambda: {"main": "session-one", "other": "session-two"})
    monkeypatch.setattr(module, "_Immich", lambda _key: object())
    for var in ("telegram_photos", "telegram_photos_other"):
        module.Variable.set(var, '{"1": 1}')
    attempted, producers = [], []

    def producer(_config):
        instance = Producer(deliver_error=None if producers else PRIVATE_MARKER)
        producers.append(instance)
        return instance

    async def photos(_immich, raw, account, _session_key, state, save, _started, _counts):
        attempted.append(account)
        raw.send("media", account, {})
        raw.flush()
        state["1"] = 2
        save(state)

    monkeypatch.setitem(sys.modules, "confluent_kafka", SimpleNamespace(Producer=producer))
    monkeypatch.setattr(module, "_photos", photos)
    with pytest.raises(RuntimeError, match=r"^accounts without photos: main -"):
        tasks["photos"]()
    assert attempted == ["main", "other"]
    assert module.Variable.get("telegram_photos") == '{"1": 1}'
    assert module.Variable.get("telegram_photos_other") == '{"1": 2}'
    captured = capsys.readouterr()
    assert PRIVATE_MARKER not in captured.out + captured.err
