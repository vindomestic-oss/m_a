#!/usr/bin/env python3
"""Cut short excerpts from the corpus into Examples/<group>/<file>.xml, one (or more) per counting/search rule.

  python tests/make_examples.py             build every example listed in tests/example_specs.py
  python tests/make_examples.py --only 05   build examples whose id contains the text

For every example the excerpt is rendered, the query is run and the observed result is written to
Examples/examples.json ("check"); tests/test_examples.py compares it on every run, so a change of a rule
shows up as a changed example.  Excerpts are MusicXML (all sources of the examples are MusicXML); the
state (key, time, clef, divisions) valid at the first bar is carried into the excerpt, ties and slurs
that leave the excerpt are cut, bars are renumbered from 1 (0 for a pickup)."""
import argparse
import copy
import json
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.dirname(HERE)
OUT = os.path.join(ROOT, 'Examples')


def read_xml(path):
    if path.lower().endswith('.mxl'):
        with zipfile.ZipFile(path) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(('.xml', '.musicxml')) and 'META' not in n)
            raw = z.read(name)
    else:
        raw = open(path, 'rb').read()
    for enc in ('utf-8-sig', 'utf-16'):
        try:
            return raw.decode(enc)
        except UnicodeError:
            pass
    return raw.decode('utf-8', 'replace')


_ATTR_ORDER = ['divisions', 'key', 'time', 'staves', 'part-symbol', 'instruments', 'clef', 'staff-details',
               'transpose']


def _carry_state(measures_before):
    """Latest divisions/key/time/staves/clefs/transpose valid after the given measures."""
    st = {}
    for m in measures_before:
        for a in m.findall('attributes'):
            for ch in a:
                if ch.tag == 'clef':
                    st['clef' + (ch.get('number') or '1')] = ch
                elif ch.tag in ('divisions', 'key', 'time', 'staves', 'transpose'):
                    st[ch.tag] = ch
    return st


def _unmatched_ties(measures):
    """Remove tie/tied/slur elements whose partner lies outside the excerpt."""
    pending = {}
    for m in measures:
        for n in m.findall('note'):
            p = n.find('pitch')
            key = (n.findtext('voice') or '1', n.findtext('staff') or '1',
                   p.findtext('step') if p is not None else None, p.findtext('alter') if p is not None else None,
                   p.findtext('octave') if p is not None else None)
            ties = n.findall('tie')
            tied = [t for nt in n.findall('notations') for t in nt.findall('tied')]
            types = {t.get('type') for t in ties} | {t.get('type') for t in tied}
            if 'stop' in types and key not in pending:
                for t in ties:
                    if t.get('type') == 'stop':
                        n.remove(t)
                for nt in n.findall('notations'):
                    for t in list(nt.findall('tied')):
                        if t.get('type') == 'stop':
                            nt.remove(t)
            elif 'stop' in types:
                pending.pop(key, None)
            if 'start' in types:
                pending[key] = n
    for n in pending.values():                 # tie starts without a stop inside the excerpt
        for t in list(n.findall('tie')):
            if t.get('type') == 'start':
                n.remove(t)
        for nt in n.findall('notations'):
            for t in list(nt.findall('tied')):
                if t.get('type') == 'start':
                    nt.remove(t)
    # slurs: keep only start/stop pairs (same number) that are both inside
    open_ = {}
    for m in measures:
        for n in m.findall('note'):
            for nt in n.findall('notations'):
                for sl in list(nt.findall('slur')):
                    num = (n.findtext('voice') or '1', sl.get('number') or '1')
                    if sl.get('type') == 'start':
                        open_[num] = (nt, sl)
                    elif sl.get('type') == 'stop':
                        if num in open_:
                            open_.pop(num)
                        else:
                            nt.remove(sl)
    for nt, sl in open_.values():
        try:
            nt.remove(sl)
        except ValueError:
            pass


