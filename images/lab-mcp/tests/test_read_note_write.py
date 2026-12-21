import json

import pytest

from lab_mcp import core, tools
from lab_mcp.app import _logged
from test_read_notes import outline  # noqa: F401
from test_read_warehouse import json_reply, run_tool, wire  # noqa: F401


def paths(seen):
    return [request[1] for request in seen]


def request_json(request):
    return json.loads(request[3])


@pytest.mark.parametrize('operation', ['create', 'update', 'append', 'replace', 'passage'])
def test_notes_write_verifies_exact_id_revision_and_text_on_the_wire(monkeypatch, outline, operation):
    doc, seen, routes = outline
    doc['text'] = 'Old café'
    args = {
        'create': dict(title='Created page', collection='sample', text='Tea 🌱'),
        'update': dict(id='d1', title='Renamed page'),
        'append': dict(id='d1', append=True, text=' plus tea 🌱'),
        'replace': dict(id='d1', text='Replacement 🌱'),
        'passage': dict(id='d1', find='café', text='tea 🌱'),
    }[operation]
    expected = {
        'create': 'Tea 🌱', 'update': 'Old café', 'append': 'Old café plus tea 🌱',
        'replace': 'Replacement 🌱', 'passage': 'Old tea 🌱',
    }[operation]
    target = 'd2' if operation == 'create' else 'd1'
    routes['POST', '/collections.list'] = lambda _: json_reply({'data': [{'id': 'c1', 'name': 'Sample'}]})

    def persist(request):
        body = request_json(request)
        if operation == 'create':
            assert body['collectionId'] == 'c1' and body['publish'] is True
            doc.update(id=target, collectionId='c1')
        else:
            assert body['id'] == target
        if operation in ('append', 'passage'):
            assert body['lastRevision'] == 3
        if operation == 'passage':
            assert body['editMode'] == 'replace' and body['text'] == expected
        if operation == 'append':
            assert body['append'] is True and body['text'] == args['text']
        doc.update(title=body.get('title', doc['title']), text=expected, revision=4)
        return json_reply({'data': doc})

    routes['POST', '/documents.create'] = routes['POST', '/documents.update'] = persist
    output = run_tool(monkeypatch, tools.notes_write, **args)
    prefix = ['/collections.list'] if operation == 'create' else ['/documents.info'] if operation in ('append', 'passage') else []
    assert paths(seen) == prefix + [f'/documents.{"create" if operation == "create" else "update"}', '/documents.info']
    assert request_json(seen[-1]) == {'id': target}
    assert f'[id {target}]' in output and f'verified at revision 4; saved length {len(expected)} characters' in output
    assert expected not in output


@pytest.mark.parametrize('read_back', ['normalized', 'concurrent', 'wrong_id', 'unavailable', 'malformed', 'missing_receipt'])
def test_notes_write_does_not_verify_normalized_concurrent_or_unavailable_results(monkeypatch, outline, capsys, read_back):
    doc, seen, routes = outline
    sent = 'sensitive-synthetic-content 🌱'
    doc.update(text=sent, revision=4)
    receipt = dict(doc)
    if read_back == 'normalized':
        receipt['text'] += '\n'
        doc['text'] = receipt['text']
    elif read_back == 'concurrent':
        doc['revision'] += 1  # Same text is not enough to verify the write.
    elif read_back == 'wrong_id':
        doc['id'] = 'd3'
    elif read_back == 'unavailable':
        routes['POST', '/documents.info'] = lambda _: json_reply({'error': sent}, status=503)
    elif read_back == 'malformed':
        routes['POST', '/documents.info'] = lambda _: (200, {'Content-Type': 'application/json'}, sent.encode())
    elif read_back == 'missing_receipt':
        receipt.pop('revision')
    routes['POST', '/documents.update'] = lambda _: json_reply({'data': receipt})
    output = run_tool(monkeypatch, _logged(tools.notes_write), id='d1', text=sent)
    assert paths(seen) == ['/documents.update', '/documents.info'] and request_json(seen[-1]) == {'id': 'd1'}
    assert 'verified at' not in output and 'do not repeat' in output
    assert sent not in output and sent not in capsys.readouterr().out
    if read_back == 'normalized':
        assert 'differed from the requested edit' in output
    elif read_back == 'concurrent':
        assert 'changed after the write response' in output


@pytest.mark.parametrize('status,path', [(503, 'update'), (502, 'create'), (200, 'update')])
def test_notes_write_ambiguous_receipt_never_replays_mutation(monkeypatch, outline, capsys, status, path):
    _, seen, routes = outline
    private = 'sensitive-synthetic-content'
    routes['POST', '/collections.list'] = lambda _: json_reply({'data': [{'id': 'c1', 'name': 'Sample'}]})
    routes['POST', f'/documents.{path}'] = lambda _: (status, {'Content-Type': 'application/json'}, private.encode())
    args = {'id': 'd1'} if path == 'update' else {'title': 'New', 'collection': 'Sample'}
    with pytest.raises(core.ToolError, match='may have taken effect.*do not repeat') as error:
        run_tool(monkeypatch, _logged(tools.notes_write), text=private, **args)
    assert private not in str(error.value) and private not in capsys.readouterr().out
    assert paths(seen).count(f'/documents.{path}') == 1


def test_append_refuses_revision_conflict_without_second_write(monkeypatch, outline):
    _, seen, routes = outline
    routes['POST', '/documents.update'] = lambda _: json_reply({'error': 'document_conflict'}, status=409)
    with pytest.raises(core.ToolError, match='changed by someone.*nothing was written'):
        run_tool(monkeypatch, tools.notes_write, id='d1', text='new', append=True)
    assert paths(seen) == ['/documents.info', '/documents.update']
    assert request_json(seen[-1])['lastRevision'] == 3


def test_notes_read_does_not_log_malformed_upstream_body(monkeypatch, outline, capsys):
    _, seen, routes = outline
    private = 'sensitive-synthetic-upstream-content'
    routes['POST', '/documents.info'] = lambda _: (200, {'Content-Type': 'application/json'}, private.encode())
    with pytest.raises(core.ToolError, match='complete.*document') as error:
        run_tool(monkeypatch, _logged(tools.notes_read), id='d1', find='synthetic-selector')
    assert paths(seen) == ['/documents.info']
    assert private not in str(error.value) and private not in capsys.readouterr().out
