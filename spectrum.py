"""
Dashboard spectrum view: drives spectool_raw (Wi-Spy) or rfe_raw (RF Explorer) and serves the /spectre page.
The device can be plugged into this machine or into any sensor listed in sensors.json (over SSH).
Source "sensor" = Wi-Spy on that sensor; "sensor:rfe" = RF Explorer on that sensor.
Standard library only. One capture at a time.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ServerAliveInterval=5", "-o", "LogLevel=ERROR"]


def ssh_args(sensor: dict, default_host: str, command: str) -> list[str]:
    dest = f"{sensor.get('user', 'root')}@{sensor.get('host', default_host)}"
    args = ["ssh", *SSH_OPTS]
    if sensor.get("port"):
        args += ["-p", str(int(sensor["port"]))]
    if sensor.get("identity_file"):
        args += ["-i", os.path.expanduser(sensor["identity_file"])]
    return [*args, dest, command]

BASE = Path(__file__).resolve().parent
CAPTURES = BASE / "captures"
SENSORS = BASE / "sensors.json"
LOCAL = "local"
HISTORY = 240            # sweeps kept in memory
IDLE_STOP_S = 30         # stop when no page is watching and nothing is recording
NO_DATA_STOP_S = 15      # stop when the device stops producing data
RECORD_MAX_S = 24 * 3600
RANGE_RE = re.compile(r'Range (\d+): "([^"]+)" (\d+)MHz-(\d+)MHz @ ([\d.]+)(KHz|MHz), (\d+) samples')
FILE_RE = re.compile(r"^(veille_(?:[A-Za-z0-9-]+_)?[0-9]+_[0-9]{8}-[0-9]{6}\.csv|spectre_(?:[A-Za-z0-9-]+_)?[0-9]+_[0-9]{8}-[0-9]{6}\.csv\.gz|[A-Za-z0-9_.-]+_[0-9.]+GHz_ch[0-9]+_[0-9]{8}-[0-9]{6}\.pcap)$")

_lock = threading.Lock()
_ranges: list[dict] = []
_device = ""
_ranges_source = ""
_state: dict = {"proc": None, "source": LOCAL, "range": None, "seq": 0, "sweeps": deque(maxlen=HISTORY), "maxhold": None,
                "error": "", "last_poll": 0.0, "last_data": 0.0, "rec": None, "rec_name": "", "rec_start": 0.0,
                "rec_count": 0, "watch": None}
WATCH_MIN_SWEEPS = 20     # sweeps needed to build the baseline
WATCH_REPEAT_S = 10       # same frequency (within 1 MHz) reported at most once per period


def parse_ranges(text: str) -> tuple[str, list[dict]]:
    dev = re.search(r"Device \d+: (.+)", text)
    found = []
    for m in RANGE_RE.finditer(text):
        step = float(m.group(5)) / (1000 if m.group(6) == "KHz" else 1)
        found.append({"id": int(m.group(1)), "name": m.group(2), "start": int(m.group(3)), "end": int(m.group(4)),
                      "step": step, "samples": int(m.group(7))})
    return (dev.group(1).strip() if dev else ""), found


def parse_sweep(line: str, samples: int) -> list[int] | None:
    if line.startswith("debug") or ":" not in line:
        return None
    values = [int(v) for v in re.findall(r"-?\d+", line.split(":", 1)[1])]
    return values if len(values) == samples else None


def _sensors() -> dict:
    try:
        return json.loads(SENSORS.read_text(encoding="utf-8")).get("sensors", {})
    except (OSError, ValueError):
        return {}


RFE = ":rfe"


def _tool(source: str) -> tuple[str, str]:
    """(sensor name, tool) from the source id."""
    if source.endswith(RFE):
        return source[: -len(RFE)], "rfe_raw"
    return source, "spectool_raw"


def sources() -> list[dict]:
    """Where to look for a device: this machine if spectools is installed, then each sensor (Wi-Spy and RF Explorer)."""
    found = [{"id": LOCAL, "name": "Wi-Spy · local"}] if shutil.which("spectool_raw") else []
    for n, c in _sensors().items():
        found += [{"id": n, "name": f"Wi-Spy · {n} · {c.get('host', n)}"},
                  {"id": n + RFE, "name": f"RF Explorer · {n} · {c.get('host', n)}"}]
    return found


def _argv(source: str, *tool_args: str) -> list[str]:
    """spectool_raw or rfe_raw command, local or over SSH. The source must be listed in sensors.json."""
    if source == LOCAL:
        return ["spectool_raw", *tool_args]
    name, tool = _tool(source)
    sensor = _sensors().get(name)
    if sensor is None:
        raise ValueError(f"unknown source: {source}")
    return ssh_args(sensor, name, "exec " + shlex.join([tool, *tool_args]) + " 2>&1")


def list_ranges(source: str = LOCAL) -> tuple[str, list[dict]]:
    """Device ranges. Reuses the known result during a capture (device busy)."""
    global _device, _ranges, _ranges_source
    with _lock:
        if _state["proc"] is not None and _state["source"] == source and _ranges_source == source and _ranges:
            return _device, _ranges
    if source == LOCAL and not shutil.which("spectool_raw"):
        raise RuntimeError("spectool_raw not found: install the spectools package")
    # -l can hang after listing: output collected before the timeout is still valid.
    argv = _argv(source, "-l")
    if source != LOCAL:
        argv[-1] = "timeout 6 " + argv[-1].removeprefix("exec ")
    try:
        done = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=8 if source == LOCAL else 18)
        out, err = done.stdout, done.stderr
    except subprocess.TimeoutExpired as e:
        out, err = (e.stdout or b"").decode(errors="replace"), ""
    if source != LOCAL and "not found" in out:
        name, tool = _tool(source)
        raise RuntimeError(f"{tool} is not installed on {name}")
    if source.endswith(RFE) and "RF Explorer" not in out and out.strip():
        raise RuntimeError(out.strip().splitlines()[-1][:200])
    dev, found = parse_ranges(out)
    if not found:
        if source != LOCAL and err.strip():
            raise RuntimeError(f"{source} unreachable: {err.strip()[:200]}")
        raise RuntimeError("no device found (plugged in? USB permissions? another program using it?)")
    with _lock:
        _device, _ranges, _ranges_source = dev, found, source
    return dev, found


def _close_record() -> None:
    if _state["rec"] is not None:
        _state["rec"].close()
    _state["rec"] = None


def _close_watch() -> None:
    w = _state["watch"]
    if w is not None and w["file"] is not None:
        w["file"].close()
        w["file"] = None
    if w is not None:
        w["active"] = False


def _watch_sweep(sweep: list[int]) -> None:
    """Compare a sweep to the baseline; each group of points above baseline + margin = one event."""
    w, r = _state["watch"], _state["range"]
    if w is None or not w["active"]:
        return
    base, margin, now = w["baseline"], w["margin"], time.time()
    i, n = 0, len(sweep)
    while i < n:
        if sweep[i] <= base[i] + margin:
            i += 1
            continue
        j = i
        while j + 1 < n and sweep[j + 1] > base[j + 1] + margin:
            j += 1
        k = max(range(i, j + 1), key=lambda x: sweep[x] - base[x])
        f = r["start"] + k * r["step"]
        key = round(f)
        if now - w["seen"].get(key, 0) >= WATCH_REPEAT_S:
            w["seen"][key] = now
            ev = {"t": now, "f": round(f, 2), "level": sweep[k], "delta": sweep[k] - base[k],
                  "width": round((j - i + 1) * r["step"], 2)}
            w["events"].append(ev)
            w["count"] += 1
            if w["file"] is not None:
                w["file"].write(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))},{ev['f']},{ev['level']},{ev['delta']},{ev['width']}\n")
                w["file"].flush()
        i = j + 1


def _stop_locked(error: str = "") -> None:
    proc = _state["proc"]
    _state["proc"] = None
    if proc is not None and proc.poll() is None:
        proc.terminate()
    _close_record()
    _close_watch()
    if error:
        _state["error"] = error


def _reader(proc: subprocess.Popen, samples: int) -> None:
    other: deque[str] = deque(maxlen=3)
    for line in proc.stdout:
        sweep = parse_sweep(line, samples)
        if sweep is None:
            if line.strip() and not line.startswith("debug"):
                other.append(line.strip())
            continue
        with _lock:
            if _state["proc"] is not proc:
                return
            _state["seq"] += 1
            _state["sweeps"].append((_state["seq"], sweep))
            hold = _state["maxhold"]
            _state["maxhold"] = sweep if hold is None else [max(a, b) for a, b in zip(hold, sweep)]
            _state["last_data"] = time.time()
            _watch_sweep(sweep)
            if _state["rec"] is not None:
                _state["rec"].write(f"{time.time():.1f}," + ",".join(map(str, sweep)) + "\n")
                _state["rec_count"] += 1
                if _state["rec_count"] % 60 == 0:
                    _state["rec"].flush()
    proc.wait()
    with _lock:
        if _state["proc"] is proc:
            _stop_locked(f"{_tool(_state['source'])[1]} stopped (code {proc.returncode}): {' / '.join(other)}"[:300])


def _watchdog(proc: subprocess.Popen) -> None:
    while True:
        time.sleep(3)
        with _lock:
            if _state["proc"] is not proc:
                return
            now = time.time()
            if now - _state["last_data"] > NO_DATA_STOP_S:
                _stop_locked(f"no data from the device for {NO_DATA_STOP_S} s")
            elif _state["rec"] is None and not (_state["watch"] or {}).get("active") and now - _state["last_poll"] > IDLE_STOP_S:
                _stop_locked()
            elif _state["rec"] is not None and now - _state["rec_start"] > RECORD_MAX_S:
                _close_record()


def start(range_id: int, source: str = LOCAL) -> dict:
    _, ranges = list_ranges(source)
    rng = next((r for r in ranges if r["id"] == range_id), None)
    if rng is None:
        raise ValueError(f"unknown range: {range_id}")
    with _lock:
        _stop_locked()
        cmd = _argv(source, "-r", str(range_id))
        if source != LOCAL and not source.endswith(RFE):
            cmd[-1] = cmd[-1].replace("exec spectool_raw", "exec stdbuf -oL spectool_raw", 1)
        elif shutil.which("stdbuf"):
            cmd = ["stdbuf", "-oL", *cmd]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        now = time.time()
        _state.update(proc=proc, source=source, range=rng, seq=0, sweeps=deque(maxlen=HISTORY), maxhold=None, error="",
                      last_poll=now, last_data=now)
    threading.Thread(target=_reader, args=(proc, rng["samples"]), daemon=True).start()
    threading.Thread(target=_watchdog, args=(proc,), daemon=True).start()
    return {"ok": True}


def command(p: dict) -> dict:
    action = p.get("action")
    if action == "start":
        return start(int(p.get("range", 0)), str(p.get("source", LOCAL)))
    with _lock:
        if action == "stop":
            _stop_locked()
        elif action == "reset":
            _state["maxhold"] = None
        elif action == "record_start":
            if _state["proc"] is None:
                raise ValueError("start the spectrum before recording")
            if _state["rec"] is None:
                r = _state["range"]
                CAPTURES.mkdir(exist_ok=True)
                origin = "" if _state["source"] == LOCAL else re.sub(r"[^A-Za-z0-9-]", "-", _state["source"]) + "_"
                name = f"spectre_{origin}{r['id']}_{time.strftime('%Y%m%d-%H%M%S')}.csv.gz"
                _state["rec"] = gzip.open(CAPTURES / name, "wt", encoding="ascii")
                _state["rec"].write(f"# {r['name']}; source={_state['source']}; start_mhz={r['start']}; step_mhz={r['step']}; points={r['samples']}\n")
                _state.update(rec_name=name, rec_start=time.time(), rec_count=0)
        elif action == "record_stop":
            _close_record()
        elif action == "watch_start":
            if _state["proc"] is None:
                raise ValueError("start the spectrum before the watchdog")
            hist = [v for _, v in _state["sweeps"]]
            if len(hist) < WATCH_MIN_SWEEPS:
                raise ValueError(f"baseline: wait for at least {WATCH_MIN_SWEEPS} sweeps ({len(hist)} so far)")
            hist = hist[-120:]
            # Baseline = 90th percentile of each point: a rare intermittent signal already present stays below the baseline.
            base = [sorted(col)[int(len(col) * 0.9)] for col in zip(*hist)]
            margin = max(3, min(30, int(p.get("margin", 10))))
            _close_watch()
            r = _state["range"]
            CAPTURES.mkdir(exist_ok=True)
            origin = "" if _state["source"] == LOCAL else re.sub(r"[^A-Za-z0-9-]", "-", _state["source"]) + "_"
            name = f"veille_{origin}{r['id']}_{time.strftime('%Y%m%d-%H%M%S')}.csv"
            fh = (CAPTURES / name).open("w", encoding="utf-8")
            fh.write(f"# {r['name']}; source={_state['source']}; margin_db={margin}; baseline=90th percentile of {len(hist)} sweeps\n"
                     "heure,frequence_mhz,niveau_dbm,ecart_db,largeur_mhz\n")
            _state["watch"] = {"active": True, "margin": margin, "baseline": base, "events": deque(maxlen=200), "count": 0,
                               "seen": {}, "file": fh, "name": name, "start": time.time()}
        elif action == "watch_stop":
            _close_watch()
        else:
            raise ValueError(f"unknown action: {action}")
    return {"ok": True}


def status(since: int) -> dict:
    with _lock:
        _state["last_poll"] = time.time()
        fresh = [(s, v) for s, v in _state["sweeps"] if s > since]
        return {
            "running": _state["proc"] is not None, "source": _state["source"], "range": _state["range"], "error": _state["error"],
            "seq": _state["seq"], "sweeps": [v for _, v in fresh], "maxhold": _state["maxhold"],
            "recording": _state["rec"] is not None, "rec_name": _state["rec_name"], "rec_count": _state["rec_count"],
            "watch": _watch_status(),
        }


def _watch_status() -> dict | None:
    w = _state["watch"]
    if w is None:
        return None
    return {"active": w["active"], "margin": w["margin"], "count": w["count"], "name": w["name"], "start": w["start"],
            "baseline": w["baseline"], "events": list(w["events"])[-30:][::-1]}


def files() -> list[dict]:
    if not CAPTURES.is_dir():
        return []
    found = [f for f in CAPTURES.iterdir() if FILE_RE.match(f.name)]
    found.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return [{"name": f.name, "kb": round(f.stat().st_size / 1024)} for f in found[:20]]


def handle_get(h, path: str, q: dict, lang: str = "en") -> bool:
    """Handles the spectrum routes. Returns False if the route is not ours."""
    if path == "/spectre":
        h.send(200, page(lang).encode(), "text/html")
    elif path == "/api/spectrum":
        h.send(200, status(int(q.get("since", 0))))
    elif path == "/api/spectrum/sources":
        with _lock:
            active = _state["source"] if _state["proc"] is not None else ""
        h.send(200, {"sources": sources(), "active": active})
    elif path == "/api/spectrum/ranges":
        try:
            dev, ranges = list_ranges(q.get("source", LOCAL))
            h.send(200, {"ok": True, "device": dev, "ranges": ranges, "files": files()})
        except (RuntimeError, ValueError) as e:
            h.send(200, {"ok": False, "error": str(e), "ranges": [], "files": files()})
    elif path == "/api/spectrum/file":
        name = q.get("name", "")
        target = CAPTURES / name
        if not FILE_RE.match(name) or not target.is_file():
            h.send(404, {"ok": False, "error": "unknown file"})
        else:
            h.send_response(200)
            h.send_header("Content-Type", "application/octet-stream")
            h.send_header("Content-Disposition", f'attachment; filename="{name}"')
            h.send_header("Content-Length", str(target.stat().st_size))
            h.end_headers()
            with target.open("rb") as f:
                shutil.copyfileobj(f, h.wfile)
    else:
        return False
    return True


LABELS = {
    "fr": dict(title="Spectre", back="← Tableau de bord", source="Source", local="cette machine", range="Plage", start="Démarrer", stop="Arrêter",
               reset="Effacer le maximum", rec="Enregistrer", recstop="Arrêter l'enregistrement", live="Niveau actuel",
               hold="Maximum", wf="Cascade (le plus récent en haut)", files="Enregistrements", nofile="Aucun.",
               off="Arrêté", on="En cours", recording="Enregistrement", sweeps="balayages", ch="canal",
               unit="Niveaux indicatifs, non étalonnés. Une courte rafale peut passer entre deux balayages.", sweep_s="balayages/s",
               occ="Occupation par canal (énergie, tous signaux confondus)", occ_ch="Canal", occ_mean="Occupation", occ_peak="Point le plus occupé",
               occ_wait="Collecte en cours…", narrow="bande étroite ?",
               w_title="Veille (changements à signaler)", w_start="Lancer la veille", w_stop="Arrêter la veille", w_margin="Marge",
               w_off="Inactive. La référence est prise sur les derniers balayages au lancement : lancer quand le spectre est « normal ».",
               w_on="Active depuis {t} · marge {m} dB · {n} événements · {f}", w_none="Aucun changement depuis le lancement.",
               w_h=["Heure", "Fréquence", "Niveau", "Écart", "Largeur", "Canal"], w_line="Seuil de veille",
               w_note="Signale tout point qui dépasse la référence (90e centile des balayages au lancement) de plus que la marge. La veille continue même si la page est fermée ; le journal est dans Enregistrements.",
               occ_note="Part estimée du temps où l'énergie dépasse {thr} dBm (plancher + 10 dB), sur {n} balayages. Ne distingue pas le Wi-Fi du non-Wi-Fi. « Bande étroite ? » signale un point nettement plus occupé que le reste du canal : à confirmer."),
    "en": dict(title="Spectrum", back="← Dashboard", source="Source", local="this machine", range="Range", start="Start", stop="Stop",
               reset="Clear max hold", rec="Record", recstop="Stop recording", live="Current level",
               hold="Max hold", wf="Waterfall (newest on top)", files="Recordings", nofile="None.",
               off="Stopped", on="Running", recording="Recording", sweeps="sweeps", ch="channel",
               unit="Indicative, uncalibrated levels. A short burst can fall between two sweeps.", sweep_s="sweeps/s",
               occ="Channel occupancy (energy, all signals combined)", occ_ch="Channel", occ_mean="Occupancy", occ_peak="Most occupied point",
               occ_wait="Collecting…", narrow="narrowband?",
               w_title="Watchdog (changes worth attention)", w_start="Start watching", w_stop="Stop watching", w_margin="Margin",
               w_off="Inactive. The baseline is taken from recent sweeps at start: start it while the spectrum is \"normal\".",
               w_on="Active since {t} · margin {m} dB · {n} events · {f}", w_none="No change since start.",
               w_h=["Time", "Frequency", "Level", "Delta", "Width", "Channel"], w_line="Watch threshold",
               w_note="Flags any point exceeding the baseline (90th percentile of sweeps at start) by more than the margin. Keeps running when the page is closed; the log is under Recordings.",
               occ_note="Estimated share of time energy exceeds {thr} dBm (floor + 10 dB), over {n} sweeps. Does not separate Wi-Fi from non-Wi-Fi. \"Narrowband?\" flags a point far busier than the rest of the channel: to be confirmed."),
}


def page(lang: str = "en") -> str:
    labels = LABELS.get(lang, LABELS["fr"])
    return PAGE.replace("__LANG__", lang).replace("__TITLE__", labels["title"]).replace("__LABELS__", json.dumps(labels))


PAGE = r"""<!doctype html><html lang="__LANG__"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>__TITLE__</title>
<style>
:root{--bg:#15171b;--card:#1f2228;--line:#2e333b;--txt:#e6e8eb;--mut:#8c96a3;--brass:#c9a227;--ok:#1fa88a;--bad:#d64545}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Helvetica Neue",sans-serif}
header{display:flex;align-items:center;gap:16px;padding:18px 28px;border-bottom:1px solid var(--line)}h1{font-size:18px;margin:0}
a{color:var(--brass);text-decoration:none}main{padding:22px 28px;display:grid;gap:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px}
.card h2{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--mut);margin:0 0 12px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
select,button{font:inherit;color:var(--txt);background:#262a31;border:1px solid var(--line);border-radius:8px;padding:7px 10px}
button{cursor:pointer;font-weight:600}button:disabled{opacity:.4;cursor:default}.go{background:var(--brass);color:#1c1f24;border:0}
.pill{margin-left:auto;padding:8px 16px;border-radius:999px;font-weight:700;background:#3b1d1f;color:#ff9b9b}.pill.on{background:#123d33;color:#7ff0cf}.pill.rec{background:#4a1a1d;color:#ffb0b0}
.mut{color:var(--mut)}.err{color:var(--bad);margin-top:10px}canvas{display:block}#chart{width:100%;height:320px}
#wf{margin-left:46px;width:calc(100% - 58px);height:300px;image-rendering:pixelated;background:#0b0c0e}
#wev table{border-collapse:collapse}#wev th{font-weight:400;color:var(--mut);text-align:left;padding:0 18px 6px 0}#wev td{padding:2px 18px 2px 0;color:var(--txt);font-variant-numeric:tabular-nums}
#occ table{width:100%;border-collapse:collapse}#occ th{font-weight:400;color:var(--mut);text-align:left;padding:0 10px 6px 0}#occ td{padding:2px 10px 2px 0;white-space:nowrap}
#occ .pk{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums;min-width:150px}#occ .n{width:64px;text-align:right;font-variant-numeric:tabular-nums}#occ .t{width:100%;min-width:120px}#occ .tr{height:10px;background:#262a31;border-radius:4px}#occ .fl{height:10px;background:var(--brass);border-radius:4px}
.key span{display:inline-block;width:18px;height:3px;vertical-align:middle;margin:0 6px 0 14px}
</style></head><body>
<header><h1 id="h"></h1><a id="back" href="/"></a><span class="mut" id="dev"></span><div id="pill" class="pill"></div></header>
<main>
<section class="card"><div class="row"><label><span id="ls"></span> <select id="source"></select></label><label><span id="lr"></span> <select id="range"></select></label>
 <button class="go" id="start"></button><button id="stop"></button><button id="reset"></button><button id="rec"></button>
 <span class="mut" id="info"></span></div><div id="err" class="err"></div></section>
<section class="card"><h2><span id="t1"></span><span class="key"><span style="background:#7ff0cf"></span><b id="k1" style="font-weight:400"></b><span style="background:#c9a227"></span><b id="k2" style="font-weight:400"></b></span></h2>
 <canvas id="chart"></canvas><div class="mut" id="hover" style="min-height:20px;margin-top:6px"></div></section>
<section class="card"><h2 id="t4"></h2><div id="occ" class="mut"></div><p class="mut" id="occnote" style="margin-bottom:0"></p></section>
<section class="card"><h2 id="wt"></h2><div class="row"><label><span id="wml"></span> <select id="wm"><option>6</option><option selected>10</option><option>15</option><option>20</option></select> dB</label>
 <button id="wbtn"></button><span class="mut" id="winfo"></span></div><div id="wev" class="mut" style="margin-top:10px"></div><p class="mut" id="wnote" style="margin-bottom:0"></p></section>
<section class="card"><h2 id="t2"></h2><canvas id="wf"></canvas></section>
<section class="card"><h2 id="t3"></h2><div id="files" class="mut"></div><p class="mut" id="note" style="margin-bottom:0"></p></section>
</main>
<script>
const L=__LABELS__,$=id=>document.getElementById(id);
const YMIN=-120,YMAX=-20,M={l:46,r:12,t:10,b:28};
const OCC_N=120,OCC_MIN=10,MARGIN_DB=10,HALF_MHZ=10;
let R=null,seq=0,cur=null,hold=null,rate=[],hx=null,occ=[],W=null;
$("wt").textContent=L.w_title;$("wml").textContent=L.w_margin;$("wnote").textContent=L.w_note;
$("h").textContent=L.title;$("back").textContent=L.back;$("ls").textContent=L.source;$("lr").textContent=L.range;$("start").textContent=L.start;$("stop").textContent=L.stop;
$("reset").textContent=L.reset;$("t1").textContent=L.title;$("k1").textContent=L.live;$("k2").textContent=L.hold;$("t2").textContent=L.wf;$("t3").textContent=L.files;$("t4").textContent=L.occ;$("note").textContent=L.unit;
const api=(p,b)=>fetch(p,b?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b)}:{}).then(r=>r.json());
const cmd=b=>api("/api/spectrum",b).then(r=>{if(r.ok===false)$("err").textContent=r.error;return r});
function channels(r){const out=[];
 if(r.start<3000){for(const c of [1,6,11])out.push([c,2407+5*c])}
 else if(r.start>=5925){for(let c=1;c<=233;c+=4)out.push([c,5950+5*c])}
 else{const c5=[];for(let c=36;c<=64;c+=4)c5.push(c);for(let c=100;c<=144;c+=4)c5.push(c);for(let c=149;c<=177;c+=4)c5.push(c);for(const c of c5)out.push([c,5000+5*c])}
 return out.filter(([,f])=>f>=r.start&&f<=r.end)}
function draw(){const c=$("chart"),w=c.clientWidth,h=c.clientHeight,d=devicePixelRatio||1;c.width=w*d;c.height=h*d;const g=c.getContext("2d");g.scale(d,d);
 g.font="11px -apple-system,sans-serif";const pw=w-M.l-M.r,ph=h-M.t-M.b,y=v=>M.t+(YMAX-v)/(YMAX-YMIN)*ph;
 g.fillStyle="#8c96a3";g.strokeStyle="#2e333b";g.lineWidth=1;
 for(let v=YMIN;v<=YMAX;v+=20){g.beginPath();g.moveTo(M.l,y(v));g.lineTo(w-M.r,y(v));g.stroke();g.fillText(v,12,y(v)+4)}
 if(!R)return;const x=f=>M.l+(f-R.start)/(R.end-R.start)*pw;
 const chs=channels(R),every=chs.length>16?2:1;
 chs.forEach(([n,f],i)=>{g.strokeStyle="#262a31";g.beginPath();g.moveTo(x(f),M.t);g.lineTo(x(f),M.t+ph);g.stroke();if(i%every==0){g.fillText(n,x(f)-7,h-14)}});
 g.fillText(R.start+" MHz",M.l,h-1);const e=R.end+" MHz";g.fillText(e,w-M.r-g.measureText(e).width,h-1);
 const line=(a,col,lw)=>{if(!a)return;g.strokeStyle=col;g.lineWidth=lw;g.beginPath();a.forEach((v,i)=>{const X=x(R.start+i*R.step),Y=y(Math.max(YMIN,Math.min(YMAX,v)));i?g.lineTo(X,Y):g.moveTo(X,Y)});g.stroke()};
 line(hold,"#c9a227",1);
 if(W&&W.active&&W.baseline&&W.baseline.length==R.samples){g.setLineDash([4,4]);line(W.baseline.map(v=>v+W.margin),"#d64545",1);g.setLineDash([])}
 line(cur,"#7ff0cf",1.4);
 if(hx!==null&&cur){const i=Math.max(0,Math.min(cur.length-1,Math.round(((hx-M.l)/pw*(R.end-R.start))/R.step)));g.strokeStyle="#8c96a3";g.lineWidth=1;g.beginPath();g.moveTo(hx,M.t);g.lineTo(hx,M.t+ph);g.stroke();
  const f=R.start+i*R.step,near=chs.reduce((b,a)=>!b||Math.abs(a[1]-f)<Math.abs(b[1]-f)?a:b,null);
  $("hover").textContent=`${f.toFixed(1)} MHz · ${L.live} ${cur[i]} dBm · ${L.hold} ${hold?hold[i]:"—"} dBm`+(near?` · ${L.ch} ${near[0]}`:"")}}
function occupancy(sweeps,r){const all=sweeps.flat().sort((a,b)=>a-b),thr=all[Math.floor(all.length*.1)]+MARGIN_DB;
 const busy=new Array(r.samples).fill(0);sweeps.forEach(a=>a.forEach((v,i)=>{if(v>thr)busy[i]++}));
 const rows=channels(r).map(([n,f])=>{const a=Math.max(0,Math.ceil((f-HALF_MHZ-r.start)/r.step)),b=Math.min(r.samples-1,Math.floor((f+HALF_MHZ-r.start)/r.step));
  let sum=0,top=0,ti=a;for(let i=a;i<=b;i++){sum+=busy[i];if(busy[i]>top){top=busy[i];ti=i}}
  const mean=b>=a?100*sum/(b-a+1)/sweeps.length:0,peak=100*top/sweeps.length;return {n,mean,peak,pf:top?r.start+ti*r.step:null,narrow:peak>=30&&peak>=3*mean}});
 return {thr,rows}}
function drawOcc(){const box=$("occ");if(!R||occ.length<OCC_MIN){box.textContent=R&&occ.length?L.occ_wait:"";$("occnote").textContent="";return}
 const {thr,rows}=occupancy(occ,R);$("occnote").textContent=L.occ_note.replace("{thr}",thr).replace("{n}",occ.length);
 box.innerHTML=`<table><tr><th>${L.occ_ch}</th><th colspan="2">${L.occ_mean}</th><th class="pk">${L.occ_peak}</th><th></th></tr>`+rows.map(r=>`<tr title="${L.occ_ch} ${r.n} · ${L.occ_mean} ${r.mean.toFixed(1)} % · ${L.occ_peak} ${r.peak.toFixed(0)} %${r.pf?" @ "+r.pf.toFixed(1)+" MHz":""}"><td style="color:var(--txt)">${r.n}</td><td class="t"><div class="tr"><div class="fl" style="width:${Math.min(100,r.mean)}%"></div></div></td><td class="n" style="color:var(--txt)">${r.mean.toFixed(0)} %</td><td class="pk">${r.peak.toFixed(0)} %${r.pf?` <span style="color:var(--mut)">@ ${r.pf.toFixed(0)} MHz</span>`:""}</td><td style="min-width:110px">${r.narrow?L.narrow:""}</td></tr>`).join("")+"</table>"}
function color(v){const t=Math.max(0,Math.min(1,(v+110)/70));const s=[[11,12,14],[20,60,120],[31,168,138],[230,200,60],[214,69,69]];const p=t*(s.length-1),i=Math.min(s.length-2,Math.floor(p)),k=p-i;return s[i].map((a,j)=>a+(s[i+1][j]-a)*k)}
function wfRow(sweep){const c=$("wf"),g=c.getContext("2d");g.drawImage(c,0,1);const im=g.createImageData(c.width,1);sweep.forEach((v,i)=>{const [r,gr,b]=color(v);im.data.set([r,gr,b,255],i*4)});g.putImageData(im,0,0)}
function setRange(r){R=r;occ=[];const c=$("wf");if(r&&c.width!=r.samples){c.width=r.samples;c.height=240}}
async function poll(){let s;try{s=await api("/api/spectrum?since="+seq)}catch(e){return}
 if(s.seq<seq)seq=0;if(s.range&&(!R||R.id!=s.range.id||R.samples!=s.range.samples)){setRange(s.range);$("wf").getContext("2d").clearRect(0,0,$("wf").width,$("wf").height)}
 if(s.sweeps.length){s.sweeps.forEach(wfRow);occ=occ.concat(s.sweeps).slice(-OCC_N);drawOcc();cur=s.sweeps[s.sweeps.length-1];const n=Date.now();if(seq)rate.push([n,s.sweeps.length]);seq=s.seq;rate=rate.filter(a=>n-a[0]<10000)}
 hold=s.maxhold;$("pill").textContent=s.recording?L.recording:s.running?L.on:L.off;$("pill").className="pill"+(s.recording?" rec":s.running?" on":"");
 $("start").disabled=s.running;$("stop").disabled=!s.running;$("reset").disabled=!s.running;$("rec").disabled=!s.running;$("rec").textContent=s.recording?L.recstop:L.rec;$("rec").dataset.on=s.recording?"1":"";
 const tot=rate.reduce((a,b)=>a+b[1],0);$("info").textContent=s.running?`${s.seq} ${L.sweeps} · ${(tot/10).toFixed(1)} ${L.sweep_s}`+(s.recording?` · ${s.rec_name}`:""):"";
 if(s.error)$("err").textContent=s.error;else if(s.running)$("err").textContent="";W=s.watch;drawWatch(s.running);draw()}
const hhmm=t=>new Date(t*1000).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit",second:"2-digit"});
function nearCh(f){if(!R)return "";const c=channels(R).reduce((b,a)=>!b||Math.abs(a[1]-f)<Math.abs(b[1]-f)?a:b,null);return c&&Math.abs(c[1]-f)<=10?c[0]:""}
function drawWatch(running){const on=W&&W.active;$("wbtn").textContent=on?L.w_stop:L.w_start;$("wbtn").disabled=!running&&!on;$("wbtn").dataset.on=on?"1":"";
 $("winfo").textContent=on?L.w_on.replace("{t}",hhmm(W.start)).replace("{m}",W.margin).replace("{n}",W.count).replace("{f}",W.name):L.w_off;
 if(!W){$("wev").innerHTML="";return}
 $("wev").innerHTML=W.events.length?`<table><tr>${L.w_h.map(h=>`<th>${h}</th>`).join("")}</tr>`+W.events.map(e=>`<tr><td>${hhmm(e.t)}</td><td>${e.f.toFixed(1)} MHz</td><td>${e.level} dBm</td><td>+${e.delta} dB</td><td>${e.width.toFixed(1)} MHz</td><td>${nearCh(e.f)}</td></tr>`).join("")+"</table>":(on?L.w_none:"")}
$("wbtn").onclick=async()=>{await cmd($("wbtn").dataset.on?{action:"watch_stop"}:{action:"watch_start",margin:+$("wm").value});poll();meta()};
async function sources(){const r=await api("/api/spectrum/sources"),b=$("source");b.innerHTML="";r.sources.forEach(a=>{const o=document.createElement("option");o.value=a.id;o.textContent=a.name;b.append(o)});
 const saved=localStorage.getItem("spectreSource");if(r.active)b.value=r.active;else if(r.sources.some(a=>a.id==saved))b.value=saved;
 b.onchange=async()=>{localStorage.setItem("spectreSource",b.value);if(!$("stop").disabled)await cmd({action:"stop"});seq=0;cur=null;hold=null;occ=[];drawOcc();$("range").innerHTML="";await meta();poll()}}
async function meta(){const r=await api("/api/spectrum/ranges?source="+encodeURIComponent($("source").value));$("err").textContent=r.ok?"":r.error;$("dev").textContent=r.device||"";
 const was=$("range").value;$("range").innerHTML=r.ranges.map(a=>`<option value="${a.id}">${a.name.replace(/&/g,"&amp;").replace(/</g,"&lt;")} (${a.start}–${a.end} MHz)</option>`).join("");if(was)$("range").value=was;if(!$("range").value&&$("range").options.length)$("range").selectedIndex=0;
 $("range").onchange=async()=>{const on=!$("stop").disabled;if(on){seq=0;cur=null;await cmd({action:"start",range:+$("range").value,source:$("source").value})}};
 $("files").innerHTML=r.files.length?r.files.map(f=>`<div><a href="/api/spectrum/file?name=${encodeURIComponent(f.name)}">${f.name}</a> · ${f.kb} Ko</div>`).join(""):L.nofile}
$("start").onclick=async()=>{seq=0;cur=null;hold=null;occ=[];drawOcc();$("err").textContent="";await cmd({action:"start",range:+$("range").value,source:$("source").value});poll()};
$("stop").onclick=async()=>{await cmd({action:"stop"});poll();meta()};$("reset").onclick=()=>cmd({action:"reset"});
$("rec").onclick=async()=>{await cmd({action:$("rec").dataset.on?"record_stop":"record_start"});poll();meta()};
$("chart").addEventListener("mousemove",e=>{hx=e.offsetX;draw()});$("chart").addEventListener("mouseleave",()=>{hx=null;$("hover").textContent="";draw()});
window.addEventListener("resize",draw);sources().then(meta).then(poll);setInterval(()=>{if(!document.hidden)poll()},1000);
</script></body></html>"""