def cut(xml_text, first_bar, last_bar, title, positions=None):
    """Excerpt of the bars first_bar..last_bar (numbers as displayed by the reader) of a MusicXML text."""
    sys.path.insert(0, ROOT)
    import helpers
    A = helpers.A
    xml_text = A._renumber_measures_from_one(xml_text)          # displayed bar numbers
    decl = xml_text[:xml_text.index('?>') + 2] if xml_text.lstrip().startswith('<?xml') else ''
    body = xml_text[len(decl):] if decl else xml_text
    body = re.sub(r'<!DOCTYPE[^>]*>', '', body)
    root = ET.fromstring(body)
    for el in root.findall('credit'):
        root.remove(el)
    for tag in ('work', 'movement-title'):
        for el in root.findall(tag):
            root.remove(el)
    parts = root.findall('part')
    for part in parts:
        ms = part.findall('measure')
        labels = [m.get('number') for m in ms]
        if positions:                       # 1-based positions in the file (labels of the source are unreliable)
            a, b = positions[0] - 1, positions[1] - 1
        else:
            a = labels.index(str(first_bar))
            b = a + (last_bar - first_bar)
        keep = ms[a:b + 1]
        st = _carry_state(ms[:a])
        for m in ms:
            part.remove(m)
        first = keep[0]
        for pr in first.findall('print'):
            first.remove(pr)
        for m in keep[1:]:
            for pr in m.findall('print'):
                m.remove(pr)
        attrs = first.find('attributes')
        if attrs is None:
            attrs = ET.Element('attributes')
            first.insert(0, attrs)
        have = {ch.tag + (ch.get('number') or '' if ch.tag == 'clef' else '') for ch in attrs}
        for key, el in st.items():
            tag = 'clef' if key.startswith('clef') else key
            if key not in have and tag + (el.get('number') or '1' if tag == 'clef' else '') not in have:
                attrs.append(copy.deepcopy(el))
        attrs[:] = sorted(attrs, key=lambda e: (_ATTR_ORDER.index(e.tag) if e.tag in _ATTR_ORDER else 99,
                                                 e.get('number') or ''))
        _unmatched_ties(keep)
        # renumber: a short first bar is a pickup (bar 0)
        divs = int(attrs.findtext('divisions') or 1)
        ts = attrs.find('time')
        full = divs * int(ts.findtext('beats') or 4) * 4 // int(ts.findtext('beat-type') or 4) if ts is not None else 0
        first_dur = sum(int(n.findtext('duration') or 0) for n in first.findall('note')
                        if n.find('chord') is None and n.findtext('voice') in (None, first.find('note').findtext('voice')))
        pickup = full and first_dur and first_dur < 0.75 * full
        for i, m in enumerate(keep):
            m.set('number', str(i if pickup else i + 1))
            if pickup and i == 0:
                m.set('implicit', 'yes')
            part.append(m)
    # titles
    wk = ET.Element('work')
    ET.SubElement(wk, 'work-title').text = title
    root.insert(0, wk)
    out = ET.tostring(root, encoding='unicode')
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + out


def build(spec, piece_fn, log=print):
    src = os.path.join(ROOT, spec['src'].replace('/', os.sep))
    text = read_xml(src)
    xml = cut(text, spec['bars'][0], spec['bars'][1], spec['title'], spec.get('positions'))
    gdir = os.path.join(OUT, spec['group'])
    os.makedirs(gdir, exist_ok=True)
    fn = spec['id'] + '.xml'
    with open(os.path.join(gdir, fn), 'w', encoding='utf-8') as f:
        f.write(xml)
    log(f"  wrote Examples/{spec['group']}/{fn}")
    return fn


def _would_be_occurrence(p, mark):
    """Notes (nids) of the occurrence a mark points at; with pretend='no_rests' the search is run on the
    sequences with every rest ignored (where the motif would be found if the rule were wrong)."""
    import helpers
    q = mark['query']
    if mark.get('pretend') == 'no_rests':
        orig = p.seqs
        p.seqs = [(vk, [x[:6] + (True,) + x[7:] if not x[6] else x for x in sq]) for vk, sq in orig]
        try:
            occs = p.search(q)['occs']
        finally:
            p.seqs = orig
            p.activate()
    else:
        occs = p.search(q)['occs']
    occs = sorted(occs, key=lambda o: p.n2n[o[0]][5])
    cls = mark.get('class')
    if cls:                           # 'tail': the step before the occurrence is the opposite unit step
        pos = {}
        for vk, sq in p.seqs:
            for i, x in enumerate(sq):
                pos.setdefault(x[2], (vk, i))
        seqs = dict(p.seqs)

        def is_tail(o):
            vk, i = pos[o[0]]
            sq = seqs[vk]
            prev = sq[i - 1] if i > 0 else None
            return bool(prev and prev[6] and abs(prev[0]) == 1 and prev[0] == -sq[i][0] and prev[1] == sq[i][1])
        occs = [o for o in occs if is_tail(o) == (cls == 'tail')]
    return occs[mark.get('index', 0)][mark.get('note', 0)]


