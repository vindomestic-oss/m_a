#!/usr/bin/env python3
# version: 2026-03-29
"""
Kern Score Reader
- tkinter: file browser (main thread)
- HTTP server: serves rendered score HTML (background thread)
- Default browser: displays the score at http://localhost:PORT
"""

import json
import math
import time
import multiprocessing
import os
import queue
import re
import threading
import warnings
import webbrowser
import xml.etree.ElementTree as ET
from collections import defaultdict
import tkinter as tk
from tkinter import ttk
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer, TCPServer

warnings.filterwarnings("ignore")

import verovio

KERN_DIR     = os.path.join(os.path.dirname(os.path.dirname(__file__)), "kern")
VEROVIO_DATA = os.path.join(os.path.dirname(verovio.__file__), "data")
SERVER_PORT  = 8765

# Only these subdirectories are shown in the file list
KERN_ALLOWED = (
    os.path.join("musedata", "bach", "keyboard", "wtc-1"),        # WTC1 preludes
    os.path.join("musedata", "bach", "keyboard", "wtc-2"),        # WTC2 preludes
    os.path.join("osu", "classical", "bach", "wtc-1"),             # WTC1 fugues
    os.path.join("osu", "classical", "bach", "wtc-2"),             # WTC2 fugues
    os.path.join("osu", "classical", "bach", "inventions"),        # Inventions
    os.path.join("musedata", "bach", "chorales"),                   # Chorales
    os.path.join("craigsapp", "bach", "chorales-370"),             # 370 Chorales (craigsapp)
    os.path.join("craigsapp", "bach", "musical-offering"),         # Musical Offering BWV 1079
    os.path.join("users", "craig", "classical", "bach", "violin"), # Violin sonatas & partitas
    os.path.join("users", "craig", "classical", "bach", "cello"),  # Cello suites
    "permut",                                                       # Permuted files
    # Baroque (non-Bach)
    os.path.join("musedata", "corelli"),                            # Corelli Op.1,3,4,5,6
    os.path.join("musedata", "vivaldi"),                            # Vivaldi Op.1,2
    os.path.join("ccarh", "vivaldi"),                               # Vivaldi Op.8
    os.path.join("users", "craig", "classical", "scarlatti"),      # D. Scarlatti sonatas
    os.path.join("users", "craig", "classical", "buxtehude"),      # Buxtehude
    os.path.join("users", "craig", "classical", "frescobaldi"),    # Frescobaldi
    os.path.join("users", "craig", "classical", "handel"),         # Handel
    os.path.join("users", "craig", "classical", "monteverdi"),     # Monteverdi
)

_vtk = verovio.toolkit()
_vtk.setResourcePath(VEROVIO_DATA)

# ── shared state ──────────────────────────────────────────────────────────────

_START_VERSION = str(int(time.time()))  # unique per server start → browser always reloads on restart
_state = {
    "html":       f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<script>
(function(){{
  var cur="{_START_VERSION}";
  var es=new EventSource('/events');
  es.onmessage=function(e){{
    if(e.data!==cur){{ es.close(); window.location.replace('/?t='+Date.now()); }}
  }};
}})();
</script>
</head><body style='font:16px sans-serif;padding:40px;color:#888'>
Select a kern file in the panel.</body></html>""",
    "version":    _START_VERSION,
    "seqs":             [],    # [(voice_key, interval_seq), ...] for current file
    "tail_seqs":        [],    # [(voice_key, interval_seq of split tie heads, tail_idx), ...] ("(" in search)
    "beat_dur_q":       1.0,
    "pickup_dur_q":     0.0,
    "search_rpt_info":  [],     # list of {rpt_start, rpt_end, shift, play2_end}
    "nid_to_note":      {},     # nid → (nid, pname, oct_int, dur_q, midi_val, onset_q)
    "beam_of":          {},     # nid → beam_group_id
    "transpose_semitones": 0,   # chromatic semitone shift applied to rendered score
    "current_path":     None,   # path of the last successfully loaded file
}
_state_lock = threading.Lock()

# ── SSE clients ───────────────────────────────────────────────────────────────

_sse_clients = []
_sse_lock    = threading.Lock()

_browser_pid = None  # int PID of the browser process, set at launch

def _notify_sse(version):
    """Push new version to all connected SSE clients."""
    msg = f"data: {version}\n\n".encode()
    with _sse_lock:
        dead = []
        for q in _sse_clients:
            try:
                q.put_nowait(msg)
            except Exception:
                dead.append(q)
        for q in dead:
            _sse_clients.remove(q)

# ── HTTP server ───────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass  # silence server logs

    def do_GET_events(self):
        """Server-Sent Events: push version number whenever score changes."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = queue.Queue()
        with _sse_lock:
            _sse_clients.append(q)
        try:
            # send current version immediately so the client can compare
            with _state_lock:
                cur = _state["version"]
            self.wfile.write(f"data: {cur}\n\n".encode())
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=20)
                    self.wfile.write(msg)
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")  # prevent proxy timeout
                    self.wfile.flush()
        except Exception:
            pass
        finally:
            with _sse_lock:
                try:
                    _sse_clients.remove(q)
                except ValueError:
                    pass

    def do_POST(self):
        if self.path == "/load":
            try:
                length = int(self.headers.get("Content-Length", 0))
                fname = self.rfile.read(length).decode("utf-8").strip()
                match = None
                for root, _dirs, files in os.walk(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
                    if fname in files:
                        match = os.path.join(root, fname)
                        break
                if match is None:
                    try:
                        import music21.corpus as _c
                        for p in _c.getCorePaths():
                            if os.path.basename(str(p)) == fname:
                                match = str(p); break
                    except Exception:
                        pass
                if match:
                    import threading
                    threading.Thread(target=load_file_bg, args=(match, lambda s: None), daemon=True).start()
                    body = match.encode()
                    self.send_response(200)
                else:
                    body = b"not found"
                    self.send_response(404)
                self.send_header("Content-Type","text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as _e:
                body = str(_e).encode()
                self.send_response(500)
                self.send_header("Content-Type","text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            return
        if self.path == "/search":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8").strip()
            try:
                result = _search_motif(body)
                resp = json.dumps(result).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", len(resp))
                self.end_headers()
                self.wfile.write(resp)
            except Exception as e:
                msg = json.dumps({"error": str(e)}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", len(msg))
                self.end_headers()
                self.wfile.write(msg)
        elif self.path == "/edit":
            length = int(self.headers.get("Content-Length", 0))
            try:
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                with _state_lock:
                    _cur_path = _state.get("current_path")
                if not _cur_path:
                    raise ValueError("no file loaded")
                if req.get("undo"):
                    res = {"msg": _undo_last_edit(_cur_path)}
                else:
                    _al = req.get("alter")
                    res = _edit_with_undo(_cur_path, str(req.get("nid", "")), int(req.get("semitones", 0)),
                                          None if _al is None else int(_al))
                import threading as _th
                _th.Thread(target=load_file_bg, args=(_cur_path, lambda s, **kw: None), daemon=True).start()
                resp = json.dumps({"ok": True, **res}).encode("utf-8")
                self.send_response(200)
            except Exception as e:
                import traceback as _tb
                with _state_lock:
                    _cp = _state.get("current_path")
                try:
                    with open(os.path.join(os.path.dirname(_EDIT_UNDO_DIR), '_edit_error.log'), 'a', encoding='utf-8') as _lf:
                        _lf.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} path={_cp!r}\n{_tb.format_exc()}\n")
                except Exception:
                    pass
                resp = json.dumps({"ok": False, "error": f"{e}  [{type(e).__name__}; file: {_cp}]"}).encode("utf-8")
                self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", len(resp))
            self.end_headers()
            self.wfile.write(resp)
        elif self.path == "/transpose":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8").strip()
            try:
                semitones = int(body)
            except ValueError:
                semitones = 0
            with _state_lock:
                _state["transpose_semitones"] = semitones
                _cur_path = _state.get("current_path")
            if _cur_path:
                import threading as _th
                _th.Thread(target=load_file_bg, args=(_cur_path, lambda s, **kw: None), daemon=True).start()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", 2)
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(405)
            self.end_headers()

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == "/events":
            self.do_GET_events()
            return
        if path == "/staff_svg":
            from urllib.parse import parse_qs, urlparse as _urlparse
            _qs   = parse_qs(_urlparse(self.path).query)
            _nids = [n for n in _qs.get('nids', [''])[0].split(',') if n]
            with _state_lock:
                _n2n = _state.get("nid_to_note", {})
                _bof = _state.get("beam_of", {})
            _ni = [((_n2n[n][1]).lower(), _n2n[n][2], _n2n[n][3], _n2n[n][4], n)
                   for n in _nids if n in _n2n]
            _svg = _mini_staff_svg(_ni, _bof) if _ni else ''
            _body = _svg.encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Content-Length", len(_body))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(_body)
            return
        if path == "/shutdown":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"bye")
            print("[kern_reader] shutdown requested — new instance starting", flush=True)
            threading.Thread(target=lambda: os._exit(0), daemon=True).start()
            return
        with _state_lock:
            if path == "/version":
                body = _state["version"].encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", len(body))
                self.end_headers()
                self.wfile.write(body)
            else:
                body = _state["html"].encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", len(body))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)


class _ThreadingHTTPServer(ThreadingTCPServer):
    allow_reuse_address = True

def start_server():
    srv = _ThreadingHTTPServer(("127.0.0.1", SERVER_PORT), Handler)
    srv.serve_forever()

# ── file discovery ────────────────────────────────────────────────────────────

def find_kern_files(root: str):
    files = []
    for dirpath, _, fnames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        if not any(rel_dir.startswith(a) for a in KERN_ALLOWED):
            continue
        for fname in sorted(fnames):
            if fname.endswith(".krn"):
                full = os.path.join(dirpath, fname)
                rel  = os.path.relpath(full, root).replace("\\", "/")
                files.append((rel, full))
    import re as _re
    def _sort_key(rel):
        fname = os.path.basename(rel)
        m = _re.match(r'wtc([12])([pf])(\d+)(?:_\w+)?\.krn', fname)
        if m:
            wtc_set = int(m.group(1))
            pf = 0 if m.group(2) == 'p' else 1
            num = int(m.group(3))
            return (0, wtc_set, num, pf, '')
        return (1, 0, 0, 0, rel)
    files.sort(key=lambda x: _sort_key(x[0]))
    return files


XML_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "musicxml")


def find_xml_files(root: str):
    """Return [(rel, full), ...] for all .xml files under root."""
    files = []
    if not os.path.isdir(root):
        return files
    for dirpath, _, fnames in os.walk(root):
        for fname in sorted(fnames):
            if fname.lower().endswith('.xml'):
                full = os.path.join(dirpath, fname)
                rel  = 'musicxml/' + os.path.relpath(full, root).replace('\\', '/')
                files.append((rel, full))
    return files


_COMPOSER_MAP = {
    'bach':           'Bach',
    'palestrina':     'Palestrina',
    'beethoven':      'Beethoven',
    'mozart':         'Mozart',
    'haydn':          'Haydn',
    'monteverdi':     'Monteverdi',
    'josquin':        'Josquin',
    'schumann_robert':'Schumann R.',
    'schumann_clara': 'Schumann C.',
    'chopin':         'Chopin',
    'corelli':        'Corelli',
    'handel':         'Handel',
    'schubert':       'Schubert',
    'webern':         'Webern',
    'weber':          'Weber',
    'schoenberg':     'Schoenberg',
    'verdi':          'Verdi',
    'joplin':         'Joplin',
    'cpebach':        'C.P.E. Bach',
    'trecento':       'Trecento',
    'ciconia':        'Ciconia',
    'beach':          'Beach',
    'luca':           'Luca',
    'lusitano':       'Lusitano',
    'liliuokalani':   'Liliuokalani',
    'johnson_j_r':    'Johnson J.R.',
}


_KERN_COMPOSER = {
    'corelli':     'Corelli',
    'vivaldi':     'Vivaldi',
    'scarlatti':   'Scarlatti D.',
    'buxtehude':   'Buxtehude',
    'frescobaldi': 'Frescobaldi',
    'handel':      'Handel',
    'telemann':    'Telemann',
    'monteverdi':  'Monteverdi',
    'mozart':      'Mozart',
    'beethoven':   'Beethoven',
}

# ── Bach cycle grouping ────────────────────────────────────────────────────────

_BACH_CYCLE_ORDER = [
    'WTC, Book I',
    'WTC, Book II',
    'Inventions',
    'Sinfonias',
    'English Suites',
    'French Suites',
    'Keyboard Partitas',
    'Goldberg Variations',
    'Aria variata (BWV 989)',
    'French Overture (BWV 831)',
    'Art of Fugue',
    'Violin Sonatas & Partitas',
    'Cello Suites',
    'Flute Sonatas',
    'Gamba Sonatas',
    'Violin Sonatas with Keyboard',
    'Brandenburg Concertos',
    'Concertos',
    'Orchestral Suites',
    'Organ Sonatas',
    'Orgelbüchlein',
    'Great Eighteen',
    'Organ Mass (Clavier-Übung III)',
    'Chorale Preludes',
    'Chorale Harmonizations',
    'Cantatas',
    'Passions & Oratorios',
    'Motets & Masses',
    'Notebook for A.M. Bach',
    'Toccatas & Preludes',
    'Kleine Präludien (BWV 924–931)',
    'Capriccio (BWV 992)',
    'Small Keyboard Works',
    'Other Bach',
]

_BACH_CYCLE_IDX = {c: i for i, c in enumerate(_BACH_CYCLE_ORDER)}


def _bach_cycle(rel: str) -> str:
    """Return cycle/collection name for a Bach file (kern or lilypond XML)."""
    import re as _re
    r = rel.replace('\\', '/').lower()
    fname = r.split('/')[-1]
    stem  = fname.rsplit('.', 1)[0]

    # ── kern files: use directory context ─────────────────────────────────────
    if fname.endswith('.krn'):
        # WTC
        m = _re.match(r'wtc([12])([pf])(\d+)', stem)
        if m:
            return 'WTC, Book I' if m.group(1) == '1' else 'WTC, Book II'
        # Inventions
        if _re.match(r'inven\d+', stem):
            return 'Inventions'
        # Cello suites by directory
        if '/cello/' in r:
            return 'Cello Suites'
        # Violin by directory or filename
        if '/violin/' in r or _re.match(r'(partita|sonata)\d', stem):
            return 'Violin Sonatas & Partitas'
        # Brandenburg by directory
        if '/brandenburg/' in r or _re.match(r'bwv104[6-9][a-z]?|bwv105[01][a-z]?', stem):
            return 'Brandenburg Concertos'
        # Chorales
        if '/chorale' in r or _re.match(r'bwv0[23]\d\d|bwv04[0-3]\d', stem) or _re.match(r'chor\d+', stem):
            return 'Chorale Harmonizations'
        if '/organ' in r:
            return 'Chorale Preludes'
        if 'bwv0565' in stem:
            return 'Toccatas & Preludes'
        if _re.match(r'bwv\d+', stem):
            n = int(_re.search(r'\d+', stem).group())
            return _bwv_to_cycle(n)

    # ── lilypond XML / MXL files ───────────────────────────────────────────────
    # musedata pattern: musedata_{section}_BWV_{N}[_{mvt}]
    mm = _re.match(r'musedata_(\w+)_bwv_(\d+\w*)', stem, _re.I)
    if mm:
        section, bwv_str = mm.group(1), mm.group(2)
        try:
            n = int(_re.match(r'\d+', bwv_str).group())
        except Exception:
            return 'Other Bach'
        if section == 'cant':   return f'Cantata BWV {n}'
        if section == 'organ':  return _bwv_to_cycle(n)
        if section == 'orch':   return _bwv_to_cycle(n)
        if section == 'vocal':  return _bwv_to_cycle(n)
        if section == 'chamb':  return _bwv_to_cycle(n)
        if section == 'canon':  return 'Art of Fugue'
        return _bwv_to_cycle(n)

    # IMSLP pattern: bach-42-src_bach-42-score → BWV 42
    mb_src = _re.match(r'bach-(\d+)-', stem)
    if mb_src:
        return _bwv_to_cycle(int(mb_src.group(1)))

    # Generic downloaded names containing 'bwv-542' / 'bwv_542' / 'bwv 542'
    mg = _re.search(r'bwv[-_ ]?(\d+)', stem)
    if mg and fname.endswith('.mxl'):
        return _bwv_to_cycle(int(mg.group(1)))

    # Named non-BWV files
    if 'contrapunctus' in stem or stem.startswith('f9') or 'duetto' in stem:
        return 'Art of Fugue'
    if 'passacag' in stem or 'toccatafugue' in stem.replace(' ', '') or 'bwv0565' in stem:
        return 'Toccatas & Preludes'
    if stem.startswith('french_suite') or 'french_suite' in stem:
        return 'French Suites'
    if 'cellosuite' in stem:
        return 'Cello Suites'
    if stem.startswith('concerto_in') or 'concerto_in' in stem:
        return 'Concertos'
    if stem.startswith('brandenbur') or _re.match(r'brand\d', stem):
        return 'Brandenburg Concertos'
    if stem == 'air_tromb':
        return 'Concertos'
    if stem == 'air':
        return 'Other Bach'
    if 'sonataiv' in stem.replace('_', ''):
        return 'Violin Sonatas with Keyboard'
    if 'cantata' in stem:
        mcan = _re.match(r'cantata[_\s](\d+)', stem)
        if mcan:
            return f'Cantata BWV {int(mcan.group(1))}'
        return 'Cantatas'
    if stem in ('bistdubeimiir', 'bistdubeimiir') or 'bistdu' in stem:
        return 'Notebook for A.M. Bach'
    if stem in ('prelude_et_fugue_en_la_majeur', 'prelude_et_fugue'):
        return 'Toccatas & Preludes'
    # Organ chorales by name
    if any(s in stem for s in ('christ_lag', 'christlag', 'da_jesus', 'das_alte',
                                'durch_adams', 'ich_ruf', 'in_dich', 'in_dulci',
                                'o_haupt', 'puer_natus', 'sheep', 'vom_himmel',
                                'von_gott', 'lobt', 'nun_komm', 'womut',
                                'bach_brich', 'bach_christ', 'minuet_')):
        return 'Chorale Preludes'
    if any(s in stem for s in ('bistdu', 'bist_du')):
        return 'Notebook for A.M. Bach'
    if 'anna_magdalena' in stem or 'anna magdalena' in stem:
        return 'Notebook for A.M. Bach'

    # Notebook Anna Magdalena
    notebook_bwvs = set(range(508, 519)) | {690, 691, 515, 516, 510, 511, 512}

    # Extract BWV number
    m = _re.search(r'bwv[-_]?(\d+)', stem)
    if m:
        n = int(m.group(1))
        if n in notebook_bwvs or 508 <= n <= 518:
            return 'Notebook for A.M. Bach'
        # bwv_117.4 style → cantata movement/chorale; skip keyboard-work override
        if _re.search(r'bwv[-_]?\d+\.\d', stem):
            mb = _re.search(r'bwv[-_]?(\d+)', stem)
            if mb:
                return f'Cantata BWV {int(mb.group(1))}'
            return 'Cantatas'
        return _bwv_to_cycle(n)

    return 'Other Bach'


def _bwv_to_cycle(n: int) -> str:
    """Map BWV number to cycle name."""
    if 846 <= n <= 869:  return 'WTC, Book I'
    if 870 <= n <= 893:  return 'WTC, Book II'
    # WTC early versions (847a, 848a etc — parsed as 847,848 from regex)
    if n in (847, 848, 849, 850, 851, 852, 853, 854, 855, 856, 857, 858,
             859, 860, 861, 862, 863, 864, 865, 866, 867, 868, 869,
             875, 878, 881, 882, 884, 885, 886, 887, 889, 891, 893, 895):
        # overlap with above ranges; 895 is near WTC
        if n <= 893: return 'WTC, Book I' if n <= 869 else 'WTC, Book II'
    if 772 <= n <= 786:  return 'Inventions'
    if 787 <= n <= 801:  return 'Sinfonias'
    if 806 <= n <= 811:  return 'English Suites'
    if 812 <= n <= 817:  return 'French Suites'
    if 825 <= n <= 830:  return 'Keyboard Partitas'
    if n == 988:         return 'Goldberg Variations'
    if n == 989:         return 'Aria variata (BWV 989)'
    if n == 992:         return 'Capriccio (BWV 992)'
    if 924 <= n <= 931:  return 'Kleine Präludien (BWV 924–931)'
    if n == 831:         return 'French Overture (BWV 831)'
    if n == 1080:        return 'Art of Fugue'
    if 1001 <= n <= 1006: return 'Violin Sonatas & Partitas'
    if 1007 <= n <= 1012: return 'Cello Suites'
    if n == 1013 or 1030 <= n <= 1035: return 'Flute Sonatas'
    if 1027 <= n <= 1029: return 'Gamba Sonatas'
    if 1014 <= n <= 1019: return 'Violin Sonatas with Keyboard'
    if 1041 <= n <= 1045: return 'Concertos'
    if 1046 <= n <= 1051: return 'Brandenburg Concertos'
    if 1052 <= n <= 1065: return 'Concertos'
    # Organ
    if 525 <= n <= 530:  return 'Organ Sonatas'
    if 531 <= n <= 598:  return 'Toccatas & Preludes'
    if 599 <= n <= 644:  return 'Orgelbüchlein'
    if 645 <= n <= 650:  return 'Chorale Preludes'   # Schübler chorales
    if 651 <= n <= 668:  return 'Great Eighteen'                  # Leipzig chorale preludes (BWV 668a incl.)
    if 669 <= n <= 689:  return 'Organ Mass (Clavier-Übung III)'
    if 690 <= n <= 771:  return 'Chorale Preludes'
    # Chorales (harmonized, from cantatas)
    if 250 <= n <= 438:  return 'Chorale Harmonizations'
    # Small keyboard works
    if 772 <= n <= 805:  return 'Small Keyboard Works'   # already covered above
    if 910 <= n <= 916:  return 'Toccatas & Preludes'
    if 894 <= n <= 987:  return 'Small Keyboard Works'
    if 989 <= n <= 1000: return 'Small Keyboard Works'
    # Keyboard arrangements sharing BWV numbers with cantatas
    if n in (117, 118, 119, 120, 121, 127, 128): return 'Small Keyboard Works'
    # Orchestral suites
    if 1066 <= n <= 1071: return 'Orchestral Suites'
    # Passions & large choral works
    if n in (244, 245, 247, 248): return 'Passions & Oratorios'
    # Cantatas
    if 1 <= n <= 224:    return f'Cantata BWV {n}'
    if 225 <= n <= 249:  return 'Motets & Masses'
    return 'Other Bach'


_DANCE_SHORT = {
    'allemande': 'Allem.', 'courante': 'Cour.', 'sarabande': 'Sarab.',
    'gigue': 'Gigue', 'menuet': 'Men.', 'minuet': 'Men.',
    'gavotte': 'Gav.', 'bourree': 'Bourr.', 'loure': 'Loure',
    'polonaise': 'Pol.', 'prelude': 'Prél.', 'preludio': 'Prél.',
    'praeludium': 'Präl.', 'praeludien': 'Präl.',
    'fugue': 'Fuga', 'fuga': 'Fuga', 'aria': 'Aria',
    'andante': 'And.', 'adagio': 'Adagio', 'sicilian': 'Sic.',
    'chaconne': 'Chac.', 'passacag': 'Passac.', 'ricercar': 'Ricer.',
    'invention': 'Inv.', 'sinfonia': 'Sinf.', 'trio': 'Trio',
}


def _dance_short(s: str) -> str:
    """Return abbreviated dance/movement label found in string s, or ''."""
    for key, val in _DANCE_SHORT.items():
        if key in s:
            return val
    return ''


def _display_title(rel: str) -> str:
    """Return a clean human-readable title for a music file path."""
    import re as _re
    fname = os.path.basename(rel)
    stem  = fname.rsplit('.', 1)[0]
    s     = stem.lower()

    # ── Goldberg Variations ───────────────────────────────────────────────────
    if 'bwv_988' in s or 'bwv988' in s:
        mv = _re.search(r'_v(\d+)', s)
        if mv:  return f"Var. {int(mv.group(1))}"
        if 'aria' in s:  return 'Aria'
        return 'BWV 988'

    # ── Aria variata BWV 989 / French Overture BWV 831 (split files NN-name) ─
    m989 = _re.match(r'bwv-989-aria-variata-(\d+)-(.+)$', s)
    if m989:
        k = int(m989.group(1))
        return 'Aria' if k == 1 else f"Var. {k - 1}"
    m831 = _re.match(r'bwv-831-french-overture-(\d+)-(.+)$', s)
    if m831:
        return f"{int(m831.group(1))}. " + m831.group(2).capitalize()

    # ── Gamba sonatas / Capriccio / concerto BWV 1063 (split files NN-name) ──
    mgc = _re.match(r'bwv-(992|1027|1028|1029|1063)-[a-z]+(?:-[a-z]+)*?-(\d\d)-(.+)$', s)
    if mgc:
        return f"{mgc.group(1)}/{int(mgc.group(2))} " + mgc.group(3).replace('-', ' ').capitalize()

    # ── Art of Fugue ──────────────────────────────────────────────────────────
    mc = _re.match(r'contrapunctus([ivxlcdm]+)', s)
    if mc:  return f"Ctrp. {mc.group(1).upper()}"
    if s in ('rectus', 'inversus', 'duetto', 'ricercare', 'ricercare6'):
        return stem[0].upper() + stem[1:]

    # ── musedata_{section}_BWV_{N}[_{mvt}] ───────────────────────────────────
    mm = _re.match(r'musedata_\w+_bwv_(\d+\w?)(?:_(\d+))?$', s)
    if mm:
        bwv = mm.group(1).lstrip('0') or '0'
        mvt = mm.group(2)
        return f"BWV {bwv}/{mvt}" if mvt else f"BWV {bwv}"

    # ── IMSLP bach-N-src cantata/ensemble ────────────────────────────────────
    mb_src = _re.match(r'bach-(\d+)-', s)
    if mb_src:  return f"BWV {mb_src.group(1)}"

    # ── Brandenburg Concertos ─────────────────────────────────────────────────
    mb1 = _re.match(r'brandenbur(?:g)?(\d)[_-](\d+)', s)
    if mb1:
        return f"Brandenb. {mb1.group(1)}/{mb1.group(2)}"
    mb2 = _re.match(r'brand(\d)[_-](\d+)', s)
    if mb2:
        return f"Brandenb. {mb2.group(1)}/{mb2.group(2)}"

    # ── Cantata_16_no_5 pattern ───────────────────────────────────────────────
    mcan = _re.match(r'cantata[_\s](\d+)[_\s]no[_\s](\d+)', s)
    if mcan:  return f"Cant. {mcan.group(1)}/No.{mcan.group(2)}"

    # ── Anna Magdalena ────────────────────────────────────────────────────────
    mam = _re.match(r'anna_magdalena_(\w+)', s)
    if mam:  return f"A.M. {mam.group(1).lstrip('0') or '0'}"

    # ── Inventions ────────────────────────────────────────────────────────────
    mi = _re.match(r'bach_invention_?0*(\d+)', s)
    if mi:  return f"Inv. {mi.group(1)}"

    # ── French / English Suite ────────────────────────────────────────────────
    mf = _re.search(r'french_suite[_\s](\d)', s)
    if mf:
        dance = _dance_short(s)
        return f"Fr. Suite {mf.group(1)}" + (f" {dance}" if dance else '')
    me = _re.search(r'english_suite[_\s](\d)', s)
    if me:
        dance = _dance_short(s)
        return f"En. Suite {me.group(1)}" + (f" {dance}" if dance else '')

    # ── Cello suite by name ───────────────────────────────────────────────────
    mcs = _re.match(r'cellosuite(\d+)_cellosuite\d+_(\d+)', s)
    if mcs:  return f"Suite {mcs.group(1)}/{mcs.group(2)}"
    mcs2 = _re.match(r'cellosuite(\d+)_cellosuite\d+', s)
    if mcs2:  return f"Suite {mcs2.group(1)}"

    # ── Numbered partita (partita_1_1_violin) ─────────────────────────────────
    mps = _re.match(r'partita_(\d+)_(\d+)', s)
    if mps:  return f"Part. {mps.group(1)}/{mps.group(2)}"

    # ── Concerto in d/e ───────────────────────────────────────────────────────
    mco = _re.match(r'concerto_in_([a-z])_(minor|major)', s)
    if mco:
        key  = mco.group(1).upper()
        mode = 'moll' if mco.group(2) == 'minor' else 'dur'
        mov  = _re.search(r'_(\d+)$', s)
        return f"Conc. {key}-{mode}" + (f"/{mov.group(1)}" if mov else '')

    # ── mv4_Partita_bwv828, mv14_canons_bwv_1087 ─────────────────────────────
    if 'canons_bwv' in s or ('canon' in s and 'bwv' in s):
        mbwv_c = _re.search(r'bwv[-_]?(\d+)', s)
        bwv_c  = mbwv_c.group(1) if mbwv_c else '1087'
        if s.endswith(f'_bwv_{bwv_c}') or s.endswith(f'_bwv{bwv_c}') or s.endswith(f'-{bwv_c}'):
            return f"Canons BWV {bwv_c}"
        mov_end = _re.search(r'_(\d+)$', s)
        return f"Canon {bwv_c}/{mov_end.group(1)}" if mov_end else f"Canons BWV {bwv_c}"

    mmv = _re.match(r'mv\d+_[^_]+_bwv[-_]?(\d+[a-z]?)(?:_(\d+))?', s)
    if mmv:
        mov = f"/{int(mmv.group(2))}" if mmv.group(2) else ''
        return f"BWV {mmv.group(1)}{mov}"

    # ── SonataIV ──────────────────────────────────────────────────────────────
    msi = _re.match(r'sonata(iv|iii|ii|i|v)_sonata\1(?:_(\d+))?', s)
    if msi:
        mov = f"/{msi.group(2)}" if msi.group(2) else ''
        return f"Sonata {msi.group(1).upper()}{mov}"

    # ── Bach_ chorale names ───────────────────────────────────────────────────
    if stem.startswith('Bach_'):
        name = stem[5:]
        name = _re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', name)
        return name

    # ── BWV number extraction ─────────────────────────────────────────────────
    mbwv = _re.search(r'bwv[-_]?0*(\d+[a-z]?)', s)
    if mbwv:
        raw_n  = mbwv.group(1)
        suffix = s[mbwv.end():]
        # Remove repeated bwv reference (e.g. BWV_827_BWV_827_1 → just _1)
        suffix = _re.sub(r'_?bwv[-_]?\d+[a-z]?', '', suffix)
        # First movement number in suffix
        mov_m = _re.search(r'[-_]0*(\d+)', suffix)
        mov   = f"/{int(mov_m.group(1))}" if mov_m else ''
        # Dance/part descriptor from full string
        dance = _dance_short(s)
        return f"BWV {raw_n}{mov}" + (f" {dance}" if dance else '')

    # ── Fallback: clean up filename ───────────────────────────────────────────
    title = stem.replace('_', ' ').replace('-', ' ')
    return title[0].upper() + title[1:] if title else stem


_HANDEL_WORK_MAP = {
    'semele':    'Semele',
    'rada':      'Radamisto',
    'ariodan':   'Ariodante',
    'atalan':    'Atalanta',
    'poro':      'Poro',
    'mes':       'Messiah',
    'clori':     'Clori',
    'jmac':      'Jmac',
    'ott':       'Ott',
}


def _handel_cycle(stem: str) -> str | None:
    import re as _re
    stem = _re.sub(r'_\d+$', '', stem)      # strip trailing movement number
    if not stem.startswith('handel_'):
        return None
    parts = stem[7:].split('_')              # after 'handel_'
    for part in parts:
        if part in ('op06', 'op6') or _re.match(r'op6n\d+$', part, _re.I):
            return 'Concerti Grossi Op. 6'
        if part == 'op02': return 'Op. 2 Sonatas'
        if part == 'op03': return 'Op. 3 Concerti'
        if part == 'op05': return 'Op. 5 Sonatas'
    for part in reversed(parts):
        if part in _HANDEL_WORK_MAP:
            return _HANDEL_WORK_MAP[part]
        base = _re.sub(r'(\d+|-new)$', '', part)
        if base in _HANDEL_WORK_MAP:
            return _HANDEL_WORK_MAP[base]
    if any(_re.match(r'hwv\d+', p, _re.I) for p in parts):
        return 'Concertos'
    return None


_TELEMANN_ORATORIO_MAP = {
    'orpheus': 'Orpheus',
    'seren':   'Serenade',
}


def _telemann_cycle(stem: str) -> str | None:
    import re as _re
    stem = _re.sub(r'_\d+$', '', stem)      # strip trailing movement number
    if not stem.startswith('telemann_'):
        return None
    parts = stem[9:].split('_')              # after 'telemann_'
    if not parts:
        return None
    t = parts[0]
    if t == 'oratorio':
        name = parts[1] if len(parts) > 1 else ''
        return _TELEMANN_ORATORIO_MAP.get(name, name.capitalize())
    if t == 'chamb' and len(parts) > 1:
        sub = parts[1]
        if sub.startswith('ris-t'):
            return 'RISM T' + sub[5:]        # 'ris-t394' → 'RISM T394'
        if sub == 'vln':
            return 'Violin Sonatas'
    return None


_VIVALDI_OP_NAMES = {
    'op1':      'Op. 1',
    'op2':      'Op. 2',
    'op3':      'Op. 3 (L\'estro armonico)',
    'op4':      'Op. 4 (La stravaganza)',
    'op5':      'Op. 5',
    'op7':      'Op. 7',
    'op8':      'Op. 8 (Il cimento)',
    'op09':     'Op. 9 (La cetra)',
    'op9':      'Op. 9 (La cetra)',
    'op10':     'Op. 10',
    'op10.old': 'Op. 10 (old ed.)',
    'op11':     'Op. 11',
    'op12':     'Op. 12',
}


def _vivaldi_cycle(stem: str) -> str | None:
    import re as _re
    stem = _re.sub(r'_\d+$', '', stem)
    if not stem.startswith('vivaldi_'):
        return None
    parts = stem[8:].split('_')   # after 'vivaldi_'
    # parts[0] = edition (dawson/dover/lecene/micro/roger/op5/autogr)
    # parts[1] = opus or sub-collection
    if not parts:
        return None
    edition = parts[0]
    if edition == 'autogr':
        return 'Autograph MS'
    if len(parts) > 1:
        op = parts[1].lower()
        if op in _VIVALDI_OP_NAMES:
            return _VIVALDI_OP_NAMES[op]
        if op == 'misc':
            return 'Misc.'
    # depth-2: vivaldi_op5_rvXXX → parts[0] = 'op5'
    op = edition.lower()
    if op in _VIVALDI_OP_NAMES:
        return _VIVALDI_OP_NAMES[op]
    return None


_MOZART_GENRE = {
    'conc':   'Concertos',
    'divert': 'Divertimenti',
    'duos':   'Duos',
    'qrtets': 'String Quartets',
    'sym':    'Symphonies',
    'trios':  'Trios',
    'opera':  'Operas',
    'piano':  'Piano',
}

_BEETHOVEN_GENRE = {
    'conc':  'Concertos',
    'orch':  'Symphonies',
    'qrtet': 'String Quartets',
    'qrtets':'String Quartets',
}


def _mozart_cycle(stem: str) -> str | None:
    import re as _re
    stem = _re.sub(r'_\d+$', '', stem)
    if not stem.startswith('mozart_'): return None
    parts = stem[7:].split('_')
    genre = parts[1].lower() if len(parts) > 1 else ''
    return _MOZART_GENRE.get(genre)


def _beethoven_cycle(stem: str) -> str | None:
    import re as _re
    stem = _re.sub(r'_\d+$', '', stem)
    if not stem.startswith('beethoven_'): return None
    parts = stem[10:].split('_')
    genre = parts[1].lower() if len(parts) > 1 else ''
    return _BEETHOVEN_GENRE.get(genre)


def _cycle_from_rel(rel: str, composer: str) -> str | None:
    if composer == 'Examples':
        _p = rel.replace('\\', '/').split('/')
        return _p[1] if len(_p) > 2 else 'Examples'
    if composer == 'Bach':
        return _bach_cycle(rel)
    parts = rel.replace('\\', '/').split('/')
    fname = parts[-1]
    stem  = fname.rsplit('.', 1)[0].lower()
    # music21 corpus files: use path segments for cycle detection
    if parts[0] == 'music21':
        if composer == 'Beethoven':
            return 'String Quartets'   # all bundled Beethoven are string quartets
        if composer == 'Mozart':
            # k545 is the piano sonata; everything else in the bundle is quartets
            if any('k545' in p.lower() for p in parts):
                return 'Piano'
            return 'String Quartets'
    if composer == 'Handel':
        return _handel_cycle(stem)
    if composer == 'Telemann':
        return _telemann_cycle(stem)
    if composer == 'Vivaldi':
        return _vivaldi_cycle(stem)
    if composer == 'Mozart':
        return _mozart_cycle(stem)
    if composer == 'Beethoven':
        return _beethoven_cycle(stem)
    return None


def _composer_from_rel(rel: str) -> str:
    parts = rel.replace('\\', '/').split('/')
    if parts[0] == 'Examples':
        return 'Examples'
    if parts[0] == 'music21' and len(parts) > 1:
        return _COMPOSER_MAP.get(parts[1].lower(), parts[1].capitalize())
    # kern/ files — check for non-Bach composers by path segment
    for part in parts:
        if part.lower() in _KERN_COMPOSER:
            return _KERN_COMPOSER[part.lower()]
    # lilypond/ XML files — check filename prefix (e.g. telemann_chamb_...xml)
    fname = parts[-1].lower()
    for key, name in _KERN_COMPOSER.items():
        if fname.startswith(key + '_'):
            return name
    return 'Bach'


def _palestrina_sort_key(rel):
    """Sort key for Palestrina files: (mass_number, filename) so mass 0 groups together."""
    import re
    fname = rel.split('/')[-1]
    stem  = fname.rsplit('.', 1)[0]
    nums  = re.findall(r'\d+', stem)
    mass  = int(nums[-1]) if nums else 9999
    return (mass, fname.lower())


def find_generated_files():
    """Return [(rel, full), ...] for .krn files in the generated/ folder."""
    gen_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'generated')
    if not os.path.isdir(gen_dir):
        return []
    files = []
    for fname in sorted(os.listdir(gen_dir)):
        if fname.endswith('.krn'):
            full = os.path.join(gen_dir, fname)
            files.append((f'generated/{fname}', full))
    return files


