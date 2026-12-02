"""Regression tests on real pieces of the corpus (slower: every file is rendered once per run).
Expectations were measured on 2026-12-02; a test that fails after a deliberate rule change should be
updated together with the documentation (motif_rules_examples.txt)."""
import json
import os
import re
import shutil
import tempfile
import time
import zipfile

import helpers
from helpers import A, ma, kr, piece, path, snapshot

BASELINE = path('tests/baseline.json')
SNAPSHOT_FILES = [
    'lilypond/musicxml/contrapunctusV.xml',
    'lilypond/musicxml/bwv_988_v03.xml',
    'lilypond/musicxml/bwv_1005_4.xml',
    'musicxml/musedata/organ-sonata-n6-in-g-major-bwv-530-iii-allegro.mxl',
]


# ── motif counting ──────────────────────────────────────────────────────────────────────────────
def test_contrapunctusV_three_way_count():
    """x direct / inverted / union with the coinciding onsets counted in both forms (7 onsets)."""
    p = piece('lilypond/musicxml/contrapunctusV.xml')
    m = p.row('(1/2)1/8;1;+1+1;inv')
    assert m is not None
    assert (m['n_direct_only'], m['n_inv_only'], m['n_both'], m['count']) == (38, 65, 7, 110)
    assert m['n_direct_only'] + m['n_both'] == 45 and m['n_inv_only'] + m['n_both'] == 72
    assert p.count('(1/2)1/8;1;+1+1;inv') == 110


def test_contrapunctusV_parallel_voices_collapse_to_one_onset():
    p = piece('lilypond/musicxml/contrapunctusV.xml')
    hits = [o for o in p.search('(1/2)1/8;1;-1-1;inv')['occs'] if p.bar[o[0]] == 89]
    assert len(hits) == 2          # bar 89: onsets 352.5 and 354.5 (4 voices play the figure at 354.5)


def test_form_filters_draw_as_many_boxes_as_counted():
    """x / inverted counters of the dictionary and the boxes of the page's own filter function agree
    (the folded twin of a coinciding direct+inverted pair gets a box under its form filter)."""
    import json
    import shutil
    import subprocess
    if shutil.which('node') is None:
        return 'skipped: node not found'
    p = piece('lilypond/musicxml/contrapunctusV.xml')
    m = p.row('(1/2)1/8;1;+1+1;inv')
    assert len(m['f_occs']) == m['n_both'] == 7
    mm = re.search(r'var motifs=(\[.*?\]);\s*\n', p.html, re.S)
    motifs = json.loads(mm.group(1))
    row = next(i for i, x in enumerate(motifs) if x['queryStr'] == '(1/2)1/8;1;+1+1;inv')
    fn = p.html[p.html.index('function filteredByInv'):p.html.index('function _highlightFilter')]
    js = (fn + 'var d=' + json.dumps(motifs[row]) + ';var o={};'
          "['all','direct','inv'].forEach(function(f){o[f]=filteredByInv(d,f).occs.length;});"
          'console.log(JSON.stringify(o));').replace('{{', '{').replace('}}', '}')
    out = subprocess.run(['node', '-e', js], capture_output=True, text=True)
    got = json.loads(out.stdout)
    assert got == {'all': 110, 'direct': 45, 'inv': 72}, got


def test_bwv988_v03_every_phase_of_the_scale_figure():
    p = piece('lilypond/musicxml/bwv_988_v03.xml')
    assert p.count('(3/8)1/16;0;+1+1;inv') == 22
    assert p.count('(3/8)1/16;0;(+1+1;inv') == 32          # with the tie-tail starts (bounded)
    phases = {int(m['queryStr'].split(';')[1]) for m in p.motifs
              if m['queryStr'].startswith('(3/8)1/16;') and m['queryStr'].endswith(('+1+1;inv', '-1-1;inv'))}
    assert {0, 1, 2, 3, 4} <= phases


