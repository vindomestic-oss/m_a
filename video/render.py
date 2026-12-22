"""Frame renderer: reader score page -> PNG frames synchronised with the audio.
usage (as module): render_frames(mode, t0, t1, fps, outdir)   mode: all | direct | inv | none
Time: t_sec = onset_quarters * 60 / BPM  (the MIDI/WAV made by music21 uses the file's tempo)."""
import asyncio, json, os, sys
from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, 'work')
BPM = 92.0
W, H = 1920, 1080
ZOOM = 1.9
ZOOM_DEMO = 3.4          # slow demonstrations: the figure close up
CAPTION_H = 130          # bottom band for captions (composited later)
LEAD_VIS = 0.02          # the picture leads the sound by 20 ms (a frame shows its interval [t, t+1/fps))

JS = r"""
(() => {
  const D = %DATA%;
  const BPM = %BPM%;
  const q2s = q => q * 60 / BPM;
  document.body.style.margin = '0';
  const keep = ['score-pages', 'motif-tooltip'];
  Array.from(document.body.children).forEach(e => { if (!keep.includes(e.id)) e.style.display = 'none'; });
  const sp = document.getElementById('score-pages');
  sp.style.zoom = %ZOOM%;
  sp.style.margin = '0 0 0 20px';
  document.body.style.paddingBottom = '1100px';
  const ov = document.createElement('div');
  ov.id = 'ov'; ov.style.cssText = 'position:absolute;left:0;top:0;width:0;height:0;pointer-events:none';
  document.body.appendChild(ov);
  const el = id => document.getElementById(id);
  const COL = {dir: '#1f77b4', inv: '#e67e22', snd: '#d62728'};
  window.setState = (t, mode) => {
    // reset
    for (const id in D.notes) { const e = el(id); if (e) e.removeAttribute('fill'); }
    ov.innerHTML = '';
    // sounding notes
    for (const id in D.notes) {
      const n = D.notes[id], on = q2s(n[3]), off = q2s(n[3] + n[2]);
      const e = el(id);
      if (e && on <= t + 1e-6 && t < off - 1e-6) e.setAttribute('fill', COL.snd);
    }
    let k = 0, last = null;
    D.occs.forEach((o, i) => {
      const inv = D.inv[i];
      if (mode === 'none' || (mode === 'direct' && inv) || (mode === 'inv' && !inv)) return;
      k++;
      if (q2s(D.onset[i]) > t + 1e-6) return;
      const col = inv ? COL.inv : COL.dir;
      let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
      o.forEach(id => {
        const e = el(id); if (!e) return;
        const n = D.notes[id];
        if (!(n && q2s(n[3]) <= t + 1e-6 && q2s(n[3]) < t - 1e-6)) { /* colour only notes already played */ }
        if (n && q2s(n[3]) <= t + 1e-6 && !(q2s(n[3]) <= t && t < q2s(n[3] + n[2]))) e.setAttribute('fill', col);
        const r = e.getBoundingClientRect();
        x0 = Math.min(x0, r.left); y0 = Math.min(y0, r.top); x1 = Math.max(x1, r.right); y1 = Math.max(y1, r.bottom);
      });
      if (x0 > 1e8) return;
      const pad = 8, sx = scrollX, sy = scrollY;
      const b = document.createElement('div');
      b.style.cssText = `position:absolute;left:${x0 + sx - pad}px;top:${y0 + sy - pad}px;width:${x1 - x0 + 2 * pad}px;height:${y1 - y0 + 2 * pad}px;border:3px solid ${col};border-radius:4px;box-sizing:border-box`;
      const lab = document.createElement('div');
      lab.textContent = String(k);
      lab.style.cssText = `position:absolute;left:${x0 + sx - pad}px;top:${y0 + sy - pad - 34}px;font:bold 28px sans-serif;color:${col}`;
      ov.appendChild(b); ov.appendChild(lab);
      last = y0 + sy;
    });
    // camera target: system of the currently sounding note, else last box
    let cy = null;
    for (const id in D.notes) {
      const n = D.notes[id], on = q2s(n[3]), off = q2s(n[3] + n[2]);
      if (on <= t + 1e-6 && t < off - 1e-6) { const e = el(id); if (e) { const r = e.getBoundingClientRect(); cy = r.top + scrollY; break; } }
    }
    return cy !== null ? cy : last;
  };

  // slow one-voice demonstration of occurrence k: note j is "sounding" during [j*step, (j+1)*step)
  window.setDemo = (k, tl, step) => {
    for (const id in D.notes) { const e = el(id); if (e) e.removeAttribute('fill'); }
    ov.innerHTML = '';
    const o = D.occs[k], col = D.inv[k] ? COL.inv : COL.dir;
    if (tl < 0) { const e0 = el(o[0]); return e0 ? e0.getBoundingClientRect().top + scrollY : null; }
    let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
    o.forEach((id, j) => {
      const e = el(id); if (!e) return;
      if (tl >= j * step) e.setAttribute('fill', tl < (j + 1) * step ? COL.snd : col);
      const r = e.getBoundingClientRect();
      x0 = Math.min(x0, r.left); y0 = Math.min(y0, r.top); x1 = Math.max(x1, r.right); y1 = Math.max(y1, r.bottom);
    });
    const pad = 8, sx = scrollX, sy = scrollY;
    const b = document.createElement('div');
    b.style.cssText = `position:absolute;left:${x0 + sx - pad}px;top:${y0 + sy - pad}px;width:${x1 - x0 + 2 * pad}px;height:${y1 - y0 + 2 * pad}px;border:3px solid ${col};border-radius:4px;box-sizing:border-box`;
    ov.appendChild(b);
    return y0 + sy;
  };
  window.systems = () => Array.from(document.querySelectorAll('g.system')).map(e => { const r = e.getBoundingClientRect(); return [r.top + scrollY, r.bottom + scrollY]; });
})();
"""

