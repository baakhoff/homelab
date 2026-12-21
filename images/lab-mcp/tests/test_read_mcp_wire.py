"""Exercise the published MCP contracts over loopback with two independent clients."""

import asyncio
import functools
import socket
from threading import Event, Thread

import httpx
import pytest
import uvicorn

from lab_mcp import app, core
from test_read_notes import outline  # noqa: F401
from test_read_photos import asset, face, immich, install  # noqa: F401
from test_read_warehouse import json_reply, warehouse, wire  # noqa: F401
from test_read_web import answer, sequence, site  # noqa: F401
from test_release_tools import Lab, Rpc, TOKEN, sdk_call


@pytest.fixture
def mcp(monkeypatch, tmp_path):
    monkeypatch.setenv('MCP_TOKEN', TOKEN)
    monkeypatch.setattr(core, 'WORK', tmp_path)
    ready = Event()
    requests = []

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            try:
                await super().startup(sockets=sockets)
            finally:
                ready.set()

    server = Server(uvicorn.Config(app.build_app(), log_config=None, access_log=False, lifespan='on'))
    previous_client = core._client
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(16)
        url = f'http://127.0.0.1:{listener.getsockname()[1]}'

        async def check_loopback(request):
            requests.append(request.url)
            assert request.url.host == '127.0.0.1'

        async def serve():
            try:
                async with httpx.AsyncClient(trust_env=False, timeout=5, event_hooks={'request': [check_loopback]}) as client:
                    core.set_client(client)
                    await server.serve(sockets=[listener])
            finally:
                ready.set()

        worker = Thread(target=asyncio.run, args=(serve(),), daemon=True)
        worker.start()
        try:
            assert ready.wait(10) and server.started, 'MCP did not start on loopback'
            yield Lab(url, [])
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            core.set_client(previous_client)
        assert not worker.is_alive(), 'MCP did not stop'
        assert requests, 'MCP did not reach a loopback upstream'


@pytest.fixture(params=['sdk', 'rpc'])
def call(request, mcp):
    if request.param == 'sdk':
        yield functools.partial(sdk_call, mcp)
    else:
        rpc = Rpc(mcp.url)
        try:
            yield rpc.call
        finally:
            rpc.close()


def test_published_read_tool_extensions_and_failures(call, warehouse, outline, immich, site):
    warehouse(['value'], [['123456']])
    bad, text = call('warehouse_query', sql='SELECT 1', max_cell=5)
    assert not bad and '1234…' in text
    bad, text = call('warehouse_query', sql='SELECT 1', max_cell=0)
    assert bad and 'max_cell must be' in text

    doc, _, outline_routes = outline
    doc['text'] = '## Sample\nfind literal [tea].'
    bad, text = call('notes_read', id=doc['id'], section='Sample')
    assert not bad and 'find literal [tea].' in text
    bad, text = call('notes_read', id=doc['id'], find='')
    assert bad and 'find must be' in text

    def mutate(_):
        doc.update(text='New text 🌱', revision=4)
        return json_reply({'data': doc})

    outline_routes['POST', '/documents.update'] = mutate
    bad, text = call('notes_write', id=doc['id'], text='New text 🌱')
    assert not bad and 'verified at revision 4; saved length 10 characters' in text

    _, photo_routes = immich
    install(photo_routes, [asset('a')], {'a': [face(5)]})
    bad, text = call('photos_by_person', person='Sample', media_type='VIDEO', favorite=False, min_face_size=0.1)
    assert not bad and '0 of 1 VIDEO assets' in text and 'page=2' in text

    url, _, routes, _, waits = site
    sequence(routes, '/retry', answer(503, '1'), answer(200, body=b'Ok'))
    assert call('web_read', url=url + '/retry') == (False, 'Ok')
    assert waits == [1]
