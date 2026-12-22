import sys, json
sys.path.insert(0, 'C:/m_a/tests')
import helpers as H
p = H.Piece('musicxml/musedata/bwv-989-aria-variata-03-var-2.mxl')
open('C:/m_a/video/work/page.html', 'w', encoding='utf-8').write(p.html)
m = [x for x in p.motifs if x['queryStr'] == '(1/8)1/24;0;+1+1;inv'][0]
idx = p.motifs.index(m)
# note timeline: nid -> onset_q, dur
n2n = p.n2n
notes = {k: [v[1], v[2], v[3], v[5]] for k, v in n2n.items()}
json.dump({'midx': idx, 'occs': m['occs'], 'inv': [t['inversion'] for t in m['transforms']],
           'onset': [t['onset_q'] / 16 for t in m['transforms']], 'notes': notes},
          open('C:/m_a/video/work/data.json', 'w'))
print(idx, len(m['occs']), len(p.html))
