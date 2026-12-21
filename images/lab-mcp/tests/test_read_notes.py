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


def test_notes_section_ends_at_next_top_level_heading(monkeypatch, outline):
    doc, _, _ = outline
    subtree = '# First\n:::info\n# Inner\n:::\n- item\n  # ListChild\n'
    doc['text'] = subtree + '# Second\n'
    result = run_tool(monkeypatch, tools.notes_read, 'd1', section='First')
    assert result.split('\n', 2)[2] == subtree


@pytest.mark.parametrize('container', [
    ':::tip\t \n## Tips\n:::\t \n',
    '- item\n\n  ## Tips\n  text\n',
    '1. item\n\n   Tips\n   ---\n',
    ':::warning\nTips\n---\n:::\n',
])
def test_notes_nested_headings_do_not_make_selectors_ambiguous(monkeypatch, outline, container):
    doc, _, _ = outline
    subtree = '## Tips\n\n' + container + '\nKeep this text.\n'
    doc['text'] = subtree + '## Next\n'
    result = run_tool(monkeypatch, tools.notes_read, 'd1', section='Tips')
    assert result.split('\n', 2)[2] == subtree


def test_notes_section_callout_and_fence_markers_do_not_interfere(monkeypatch, outline):
    doc, _, _ = outline
    before = '# 道🌱\r\n~~~\r\n:::warning\r\n~~~\r\n'
    subtree = '##\tTarget ### \t\r\n:::success\r\n```md\r\n:::\r\n```\r\n# Hidden\r\n:::\r\n### Child\r\n'
    doc['text'] = before + subtree + '## Peer\r\n'
    result = run_tool(monkeypatch, tools.notes_read, 'd1', section='  Target\t')
    assert result.split('\n', 2)[1:] == [f'[section at start={len("# Tea 🌱\n\n" + before)}]', subtree]
    miss = run_tool(monkeypatch, tools.notes_read, 'd1', section='Hidden')
    assert miss.endswith('[section heading not found]')


def test_notes_section_ignores_indented_heading_in_loose_list(monkeypatch, outline):
    doc, _, _ = outline
    subtree = '# Title#\n\n- item\n\n  # Hidden\n\n  more list text\n\n'
    doc['text'] = subtree + '# Peer\n'
    result = run_tool(monkeypatch, tools.notes_read, 'd1', section='Title#')
    assert result.split('\n', 2)[2] == subtree


def test_notes_heading_long_whitespace_preserves_source(monkeypatch):
    # Intentionally contains a long internal run with no closing hash marker.
    title = 'Left' + ' \t' * 16_000 + 'Right#'
    markdown = '# ' + title + ' \t\r\n## End ###\n'
    regex = tools.re
    substitution_sizes = []

    class RegexSpy:
        def __getattr__(self, name):
            return getattr(regex, name)

        def sub(self, pattern, repl, string, *args, **kwargs):
            substitution_sizes.append(len(string))
            return regex.sub(pattern, repl, string, *args, **kwargs)

    monkeypatch.setattr(tools, 're', RegexSpy())
    assert list(tools._notes_headings(markdown)) == [(1, title, 0), (2, 'End', markdown.index('## End'))]
    # Guard the old full-title substitution, not all regex use or runtime complexity.
    assert max(substitution_sizes, default=0) < len(title), 'regex substitution scanned the full long heading'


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
