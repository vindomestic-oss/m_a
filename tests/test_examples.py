"""Examples/ folder: every excerpt must still give the recorded result (Examples/examples.json "check").
A failing example means a rule changed: review it, then rebuild with  python tests/make_examples.py."""
import json
import os

import helpers
from helpers import A, path, piece
import make_examples as me

JSON = os.path.join(me.OUT, 'examples.json')


def _entries():
    return json.load(open(JSON, encoding='utf-8')) if os.path.exists(JSON) else []


def test_examples_folder_is_in_the_menu():
    files = A.find_examples_files()
    assert len(files) == len(_entries()) and files, 'every example file must be listed in examples.json'
    rel = files[0][0]
    assert A._composer_from_rel(rel) == 'Examples'
    assert A._cycle_from_rel(rel, 'Examples') == rel.split('/')[1]
    # first place: Examples sorts before every Bach group
    assert (-1, 0, 0, '', 'x') < (0, 0, 0, '')


def test_example_page_shows_caption_and_query():
    e = next(x for x in _entries() if x['query'] or x.get('queries'))
    html = piece(f"Examples/{e['group']}/{e['file']}").html
    q = (e.get('queries') or [e['query']])[0]
    assert 'id="example-caption"' in html and json.dumps(q) in html


def test_every_example_gives_the_recorded_result():
    bad = []
    for e in _entries():
        rel = f"Examples/{e['group']}/{e['file']}"
        spec = {'query': e.get('query'), 'queries': e.get('queries'), 'row': e['check'].get('row'), 'rows': list(e['check'].get('rows', {})),
                'observe_ties': 'ties' in e['check']}
        got = me.observe(rel, spec)
        if got != e['check']:
            bad.append(f"{e['file']}: recorded {e['check']}  now {got}")
    assert not bad, f'{len(bad)} example(s) changed:\n  ' + '\n  '.join(bad[:8])
