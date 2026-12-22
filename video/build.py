"""Build the analysis video from script.md: narration (edge-tts) + synced reader frames + slides -> mp4.
usage: python build.py [--preview]     (--preview: 2 fps frames, half length scenes 2/4/5 not cut; for a quick check)
Outputs: work/out/video.mp4, work/out/video.srt
"""
import asyncio, os, re, subprocess, sys, json, shutil
import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, 'work')
OUT = os.path.join(WORK, 'out' + ('' if '--lang=ru' not in sys.argv else '_ru'))
FF = imageio_ffmpeg.get_ffmpeg_exe()
LANG = 'ru' if '--lang=ru' in sys.argv else 'en'
SUF = '' if LANG == 'en' else '_ru'
VOICE = 'en-US-AndrewNeural' if LANG == 'en' else 'ru-RU-DmitryNeural'
FPS = 2 if '--preview' in sys.argv else 12
W, H, BAND = 1920, 1080, 130
MUSIC_LEN = 35.0                 # var2.wav length
GAP = 0.35                       # pause between sentences
LEAD = 0.5                       # narration starts this long after the scene starts
TAIL = 1.0
WAV = os.path.join(WORK, 'var2.wav')
FONT = 'C:/Windows/Fonts/arial.ttf'
FONTB = 'C:/Windows/Fonts/arialbd.ttf'


def font(sz, bold=False):
    return ImageFont.truetype(FONTB if bold else FONT, sz)


def run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode:
        raise RuntimeError(' '.join(map(str, cmd)) + '\n' + r.stderr[-1500:])
    return r


# ── script ──────────────────────────────────────────────────────────────────────────────────────

def parse_script():
    s = open(os.path.join(HERE, 'script.md' if '--lang=ru' not in sys.argv else 'script_ru.md'), encoding='utf-8').read()
    scenes = {}
    for m in re.finditer(r'^## Scene (\d+) .*?\n(.*?)(?=^## Scene |\n---\n)', s, re.S | re.M):
        n = int(m.group(1))
        q = re.search(r'Narration[^\n]*:\n"(.*?)"\s*$', m.group(2).strip(), re.S)
        scenes[n] = q.group(1).strip() if q else ''
    return scenes


def sentences(text):
    parts = re.split(r'(?<=[.!?])\s+', text.replace('\n', ' '))
    return [p.strip() for p in parts if p.strip()]


# ── narration ───────────────────────────────────────────────────────────────────────────────────

def tts(text, out):
    if os.path.exists(out) and os.path.getsize(out) > 0:
        return
    tmp = out + '.txt'
    open(tmp, 'w', encoding='utf-8').write(text)
    import time
    for attempt in range(10):
        try:
            run([sys.executable, os.path.join(HERE, 'tts.py'), VOICE, tmp, out])
            break
        except RuntimeError:
            if os.path.exists(out) and os.path.getsize(out) == 0:
                os.remove(out)
            if attempt == 9:
                raise
            time.sleep(5 * (attempt + 1))
    time.sleep(1.0)
    os.remove(tmp)


