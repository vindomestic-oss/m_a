"""BWV 831 Gavotte I: the repeats of both parts are written out in the source edition. Replace them by repeat signs.
  bars 1-8 + first half of bar 9 = part A (then the same music again from the middle of bar 9 to the middle of bar 17)
  second half of bar 17 .. first half of bar 33 = part B (repeated from the middle of bar 33 to the end)
New file: ||: A :|| |: B :||  (the closing half bar of A and the pickup of B become bars of their own)."""
import os, re, zipfile
import _split_organ_sonatas as so
import _split_bwv831_gavotte as g

PATH = os.path.join(so.D, 'bwv-831-french-overture-03-gavotte-i.mxl')
FWD = '<barline location="left"><bar-style>heavy-light</bar-style><repeat direction="forward"/></barline>'
BWD = '<barline location="right"><bar-style>light-heavy</bar-style><repeat direction="backward"/></barline>'


def with_left(m):
    head = re.match(r'<measure[^>]*>', m).group(0)
    return head + '\n      ' + FWD + m[len(head):]


def with_right(m):
    return m.replace('</measure>', '      ' + BWD + '\n    </measure>')


def main():
    with zipfile.ZipFile(PATH) as z:
        cont = z.read('META-INF/container.xml')
        s = z.read('score.xml').decode('utf-8')
    pm = re.search(r'<part id="[^"]*">.*?</part>', s, re.S)
    hdr, ms, ftr = so.split_part(pm.group(0))
    assert len(ms) == 49, len(ms)
    a8, _b8 = g.half_split(ms[8])            # end of part A (first time); _b8 = pickup of the written-out repeat
    _a16, b16 = g.half_split(ms[16])         # b16 = pickup of part B
    a32, _b32 = g.half_split(ms[32])         # end of part B; _b32 = pickup of the written-out repeat
    out = [with_left(ms[0])] + ms[1:8] + [with_right(a8)]
    out += [with_left(b16)] + ms[17:32] + [with_right(a32)]
    out = [re.sub(r'(<measure[^>]*?number=")[^"]*(")', lambda mm, i=i: mm.group(1) + str(i + 1) + mm.group(2), m, count=1)
           for i, m in enumerate(out)]
    # editorial remark of the source edition (Bach wrote only one "2" for the time signature)
    out = [re.sub(r'\s*<direction[ >](?:(?!</direction>).)*?only one &quot;2&quot; for time.*?</direction>', '', m, flags=re.S) for m in out]
    xml = s[:pm.start()] + hdr + ''.join(out) + ftr + s[pm.end():]
    with zipfile.ZipFile(PATH, 'w', zipfile.ZIP_DEFLATED) as zz:
        zz.writestr('META-INF/container.xml', cont)
        zz.writestr('score.xml', xml)
    print(os.path.basename(PATH), len(out), 'measures')


if __name__ == '__main__':
    main()
