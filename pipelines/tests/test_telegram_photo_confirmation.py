"""The real photo loop saves progress only after Kafka confirms the media record."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_sync_receipts import EXTRACTED, RUN, T0, Client, Dialog, Producer, load_wired


class PhotoClient(Client):
    async def get_me(self):
        return SimpleNamespace(id=7)

    async def iter_messages(self, entity, reverse=True, min_id=0, max_id=None, offset_date=None):
        assert min_id == 1
        yield SimpleNamespace(id=2, date=T0, media=object(), photo=True, sticker=False, gif=False,
                              file=SimpleNamespace(ext=".jpg"))

    async def download_media(self, message, *, file):
        Path(file).write_bytes(b"synthetic-image")
        return file


@pytest.mark.parametrize("mode", ["pending", "callback-error", "flush-error", "confirmed"])
def test_photos_only_saves_cursor_after_confirmed_media(monkeypatch, tmp_path, mode):
    telegram, _ = load_wired(monkeypatch, "telegram", {"run_id": RUN})

    class MediaProducer(Producer):
        def flush(self, _timeout=None):
            if mode == "pending":
                self.log.append(("flush", None))
                return len(self.pending)  # no delivery callback before the flush times out
            return super().flush(_timeout)

    producer = MediaProducer(
        deliver_error=RuntimeError("synthetic callback error") if mode == "callback-error" else None,
        flush_error=RuntimeError("synthetic flush error") if mode == "flush-error" else None,
    )
    monkeypatch.setitem(sys.modules, "confluent_kafka", SimpleNamespace(Producer=lambda _config: producer))
    monkeypatch.setattr(telegram, "_client", lambda _key: PhotoClient([Dialog(1, 2)]))
    monkeypatch.setattr(telegram, "time", SimpleNamespace(monotonic=lambda: 0))
    monkeypatch.setattr(telegram, "tempfile", SimpleNamespace(
        TemporaryDirectory=lambda: tempfile.TemporaryDirectory(dir=tmp_path)))
    raw = telegram._Raw(RUN, EXTRACTED)
    uploads = []
    persisted = {telegram.SINCE: T0.isoformat(), "1": 1}

    def upload(path, _name, _date):
        uploads.append(Path(path).read_bytes())
        return "asset", "created"

    def save(state):
        persisted.update(state)
        producer.log.append(("save", state["1"]))

    def run():
        asyncio.run(telegram._photos(SimpleNamespace(upload=upload), raw, "main", "test-session",
                                     persisted.copy(), save, 0, {}))

    if mode == "confirmed":
        run()
        assert persisted["1"] == 2
        assert producer.log.index(("flush", None)) < producer.log.index(("save", 2))
    else:
        with pytest.raises(telegram._DeliveryUnconfirmed):
            run()
        assert persisted["1"] == 1, "unconfirmed media must not advance the saved cursor"
        assert all(event != "save" for event, _ in producer.log)

    assert uploads == [b"synthetic-image"]
    assert ("flush", None) in producer.log
    [(topic, key, value)] = producer.messages
    assert (topic, key) == ("raw.telegram", b"media:1/2")
    assert json.loads(value)["record"] == {
        "account": "main", "chat_id": 1, "message_id": 2, "asset_id": "asset", "upload": "created",
    }