def duration(path):
    r = subprocess.run([FF, '-hide_banner', '-i', path], capture_output=True, text=True)
    m = re.search(r'Duration: (\d+):(\d+):([\d.]+)', r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def narrate(n, text):
    """-> list of (sentence, mp3 path, duration)"""
    res = []
    for i, snt in enumerate(sentences(text)):
        mp3 = os.path.join(WORK, 'tts' + SUF, f's{n}_{i:02d}.mp3')
        os.makedirs(os.path.dirname(mp3), exist_ok=True)
        # cache key: the sentence text, so edits re-render only what changed
        key = mp3 + '.key'
        if not (os.path.exists(key) and open(key, encoding='utf-8').read() == snt):
            if os.path.exists(mp3):
                os.remove(mp3)
            tts(snt.replace(' — ', ', ') if LANG == 'ru' else snt, mp3)   # the ru voice service rejects the em dash
            open(key, 'w', encoding='utf-8').write(snt)
        res.append((snt, mp3, duration(mp3)))
    return res



TXT = {
 'en': dict(
  t1='Counting a motif', t2='Bach, Aria variata alla maniera italiana, BWV 989', t3='Variation 2',
  t4='the three-step figure, its inversion, and the arithmetic of its count',
  a1='The beat divides by 2 and by 3', a2='quarter', a3='one bar of 4/4  =  16 sixteenths', a4='  sixteenths',
  a5='a triplet: 3 notes in the time of 2   (the motif lives here)',
  b1='Phrases come in fours, eights, twelves', b2='bars', b3='4 per row', b4='3 rows', b5='12 bars  =  ',
  c1='And how often does the motif return?', c2='built only from the factors 2 and 3',
  c3='Corpus test: 4,447 scores, mostly Bach', c4='smooth counts appear  x 2.23  more often than chance predicts',
  c5='(log-uniform null model)', slow='  -  slowly, one voice',
  k_demo1='The right hand plays three notes', k_demo2='So C-D-E', k_b='Phrases run', k_c='The question is'),
 'ru': dict(
  t1='Считаем мотив', t2='Бах, Aria variata alla maniera italiana, BWV 989', t3='Вариация 2',
  t4='трёхступенная фигура, её обращение и арифметика её числа',
  a1='Доля делится на 2 и на 3', a2='четверть', a3='один такт 4/4  =  16 шестнадцатых', a4='  шестнадцатых',
  a5='триоль: 3 ноты за время 2   (здесь живёт мотив)',
  b1='Фразы идут по четыре, восемь, двенадцать', b2='такты', b3='по 4 в ряду', b4='3 ряда', b5='12 тактов  =  ',
  c1='А сколько раз возвращается мотив?', c2='составлено только из множителей 2 и 3',
  c3='Проверка на корпусе: 4 447 партитур, в основном Бах', c4='гладкие числа встречаются в 2,23 раза чаще, чем даёт случайность',
  c5='(лог-равномерная нулевая модель)', slow='  -  медленно, одним голосом',
  k_demo1='Правая рука играет три ноты', k_demo2='Так что до-ре-ми', k_b='Фразы идут', k_c='Вопрос в том'),
}
TX = TXT[LANG]

# ── slides ──────────────────────────────────────────────────────────────────────────────────────

def canvas():
    im = Image.new('RGB', (W, H), 'white')
    return im, ImageDraw.Draw(im)


def centered(d, y, text, f, fill='#222'):
    w = d.textlength(text, font=f)
    d.text(((W - w) / 2, y), text, font=f, fill=fill)


def power(d, x, y, base, exp, sz, fill='#222'):
    """draw base^exp with a real superscript; returns the x after it"""
    d.text((x, y), base, font=font(sz, True), fill=fill)
    x += d.textlength(base, font=font(sz, True))
    d.text((x + 2, y - sz * 0.25), exp, font=font(int(sz * 0.6), True), fill=fill)
    return x + d.textlength(exp, font=font(int(sz * 0.6), True)) + 6


def slide_title():
    im, d = canvas()
    centered(d, 330, TX['t1'], font(110, True))
    centered(d, 480, TX['t2'], font(48))
    centered(d, 550, TX['t3'], font(48))
    centered(d, 700, TX['t4'], font(36), '#666')
    return im


def slide_a():          # a bar of 4/4 = 16 sixteenths; triplet = 3 in the time of 2
    im, d = canvas()
    centered(d, 90, TX['a1'], font(64, True))
    x0, y0, cw = 160, 270, 100
    for i in range(16):
        x = x0 + i * cw + (i // 4) * 20
        d.rectangle([x, y0, x + cw - 8, y0 + 110], fill='#dbe8f5' if (i // 4) % 2 == 0 else '#bfd7ee', outline='#1f77b4', width=3)
    for g in range(4):
        x = x0 + g * (4 * cw + 20)
        d.text((x + 120, y0 + 125), TX['a2'], font=font(34), fill='#555')
    centered(d, y0 + 200, TX['a3'], font(52))
    xx = power(d, 560, y0 + 275, '2', '4', 70)
    d.text((xx, y0 + 275), TX['a4'], font=font(70, True), fill='#222')
    ty = 720
    for k in range(3):
        x = 700 + k * 190
        d.rectangle([x, ty, x + 170, ty + 90], fill='#fbe3cc', outline='#e67e22', width=3)
    centered(d, ty + 110, TX['a5'], font(44), '#a04a00')
    return im


def slide_b():          # 12 bars = 2^2 x 3
    im, d = canvas()
    centered(d, 90, TX['b1'], font(64, True))
    x0, y0, bw, bh = 180, 210, 130, 150
    for r in range(3):
        for c in range(4):
            x = x0 + c * (bw + 10) + (c // 4) * 30 + 400
            y = y0 + r * (bh + 30)
            d.rectangle([x, y, x + bw, y + bh], fill='#e8f3e8', outline='#2ca02c', width=3)
            n = r * 4 + c + 1
            d.text((x + 45 if n < 10 else x + 30, y + 40), str(n), font=font(60, True), fill='#2a6a2a')
    d.text((180, 300), TX['b2'], font=font(54), fill='#555')
    d.text((180, 370), TX['b3'], font=font(40), fill='#777')
    d.text((180, 420), TX['b4'], font=font(40), fill='#777')
    tx = 180
    d.text((tx, 780), TX['b5'], font=font(80, True), fill='#222')
    x = tx + d.textlength(TX['b5'], font=font(80, True))
    x = power(d, x, 780, '2', '2', 80)
    d.text((x, 780), ' x 3', font=font(80, True), fill='#222')
    return im


def slide_c():          # 36 = 2^2 x 3^2, corpus result
    im, d = canvas()
    centered(d, 90, TX['c1'], font(64, True))
    x = 600
    d.text((x - 200, 270), '36  =  ', font=font(150, True), fill='#222')
    x += 340
    x = power(d, x, 270, '2', '2', 150)
    d.text((x, 270), ' x ', font=font(150, True), fill='#222')
    x += d.textlength(' x ', font=font(150, True))
    power(d, x, 270, '3', '2', 150)
    centered(d, 560, TX['c2'], font(54), '#555')
    d.rounded_rectangle([200, 640, W - 200, 900], radius=24, outline='#1f77b4', width=4, fill='#f3f8fd')
    centered(d, 665, TX['c3'], font(50, True), '#1f4e79')
    centered(d, 740, TX['c4'], font(44), '#1f4e79')
    centered(d, 810, TX['c5'], font(36), '#5a7fa0')
    return im


# ── frames ──────────────────────────────────────────────────────────────────────────────────────

def with_band(im, caption):
    """frame (W x H-BAND) or full slide -> W x H with a caption band at the bottom"""
    out = Image.new('RGB', (W, H), 'white')
    out.paste(im.crop((0, 0, W, H - BAND)), (0, 0))
    d = ImageDraw.Draw(out)
    d.rectangle([0, H - BAND, W, H], fill='#1b2a3a')
    f = font(46, True)
    d.text((50, H - BAND + 38), caption, font=f, fill='white')
    return out


def render_scene_frames(mode, t0, t1, fps, outdir):
    sys.path.insert(0, HERE)
    import render
    shutil.rmtree(outdir, ignore_errors=True)
    n = asyncio.run(render.render_frames(mode, t0, t1, fps, outdir))
    return n


def captionize(dirpath, caption):
    for fn in sorted(os.listdir(dirpath)):
        p = os.path.join(dirpath, fn)
        with_band(Image.open(p).convert('RGB'), caption).save(p)


# ── scene assembly ──────────────────────────────────────────────────────────────────────────────

CAPTIONS_EN = {
    1: 'BWV 989, Variation 2',
    2: 'Listen: the whole variation',
    3: 'The figure: three steps in a row, three triplet sixteenths',
    4: 'Rising entries: 18',
    5: 'Falling entries (inversion): 18',
    6: '18 rising  +  18 falling  =  36',
    7: 'Why smooth numbers?',
    8: 'The reader counts a motif',
}

CAPTIONS_RU = {
    1: 'BWV 989, вариация 2',
    2: 'Слушаем всю вариацию',
    3: 'Фигура: три ступени подряд, три триольные шестнадцатые',
    4: 'Восходящие вхождения: 18',
    5: 'Нисходящие вхождения (обращение): 18',
    6: '18 вверх  +  18 вниз  =  36',
    7: 'Почему гладкие числа?',
    8: 'Ридер считает мотив',
}
CAPTIONS = CAPTIONS_EN if LANG == 'en' else CAPTIONS_RU


def build_scene(n, text):
    if n == 3:
        return build_scene3(text)
    narr = narrate(n, text)
    spent = LEAD
    starts = []
    for snt, mp3, dur in narr:
        starts.append(spent)
        spent += dur + GAP
    narr_end = spent - GAP + TAIL
    music = n in (2, 4, 5)
    total = max(narr_end, MUSIC_LEN) if music else narr_end
    scene_dir = os.path.join(WORK, 'scenes' + SUF)
    os.makedirs(scene_dir, exist_ok=True)
    vid = os.path.join(scene_dir, f'scene{n}.mp4')
    cap = CAPTIONS[n]
    fdir = os.path.join(WORK, 'frames', f'scene{n}{SUF}')

    # video
    if music:
        mode = {2: 'none', 4: 'direct', 5: 'inv'}[n]
        raw = os.path.join(WORK, 'frames', f'raw_{mode}_{FPS}')
        if not os.path.exists(os.path.join(raw, 'DONE')):
            render_scene_frames(mode, 0.0, MUSIC_LEN, FPS, raw)
            open(os.path.join(raw, 'DONE'), 'w').write('1')
        shutil.rmtree(fdir, ignore_errors=True)
        shutil.copytree(raw, fdir)
        os.remove(os.path.join(fdir, 'DONE'))
        captionize(fdir, cap)
        vin = ['-framerate', str(FPS), '-i', os.path.join(fdir, 'f%05d.png')]
        vf = f'tpad=stop_mode=clone:stop_duration={max(0, total - MUSIC_LEN):.2f},format=yuv420p'
    else:
        if n == 1:
            im = with_band(slide_title(), cap)
        elif n == 7:
            slides = [with_band(f(), cap) for f in (slide_a, slide_b, slide_c)]
            im = None
        elif n == 3:
            render_scene_frames('direct', 0.45, 0.45, FPS, fdir)
            im = with_band(Image.open(os.path.join(fdir, 'f00000.png')).convert('RGB'), cap)
        else:  # 6, 8 : the final state, all entries
            render_scene_frames('all', MUSIC_LEN - 1, MUSIC_LEN - 1, FPS, fdir)
            im = with_band(Image.open(os.path.join(fdir, 'f00000.png')).convert('RGB'), cap)
        if n == 7:
            # slide switches: a until "Phrases run", b until "The question is", c to the end
            idx_b = next(i for i, (s, _m, _d) in enumerate(narr) if s.startswith(TX['k_b']))
            idx_c = next(i for i, (s, _m, _d) in enumerate(narr) if s.startswith(TX['k_c']))
            cut_b = starts[idx_b] - GAP / 2
            cut_c = starts[idx_c] - GAP / 2
            for k, im_k in enumerate(slides):
                im_k.save(os.path.join(WORK, f'slide7_{k}{SUF}.png'))
            segs = [(0, cut_b), (cut_b, cut_c), (cut_c, total)]
            parts = []
            for k, (a, b) in enumerate(segs):
                part = os.path.join(scene_dir, f'scene7_{k}.mp4')
                run([FF, '-y', '-loop', '1', '-framerate', str(FPS), '-i', os.path.join(WORK, f'slide7_{k}{SUF}.png'),
                     '-t', f'{b - a:.3f}', '-vf', 'format=yuv420p', '-c:v', 'libx264', '-preset', 'fast', part])
                parts.append(part)
            lst = os.path.join(scene_dir, 'scene7_list.txt')
            open(lst, 'w').write(''.join(f"file '{p.replace(chr(92), '/')}'\n" for p in parts))
            silent = os.path.join(scene_dir, 'scene7_silent.mp4')
            run([FF, '-y', '-f', 'concat', '-safe', '0', '-i', lst, '-c', 'copy', silent])
            vin = ['-i', silent]
            vf = 'format=yuv420p'
        else:
            png = os.path.join(WORK, f'still{n}{SUF}.png')
            im.save(png)
            vin = ['-loop', '1', '-framerate', str(FPS), '-i', png, '-t', f'{total:.3f}']
            vf = 'format=yuv420p'

    # audio: narration sentences placed on the timeline, music (ducked under narration in 4/5)
    ains, fparts = [], []
    k = 0
    for (snt, mp3, dur), st in zip(narr, starts):
        ains += ['-i', mp3]
        fparts.append(f'[{k + 1}:a]adelay={int(st * 1000)}|{int(st * 1000)}[a{k}]')
        k += 1
    mix_in = ''.join(f'[a{i}]' for i in range(k))
    if music:
        ains += ['-i', WAV]
        gain = {2: 1.0, 4: 0.45, 5: 0.45}[n]
        fparts.append(f'[{k + 1}:a]volume={gain}[m]')
        mix_in += '[m]'
        nin = k + 1
    else:
        nin = k
    fparts.append(f'{mix_in}amix=inputs={nin}:normalize=0,apad=whole_dur={total:.3f}[aout]')
    # video input is input 0, narration 1..k, music k+1
    cmd = [FF, '-y'] + vin + ains + ['-filter_complex', ';'.join(fparts), '-vf', vf,
           '-map', '0:v', '-map', '[aout]', '-t', f'{total:.3f}', '-c:v', 'libx264', '-preset', 'fast',
           '-r', str(FPS), '-c:a', 'aac', '-b:a', '192k', '-ar', '44100', vid]
    run(cmd)
    return vid, total, [(snt, st) for (snt, _m, _d), st in zip(narr, starts)], [d for _s, _m, d in narr]


# ── scene 3: the figure, played slowly (one voice) ──────────────────────────────────────────────

STEP = 0.8                       # seconds per note of a slow demonstration
FLUID = os.path.join(HERE, 'tools', 'fs', 'fluidsynth-v2.6.4-win10-x64-cpp11', 'bin', 'fluidsynth.exe')
SF2 = os.path.join(HERE, 'tools', 'gu.sf2')


def demo_wav(name, pitches):
    """one-voice slow demonstration (piano), STEP seconds per note"""
    import music21
    wav = os.path.join(WORK, f'demo_{name}.wav')
    if os.path.exists(wav):
        return wav
    st = music21.stream.Stream()
    st.insert(0, music21.tempo.MetronomeMark(number=60.0 / STEP))
    for i, p in enumerate(pitches):
        n = music21.note.Note(p, quarterLength=1.0)
        n.volume.velocity = 85
        st.insert(i, n)
    mid = os.path.join(WORK, f'demo_{name}.mid')
    st.write('midi', fp=mid)
    run([FLUID, '-ni', '-F', wav, '-r', '44100', SF2, mid])
    return wav


def find_occ(q, inv=False):
    d = json.load(open(os.path.join(WORK, 'data.json')))
    for i, (o, v) in enumerate(zip(d['onset'], d['inv'])):
        if abs(o - q) < 1e-6 and v == inv:
            return i
    raise KeyError(q)


def build_scene3(narr_text):
    import render
    narr = narrate(3, narr_text)
    # (after which sentence index, demo name, pitches, occurrence index)
    after = {}
    for i, (snt, _m, _d) in enumerate(narr):
        if snt.startswith(TX['k_demo1']):
            after[i] = [('cde', ['C5', 'D5', 'E5'], find_occ(0.5))]
        if snt.startswith(TX['k_demo2']):
            after[i] = [('bcd', ['B4', 'C5', 'D5'], find_occ(2.5)), ('gab', ['G5', 'A5', 'B5'], find_occ(18.5))]
    cap = CAPTIONS[3]
    scene_dir = os.path.join(WORK, 'scenes3' + SUF)
    shutil.rmtree(scene_dir, ignore_errors=True)
    os.makedirs(scene_dir)
    # still: plain first system
    fstill = os.path.join(WORK, 'frames', 'scene3_still' + SUF)
    render_scene_frames('none', -1.0, -1.0, FPS, fstill)
    still_png = os.path.join(scene_dir, 'still.png')
    with_band(Image.open(os.path.join(fstill, 'f00000.png')).convert('RGB'), cap).save(still_png)

    segs, audio = [], []           # segs: (kind, start, duration, payload); audio: (path, start)
    t = LEAD
    segs.append(('still', 0.0, LEAD, None))
    for i, (snt, mp3, dur) in enumerate(narr):
        audio.append((mp3, t))
        segs.append(('still', t, dur + GAP, None))
        t += dur + GAP
        for name, pitches, occ in after.get(i, []):
            wav = demo_wav(name, pitches)
            ddur = 0.3 + 3 * STEP + 0.6
            audio.append((wav, t + 0.3))           # the demo audio starts after the `pre` pause of the frames
            segs.append(('demo', t, ddur, (name, occ)))
            t += ddur + 0.2
    segs.append(('still', t, TAIL, None))
    total = t + TAIL

    parts = []
    for k, (kind, st, dur, payload) in enumerate(segs):
        part = os.path.join(scene_dir, f'p{k:02d}.mp4')
        if kind == 'still':
            run([FF, '-y', '-loop', '1', '-framerate', str(FPS), '-i', still_png, '-t', f'{dur:.3f}',
                 '-vf', 'format=yuv420p', '-r', str(FPS), '-c:v', 'libx264', '-preset', 'fast', part])
        else:
            name, occ = payload
            fd = os.path.join(WORK, 'frames', f'scene3_{name}{SUF}')
            shutil.rmtree(fd, ignore_errors=True)
            nfr = asyncio.run(render.render_demo(occ, STEP, FPS, fd, pre=0.3, post=0.6 + 0.2))
            captionize(fd, cap + TX['slow'])
            run([FF, '-y', '-framerate', str(FPS), '-i', os.path.join(fd, 'f%05d.png'), '-t', f'{dur:.3f}',
                 '-vf', f'tpad=stop_mode=clone:stop_duration=2,format=yuv420p', '-r', str(FPS),
                 '-c:v', 'libx264', '-preset', 'fast', part])
        parts.append(part)
    lst = os.path.join(scene_dir, 'list.txt')
    open(lst, 'w').write(''.join(f"file '{p.replace(chr(92), '/')}'\n" for p in parts))
    silent = os.path.join(scene_dir, 'silent.mp4')
    run([FF, '-y', '-f', 'concat', '-safe', '0', '-i', lst, '-c', 'copy', silent])
    ains, fparts = [], []
    for k, (path, st) in enumerate(audio):
        ains += ['-i', path]
        fparts.append(f'[{k + 1}:a]adelay={int(st * 1000)}|{int(st * 1000)}[a{k}]')
    mix = ''.join(f'[a{k}]' for k in range(len(audio)))
    fparts.append(f'{mix}amix=inputs={len(audio)}:normalize=0,apad=whole_dur={total:.3f}[aout]')
    vid = os.path.join(WORK, 'scenes' + SUF, 'scene3.mp4')
    os.makedirs(os.path.dirname(vid), exist_ok=True)
    run([FF, '-y', '-i', silent] + ains + ['-filter_complex', ';'.join(fparts), '-map', '0:v', '-map', '[aout]',
        '-t', f'{total:.3f}', '-c:v', 'libx264', '-preset', 'fast', '-r', str(FPS), '-c:a', 'aac', '-b:a', '192k',
        '-ar', '44100', vid])
    sents = [(snt, st) for (snt, _m, _d), (_p, st) in zip(narr, [a for a in audio if a[0].endswith('.mp3')])]
    return vid, total, sents, [d for _s, _m, d in narr]


def srt_time(t):
    ms = int(round(t * 1000))
    return f'{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}'


def main():
    only = [int(a) for a in sys.argv[1:] if a.isdigit()]
    os.makedirs(OUT, exist_ok=True)
    scenes = parse_script()
    vids, srt, t_off, idx = [], [], 0.0, 1
    for n in sorted(scenes):
        if only and n not in only:
            continue
        print('scene', n, flush=True)
        vid, total, sents, durs = build_scene(n, scenes[n])
        vids.append(vid)
        for (snt, st), d in zip(sents, durs):
            srt.append(f'{idx}\n{srt_time(t_off + st)} --> {srt_time(t_off + st + d)}\n{snt}\n')
            idx += 1
        t_off += total
    lst = os.path.join(OUT, 'list.txt')
    open(lst, 'w').write(''.join(f"file '{v.replace(chr(92), '/')}'\n" for v in vids))
    final = os.path.join(OUT, 'video.mp4' if not only else 'partial.mp4')
    try:
        open(final, 'ab').close()
    except PermissionError:           # the previous file is open in a player: write next to it
        final = final.replace('.mp4', '_new.mp4')
        print('video.mp4 is locked, writing', final)
    run([FF, '-y', '-f', 'concat', '-safe', '0', '-i', lst, '-c:v', 'libx264', '-preset', 'fast', '-c:a', 'aac',
         '-pix_fmt', 'yuv420p', '-r', str(FPS), final])
    open(os.path.join(OUT, 'video.srt' if not only else 'partial.srt'), 'w', encoding='utf-8').write('\n'.join(srt))
    print('done', final, round(t_off, 1), 's')


if __name__ == '__main__':
    main()