def find_lilypond_files():
    """Return [(rel, full), ...] for MusicXML files in lilypond/musicxml/.

    Deduplicates: if a plain bwv_N.xml exists for a given BWV number, any
    other longer filename covering the same BWV without a distinct movement
    number is skipped (e.g. engraving_files_bwv-568.xml is dropped when
    bwv_568.xml is present).
    """
    import re as _re
    xml_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'lilypond', 'musicxml')
    if not os.path.isdir(xml_dir):
        return []
    _EXCLUDED = {
        'bwv1013.xml', 'bwv1017.xml', 'BWV_827_BWV_827.xml',
        # combined files superseded by their _N.xml splits:
        'bwv895_bwv895.xml',
        'bach_bwv543.xml',    # Prelude+Fugue combined; bach_bwv543_1.xml + _2.xml are the splits
        'BWV541-lilypond.xml',  # Praeludium only; BWV541-lilypond_1.xml + _2.xml are the splits
        'Prelude_et_fugue_en_la_majeur.xml',
        'anna_magdalena_114_115_116.xml',
        'bwv769_a4.xml',
        'bwv769_let.xml',
        'bwv544.xml',
        'SonataIV_SonataIV.xml',
        'mv14_canons_bwv_1087_14_canons_bwv_1087.xml',
        'mv14_canons_bwv_1087_14_canons_bwv_1087_alto.xml',
        'mv14_canons_bwv_1087_14_canons_bwv_1087_quartet.xml',
        # junk / failed conversions:
        'bwv542.xml',    # LY uses 2.20-era syntax that fails with 2.24.4; 1-measure output
        'BWV533.xml',    # Prelude only (31 measures); musedata_organ_BWV_533_1/2 cover both movements
    }
    _EXCL_BWV = {1024, 806, 807, 808, 809}   # BWV numbers excluded entirely (covered by tobis engl-suites)

    all_fnames = sorted(f for f in os.listdir(xml_dir)
                        if f.endswith('.xml') and f not in _EXCLUDED)

    # Build set of BWV numbers covered by "plain" files (stem == bwv_N or bwvN)
    plain_bwv: set = set()
    for fname in all_fnames:
        stem = fname.rsplit('.', 1)[0]
        if _re.match(r'^bwv[-_]?\d+[a-z]?$', stem, _re.I):
            m = _re.search(r'(\d+[a-z]?)', stem, _re.I)
            if m:
                plain_bwv.add(m.group(1).lower())

    # ── Instrument-part exclusion ─────────────────────────────────────────────
    # Explicit single-file exclusions (bare file superseded by score splits)
    _PART_FILES = {'concerto_in_d_minor.xml', 'concerto_in_e_major.xml', 'air_tromb.xml',
                   'concerto_in_d_minor_score.xml', 'concerto_in_e_major_score.xml'}

    # Group rules: file starts with prefix → keep only stems matching allowed_re
    _SCORE_GROUPS = {
        'Brandenburg1_1_':                      r'score(_\d+)?$',
        'Brandenburg1_2_':                      r'score(_\d+)?$',
        'brand5_3_':                            r'score(_\d+)?$',
        'bach_air_bach_air_':                   r'score(_\d+)?$',
        'Cantata_16_no_5_':                     r'score(_\d+)?$',
        'concerto_in_d_minor_':                 r'score(_\d+)?$',
        'concerto_in_e_major_':                 r'score(_\d+)?$',
        'BWV1056R_Schreck_BWV1056R_Schreck_':  r'conductor(_\d+)?$',
        'Passacaglia_':                         r'passacag(_\d+)?$',
    }

    files = []
    for fname in all_fnames:
        stem = fname.rsplit('.', 1)[0]
        # Skip if a plain bwv_N.xml already covers the same BWV with no
        # additional movement suffix (digits after the BWV number)
        if not _re.match(r'^bwv[-_]?\d+[a-z]?$', stem, _re.I):
            m = _re.search(r'bwv[-_]?(\d+[a-z]?)', stem, _re.I)
            if m and m.group(1).lower() in plain_bwv:
                rest = stem[m.end():]
                if not _re.search(r'\d', rest):  # no movement digits → duplicate
                    continue

        # Skip explicit part files
        if fname in _PART_FILES:
            continue

        # Skip excluded BWV numbers entirely
        m_bwv = _re.search(r'bwv[-_]?(\d+)', stem, _re.I)
        if m_bwv and int(m_bwv.group(1)) in _EXCL_BWV:
            continue

        # Skip standard WTC pieces (BWV 846-893, no letter suffix) — covered by .krn collection
        m_wtc = _re.search(r'bwv[-_]?(\d+)([a-z]?)', stem, _re.I)
        if m_wtc and not m_wtc.group(2) and 846 <= int(m_wtc.group(1)) <= 893:
            continue

        # Skip instrument parts when a full score exists for the same group
        skip = False
        for prefix, allowed_re in _SCORE_GROUPS.items():
            if stem.startswith(prefix):
                suffix = stem[len(prefix):]
                if not _re.match(allowed_re, suffix, _re.I):
                    skip = True
                break
        if skip:
            continue

        full = os.path.join(xml_dir, fname)
        # Skip exact copies of files that find_tobis_files() already lists
        # (same file name under tobis-notenarchiv.de/{split/*,cantatas,toccatas}, same content
        # apart from the XML declaration line). Differing versions are kept.
        _tp = _tobis_same_name_files().get(fname)
        if _tp and _same_body(full, _tp):
            continue
        files.append((f'lilypond/{fname}', full))
    return files


_TOBIS_NAME_MAP = None


def _tobis_same_name_files():
    """{file name: full path} for XML files under tobis-notenarchiv.de/{split/*,cantatas,toccatas}."""
    global _TOBIS_NAME_MAP
    if _TOBIS_NAME_MAP is None:
        root = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'tobis-notenarchiv.de')
        m = {}
        dirs = [os.path.join(root, 'cantatas'), os.path.join(root, 'toccatas')]
        split = os.path.join(root, 'split')
        if os.path.isdir(split):
            dirs += [os.path.join(split, d) for d in sorted(os.listdir(split))]
        for d in dirs:
            if os.path.isdir(d):
                for f in os.listdir(d):
                    if f.lower().endswith('.xml'):
                        m.setdefault(f, os.path.join(d, f))
        _TOBIS_NAME_MAP = m
    return _TOBIS_NAME_MAP


def _same_body(p1, p2):
    """True if two XML files are identical after the first (declaration) line."""
    try:
        if abs(os.path.getsize(p1) - os.path.getsize(p2)) > 64:
            return False
        with open(p1, 'rb') as f1, open(p2, 'rb') as f2:
            return f1.read().split(b'\n', 1)[-1] == f2.read().split(b'\n', 1)[-1]
    except OSError:
        return False


# Hand-specified movement boundaries for files without usable markers
_TOBIS_MANUAL_SPLITS = {
    'BWV_0913.musicxml': [
        ('Toccata', '1', '32'),
        ('Fuga I', '33', '120'),
        ('Adagio', '121', '146'),
        ('Fuga II', '147', '297'),
    ],
    'BWV_0910.xml': [
        ('Toccata', '0', '17'),
        ('Allegro', '18', '47'),
        ('Presto e staccato', '48', '134'),
        ('Un poco allegretto', '135', '200'),
    ],
    # 911: boundaries from fermatas / Adagio markers (OCR text is noisy) -- tentative
    'BWV_0911.xml': [
        ('Toccata', '1', '29'),
        ('Fuga', '30', '83'),
        ('Adagio', '84', '175'),
    ],
    'BWV_0912.xml': [
        ('Presto', '1', '10'),
        ('Allegro', '11A', '68'),
        ('Adagio', '69', '116'),
        ('Con discrezione', '117', '132'),
        ('Fuga', '133', '284'),
    ],
    'BWV_0912a.xml': [
        ('Presto', '1', '10'),
        ('Allegro', '11', '68'),
        ('Adagio', '69', '116'),
        ('Con discrezione', '117', '132'),
        ('Fuga', '133', '284'),
    ],
    'BWV_0914.xml': [
        ('Toccata', '1', '14'),
        ('Un poco allegro', '15', '42'),
        ('Adagio', '43', '71'),
        ('Fuga', '72', '143'),
    ],
    'BWV_0915.xml': [
        ('Toccata', '1', '18'),
        ('Allegro', '19', '69'),
        ('Adagio', '70', '81'),
        ('Fuga', '82', '198'),
    ],
    'BWV_0916.xml': [
        ('Toccata', '1', '56'),
        ('Adagio', '57', '80'),
        ('Allegro e presto', '81', '178'),
    ],
}


def _tobis_movements(path):
    """Return [(title, start_mnum, end_mnum), ...] for a tobis MusicXML file.
    Returns [] if no movement markers found (treat as single piece)."""
    _man = _TOBIS_MANUAL_SPLITS.get(os.path.basename(path))
    if _man:
        return list(_man)
    import xml.etree.ElementTree as ET
    import re as _re
    try:
        tree = ET.parse(path)
    except ET.ParseError:
        return []
    root = tree.getroot()
    first_part = root.find('part')
    if first_part is None:
        return []
    all_mnums = [m.get('number', '') for m in first_part.findall('measure')]
    if not all_mnums:
        return []
    mnum_to_idx = {mn: i for i, mn in enumerate(all_mnums)}

    # Collect movement markers across all parts; key = (mnum, seq) to avoid dups
    # seq for numbered titles (e.g. "3. Courante" → seq=3); for unnumbered bold
    # dance names (e.g. "Menuett II.") seq is assigned as 0 (sorted by mnum pos)
    _DANCE_RE = _re.compile(
        r'^(Pral?ude?(?:ium)?|Allemande?|Courante?|Corrente|Sarabande?|'
        r'Menuett?|Minuett?|Gigue|Giga|Bourr[e\xe9]e?|Gavotte?|'
        r'Passepied|Loure|Rondeau|Aria|Polonaise|Echo|Capriccio|'
        r'Fantasia|Toccata|Ouvert)\b', _re.I)
    seen: dict = {}  # (mnum, seq) → title
    for part in root.findall('part'):
        for msr in part.findall('measure'):
            mnum = msr.get('number', '')
            for words_el in msr.findall('.//direction-type/words'):
                text = (words_el.text or '').strip()
                m = _re.match(r'^(\d+)\.\s+(\S)', text)
                if m:
                    seq = int(m.group(1))
                elif (words_el.get('font-weight') == 'bold'
                      and _DANCE_RE.match(text)):
                    seq = 0  # unnumbered dance title (e.g. "Menuett II.")
                else:
                    continue
                key = (mnum, seq)
                if key not in seen:
                    title = _re.sub(r'\s+', ' ', text.rstrip('. '))
                    seen[key] = title

    if len(seen) <= 1:
        return []

    # Sort by measure position, then seq
    entries = sorted(seen.items(), key=lambda x: (mnum_to_idx.get(x[0][0], 0), x[0][1]))

    result = []
    for i, ((mnum, seq), title) in enumerate(entries):
        if i + 1 < len(entries):
            next_mnum = entries[i + 1][0][0]
            next_idx = mnum_to_idx.get(next_mnum, len(all_mnums))
            end_mnum = all_mnums[next_idx - 1] if next_idx > 0 else mnum
        else:
            end_mnum = all_mnums[-1]
        result.append((title, mnum, end_mnum))
    return result


def _infer_time_sig_from_content(measures, divs, fname=''):
    """Infer time signature from measure note content.
    Returns ET.Element for <time> or None if unable to infer.
    Uses note type distribution and dance-form name hint to resolve ambiguous cases
    (3/2 vs 12/8 for 6-quarter-per-bar measures; both are musically distinct)."""
    import xml.etree.ElementTree as ET
    from collections import Counter

    dur_list = []
    note_types = Counter()
    for m in measures:
        per_voice: dict = {}
        for child in m:
            if child.tag != 'note':
                continue
            dur_el = child.find('duration')
            voice_el = child.find('voice')
            chord_el = child.find('chord')
            if dur_el is None or chord_el is not None:
                continue
            v = voice_el.text if voice_el is not None else '1'
            per_voice[v] = per_voice.get(v, 0) + int(dur_el.text)
        if per_voice:
            dur_list.append(Counter(per_voice.values()).most_common(1)[0][0])
        for n in m.iter('note'):
            typ = n.find('type')
            chord = n.find('chord')
            if typ is not None and chord is None:
                note_types[typ.text] += 1

    if not dur_list:
        return None
    mode_dur = Counter(dur_list).most_common(1)[0][0]
    qn = round(mode_dur / divs, 6)

    total_notes = sum(note_types.values()) or 1
    half_frac = note_types.get('half', 0) / total_notes
    fname_lower = fname.lower()
    is_gigue = 'gigue' in fname_lower
    is_courante = 'courante' in fname_lower or 'corrente' in fname_lower

    if abs(qn - 1.5) < 0.01:
        beats, bt = 3, 8
    elif abs(qn - 2.0) < 0.01:
        beats, bt = 2, 4
    elif abs(qn - 3.0) < 0.01:
        beats, bt = 3, 4
    elif abs(qn - 4.0) < 0.01:
        beats, bt = 4, 4
    elif abs(qn - 4.5) < 0.01:
        beats, bt = 9, 8
    elif abs(qn - 6.0) < 0.01:
        # Courantes are always 3/2; Gigues in compound meter → 12/8;
        # other movements (Sarabande, Double) → 3/2 if half notes substantial
        if is_courante or (not is_gigue and half_frac > 0.08):
            beats, bt = 3, 2
        else:
            beats, bt = 12, 8
    else:
        return None

    t = ET.Element('time')
    b_el = ET.SubElement(t, 'beats')
    b_el.text = str(beats)
    bt_el = ET.SubElement(t, 'beat-type')
    bt_el.text = str(bt)
    return t


def _extract_movement(xml_str: str, start_mnum: str, end_mnum: str,
                      fname: str = '') -> str:
    """Extract measures [start_mnum..end_mnum] from score-partwise XML.
    Carries forward last-seen key/time/clef/divisions into the first extracted
    measure so verovio has all attributes it needs.
    Time signature is inferred from note content (not blindly inherited) to
    correct for source files that never emit time-sig changes between movements."""
    import xml.etree.ElementTree as ET
    import copy
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError:
        return xml_str

    first_part = root.find('part')
    if first_part is None:
        return xml_str
    all_mnums = [m.get('number', '') for m in first_part.findall('measure')]
    try:
        start_idx = all_mnums.index(start_mnum)
    except ValueError:
        return xml_str
    try:
        end_idx = all_mnums.index(end_mnum)
    except ValueError:
        end_idx = len(all_mnums) - 1

    keep_set = set(all_mnums[start_idx: end_idx + 1])

    for part in root.findall('part'):
        measures = part.findall('measure')
        # Accumulate attribute elements seen before start_mnum
        acc_divs = acc_key = acc_time = acc_staves = None
        acc_clefs: dict = {}
        for msr in measures:
            if msr.get('number', '') == start_mnum:
                break
            for attrs in msr.findall('attributes'):
                for child in attrs:
                    if child.tag == 'divisions':
                        acc_divs = copy.deepcopy(child)
                    elif child.tag == 'key':
                        acc_key = copy.deepcopy(child)
                    elif child.tag == 'time':
                        acc_time = copy.deepcopy(child)
                    elif child.tag == 'staves':
                        acc_staves = copy.deepcopy(child)
                    elif child.tag == 'clef':
                        acc_clefs[child.get('number', '1')] = copy.deepcopy(child)

        # Drop out-of-range measures
        for msr in list(measures):
            if msr.get('number', '') not in keep_set:
                part.remove(msr)

        if start_idx == 0:
            continue  # first movement — attributes already in place

        first_msr = part.find('measure')
        if first_msr is None:
            continue

        # Ensure <attributes> exists as first child
        existing = first_msr.find('attributes')
        if existing is None:
            existing = ET.Element('attributes')
            first_msr.insert(0, existing)

        # Build set of tags already present
        have: set = set()
        for child in existing:
            if child.tag == 'clef':
                have.add(f'clef_{child.get("number","1")}')
            else:
                have.add(child.tag)

        # Insert missing elements in MusicXML canonical order.
        # For time: infer from note content to catch wrong time sigs in source
        # (e.g. CapToMusic exports that write 4/4 for every movement header).
        # Only override when the inferred bar duration differs from declared —
        # same-duration equivalents (6/8↔3/4, 12/8↔3/2, 2/2↔4/4) are kept
        # as-is since the source's grouping choice is likely intentional.
        if acc_divs is not None:
            divs_val = int(acc_divs.text)
            kept = part.findall('measure')
            inferred_time = _infer_time_sig_from_content(kept, divs_val, fname)
            if inferred_time is not None:
                ib  = int(inferred_time.findtext('beats', '0'))
                ibt = int(inferred_time.findtext('beat-type', '1'))
                inferred_bar_q = ib * 4.0 / ibt
                existing_time = existing.find('time')
                if existing_time is not None:
                    eb  = int(existing_time.findtext('beats', '0'))
                    ebt = int(existing_time.findtext('beat-type', '1'))
                    declared_bar_q = eb * 4.0 / ebt
                    if abs(declared_bar_q - inferred_bar_q) > 0.01:
                        # Bar durations differ → source sig is wrong, replace
                        existing.remove(existing_time)
                        have.discard('time')
                        acc_time = inferred_time
                    # else: same bar duration (e.g. 6/8 vs 3/4) → keep source sig
                else:
                    acc_time = inferred_time

        insert_pos = 0
        for tag, elem in [('divisions', acc_divs), ('key', acc_key),
                           ('time', acc_time), ('staves', acc_staves)]:
            if tag not in have and elem is not None:
                existing.insert(insert_pos, elem)
                insert_pos += 1
        for n, elem in sorted(acc_clefs.items()):
            if f'clef_{n}' not in have:
                existing.append(elem)

    # Renumber measures from 1 in all parts
    first_part = root.find('part')
    if first_part is not None:
        orig_nums = [m.get('number', '') for m in first_part.findall('measure')]
        num_map = {orig: str(i + 1) for i, orig in enumerate(orig_nums)}
        for part in root.findall('part'):
            for i, msr in enumerate(part.findall('measure')):
                orig = msr.get('number', '')
                msr.set('number', num_map.get(orig, str(i + 1)))

    return ET.tostring(root, encoding='unicode')


def find_tobis_files():
    """Return [(rel, full), ...] for pre-split XML files under tobis-notenarchiv.de/split/
    and direct per-movement XML files under tobis-notenarchiv.de/cantatas/."""
    import re as _re
    tobis_root = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'tobis-notenarchiv.de')
    _TOBIS_EXCL_BWV = {'BWV_1024'}

    def _mvt_key(fn):
        m = _re.match(r'(BWV_\d+[a-z]?)_(\d+)', fn, _re.I)
        return (m.group(1).upper() if m else fn, int(m.group(2)) if m else 0)

    def _collect(subpath, label):
        out = []
        for fname in sorted(os.listdir(subpath), key=_mvt_key):
            if not fname.lower().endswith(('.xml', '.musicxml')):
                continue
            bm = _re.match(r'(BWV_\d+[a-z]?)', fname, _re.I)
            if bm and bm.group(1).upper() in _TOBIS_EXCL_BWV:
                continue
            out.append((f'tobis/{label}/{fname}', os.path.join(subpath, fname)))
        return out

    files = []
    split_base = os.path.join(tobis_root, 'split')
    if os.path.isdir(split_base):
        for subdir in sorted(os.listdir(split_base)):
            subpath = os.path.join(split_base, subdir)
            if os.path.isdir(subpath):
                files.extend(_collect(subpath, subdir))

    cantatas_dir = os.path.join(tobis_root, 'cantatas')
    if os.path.isdir(cantatas_dir):
        files.extend(_collect(cantatas_dir, 'cantatas'))

    toccatas_dir = os.path.join(tobis_root, 'toccatas')
    if os.path.isdir(toccatas_dir):
        # files listed in _TOBIS_MANUAL_SPLITS are shipped pre-split (split/toccatas/)
        _split_names = {k.rsplit('.', 1)[0] for k in _TOBIS_MANUAL_SPLITS}
        files.extend(x for x in _collect(toccatas_dir, 'toccatas')
                     if os.path.basename(x[0]).rsplit('.', 1)[0] not in _split_names)

    return files


def _regen_tobis_splits(subdir='engl-suites', only=None):
    """Regenerate pre-split XML files for one tobis source subdirectory.
    Reads from tobis-notenarchiv.de/<subdir>/*.xml, writes to
    tobis-notenarchiv.de/split/<subdir>/.
    Safe to re-run; overwrites existing split files."""
    import re as _re
    import unicodedata as _ud

    def _ascii(s):
        """Transliterate accented characters to ASCII (é→e, etc.)."""
        return ''.join(
            c for c in _ud.normalize('NFKD', s)
            if _ud.category(c) != 'Mn' and ord(c) < 128
        )

    base = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'tobis-notenarchiv.de')
    src_dir = os.path.join(base, subdir)
    out_dir = os.path.join(base, 'split', subdir)
    os.makedirs(out_dir, exist_ok=True)

    for src_fname in sorted(os.listdir(src_dir)):
        if not src_fname.lower().endswith(('.xml', '.musicxml')):
            continue
        if only and src_fname not in only:
            continue
        src_path = os.path.join(src_dir, src_fname)
        with open(src_path, encoding='utf-8') as f:
            xml_str = f.read()

        movements = _tobis_movements(src_path)
        if not movements:
            print(f'  {src_fname}: no movement markers, skipping')
            continue

        # BWV number for output filename prefix
        bwv_m = _re.match(r'(BWV_\d+[a-z]?)\.(xml|musicxml)', src_fname, _re.I)
        bwv_prefix = bwv_m.group(1) if bwv_m else src_fname.rsplit('.', 1)[0]

        for i, (title, start_mnum, end_mnum) in enumerate(movements, 1):
            # Strip leading "N. " sequence number from title (e.g. "6. Gavotte I" → "Gavotte I")
            clean = _re.sub(r'^\d+\.\s*', '', title).strip()
            clean = _ascii(clean)                          # é→e, ö→o, etc.
            safe_title = _re.sub(r'[^\w\s-]', '', clean).strip()
            safe_title = _re.sub(r'\s+', '_', safe_title)
            out_fname = f'{bwv_prefix}_{i}_{safe_title}.xml'
            out_path = os.path.join(out_dir, out_fname)
            extracted = _extract_movement(xml_str, start_mnum, end_mnum,
                                          fname=out_fname)
            with open(out_path, 'w', encoding='utf-8') as f:
                f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
                f.write(extracted)
            print(f'  {out_fname}')

    print(f'Done: {subdir}')


def find_musedata_mxl_files():
    """Return [(rel, full), ...] for .mxl/.xml files in musicxml/musedata/."""
    d = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'musicxml', 'musedata')
    if not os.path.isdir(d):
        return []
    return [(f'musicxml/musedata/{f}', os.path.join(d, f))
            for f in sorted(os.listdir(d)) if f.lower().endswith(('.mxl', '.xml'))]


EXAMPLES_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'Examples')
_examples_info_cache = {'mtime': None, 'data': {}}


def find_examples_files():
    """[(rel, full), ...] for Examples/<group>/<file> (.xml/.mxl/.krn), sorted by group and file name.
    The folder holds short excerpts that illustrate the counting/search rules (see Examples/examples.json)."""
    if not os.path.isdir(EXAMPLES_DIR):
        return []
    out = []
    for group in sorted(os.listdir(EXAMPLES_DIR)):
        gdir = os.path.join(EXAMPLES_DIR, group)
        if not os.path.isdir(gdir):
            continue
        for f in sorted(os.listdir(gdir)):
            if f.lower().endswith(('.xml', '.musicxml', '.mxl', '.krn')):
                out.append((f'Examples/{group}/{f}', os.path.join(gdir, f)))
    return out


