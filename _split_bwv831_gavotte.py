"""Split musicxml/musedata/bwv-831-french-overture-03-gavotte.mxl (Gavotte I - II - I da capo, 145 bars) into
two files: ...-03-gavotte-i.mxl and ...-03-gavotte-ii.mxl  (the Da Capo is a literal repeat of Gavotte I and is dropped).

In this edition the closing half bar of a section shares one full bar with the pickup (half bar) of the next one:
  bar 0            pickup of Gavotte I (half bar)
  bars 1-47        Gavotte I
  bar 48           [final chord of Gavotte I | pickup of Gavotte II]
  bars 49-95       Gavotte II
  bar 96           [final chord of Gavotte II | pickup of the Da Capo]
Bars 48 and 96 are therefore cut at the half bar (16 of 32 divisions) before the generic splitter is used.
The unsplit original is moved to musicxml/musedata/_unsplit/."""
import os, re, shutil, zipfile
import _split_organ_sonatas as so

SRC = 'bwv-831-french-overture-03-gavotte.mxl'
TMP = 'bwv-831-french-overture-03-gavotte-halves.mxl'
CUT = 16                       # divisions: half of a 4/4 bar (divisions = 8 per quarter)
TOK = re.compile(r'<(\w+)(?:\s[^>]*)?(?:/>|>.*?</\1>)', re.S)
FINAL_BAR = '<barline location="right"><bar-style>light-heavy</bar-style></barline>'
BAR_RE = re.compile(r'\s*<barline[^>]*>.*?</barline>', re.S)


def half_split(m, drop_dirs_first=False):
    """one <measure> -> (first half, second half); second half is the pickup of the next section"""
    head = re.match(r'<measure[^>]*>', m).group(0)
    inner = m[len(head):m.rindex('</measure>')]
    head = re.sub(r'\s+width="[^"]*"', '', head)
    toks = [(t.group(1), t.group(0)) for t in TOK.finditer(inner)]
    pos, runs, cur = 0, [], []          # runs: lists of (half, xml, is_chord, dur) between <backup>s
    others = [[], []]                   # attributes / directions by half
    for name, x in toks:
        if name == 'note':
            assert '<grace' not in x, 'grace notes not expected'
            chord = '<chord' in x
            d = int(re.search(r'<duration>(\d+)', x).group(1))
            if chord:
                half = cur[-1][0]
            else:
                half = 0 if pos < CUT else 1
                assert pos + d <= CUT or pos >= CUT, ('note crosses the cut', x[:80])
            cur.append((half, x, chord, 0 if chord else d))
            if not chord:
                pos += d
        elif name == 'backup':
            d = int(re.search(r'<duration>(\d+)', x).group(1))
            runs.append(cur)
            cur = []
            pos -= d
            assert pos == 0, 'backup does not return to the bar start'
        elif name in ('attributes', 'direction'):
            others[0 if pos < CUT else 1].append(x)
        elif name in ('barline', 'print'):
            pass                        # barlines are re-created below; system breaks are dropped
        else:
            raise AssertionError('unexpected element ' + name)
    runs.append(cur)
    out = []
    for h in (0, 1):
        body = []
        used = [[(hh, x, c, d) for hh, x, c, d in run if hh == h] for run in runs]
        used = [r for r in used if r]
        for k, run in enumerate(used):
            body += [x for _h, x, _c, _d in run]
            if k + 1 < len(used):
                body.append('<backup><duration>%d</duration></backup>' % sum(d for _h, _x, _c, d in run))
        dirs = [] if (h == 0 and drop_dirs_first) else others[h]
        pre = [x for x in dirs if x.startswith('<attributes')] + [x for x in dirs if x.startswith('<direction')]
        nl = '\n      '
        out.append(head + nl + nl.join(pre + body) + ('\n    ' if True else '') + '</measure>')
    return out


def main():
    path = os.path.join(so.D, SRC)
    with zipfile.ZipFile(path) as z:
        cont = z.read('META-INF/container.xml')
        s = z.read('score.xml').decode('utf-8')
    s = s.replace(' - Gavotte I-II-I', '')                    # the title gets ' - Gavotte I' / ' - Gavotte II'
    pm = re.search(r'<part id="[^"]*">.*?</part>', s, re.S)
    hdr, ms, ftr = so.split_part(pm.group(0))
    assert len(ms) == 145, len(ms)
    out = ms[:48]
    out[47] = BAR_RE.sub('', out[47])                       # the double bar before the final chord of Gavotte I
    a48, b48 = half_split(ms[48])
    a48 = a48.replace('</measure>', FINAL_BAR + '</measure>')
    out += [a48, b48]                                       # idx 48 = final chord of Gavotte I, 49 = pickup of Gavotte II
    mid = [BAR_RE.sub('', m) if i == 95 else m for i, m in enumerate(ms)][49:96]
    out += mid                                              # idx 50..96 = Gavotte II bars 49..95
    a96, _b96 = half_split(ms[96], drop_dirs_first=True)   # the Da Capo label stays out of Gavotte II
    a96 = a96.replace('</measure>', FINAL_BAR + '</measure>')
    out += [a96]                                            # idx 97 = final chord of Gavotte II
    xml = s[:pm.start()] + hdr + ''.join(out) + ftr + s[pm.end():]
    tmp = os.path.join(so.D, TMP)
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as zz:
        zz.writestr('META-INF/container.xml', cont)
        zz.writestr('score.xml', xml)
    # Gavotte I = idx 0..48 (pickup + 47 bars + final half bar), Gavotte II = idx 49..97
    so.run(TMP, None, [(0, 49, '03-gavotte-i', 'Gavotte I'), (49, 98, '03-gavotte-ii', 'Gavotte II')],
           'bwv-831-french-overture')
    os.remove(tmp)
    os.makedirs(os.path.join(so.D, '_unsplit'), exist_ok=True)
    shutil.move(path, os.path.join(so.D, '_unsplit', SRC))
    print('moved to _unsplit:', SRC)


if __name__ == '__main__':
    main()
