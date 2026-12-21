import io
from datetime import datetime, timezone

import pytest
from reportlab.pdfgen import canvas

from lab_mcp import core, tools
from test_read_warehouse import run_tool, wire  # noqa: F401


@pytest.fixture
def site(wire, monkeypatch, tmp_path):
    url, seen, routes = wire
    original = core.require_public
    checks, waits = [], []
    monkeypatch.setattr(core, 'WORK', tmp_path)

    async def require_public(target):
        checks.append(target)
        parsed = core.httpx.URL(target)
        if str(parsed.copy_with(path='/', query=None, fragment=None)).rstrip('/') == url:
            return parsed  # Route only this fixture onto loopback.
        return await original(target)

    async def wait(delay):
        waits.append(delay)

    monkeypatch.setattr(core, 'require_public', require_public)
    monkeypatch.setattr(tools, '_web_read_wait', wait, raising=False)
    monkeypatch.setattr(tools, '_web_read_now', lambda: datetime(2026, 1, 1, tzinfo=timezone.utc), raising=False)
    return url, seen, routes, checks, waits


def sequence(routes, path, *replies):
    responses = iter(replies)
    routes['GET', path] = lambda _: next(responses)


def answer(status, retry_after=None, *, content_type='text/plain', body=b''):
    headers = {'Content-Type': content_type}
    if retry_after is not None:
        headers['Retry-After'] = retry_after
    return status, headers, body


@pytest.mark.parametrize('status,header,delay', [
    (429, '0002', 2), (503, 'Thu, 01 Jan 2026 00:00:03 GMT', 3),
    (503, 'Thursday, 01-Jan-26 00:00:02 GMT', 2), (503, 'Thu Jan  1 00:00:02 2026', 2),
    (503, 'Wed, 31 Dec 2025 23:59:59 GMT', 0), (429, None, 1),
])
def test_web_read_retries_once_after_server_delay(monkeypatch, site, status, header, delay):
    url, seen, routes, checks, waits = site
    sequence(routes, '/text', answer(status, header), answer(200, body=b'Plain text'))
    assert run_tool(monkeypatch, tools.web_read, url + '/text', start=6) == 'text'
    assert [r[1] for r in seen] == ['/text', '/text']
    assert checks == [url + '/text'] * 2
    assert waits == ([delay] if delay else [])


@pytest.mark.parametrize('header', ['6', '9' * 100, '-1', '0.2', 'later', '',
                                    'Wed, 31 Dec 2025 23:59:59 GMT, 100',
                                    'Thu, 01 Jan 2026 00:05:00 GMT'])
def test_web_read_does_not_retry_malformed_or_long_retry_after(monkeypatch, site, header):
    url, seen, routes, _, waits = site
    sequence(routes, '/text', answer(503, header))
    with pytest.raises(core.ToolError, match='HTTP 503'):
        run_tool(monkeypatch, tools.web_read, url + '/text')
    assert len(seen) == 1 and waits == []


def test_retry_rechecks_redirect_target_before_connecting(monkeypatch, site):
    url, seen, routes, checks, _ = site
    sequence(routes, '/text', answer(503, '0'), (302, {'Location': 'http://[::1]/blocked'}, b''))
    with pytest.raises(core.ToolError, match='address inside'):
        run_tool(monkeypatch, tools.web_read, url + '/text')
    assert len(seen) == 2
    assert checks == [url + '/text', url + '/text', 'http://[::1]/blocked']


def pdf():
    buffer = io.BytesIO()
    doc = canvas.Canvas(buffer)
    doc.drawString(72, 720, 'Synthetic PDF')
    doc.save()
    return answer(200, content_type='application/pdf', body=buffer.getvalue())


def test_retry_budget_is_shared_between_pdf_probe_and_download(monkeypatch, site, tmp_path):
    url, seen, routes, _, waits = site
    sequence(routes, '/doc.pdf', answer(429, '1'), pdf(), answer(503, '1'))
    with pytest.raises(core.ToolError, match='HTTP 503'):
        run_tool(monkeypatch, tools.web_read, url + '/doc.pdf')
    assert len(seen) == 3 and waits == [1]
    assert not list(tmp_path.iterdir())


def test_pdf_download_can_use_unspent_retry(monkeypatch, site):
    url, seen, routes, checks, waits = site
    sequence(routes, '/doc.pdf', pdf(), answer(503, '2'), pdf())
    assert 'Synthetic PDF' in run_tool(monkeypatch, tools.web_read, url + '/doc.pdf')
    assert len(seen) == len(checks) == 3 and waits == [2]


@pytest.mark.parametrize('tool,status', [(tools.web_read, 500), (tools.web_download, 503)])
def test_web_read_retry_does_not_extend_to_other_statuses_or_tools(monkeypatch, site, tool, status):
    url, seen, routes, _, waits = site
    sequence(routes, '/text', answer(status, '0'))
    with pytest.raises(core.ToolError, match=f'HTTP {status}'):
        run_tool(monkeypatch, tool, url + '/text')
    assert len(seen) == 1 and waits == []