def add_marks(spec, rel):
    """Write a red text direction above the note where a negative example would go wrong
    (spec['marks']: query, index of the occurrence, note inside it, text, optional pretend)."""
    import helpers
    fpath = os.path.join(ROOT, rel.replace('/', os.sep))
    helpers._cache.pop((rel, 0), None)
    p = helpers.piece(rel)
    xml = open(fpath, encoding='utf-8').read()
    spans = [m for m in re.finditer(r'<note(?=[\s>/])[^>]*?>.*?</note>', xml, re.S)]
    inserts = []
    for mark in spec['marks']:
        nid = _would_be_occurrence(p, mark)
        idx = int(nid[3:]) - 1                                  # nids are src<position of the <note>>
        note = spans[idx].group(0)
        staff = re.search(r'<staff>(\d+)</staff>', note)
        txt = mark['text'].replace('&', '&amp;').replace('<', '&lt;')
        d = ('<direction placement="above"><direction-type>'
             f'<words font-weight="bold" font-size="11" color="{mark.get("color", "#cc0000")}">' + txt + '</words></direction-type>'
             + (f'<staff>{staff.group(1)}</staff>' if staff else '') + '</direction>')
        inserts.append((spans[idx].start(), d))
    for pos, d in sorted(inserts, reverse=True):
        xml = xml[:pos] + d + xml[pos:]
    with open(fpath, 'w', encoding='utf-8') as f:
        f.write(xml)
    helpers._cache.pop((rel, 0), None)


def observe(rel, spec):
    """Render the excerpt and record what the query / the dictionary give (the 'check' of the example)."""
    from helpers import piece
    p = piece(rel)
    out = {}
    qs = spec.get('queries')
    if qs:
        out['search_counts'] = {q: len(p.search(q)['occs']) for q in qs}
        q = qs[-1]
    else:
        q = spec.get('query')
    if q:
        r = p.search(q)
        out['search_count'] = len(r['occs'])
        out['search_bars'] = sorted({p.bar[o[0]] for o in r['occs'] if o[0] in p.bar})
    row = spec.get('row')
    if row:
        m = p.row(row)
        out['row'] = row
        out['row_counts'] = None if m is None else [m['n_direct_only'], m['n_inv_only'], m['n_both'], m['count']]
    rows = spec.get('rows')
    if rows:
        out['rows'] = {}
        for r in rows:
            m = p.row(r)
            out['rows'][r] = None if m is None else [m['n_direct_only'], m['n_inv_only'], m['n_both'], m['count']]
    if spec.get('observe_ties'):
        out['ties'] = list(p.ties())
    out['dictionary_rows'] = len(p.motifs)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default=None)
    args = ap.parse_args()
    import helpers                      # noqa: F401  (path setup, render pipeline)
    from example_specs import SPECS
    specs = [s for s in SPECS if not args.only or any(o in s['id'] for o in args.only.split(','))]
    entries = []
    jp = os.path.join(OUT, 'examples.json')
    if os.path.exists(jp):
        entries = [e for e in json.load(open(jp, encoding='utf-8')) if not any(e['file'] == s['id'] + '.xml' for s in specs)]
    for s in specs:
        print(s['id'], flush=True)
        try:
            fn = build(s, None)
            rel = f"Examples/{s['group']}/{fn}"
            if s.get('marks'):
                add_marks(s, rel)
            helpers.A.__dict__  # keep reference
            obs = observe(rel, s)
            e = {k: s[k] for k in ('group', 'title', 'caption') if k in s}
            e.update({'file': fn, 'query': s.get('query', ''), **({'queries': s['queries']} if s.get('queries') else {}), 'source': f"{s['src']} " + (f"positions {s['positions'][0]}-{s['positions'][1]}" if s.get('positions') else f"bars {s['bars'][0]}-{s['bars'][1]}"),
                      'check': obs, 'expect': s.get('expect_text') or _expect_text(obs)})
            entries.append(e)
            print('   ', obs, flush=True)
        except Exception as ex:
            import traceback
            print('   FAILED:', ex, traceback.format_exc()[-400:], flush=True)
    entries.sort(key=lambda e: (e['group'], e['file']))
    with open(jp, 'w', encoding='utf-8') as f:
        json.dump(entries, f, ensure_ascii=False, indent=1)
    print('examples.json:', len(entries), 'entries')


def _expect_text(obs):
    bits = []
    if 'search_counts' in obs:
        bits.append('; '.join(f"{q} → {n}" for q, n in obs['search_counts'].items()))
    elif 'search_count' in obs:
        bits.append(f"найдено {obs['search_count']}")
    if obs.get('rows'):
        bits.append('; '.join(f"{r} {'в словаре ' + str(v[3]) if v else 'нет в словаре'}" for r, v in obs['rows'].items()))
    if obs.get('row_counts'):
        d, i, b, u = obs['row_counts']
        bits.append(f"×{d + b}  ⇅{i + b}  ⊕{u}")
    if 'ties' in obs:
        bits.append(f"лиг {obs['ties'][0]}, незакрытых {obs['ties'][1]}")
    return '; '.join(bits)


if __name__ == '__main__':
    main()
