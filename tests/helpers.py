"""Shared helpers of the regression tests (see run_tests.py)."""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (ROOT, os.path.join(ROOT, 'reader')):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import kern_reader as kr            # noqa: E402  (loads reader/app.py as module "_core")
from reader import app as A         # noqa: E402
from reader import motif_analysis as ma   # noqa: E402
import motif_examples_check as mc   # noqa: E402  (letter harness: letters = intervals)


UPDATE_BASELINE = False      # set by run_tests.py --update-baseline


def path(rel):
    return os.path.join(ROOT, rel.replace('/', os.sep))


# ── synthetic examples (letters = intervals, see motif_rules_examples.txt) ─────────────────────────

def letters(spec):
    """{(pattern letters, phase): (n, dir_only, inv_only, both)} for a letter spec ('abc abc|ABC')."""
    voices = spec.split('|')
    seqs = [(f'v{i}', ma._interval_seq(mc.build(s, onset0=0.0), 1.0, 0.0)) for i, s in enumerate(voices)]
    ms = ma._find_motifs(seqs, beat_dur_q=1.0, pickup_dur_q=0.0)
    return {(''.join(mc.letter(iv) for iv, _d in m['pattern']), m['phase']):
            (len(m['occurrences']), m['n_direct_only'], m['n_inv_only'], m['n_both']) for m in ms}


# ── real files ──────────────────────────────────────────────────────────────────────────────────

_cache = {}


class Piece:
    """A rendered file: MEI, SVG html, dictionary, note->bar map, search access."""

    def __init__(self, rel, transpose=0):
        self.rel = rel
        self.path = path(rel)
        res = A.render_score(self.path, '1', transpose)
        (self.html, self.n_pages, self.ver, self.seqs, self.beat, self.pickup, self.rpt,
         self.n2n, self.beam_of, self.tails) = res[:10]
        self.mei = kr._vtk.getMEI()
        self._motifs = None
        bar, cur = {}, None
        for m in re.finditer(r'<measure [^>]*?\sn="(\d+)"|<note [^>]*>', self.mei):
            if m.group(1):
                cur = int(m.group(1))
            else:
                mid = re.search(r'xml:id="([^"]+)"', m.group(0))
                if mid:
                    bar[mid.group(1)] = cur
        self.bar = bar
        self.activate()

    def activate(self):
        """Make this piece the one the /search code works on (and reload MEI for the dictionary)."""
        sys.modules['_core']._state.update(
            seqs=self.seqs, beat_dur_q=self.beat, pickup_dur_q=self.pickup, search_rpt_info=self.rpt,
            tail_seqs=self.tails, nid_to_note=self.n2n, beam_of=self.beam_of, current_path=self.path)

    @property
    def motifs(self):
        if self._motifs is None:
            self.activate()
            self._motifs = A.analyze_motifs(kr._vtk, mei_str=self.mei)
        return self._motifs

    def row(self, query):
        for m in self.motifs:
            if m['queryStr'] == query:
                return m
        return None

    def search(self, query):
        self.activate()
        return ma._search_motif(query)

    def count(self, query):
        return self.search(query)['count']

    def ties(self):
        """(total tie elements, tie elements without endid) of the MEI."""
        raw = re.findall(r'<tie\b[^>]*>', self.mei)
        return len(raw), len([t for t in raw if 'endid' not in t])


def piece(rel, transpose=0):
    key = (rel, transpose)
    if key not in _cache:
        _cache[key] = Piece(rel, transpose)
    return _cache[key]


def snapshot(p, top=12):
    """Comparable summary of the first `top` dictionary rows."""
    return [[m['queryStr'], m['count'], m['n_direct_only'], m['n_inv_only'], m['n_both']]
            for m in p.motifs[:top]]