def test_bwv1005_4_turning_note_and_alternatives():
    p = piece('lilypond/musicxml/bwv_1005_4.xml')
    r = p.search('(1/4)1/16;0;+1+1+1+1;inv')
    assert r['count'] == 43
    assert sum(1 for o in r['occs'] if 'src00011' in o) == 2          # apex G4: end of one run, start of the next
    assert p.count('(1/4)1/16;1;-1-1-1') == 36
    assert p.count('(1/4)1/16;1;-1-1-1|1') == 36                       # unsigned alternative keeps the sign
    assert p.count('(1/4)1/16;1;-1-1+1') == 8
    assert p.count('(1/4)1/16;1;-1-1-1|+1') == 44                      # signed alternative = sum of both


def test_bwv528_i_keeps_the_shifted_copy_with_other_occurrences():
    p = piece('musicxml/musedata/organ-sonata-n4-in-e-minor-bwv-528-i-adagio-vivace.mxl')
    assert p.row('(1/4)1/16;0;-1-1-1;inv') is not None


def test_bwv1003_2_five_note_figure_found_in_bar_6():
    p = piece('lilypond/musicxml/bwv_1003_2.xml')
    r = p.search('(1/4)1/16,1/16,1/8,>=1/8;2;-1+1+1+1')
    assert any(p.bar[o[0]] == 6 for o in r['occs'])


def test_dictionary_equals_search_for_top_rows():
    """Dictionary and search agree up to the documented difference of the cross-voice rule (rules 7.2:
    the dictionary lets a folded occurrence block its voice, the search does not): at most 2 apart."""
    for rel in ('lilypond/musicxml/contrapunctusV.xml', 'lilypond/musicxml/bwv_988_v03.xml',
                'lilypond/musicxml/bwv529_1.xml'):
        p = piece(rel)
        bad = []
        for m in p.motifs[:10]:
            c = len(p.search(m['queryStr'])['occs'])
            if abs(c - m['count']) > 2:
                bad.append((m['queryStr'], m['count'], c))
        assert not bad, f'{rel}: dictionary vs search {bad}'


def test_echo_repeats_search_equals_dictionary():
    """Unfolded repeats: the search lists every playing (122) and pairs them (61), like the dictionary."""
    p = piece('musicxml/musedata/bwv-831-french-overture-08-echo.mxl')
    m = p.row('(1/4)1/16;2;+1+1;inv')
    assert m is not None and m['count'] == 122
    r = p.search('(1/4)1/16;2;+1+1;inv')
    assert len(r['occs']) == 122 and len(r['repeat_pairs']) == 61


def test_long_rest_free_voice_finishes_in_time():
    t = time.time()
    p = piece('lilypond/musicxml/bwv_1003_4.xml')
    assert len(p.motifs) > 0
    assert time.time() - t < 50, 'bwv_1003_4 needs more than 50 s (server timeout is 60 s)'


# ── rendering / file preparation ────────────────────────────────────────────────────────────────
def test_ties_survive_transposition():
    for tr in (0, 2, 3):
        total, open_ = piece('musicxml/musedata/organ-sonata-n6-in-g-major-bwv-530-ii-lento.mxl', tr).ties()
        assert (total, open_) == (112, 0), f'transpose {tr}: {total} ties, {open_} open'
    assert piece('musicxml/musedata/organ-sonata-n6-in-g-major-bwv-530-iii-allegro.mxl', 2).ties() == (81, 0)


def test_tie_after_accidental_in_bwv529_1():
    assert piece('lilypond/musicxml/bwv529_1.xml').ties() == (145, 0)


def test_key_signature_on_every_system():
    for rel in ('musicxml/musedata/organ-sonata-n6-in-g-major-bwv-530-ii-lento.mxl',
                'musicxml/musedata/organ-sonata-n6-in-g-major-bwv-530-iii-allegro.mxl'):
        parts = re.split(r'<g id="[^"]*" class="system"', piece(rel).html)[1:]
        assert parts and all(len(re.findall(r'class="keySig"', s)) == 3 for s in parts), rel


