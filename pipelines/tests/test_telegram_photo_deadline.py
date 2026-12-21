"""Telegram photo deadline tests; only the Immich fixture uses a network port."""

import asyncio
import json
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import PathFinder
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest

from test_sync_receipts import Client, Dialog, T0, load_wired, telegram


@pytest.fixture
def photo_run(monkeypatch, tmp_path):
    elapsed, after_download = 0, None
    downloaded, saved, records = [], [], []
    counts = {}
    state = {telegram.SINCE: T0.isoformat(), "1": 1}

    class PhotosClient(Client):
        async def get_me(self):
            return SimpleNamespace(id=7)

        async def iter_messages(self, entity, reverse=True, min_id=0, max_id=None, offset_date=None):
            assert reverse is True
            for i in range(min_id + 1, 4):
                yield SimpleNamespace(id=i, date=T0, media=object(), sticker=False, gif=False,
                                      photo=True, file=SimpleNamespace(ext=".jpg"))

        async def download_media(self, message, *, file):
            nonlocal elapsed
            path = Path(file)
            path.write_bytes(f"synthetic-image-{message.id}".encode())
            downloaded.append(path)
            if message.id == 3 and after_download is not None:
                elapsed = after_download
            return file

    class Raw:
        def send(self, endpoint, key, record):
            records.append((endpoint, key, record))

        def flush(self):
            pass

    monkeypatch.setattr(telegram, "_client", lambda _key: PhotosClient([Dialog(1, 3)]))
    monkeypatch.setattr(telegram, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(telegram, "tempfile", SimpleNamespace(
        TemporaryDirectory=lambda: tempfile.TemporaryDirectory(dir=tmp_path)))

    def run(immich, finish_at=None):
        nonlocal elapsed, after_download
        elapsed, after_download = 0, finish_at
        asyncio.run(telegram._photos(immich, Raw(), "main", "test-session", state.copy(),
                                     lambda s: saved.append(s.copy()), 0, counts))
        state.update(saved[-1])

    return SimpleNamespace(run=run, downloaded=downloaded, saved=saved, records=records, counts=counts)


@pytest.mark.parametrize("seconds_over", [0, 1])
def test_download_reaching_deadline_keeps_cursor_retryable(photo_run, seconds_over):
    uploaded = []

    def upload(path, _name, _when):
        uploaded.append(Path(path).read_bytes())
        return f"asset-{len(uploaded)}", "created"

    immich = SimpleNamespace(upload=upload)
    photo_run.run(immich, telegram.PHOTO_BUDGET.total_seconds() + seconds_over)
    assert uploaded == [b"synthetic-image-2"]
    assert photo_run.saved and all(s["1"] == 2 for s in photo_run.saved)
    assert photo_run.counts == {"photo": 1}
    assert [p.exists() for p in photo_run.downloaded] == [False, False]
    assert [p.parent.exists() for p in photo_run.downloaded] == [False, False]
    assert [r[2]["message_id"] for r in photo_run.records] == [2]

    photo_run.run(immich)  # start from the saved cursor with a fresh budget
    assert uploaded == [b"synthetic-image-2", b"synthetic-image-3"]
    assert photo_run.saved[-1]["1"] == 3
    assert [r[2]["message_id"] for r in photo_run.records] == [2, 3]
    assert not photo_run.downloaded[-1].exists()


def test_expired_download_sends_no_immich_request_on_the_wire(photo_run, monkeypatch):
    # Other test modules may have put a stub in sys.modules at collection time.
    if PathFinder.find_spec("requests") is None:
        pytest.skip("loopback Immich test needs requests; run with --with requests")
    calls = []

    class ImmichHandler(BaseHTTPRequestHandler):
        def reply(self, response):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            calls.append((self.command, self.path, body))
            data = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            self.reply({"id": "asset", "status": "created"})

        def do_PUT(self):
            self.reply([])

        def log_message(self, format, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), ImmichHandler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            monkeypatch.setattr(telegram, "IMMICH", f"http://127.0.0.1:{server.server_port}")
            for finish_at in (telegram.PHOTO_BUDGET.total_seconds() + 1, None):
                immich = telegram._Immich("synthetic-key")
                immich.s.trust_env = False
                immich.album, immich.tag = "album", "tag"
                with immich.s:
                    photo_run.run(immich, finish_at)
                uploads = [body for method, path, body in calls if (method, path) == ("POST", "/assets")]
                expected = [b"synthetic-image-2"] if finish_at is not None else [b"synthetic-image-2", b"synthetic-image-3"]
                assert len(uploads) == len(expected)
                assert all(image in body for image, body in zip(expected, uploads))
                assert [(method, path) for method, path, _ in calls] == [
                    ("POST", "/assets"), ("PUT", "/albums/album/assets"), ("PUT", "/tags/tag/assets"),
                ] * len(expected)
        finally:
            server.shutdown()
            thread.join()


def test_photos_without_key_returns_before_creating_clients(monkeypatch, capsys):
    module, tasks = load_wired(monkeypatch, "telegram", {})
    monkeypatch.delenv("IMMICH_TELEGRAM_API_KEY", raising=False)

    def unexpected(*_args):
        pytest.fail("no-key photos must not look up accounts or create clients")

    for name in ("_Raw", "_Immich", "accounts"):
        monkeypatch.setattr(module, name, unexpected)
    assert tasks["photos"]() is None
    assert "photos skipped" in capsys.readouterr().out
