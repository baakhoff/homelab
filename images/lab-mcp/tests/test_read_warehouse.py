import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from lab_mcp import core, services, tools


@pytest.fixture
def wire(monkeypatch):
    """Only synthetic HTTP on an ephemeral loopback port; record what was sent."""
    class Server(ThreadingHTTPServer):
        request_queue_size = 32

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            target = urlsplit(self.path)
            request = (self.command, target.path, parse_qs(target.query),
                       self.rfile.read(int(self.headers.get('Content-Length', 0))))
            seen.append(request)
            handler = routes.get((self.command, target.path))
            status, headers, body = handler(request) if handler else (404, {}, b'')
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer

        def log_message(self, *args):
            pass

    seen, routes = [], {}
    with Server(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', seen, routes
        finally:
            server.shutdown()
            thread.join(timeout=5)


def json_reply(data, status=200):
    return status, {'Content-Type': 'application/json'}, json.dumps(data).encode()


def run_tool(monkeypatch, fn, *args, **kwargs):
    async def call():
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            with monkeypatch.context() as patch:
                patch.setattr(core, '_client', client)
                return await fn(*args, **kwargs)

    return asyncio.run(call())


@pytest.fixture
def warehouse(wire, monkeypatch):
    url, seen, routes = wire
    monkeypatch.setattr(services, 'CLICKHOUSE_URL', url)
    monkeypatch.setenv('CLICKHOUSE_PASSWORD', 'synthetic')

    def respond(names, rows):
        routes['POST', '/'] = lambda _: json_reply({'meta': [{'name': n} for n in names], 'data': rows})
        return seen

    return respond


def test_max_cell_on_clickhouse_wire(monkeypatch, warehouse):
    seen = warehouse(['name', 'n', 'active'], [['茶🌱éclair', 0, False], ['β' * 301, 0, False]])
    output = run_tool(monkeypatch, tools.warehouse_query, ' SELECT 1; ', max_cell=5, max_rows=1)
    assert seen == [('POST', '/', {'default_format': ['JSONCompact']}, b'SELECT 1')]
    assert output.splitlines() == [
        'name\tn\tactive', '茶🌱éc…\t0\tfalse',
        '[1 cell cut at 5 characters, marked …; select a substring or a narrower column to read one whole]',
        '[1 more rows not shown; add LIMIT/OFFSET or aggregate]',
    ]


@pytest.mark.parametrize('size', [0, -1, 8193, True, 2.5])
def test_max_cell_rejects_invalid_bounds_without_query(monkeypatch, warehouse, size):
    seen = warehouse([], [])
    with pytest.raises(core.ToolError, match='max_cell.*1.*8192'):
        run_tool(monkeypatch, tools.warehouse_query, 'SELECT 1', max_cell=size)
    assert seen == []


def test_whole_budget_counts_notices_and_does_not_count_unshown_cells(monkeypatch, warehouse):
    warehouse(['n'], [['x' * 8193], ['y' * 8193], ['z' * 8193], ['a' * 5400], ['b' * 8193]])
    output = run_tool(monkeypatch, tools.warehouse_query, 'SELECT 1', max_cell=8192)
    assert len(output) <= 30000
    lines = output.splitlines()
    assert [len(row) for row in lines[1:-2]] == [8192, 8192, 8192]
    assert '3 cells cut' in lines[-2]
    assert 'after 3 of 5 rows' in lines[-1]


def test_header_over_budget_cuts_at_whole_columns_and_counts_notice(monkeypatch, warehouse):
    warehouse(['A' * 29970, 'B' * 100], [])
    output = run_tool(monkeypatch, tools.warehouse_query, 'SELECT 1')
    assert len(output) <= 30000
    assert output == '[column names cut at 30000 characters; select fewer columns]'


def test_header_over_budget_explicitly_accounts_for_omitted_rows(monkeypatch, warehouse):
    warehouse(['A' * 100, 'B' * 30100], [['one', 'two'], ['three', 'four']])
    output = run_tool(monkeypatch, tools.warehouse_query, 'SELECT 1')
    assert output.splitlines() == [
        'A' * 100,
        '[column names cut at 30000 characters; select fewer columns]',
        '[0 of 2 rows shown because the header exceeded the response budget]',
    ]


def test_max_cell_one_keeps_existing_ellipsis_distinct(monkeypatch, warehouse):
    warehouse(['s'], [['…'], ['two']])
    output = run_tool(monkeypatch, tools.warehouse_query, 'SELECT 1', max_cell=1)
    assert output.splitlines()[:3] == ['s', '…', '…']
    assert '[1 cell cut' in output