def test_pickup_bar_is_bar_zero():
    p = piece('musicxml/musedata/flute-sonata-bwv-1035-3-siciliano.mxl')
    assert min(p.bar.values()) == 0 and max(p.bar.values()) == 56


def test_bar_labels_with_letters_render():
    assert len(piece('music21_corpus/bach/motets/bwv226.2.mxl').motifs) > 0


def test_volta_endings():
    assert len(re.findall(r'<ending ', piece('lilypond/musicxml/musedata_orch_BWV_1067_7.xml').mei)) == 4
    assert len(re.findall(r'<ending ', piece('lilypond/musicxml/musedata_orch_BWV_1066_10.xml').mei)) == 2


# ── corrected scores must stay corrected ────────────────────────────────────────────────────────
def _notes(xml, part, bar, voice=None):
    p = re.findall(r'<part id="[^"]*">.*?</part>', xml, re.S)[part]
    m = [x for x in re.findall(r'<measure [^>]*>.*?</measure>', p, re.S)
         if re.search(r'number="%d"' % bar, x.split('>')[0])][0]
    out = []
    for n in re.findall(r'<note[ >].*?</note>', m, re.S):
        g = lambda k: (re.search(r'<%s>([^<]*)' % k, n) or [None, ''])[1]
        out.append((g('step') + g('octave'), g('type'), '<dot' in n))
    return out


def test_contrapunctusVII_ornaments_are_plain_eighths():
    xml = open(path('lilypond/musicxml/contrapunctusVII.xml'), encoding='utf8').read()
    tenor = _notes(xml, 2, 11)
    assert tenor[5:7] == [('C4', 'eighth', False), ('G3', 'eighth', False)]
    sop = _notes(xml, 0, 35)
    assert sop[2:4] == [('E5', 'eighth', False), ('C5', 'eighth', False)]


# ── editor ──────────────────────────────────────────────────────────────────────────────────────
def test_editor_round_trips():
    src = path('musicxml/musedata/organ-sonata-n4-in-e-minor-bwv-528-iii-un-poco-allegro.mxl')
    tmpdir = tempfile.mkdtemp()
    try:
        tmp = os.path.join(tmpdir, 'edit_test.mxl')
        shutil.copy(src, tmp)
        read = lambda: zipfile.ZipFile(tmp).read('score.xml')
        orig = read()
        nid = 'src00015'
        assert A._edit_note_pitch(tmp, nid, 2)['new'] == 'C#6'
        A._edit_note_pitch(tmp, nid, -2)
        assert read() == orig
        for al, name in ((1, 'B#5'), (-1, 'Bb5'), (2, 'B##5'), (-2, 'Bbb5')):
            assert A._edit_note_pitch(tmp, nid, 0, al)['new'] == name
        A._edit_note_pitch(tmp, nid, 0, 0)
        assert read() == orig
        try:
            A._edit_note_pitch(tmp, nid, 0, 3)
            raise AssertionError('alteration 3 must be rejected')
        except ValueError:
            pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ── snapshots of the first dictionary rows (changes are reviewed, then --update-baseline) ───────
def test_dictionary_snapshots():
    got = {rel: snapshot(piece(rel)) for rel in SNAPSHOT_FILES}
    if helpers.UPDATE_BASELINE or not os.path.exists(BASELINE):
        with open(BASELINE, 'w', encoding='utf-8') as f:
            json.dump(got, f, ensure_ascii=False, indent=1)
        return 'baseline written'
    old = json.load(open(BASELINE, encoding='utf-8'))
    diffs = []
    for rel in SNAPSHOT_FILES:
        a, b = old.get(rel, []), got[rel]
        for i in range(max(len(a), len(b))):
            x = a[i] if i < len(a) else None
            y = b[i] if i < len(b) else None
            if x != y:
                diffs.append(f'{os.path.basename(rel)} row {i}: baseline {x}  now {y}')
    assert not diffs, 'dictionary changed (review, then run with --update-baseline):\n  ' + '\n  '.join(diffs[:12])