def _example_info(path: str):
    """Entry of Examples/examples.json for an example file (title, rule, query, expect, ...), else None."""
    try:
        norm = os.path.normcase(os.path.abspath(path))
        if not norm.startswith(os.path.normcase(os.path.abspath(EXAMPLES_DIR)) + os.sep):
            return None
        jp = os.path.join(EXAMPLES_DIR, 'examples.json')
        mt = os.path.getmtime(jp)
        if _examples_info_cache['mtime'] != mt:
            with open(jp, encoding='utf-8') as f:
                _examples_info_cache['data'] = {e['file']: e for e in json.load(f)}
            _examples_info_cache['mtime'] = mt
        return _examples_info_cache['data'].get(os.path.basename(path))
    except Exception:
        return None


def find_imslp_files():
    """Return [(rel, full), ...] for .mxl files in musicxml/imslp_bach/, using manifest.json."""
    imslp_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'musicxml', 'imslp_bach')
    if not os.path.isdir(imslp_dir):
        return []
    manifest_path = os.path.join(imslp_dir, 'manifest.json')
    try:
        import json as _json
        with open(manifest_path, encoding='utf-8') as f:
            manifest = _json.load(f)
        page_xml = manifest.get('page_xml_files', {})
    except Exception:
        page_xml = {}

    # Build file→title map (first title that lists this file)
    file_title: dict = {}
    for title, files in page_xml.items():
        for fname in files:
            if fname not in file_title:
                file_title[fname] = title

    result = []
    all_files = manifest.get('all_files', []) if 'manifest_path' in dir() else []
    try:
        all_files = manifest.get('all_files', sorted(
            f for f in os.listdir(imslp_dir) if f.endswith('.mxl')))
    except Exception:
        all_files = sorted(f for f in os.listdir(imslp_dir) if f.endswith('.mxl'))

    for fname in all_files:
        full = os.path.join(imslp_dir, fname)
        if not os.path.isfile(full):
            continue
        title = file_title.get(fname, fname)
        # If multiple files share same title, append filename suffix
        same = [f for f in all_files if file_title.get(f, f) == title]
        if len(same) > 1:
            rel = f'imslp/{title} [{fname}]'
        else:
            rel = f'imslp/{title}'
        result.append((rel, full))
    return result


def find_music21_files():
    """Return [(rel, full), ...] for the music21 corpus copy in music21_corpus/ (.krn, .mxl, .xml).

    The corpus lives next to the program (not in site-packages) so that the m_a folder can be copied as a whole."""
    base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'music21_corpus')
    files = []
    for root, dirs, names in os.walk(base):
        dirs.sort()
        for f in sorted(names):
            if f.rsplit('.', 1)[-1].lower() not in ('krn', 'mxl', 'xml'):
                continue
            full = os.path.join(root, f)
            rel = 'music21/' + os.path.relpath(full, base).replace(os.sep, '/')
            files.append((rel, full))
    files.sort(key=lambda x: x[0].lower())
    # re-sort Palestrina by mass number first, then movement name
    pal   = [(r, f) for r, f in files if '/palestrina/' in r]
    other = [(r, f) for r, f in files if '/palestrina/' not in r]
    pal.sort(key=lambda x: _palestrina_sort_key(x[0]))
    return other + pal


# ── validation ────────────────────────────────────────────────────────────────

def check_file(path: str):
    if path.lower().endswith('.mxl'):
        import zipfile as _zf
        if not _zf.is_zipfile(path):
            raise RuntimeError("Invalid .mxl file")
        return
    with open(path, "rb") as f:
        head = f.read(256)
    if not head.strip():
        raise RuntimeError("File is empty — not available in this collection")
    if b"<html" in head.lower() or b"Access Unsuccessful" in head:
        raise RuntimeError("Server returned an error page — file unavailable")

# ── render ────────────────────────────────────────────────────────────────────

_RELOAD_JS = """
<script>
(function(){{
  var _cur="{version}";
  var es=new EventSource('/events');
  es.onmessage=function(e){{
    if(e.data!==_cur){{ es.close(); window.location.replace('/?t='+Date.now()); }}
  }};
}})();
</script>
"""


from motif_analysis import *  # noqa: F401,F403
from motif_analysis import (
    _PITCH_CLASS, _DIATONIC_STEP, _MEI_NS, _XML_ID,
    _MOTIF_COLORS, _DUR_NAMES, _DIATONIC_NAMES, _BEAT_DUR_OVERRIDES,
    _search_motif, _search_attack_grid, _parse_dur, _dur_matches,
    _get_note_beat_positions, _find_motifs, _interval_seq,
    _voice_notes_from_mei, _merge_ornamental_slurs, _remove_unison_voices,
    _metric_phase, _mdl_score, _pattern_to_query, _interval_label,
    _dur_q_to_str, _dur_q_label, _to_midi, _to_quarters, _tail_seqs,
)

_STEP_MIDI = {'C': 0, 'D': 2, 'E': 4, 'F': 5, 'G': 7, 'A': 9, 'B': 11}

def _fix_beam_groups(content: str) -> str:
    """Fix broken beam groups in MusicXML: each voice's beam groups must be
    self-contained (begin â†’ ... â†’ end) within a sequence of notes without backup
    interruption.  When a backup separates voices, leftover 'begin' beams from
    the previous voice corrupt the next voice's beam state in verovio, producing
    long horizontal lines connecting notes across systems or staves.

    For each voice in each measure, scan notes in document order (separated by
    <backup>/<forward> boundaries).  If a beam group is open at a boundary, close
    it (change last tag to 'end').  If a group opens with 'continue' or 'end',
    change it to 'begin'.
    """
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content

    ns = root.tag.split('}')[0].lstrip('{') if '}' in root.tag else ''
    pfx = '{' + ns + '}' if ns else ''

    changed = False
    for measure in root.iter(f'{pfx}measure'):
        # Group notes by voice, preserving document order within each backup segment.
        # A <backup> resets the current segment index â€” notes after it are a new segment.
        # beam groups must be consistent within each segment.
        segment_notes = {}  # voice -> list of segments; each segment = list of note elements
        current_segment = {}  # voice -> current segment list
        for child in measure:
            tag = child.tag.split('}')[-1] if '}' in child.tag else child.tag
            if tag in ('backup', 'forward'):
                # flush current segments
                for v, seg in current_segment.items():
                    if seg:
                        segment_notes.setdefault(v, []).append(seg)
                current_segment = {}
            elif tag == 'note':
                voice_el = child.find(f'{pfx}voice')
                v = voice_el.text.strip() if voice_el is not None else '__'
                current_segment.setdefault(v, []).append(child)
        for v, seg in current_segment.items():
            if seg:
                segment_notes.setdefault(v, []).append(seg)

        for v, segments in segment_notes.items():
            for seg in segments:
                # Per beam number, track open state within this segment
                open_beam = {}  # beam_num -> last beam element that opened
                for note in seg:
                    for beam_el in note.findall(f'{pfx}beam'):
                        bnum = beam_el.get('number', '1')
                        val = beam_el.text or ''
                        if val == 'begin':
                            open_beam[bnum] = beam_el
                        elif val in ('continue',):
                            if bnum not in open_beam:
                                # orphaned continue â€” treat as begin
                                beam_el.text = 'begin'
                                open_beam[bnum] = beam_el
                                changed = True
                            else:
                                open_beam[bnum] = beam_el
                        elif val == 'end':
                            open_beam.pop(bnum, None)
                # close any open beams
                for bnum, beam_el in open_beam.items():
                    if beam_el.text in ('begin', 'continue'):
                        beam_el.text = 'end'
                        changed = True

    if not changed:
        return content
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding='unicode')


def _fix_missing_divisions(content: str) -> str:
    """Inject <divisions> into the first <attributes> block when absent.
    MusicXML requires divisions for unambiguous duration parsing; without it
    verovio misaligns voices in files that mix triplet eighths and quarters
    (e.g. BWV_0995_6_Gavotte_II_en_Rondeaux.xml).  Divisions are inferred
    from the duration of the first <type>quarter</type> note found."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content
    changed = False
    for part in root.findall('.//part'):
        if part.find('.//attributes/divisions') is not None:
            continue  # already has divisions

        # Infer divisions from the first explicit quarter note duration
        divisions = None
        for note in part.iter('note'):
            type_el = note.find('type')
            dur_el  = note.find('duration')
            if type_el is not None and dur_el is not None:
                if (type_el.text or '').strip() == 'quarter':
                    try:
                        divisions = int(dur_el.text)
                        break
                    except (ValueError, TypeError):
                        pass
        if divisions is None:
            continue

        first_measure = part.find('measure')
        if first_measure is None:
            continue
        attrs = first_measure.find('attributes')
        if attrs is None:
            attrs = ET.Element('attributes')
            first_measure.insert(0, attrs)
        if attrs.find('divisions') is None:
            div_el = ET.Element('divisions')
            div_el.text = str(divisions)
            attrs.insert(0, div_el)
            changed = True

    if not changed:
        return content
    result = ET.tostring(root, encoding='unicode')
    if content.lstrip().startswith('<?xml'):
        decl = content[:content.index('?>') + 2]
        result = decl + '\n' + result
    return result


def _fix_missing_tuplet_markers(content: str) -> str:
    """Add missing <tuplet> notation markers to triplet groups.

    Some MusicXML files (e.g. from CapToMusic) only annotate tuplet start/stop
    in the first measure; subsequent measures have <time-modification> but no
    <tuplet type="start/stop"> markers.  Without these markers, verovio emits
    plain <note dur='8'> in the MEI (no <tuplet> wrapper) and spaces them as
    regular eighth notes â€” causing lower-voice quarter notes to appear
    compressed relative to the upper-voice triplet eighths.

    Algorithm: for each voice in each measure, collect runs of notes sharing
    the same <time-modification> (actual=3, normal=2) in groups of 3, then
    add start/stop markers where absent.
    """
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content

    changed = False
    for part in root.findall('.//part'):
        for measure in part.findall('measure'):
            # Collect non-chord notes per voice in document order
            voices: dict = {}
            for child in measure:
                if child.tag != 'note':
                    continue
                if child.find('chord') is not None:
                    continue          # chord note shares onset with previous
                v_el = child.find('voice')
                v = v_el.text if v_el is not None else '1'
                voices.setdefault(v, []).append(child)

            for note_list in voices.values():
                i = 0
                while i < len(note_list):
                    note = note_list[i]
                    tm = note.find('time-modification')
                    if tm is None:
                        i += 1
                        continue
                    if tm.findtext('actual-notes') != '3' or tm.findtext('normal-notes') != '2':
                        i += 1
                        continue
                    # Gather exactly 3 consecutive triplet notes
                    group = []
                    j = i
                    while j < len(note_list) and len(group) < 3:
                        n = note_list[j]
                        ntm = n.find('time-modification')
                        if ntm is None or ntm.findtext('actual-notes') != '3':
                            break
                        group.append(n)
                        j += 1
                    if len(group) != 3:
                        i = j
                        continue
                    # Only mark uniform groups (all same <duration>) to avoid
                    # incorrectly splitting mixed-value triplet groups (e.g. BWV_0815)
                    durs = [n.findtext('duration') for n in group]
                    if len(set(durs)) != 1:
                        i = j
                        continue
                    first, last = group[0], group[-1]
                    # Check if start marker already present on first note
                    first_nots = first.find('notations')
                    has_start = first_nots is not None and any(
                        t.get('type') == 'start'
                        for t in first_nots.findall('tuplet')
                    )
                    if not has_start:
                        if first_nots is None:
                            first_nots = ET.SubElement(first, 'notations')
                        ts = ET.SubElement(first_nots, 'tuplet')
                        ts.set('number', '1')
                        ts.set('type', 'start')
                        last_nots = last.find('notations')
                        if last_nots is None:
                            last_nots = ET.SubElement(last, 'notations')
                        te = ET.SubElement(last_nots, 'tuplet')
                        te.set('number', '1')
                        te.set('type', 'stop')
                        changed = True
                    i = j  # advance past this group

    if not changed:
        return content
    result = ET.tostring(root, encoding='unicode')
    if content.lstrip().startswith('<?xml'):
        decl = content[:content.index('?>') + 2]
        result = decl + '\n' + result
    return result


def _strip_excess_metronome_marks(content: str, max_marks: int = 8) -> str:
    """Drop playback-generated tempo changes (a metronome mark every few notes).

    If a score has more than `max_marks` <metronome> directions, keep only the
    first one; the rest are rendered as clutter above the staff.
    """
    import re
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content
    if len(list(root.iter('metronome'))) <= max_marks:
        return content
    first = True
    changed = False
    for part in root.iter('measure'):
        for d in list(part.findall('direction')):
            types = d.findall('direction-type')
            if not any(t.find('metronome') is not None for t in types):
                continue
            if first:
                first = False
                continue
            def _is_tempo_fraction(t):
                w = t.find('words')
                return (t.find('metronome') is not None or
                        (w is not None and re.fullmatch(r'\s*\.?\d+\s*', w.text or '')))
            if all(_is_tempo_fraction(t) for t in types):
                part.remove(d)
                changed = True
            else:
                for t in types:
                    if t.find('metronome') is not None:
                        d.remove(t)
                        changed = True
    if not changed:
        return content
    result = ET.tostring(root, encoding='unicode')
    if content.lstrip().startswith('<?xml'):
        decl = content[:content.index('?>') + 2]
        result = decl + '\n' + result
    return result


def _strip_new_system_hints(content: str) -> str:
    """Remove new-system/new-page layout hints from <print> elements.

    Verovio's MusicXML tie-matching resets at <print new-system='yes'>
    boundaries, leaving cross-system ties unresolved ('ties left open').
    Removing the hints lets verovio compute its own layout, after which
    tie matching works correctly across system breaks.
    """
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content
    changed = False
    for print_el in root.iter('print'):
        for attr in ('new-system', 'new-page'):
            if print_el.get(attr):
                del print_el.attrib[attr]
                changed = True
    if not changed:
        return content
    result = ET.tostring(root, encoding='unicode')
    if content.lstrip().startswith('<?xml'):
        decl = content[:content.index('?>') + 2]
        result = decl + '\n' + result
    return result


def _fix_implicit_pickup_measures(content: str) -> str:
    """Fix MusicXML implicit measures (number='-1') from LilyPond repeat pickups.
    Voices 2+ have print-object=no mRests with full-measure duration (e.g. 40320)
    while voice 1 has only a short pickup (e.g. 10080).  Verovio renders the measure
    as full-width with an extra barline.  Fix: set hidden-rest and backup durations
    to match the real voice content so verovio sees a short pickup bar."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content
    changed = False
    for part in root.iter('part'):
        for measure in part.findall('measure'):
            if measure.get('implicit') != 'yes' or measure.get('number') != '-1':
                continue
            real_dur = sum(
                int(n.findtext('duration', '0'))
                for n in measure.findall('note')
                if n.get('print-object') != 'no'
            )
            if real_dur == 0:
                continue
            for note in measure.findall('note'):
                if note.get('print-object') != 'no':
                    continue
                rest = note.find('rest')
                if rest is not None:
                    rest.attrib.pop('measure', None)
                dur_el = note.find('duration')
                if dur_el is not None and int(dur_el.text) != real_dur:
                    dur_el.text = str(real_dur)
                    changed = True
            for backup in measure.findall('backup'):
                dur_el = backup.find('duration')
                if dur_el is not None and int(dur_el.text) > real_dur:
                    dur_el.text = str(real_dur)
                    changed = True
    if not changed:
        return content
    result = ET.tostring(root, encoding='unicode')
    if content.lstrip().startswith('<?xml'):
        decl = content[:content.index('?>') + 2]
        result = decl + '\n' + result
    return result


def _fix_musicxml_voice_order(content: str) -> str:
    """
    For each part with multiple voices, re-number voices so that voice 1 has
    the highest average MIDI pitch (â†’ stems up) and voice 2 the next, etc.
    Also inserts explicit <stem>up/down</stem> on every note.
    Only modifies parts that have 2+ voices and need reordering.
    """
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content.encode())
    except ET.ParseError:
        return content

    changed = False
    for part in root.findall('.//part'):
        # Collect average MIDI pitch per voice (non-chord notes only)
        voice_midis: dict = {}
        for note in part.findall('.//note'):
            if note.find('chord') is not None:
                continue
            v_el = note.find('voice')
            p_el = note.find('pitch')
            if v_el is None or p_el is None:
                continue
            step  = (p_el.findtext('step') or 'C').strip()
            oct_  = int(p_el.findtext('octave') or '4')
            alter = float(p_el.findtext('alter') or '0')
            midi  = (oct_ + 1) * 12 + _STEP_MIDI.get(step, 0) + round(alter)
            voice_midis.setdefault(v_el.text, []).append(midi)

        if len(voice_midis) < 2:
            continue

        voice_avg  = {v: sum(ms) / len(ms) for v, ms in voice_midis.items() if ms}
        # Only "main" voices (>= 20% of the busiest voice's notes) are ranked by pitch;
        # sparse voices (a few stray notes, e.g. BWV 678) must not steal voice 1/2.
        max_n = max(len(ms) for ms in voice_midis.values())
        main_vox  = sorted((v for v in voice_avg if len(voice_midis[v]) >= 0.2 * max_n),
                           key=lambda v: -voice_avg[v])
        minor_vox = sorted((v for v in voice_avg if v not in main_vox),
                           key=lambda v: -voice_avg[v])
        sorted_vox = main_vox + minor_vox
        voice_remap = {v: str(i + 1) for i, v in enumerate(sorted_vox)}
        main_top_avg = voice_avg[main_vox[0]]

        if all(voice_remap[v] == v for v in voice_remap):
            # Add stem elements even if order is already correct
            pass

        for note in part.findall('.//note'):
            v_el = note.find('voice')
            if v_el is None:
                continue
            old_v       = v_el.text
            new_v       = voice_remap.get(old_v, old_v)
            v_el.text   = new_v
            if old_v in minor_vox:
                stem_dir = 'up' if voice_avg.get(old_v, 0) >= main_top_avg else 'down'
            else:
                stem_dir = 'up' if new_v == '1' else 'down'
            stem_el     = note.find('stem')
            if stem_el is None:
                dur_el = note.find('duration')
                stem_el = ET.Element('stem')
                if dur_el is not None:
                    list(note).index(dur_el)   # ensure dur_el in note
                    note.insert(list(note).index(dur_el) + 1, stem_el)
                else:
                    note.append(stem_el)
            stem_el.text = stem_dir

        changed = True

    if not changed:
        return content
    return ET.tostring(root, encoding='unicode')


def _renumber_measures_from_one(content: str) -> str:
    """Shift measure numbers so bar 1 = first full bar (pickup bar gets 0).
    Implicit non-first bars (section pickups marked by _fix_section_pickup_bars)
    are assigned number 0 and do not consume a bar-number slot, so the bar
    after an implicit section pickup continues the count without a gap.
    Fixes movements from suites where bar numbers continue from the previous
    movement (e.g. BWV 995 Allemande starts at bar 224)."""
    import re as _re, xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content
    parts = list(root.iter('part'))
    if not parts:
        return content
    measures = list(parts[0].iter('measure'))
    if not measures:
        return content
    # Measure labels may carry a letter ("5a" = the rest of bar 5 after a split, common in music21's
    # Bach motets): work with the integer part and keep the suffix.
    def _split_label(lab):
        mm = _re.match(r'^(-?\d+)(.*)$', lab or '')
        return (int(mm.group(1)), mm.group(2)) if mm else (0, lab or '')
    labels = [m.get('number', '0') for m in measures]
    nums = [_split_label(l)[0] for l in labels]
    min_num = min(nums)

    # Detect first-bar pickup
    _is_pickup = False
    first_msr = measures[0]
    divs  = int(first_msr.findtext('.//divisions') or 0)
    beats = int(first_msr.findtext('.//beats')     or 0)
    bt    = int(first_msr.findtext('.//beat-type') or 0)
    if divs > 0 and beats > 0 and bt > 0:
        full_bar = beats * (4.0 / bt) * divs
        # the longest voice decides: summing all voices would make a two-voice pickup look like a full bar
        _vsum: dict = {}
        for n in first_msr.iter('note'):
            if n.find('chord') is None:
                _k = (n.findtext('voice') or '1', n.findtext('staff') or '1')
                _vsum[_k] = _vsum.get(_k, 0) + int(n.findtext('duration') or 0)
        actual = max(_vsum.values(), default=0)
        if actual < full_bar * 0.75:
            _is_pickup = True

    base_offset = min_num - 1  # normalise so first original number â†’ 1
    if _is_pickup:
        base_offset += 1       # first bar â†’ 0, first full bar â†’ 1

    has_mid_implicit = any(
        m.get('implicit') == 'yes' and i > 0
        for i, m in enumerate(measures)
    )

    if base_offset == 0 and not has_mid_implicit:
        return content  # nothing to do

    # Build per-original-number mapping.
    # Counter = bar number to assign; increments only for non-implicit bars.
    new_numbers: dict = {}
    counter = 0 if _is_pickup else 1
    last_main = '0'
    for i, msr in enumerate(measures):
        orig = labels[i]
        suffix = _split_label(orig)[1]
        if i == 0:
            new_numbers[orig] = str(counter) + suffix   # 0 if pickup, 1 otherwise
            last_main = str(counter)
        elif suffix:
            new_numbers[orig] = last_main + suffix      # "5a": same bar as the previous measure
        elif msr.get('implicit') == 'yes':
            new_numbers[orig] = '0'       # implicit section pickup: don't count
        else:
            counter += 1
            new_numbers[orig] = str(counter)
            last_main = str(counter)

    # Apply: each match looks up its original number in the map
    def _replace(m):
        lab = m.group(2)
        if lab in new_numbers:
            return m.group(1) + new_numbers[lab] + m.group(3)
        n, suf = _split_label(lab)
        return m.group(1) + str(n - base_offset) + suf + m.group(3)

    return _re.sub(r'(<measure\s[^>]*number=")(-?\d[^"]*)(")', _replace, content)


def _strip_redundant_time_sigs(content: str) -> str:
    """Remove <time> elements from measures where the time signature has not
    changed since the last explicit <time>.  Verovio renders time sigs at system
    starts automatically, so explicit repetitions in the source only cause
    spurious mid-system display (left-over from _strip_new_system_hints)."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content
    changed = False
    for part in root.iter('part'):
        cur_ts = None
        for msr in part.iter('measure'):
            attrs_el = msr.find('attributes')
            if attrs_el is None:
                continue
            time_el = attrs_el.find('time')
            if time_el is None:
                continue
            ts = (time_el.findtext('beats', ''), time_el.findtext('beat-type', ''))
            if cur_ts is not None and ts == cur_ts:
                attrs_el.remove(time_el)
                changed = True
            else:
                cur_ts = ts
    if not changed:
        return content
    result = ET.tostring(root, encoding='unicode')
    if content.lstrip().startswith('<?xml'):
        decl = content[:content.index('?>') + 2]
        result = decl + '\n' + result
    return result


def _fix_missing_initial_clefs(content: str) -> str:
    """Inject missing initial <clef> elements for staves that have no clef in
    the first <attributes> block of their part.  Affects CapToMusic-sourced XML
    files (English suites, violin sonatas, etc.) where staff 2 has no initial
    clef and verovio defaults to treble.  Uses pure string insertion to avoid
    ET.tostring reformatting which causes verovio segfaults in spawn subprocesses.
    Clef choice: avg MIDI < 58 â†’ bass (F/4), otherwise treble (G/2)."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content.encode('utf-8'))
    except ET.ParseError:
        return content

    injections = []  # list of (search_str, clef_xml) to insert before </clef> of last clef
    for part in root.findall('.//part'):
        first_m = part.find('measure')
        if first_m is None:
            continue
        attrs = first_m.find('attributes')
        if attrs is None:
            continue
        staves_el = attrs.find('staves')
        if staves_el is None:
            continue
        try:
            n_staves = int(staves_el.text)
        except (ValueError, TypeError):
            continue
        for st_num in range(2, n_staves + 1):
            if any(c.get('number') == str(st_num) for c in attrs.findall('clef')):
                continue
            # Compute avg MIDI for this staff
            midis = []
            for note in part.iter('note'):
                st = note.find('staff')
                if st is not None and st.text == str(st_num):
                    pitch = note.find('pitch')
                    if pitch is not None:
                        step = pitch.find('step')
                        octave = pitch.find('octave')
                        if step is not None and octave is not None:
                            midi = {'C':0,'D':2,'E':4,'F':5,'G':7,'A':9,'B':11}.get(step.text, 0) + (int(octave.text)+1)*12
                            midis.append(midi)
            if not midis:
                continue
            avg = sum(midis) / len(midis)
            if avg < 58:
                clef_xml = f'\n\t\t\t\t<clef number="{st_num}">\n\t\t\t\t\t<sign>F</sign>\n\t\t\t\t\t<line>4</line>\n\t\t\t\t</clef>'
            else:
                clef_xml = f'\n\t\t\t\t<clef number="{st_num}">\n\t\t\t\t\t<sign>G</sign>\n\t\t\t\t\t<line>2</line>\n\t\t\t\t</clef>'
            injections.append((st_num, clef_xml))

    if not injections:
        return content

    # Insert all clefs before </attributes> of the first attributes block.
    # Find the first </attributes> close tag.
    insert_pos = content.find('</attributes>')
    if insert_pos == -1:
        return content
    insertion = ''.join(xml for _, xml in injections)
    return content[:insert_pos] + insertion + content[insert_pos:]


def _fix_backward_repeat_on_left(content: str) -> str:
    """Move non-standard <barline location="left"><repeat direction="backward"/>
    to a <barline location="right"> on the previous measure.
    Some musedata MusicXML files encode backward repeats on the left barline of
    the next measure rather than the right barline of the last measure of the
    repeated section.  Verovio misinterprets these as forward repeats (rptstart).
    """
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content.encode())
    except ET.ParseError:
        return content

    changed = False
    for part in root.findall('.//part'):
        measures = part.findall('measure')
        for idx, msr in enumerate(measures):
            if idx == 0:
                continue
            for bar in list(msr.findall('barline')):
                if bar.get('location') != 'left':
                    continue
                rep = bar.find('repeat')
                if rep is None or rep.get('direction') != 'backward':
                    continue
                # Move to right barline of previous measure
                prev = measures[idx - 1]
                new_bar = ET.SubElement(prev, 'barline')
                new_bar.set('location', 'right')
                new_rep = ET.SubElement(new_bar, 'repeat')
                new_rep.set('direction', 'backward')
                msr.remove(bar)
                changed = True

    if not changed:
        return content
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding='unicode')


def _trim_padding_rests(content: str) -> str:
    """Remove hidden padding rests that complete a section-final bar and its pickup bar.

    Converters (e.g. musedata -> MusicXML) pad BOTH the last (short) bar of a section and the
    short pickup bar that starts the next section to a full bar with a hidden rest
    (<note print-object="no"><rest/>).  Together the two bars are really ONE bar, so the padding
    creates a false silence (e.g. 2 quarters) between the pickup notes and the next downbeat and
    breaks motifs across it ("patterns spanning rests are skipped").

    Trimmed only on a strict structural signature: two ADJACENT measures where, in EVERY part,
    the measure ends with hidden rest(s) (no <backup>/<forward>), the remaining lengths agree
    across parts, and their sum is exactly one full bar.  The second measure gets implicit='yes'
    (a pickup is not a numbered bar)."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content
    parts = [p.findall('measure') for p in root.findall('part')]
    if not parts or any(len(m) != len(parts[0]) for m in parts):
        return content

    def info(msr):
        """(total_dur, trailing_hidden_rest_dur, trailing_rest_elements) or None if not eligible."""
        if msr.find('backup') is not None or msr.find('forward') is not None:
            return None
        notes = [n for n in msr.findall('note')]
        total = sum(int(n.findtext('duration') or 0) for n in notes if n.find('chord') is None)
        trail, k = [], len(notes)
        while k > 0 and notes[k - 1].find('rest') is not None and notes[k - 1].get('print-object') == 'no':
            trail.append(notes[k - 1])
            k -= 1
        if not trail or k == 0:                      # nothing to trim / measure would be empty
            return None
        return total, sum(int(n.findtext('duration') or 0) for n in trail), trail

    # full bar length per measure index (from the first part's attributes)
    bar, divs, full = [], 1, None
    for msr in parts[0]:
        for attrs in msr.findall('attributes'):
            d = attrs.findtext('divisions')
            if d:
                divs = int(d)
            ts = attrs.find('time')
            if ts is not None:
                full = divs * int(ts.findtext('beats') or 4) * 4 // int(ts.findtext('beat-type') or 4)
        bar.append(full)

    changed, i = False, 0
    n_meas = len(parts[0])
    while i < n_meas - 1:
        full_i = bar[i]
        if not full_i:
            i += 1
            continue
        ia = [info(p[i]) for p in parts]
        ib = [info(p[i + 1]) for p in parts]
        if all(ia) and all(ib):
            la = {a[0] - a[1] for a in ia}
            lb = {b[0] - b[1] for b in ib}
            if len(la) == 1 and len(lb) == 1 and la.pop() + lb.pop() == full_i:
                for pi, p in enumerate(parts):
                    for r in ia[pi][2]:
                        p[i].remove(r)
                    for r in ib[pi][2]:
                        p[i + 1].remove(r)
                    p[i + 1].set('implicit', 'yes')
                changed = True
                i += 2
                continue
        i += 1
    if not changed:
        return content
    result = ET.tostring(root, encoding='unicode')
    if content.lstrip().startswith('<?xml'):
        decl = content[:content.index('?>') + 2]
        result = decl + '\n' + result
    return result


def _fix_section_pickup_bars(content: str) -> str:
    """Mark short pickup bars that start a repeated section (left forward-repeat)
    as implicit='yes' and remove any redundant explicit regular right barline.

    Pattern: after part 1 ends with a backward-repeat, part 2 begins with |: and
    a short anacrusis bar (e.g. a single 16th note) before the first full measure.
    Without this fix verovio renders the pickup as a visually numbered bar and may
    show the preceding section's final barline inside the wrong bar."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content

    changed = False
    for part in root.findall('.//part'):
        measures = part.findall('measure')
        divs = 480
        full_bar_div = divs * 4  # default 4/4

        for idx, msr in enumerate(measures):
            if idx == 0:
                continue  # first measure handled by its own implicit flag

            # Track divisions/time-sig changes inside this measure BEFORE inspecting it
            for attrs in msr.findall('attributes'):
                d = attrs.findtext('divisions')
                if d:
                    divs = int(d)
                    full_bar_div = divs * 4
                ts = attrs.find('time')
                if ts:
                    beats = int(ts.findtext('beats') or '4')
                    btype = int(ts.findtext('beat-type') or '4')
                    full_bar_div = divs * beats * 4 // btype

            # Must start with a left-side forward-repeat barline
            left_bar = msr.find('.//barline[@location="left"]')
            if left_bar is None:
                continue
            rep = left_bar.find('repeat')
            if rep is None or rep.get('direction') != 'forward':
                continue

            # Compute max single-voice duration (excluding chord notes)
            voice_dur: dict = {}
            for n in msr.findall('note'):
                if n.find('chord') is not None:
                    continue
                v = n.findtext('voice') or '1'
                voice_dur[v] = voice_dur.get(v, 0) + int(n.findtext('duration') or 0)
            if not voice_dur:
                continue
            max_dur = max(voice_dur.values())

            # Short pickup: less than half a full bar
            if max_dur >= full_bar_div // 2:
                continue

            # Mark implicit
            if msr.get('implicit') != 'yes':
                msr.set('implicit', 'yes')
                changed = True

            # Remove explicit regular right barline (redundant for a pickup)
            for bl in list(msr.findall('barline')):
                loc = bl.get('location', 'right')
                if loc == 'right':
                    bs = bl.find('bar-style')
                    if bs is not None and bs.text == 'regular':
                        msr.remove(bl)
                        changed = True

    if not changed:
        return content
    result = ET.tostring(root, encoding='unicode')
    if content.lstrip().startswith('<?xml'):
        decl = content[:content.index('?>') + 2]
        result = decl + '\n' + result
    return result