async def render_frames(mode, t0, t1, fps, outdir, scene_pad=0):
    os.makedirs(outdir, exist_ok=True)
    data = open(os.path.join(WORK, 'data.json')).read()
    js = JS.replace('%DATA%', data).replace('%BPM%', str(BPM)).replace('%ZOOM%', str(ZOOM))
    async with async_playwright() as pw:
        b = await pw.chromium.launch(executable_path='C:/Program Files/Google/Chrome/Application/chrome.exe')
        pg = await b.new_page(viewport={'width': W, 'height': H})
        await pg.goto('file:///' + os.path.join(WORK, 'page.html').replace('\\', '/'))
        await pg.wait_for_timeout(1200)
        await pg.evaluate(js)
        systems = await pg.evaluate('window.systems()')
        n = int(round((t1 - t0) * fps))
        cam = None
        for i in range(n + 1):
            t = t0 + i / fps
            cy = await pg.evaluate(f'window.setState({t + 0.5 / fps + LEAD_VIS}, {json.dumps(mode)})')
            # camera: show the system holding cy (plus the next one if it fits); smooth follow
            if cy is not None:
                for s0, s1 in systems:
                    if s0 - 40 <= cy <= s1 + 40:
                        target = max(0, s0 - 90)
                        break
                else:
                    target = cam if cam is not None else 0
                cam = target if cam is None else cam + (target - cam) * 0.35
            elif cam is None:
                cam = max(0, systems[0][0] - 90)
            await pg.screenshot(path=os.path.join(outdir, f'f{i:05d}.png'),
                                clip={'x': 0, 'y': cam, 'width': W, 'height': H - CAPTION_H}, full_page=True)
        await b.close()
    return n + 1


async def render_demo(occ_idx, step, fps, outdir, pre=0.3, post=0.6):
    """frames of the slow demonstration of one occurrence (3 notes, `step` s each)."""
    os.makedirs(outdir, exist_ok=True)
    data = open(os.path.join(WORK, 'data.json')).read()
    js = JS.replace('%DATA%', data).replace('%BPM%', str(BPM)).replace('%ZOOM%', str(ZOOM))
    async with async_playwright() as pw:
        b = await pw.chromium.launch(executable_path='C:/Program Files/Google/Chrome/Application/chrome.exe')
        pg = await b.new_page(viewport={'width': W, 'height': H})
        await pg.goto('file:///' + os.path.join(WORK, 'page.html').replace('\\', '/'))
        await pg.wait_for_timeout(1200)
        await pg.evaluate(js)
        await pg.evaluate(f"document.getElementById('score-pages').style.zoom = {ZOOM_DEMO}")
        await pg.wait_for_timeout(300)
        cy0 = await pg.evaluate(f'window.setDemo({occ_idx}, -1, {step})')
        cx0 = await pg.evaluate(f"(function(){{const r=document.getElementById({json.dumps(json.loads(data)['occs'][occ_idx][1])}).getBoundingClientRect();return r.left+scrollX;}})()")
        cam = max(0, cy0 - 330)
        camx = max(0, cx0 - W / 2)
        total = pre + 3 * step + post
        n = int(round(total * fps))
        for i in range(n):
            tl = i / fps + 0.5 / fps + LEAD_VIS - pre          # tl < 0: the box is not drawn yet
            await pg.evaluate(f'window.setDemo({occ_idx}, {tl}, {step})')
            await pg.screenshot(path=os.path.join(outdir, f'f{i:05d}.png'),
                                clip={'x': camx, 'y': cam, 'width': W, 'height': H - CAPTION_H}, full_page=True)
        await b.close()
    return n

if __name__ == '__main__':
    mode, t0, t1, fps, out = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), float(sys.argv[4]), sys.argv[5]
    print(asyncio.run(render_frames(mode, t0, t1, fps, out)))
