import json

import pytest

from lab_mcp import core, tools
from test_read_warehouse import json_reply, run_tool, wire  # noqa: F401

PERSON = '11111111-2222-4333-8444-555555555555'
OTHER = '11111111-2222-4333-8444-555555555556'
GROUP = '11111111-2222-4333-8444-555555555557'


@pytest.fixture
def immich(wire, monkeypatch):
    url, seen, routes = wire
    monkeypatch.setenv('PHOTOS_URL', url)
    monkeypatch.setenv('IMMICH_API_KEY', 'synthetic')
    routes['GET', '/people'] = lambda _: json_reply({'people': [{'id': PERSON, 'name': 'Sample'}], 'hasNextPage': False})
    return seen, routes


def install(routes, items, faces, next_page='2'):
    routes['POST', '/search/metadata'] = lambda _: json_reply({'assets': {'items': items, 'nextPage': next_page}})

    def get_faces(request):
        value = faces[request[2]['id'][0]]
        return json_reply(None, status=value) if isinstance(value, int) else json_reply(value)

    routes['GET', '/faces'] = get_faces


def asset(id, duplicate=None):
    return {'id': id, 'originalFileName': f'{id}.jpg', 'localDateTime': '2026-01-01T01:00:00Z', 'duplicateId': duplicate}


def face(size, person=PERSON, **kwargs):
    return {'person': {'id': person}, 'imageWidth': 100, 'imageHeight': 100,
            'boundingBoxX1': 0, 'boundingBoxY1': 0, 'boundingBoxX2': size, 'boundingBoxY2': size, **kwargs}


def query(seen):
    return json.loads(next(request[3] for request in seen if request[1] == '/search/metadata'))


@pytest.mark.parametrize('favorite', [True, False])
def test_photo_type_and_favorite_are_server_filters(monkeypatch, immich, favorite):
    seen, routes = immich
    install(routes, [], {}, next_page=None)
    run_tool(monkeypatch, tools.photos_by_person, 'Sample', 7, 3, favorite=favorite, media_type='video')
    assert query(seen) == {'personIds': [PERSON], 'type': 'VIDEO', 'isFavorite': favorite, 'size': 7, 'page': 3}


def test_photo_default_keeps_image_and_includes_unsized_assets(monkeypatch, immich):
    seen, routes = immich
    install(routes, [asset('a', GROUP)], {'a': [face(40, OTHER)]})
    result = run_tool(monkeypatch, tools.photos_by_person, 'Sample')
    assert query(seen) == {'personIds': [PERSON], 'type': 'IMAGE', 'size': 40, 'page': 1}
    assert result.startswith('1 photos of Sample:')
    assert '[id a]' in result and f'duplicate group {GROUP}' in result
    assert 'face data unavailable' in result and 'page=2' in result


def test_photo_filters_measure_requested_face_not_other_faces_and_preserve_next(monkeypatch, immich):
    _, routes = immich
    install(routes, [asset(x) for x in ['tiny', 'missing', 'broken', 'invalid']], {
        'tiny': [face(10), face(95, OTHER)], 'missing': [], 'broken': 503, 'invalid': [face(50, imageWidth=0)],
    })
    result = run_tool(monkeypatch, tools.photos_by_person, 'Sample', min_face_size=0.10)
    assert '0 of 4 photos' in result and 'page=2' in result
    assert '1 below minimum face size' in result and '3 without usable face data' in result
    assert '[id' not in result


def test_duplicate_grouping_applies_to_face_matches_on_this_page_only(monkeypatch, immich):
    _, routes = immich
    items = [asset('tiny', GROUP), asset('first', GROUP), asset('second', GROUP), asset('other')]
    install(routes, items, {'tiny': [face(10)], 'first': [face(50)], 'second': [face(90)], 'other': [face(50)]})
    result = run_tool(monkeypatch, tools.photos_by_person, 'Sample', min_face_size=0.25, group_duplicates=True)
    assert '2 of 4 photos' in result and '1 grouped on this page' in result
    assert '[id first]' in result and '[id other]' in result and f'duplicate group {GROUP}' in result
    assert '[id tiny]' not in result and '[id second]' not in result and 'page=2' in result
    ungrouped = run_tool(monkeypatch, tools.photos_by_person, 'Sample', min_face_size=0.25)
    assert '[id second]' in ungrouped and '3 of 4 photos' in ungrouped


@pytest.mark.parametrize('kwargs', [{'media_type': 'invalid'}, {'min_face_size': -0.01}, {'min_face_size': 1.01},
                                    {'min_face_size': float('nan')}, {'min_face_size': True}])
def test_photo_filters_refuse_invalid_arguments_before_network(monkeypatch, immich, kwargs):
    seen, _ = immich
    with pytest.raises(core.ToolError, match='media_type|min_face_size'):
        run_tool(monkeypatch, tools.photos_by_person, 'Sample', **kwargs)
    assert seen == []


def test_photo_keeps_next_page_on_empty_server_batch(monkeypatch, immich):
    _, routes = immich
    install(routes, [], {})
    result = run_tool(monkeypatch, tools.photos_by_person, 'Sample')
    assert 'page=2' in result and 'on this page' in result
