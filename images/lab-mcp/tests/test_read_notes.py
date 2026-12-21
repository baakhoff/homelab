import pytest

from lab_mcp import core, tools
from test_read_warehouse import json_reply, run_tool, wire  # noqa: F401


@pytest.fixture
def outline(wire, monkeypatch):
    url, seen, routes = wire
    monkeypatch.setenv('OUTLINE_API_KEY', 'synthetic')
    monkeypatch.setenv('NOTES_URL', url)
    monkeypatch.setenv('NOTES_PUBLIC_URL', 'https://notes.example')
    doc = {'id': 'd1', 'title': 'Tea 🌱', 'text': '', 'revision': 3, 'url': '/doc/tea'}
    routes['POST', '/documents.info'] = lambda _: json_reply({'data': doc})
    return doc, seen, routes


def test_notes_find_is_literal_and_offsets_use_the_legacy_window(monkeypatch, outline):
    doc, seen, _ = outline
    doc['text'] = '茶' * 240 + '[X].*' + 'ty' * 150
    match_at = len('# Tea 🌱\n\n') + 240
    result = run_tool(monkeypatch, tools.notes_read, 'd1', find='[X].*', context=2)
    assert result.startswith('Link: https://notes.example/doc/tea\n')
    assert f'match at start={match_at}' in result
    assert result.endswith('茶茶[X].*ty')
    assert run_tool(monkeypatch, tools.notes_read, 'd1', start=match_at, max_chars=200).split('\n', 1)[1].startswith('[X].*ty')
    assert len(seen) == 2


def test_notes_section_paginates_same_subtree_and_ignores_both_fence_types(monkeypatch, outline):
    doc, _, _ = outline
    subtree = '## Chapter ##\n````md\n## Chapter\n```\n# not a boundary\n````\n~~~\n## Chapter\n~~~\n### Child\n' + '茶' * 200
    doc['text'] = f'# Introduction\n\n{subtree}\n## Sibling\nnot in selection'
    first = run_tool(monkeypatch, tools.notes_read, 'd1', section='Chapter', max_chars=200)
    offset = len('# Tea 🌱\n\n# Introduction\n\n')
    assert first.splitlines()[1] == f'[section at start={offset}]'
    assert 'call again with start=' + str(offset + 200) in first
    last = run_tool(monkeypatch, tools.notes_read, 'd1', section='Chapter', start=offset + 200)
    assert last.split('\n', 2)[2] == (subtree + '\n')[200:]


def test_notes_setext_section(monkeypatch, outline):
    doc, _, _ = outline
    doc['text'] = 'Top\n===\n\nNested\n---\nhello\n\nPeer\n===\nno'
    result = run_tool(monkeypatch, tools.notes_read, 'd1', section='Top')
    assert result.split('\n', 2)[2] == doc['text'].partition('Peer')[0]


@pytest.mark.parametrize('kwargs', [{'find': ''}, {'find': '  '}, {'section': ''}, {'section': '\n'},
                                    {'section': 'x\ny'}, {'find': 'x', 'section': 'y'}, {'find': 'x', 'context': 4001}])
def test_notes_reject_invalid_selectors_before_network(monkeypatch, outline, kwargs):
    _, seen, _ = outline
    with pytest.raises(core.ToolError, match='find|section|context'):
        run_tool(monkeypatch, tools.notes_read, 'd1', **kwargs)
    assert seen == []


@pytest.mark.parametrize('kwargs, text', [({'find': 'aa'}, 'aaa'), ({'section': 'Same'}, '## Same\n# Same\n')])
def test_notes_refuse_ambiguous_selectors(monkeypatch, outline, kwargs, text):
    doc, _, _ = outline
    doc['text'] = text
    with pytest.raises(core.ToolError, match='ambiguous'):
        run_tool(monkeypatch, tools.notes_read, 'd1', **kwargs)


@pytest.mark.parametrize('kwargs', [{'find': 'tea'}, {'section': 'Missing'}])
def test_notes_show_miss_without_echoing_selector(monkeypatch, outline, kwargs):
    doc, _, _ = outline
    doc['text'] = 'Tea\n```\n## Missing\n```\n'
    result = run_tool(monkeypatch, tools.notes_read, 'd1', **kwargs)
    assert result.startswith('Link: https://notes.example/doc/tea\n')
    assert 'not found' in result and '## Missing' not in result