# â”€â”€ TSD harmony labels â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Loaded once from TSD.txt: filename â†’ (beat_dur_q, [label, ...])
# label: 'T', 'S', or 'D'

def _load_tsd_file() -> dict:
    path = os.path.join(os.path.dirname(__file__), 'TSD.txt')
    data = {}
    if not os.path.exists(path):
        return data
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            parts = line.split('\t')
            if len(parts) < 3:
                continue
            filenames_field, metre, tsd_str = parts[0], parts[1], parts[2]
            num, den = metre.split('/')
            beat_dur_q = int(num) * 4.0 / int(den)   # bar duration in quarter notes
            labels = [c for c in tsd_str if c in 'TSD']
            if labels:
                for filename in filenames_field.split(','):
                    data[filename.strip()] = (beat_dur_q, labels)
    return data

_TSD_DATA: dict = _load_tsd_file()   # filename â†’ (beat_dur_q, ['T','S','D',...])

def _load_tsd_gen_file(fname: str) -> dict:
    path = os.path.join(os.path.dirname(__file__), fname)
    data = {}
    if not os.path.exists(path):
        return data
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            parts = line.split('\t')
            if len(parts) < 3:
                continue
            filename, metre, tsd_str = parts[0], parts[1], parts[2]
            num, den = metre.split('/')
            beat_dur_q = int(num) * 4.0 / int(den)
            labels = [c for c in tsd_str if c in 'TSD']
            if labels:
                data[filename.strip()] = (beat_dur_q, labels)
    return data

_TSD_GEN_4: dict = _load_tsd_gen_file('TSD_generated_4.txt')
_TSD_GEN_8: dict = _load_tsd_gen_file('TSD_generated_8.txt')





# ── grand staff preparation ───────────────────────────────────────────────────

# ── beam marker injection ─────────────────────────────────────────────────────

_BEAMABLE = frozenset({0.5, 0.25, 0.125, 0.0625})   # 8th, 16th, 32nd, 64th (in quarter notes)

def _kern_dur(tok):
    """Return (duration_in_quarters, is_rest) for a kern note/rest token, or (None, None)."""
    tok = tok.strip()
    if not tok or tok in ('.', '') or tok.startswith('*') or tok.startswith('!'):
        return None, None
    m = re.match(r'^(\d+)(\.*)[a-gA-Gr]', tok)
    if not m:
        return None, None
    dn = int(m.group(1))
    if dn == 0:
        return None, None
    base = 4.0 / dn
    total = base
    for _ in m.group(2):
        base /= 2
        total += base
    return round(total * 128) / 128, tok.strip().endswith('r') or 'r' in re.sub(r'^\d+\.*', '', tok)


def add_beam_markers(content: str) -> str:
    """
    Add L/J beam markers to kern files that have none.
    Groups beamable notes (8th–64th) within each beat per spine.
    8th notes → L/J,  16th → LL/JJ,  32nd → LLL/JJJ.
    """
    lines = content.splitlines(keepends=True)

    # Skip if beam markers already present
    for line in lines:
        if line.startswith(('!', '*', '=')) or not line.strip():
            continue
        if any('L' in t or 'J' in t for t in line.split()):
            return content

    # Beat duration in quarter notes (from time signature).
    # Compound meters (mc%3==0 and mu>=8, e.g. 6/8, 6/16, 9/8): beat = dotted note = 3 subdivisions.
    # Simple meters: beat = one note of the denominator value, capped at one quarter note.
    beat_dur = 1.0
    for line in lines:
        for tok in line.strip().split('\t'):
            m = re.match(r'^\*M(\d+)/(\d+)$', tok)
            if m:
                mc, mu = int(m.group(1)), int(m.group(2))
                sub = 4.0 / mu          # one subdivision in quarter notes
                if mc % 3 == 0 and mu >= 8:
                    beat_dur = sub * 3  # compound: dotted note per beat
                else:
                    beat_dur = min(sub, 1.0)  # simple: cap at quarter note
                break

    # Spine count from header
    header_idx = next((i for i, l in enumerate(lines) if l.startswith('**')), None)
    if header_idx is None:
        return content
    n_cols = len(lines[header_idx].rstrip('\n\r').split('\t'))

    # Collect note events per spine: (line_idx, dur, beat_pos_in_measure, measure_idx)
    spine_pos = [0.0] * n_cols
    events    = [[] for _ in range(n_cols)]
    measure   = 0

    for li, line in enumerate(lines):
        raw = line.rstrip('\n\r')
        if raw.startswith('='):
            spine_pos = [0.0] * n_cols
            measure  += 1
            continue
        if raw.startswith(('!', '*')) or not raw.strip():
            continue
        for col, tok in enumerate(raw.split('\t')[:n_cols]):
            dur, is_rest = _kern_dur(tok)
            if dur is None:
                continue
            events[col].append((li, dur, spine_pos[col], measure, is_rest))
            spine_pos[col] += dur

    # Build beam groups: consecutive beamable notes within same beat AND same measure
    markers = {}   # (li, col) -> suffix string

    for col, evts in enumerate(events):
        i = 0
        while i < len(evts):
            li, dur, pos, meas, is_rest = evts[i]
            if dur not in _BEAMABLE:
                i += 1
                continue
            beat_start = (pos // beat_dur) * beat_dur
            beat_end   = beat_start + beat_dur

            group = [(li, dur, is_rest)]
            j = i + 1
            while j < len(evts):
                lj, dj, posj, measj, restj = evts[j]
                if measj != meas or posj >= beat_end - 1e-9 or dj not in _BEAMABLE:
                    break
                group.append((lj, dj, restj))
                j += 1

            if len(group) >= 2:
                # Trim leading and trailing rests — beam markers go on actual notes only
                note_indices = [k for k, g in enumerate(group) if not g[2]]
                if len(note_indices) >= 2:
                    min_d = min(g[1] for g in group)
                    if min_d <= 4.0 / 32:
                        s, e = 'LLL', 'JJJ'
                    elif min_d <= 4.0 / 16:
                        s, e = 'LL', 'JJ'
                    else:
                        s, e = 'L', 'J'
                    k0 = (group[note_indices[0]][0],  col)
                    ke = (group[note_indices[-1]][0], col)
                    markers[k0] = markers.get(k0, '') + s
                    markers[ke] = markers.get(ke, '') + e

            i = j if len(group) >= 2 else i + 1

    if not markers:
        return content

    # Apply markers to tokens
    result = []
    for li, line in enumerate(lines):
        raw = line.rstrip('\n\r')
        tokens = raw.split('\t')
        changed = False
        for col in range(min(len(tokens), n_cols)):
            if (li, col) in markers:
                tokens[col] = tokens[col].strip() + markers[(li, col)]
                changed = True
        if changed:
            result.append('\t'.join(tokens) + line[len(raw):])
        else:
            result.append(line)
    return ''.join(result)


def prepare_grand_staff(content: str) -> str:
    """
    Ensure kern content will render as a grand staff (treble + bass staves).

    Multi-spine files (≥2 **kern columns): add *staff/*clef if absent.

    Single-spine files with *^ splits: convert to 2-spine grand-staff format.
      The first *^ split is absorbed into the 2-spine header; all subsequent
      splits stay in place as inner voice splits within the treble spine.
      The rightmost subspine (from the first *^ split) becomes the bass spine.
      Note data columns are unchanged — only the header is restructured.
    """
    lines = content.splitlines(keepends=True)

    header_idx = next(
        (i for i, l in enumerate(lines) if l.startswith("**kern")), None
    )
    if header_idx is None:
        return content

    n_initial = lines[header_idx].rstrip().split("\t").count("**kern")

    # ── multi-spine: just add *staff/*clef if missing ────────────────────────
    if n_initial >= 2:
        if any(l.startswith("*staff") for l in lines):
            return content
        # Build records that match the TOTAL column count (including non-**kern spines)
        header_tokens = lines[header_idx].rstrip().split("\t")
        n_total       = len(header_tokens)
        kern_idxs     = [i for i, t in enumerate(header_tokens) if t == "**kern"]
        n_kern        = len(kern_idxs)

        staff_row = ["*"] * n_total
        clef_row  = ["*"] * n_total

        # Scan interpretation lines (before first data line) for *clef tokens
        has_clef = False
        file_clefs = {}  # kern column index → clef string
        for j in range(header_idx + 1, len(lines)):
            raw = lines[j].rstrip("\n\r")
            if not raw or raw.startswith("!"):
                continue
            if not raw.startswith("*") and not raw.startswith("="):
                break  # reached note data
            tokens = raw.split("\t")
            if any(t.startswith("*clef") for t in tokens):
                has_clef = True
                for ci, t in enumerate(tokens):
                    if t.startswith("*clef") and ci in kern_idxs:
                        file_clefs[ci] = t
                break

        if file_clefs:
            # Order staves by clef: G-clef spines (treble) → lower staff numbers (top);
            # F/C-clef spines (bass/alto) → higher staff numbers (bottom).
            # Within each group, rightmost column = lowest staff number (standard score order).
            treble_cols = sorted([c for c in kern_idxs if 'G' in file_clefs.get(c, '')],
                                 reverse=True)
            bass_cols   = sorted([c for c in kern_idxs if 'G' not in file_clefs.get(c, '')],
                                 reverse=True)
            ordered = treble_cols + bass_cols
            for staff_n, col in enumerate(ordered, 1):
                staff_row[col] = f"*staff{staff_n}"
        else:
            # No clef tokens in file — fall back: last kern column = bass (staff2), rest treble (staff1)
            for rank, col in enumerate(kern_idxs):
                staff_row[col] = "*staff1" if rank < n_kern - 1 else "*staff2"
                clef_row[col]  = "*clefG2" if rank < n_kern - 1 else "*clefF4"

        ins = ["\t".join(staff_row) + "\n"]
        if not has_clef:
            ins.append("\t".join(clef_row) + "\n")
        lines = lines[:header_idx + 1] + ins + lines[header_idx + 1:]
        return "".join(lines)

    # ── single spine: find *^ splits before data ─────────────────────────────
    if any(l.startswith("*staff") for l in lines):
        return content

    header_tokens = lines[header_idx].rstrip().split("\t")
    # If there are non-kern spines (e.g. **dynam), strip them and recurse.
    # Non-kern spines never split in these files, so they stay in the rightmost
    # positions throughout; stripping the last n_extra columns is safe.
    n_extra = len(header_tokens) - n_initial
    if n_extra > 0:
        new_lines = []
        for line in lines:
            raw = line.rstrip("\n\r")
            if not raw or raw.startswith("!!"):
                new_lines.append(line)
                continue
            tokens = raw.split("\t")
            # Count how many columns are currently active (kern + non-kern);
            # keep all but the rightmost n_extra (non-kern spines never split).
            kept = tokens[:len(tokens) - n_extra]
            new_lines.append("\t".join(kept) + "\n")
        return prepare_grand_staff("".join(new_lines))

    split_idxs = []
    spine_count = 1

    for i in range(header_idx + 1, len(lines)):
        raw = lines[i].rstrip("\n\r")
        if not raw or raw.startswith("!"):
            continue
        tokens = raw.split("\t")
        if all(t in ("*^", "*") for t in tokens):
            split_idxs.append(i)
            spine_count = sum(2 if t == "*^" else 1 for t in tokens)
        elif not raw.startswith("*") and not raw.startswith("=") and not raw.startswith("!"):
            break  # reached actual note data

    if not split_idxs or spine_count < 2:
        return content

    first_split = split_idxs[0]

    # If the 2-spine structure created by the first *^ collapses back to 1 spine
    # later (a line where every token is *v), the grand-staff conversion would
    # cause empty bars beyond that point. Skip conversion for such files — verovio
    # will render them as a single-staff voice-split piece.
    for i in range(first_split + 1, len(lines)):
        raw = lines[i].rstrip("\n\r")
        if not raw or raw.startswith("!"):
            continue
        tokens = raw.split("\t")
        if all(t == "*v" for t in tokens):
            return content  # full merge-back: 2-spine structure is temporary

    # Detect original clef (before first *^) to preserve instrument register
    orig_clef = None
    for i in range(header_idx + 1, first_split):
        raw = lines[i].rstrip("\n\r")
        if raw.startswith("*clef"):
            orig_clef = raw.split("\t")[0]
            break

    # ── build 2-spine grand-staff file ───────────────────────────────────────
    result = []

    # New header: 2 **kern spines + staff + clef
    # For F-clef instruments (cello, bass): both spines in bass clef;
    # right subspine (after *^) = higher voice → staff1 (top).
    # For G-clef or no clef (piano/WTC preludes): treble + bass as before.
    if orig_clef and 'F' in orig_clef:
        result.append("**kern\t**kern\n")
        result.append("*staff2\t*staff1\n")
        result.append(f"{orig_clef}\t{orig_clef}\n")
    else:
        result.append("**kern\t**kern\n")
        result.append("*staff1\t*staff2\n")
        result.append("*clefG2\t*clefF4\n")

    # Duplicate single-column header records before the first *^
    for i in range(header_idx + 1, first_split):
        raw = lines[i].rstrip("\n\r")
        if not raw:
            result.append("\n")
            continue
        if raw.startswith("!!"):
            result.append(lines[i])
            continue
        if raw.startswith("*clef"):
            continue  # already inserted above
        result.append(f"{raw}\t{raw}\n")

    # Drop first *^ (absorbed into the 2-spine header).
    # Keep all subsequent splits (inner voice splits within the treble spine).
    for k, idx in enumerate(split_idxs):
        if k == 0:
            continue
        result.append(lines[idx])

    # Copy everything from after the last split to end of file unchanged.
    # Exception: G-clef overrides on the bass spine (column 1) must stay *clefF4.
    bass_is_col1 = ('F' not in (orig_clef or ''))  # True for standard piano grand-staff
    for i in range(split_idxs[-1] + 1, len(lines)):
        raw = lines[i].rstrip("\n\r")
        if bass_is_col1 and raw.startswith("*") and not raw.startswith("**") and "\t" in raw:
            toks = raw.split("\t")
            if len(toks) == 2 and toks[1].startswith("*clef") and 'G' in toks[1]:
                toks[1] = "*clefF4"
                result.append("\t".join(toks) + "\n")
                continue
        result.append(lines[i])

    return "".join(result)


def _beam_groups_from_mei(mei_str):
    """
    Parse MEI and return {nid: beam_group_id (int)} for every note inside a <beam>.
    Notes in the same <beam> element share the same beam_group_id.
    Nested beams (e.g. inside tuplets) are treated independently.
    """
    import xml.etree.ElementTree as _ET
    _PFX = '{%s}' % _MEI_NS
    tree = _ET.fromstring(mei_str)
    beam_of = {}
    bid = 0
    for beam_el in tree.iter(_PFX + 'beam'):
        nids = [n.get(_XML_ID) for n in beam_el
                if n.tag.split('}')[-1] == 'note' and n.get(_XML_ID)
                and not n.get('grace')]
        if len(nids) >= 2:
            for nid in nids:
                if nid:
                    beam_of[nid] = bid
            bid += 1
    return beam_of


def _mini_staff_svg(notes_info, beam_of=None):
    """
    Draw a tiny SVG staff with proper durations: beams, flags, dots, stems.
    notes_info: [(pname_lower, oct_int, dur_q, midi_val, nid), ...]
    beam_of: optional {nid: beam_group_id} from _beam_groups_from_mei
    """
    if not notes_info:
        return ''
    _DS = {'c': 0, 'd': 1, 'e': 2, 'f': 3, 'g': 4, 'a': 5, 'b': 6}
    _CH = {'c': 0, 'd': 2, 'e': 4, 'f': 5, 'g': 7, 'a': 9, 'b': 11}

    def dp(p, o):
        return o * 7 + _DS.get(p, 0)

    def flag_count(dq):
        """Number of flags/beams: 0=quarter+, 1=eighth, 2=sixteenth, 3=32nd.
        Triplets are unnormalised: triplet-8th → 1 flag, triplet-16th → 2 flags."""
        # Detect triplet: dq*3 is a power of 2
        x = dq * 3
        d = x / 2 if any(abs(x - 2**p) < 0.02 for p in range(-4, 5)) else dq
        if d >= 1.0:   return 0
        if d >= 0.5:   return 1
        if d >= 0.25:  return 2
        return 3

    def is_dotted(dq):
        return abs(dq / 1.5 * 8 - round(dq / 1.5 * 8)) < 0.02 and abs(dq - round(dq)) > 0.1

    def is_triplet(dq):
        x = dq * 3
        return any(abs(x - 2**p) < 0.02 for p in range(-3, 4))

    avg   = sum(dp(p, o) for p, o, *_ in notes_info) / len(notes_info)
    treble = avg >= 26
    bot_d  = 30 if treble else 18   # E4 / G2
    top_d  = bot_d + 8
    mid_d  = bot_d + 4              # middle line

    LS    = 4;    HLS   = 2.0
    HR    = 3.0;  VR    = 2.0
    STEM  = 14
    CLEF_W = 14;  NSP = 16
    PL = 3;       PR  = 5
    BEAM_W = 2.2; BEAM_GAP = 3.0
    FLAG_W = 5;   FLAG_H = 4

    n      = len(notes_info)
    all_d  = [dp(p, o) for p, o, *_ in notes_info]
    flags  = [flag_count(t[2]) for t in notes_info]

    extra_top = max(0, int((max(all_d) - top_d) * HLS) + 6) if max(all_d) > top_d else 0
    extra_bot = max(0, int((bot_d - min(all_d)) * HLS) + 5) if min(all_d) < bot_d else 0
    PT   = 10 + extra_top
    PB   = 5  + extra_bot
    SBOT = PT + 4 * LS
    W    = PL + CLEF_W + n * NSP + PR
    H    = PT + 4 * LS + PB

    # ── note y positions ──────────────────────────────────────────────────────
    note_ys = [SBOT - (dp(p, o) - bot_d) * HLS for p, o, *_ in notes_info]
    note_xs = [PL + CLEF_W + j * NSP + NSP // 2 for j in range(n)]
    mid_y   = SBOT - (mid_d - bot_d) * HLS

    # ── beam groups ───────────────────────────────────────────────────────────
    # Each group: {'j0': int, 'j1': int, 'fc': int, 'dir': str}
    beam_groups = []
    if beam_of is not None and len(notes_info[0]) >= 5:
        # Build groups from MEI beam membership of consecutive notes
        j = 0
        while j < n:
            nid = notes_info[j][4]
            bid = beam_of.get(nid)
            if bid is not None:
                k = j + 1
                while k < n and len(notes_info[k]) >= 5 and beam_of.get(notes_info[k][4]) == bid:
                    k += 1
                if k - j >= 2:
                    fc = min(flag_count(notes_info[i][2]) for i in range(j, k))
                    if fc >= 1:
                        beam_groups.append({'j0': j, 'j1': k - 1, 'fc': fc})
                        j = k
                        continue
            j += 1
    # Fallback: beam all if same flag count ≥ 1
    if not beam_groups and n >= 2 and min(flags) >= 1 and len(set(flags)) == 1:
        beam_groups.append({'j0': 0, 'j1': n - 1, 'fc': flags[0]})

    beamed = [False] * n
    for bg in beam_groups:
        for j in range(bg['j0'], bg['j1'] + 1):
            beamed[j] = True

    # ── stem directions ───────────────────────────────────────────────────────
    dirs = [None] * n
    for bg in beam_groups:
        ys_g = [note_ys[j] for j in range(bg['j0'], bg['j1'] + 1)]
        bdir = 'up' if sum(1 for y in ys_g if y >= mid_y) >= len(ys_g) / 2 else 'down'
        bg['dir'] = bdir
        for j in range(bg['j0'], bg['j1'] + 1):
            dirs[j] = bdir
    for j in range(n):
        if dirs[j] is None:
            dirs[j] = 'up' if note_ys[j] >= mid_y else 'down'

    # stem x and raw tip y
    stem_xs = [(note_xs[j] + HR - 0.5 if dirs[j] == 'up' else note_xs[j] - HR + 0.5)
               for j in range(n)]
    stem_ys = [(note_ys[j] - STEM if dirs[j] == 'up' else note_ys[j] + STEM)
               for j in range(n)]

    # Level/slant each beam group
    for bg in beam_groups:
        j0, j1, bdir = bg['j0'], bg['j1'], bg['dir']
        y0, yn = stem_ys[j0], stem_ys[j1]
        x0, xn = stem_xs[j0], stem_xs[j1]
        for j in range(j0, j1 + 1):
            t = (stem_xs[j] - x0) / (xn - x0) if xn != x0 else 0
            target = y0 + t * (yn - y0)
            if bdir == 'up':
                stem_ys[j] = min(target, note_ys[j] - STEM)
            else:
                stem_ys[j] = max(target, note_ys[j] + STEM)

    # ── SVG output ────────────────────────────────────────────────────────────
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
           f'style="display:inline-block;vertical-align:middle;flex-shrink:0">']

    # staff lines
    x1 = PL + CLEF_W - 2;  x2 = W - PR
    for i in range(5):
        y = SBOT - i * LS
        out.append(f'<line x1="{x1}" y1="{y}" x2="{x2}" y2="{y}" '
                   f'stroke="#666" stroke-width="0.6"/>')

    # clef
    cc  = '\U0001D11E' if treble else '\U0001D122'
    cfs = LS * 5 if treble else LS * 3
    cy0 = SBOT + (1 if treble else 0)
    out.append(f'<text x="{PL}" y="{cy0}" font-size="{cfs}" '
               f'font-family="serif" fill="#555">{cc}</text>')

    # ── beams (drawn before note heads) ──────────────────────────────────────
    # Beams pack from stem tip TOWARD the note head:
    #   stems UP   → beams go DOWN from tip (y increases)  → offset = +bl*BEAM_GAP
    #   stems DOWN → beams go UP from tip  (y decreases)   → offset = -bl*BEAM_GAP
    # In both cases offset = bl * BEAM_GAP * sign  (sign=+1 UP, -1 DOWN),
    # and beam_y = stem_tip + offset.

    def _beam_line(xs, ys, xe, ye):
        return (f'<line x1="{xs:.1f}" y1="{ys:.1f}" x2="{xe:.1f}" y2="{ye:.1f}" '
                f'stroke="#555" stroke-width="{BEAM_W:.1f}"/>')

    for bg in beam_groups:
        j0, j1, fc, bdir = bg['j0'], bg['j1'], bg['fc'], bg['dir']
        sign = 1 if bdir == 'up' else -1   # +1 = beams go downward from tip

        def _by(tip_y, bl):
            return tip_y + bl * BEAM_GAP * sign

        # Full beams at levels 0..fc-1 (span whole group)
        for bl in range(fc):
            out.append(_beam_line(stem_xs[j0], _by(stem_ys[j0], bl),
                                  stem_xs[j1], _by(stem_ys[j1], bl)))

        # Partial / extra beams for notes with more flags than group minimum
        max_fc = max(flags[jj] for jj in range(j0, j1 + 1))
        for bl in range(fc, max_fc):
            jj = j0
            while jj <= j1:
                if flags[jj] > bl:
                    kk = jj + 1
                    while kk <= j1 and flags[kk] > bl:
                        kk += 1
                    if kk - jj >= 2:
                        out.append(_beam_line(stem_xs[jj], _by(stem_ys[jj], bl),
                                              stem_xs[kk - 1], _by(stem_ys[kk - 1], bl)))
                    else:
                        # partial beam toward adjacent note
                        pdir = 1 if jj == j0 else -1   # right for first, left otherwise
                        xe = stem_xs[jj] + pdir * NSP * 0.4
                        # y on the slope of the beam
                        if stem_xs[j1] != stem_xs[j0]:
                            t  = (stem_xs[jj] - stem_xs[j0]) / (stem_xs[j1] - stem_xs[j0])
                            ty = stem_ys[j0] + t * (stem_ys[j1] - stem_ys[j0])
                        else:
                            ty = stem_ys[jj]
                        out.append(_beam_line(stem_xs[jj], _by(ty, bl), xe, _by(ty, bl)))
                    jj = kk
                else:
                    jj += 1

        # triplet "3" label — placed outside the beam group (away from note heads)
        if is_triplet(notes_info[j0][2]):
            # for UP: above stem tip (y smaller); for DOWN: below stem tip (y larger)
            br_y = stem_ys[j0] - sign * 5
            mid_x = (stem_xs[j0] + stem_xs[j1]) / 2
            out.append(f'<text x="{mid_x:.1f}" y="{br_y:.1f}" font-size="6" '
                       f'text-anchor="middle" font-family="sans-serif" fill="#666">3</text>')

    # ── notes ─────────────────────────────────────────────────────────────────
    for j, note_t in enumerate(notes_info):
        pn, oi, dq, mv = note_t[0], note_t[1], note_t[2], note_t[3]
        cx  = note_xs[j]
        cy  = note_ys[j]
        d_v = dp(pn, oi)

        # accidental
        nat = (oi + 1) * 12 + _CH.get(pn, 0)
        acc = mv - nat
        if acc:
            ac = '\u266f' if acc > 0 else '\u266d'
            out.append(f'<text x="{cx - 5}" y="{cy + 2:.1f}" font-size="7" '
                       f'font-family="serif" fill="#555">{ac}</text>')

        # note head
        filled = dq < 2.0
        fill   = '#555' if filled else 'white'
        out.append(f'<ellipse cx="{cx}" cy="{cy:.1f}" rx="{HR}" ry="{VR}" '
                   f'fill="{fill}" stroke="#555" stroke-width="0.7" '
                   f'transform="rotate(-15,{cx},{cy:.1f})"/>')

        # augmentation dot
        if is_dotted(dq):
            out.append(f'<circle cx="{cx + HR + 2:.1f}" cy="{cy - 0.5:.1f}" '
                       f'r="1" fill="#555"/>')

        # stem
        if dq < 4.0:
            sx = stem_xs[j]; sy = stem_ys[j]
            out.append(f'<line x1="{sx:.1f}" y1="{cy:.1f}" x2="{sx:.1f}" y2="{sy:.1f}" '
                       f'stroke="#555" stroke-width="0.7"/>')

            # individual flags (when not beamed)
            if not beamed[j] and flags[j] >= 1:
                for fi in range(flags[j]):
                    fy = sy + fi * (FLAG_H + 1) * (1 if dirs[j] == 'up' else -1)
                    if dirs[j] == 'up':
                        out.append(f'<path d="M{sx:.1f},{fy:.1f} '
                                   f'C{sx+FLAG_W*0.7:.1f},{fy:.1f} '
                                   f'{sx+FLAG_W:.1f},{fy+FLAG_H*0.5:.1f} '
                                   f'{sx+FLAG_W*0.8:.1f},{fy+FLAG_H:.1f}" '
                                   f'stroke="#555" stroke-width="0.8" fill="none"/>')
                    else:
                        out.append(f'<path d="M{sx:.1f},{fy:.1f} '
                                   f'C{sx+FLAG_W*0.7:.1f},{fy:.1f} '
                                   f'{sx+FLAG_W:.1f},{fy-FLAG_H*0.5:.1f} '
                                   f'{sx+FLAG_W*0.8:.1f},{fy-FLAG_H:.1f}" '
                                   f'stroke="#555" stroke-width="0.8" fill="none"/>')

        # ledger lines below staff
        if d_v < bot_d:
            for ld in range(bot_d - 2, d_v - 1, -2):
                ly = SBOT + (bot_d - ld) * HLS
                out.append(f'<line x1="{cx-HR-1:.1f}" y1="{ly:.1f}" '
                           f'x2="{cx+HR+1:.1f}" y2="{ly:.1f}" '
                           f'stroke="#555" stroke-width="0.6"/>')

        # ledger lines above staff
        if d_v > top_d:
            for ld in range(top_d + 2, d_v + 2, 2):
                ly = SBOT - (ld - bot_d) * HLS
                out.append(f'<line x1="{cx-HR-1:.1f}" y1="{ly:.1f}" '
                           f'x2="{cx+HR+1:.1f}" y2="{ly:.1f}" '
                           f'stroke="#555" stroke-width="0.6"/>')

    out.append('</svg>')
    return ''.join(out)


_PNAME_SEMI   = {'c': 0, 'd': 2, 'e': 4, 'f': 5, 'g': 7, 'a': 9, 'b': 11}
_ACCID_SEMI   = {'s': 1, 'ss': 2, 'x': 2, 'f': -1, 'ff': -2, 'n': 0}
# Diatonic step helpers (for MusicXML transposition)
_STEP_IDX = {'c': 0, 'd': 1, 'e': 2, 'f': 3, 'g': 4, 'a': 5, 'b': 6}
_IDX_STEP = ['c', 'd', 'e', 'f', 'g', 'a', 'b']
# Major root letter for each key signature (determines diatonic step offset)
_SIG_TO_ROOT_LETTER = {
    '0': 'c', '1s': 'g', '2s': 'd', '3s': 'a', '4s': 'e', '5s': 'b', '6s': 'f', '7s': 'c',
    '1f': 'f', '2f': 'b', '3f': 'e', '4f': 'a', '5f': 'd', '6f': 'g', '7f': 'c',
}
# MIDI class → (pname, accid or None); sharp and flat variants
_SHARP_SPELLS = [
    ('c', None), ('c', 's'), ('d', None), ('d', 's'), ('e', None),
    ('f', None), ('f', 's'), ('g', None), ('g', 's'), ('a', None), ('a', 's'), ('b', None),
]
_FLAT_SPELLS = [
    ('c', None), ('d', 'f'), ('d', None), ('e', 'f'), ('e', None),
    ('f', None), ('g', 'f'), ('g', None), ('a', 'f'), ('a', None), ('b', 'f'), ('b', None),
]
# key-sig string → MIDI class of the corresponding major-key root
_SIG_TO_ROOT = {
    '0': 0, '1s': 7, '2s': 2, '3s': 9, '4s': 4, '5s': 11, '6s': 6, '7s': 1,
    '1f': 5, '2f': 10, '3f': 3, '4f': 8, '5f': 1, '6f': 6, '7f': 11,
}
# major-key root MIDI class → preferred key-sig string (sharp / flat)
_ROOT_TO_SIG_SHARP = {0: '0', 7: '1s', 2: '2s', 9: '3s', 4: '4s', 11: '5s', 6: '6s', 1: '7s'}
_ROOT_TO_SIG_FLAT  = {0: '0', 5: '1f', 10: '2f', 3: '3f', 8: '4f', 1: '5f', 6: '6f', 11: '7f'}
# key-sig string → {pname: accid_type} for each pitch altered by the key signature
_KEY_ACCS = {
    '0':  {},
    '1s': {'f': 's'},
    '2s': {'f': 's', 'c': 's'},
    '3s': {'f': 's', 'c': 's', 'g': 's'},
    '4s': {'f': 's', 'c': 's', 'g': 's', 'd': 's'},
    '5s': {'f': 's', 'c': 's', 'g': 's', 'd': 's', 'a': 's'},
    '6s': {'f': 's', 'c': 's', 'g': 's', 'd': 's', 'a': 's', 'e': 's'},
    '7s': {'f': 's', 'c': 's', 'g': 's', 'd': 's', 'a': 's', 'e': 's', 'b': 's'},
    '1f': {'b': 'f'},
    '2f': {'b': 'f', 'e': 'f'},
    '3f': {'b': 'f', 'e': 'f', 'a': 'f'},
    '4f': {'b': 'f', 'e': 'f', 'a': 'f', 'd': 'f'},
    '5f': {'b': 'f', 'e': 'f', 'a': 'f', 'd': 'f', 'g': 'f'},
    '6f': {'b': 'f', 'e': 'f', 'a': 'f', 'd': 'f', 'g': 'f', 'c': 'f'},
    '7f': {'b': 'f', 'e': 'f', 'a': 'f', 'd': 'f', 'g': 'f', 'c': 'f', 'f': 'f'},
}


# Display-only cross-staff patches for kern files whose voice runs far outside its staff.
# {path substring: [(first measure, last measure, home staff, layer, display staff)]}
# The notes stay in their layer (voice analysis is unchanged); only note@staff is set, so verovio draws them
# on the other staff (cross-staff notation).
_CROSS_STAFF_PATCHES = {
    # 3rd voice (16ths, down to C3) is written in the bass staff in bars 5-7
    'wtc1p07_es_dur': [(5, 7, 1, 3, 2)],
}


def _apply_cross_staff(mei_str: str, patches) -> str:
    def _fix_layer(m, tgt):
        body = re.sub(r'<(note|rest|chord)\b(?![^>]*\bstaff=)', r'<\1 staff="%d"' % tgt, m.group(2))
        return m.group(1) + body + m.group(3)

    def _fix_measure(m):
        n = int(re.search(r'\bn="(\d+)"', m.group(1)).group(1))
        body = m.group(2)
        for (m0, m1, sn, ln, tgt) in patches:
            if not (m0 <= n <= m1):
                continue
            def _fix_staff(ms, ln=ln, tgt=tgt):
                inner = re.sub(r'(<layer\b[^>]*\bn="%d"[^>]*>)(.*?)(</layer>)' % ln,
                               lambda mm: _fix_layer(mm, tgt), ms.group(2), flags=re.S)
                return ms.group(1) + inner + ms.group(3)
            body = re.sub(r'(<staff\b[^>]*\bn="%d"[^>]*>)(.*?)(</staff>)' % sn, _fix_staff, body, flags=re.S)
        return m.group(1) + body + m.group(3)

    return re.sub(r'(<measure\b[^>]*\bn="\d+"[^>]*>)(.*?)(</measure>)', _fix_measure, mei_str, flags=re.S)


def _transpose_mei_pitches(mei_str: str, semitones: int) -> str:
    """Shift every note in an MEI string by `semitones` chromatic semitones.
    Updates the key signature and sets accid / accid.ges correctly."""
    if not semitones:
        return mei_str
    import xml.etree.ElementTree as ET
    MEI_NS = 'http://www.music-encoding.org/ns/mei'
    # Register namespaces BEFORE parsing so ET.tostring re-uses the original prefixes
    ET.register_namespace('', MEI_NS)
    ET.register_namespace('xlink', 'http://www.w3.org/1999/xlink')
    try:
        root = ET.fromstring(mei_str)
    except ET.ParseError:
        return mei_str

    # --- find old key sig (first keySig element, then scoreDef key.sig) ---
    old_sig = '0'
    for el in root.iter(f'{{{MEI_NS}}}keySig'):
        sig = el.get('sig', '')
        if sig:
            old_sig = sig
            break
    if old_sig == '0':
        for el in root.iter(f'{{{MEI_NS}}}scoreDef'):
            sig = el.get('key.sig', '')
            if sig:
                old_sig = sig
                break

    # --- compute new key sig ---
    old_root = _SIG_TO_ROOT.get(old_sig, 0)
    new_root = (old_root + semitones) % 12
    new_sig_s = _ROOT_TO_SIG_SHARP.get(new_root)
    new_sig_f = _ROOT_TO_SIG_FLAT.get(new_root)
    if new_sig_s is None and new_sig_f is None:
        new_sig = '0'
    elif new_sig_s is None:
        new_sig = new_sig_f
    elif new_sig_f is None:
        new_sig = new_sig_s
    else:
        # Prefer simpler key (fewer accidentals); if tied (F#/Gb = 6 each), keep direction
        n_s = len(_KEY_ACCS.get(new_sig_s, {}))
        n_f = len(_KEY_ACCS.get(new_sig_f, {}))
        if n_s < n_f:
            new_sig = new_sig_s
        elif n_f < n_s:
            new_sig = new_sig_f
        else:
            new_sig = new_sig_f if 'f' in old_sig else new_sig_s

    new_key_accs = _KEY_ACCS.get(new_sig, {})

    # Diatonic offset: same algorithm as MusicXML path — preserves step-name
    # relationships so f## and g# stay on different letters after transposition.
    old_root_letter = _SIG_TO_ROOT_LETTER.get(old_sig, 'c')
    new_root_letter = _SIG_TO_ROOT_LETTER.get(new_sig, 'c')
    diatonic_offset = (_STEP_IDX[new_root_letter] - _STEP_IDX[old_root_letter]) % 7

    # accid value (int) → MEI accid string ('x' = double sharp, matches verovio output)
    _IVAL_TO_ACCID = {1: 's', -1: 'f', 2: 'x', -2: 'ff'}

    # --- update all keySig and scoreDef key.sig attributes ---
    for el in root.iter(f'{{{MEI_NS}}}keySig'):
        if 'sig' in el.attrib:
            el.set('sig', new_sig)
    for el in root.iter(f'{{{MEI_NS}}}scoreDef'):
        if 'key.sig' in el.attrib:
            el.set('key.sig', new_sig)

    # --- transpose every note, tracking within-bar accidentals per staff ---
    # For kern→MEI, verovio always sets accid.ges for key-sig notes (e.g. Bb→accid.ges='f')
    # and accid='n' for written naturals; notes with no attrs are within-bar naturals.
    #
    # bar_accs[staff_n][pname] = alter_val (int): the last *written* accidental seen
    # for this pitch letter in the current measure on this staff.  Resets each measure.
    # This lets us add a natural sign when a plain-natural note follows an in-bar sharp.
    for msr in root.iter(f'{{{MEI_NS}}}measure'):
        bar_accs: dict = {}   # staff_n (str) → {pname: alter_val}
        for staff_el in msr.iter(f'{{{MEI_NS}}}staff'):
            staff_n = staff_el.get('n', '1')
            bar_accs.setdefault(staff_n, {})
            for note in staff_el.iter(f'{{{MEI_NS}}}note'):
                pname = note.get('pname', '').lower()
                if pname not in _PNAME_SEMI:
                    continue
                oct_n   = int(note.get('oct', '4'))
                acc_ges = note.get('accid.ges', '') or ''
                acc_wr  = note.get('accid', '')     or ''
                # Also check child <accid> element (verovio sometimes writes both attr and child)
                if not acc_ges and not acc_wr:
                    child_a = note.find(f'{{{MEI_NS}}}accid')
                    if child_a is not None:
                        child_acc_ges = child_a.get('accid.ges', '') or ''
                        child_acc_wr  = child_a.get('accid', '')     or ''
                        acc_ges = child_acc_ges
                        acc_wr  = child_acc_wr
                acc_val = _ACCID_SEMI.get(acc_ges, _ACCID_SEMI.get(acc_wr, 0))
                midi    = (oct_n + 1) * 12 + _PNAME_SEMI[pname] + acc_val + semitones

                # Diatonic step preservation: advance step letter by diatonic_offset
                new_pname = _IDX_STEP[(_STEP_IDX[pname] + diatonic_offset) % 7]
                # Chromatic accidental from remainder
                raw_alter     = (midi % 12) - _PNAME_SEMI[new_pname]
                new_alter_val = ((raw_alter + 6) % 12) - 6   # normalise to –2..+2
                # Octave must be computed AFTER new_alter_val: B#4 = midi 72 = oct 4,
                # but midi//12-1 = 5 (chromatic C5). Use: (midi - semi - alter)//12 - 1.
                new_oct = (midi - _PNAME_SEMI[new_pname] - new_alter_val) // 12 - 1

                note.set('pname', new_pname)
                note.set('oct',   str(new_oct))
                # Clear both accidental attributes AND any child <accid> elements
                for attr in ('accid.ges', 'accid'):
                    if attr in note.attrib:
                        del note.attrib[attr]
                for child_a in note.findall(f'{{{MEI_NS}}}accid'):
                    note.remove(child_a)

                # Determine accidental based on key sig context
                new_accid_type = _IVAL_TO_ACCID.get(new_alter_val)  # 's','f','x','ff' or None
                if new_accid_type and new_key_accs.get(new_pname) == new_accid_type:
                    note.set('accid.ges', new_accid_type)  # key-implied → gestural only
                elif new_accid_type:
                    note.set('accid', new_accid_type)      # chromatic → written accidental
                    bar_accs[staff_n][new_pname] = new_alter_val
                elif new_pname in new_key_accs:
                    note.set('accid', 'n')                 # cancels key sig → written natural
                    bar_accs[staff_n][new_pname] = 0
                else:
                    # Plain natural: check if within-bar context requires a natural sign
                    prev = bar_accs[staff_n].get(new_pname)
                    if prev is not None and prev != 0:
                        note.set('accid', 'n')             # cancels in-bar sharp/flat
                        bar_accs[staff_n][new_pname] = 0

    return ET.tostring(root, encoding='unicode')


def _transpose_musicxml_pitches(content: str, semitones: int) -> str:
    """Transpose MusicXML by `semitones` chromatic semitones using diatonic interval
    preservation: each note's step letter advances by the same diatonic interval as
    the key change, so Ab→Bb (not A#) when transposing by a major 2nd."""
    if not semitones:
        return content
    import xml.etree.ElementTree as ET
    _STEP_SEMI_U = {'C': 0, 'D': 2, 'E': 4, 'F': 5, 'G': 7, 'A': 9, 'B': 11}
    _ACCID_BEFORE = {'time-modification', 'stem', 'notehead', 'notehead-text',
                     'staff', 'beam', 'notations', 'lyric', 'play'}
    _ALTER_TO_MXL  = {1: 'sharp', -1: 'flat', 2: 'double-sharp', -2: 'flat-flat'}
    _ALTER_TO_ACCID = {1: 's', -1: 'f', 2: 'ss', -2: 'ff'}
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return content

    # --- find old key sig from first <key><fifths> ---
    old_sig = '0'
    for key_el in root.iter('key'):
        try:
            f = int(key_el.findtext('fifths') or 0)
        except ValueError:
            f = 0
        old_sig = f'{f}s' if f > 0 else f'{-f}f' if f < 0 else '0'
        break

    # --- compute new key sig ---
    old_root  = _SIG_TO_ROOT.get(old_sig, 0)
    new_root  = (old_root + semitones) % 12
    new_sig_s = _ROOT_TO_SIG_SHARP.get(new_root)
    new_sig_f = _ROOT_TO_SIG_FLAT.get(new_root)
    if new_sig_s is None and new_sig_f is None:
        new_sig = '0'
    elif new_sig_s is None:
        new_sig = new_sig_f
    elif new_sig_f is None:
        new_sig = new_sig_s
    else:
        # Prefer simpler key (fewer accidentals); if tied (F#/Gb = 6 each), keep direction
        n_s = len(_KEY_ACCS.get(new_sig_s, {}))
        n_f = len(_KEY_ACCS.get(new_sig_f, {}))
        if n_s < n_f:
            new_sig = new_sig_s
        elif n_f < n_s:
            new_sig = new_sig_f
        else:
            new_sig = new_sig_f if 'f' in old_sig else new_sig_s

    new_key_accs = _KEY_ACCS.get(new_sig, {})
    new_fifths   = (int(new_sig[:-1]) if 's' in new_sig
                    else -int(new_sig[:-1]) if 'f' in new_sig else 0)

    # Diatonic offset: how many letter-name steps the transposition spans.
    # Derived from the major-root letter of old vs new key sig.
    old_root_letter = _SIG_TO_ROOT_LETTER.get(old_sig, 'c')
    new_root_letter = _SIG_TO_ROOT_LETTER.get(new_sig, 'c')
    diatonic_offset = (_STEP_IDX[new_root_letter] - _STEP_IDX[old_root_letter]) % 7

    # --- update all <key><fifths> elements ---
    for key_el in root.iter('key'):
        fifths_el = key_el.find('fifths')
        if fifths_el is not None:
            fifths_el.text = str(new_fifths)

    # --- transpose every <note><pitch> and update <accidental> ---
    # Notes are visited measure by measure in time order (voices interleaved) so that a note which
    # cancels an accidental written earlier in the same bar gets its natural/sharp/flat sign.
    def _notes_in_time_order():
        seen = set()
        for part in root.iter('part'):
            for meas in part.iter('measure'):
                pos = 0
                last_on = 0
                items = []
                for ch in meas:
                    tag = ch.tag.split('}')[-1]
                    if tag == 'note':
                        try:
                            d = int(float(ch.findtext('duration') or 0))
                        except ValueError:
                            d = 0
                        if ch.find('chord') is not None:
                            on = last_on
                        else:
                            on = pos
                            last_on = on
                            pos += d
                        items.append((on, len(items), ch))
                    elif tag in ('backup', 'forward'):
                        try:
                            d = int(float(ch.findtext('duration') or 0))
                        except ValueError:
                            d = 0
                        pos += d if tag == 'forward' else -d
                items.sort(key=lambda t: (t[0], t[1]))
                for _on, _i, n in items:
                    seen.add(id(n))
                    yield id(meas), n
        for n in root.iter('note'):
            if id(n) not in seen:
                yield None, n

    _bar_id = object()
    _bar_state = {}
    for _mid, note in _notes_in_time_order():
        if _mid != _bar_id:
            _bar_id = _mid
            _bar_state = {}
        pitch = note.find('pitch')
        if pitch is None:
            continue
        step     = (pitch.findtext('step') or 'C').upper()
        alter_el = pitch.find('alter')
        alter    = round(float(alter_el.text)) if (alter_el is not None and alter_el.text) else 0
        oct_n    = int(pitch.findtext('octave') or 4)

        # New MIDI
        midi      = (oct_n + 1) * 12 + _STEP_SEMI_U.get(step, 0) + alter + semitones

        # New step letter via diatonic interval (preserves G/Ab → A/Bb, not A/A#)
        new_step_idx = (_STEP_IDX[step.lower()] + diatonic_offset) % 7
        new_step     = _IDX_STEP[new_step_idx]          # e.g. 'b'

        # Accidental needed to match exact MIDI from the new step's natural pitch
        raw_alter    = (midi % 12) - _PNAME_SEMI[new_step]
        # Normalise to closest value in –2..+2 range
        new_alter_val = ((raw_alter + 6) % 12) - 6
        # Octave computed after alter: B#4 = midi 72, but midi//12-1 = 5 (chromatic C5).
        new_oct_n = (midi - _PNAME_SEMI[new_step] - new_alter_val) // 12 - 1

        # Update <step>
        step_el = pitch.find('step')
        if step_el is not None:
            step_el.text = new_step.upper()

        # Update <alter>
        if alter_el is not None:
            if new_alter_val != 0:
                alter_el.text = str(new_alter_val)
            else:
                pitch.remove(alter_el)
        elif new_alter_val != 0:
            oct_el   = pitch.find('octave')
            new_a_el = ET.Element('alter')
            new_a_el.text = str(new_alter_val)
            if oct_el is not None:
                pitch.insert(list(pitch).index(oct_el), new_a_el)
            else:
                pitch.append(new_a_el)

        # Update <octave>
        oct_el = pitch.find('octave')
        if oct_el is not None:
            oct_el.text = str(new_oct_n)

        # --- determine <accidental> display ---
        new_accid_type = _ALTER_TO_ACCID.get(new_alter_val)  # 's','f','ss','ff' or None
        if new_accid_type and new_key_accs.get(new_step) == new_accid_type:
            want = None                              # key-implied → no written accidental
        elif new_accid_type:
            want = _ALTER_TO_MXL[new_alter_val]     # chromatic → written sharp/flat
        elif new_step in new_key_accs:
            want = 'natural'                        # cancels key sig → written natural
        else:
            want = None                             # plain natural, nothing needed

        # An accidental written earlier in this bar (same staff, same step and octave) is still in
        # force: a note that differs from it needs its own sign (e.g. F-natural after F-sharp).
        _skey = (note.findtext('staff') or '1', new_step, new_oct_n)
        _key_alter = {'s': 1, 'f': -1}.get(new_key_accs.get(new_step), 0)
        _effective = _bar_state.get(_skey, _key_alter)
        if want is None and new_alter_val != _effective:
            want = _ALTER_TO_MXL.get(new_alter_val, 'natural')
        _bar_state[_skey] = new_alter_val

        old_accid = note.find('accidental')
        if old_accid is not None:
            note.remove(old_accid)
        if want is not None:
            new_accid = ET.Element('accidental')
            new_accid.text = want
            children = list(note)
            idx = len(children)
            for i, ch in enumerate(children):
                tag = ch.tag.split('}')[-1] if '}' in ch.tag else ch.tag
                if tag in _ACCID_BEFORE:
                    idx = i
                    break
            note.insert(idx, new_accid)

    result = ET.tostring(root, encoding='unicode')
    if content.lstrip().startswith('<?xml'):
        decl = content[:content.index('?>') + 2]
        result = decl + '\n' + result
    return result


def _show_hidden_key_signatures(content: str) -> str:
    """MusicXML: a <key print-object="no"> with sharps/flats makes verovio drop the key signature
    from every following system (several musedata conversions put it at bar 1 or mid-piece).
    Print such key signatures."""
    return re.sub(r'<key\s+print-object="no"\s*>(?=\s*<fifths>-?[1-9])', '<key>', content)


_NOTE_TAG_RE = re.compile(r'<note(?=[\s>/])([^>]*?)(/?)>')


_ACC_ALTER = {'sharp': 1, 'flat': -1, 'natural': 0, 'double-sharp': 2, 'flat-flat': -2, 'sharp-sharp': 2}
_ALTER_ACC = {1: 'sharp', -1: 'flat', 0: 'natural', 2: 'double-sharp', -2: 'flat-flat'}
_PIN_TOKEN_RE = re.compile(r'<measure\b[^>]*>|<fifths>(-?\d+)</fifths>|<note(?=[\s>/])[^>]*?>.*?</note>', re.S)


def _pin_hidden_accidentals(content: str) -> str:
    """MusicXML: verovio keeps an accidental in memory for the rest of the bar by note NAME only (any
    octave, any staff), so a note without <accidental> can come out altered by an earlier note of the
    other hand (E4 gets accid.ges="s" after an E# in the right hand). Transposition makes this common,
    and a tie whose two ends are read differently stays open (a long tie, or none). Give every note
    whose true <alter> differs from what verovio would infer a hidden copy of the true accidental
    (print-object="no")."""
    fifths = 0
    mem = {}
    out = []
    pos = 0
    for m in _PIN_TOKEN_RE.finditer(content):
        t = m.group(0)
        if t.startswith('<measure'):
            mem = {}
            continue
        if t.startswith('<fifths'):
            fifths = int(m.group(1))
            continue
        pm = re.search(r'<step>([A-G])</step>(?:\s*<alter>(-?\d+)(?:\.0+)?</alter>)?', t)
        if not pm:
            continue
        step, true_alter = pm.group(1), int(pm.group(2) or 0)
        am = re.search(r'<accidental[^>]*>([^<]*)</accidental>', t)
        if am:
            mem[step] = _ACC_ALTER.get(am.group(1).strip(), true_alter)
            continue
        if fifths > 0:
            key_alter = 1 if 'FCGDAEB'.index(step) < fifths else 0
        else:
            key_alter = -1 if 'BEADGCF'.index(step) < -fifths else 0
        if mem.get(step, key_alter) != true_alter and true_alter in _ALTER_ACC:
            tm = re.search(r'</type>(?:\s*<dot\s*/>)*', t)
            if tm:
                ws = re.search(r'(\s*)<type>', t)
                t2 = (t[:tm.end()] + (ws.group(1) if ws else '\n        ')
                      + f'<accidental print-object="no">{_ALTER_ACC[true_alter]}</accidental>' + t[tm.end():])
                out.append(content[pos:m.start()])
                out.append(t2)
                pos = m.end()
                mem[step] = true_alter
    out.append(content[pos:])
    return ''.join(out)


def _sync_tie_accidentals(content: str) -> str:
    """MusicXML: verovio decides which two notes a tie joins by their pitch INCLUDING the written
    <accidental>; if the tie-start carries one (e.g. a natural after a sharp earlier in the bar)
    and the tie-stop does not, the tie is not closed and is drawn bars later (or never).
    Give every such stop note a hidden copy (print-object="no") of the start note's accidental.
    Needed after transposition too, because that recomputes all accidentals from scratch."""
    pending = {}
    out = []
    pos = 0
    for m in _NOTE_TAG_RE.finditer(content):
        if m.start() < pos:
            continue
        end = content.find('</note>', m.end())
        if end < 0:
            break
        end += len('</note>')
        note = content[m.start():end]
        pm = re.search(r'<step>([A-G])</step>(?:\s*<alter>(-?\d+)(?:\.0+)?</alter>)?\s*<octave>(-?\d+)</octave>', note)
        if pm:
            key = (pm.group(1), pm.group(2) or '0', pm.group(3),
                   (re.search(r'<staff>(\d+)</staff>', note) or [None, '1'])[1],
                   (re.search(r'<voice>([^<]*)</voice>', note) or [None, ''])[1])
            am = re.search(r'<accidental[^>]*>([^<]*)</accidental>', note)
            if re.search(r'<tie\s[^>]*type="stop"', note) and key in pending:
                acc = pending.pop(key)
                if acc and not am:
                    t = re.search(r'</type>(?:\s*<dot\s*/>)*', note)
                    if t:
                        ws = re.search(r'(\s*)<type>', note)
                        note = (note[:t.end()] + (ws.group(1) if ws else '\n        ')
                                + f'<accidental print-object="no">{acc}</accidental>' + note[t.end():])
                        out.append(content[pos:m.start()])
                        out.append(note)
                        pos = end
            if re.search(r'<tie\s[^>]*type="start"', note):
                pending[key] = am.group(1) if am else ''
    out.append(content[pos:])
    return ''.join(out)


def _inject_note_ids(content: str) -> str:
    """MusicXML only: give every <note> the id "srcNNNNN" (N = 1-based position of the <note>
    element in the raw file). Verovio keeps it as xml:id, so a note clicked in the browser can be
    found again in the source file (see _edit_note_pitch). Must run on the raw text, before any
    preprocessing that could add/drop notes."""
    n = [0]

    def _sub(m):
        n[0] += 1
        attrs = re.sub(r'\s+id="[^"]*"', '', m.group(1))
        return f'<note id="src{n[0]:05d}"{attrs}{m.group(2)}>'
    return _NOTE_TAG_RE.sub(_sub, content)


_ED_STEPS = 'CDEFGAB'
_ED_SEMI = {'C': 0, 'D': 2, 'E': 4, 'F': 5, 'G': 7, 'A': 9, 'B': 11}
_ED_ACCID = {0: 'natural', 1: 'sharp', -1: 'flat', 2: 'double-sharp', -2: 'flat-flat'}


def _ed_key_alters(fifths: int) -> dict:
    d = {s: 0 for s in _ED_STEPS}
    for s in ('FCGDAEB'[:fifths] if fifths > 0 else 'BEADGCF'[:-fifths] if fifths < 0 else ''):
        d[s] = 1 if fifths > 0 else -1
    return d


def _ed_spell(midi: int, fifths: int):
    """(step, alter, octave) for a MIDI pitch: prefer the key signature's own spelling, then a natural,
    then sharps in sharp keys / flats in flat keys."""
    ka = _ed_key_alters(fifths)
    cands = []
    for step in _ED_STEPS:
        for alter in (-1, 0, 1):
            if (_ED_SEMI[step] + alter) % 12 == midi % 12:
                cands.append((step, alter, (midi - alter - _ED_SEMI[step]) // 12 - 1))
    cands.sort(key=lambda c: (c[1] != ka[c[0]], c[1] != 0, (c[1] > 0) != (fifths >= 0)))
    return cands[0]


def _ed_name(step, alter, octv):
    return f"{step}{ {0: '', 1: '#', -1: 'b', 2: '##', -2: 'bb'}.get(alter, '?') }{octv}"


def _ed_read_pitch(note_xml: str):
    m = re.search(r'<pitch>\s*<step>([A-G])</step>(?:\s*<alter>(-?\d+)(?:\.0+)?</alter>)?\s*<octave>(-?\d+)</octave>',
                  note_xml)
    if not m:
        return None
    return m.group(1), int(m.group(2) or 0), int(m.group(3))


def _edit_note_pitch(path: str, nid: str, semitones: int = 0, set_alter=None) -> dict:
    """Change one note of a MusicXML file (.xml/.mxl): shift it by `semitones` chromatic semitones, or
    (when `set_alter` is given: -2..2, 0 = natural) keep its step and octave and set that alteration.
    nid = "srcNNNNN" (see _inject_note_ids). Spelling follows the key signature; the <accidental>
    element is recomputed from the key signature and the earlier notes of the same bar and staff.
    Returns {"old": "F#4", "new": "F4"}. Raises ValueError on anything it cannot handle."""
    import zipfile as _zf
    mid = re.fullmatch(r'src(\d{5})', nid or '')
    if not mid:
        raise ValueError(f"bad note id {nid!r}")
    idx = int(mid.group(1))
    ext = path.rsplit('.', 1)[-1].lower()
    if ext not in ('xml', 'musicxml', 'mxl'):
        raise ValueError("only MusicXML files can be edited")
    items = None
    if ext == 'mxl':
        with _zf.ZipFile(path) as z:
            items = [(i, z.read(i.filename)) for i in z.infolist()]
        inner = next(i.filename for i, _d in items
                     if i.filename.lower().endswith(('.xml', '.musicxml')) and 'META' not in i.filename)
        raw = next(d for i, d in items if i.filename == inner)
    else:
        with open(path, 'rb') as f:
            raw = f.read()
    text = raw.decode('utf-8')

    notes = list(_NOTE_TAG_RE.finditer(text))
    if not 1 <= idx <= len(notes):
        raise ValueError("note not found in file")
    nm = notes[idx - 1]
    nend = text.index('</note>', nm.end()) + len('</note>')
    note = text[nm.start():nend]
    pit = _ed_read_pitch(note)
    if pit is None:
        raise ValueError("this note has no pitch (rest or unpitched)")
    step, alter, octv = pit
    old_midi = 12 * (octv + 1) + _ED_SEMI[step] + alter
    fifths_all = re.findall(r'<fifths>(-?\d+)</fifths>', text[:nm.start()])
    fifths = int(fifths_all[-1]) if fifths_all else 0
    if set_alter is not None:
        n_step, n_alter, n_oct = step, int(set_alter), octv
        if n_alter not in _ALTER_ACC:
            raise ValueError(f"bad alteration {set_alter!r}")
    else:
        n_step, n_alter, n_oct = _ed_spell(old_midi + semitones, fifths)

    # accidental state: earlier notes of the same bar and staff
    ms = text.rfind('<measure', 0, nm.start())
    staff = (re.search(r'<staff>(\d+)</staff>', note) or [None, '1'])[1]
    prev = {}
    for pm in _NOTE_TAG_RE.finditer(text, ms, nm.start()):
        pn = text[pm.start():text.index('</note>', pm.end())]
        pp = _ed_read_pitch(pn)
        if pp and ((re.search(r'<staff>(\d+)</staff>', pn) or [None, '1'])[1] == staff):
            prev[(pp[0], pp[2])] = pp[1]
    effective = prev.get((n_step, n_oct), _ed_key_alters(fifths)[n_step])

    # rebuild the pitch and accidental parts of the note text
    new = re.sub(r'<step>[A-G]</step>', f'<step>{n_step}</step>', note, count=1)
    new = re.sub(r'<octave>-?\d+</octave>', f'<octave>{n_oct}</octave>', new, count=1)
    new = re.sub(r'\s*<alter>[^<]*</alter>', '', new, count=1)
    if n_alter:
        ws = re.search(r'</step>(\s*)<', new).group(1)
        new = new.replace('</step>', f'</step>{ws}<alter>{n_alter}</alter>', 1)
    new = re.sub(r'\s*<accidental[^>]*>[^<]*</accidental>', '', new, count=1)
    if n_alter != effective:
        mt = re.search(r'</type>(?:\s*<dot\s*/>)*', new)
        if mt:
            ws = re.search(r'(\s*)<type>', new)
            new = new[:mt.end()] + (ws.group(1) if ws else '\n        ') + \
                  f'<accidental>{_ED_ACCID[n_alter]}</accidental>' + new[mt.end():]
    out = text[:nm.start()] + new + text[nend:]

    data = out.encode('utf-8')
    if ext == 'mxl':
        tmp = path + '.tmp'
        with _zf.ZipFile(tmp, 'w', _zf.ZIP_DEFLATED) as zz:
            for i, d in items:
                zz.writestr(i.filename, data if i.filename == inner else d)
        os.replace(tmp, path)
    else:
        with open(path, 'wb') as f:
            f.write(data)
    return {"old": _ed_name(step, alter, octv), "new": _ed_name(n_step, n_alter, n_oct)}


_EDIT_UNDO_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.edit_undo')
_edit_history = []          # [(file_path, backup_path), ...], newest last; lives while the app runs


def _edit_with_undo(path: str, nid: str, semitones: int = 0, alter=None) -> dict:
    """_edit_note_pitch + a backup copy of the file taken first (for /undo)."""
    import shutil
    os.makedirs(_EDIT_UNDO_DIR, exist_ok=True)
    bak = os.path.join(_EDIT_UNDO_DIR, f"{int(time.time() * 1000)}_{os.path.basename(path)}")
    shutil.copy2(path, bak)
    try:
        res = _edit_note_pitch(path, nid, semitones, alter)
    except Exception:
        os.remove(bak)
        raise
    _edit_history.append((path, bak))
    return res


def _undo_last_edit(path: str) -> str:
    """Restore the file from the newest backup made by _edit_with_undo. Returns a short message."""
    import shutil
    for i in range(len(_edit_history) - 1, -1, -1):
        fp, bak = _edit_history[i]
        if fp == path:
            shutil.copy2(bak, fp)
            os.remove(bak)
            del _edit_history[i]
            return f"undone ({len(_edit_history)} older edits left in history)"
    raise ValueError("nothing to undo for this file")


def render_score(path: str, version: str = "1", transpose_semitones: int = 0) -> tuple:
    """Returns (html, n_pages, version). Raises RuntimeError on failure."""
    check_file(path)
    _basename_pre = os.path.basename(path)
    _has_tsd = _basename_pre in _TSD_DATA or _basename_pre in _TSD_GEN_4 or _basename_pre in _TSD_GEN_8
    _vtk.setOptions({
        "pageWidth":        2800,
        "adjustPageHeight": True,
        "scale":            35,
        "font":             "Leipzig",
        "spacingSystem":    16 if _has_tsd else 8,
    })
    ext = path.rsplit('.', 1)[-1].lower()
    try:
        if ext == 'mxl':
            import zipfile as _zf
            with _zf.ZipFile(path) as z:
                xml_name = next(n for n in z.namelist()
                                if n.lower().endswith(('.xml', '.musicxml')) and 'META' not in n)
                raw = z.read(xml_name)
                if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
                    content = raw.decode('utf-16')
                elif raw[:3] == b'\xef\xbb\xbf':
                    content = raw.decode('utf-8-sig')
                else:
                    content = raw.decode('utf-8', errors='replace')
        else:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        if ext == 'krn':
            content = prepare_grand_staff(content)
            content = add_beam_markers(content)
        elif ext in ('xml', 'musicxml', 'mxl'):
            content = _inject_note_ids(content)
            content = _show_hidden_key_signatures(content)
            content = _fix_missing_divisions(content)
            content = _fix_beam_groups(content)
            content = _fix_missing_tuplet_markers(content)
            content = _strip_new_system_hints(content)
            content = _strip_excess_metronome_marks(content)
            content = _trim_padding_rests(content)
            content = _fix_implicit_pickup_measures(content)
            content = _fix_musicxml_voice_order(content)
            content = _fix_backward_repeat_on_left(content)
            content = _fix_section_pickup_bars(content)
            content = _strip_redundant_time_sigs(content)
            content = _renumber_measures_from_one(content)
            content = _fix_missing_initial_clefs(content)
            # For MusicXML, transpose before loading: <alter> gives exact pitch,
            # unlike MEI where key-sig notes have no accid.ges.
            if transpose_semitones:
                content = _transpose_musicxml_pitches(content, transpose_semitones)
            content = _pin_hidden_accidentals(content)
            content = _sync_tie_accidentals(content)
        ok = _vtk.loadData(content)
        if not ok:
            raise RuntimeError("verovio could not parse this file")
    except Exception as e:
        raise RuntimeError(f"Parse error: {e}")

    n_pages = _vtk.getPageCount()

    # Verovio 6.1.0 bug: MusicXML notes with both <tie type="stop"/> and
    # <tie type="start"/> (middle of a 3-note tie chain) produce a self-referential
    # MEI <tie startid="#X" endid="#X"/> which can cause a segfault during rendering.
    # Fix: strip self-ties from MEI and reload.
    if ext in ('xml', 'musicxml', 'mxl'):
        _mei_raw = _vtk.getMEI()
        _n_self = len(re.findall(
            r'<tie\s[^>]*startid="(#?[^"]+)"[^>]*endid="\1"[^>]*/>', _mei_raw))
        if _n_self:
            _mei_fixed = re.sub(
                r'<tie\s[^>]*startid="(#?[^"]+)"[^>]*endid="\1"[^>]*/>', '', _mei_raw)
            _vtk.loadData(_mei_fixed)
            n_pages = _vtk.getPageCount()

    # display-only cross-staff patches (see _CROSS_STAFF_PATCHES)
    if ext == 'krn':
        _pl = str(path).lower().replace('\\', '/')
        _patch = next((v for k, v in _CROSS_STAFF_PATCHES.items() if k in _pl), None)
        if _patch:
            _vtk.loadData(_apply_cross_staff(_vtk.getMEI(), _patch))
            n_pages = _vtk.getPageCount()

    # apply chromatic transposition for kern files via MEI post-processing
    # (verovio explicitly sets accid.ges for key-sig notes in kern→MEI)
    if transpose_semitones and ext == 'krn':
        _mei_raw = _vtk.getMEI()
        _mei_t   = _transpose_mei_pitches(_mei_raw, transpose_semitones)
        _vtk.loadData(_mei_t)
        n_pages = _vtk.getPageCount()

    svgs = [_vtk.renderToSVG(p) for p in range(1, n_pages + 1)]
    pages = "\n".join(f'<div style="margin-bottom:24px">{s}</div>' for s in svgs)

    # ── motif analysis ────────────────────────────────────────────────────────
    mei_str = _vtk.getMEI()
    # Per-file beat_dur_q override
    _path_lower = str(path).lower().replace('\\', '/')
    _beat_override = next(
        (v for k, v in _BEAT_DUR_OVERRIDES.items() if k in _path_lower), None)
    motifs = analyze_motifs(_vtk, mei_str=mei_str, beat_dur_q_override=_beat_override)

    # parse voices — separate try so _voices_s survives later errors
    try:
        _tails_s = {}
        _voices_s, _beat_dur_q_s, _pickup_dur_q_s, _rr_s, _vg_s = _voice_notes_from_mei(
            mei_str, tie_tails_out=_tails_s, auto_cell=True)
        if _beat_override is not None:
            _beat_dur_q_s = _beat_override
    except Exception:
        _voices_s = {}
        _beat_dur_q_s = 1.0
        _pickup_dur_q_s = 0.0
        _rr_s = []
        _vg_s = []
        _tails_s = {}

    # compute interval sequences for the /search endpoint + build note label map
    _search_rpt_info = None
    try:
        # ── Build merged action list (simple repeats + volta groups) in order ──
        _volta_spans_s = [(vg['body'][0], vg['volta2'][1]) for vg in _vg_s]
        _acts_s = []
        for _rs, _re in _rr_s:
            if any(_rs < _vce and _re > _vcs for _vcs, _vce in _volta_spans_s):
                continue
            _acts_s.append((_rs, 'simple', (_rs, _re)))
        for _vg in _vg_s:
            _acts_s.append((_vg['body'][0], 'volta', _vg))
        _acts_s.sort(key=lambda x: x[0])
        if not (_vg_s or len(_acts_s) == 1):
            _acts_s = []

        if _acts_s:
            _search_rpt_info = []
            _uf = {vk: list(notes) for vk, notes in _voices_s.items()}
            _cum = 0.0
            for _, _atype_s, _payload_s in _acts_s:
                if _atype_s == 'volta':
                    _vg = _payload_s
                    _bs, _be   = _vg['body'];  _v1s, _v1e = _vg['volta1'];  _v2s, _v2e = _vg['volta2']
                    _bdur = _be - _bs;  _gap = _v1e - _bs
                    _bs_u = _bs + _cum;  _be_u = _be + _cum;  _v1e_u = _v1e + _cum
                    _v2s_u = _v2s + _cum;  _v2e_u = _v2e + _cum
                    _nxt = {}
                    for vk, notes in _uf.items():
                        _pre   = [n for n in notes if n[5] < _bs_u]
                        _body  = [n for n in notes if _bs_u  <= n[5] < _be_u]
                        _v1    = [n for n in notes if _be_u  <= n[5] < _v1e_u]
                        _v2    = [n for n in notes if _v2s_u <= n[5] < _v2e_u]
                        _post  = [n for n in notes if n[5] >= _v2e_u]
                        _body2 = [(n[0]+'__p2', n[1], n[2], n[3], n[4], n[5] + _gap)  for n in _body]
                        _v2_sh = [(n[0],        n[1], n[2], n[3], n[4], n[5] + _bdur) for n in _v2]
                        _post2 = [(n[0],        n[1], n[2], n[3], n[4], n[5] + _bdur) for n in _post]
                        _nxt[vk] = _pre + _body + _v1 + _body2 + _v2_sh + _post2
                    _uf = _nxt
                    _search_rpt_info.append({'rpt_start': _bs_u, 'rpt_end': _v1e_u,
                                             'shift': _gap, 'play2_end': _v1e_u + _bdur})
                    _cum += _bdur
                else:  # 'simple'
                    _rs_s, _re_s = _payload_s
                    _rs_u = _rs_s + _cum;  _re_u = _re_s + _cum;  _sh_r = _re_s - _rs_s
                    _nxt = {}
                    for vk, notes in _uf.items():
                        _pr = [n for n in notes if n[5] < _rs_u]
                        _rp = [n for n in notes if _rs_u <= n[5] < _re_u]
                        _po = [n for n in notes if n[5] >= _re_u]
                        _nxt[vk] = _pr + _rp + [(n[0]+'__p2',n[1],n[2],n[3],n[4],n[5]+_sh_r) for n in _rp] + [(n[0],n[1],n[2],n[3],n[4],n[5]+_sh_r) for n in _po]
                    _uf = _nxt
                    _search_rpt_info.append({'rpt_start': _rs_u, 'rpt_end': _re_u,
                                             'shift': _sh_r, 'play2_end': _re_u + _sh_r})
                    _cum += _sh_r
            _uf = _remove_unison_voices(_uf)
            all_seqs = [(vk, _interval_seq(notes, _beat_dur_q_s, _pickup_dur_q_s))
                        for vk, notes in _uf.items() if len(notes) >= 4]
            _src_v = _uf
        else:
            _voices_s = _remove_unison_voices(_voices_s)
            all_seqs = [(vk, _interval_seq(notes, _beat_dur_q_s, _pickup_dur_q_s))
                        for vk, notes in _voices_s.items() if len(notes) >= 4]
            _src_v = _voices_s
        _ACC_SFX = {0: '', 1: '#', -1: 'b', 2: '##', -2: 'bb'}
        nid_labels = {}
        for _notes in _voices_s.values():
            for nid, pname, oct_int, _dur, midi_val, _onset in _notes:
                base = _PITCH_CLASS.get(pname.lower(), 0) + (oct_int + 1) * 12
                acc = _ACC_SFX.get(midi_val - base, '')
                nid_labels[nid] = pname.upper() + acc
        nid_to_note = {n[0]: n for _ns in _voices_s.values() for n in _ns}
        beam_of = _beam_groups_from_mei(mei_str)
        tail_seqs = _tail_seqs(_src_v, _tails_s, _beat_dur_q_s, _pickup_dur_q_s)
    except Exception:
        tail_seqs = []
        all_seqs = []
        nid_labels = {}
        nid_to_note = {}
        beam_of = {}

    def _is_smooth(k):
        """True if k = 2^a * 3^b (a,b >= 0)."""
        if k <= 0:
            return False
        while k % 2 == 0:
            k //= 2
        while k % 3 == 0:
            k //= 3
        return k == 1

    def _eff_count(m):
        return m.get('display_count', m['count'])

    def _smooth_counts(m):
        union  = _eff_count(m)
        n_both = m.get('n_both', 0)
        n_dir  = m.get('n_direct_only', union) + n_both
        n_inv  = m.get('n_inv_only', 0) + n_both
        counts = [union, n_dir, n_inv]
        # bounded counts (<...> in the table: occurrences starting on a tie tail from an earlier
        # beat are included) take part in the ranking as well
        if 'b_n_direct_only' in m:
            b_both = m['b_n_both']
            counts += [m['b_n_direct_only'] + b_both,
                       m['b_n_inv_only'] + b_both,
                       m['b_n_direct_only'] + m['b_n_inv_only'] + b_both]
        return [k for k in counts if _is_smooth(k) and k >= 8]

    def _any_smooth(m):
        return bool(_smooth_counts(m))

    def _sort_key(m):
        sc = _smooth_counts(m)
        if sc:
            return (1, max(sc))
        return (0, _eff_count(m))

    motifs.sort(key=_sort_key, reverse=True)

    reload_js = _RELOAD_JS.format(version=version)

    # ── build motif table rows (auto-detected motifs) ─────────────────────────
    def _row(i, m):
        pfx = m['phase_pfx']
        phase_html = (f'<sub style="letter-spacing:-1px;color:#aaa">{pfx}</sub>'
                      if pfx else '')
        cnt    = m.get('display_count', m['count'])
        n_p2   = m.get('n_p2_skip', 0)
        n_dir  = m.get('n_direct_only', m['count'])
        n_inv  = m.get('n_inv_only', 0)
        n_both = m.get('n_both', 0)
        def _bold(n):
            return f'<b>{n}</b>' if _is_smooth(n) and n >= 8 else str(n)
        if n_inv > 0 or n_both > 0:
            n_dir_total = n_dir + n_both
            n_inv_total = n_inv + n_both
            cnt_html = (
                f'<span style="font-size:11px">'
                f'<span class="cnt-f" data-fi="{i}" data-ff="direct" '
                f'style="cursor:pointer;color:#555" title="только прямые">'
                f'&times;{_bold(n_dir_total)}</span>'
                f'&nbsp;<span class="cnt-f" data-fi="{i}" data-ff="inv" '
                f'style="cursor:pointer;color:#888" title="только инверсии">'
                f'&#x21C5;{_bold(n_inv_total)}</span>'
                f'&nbsp;<span class="cnt-f" data-fi="{i}" data-ff="all" '
                f'style="cursor:pointer;color:#888" title="все">'
                f'&#x2295;{_bold(cnt)}</span>'
                f'</span>'
            )
        else:
            cnt_html = _bold(cnt)
        # Bounded counts (occurrences starting on a tie tail from an earlier beat):
        # shown only where they differ from the regular numbers above.
        if 'b_n_direct_only' in m:
            b_both = m['b_n_both']
            b_parts = []
            for sym, ff, bv, rv in (
                    ('&times;',  'bdirect', m['b_n_direct_only'] + b_both, n_dir + n_both),
                    ('&#x21C5;', 'binv',    m['b_n_inv_only'] + b_both,    n_inv + n_both),
                    ('&#x2295;', 'ball',    m['b_n_direct_only'] + m['b_n_inv_only'] + b_both, cnt)):
                if bv != rv:
                    b_parts.append(
                        f'<span class="cnt-f" data-fi="{i}" data-ff="{ff}" style="cursor:pointer" '
                        f'title="с учётом мотивов, начинающихся с залигованной ноты из предыдущей доли">'
                        f'{sym}{_bold(bv)}</span>')
            if b_parts:
                cnt_html += (
                    '<br><span style="font-size:10px;color:#3a7">'
                    '&#x27E8;' + '&nbsp;'.join(b_parts) + '&#x27E9;</span>')
        first_nids = m.get('occs', [[]])[0] if m.get('occs') else []
        notes_info = []
        for nid in first_nids:
            if nid in nid_to_note:
                _, pn, oi, dq, mv, _ = nid_to_note[nid]
                notes_info.append((pn.lower(), oi, dq, mv, nid))
        staff_svg = _mini_staff_svg(notes_info, beam_of)
        return (
            f'<tr data-midx="{i}" data-count="{cnt}" data-length="{m["length"]}" '
            + ('class="motif-low" ' if cnt < _LOW_OCC else '')
            + ('style="display:none;border-bottom:1px solid #e8e8e8;cursor:pointer" ' if cnt < _LOW_OCC
               else 'style="border-bottom:1px solid #e8e8e8;cursor:pointer" ')
            + f'onmouseover="this.style.background=\'#f0f0f0\'" '
            f'onmouseout="if(this.getAttribute(\'data-active\')!==\'1\')this.style.background=\'\'">'
            f'<td style="padding:5px 10px 5px 0;white-space:nowrap">'
            f'<span style="display:inline-block;width:10px;height:10px;border-radius:2px;'
            f'background:{m["color"]};margin-right:5px;vertical-align:middle"></span>'
            f'<b>M{i+1}</b>{phase_html}</td>'
            f'<td style="padding:3px 16px 3px 0">'
            f'<div style="display:flex;align-items:center;gap:8px">'
            # f'<span style="font-family:monospace;font-size:11px;white-space:nowrap">'
            # f'{" &nbsp; ".join(m["pattern"])}</span>'
            f'{staff_svg}</div></td>'
            f'<td style="padding:5px 10px 5px 0;text-align:center">&times;{cnt_html}</td>'
            f'<td style="padding:5px 8px 5px 0;text-align:center;color:#888">{m["length"]}</td>'
            f'</tr>'
        )

    _LOW_OCC = 4   # motifs with fewer occurrences are hidden behind a link (long patterns widen the table)
    _n_low = sum(1 for m in motifs if m.get('display_count', m['count']) < _LOW_OCC)
    auto_rows = "".join(_row(i, m) for i, m in enumerate(motifs))
    def _strip_p2_nid(nid):
        return nid[:-4] if nid.endswith('__p2') else nid
    motif_data = [{"color": m["color"],
                   "occs": [[_strip_p2_nid(nid) for nid in occ] for occ in m.get("occs", [])],
                   "repeat_pairs": m.get("repeat_pairs", []),
                   "is_inv": [bool(t.get("inversion")) for t in m.get("transforms", [])],
                   "b_occs": m.get("b_occs", []),
                   "b_inv": m.get("b_inv", []),
                   "b_oq": m.get("b_oq", []),
                   "f_occs": m.get("f_occs", []),
                   "f_inv": m.get("f_inv", []),
                   "f_oq": m.get("f_oq", []),
                   "transforms": m.get("transforms", []),
                   "queryStr": m.get("queryStr", ""),
                   "profile": m.get("profile", []),
                   "mdl": m.get("mdl", 0),
                   "is_volta": m.get("is_volta", False)}
                  for m in motifs]
    motif_json = json.dumps(motif_data)
    vocab_json = json.dumps(VOCAB_QUERIES)
    note_labels_json = json.dumps(nid_labels)

    # ── TSD harmony labels ────────────────────────────────────────────────────
    _basename = _basename_pre
    _tsd_labels_out = []
    _tsd_nids_out = []
    if _basename in _TSD_DATA:
        _bar_dur_q_tsd, _tsd_labels_out = _TSD_DATA[_basename]
        # flat list of (onset_q, nid) from all voices, sorted by onset
        _flat = sorted(
            (onset_q, nid)
            for note_list in _voices_s.values()
            for nid, _p, _o, _d, _m, onset_q in note_list
        )
        # only accumulate offset for files that have implicit pickup measures
        _allow_tsd_offset = (ext in ('xml', 'musicxml', 'mxl')
                             and 'number="-1"' in content)
        # If label window > pickup duration, TSD labels start from bar 1 (skip pickup)
        _offset_tsd = (_pickup_dur_q_s
                       if _pickup_dur_q_s > 0 and _bar_dur_q_tsd > _pickup_dur_q_s
                       else 0.0)
        for _i in range(len(_tsd_labels_out)):
            _t0 = _i * _bar_dur_q_tsd + _offset_tsd
            _t1 = _t0 + _bar_dur_q_tsd
            # First choice: any note starting in [t0, t1)
            _anchor = next(
                (nid for onset_q, nid in _flat if _t0 <= onset_q < _t1), None
            )
            # Fallback: prefer nearest note at or after t0 (don't cross barlines backward)
            if _anchor is None:
                _ahead = sorted((onset_q, nid) for onset_q, nid in _flat if onset_q >= _t0)
                if _ahead:
                    _found_onset, _anchor = _ahead[0]
                    # gap >= one window → extra barline; shift all subsequent windows forward
                    _gap = _found_onset - _t0
                    if _allow_tsd_offset and _gap >= _bar_dur_q_tsd:
                        _offset_tsd += round(_gap / _bar_dur_q_tsd) * _bar_dur_q_tsd
                else:
                    _behind = sorted((onset_q, nid) for onset_q, nid in _flat if onset_q < _t0)
                    if _behind:
                        _anchor = _behind[-1][1]
            _tsd_nids_out.append(_anchor)
    tsd_json      = json.dumps(_tsd_labels_out)
    tsd_nids_json = json.dumps(_tsd_nids_out)

    # ── TSD generated labels ──────────────────────────────────────────────────
    def _build_gen_overlay(gen_dict):
        labels_out, nids_out = [], []
        if _basename not in gen_dict:
            return labels_out, nids_out
        _bar_dur_gen, _lbl = gen_dict[_basename]
        _flat_gen = sorted(
            (onset_q, nid)
            for note_list in _voices_s.values()
            for nid, _p, _o, _d, _m, onset_q in note_list
        )
        _allow_gen_offset = (ext in ('xml', 'musicxml', 'mxl')
                             and 'number="-1"' in content)
        # If label window > pickup duration, generated TSD also starts from bar 1
        _offset_gen = (_pickup_dur_q_s
                       if _pickup_dur_q_s > 0 and _bar_dur_gen > _pickup_dur_q_s
                       else 0.0)
        for _i in range(len(_lbl)):
            _t0 = _i * _bar_dur_gen + _offset_gen
            _anchor = next(
                (nid for onset_q, nid in _flat_gen if _t0 <= onset_q < _t0 + _bar_dur_gen), None
            )
            if _anchor is None:
                _ahead = sorted((onset_q, nid) for onset_q, nid in _flat_gen if onset_q >= _t0)
                if _ahead:
                    _found_onset_g, _anchor = _ahead[0]
                    _gap_g = _found_onset_g - _t0
                    if _allow_gen_offset and _gap_g >= _bar_dur_gen:
                        _offset_gen += round(_gap_g / _bar_dur_gen) * _bar_dur_gen
                else:
                    _behind = sorted((onset_q, nid) for onset_q, nid in _flat_gen if onset_q < _t0)
                    if _behind:
                        _anchor = _behind[-1][1]
            nids_out.append(_anchor)
        return _lbl, nids_out

    _tsd_gen4_labels, _tsd_gen4_nids = _build_gen_overlay(_TSD_GEN_4)
    _tsd_gen8_labels, _tsd_gen8_nids = _build_gen_overlay(_TSD_GEN_8)
    tsd_gen4_json      = json.dumps(_tsd_gen4_labels)
    tsd_gen4_nids_json = json.dumps(_tsd_gen4_nids)
    tsd_gen8_json      = json.dumps(_tsd_gen8_labels)
    tsd_gen8_nids_json = json.dumps(_tsd_gen8_nids)

    # ── legend panel (always shown — contains search input + table) ───────────
    _ex = _example_info(path)
    example_html = ''
    if _ex:
        import html as _html
        example_html = (
            '<div id="example-caption" style="font:13px sans-serif;margin-bottom:10px;padding:8px 14px;'
            'background:#fff8dc;border:1px solid #e6c84c;border-radius:5px">'
            f'<b>{_html.escape(_ex.get("title", ""))}</b> &mdash; {_html.escape(_ex.get("caption", ""))}'
            + (f'<div style="margin-top:4px;font:12px monospace;color:#555">запрос: '
               f'{_html.escape("  |  ".join(_ex.get("queries") or [_ex.get("query", "")]))}'
               + (f' &nbsp; ожидается: {_html.escape(str(_ex.get("expect", "")))}' if _ex.get("expect") else '')
               + '</div>' if (_ex.get("query") or _ex.get("queries")) else '')
            + '</div>')
    _qs = (_ex.get("queries") or ([_ex["query"]] if _ex.get("query") else [])) if _ex else []
    example_query_json = json.dumps(_qs)
    legend_html = example_html + (
        f'<div style="font:12px sans-serif;color:#333;margin-bottom:12px;'
        f'padding:8px 14px 10px;background:#fafafa;border:1px solid #ddd;border-radius:5px">'
        f'<div style="font-weight:bold;font-size:13px;margin-bottom:6px">&#127925; Мотивы '
        f'<span style="font-weight:normal;font-size:10px;color:#999">'
        f'(кликни по строке чтобы выделить вхождения)</span></div>'
        f'<div style="display:flex;align-items:center;gap:8px;margin-bottom:8px;flex-wrap:wrap">'
        f'<input id="motif-search-input" type="text" placeholder="1/16;0;+2-1  или  +2|3-1|2  или  +1|-1" '
        f'style="font:12px monospace;padding:4px 8px;border:1px solid #ccc;border-radius:4px;width:200px" '
        f'onkeydown="if(event.key===\'Enter\')window.searchMotif()">'
        f'<button onclick="window.searchMotif()" '
        f'style="font:12px sans-serif;padding:4px 10px;border:1px solid #bbb;'
        f'border-radius:4px;background:#f5f5f5;cursor:pointer">Найти</button>'
        f'<span style="font:12px monospace;color:#666;margin-left:8px">T:</span>'
        f'<input id="transpose-input" type="text" placeholder="+0" value="{transpose_semitones if transpose_semitones else ""}" '
        f'style="font:12px monospace;padding:4px 6px;border:1px solid #ccc;border-radius:4px;width:44px;text-align:center" '
        f'onkeydown="if(event.key===\'Enter\'){{event.preventDefault();window.transposeScore();}}">'
        f'<button onclick="window.transposeScore()" '
        f'style="font:11px sans-serif;padding:3px 7px;border:1px solid #bbb;border-radius:4px;background:#f5f5f5;cursor:pointer">&#9654;</button>'
        + (f'<button id="tsd-btn" onclick="window.toggleTSD()" '
           f'style="font:12px sans-serif;padding:4px 10px;border:1px solid #bbb;'
           f'border-radius:4px;background:#f5f5f5;cursor:pointer">TSD</button>'
           if _tsd_labels_out else '')
        + (f'<button id="tsd-gen4-btn" onclick="window.toggleTSDGen4()" '
           f'style="font:12px sans-serif;padding:4px 10px;border:1px solid #bbb;'
           f'border-radius:4px;background:#f5f5f5;cursor:pointer">TSD~4</button>'
           if _tsd_gen4_labels else '')
        + (f'<button id="tsd-gen8-btn" onclick="window.toggleTSDGen8()" '
           f'style="font:12px sans-serif;padding:4px 10px;border:1px solid #bbb;'
           f'border-radius:4px;background:#f5f5f5;cursor:pointer">TSD~8</button>'
           if _tsd_gen8_labels else '')
        + f'<span id="motif-search-status" style="font:11px sans-serif;color:#888"></span>'
        f'</div>'
        f'<table id="motif-dict" style="border-collapse:collapse">'
        f'<thead><tr style="color:#888;font-size:10px;border-bottom:2px solid #ccc">'
        f'<th style="text-align:left;padding:0 10px 4px 0">Мотив</th>'
        f'<th style="text-align:left;padding:0 16px 4px 0">Паттерн (&uarr;&darr; интервал, длит.)</th>'
        f'<th id="sort-count-hdr" style="padding:0 10px 4px 0;cursor:pointer" '
        f'title="Сортировать по числу вхождений">Вхожд.&#9660;</th>'
        f'<th id="sort-length-hdr" style="padding:0 8px 4px 0;text-align:center;cursor:pointer" '
        f'title="Сортировать по числу нот">Нот</th>'
        f'</tr></thead>'
        f'<tbody>{auto_rows}</tbody>'
        f'</table>'
        + (f'<div style="margin:6px 0 2px 0;font:11px sans-serif">'
           f'<a href="#" id="motif-low-link" data-n="{_n_low}" data-lim="{_LOW_OCC}" '
           f'onclick="return window.toggleLowMotifs()" style="color:#1a55a0">'
           f'show motifs with occ &lt; {_LOW_OCC} ({_n_low})</a></div>' if _n_low else '')
        + f'</div>'
    )

    # ── combined script (highlight + search) ─────────────────────────────────
    motif_script = f"""<script>
(function(){{
var motifs={motif_json};
var noteLabels={note_labels_json};
var customMotifs=[];
var CUSTOM_COLORS=['#ff6b35','#c77dff','#06d6a0','#ffd166'];
var VOCAB_QUERIES={vocab_json};
var vocabMotifs=[];
var VOCAB_COLORS=['#2e86ab','#a23b72','#f18f01','#c73e1d'];
var activeKey=null;
var activeFilter='all';
var drawnRects=[];
var _activeOccs=[];
var _activeOccIdx=0;

function clearRects(){{
  drawnRects.forEach(function(r){{if(r.parentNode)r.parentNode.removeChild(r);}});
  drawnRects=[];
}}

function clientToSVG(svg,cx,cy){{
  var pt=svg.createSVGPoint();
  pt.x=cx; pt.y=cy;
  return pt.matrixTransform(svg.getScreenCTM().inverse());
}}

function drawBoxes(m){{
  clearRects();
  // repeat_pairs: [[play1_idx, play2_idx, skip_p2], ...]
  // skip_p2=true  → same physical notes (simple repeat): show "N(M)" at play1, skip play2 box
  // skip_p2=false → different physical notes (e.g. volta endings): draw both with own numbers
  var skipDraw={{}};   // play2_idx -> true  (skip_p2=True pairs)
  var p2Label={{}};    // play1_idx -> play2_sequential_num  (for N(M) display)
  if(m.repeat_pairs){{
    m.repeat_pairs.forEach(function(pair){{
      var skip=pair.length<3||pair[2];
      if(skip){{skipDraw[pair[1]]=true;}}
    }});
  }}
  // Assign sequential numbers to ALL occurrences (including skipped p2)
  var allNum={{}};
  m.occs.forEach(function(_,i){{allNum[i]=i+1;}});
  // For volta: build p2Label from pairs so drawn p1 box shows "N(M)"
  if(m.is_volta&&m.repeat_pairs){{
    m.repeat_pairs.forEach(function(pair){{
      var skip=pair.length<3||pair[2];
      if(skip){{p2Label[pair[0]]=allNum[pair[1]];}}
    }});
  }}
  // Consecutive draw-order numbers for drawn boxes only (used for non-volta)
  var drawNum={{}};
  var drawCtr=0;
  m.occs.forEach(function(_,i){{if(!skipDraw[i])drawNum[i]=++drawCtr;}});
  m.occs.forEach(function(occ,occIdx){{
    if(skipDraw[occIdx])return;
    var svgList=[]; var svgSysGroups=[];
    occ.forEach(function(id){{
      var el=document.getElementById(id); if(!el)return;
      try{{
        var svg=el.closest('svg');
        var cr=el.getBoundingClientRect();
        if(cr.width<=0&&cr.height<=0)return;
        var si=svgList.indexOf(svg);
        if(si===-1){{si=svgList.length; svgList.push(svg); svgSysGroups.push([]);}}
        var sys=el.parentNode;
        while(sys&&sys!==svg){{
          if(sys.nodeType===1&&sys.getAttribute('class')==='system')break;
          sys=sys.parentNode;
        }}
        if(!sys||sys===svg)sys=null;
        // Search from end: add to the most-recent group for this sys,
        // unless there's a backward x-jump or vertical gap (new row) — then start a new sub-group.
        var found=false;
        for(var gi=svgSysGroups[si].length-1;gi>=0;gi--){{
          if(svgSysGroups[si][gi].sys===sys){{
            var grp=svgSysGroups[si][gi];
            var lastR=grp.rects[grp.rects.length-1];
            var vertGap=cr.top - lastR.bottom;
            if(cr.right < lastR.left - 10)break; // backward x-jump → new group
            if(vertGap > lastR.height * 1.5)break; // large vertical gap → new row
            grp.rects.push(cr); found=true; break;
          }}
        }}
        if(!found)svgSysGroups[si].push({{sys:sys, rects:[cr]}});
      }}catch(e){{}}
    }});
    if(svgList.length===0)return;
    var totalSvgs=svgList.length;
    svgList.forEach(function(svg,si){{
      svgSysGroups[si].sort(function(a,b){{
        var ta=Math.min.apply(null,a.rects.map(function(r){{return r.top;}}));
        var tb=Math.min.apply(null,b.rects.map(function(r){{return r.top;}}));
        return ta-tb;
      }});
      var groups=svgSysGroups[si].map(function(g){{return g.rects;}});
      var totalGroups=groups.length;
      groups.forEach(function(grp,gi){{
        var cl=Math.min.apply(null,grp.map(function(r){{return r.left;}}));
        var ct=Math.min.apply(null,grp.map(function(r){{return r.top;}}));
        var crr=Math.max.apply(null,grp.map(function(r){{return r.right;}}));
        var cb=Math.max.apply(null,grp.map(function(r){{return r.bottom;}}));
        var p1=clientToSVG(svg,cl,ct);
        var p2=clientToSVG(svg,crr,cb);
        var h=p2.y-p1.y; var xpad=h*0.1; var ypad=h*0.4;
        var x1=p1.x-xpad; var y1=p1.y-ypad;
        var x2=p2.x+xpad; var y2=p2.y+ypad;
        var isVeryFirst=(si===0&&gi===0);
        var isVeryLast=(si===totalSvgs-1&&gi===totalGroups-1);
        var isOnly=(totalSvgs===1&&totalGroups===1);
        var d;
        if(isOnly){{
          d='M'+x1+','+y1+'H'+x2+'V'+y2+'H'+x1+'Z';
        }}else if(isVeryFirst){{
          d='M'+x2+','+y1+'H'+x1+'V'+y2+'H'+x2;
        }}else if(isVeryLast){{
          d='M'+x1+','+y1+'H'+x2+'V'+y2+'H'+x1;
        }}else{{
          d='M'+x1+','+y1+'H'+x2+' M'+x1+','+y2+'H'+x2;
        }}
        var path=document.createElementNS('http://www.w3.org/2000/svg','path');
        path.setAttribute('d',d);
        path.setAttribute('fill','none');
        path.setAttribute('stroke',m.color);
        path.setAttribute('stroke-width','2');
        path.setAttribute('vector-effect','non-scaling-stroke');
        path.setAttribute('pointer-events','none');
        svg.appendChild(path);
        drawnRects.push(path);
        if((isVeryFirst||isOnly)&&!m.noNumbers){{
          var numSz=ypad*1.5;
          var txt=document.createElementNS('http://www.w3.org/2000/svg','text');
          if(m.is_volta){{
            txt.textContent=p2Label[occIdx]!==undefined
              ?String(allNum[occIdx])+'('+p2Label[occIdx]+')'
              :String(allNum[occIdx]);
          }}else{{
            txt.textContent=String(drawNum[occIdx]);
          }}
          txt.setAttribute('x', String(x1+numSz*0.1));
          txt.setAttribute('y', String(y1-numSz*0.15));
          txt.setAttribute('fill', m.color);
          txt.setAttribute('font-size', String(numSz));
          txt.setAttribute('font-family', 'sans-serif');
          txt.setAttribute('font-weight', 'bold');
          txt.setAttribute('cursor', 'default');
          (function(occNids){{
            var tip=document.getElementById('motif-tooltip');
            txt.addEventListener('mouseenter',function(e){{
              var names=occNids.map(function(id){{return noteLabels[id]||'?';}}).join(' ');
              tip.textContent=names;
              tip.style.display='block';
              tip.style.left=(e.clientX+12)+'px';
              tip.style.top=(e.clientY-8)+'px';
            }});
            txt.addEventListener('mousemove',function(e){{
              tip.style.left=(e.clientX+12)+'px';
              tip.style.top=(e.clientY-8)+'px';
            }});
            txt.addEventListener('mouseleave',function(){{
              tip.style.display='none';
            }});
          }})(occ);
          svg.appendChild(txt);
          drawnRects.push(txt);
        }}
      }});
    }});
  }});
}}

document.addEventListener('keydown',function(e){{
  if(e.target.tagName==='INPUT'||e.target.tagName==='TEXTAREA')return;
  if(e.key==='Backspace'){{
    e.preventDefault();
    var d=document.getElementById('motif-dict');
    if(d)d.scrollIntoView({{behavior:'smooth',block:'start'}});
  }}else if(e.key==='Tab'){{
    if(_activeOccs.length===0)return;
    e.preventDefault();
    _activeOccIdx=e.shiftKey
      ?(_activeOccIdx-1+_activeOccs.length)%_activeOccs.length
      :(_activeOccIdx+1)%_activeOccs.length;
    var occ=_activeOccs[_activeOccIdx];
    if(occ&&occ[0]){{
      var el=document.getElementById(occ[0]);
      if(el)el.scrollIntoView({{behavior:'smooth',block:'center'}});
    }}
  }}
}});

// ── light editor: right-click a note, type the shift in semitones (e.g. -1, +2), Enter ──
// Works for MusicXML files only (their notes carry ids "srcNNNNN"); the server rewrites the file
// and the page reloads itself through the /events stream.
(function(){{
  var box=null;
  function closeBox(){{if(box){{box.remove();box=null;}}}}
  document.addEventListener('contextmenu',function(e){{
    var g=e.target.closest&&e.target.closest('g.note');
    if(!g||!/^src[0-9]{{5}}$/.test(g.id))return;
    e.preventDefault(); closeBox();
    box=document.createElement('input'); box.type='text'; box.placeholder='±N  # b n'; box.size=10;
    box.style.cssText='position:fixed;z-index:10000;left:'+e.clientX+'px;top:'+e.clientY+'px;'
      +'font:14px monospace;padding:2px 4px;border:2px solid #d33;background:#fff';
    document.body.appendChild(box); box.focus();
    box.addEventListener('keydown',function(ev){{
      ev.stopPropagation();
      if(ev.key==='Escape'){{closeBox();return;}}
      if(ev.key!=='Enter')return;
      // "+2" / "-1" = shift by semitones;  "#" "##" "b" "bb" "n" = set the alteration of this note
      // (sharp, double sharp, flat, double flat, natural); also ♯ ♭ ♮ x and "бекар"
      var raw=box.value.trim().toLowerCase(), req={{nid:g.id}};
      var acc={{'#':1,'♯':1,'##':2,'x':2,'b':-1,'♭':-1,'bb':-2,'n':0,'♮':0,'бекар':0,'bekar':0}};
      if(raw in acc){{req.alter=acc[raw];}}
      else{{
        var v=parseInt(raw,10);
        if(isNaN(v)||v===0){{closeBox();return;}}
        req.semitones=v;
      }}
      box.disabled=true;
      fetch('/edit',{{method:'POST',body:JSON.stringify(req)}})
        .then(function(r){{return r.json();}})
        .then(function(d){{
          if(d.ok){{box.value=d.old+' → '+d.new;}}
          else{{alert('Edit failed: '+d.error);closeBox();}}
        }})
        .catch(function(err){{alert('Edit failed: '+err);closeBox();}});
    }});
  }});
  document.addEventListener('mousedown',function(e){{if(box&&e.target!==box)closeBox();}});
  // Ctrl+Z (outside input fields): undo the last edit of this file
  document.addEventListener('keydown',function(e){{
    if(!(e.ctrlKey&&(e.key==='z'||e.key==='Z'))||e.target.tagName==='INPUT'||e.target.tagName==='TEXTAREA')return;
    e.preventDefault();
    fetch('/edit',{{method:'POST',body:JSON.stringify({{undo:true}})}})
      .then(function(r){{return r.json();}})
      .then(function(d){{if(!d.ok)alert('Undo: '+d.error);}});
  }});
}})();

var _dictSortKey=null;
var _dictSortAsc=false;
var _dictOrigOrder=null;
var _sortLabels={{count:'Вхожд.',length:'Нот'}};
var _sortHdrs={{count:'sort-count-hdr',length:'sort-length-hdr'}};
function sortDict(key){{
  var tbody=document.querySelector('#motif-dict tbody');
  if(!tbody)return;
  tbody.querySelectorAll('tr[id^="motif-profile-"]').forEach(function(r){{r.remove();}});
  var rows=Array.from(tbody.querySelectorAll('tr[data-midx]'));
  // Capture original order once
  if(!_dictOrigOrder){{_dictOrigOrder=rows.map(function(r){{return r.getAttribute('data-midx');}});}}
  // Three-state toggle: desc → asc → original
  if(_dictSortKey===key && _dictSortAsc){{
    // Reset to original order
    _dictSortKey=null; _dictSortAsc=false;
    var byMidx={{}};
    rows.forEach(function(r){{byMidx[r.getAttribute('data-midx')]=r;}});
    _dictOrigOrder.forEach(function(idx){{if(byMidx[idx])tbody.appendChild(byMidx[idx]);}});
  }} else {{
    if(_dictSortKey===key){{_dictSortAsc=true;}}
    else{{_dictSortKey=key;_dictSortAsc=false;}}
    var asc=_dictSortAsc;
    rows.sort(function(a,b){{
      var diff=parseFloat(b.getAttribute('data-'+key))-parseFloat(a.getAttribute('data-'+key));
      return asc?-diff:diff;
    }});
    rows.forEach(function(r){{tbody.appendChild(r);}});
  }}
  Object.keys(_sortHdrs).forEach(function(k){{
    var el=document.getElementById(_sortHdrs[k]);
    if(!el)return;
    var arrow=(k===_dictSortKey?(_dictSortAsc?'&#9650;':'&#9660;'):'');
    el.innerHTML=_sortLabels[k]+arrow;
  }});
}}
document.addEventListener('DOMContentLoaded',function(){{
  Object.keys(_sortHdrs).forEach(function(k){{
    var el=document.getElementById(_sortHdrs[k]);
    if(el)el.addEventListener('click',function(){{sortDict(k);}});
  }});
}});

function clearActiveRows(){{
  document.querySelectorAll('#motif-dict tr[data-midx],#motif-dict tr[data-cidx],#motif-dict tr[data-vidx]').forEach(function(r){{
    r.style.background=r.hasAttribute('data-vidx')?'#f0fff4':'';
    r.setAttribute('data-active','0');
  }});
  document.querySelectorAll('.cnt-f').forEach(function(s){{
    s.style.textDecoration=''; s.style.fontWeight='';
  }});
}}

var _motifCache={{}};
function fetchMotifOccs(queryStr,cb){{
  if(_motifCache[queryStr]){{cb(_motifCache[queryStr]);return;}}
  fetch('/search',{{method:'POST',headers:{{'Content-Type':'text/plain'}},body:queryStr}})
  .then(function(r){{return r.json();}})
  .then(function(d){{_motifCache[queryStr]=d;cb(d);}})
  .catch(function(){{cb(null);}});
}}
function colorMotifOccs(occs,color){{
  occs.forEach(function(occ){{
    occ.forEach(function(id){{
      var el=document.getElementById(id);
      if(el)try{{el.setAttribute('fill',color);}}catch(e){{}}
    }});
  }});
}}
function filteredByInv(data,filter){{
  // Returns {{occs, repeat_pairs}} with indices remapped to the filtered subset.
  // Filters: all | direct | inv  and bounded variants ball | bdirect | binv
  // (bounded = regular occurrences + those starting on a tie tail from an earlier beat).
  var isB=(filter.charAt(0)==='b');
  var base=isB?filter.slice(1):filter;
  if(base==='all'&&!isB)return{{occs:data.occs,repeat_pairs:data.repeat_pairs||[]}};
  if(!isB&&!data.is_inv)return{{occs:data.occs,repeat_pairs:data.repeat_pairs||[]}};
  var wantInv=(base==='inv');
  var oldToNew={{}};
  var occs=[];
  var ent=[];
  data.occs.forEach(function(occ,i){{
    if(base==='all'||!data.is_inv||data.is_inv[i]===wantInv){{
      var t=(data.transforms&&data.transforms[i])?data.transforms[i].onset_q:0;
      ent.push({{occ:occ,oq:t,old:i}});
    }}
  }});
  if(isB&&data.b_occs){{
    data.b_occs.forEach(function(occ,i){{
      if(base==='all'||data.b_inv[i]===wantInv)ent.push({{occ:occ,oq:data.b_oq[i],old:-1}});
    }});
  }}
  // folded twins: the other form sounding at the same onset as a kept occurrence (counted in the
  // direct / inverted counter, but not in the union) get their own box under the form filters
  var nFold=0;
  if(base!=='all'&&data.f_occs){{
    data.f_occs.forEach(function(occ,i){{
      if(data.f_inv[i]===wantInv){{ent.push({{occ:occ,oq:data.f_oq[i],old:-1}});nFold++;}}
    }});
  }}
  // merge regular + bounded + folded in score (onset) order so numbering follows the music
  if((isB&&data.b_occs)||nFold)ent.sort(function(a,b){{return a.oq-b.oq;}});
  ent.forEach(function(e){{
    if(e.old>=0)oldToNew[e.old]=occs.length;
    occs.push(e.occ);
  }});
  var rp=(data.repeat_pairs||[]).filter(function(p){{return p[0] in oldToNew&&p[1] in oldToNew;}})
    .map(function(p){{return[oldToNew[p[0]],oldToNew[p[1]],p[2]];}});
  // folded twins have no pairs of their own: the same twin played in both passes of a repeat
  // (same notes) is a pair too, so the label reads N(M) like for the regular occurrences
  if(nFold&&(data.repeat_pairs||[]).length){{
    var fk={{}};
    ent.forEach(function(e,ni){{
      if(e.old>=0)return;
      var key=e.occ.join(',');
      (fk[key]=fk[key]||[]).push(ni);
    }});
    Object.keys(fk).forEach(function(k){{
      var l=fk[k];
      for(var q=0;q+1<l.length;q+=2)rp.push([l[q],l[q+1],true]);
    }});
  }}
  return{{occs:occs,repeat_pairs:rp}};
}}

function _highlightFilter(idx,filter){{
  document.querySelectorAll('.cnt-f[data-fi="'+idx+'"]').forEach(function(s){{
    var active=(s.getAttribute('data-ff')===filter);
    s.style.textDecoration=active?'underline':'';
    s.style.fontWeight=active?'bold':'';
    s.style.fontStyle=active?'italic':'';
    s.style.background=active?'rgba(255,210,60,0.45)':'';
    s.style.borderRadius=active?'3px':'';
    s.style.padding=active?'1px 3px':'';
  }});
}}

function isSmooth(k){{
  if(k<=0)return false;
  while(k%2===0)k/=2;
  while(k%3===0)k/=3;
  return k===1;
}}

function scrollToFirst(m){{
  if(!m.occs||!m.occs[0]||!m.occs[0][0])return;
  _activeOccs=m.occs; _activeOccIdx=0;
  var el=document.getElementById(m.occs[0][0]);
  if(el)el.scrollIntoView({{behavior:'smooth',block:'center'}});
}}

function colorMotif(m){{
  // Legacy: called by addCustomMotif with an object that has .occs and .color
  colorMotifOccs(m.occs,m.color);
}}

function highlight(){{
  document.querySelectorAll('.cnt-f').forEach(function(sp){{
    sp.addEventListener('click',function(e){{
      e.stopPropagation();
      var idx=parseInt(this.getAttribute('data-fi'));
      var filter=this.getAttribute('data-ff');
      var key='auto:'+idx;
      var sameActive=(activeKey===key && activeFilter===filter);
      var detailId='motif-profile-'+idx;
      var existingDetail=document.getElementById(detailId);
      if(existingDetail) existingDetail.remove();
      clearRects(); clearActiveRows();
      var st2=document.getElementById('motif-search-status');
      if(sameActive){{
        activeKey=null; activeFilter='all';
        if(st2){{st2.innerHTML='';}}
      }}else{{
        activeKey=key; activeFilter=filter;
        var row=document.querySelector('#motif-dict tr[data-midx="'+idx+'"]');
        if(row){{row.style.background='#e8f0fe';row.setAttribute('data-active','1');}}
        var inpq=document.getElementById('motif-search-input');
        if(inpq){{var fq=_queryForFilter(idx,filter);if(fq)inpq.value=fq;}}
        _highlightFilter(idx,filter);
        if(st2){{
          var badge2='';
          if(filter==='direct')badge2='<span style="background:#1a7f37;color:#fff;border-radius:3px;padding:1px 5px;font-size:10px">\u00d7direct</span> ';
          else if(filter==='inv')badge2='<span style="background:#c05a00;color:#fff;border-radius:3px;padding:1px 5px;font-size:10px">\u21c5inv</span> ';
          if(filter.charAt(0)==='b')badge2='<span style="background:#3a7;color:#fff;border-radius:3px;padding:1px 5px;font-size:10px">⟨bounded '+filter.slice(1)+'⟩</span> ';
          st2.innerHTML=badge2+'<b>M'+(idx+1)+'</b>';
        }}
        (function(){{
          var data=motifs[idx];
          if(!data||!data.occs)return;
          colorMotifOccs(data.occs,motifs[idx].color);
          var fr=filteredByInv(data,filter);
          colorMotifOccs(fr.occs,motifs[idx].color);
          drawBoxes({{occs:fr.occs,color:motifs[idx].color,repeat_pairs:fr.repeat_pairs,is_volta:motifs[idx].is_volta}});
          scrollToFirst({{occs:fr.occs}});
        }})();
      }}
    }});
  }});
  document.querySelectorAll('#motif-dict tr[data-midx]').forEach(function(row){{
    row.addEventListener('click',function(){{
      var idx=parseInt(this.getAttribute('data-midx'));
      var key='auto:'+idx;
      var wasActive=(activeKey===key && activeFilter==='all');
      var detailId='motif-profile-'+idx;
      var existingDetail=document.getElementById(detailId);
      clearActiveRows();
      if(existingDetail) existingDetail.remove();
      activeFilter='all';
      var st=document.getElementById('motif-search-status');
      if(wasActive){{
        clearRects(); activeKey=null;
        if(st){{st.textContent='';st.innerHTML='';}}
      }}else{{
        activeKey=key;
        this.style.background='#e8f0fe';
        this.setAttribute('data-active','1');
        if(st){{st.innerHTML='<b>M'+(idx+1)+'</b>';}}
        var qs=motifs[idx].queryStr;
        if(qs){{
          var inp=document.getElementById('motif-search-input');
          if(inp){{inp.value=qs;}}
        }}
        (function(){{
          var data=motifs[idx];
          if(!data||!data.occs)return;
          colorMotifOccs(data.occs,motifs[idx].color);
          drawBoxes({{occs:data.occs,color:motifs[idx].color,repeat_pairs:data.repeat_pairs,is_volta:motifs[idx].is_volta}});
          scrollToFirst({{occs:data.occs}});
        }})();
        /* DISABLED: transposition profile detail row
        var prof=motifs[idx].profile;
        if(prof && prof.length>0){{
          var dtr=document.createElement('tr');
          dtr.id=detailId;
          dtr.style.background='#f4f4ff';
          var dtd=document.createElement('td');
          dtd.colSpan=4;
          dtd.style.cssText='padding:3px 10px 5px 20px;font:10px monospace;color:#555;line-height:1.6';
          var html='';
          for(var pi=0;pi<prof.length;pi++){{
            var p=prof[pi];
            var ts=p.transp>=0?'+'+p.transp:String(p.transp);
            var iv=p.inv?'<span style="color:#888">&#x21C5;</span>':'';
            var ds=pi===0?'0':String(p.dist);
            html+='('+iv+'<b>'+ts+'</b>&thinsp;·&thinsp;'+ds+')&ensp;';
          }}
          dtd.innerHTML=html;
          dtr.appendChild(dtd);
          this.parentNode.insertBefore(dtr,this.nextSibling);
        }}
        */
      }}
    }});
  }});
}}

function addCustomMotif(occs,queryStr,repeat_pairs,displayCount,isVolta){{
  var cidx=customMotifs.length;
  var color=CUSTOM_COLORS[cidx%CUSTOM_COLORS.length];
  repeat_pairs=repeat_pairs||[];
  var cnt=displayCount!=null?displayCount:occs.length;
  customMotifs.push({{color:color,occs:occs,repeat_pairs:repeat_pairs,is_volta:isVolta}});
  occs.forEach(function(occ){{
    occ.forEach(function(id){{
      var el=document.getElementById(id);
      if(el)try{{el.setAttribute('fill',color);}}catch(e){{}}
    }});
  }});
  var tbody=document.querySelector('#motif-dict tbody');
  var tr=document.createElement('tr');
  tr.setAttribute('data-cidx',String(cidx));
  tr.style.borderBottom='1px solid #e8e8e8';
  tr.style.cursor='pointer';
  tr.style.background='#fff8f0';
  var nNotes=occs[0]?occs[0].length:'?';
  var esc=queryStr.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  tr.innerHTML=
    '<td style="padding:5px 10px 5px 0;white-space:nowrap">'+
    '<span style="display:inline-block;width:10px;height:10px;border-radius:2px;'+
    'background:'+color+';margin-right:5px;vertical-align:middle"></span>'+
    '<b>M_'+(cidx+1)+'</b></td>'+
    '<td style="padding:5px 16px 5px 0;font-family:monospace;font-size:11px">'+esc+'</td>'+
    '<td style="padding:5px 10px 5px 0;text-align:center">\xd7'+(isSmooth(cnt)&&cnt>=8?'<b>'+cnt+'</b>':String(cnt))+'</td>'+
    '<td style="padding:5px 0;text-align:center;color:#888">'+nNotes+'</td>';
  tbody.insertBefore(tr,tbody.firstChild);
  tr.addEventListener('click',function(){{
    var key='custom:'+cidx;
    var wasActive=(activeKey===key);
    clearActiveRows();
    if(wasActive){{
      clearRects(); activeKey=null;
    }}else{{
      activeKey=key;
      tr.style.background='#e8f0fe';
      tr.setAttribute('data-active','1');
      drawBoxes(customMotifs[cidx]);
      scrollToFirst(customMotifs[cidx]);
    }}
  }});
  clearActiveRows();
  activeKey='custom:'+cidx;
  tr.style.background='#e8f0fe';
  tr.setAttribute('data-active','1');
  drawBoxes({{color:color,occs:occs,repeat_pairs:repeat_pairs,is_volta:isVolta}});
  scrollToFirst({{occs:occs}});
}}

function addVocabMotif(occs,queryStr,repeat_pairs,displayCount,isVolta,vidx){{
  var color=VOCAB_COLORS[vidx%VOCAB_COLORS.length];
  repeat_pairs=repeat_pairs||[];
  vocabMotifs.push({{color:color,occs:occs,repeat_pairs:repeat_pairs,is_volta:isVolta}});
  var cnt=displayCount!=null?displayCount:occs.length;
  var tbody=document.querySelector('#motif-dict tbody');
  if(!tbody)return;
  var tr=document.createElement('tr');
  tr.setAttribute('data-vidx',String(vidx));
  tr.style.cssText='border-bottom:1px solid #e8e8e8;cursor:pointer;background:#f0fff4';
  var nNotes=occs[0]?occs[0].length:'?';
  var esc=queryStr.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  tr.innerHTML=
    '<td style="padding:5px 10px 5px 0;white-space:nowrap">'+
    '<span style="display:inline-block;width:10px;height:10px;border-radius:2px;'+
    'background:'+color+';margin-right:5px;vertical-align:middle"></span>'+
    '<b>R_'+(vidx+1)+'</b></td>'+
    '<td id="vocab-pat-'+vidx+'" style="padding:3px 16px 3px 0">'+
    '<div style="display:flex;align-items:center;gap:8px">'+
    '<span style="font-family:monospace;font-size:11px;color:#aaa">'+esc+'</span></div></td>'+
    '<td style="padding:5px 10px 5px 0;text-align:center">\xd7'+(isSmooth(cnt)&&cnt>=8?'<b>'+cnt+'</b>':String(cnt))+'</td>'+
    '<td style="padding:5px 0;text-align:center;color:#888">'+nNotes+'</td>';
  tbody.appendChild(tr);
  // fetch staff SVG for first occurrence
  if(occs[0]&&occs[0].length){{
    var nidsParam=occs[0].join(',');
    fetch('/staff_svg?nids='+encodeURIComponent(nidsParam))
    .then(function(r){{return r.text();}})
    .then(function(svg){{
      if(!svg)return;
      var patCell=document.getElementById('vocab-pat-'+vidx);
      if(patCell)patCell.innerHTML='<div style="display:flex;align-items:center;gap:8px">'+svg+'</div>';
    }})
    .catch(function(){{}});
  }}
  tr.onmouseover=function(){{if(tr.getAttribute('data-active')!=='1')tr.style.background='#e0f5e0';}};
  tr.onmouseout=function(){{if(tr.getAttribute('data-active')!=='1')tr.style.background='#f0fff4';}};
  tr.addEventListener('click',function(){{
    var key='vocab:'+vidx;
    var wasActive=(activeKey===key);
    clearActiveRows(); clearRects();
    if(wasActive){{
      activeKey=null;
    }}else{{
      activeKey=key;
      tr.style.background='#e8f0fe';
      tr.setAttribute('data-active','1');
      drawBoxes({{color:color,occs:occs,repeat_pairs:repeat_pairs,is_volta:isVolta}});
      scrollToFirst({{occs:occs}});
    }}
  }});
}}

function _tiedQuery(q){{
  // "(" before the first interval: also count occurrences that start on the tail of a tie
  // (the bracketed counts of the dictionary). Only for interval / contour queries.
  var scalePfx='';
  var sm=q.match(/^\\([^)]+\\)/);
  if(sm){{scalePfx=sm[0];q=q.slice(sm[0].length);}}
  var parts=q.split(';');
  if(parts.length<3||!parts[2])return scalePfx+q;
  if(parts[2].charAt(0)==='(')return scalePfx+q;
  parts[2]='('+parts[2];
  return scalePfx+parts.join(';');
}}

function _queryForFilter(idx,filter){{
  // search-field text for a dictionary count: all | direct | inv  and bounded ball | bdirect | binv
  var q=motifs[idx].queryStr;
  if(!q)return '';
  var base=q.replace(/;inv\\s*$/,'').trim();
  var isB=(filter.charAt(0)==='b');
  var f=isB?filter.slice(1):filter;
  var out;
  if(f==='all')out=q;
  else if(f==='direct')out=base;
  else{{var iq=_invertQueryStr(base);out=iq?iq:base;}}
  // the bracketed counts may include inverted tie-tail starts even when the motif itself has no
  // inversions among its regular occurrences (then its queryStr has no ";inv")
  if(isB&&f==='all'&&!/;inv\\s*$/.test(out)&&(motifs[idx].b_inv||[]).some(function(x){{return x;}}))out+=';inv';
  return isB?_tiedQuery(out):out;
}}

function _invertQueryStr(q){{
  // Invert the intervals part of a query string "[(<scale>)]dur;phase;ivs" → same with -ivs
  // Preserve optional (scale) prefix.
  var scalePfx='';
  var sm=q.match(/^\\([^)]+\\)/);
  if(sm){{scalePfx=sm[0];q=q.slice(sm[0].length);}}
  var parts=q.split(';');
  if(parts.length<3)return null;
  var ivPart=parts[2];
  // Check it's an interval/contour pattern (not empty)
  if(!ivPart)return null;
  var invIv=ivPart.replace(/([+\\-])(\\d*)/g,function(m,sign,num){{
    return(sign==='+' ? '-' : '+')+num;
  }});
  if(invIv===ivPart)return null; // nothing changed (no + or -)
  return scalePfx+parts[0]+';'+parts[1]+';'+invIv;
}}

function _findDictMatch(query){{
  // Returns {{idx, filter}} if query matches an existing auto-detected motif, else null.
  // filter: 'direct' | 'inv' | 'all'
  var hasInv=/;inv\\s*$/.test(query);
  var base=query.replace(/;inv\\s*$/,'').trim();
  // optional explicit "(scale)" prefix: if typed, it must equal the motif's; if absent, ignored
  var _pm=base.match(/^\\([^)]*\\)/); var typedPfx=_pm?_pm[0]:'';
  base=base.slice(typedPfx.length);
  // "(" before the first interval = bounded variant (tie-tail starts included)
  var tied=false;
  var _tm=base.match(/^([^;]*;[^;]*;)\\(/);
  if(_tm){{tied=true;base=_tm[1]+base.slice(_tm[0].length);}}
  var invBase=_invertQueryStr(base);
  for(var i=0;i<motifs.length;i++){{
    var mq=motifs[i].queryStr;
    if(!mq)continue;
    // Strip ;inv from dict queryStr before comparing — it may differ from user input
    var mqFull=mq.replace(/;inv\\s*$/,'').trim();
    var _mm=mqFull.match(/^\\([^)]*\\)/); var mPfx=_mm?_mm[0]:'';
    if(typedPfx&&typedPfx!==mPfx)continue;
    var mqBase=mqFull.slice(mPfx.length);
    if(base===mqBase){{
      // Direct match: user typed the motif's own query (with or without ;inv suffix)
      var filter=hasInv?'all':'direct';
      return{{idx:i,filter:(tied?'b':'')+filter,variant:filter,tied:tied}};
    }}
    if(invBase&&invBase===mqBase){{
      // User typed the inverted form of this motif's query (no ;inv = inv-only; ;inv = union)
      var filter2=hasInv?'all':'inv';
      return{{idx:i,filter:(tied?'b':'')+filter2,variant:filter2,tied:tied}};
    }}
  }}
  return null;
}}

window.toggleLowMotifs=function(force){{
  // rare motifs (long patterns) are hidden by default; the link under the table shows / hides them
  var a=document.getElementById('motif-low-link');
  if(!a)return false;
  var rows=document.querySelectorAll('#motif-dict tr.motif-low');
  var show=(typeof force==='boolean')?force:(rows.length&&rows[0].style.display==='none');
  rows.forEach(function(r){{r.style.display=show?'':'none';}});
  var lim=a.getAttribute('data-lim'), n=a.getAttribute('data-n');
  a.innerHTML=show?('hide motifs with occ &lt; '+lim):('show motifs with occ &lt; '+lim+' ('+n+')');
  return false;
}};

function _activateDictRow(match, st){{
  var idx=match.idx; var filter=match.filter; var variant=match.variant;
  var row=document.querySelector('#motif-dict tr[data-midx="'+idx+'"]');
  if(!row)return;
  if(row.classList.contains('motif-low')&&row.style.display==='none')window.toggleLowMotifs(true);
  clearActiveRows(); clearRects();
  activeKey='auto:'+idx; activeFilter=filter;
  row.style.background='#e8f0fe';
  row.setAttribute('data-active','1');
  row.scrollIntoView({{behavior:'smooth',block:'nearest'}});
  _highlightFilter(idx,filter);
  (function(){{
    var data=motifs[idx];
    if(!data||!data.occs)return;
    colorMotifOccs(data.occs,motifs[idx].color);
    var fr2=filteredByInv(data,filter);
    drawBoxes({{occs:fr2.occs,color:motifs[idx].color,repeat_pairs:fr2.repeat_pairs,is_volta:motifs[idx].is_volta}});
    scrollToFirst({{occs:fr2.occs}});
  }})();
  // Status badge
  var label=motifs[idx].queryStr;
  var n=idx+1;
  var badge,bcolor;
  if(variant==='direct'){{badge='\u00d7direct';bcolor='#1a7f37';}}
  else if(variant==='inv'){{badge='\u21c5inv';bcolor='#c05a00';}}
  else{{badge='\u2295all';bcolor='#1a55a0';}}
  if(match.tied)badge='\u27e8'+badge+'\u27e9';
  st.innerHTML='<span style="background:'+bcolor+';color:#fff;border-radius:3px;padding:1px 5px;font-size:10px">'+badge+'</span>'
    +' <b>M'+n+'</b>';
}}

window.transposeScore=function(){{
  var inp=document.getElementById('transpose-input');
  var raw=inp.value.trim()||'0';
  var n=parseInt(raw,10);
  if(isNaN(n)){{inp.style.borderColor='#c0392b';return;}}
  inp.style.borderColor='#27ae60';
  inp.value=(n===0?'':String(n));
  fetch('/transpose',{{method:'POST',headers:{{'Content-Type':'text/plain'}},body:String(n)}})
  .then(function(){{setTimeout(function(){{inp.style.borderColor='#ccc';}},600);}})
  .catch(function(e){{inp.style.borderColor='#c0392b';console.error(e);}});
}};

window.searchMotif=function(){{
  var inp=document.getElementById('motif-search-input');
  var st=document.getElementById('motif-search-status');
  var query=inp.value.trim();
  if(!query)return;
  // Check if query matches an existing dictionary motif
  var match=_findDictMatch(query);
  if(match){{_activateDictRow(match,st);return;}}
  st.style.color='#888'; st.textContent='\u2026';
  fetch('/search',{{method:'POST',headers:{{'Content-Type':'text/plain'}},body:query}})
  .then(function(r){{return r.json();}})
  .then(function(data){{
    if(data.error){{st.style.color='#c0392b';st.textContent=data.error;return;}}
    st.style.color='#888';
    if(data.count===0){{st.textContent='\u041d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u043e';return;}}
    st.textContent='';
    addCustomMotif(data.occs,query,data.repeat_pairs,data.count,data.is_volta);
  }})
  .catch(function(e){{st.style.color='#c0392b';st.textContent=String(e);}});
}};

function _runVocab(){{
  VOCAB_QUERIES.forEach(function(q,vi){{
    (function(qi,vidx){{
      fetch('/search',{{method:'POST',headers:{{'Content-Type':'text/plain'}},body:qi}})
      .then(function(r){{return r.json();}})
      .then(function(data){{
        if(data&&data.count>0)
          addVocabMotif(data.occs,qi,data.repeat_pairs,data.count,data.is_volta,vidx);
      }})
      .catch(function(){{}});
    }})(q,vi);
  }});
}}
window.__motifApi={{motifs:motifs,filteredByInv:filteredByInv,drawBoxes:drawBoxes,clearRects:clearRects,colorMotifOccs:colorMotifOccs}};
function _onReady(){{highlight();_runVocab();}}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',_onReady);
else _onReady();

// ── TSD harmony labels ──────────────────────────────────────────────────────
var tsdLabels={tsd_json};
var tsdNids={tsd_nids_json};
var tsdGen4Labels={tsd_gen4_json};
var tsdGen4Nids={tsd_gen4_nids_json};
var tsdGen8Labels={tsd_gen8_json};
var tsdGen8Nids={tsd_gen8_nids_json};
var TSD_COLOR={{'T':'#2ecc40','S':'#0074d9','D':'#e74c3c'}};
var _tsdElems=[];
var _tsdVisible=false;

function _buildTsdOverlay(){{
  if(_tsdElems.length)return;
  // RLE: collapse consecutive same labels → T2, D3, etc.
  var _runs=[];
  var _ri=0;
  while(_ri<tsdLabels.length){{
    var _rj=_ri+1;
    while(_rj<tsdLabels.length&&tsdLabels[_rj]===tsdLabels[_ri])_rj++;
    _runs.push({{lbl:tsdLabels[_ri],cnt:_rj-_ri,idx:_ri}});
    _ri=_rj;
  }}
  for(var _ti=0;_ti<_runs.length;_ti++){{
    var nid=tsdNids[_runs[_ti].idx];
    var lbl=_runs[_ti].lbl;
    var txt=_runs[_ti].cnt>1?lbl+_runs[_ti].cnt:lbl;
    if(!nid||!lbl)continue;
    var el=document.getElementById(nid);
    if(!el)continue;
    // Find parent SVG
    var svg=el;
    while(svg&&svg.tagName&&svg.tagName.toLowerCase()!=='svg')svg=svg.parentNode;
    if(!svg)continue;
    // Find ancestor system <g class="system">
    var sys=el;
    while(sys&&sys!==svg){{
      if(sys.getAttribute&&sys.getAttribute('class')==='system')break;
      sys=sys.parentNode;
    }}
    if(!sys||sys===svg)sys=null;
    var noteBB=el.getBBox();
    var _sr=svg.getBoundingClientRect(),_vb=svg.viewBox.baseVal;
    var _px=(_sr.width&&_vb&&_vb.width)?_vb.width/_sr.width:0;
    var x=noteBB.x+15*_px;
    var sysBB=sys?sys.getBBox():null;
    var _stf=sys?sys.querySelector('g.staff'):null;
    var _stfH=_stf?_stf.getBBox().height:0;
    var fs=_stfH?_stfH*0.24:(sysBB?sysBB.height*0.12:noteBB.height*4.5);
    var y=sysBB?(sysBB.y+sysBB.height+fs*1.8):(noteBB.y+noteBB.height+fs*2.0);
    var t=document.createElementNS('http://www.w3.org/2000/svg','text');
    t.setAttribute('x',x);
    t.setAttribute('y',y);
    t.setAttribute('text-anchor','start');
    t.setAttribute('font-size',String(fs));
    t.setAttribute('font-family','sans-serif');
    t.setAttribute('font-weight','bold');
    t.setAttribute('fill',TSD_COLOR[lbl]||'#333');
    t.setAttribute('pointer-events','none');
    t.setAttribute('display','none');
    t.textContent=txt;
    svg.appendChild(t);
    _tsdElems.push(t);
  }}
}}

window.toggleTSD=function(){{
  _buildTsdOverlay();
  _tsdVisible=!_tsdVisible;
  for(var _i=0;_i<_tsdElems.length;_i++){{
    _tsdElems[_i].setAttribute('display',_tsdVisible?'inline':'none');
  }}
  var btn=document.getElementById('tsd-btn');
  if(btn){{
    btn.style.background=_tsdVisible?'#fffde7':'#f5f5f5';
    btn.style.borderColor=_tsdVisible?'#e0a800':'#bbb';
    btn.style.fontWeight=_tsdVisible?'bold':'normal';
  }}
  if(_tsdVisible){{var sp=document.getElementById('score-pages');if(sp)sp.scrollIntoView({{behavior:'smooth'}});}}
}};

// ── TSD generated overlays — HTML div approach (no SVG coord conversion) ─────
// Labels are <div> inside #score-pages (position:relative).
// Positions use getBoundingClientRect() in pixels — no viewBox math.
function _buildTsdGenOverlay(labels,nids,rowPx){{
  var container=document.getElementById('score-pages');
  if(!container)return[];
  var elems=[];
  var _CHAR_W=9; // approx px per char in bold 13px sans-serif
  var _PAD=3;    // extra gap after each label
  var _runs=[];var _ri=0;
  while(_ri<labels.length){{
    var _rj=_ri+1;
    while(_rj<labels.length&&labels[_rj]===labels[_ri])_rj++;
    _runs.push({{lbl:labels[_ri],cnt:_rj-_ri,idx:_ri}});
    _ri=_rj;
  }}
  // track last placed x per y-row (keyed by Math.round(y))
  var _lastX={{}};
  for(var _ti=0;_ti<_runs.length;_ti++){{
    var nid=nids[_runs[_ti].idx];
    var lbl=_runs[_ti].lbl;
    var txt=(_runs[_ti].cnt>1?lbl+_runs[_ti].cnt:lbl);
    if(!nid||!lbl)continue;
    var el=document.getElementById(nid);if(!el)continue;
    var svg=el,sys=el;
    while(svg&&svg.tagName.toLowerCase()!=='svg')svg=svg.parentNode;
    if(!svg)continue;
    while(sys&&sys!==svg){{if(sys.getAttribute&&sys.getAttribute('class')==='system')break;sys=sys.parentNode;}}
    if(!sys||sys===svg)sys=null;
    var cBCR=container.getBoundingClientRect();
    var eBCR=el.getBoundingClientRect();
    var refBCR=(sys||svg).getBoundingClientRect();
    var x=eBCR.left-cBCR.left+container.scrollLeft;
    var y=refBCR.bottom-cBCR.top+container.scrollTop+rowPx;
    var yKey=Math.round(y);
    if(_lastX[yKey]!==undefined&&x<_lastX[yKey])x=_lastX[yKey];
    _lastX[yKey]=x+txt.length*_CHAR_W+_PAD;
    var d=document.createElement('div');
    d.textContent=txt;
    d.style.cssText='position:absolute;font:bold 13px sans-serif;opacity:0.65;'
      +'pointer-events:none;display:none;white-space:nowrap;'
      +'color:'+(TSD_COLOR[lbl]||'#333')+';'
      +'left:'+x+'px;top:'+y+'px';
    container.appendChild(d);
    elems.push(d);
  }}
  return elems;
}}

var _tsdGen4Elems=[];var _tsdGen4Visible=false;
var _tsdGen8Elems=[];var _tsdGen8Visible=false;

window.toggleTSDGen4=function(){{
  if(!_tsdGen4Elems.length)_tsdGen4Elems=_buildTsdGenOverlay(tsdGen4Labels,tsdGen4Nids,4);
  _tsdGen4Visible=!_tsdGen4Visible;
  for(var _i=0;_i<_tsdGen4Elems.length;_i++)_tsdGen4Elems[_i].style.display=_tsdGen4Visible?'block':'none';
  var btn=document.getElementById('tsd-gen4-btn');
  if(btn){{btn.style.background=_tsdGen4Visible?'#e8f4fd':'#f5f5f5';btn.style.borderColor=_tsdGen4Visible?'#5ba3d0':'#bbb';btn.style.fontWeight=_tsdGen4Visible?'bold':'normal';}}
  if(_tsdGen4Visible){{var sp=document.getElementById('score-pages');if(sp)sp.scrollIntoView({{behavior:'smooth'}});}}
}};

window.toggleTSDGen8=function(){{
  if(!_tsdGen8Elems.length)_tsdGen8Elems=_buildTsdGenOverlay(tsdGen8Labels,tsdGen8Nids,22);
  _tsdGen8Visible=!_tsdGen8Visible;
  for(var _i=0;_i<_tsdGen8Elems.length;_i++)_tsdGen8Elems[_i].style.display=_tsdGen8Visible?'block':'none';
  var btn=document.getElementById('tsd-gen8-btn');
  if(btn){{btn.style.background=_tsdGen8Visible?'#e8f4fd':'#f5f5f5';btn.style.borderColor=_tsdGen8Visible?'#5ba3d0':'#bbb';btn.style.fontWeight=_tsdGen8Visible?'bold':'normal';}}
  if(_tsdGen8Visible){{var sp=document.getElementById('score-pages');if(sp)sp.scrollIntoView({{behavior:'smooth'}});}}
}};

// Examples folder: put the prepared query into the search field and run it
(function(){{
  var qs={example_query_json};
  if(!qs.length)return;
  function go(i){{
    var inp=document.getElementById('motif-search-input');
    if(!inp||i>=qs.length)return;
    inp.value=qs[i];window.searchMotif();
    setTimeout(function(){{go(i+1);}},800);       // the last query stays active
  }}
  if(document.readyState==='complete')setTimeout(function(){{go(0);}},50);
  else window.addEventListener('load',function(){{setTimeout(function(){{go(0);}},50);}});
}})();
}})();
</script>"""

    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  body {{ background:#fff; margin:0; padding:16px 24px; overflow-x:auto; }}
  svg  {{ display:block; height:auto; }}
  .fn  {{ font:11px monospace; color:#999; margin-bottom:6px; }}
</style>
{reload_js}
{motif_script}
</head>
<body>
<div id="motif-tooltip" style="display:none;position:fixed;background:rgba(0,0,0,0.78);color:#fff;font:12px monospace;padding:4px 8px;border-radius:4px;pointer-events:none;z-index:9999;white-space:nowrap"></div>
<div class="fn">{os.path.basename(path)}</div>
{legend_html}
<div id="score-pages" style="position:relative">{pages}</div>
</body>
</html>"""
    return (html, n_pages, version, all_seqs, _beat_dur_q_s, _pickup_dur_q_s, _search_rpt_info, nid_to_note, beam_of,
            tail_seqs)

# ── background render + update ────────────────────────────────────────────────

def _bring_browser_to_front():
    """Bring the browser window to the foreground after a score finishes loading."""
    global _browser_pid
    if _browser_pid is None:
        return
    try:
        import ctypes, ctypes.wintypes
        hwnds: list = []
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool,
                                             ctypes.wintypes.HWND,
                                             ctypes.wintypes.LPARAM)
        def _cb(hwnd, _):
            if not ctypes.windll.user32.IsWindowVisible(hwnd):
                return True
            if ctypes.windll.user32.GetParent(hwnd):
                return True  # skip child windows
            pid_out = ctypes.wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_out))
            if pid_out.value == _browser_pid:
                hwnds.append(hwnd)
            return True
        ctypes.windll.user32.EnumWindows(EnumWindowsProc(_cb), 0)
        if hwnds:
            hw = hwnds[0]
            ctypes.windll.user32.ShowWindow(hw, 9)        # SW_RESTORE (unminimize)
            ctypes.windll.user32.SetForegroundWindow(hw)
    except Exception:
        pass


def _render_worker(path: str, version: str, queue, transpose_semitones: int = 0):
    """Runs in a subprocess to isolate verovio segfaults from the main process."""
    try:
        (html, n_pages, ver, seqs, beat_dur_q, pickup_dur_q, search_rpt_info, nid_to_note, beam_of,
         tail_seqs) = render_score(path, version, transpose_semitones)
        queue.put(('ok', html, n_pages, ver, seqs, beat_dur_q, pickup_dur_q, search_rpt_info, nid_to_note, beam_of,
                   tail_seqs))
    except Exception as e:
        queue.put(('error', str(e)))


def load_file_bg(path: str, status_cb):
    with _state_lock:
        next_ver = str(int(_state["version"]) + 1)
        _state["version"]      = next_ver  # claim version immediately; prevents two concurrent renders getting same ver
        _state["current_path"] = path
        _tr = _state.get("transpose_semitones", 0)

    ctx   = multiprocessing.get_context('spawn')
    queue = ctx.Queue()
    proc  = ctx.Process(target=_render_worker, args=(path, next_ver, queue, _tr), daemon=True)
    proc.start()

    # Read result BEFORE joining — large HTML payloads fill the pipe buffer
    # causing the child to block on queue.put(), creating a deadlock if we join first.
    try:
        result = queue.get(timeout=60)
    except Exception:
        _was_alive = proc.is_alive()
        proc.terminate()
        proc.join(timeout=3)
        if _was_alive:
            status_cb("ERROR: render timed out", error=True)
        else:
            status_cb(f"ERROR: verovio crashed (exit {proc.exitcode})", error=True)
        return

    proc.join(timeout=5)   # child should exit quickly now

    if result[0] == 'error':
        status_cb(f"ERROR: {result[1]}", error=True)
        return

    _, html, n_pages, ver, seqs, beat_dur_q, pickup_dur_q, search_rpt_info, nid_to_note, beam_of, tail_seqs = result
    with _state_lock:
        _state["html"]            = html
        _state["version"]         = ver
        _state["seqs"]            = seqs
        _state["tail_seqs"]       = tail_seqs
        _state["beat_dur_q"]      = beat_dur_q
        _state["pickup_dur_q"]    = pickup_dur_q
        _state["search_rpt_info"] = search_rpt_info
        _state["nid_to_note"]     = nid_to_note
        _state["beam_of"]         = beam_of
    _notify_sse(ver)
    _bring_browser_to_front()
    status_cb(f"{n_pages} page{'s' if n_pages != 1 else ''} — {os.path.basename(path)}")

# ── metadata ──────────────────────────────────────────────────────────────────

def get_metadata(path: str) -> dict:
    import music21
    info = {}
    try:
        score = music21.converter.parse(path)
        md = score.metadata
        if md:
            info["title"]    = md.title or ""
            info["composer"] = md.composer or ""
        parts = list(score.parts) if hasattr(score, "parts") else []
        info["parts"]    = len(parts)
        info["duration"] = f"{score.highestTime:.1f} beats"
        ts = list(score.recurse().getElementsByClass(music21.meter.TimeSignature))
        info["time_sig"] = str(ts[0]) if ts else ""
        ks = list(score.recurse().getElementsByClass(music21.key.KeySignature))
        info["key"] = str(ks[0]) if ks else ""
    except Exception:
        pass
    return info

# ── tkinter browser ───────────────────────────────────────────────────────────

class FileBrowser(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Kern Files")
        self.update_idletasks()
        sw = self.winfo_screenwidth()
        self.geometry(f"480x800+{sw-480}+0")   # right edge, top
        self.minsize(320, 400)
        self.resizable(True, True)
        self.configure(bg="#1e1e2e")

        self._files        = find_examples_files() + find_generated_files() + find_lilypond_files() + find_kern_files(KERN_DIR) + find_tobis_files() + find_musedata_mxl_files()
        self._current_path = None

        self._build_ui()
        self._populate_list()
        self.after(100, self._load_music21_files)

    def _load_music21_files(self):
        extra = find_music21_files()
        if extra:
            self._files += extra
            self._populate_list()

    def _build_ui(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure("S.TFrame",  background="#252535")
        s.configure("TLabel",    background="#252535", foreground="#cdd6f4",
                     font=("Segoe UI", 9))
        s.configure("H.TLabel",  background="#252535", foreground="#cba6f7",
                     font=("Segoe UI", 10, "bold"))
        s.configure("TEntry",    fieldbackground="#313244", foreground="#cdd6f4",
                     insertcolor="#cdd6f4")
        s.configure("TCombobox", fieldbackground="#313244", foreground="#cdd6f4",
                     selectbackground="#45475a", selectforeground="#cdd6f4")
        s.map("TCombobox", fieldbackground=[("readonly", "#313244")],
              foreground=[("readonly", "#cdd6f4")])
        s.configure("Treeview",  background="#252535", foreground="#cdd6f4",
                     fieldbackground="#252535", rowheight=22,
                     font=("Segoe UI", 9))
        s.map("Treeview", background=[("selected", "#45475a")])

        # metadata strip (top)
        meta = tk.Frame(self, bg="#1a1a2a", pady=4)
        meta.pack(fill=tk.X, padx=6, pady=(6, 0))
        self._meta_labels = {}
        for key in ("title", "composer", "key", "time_sig", "parts", "duration"):
            f = tk.Frame(meta, bg="#1a1a2a")
            f.pack(side=tk.LEFT, padx=8)
            tk.Label(f, text=key.upper().replace("_", " "),
                     bg="#1a1a2a", fg="#6c7086",
                     font=("Segoe UI", 6, "bold")).pack(anchor="w")
            lbl = tk.Label(f, text="—", bg="#1a1a2a", fg="#89dceb",
                           font=("Segoe UI", 8))
            lbl.pack(anchor="w")
            self._meta_labels[key] = lbl

        # file list
        outer = ttk.Frame(self, style="S.TFrame")
        outer.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)

        ttk.Label(outer, text="SCORES", style="H.TLabel").pack(
            pady=(8, 4), padx=8, anchor="w")

        # composer selector
        composers = ['All'] + sorted({_composer_from_rel(r) for r, _ in self._files})
        self._composer_var = tk.StringVar(value='All')
        composer_box = ttk.Combobox(outer, textvariable=self._composer_var,
                                    values=composers, state='readonly')
        composer_box.pack(fill=tk.X, padx=8, pady=(0, 4))
        composer_box.bind('<<ComboboxSelected>>', lambda *_: self._apply_filter())

        # text search
        self._search_var = tk.StringVar()
        self._search_var.trace_add("write", lambda *_: self._apply_filter())
        search_entry = ttk.Entry(outer, textvariable=self._search_var)
        search_entry.pack(fill=tk.X, padx=8, pady=(0, 6))
        self.after(100, search_entry.focus_set)
        search_entry.bind("<Tab>", self._focus_tree)

        self._tree = ttk.Treeview(outer, show="tree", selectmode="browse")
        sb = ttk.Scrollbar(outer, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=sb.set)
        self._tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(8, 0))
        sb.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 4))
        self._tree.bind("<<TreeviewSelect>>", self._on_select)
        self._tree.bind("<Key>", self._on_tree_key)

        self._count_var = tk.StringVar()
        ttk.Label(outer, textvariable=self._count_var,
                  background="#252535", foreground="#6c7086",
                  font=("Segoe UI", 8)).pack(pady=(2, 0))

        # status
        self._status = tk.Text(outer, height=2, bg="#181825", fg="#89dceb",
                               font=("Consolas", 8), relief=tk.FLAT,
                               state=tk.DISABLED, wrap=tk.WORD)
        self._status.pack(fill=tk.X, padx=8, pady=(4, 6))

    def _populate_list(self, files=None):
        self._tree.delete(*self._tree.get_children())
        self._tree.tag_configure('group', foreground='#cba6f7',
                                  font=('Segoe UI', 9, 'bold'))
        file_list = files if files is not None else self._files

        # Group by (composer, cycle)
        groups: dict = {}
        order: list = []
        for rel, full in file_list:
            composer = _composer_from_rel(rel)
            cycle = _cycle_from_rel(rel, composer)
            key = (composer, cycle)
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append((rel, full))

        def _group_sort_key(key):
            import re as _re
            composer, cycle = key
            if composer == 'Examples':
                return (-1, 0, 0, '', cycle or '')        # first place of the menu
            if composer == 'Bach':
                mc = _re.match(r'Cantata BWV (\d+)$', cycle or '')
                if mc:
                    return (0, _BACH_CYCLE_IDX.get('Cantatas', 99), int(mc.group(1)), '')
                return (0, _BACH_CYCLE_IDX.get(cycle or '', 99), 0, cycle or '')
            return (1, 0, 0, composer or '', cycle or '')

        import re as _re2
        sorted_order = sorted(order, key=_group_sort_key)
        total = 0
        use_headers = len(sorted_order) > 1 or (
            sorted_order and sorted_order[0][1] is not None)
        i = 0
        while i < len(sorted_order):
            composer, cycle = sorted_order[i]
            # Non-Bach composer with cycles: 3-level nesting (Composer → Cycle → files)
            if use_headers and composer != 'Bach' and cycle is not None:
                comp_keys = []
                while i < len(sorted_order) and sorted_order[i][0] == composer and sorted_order[i][1] is not None:
                    comp_keys.append(sorted_order[i])
                    i += 1
                comp_total = sum(len(groups[k]) for k in comp_keys)
                comp_node = self._tree.insert('', tk.END,
                                              text=f'{composer}  ({comp_total})',
                                              values=(), tags=('group',))
                self._tree.item(comp_node, open=False)
                for k in comp_keys:
                    _, cy = k
                    gfiles = groups[k]
                    child = self._tree.insert(comp_node, tk.END,
                                              text=f'{cy}  ({len(gfiles)})',
                                              values=(), tags=('group',))
                    self._tree.item(child, open=False)
                    for rel, full in gfiles:
                        self._tree.insert(child, tk.END,
                                          text=os.path.basename(rel), values=(full,))
                    total += len(gfiles)
                continue
            # Cantatas: 3-level nesting (Cantatas → Cantata BWV N → files)
            if use_headers and _re2.match(r'Cantata BWV \d+$', cycle or ''):
                cant_keys = []
                while i < len(sorted_order) and _re2.match(
                        r'Cantata BWV \d+$', sorted_order[i][1] or ''):
                    cant_keys.append(sorted_order[i])
                    i += 1
                cant_total = sum(len(groups[k]) for k in cant_keys)
                cant_node = self._tree.insert('', tk.END,
                                              text=f'Cantatas  ({cant_total})',
                                              values=(), tags=('group',))
                self._tree.item(cant_node, open=False)
                for k in cant_keys:
                    _, cy = k
                    gfiles = groups[k]
                    child = self._tree.insert(cant_node, tk.END,
                                              text=f'{cy}  ({len(gfiles)})',
                                              values=(), tags=('group',))
                    self._tree.item(child, open=False)
                    for rel, full in gfiles:
                        self._tree.insert(child, tk.END,
                                          text=os.path.basename(rel), values=(full,))
                    total += len(gfiles)
                continue
            # Normal 2-level
            group_files = groups[(composer, cycle)]
            # Sort by (BWV number, movement number) for BWV-ordered cycles
            if cycle in ('Keyboard Partitas', 'English Suites', 'French Suites',
                         'Cello Suites', 'Violin Sonatas & Partitas',
                         'Violin Sonatas with Keyboard'):
                def _bwv_mvt_key(pair, _r=_re2):
                    fn = os.path.basename(pair[0])
                    bm = _r.search(r'bwv_?0*(\d+)', fn, _r.I)
                    nums = _r.findall(r'_(\d+)', fn.rsplit('.', 1)[0])
                    return (int(bm.group(1)) if bm else 0,
                            int(nums[-1]) if nums else 0)
                group_files = sorted(group_files, key=_bwv_mvt_key)
            if use_headers:
                label = cycle if cycle else (composer or 'Other')
                header = f'{label}  ({len(group_files)})'
                parent = self._tree.insert('', tk.END, text=header,
                                           values=(), tags=('group',))
                self._tree.item(parent, open=False)
            else:
                parent = ''
            for rel, full in group_files:
                self._tree.insert(parent, tk.END,
                                  text=os.path.basename(rel), values=(full,))
            total += len(group_files)
            i += 1
        self._count_var.set(f"{total} file{'s' if total != 1 else ''}")

    def _all_groups(self):
        """Return all group header item IDs in tree order."""
        result = []
        def _walk(parent=''):
            for iid in self._tree.get_children(parent):
                if 'group' in self._tree.item(iid, 'tags'):
                    result.append(iid)
                    _walk(iid)
        _walk()
        return result

    def _on_tree_key(self, event):
        ch = event.char
        if not ch or not ch.isprintable() or len(ch) != 1:
            return
        ch = ch.lower()
        groups = self._all_groups()
        matching = [iid for iid in groups
                    if self._tree.item(iid, 'text').lower().startswith(ch)]
        if not matching:
            return 'break'
        sel = self._tree.selection()
        cur = sel[0] if sel else None
        if cur in matching:
            target = matching[(matching.index(cur) + 1) % len(matching)]
        else:
            target = matching[0]
        parent = self._tree.parent(target)
        while parent:
            self._tree.item(parent, open=True)
            parent = self._tree.parent(parent)
        self._tree.selection_set(target)
        self._tree.focus(target)
        self._tree.see(target)
        return 'break'

    def _focus_tree(self, _=None):
        self._tree.focus_set()
        children = self._tree.get_children()
        if children:
            # find first selectable item (not a group header)
            for item in children:
                sub = self._tree.get_children(item)
                if sub:
                    self._tree.selection_set(sub[0])
                    self._tree.focus(sub[0])
                    break
                else:
                    self._tree.selection_set(item)
                    self._tree.focus(item)
                    break
        return "break"  # prevent default Tab behaviour

    def _apply_filter(self):
        q = self._search_var.get().lower()
        composer = self._composer_var.get()
        result = self._files
        if composer and composer != 'All':
            result = [(r, f) for r, f in result if _composer_from_rel(r) == composer]
        if q:
            result = [(r, f) for r, f in result if q in r.lower()]
        self._populate_list(result)

    def _on_select(self, _=None):
        sel = self._tree.selection()
        if not sel:
            return
        vals = self._tree.item(sel[0], "values")
        if not vals:
            return  # group header clicked
        path = vals[0]
        if path == self._current_path:
            return
        self._current_path = path
        self._set_status("Rendering…")
        self._update_meta(path)
        threading.Thread(
            target=load_file_bg,
            args=(path, self._status_from_thread),
            daemon=True,
        ).start()

    def _status_from_thread(self, msg, error=False):
        self.after(0, lambda: self._set_status(msg, error=error))

    def _set_status(self, msg, error=False):
        color = "#f38ba8" if error else "#89dceb"
        self._status.config(state=tk.NORMAL, fg=color)
        self._status.delete("1.0", tk.END)
        self._status.insert(tk.END, msg)
        self._status.config(state=tk.DISABLED)

    def _update_meta(self, path):
        try:
            info = get_metadata(path)
        except Exception:
            info = {}
        for k, lbl in self._meta_labels.items():
            lbl.config(text=str(info.get(k, "")) or "—")


# ── entry point ───────────────────────────────────────────────────────────────
def _run_main():
    print("kuku")
    global _browser_pid
    multiprocessing.freeze_support()   # needed for Windows spawn

    if not os.path.isdir(KERN_DIR):
        print(f"kern/ directory not found: {KERN_DIR}")
        raise SystemExit#(1)

    # Kill any existing instance on the same port before binding
    try:
        import urllib.request
        urllib.request.urlopen(
            f"http://127.0.0.1:{SERVER_PORT}/shutdown", timeout=2)
        time.sleep(0.8)  # wait for old process to exit
    except Exception:
        pass  # no old instance running — that's fine

    # start HTTP server
    threading.Thread(target=start_server, daemon=True).start()

    import subprocess

    def _kill_browser():
        """Close all msedge/chrome browser windows via PowerShell Stop-Process."""
        for _proc_name in ('msedge', 'chrome'):
            try:
                subprocess.run(
                    ['powershell', '-Command',
                     f'Get-Process {_proc_name} -ErrorAction SilentlyContinue | Stop-Process -Force'],
                    capture_output=True, timeout=5)
            except Exception:
                pass

    # Close any existing browser before opening a new one
    _kill_browser()
    import time as _time; _time.sleep(0.5)

    # Create browser window first (needs screen size from tkinter)
    _app = FileBrowser()
    _sw  = _app.winfo_screenwidth()
    _sh  = _app.winfo_screenheight()
    _bw  = _sw - 480   # browser fills the left part

    _url = f"http://127.0.0.1:{SERVER_PORT}/"
    _browser_proc = None
    for _exe in [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]:
        if os.path.exists(_exe):
            _browser_proc = subprocess.Popen([_exe, "--new-window",
                              "--window-position=0,0",
                              f"--window-size={_bw},{_sh}", _url])
            _browser_pid = _browser_proc.pid
            break
    if _browser_proc is None:
        webbrowser.open(_url)

    def _on_close():
        _kill_browser()
        _app.destroy()

    _app.protocol("WM_DELETE_WINDOW", _on_close)
    _app.attributes('-topmost', True)
    _app.after(200, lambda: _app.attributes('-topmost', False))
    _app.mainloop()


if __name__ == '__main__':
    _run_main()
