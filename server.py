#!/usr/bin/env python3
"""Mac monitor: a local dashboard for Mac performance and Claude Code activity.

Python standard library only, no sudo, listens on 127.0.0.1 only.
"""
import json, os, re, signal, subprocess, threading, time
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("MACMON_PORT", "8790"))
INTERVAL = 2.0
HISTORY = int(600 / INTERVAL)  # 10 minutes
HERE = os.path.dirname(os.path.abspath(__file__))
HOST = "127.0.0.1"  # this Mac only; never exposed to the network
HOME = os.path.expanduser("~")


def make_icon(size=180):
    """Simple icon (dark square, green line) generated as a PNG, no external files."""
    import struct, zlib
    pts = [(0.18, 0.66), (0.36, 0.48), (0.5, 0.58), (0.66, 0.32), (0.82, 0.42)]
    pts = [(x * size, y * size) for x, y in pts]
    rows = []
    for y in range(size):
        row = bytearray(b"\x00")
        for x in range(size):
            px, py = x + 0.5, y + 0.5
            d = 1e9
            for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
                dx, dy = x2 - x1, y2 - y1
                t = max(0, min(1, ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)))
                d = min(d, ((px - x1 - t * dx) ** 2 + (py - y1 - t * dy) ** 2) ** 0.5)
            a = max(0.0, min(1.0, size * 0.045 - d + 0.5))
            bg = (11, 11, 11)
            fg = (129, 188, 65)
            row += bytes(int(bg[i] + (fg[i] - bg[i]) * a) for i in range(3))
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)
    def chunk(t, data):
        return struct.pack(">I", len(data)) + t + data + struct.pack(">I", zlib.crc32(t + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", raw) + chunk(b"IEND", b""))


ICON = make_icon()


def run(cmd, timeout=5):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


NCPU = int(run(["sysctl", "-n", "hw.ncpu"]).strip() or 0) or None
MEM_TOTAL = int(run(["sysctl", "-n", "hw.memsize"]).strip() or 0) or None


def cpu_percent():
    out = run(["top", "-l", "2", "-n", "0", "-s", "1"], timeout=6)
    lines = [l for l in out.splitlines() if l.startswith("CPU usage")]
    if not lines:
        return None
    m = re.search(r"([\d.]+)% idle", lines[-1])
    return round(100 - float(m.group(1)), 1) if m else None


def loadavg():
    m = re.findall(r"[\d.]+", run(["sysctl", "-n", "vm.loadavg"]))
    return [float(x) for x in m[:3]] if m else None


_MP = {"ts": 0.0, "free": None}


def mem_free_pct():
    """`memory_pressure -Q` is slow, so sample it at most once every 10 s, with a timeout."""
    if time.time() - _MP["ts"] >= 10:
        _MP["ts"] = time.time()
        out = run(["/usr/bin/memory_pressure", "-Q"], timeout=8)
        m = re.search(r"free percentage:\s*(\d+)\s*%", out)
        if m:
            _MP["free"] = int(m.group(1))
    return _MP["free"]


def memory():
    out = run(["vm_stat"])
    ps = re.search(r"page size of (\d+)", out)
    if not ps or not MEM_TOTAL:
        return None
    page = int(ps.group(1))
    vals = {k.strip().strip('"'): int(v.strip().rstrip(".")) for k, v in re.findall(r"^([^:]+):\s+(\d+)\.?$", out, re.M)}
    # "Used" like Activity Monitor: app (anonymous) + wired + compressed
    anon = vals.get("Anonymous pages", vals.get("Pages active", 0))
    purge = vals.get("Pages purgeable", 0)
    used_pages = max(anon - purge, 0) + vals.get("Pages wired down", 0) + vals.get("Pages occupied by compressor", 0)
    used = min(used_pages * page, MEM_TOTAL)
    pressure_free = mem_free_pct()
    swap = None
    sw = re.search(r"used = ([\d.]+)M", run(["sysctl", "-n", "vm.swapusage"]))
    if sw:
        swap = round(float(sw.group(1)) / 1024, 2)
    cache = (vals.get("File-backed pages", 0) + purge) * page
    return {
        "pressure_pct": (100 - pressure_free) if pressure_free is not None else None,
        "cache_gb": round(cache / 1024**3, 1),
        "used_gb": round(used / 1024**3, 2),
        "total_gb": round(MEM_TOTAL / 1024**3, 1),
        "percent": round(used * 100 / MEM_TOTAL, 1),
        "pressure_free_pct": pressure_free,
        "swap_gb": swap,
    }


def gpu_percent():
    m = re.search(r'"Device Utilization %"=(\d+)', run(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"]))
    return int(m.group(1)) if m else None


def thermal():
    out = run(["pmset", "-g", "therm"])
    lvl = None
    m = re.search(r"(?:Thermal|thermal) warning level\s*[=:]\s*(\d+)", out)
    if m:
        lvl = int(m.group(1))
    speed = None
    m = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", out)
    if m:
        speed = int(m.group(1))
    if (lvl or 0) >= 2 or (speed is not None and speed < 70):
        state, level = "High", 2
    elif (lvl or 0) == 1 or (speed is not None and speed < 100):
        state, level = "Elevated", 1
    else:
        state, level = "Normal", 0
    return {"state": state, "level": level, "warning_level": lvl, "cpu_speed_limit": speed}


def battery():
    out = run(["ioreg", "-rn", "AppleSmartBattery"])
    if not out.strip():
        return None
    def g(key):
        m = re.search(r'"%s" = (\w+)' % key, out)
        return m.group(1) if m else None
    temp = g("Temperature")
    cur, mx = g("CurrentCapacity"), g("MaxCapacity")
    charge = None
    if cur and mx and cur.isdigit() and mx.isdigit() and int(mx):
        charge = round(int(cur) * 100 / int(mx)) if int(mx) > 0 else None
    return {
        "temp_c": round(int(temp) / 100, 1) if temp and temp.isdigit() else None,
        "charge_pct": charge,
        "charging": g("IsCharging") == "Yes",
        "plugged": g("ExternalConnected") == "Yes",
    }


def friendly(comm):
    comm = re.sub(r"\\(\d{3})", lambda m: chr(int(m.group(1), 8)), comm)
    comm = "".join(ch for ch in comm if ch.isprintable()).replace("^N", "").strip()
    apps = re.findall(r"/([^/]+)\.app/", comm)
    if apps:
        return apps[0] + (" · helper" if len(apps) > 1 or "Helper" in os.path.basename(comm) else "")
    return os.path.basename(comm) or comm


def top_procs(n=8):
    out = run(["ps", "-Ao", "pid=,pcpu=,pmem=,comm=", "-r"])
    res = []
    for line in out.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        pid, cpu, mem, comm = parts
        if int(pid) == os.getpid():
            continue
        res.append({"pid": int(pid), "cpu": float(cpu), "mem": float(mem), "name": friendly(comm).strip()})
        if len(res) >= n:
            break
    return res


STATE = {"current": None, "history": deque(maxlen=HISTORY)}
LOCK = threading.Lock()


def sampler():
    while True:
        t0 = time.time()
        try:
            cpu = cpu_percent()
            snap = {
                "ts": int(time.time()),
                "cpu": {"percent": cpu, "load": loadavg(), "cores": NCPU},
                "gpu": {"percent": gpu_percent()},
                "mem": memory(),
                "thermal": thermal(),
                "battery": battery(),
                "procs": top_procs(),
            }
            with LOCK:
                STATE["current"] = snap
                STATE["history"].append({
                    "ts": snap["ts"], "cpu": cpu, "gpu": snap["gpu"]["percent"],
                    "mem": snap["mem"]["pressure_pct"] if snap["mem"] else None,
                })
        except Exception as e:  # never let the thread die
            print("sampling error:", e)
        time.sleep(max(0.2, INTERVAL - (time.time() - t0)))


# --- Optimize: stops ONLY known development leftovers ------------------------
def list_cmdlines():
    out = run(["ps", "-Ao", "pid=,lstart=,command="])
    res = []
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s+(\w{3}\s+\w{3}\s+\d+\s+[\d:]+\s+\d{4})\s+(.*)$", line)
        if not m:
            continue
        try:
            start = time.mktime(time.strptime(m.group(2), "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            start = 0
        res.append((int(m.group(1)), start, m.group(3)))
    return res


RULES = [
    ("Headless Chrome (tests)", re.compile(r"Google Chrome.*--headless")),
    ("chromedriver", re.compile(r"chromedriver")),
    ("Playwright", re.compile(r"playwright", re.I)),
]


def find_leftovers():
    me = os.getpid()
    found = []
    for pid, start, cmd in list_cmdlines():
        if pid == me:
            continue
        for label, rx in RULES:
            if rx.search(cmd):
                found.append({"pid": pid, "label": label, "cmd": cmd[:160]})
                break
    return found


def optimize(pids):
    current = {p["pid"]: p for p in find_leftovers()}
    stopped, failed = [], []
    for pid in pids:
        p = current.get(pid)
        if not p:  # never stop anything outside the list
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            stopped.append(p)
        except Exception as e:
            failed.append({**p, "error": str(e)})
    return {"stopped": stopped, "failed": failed}


# --- Claude Code: sessions from ~/.claude/projects (local files only, read incrementally) ---
CLAUDE_DIR = os.environ.get("CLAUDE_CONFIG_DIR", os.path.join(HOME, ".claude"))
PROJECTS = os.environ.get("MACMON_PROJECTS_DIR", os.path.join(CLAUDE_DIR, "projects"))
MAX_SESSIONS = int(os.environ.get("MACMON_MAX_SESSIONS", "30"))
SESSIONS = {}  # path -> state
CLAUDE = {"sessions": [], "claude_procs": 0, "tokens_today": 0}


def today_start_iso():
    lt = time.localtime()
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(midnight)), time.strftime("%Y-%m-%d", lt)


TS_RX = re.compile(rb'"timestamp":"([0-9T:\-]{19})')


def first_ts_after(fh, pos, size):
    fh.seek(pos)
    if pos:
        fh.readline()
    for _ in range(200):
        line = fh.readline()
        if not line:
            return None
        m = TS_RX.search(line)
        if m:
            return m.group(1).decode()
    return None


def find_offset(fh, size, iso):
    """Binary search for the first byte offset from which entries are from today."""
    lo, hi = 0, size
    while hi - lo > 65536:
        mid = (lo + hi) // 2
        ts = first_ts_after(fh, mid, size)
        if ts is None or ts >= iso:
            hi = mid
        else:
            lo = mid
    return lo


def short(text, n):
    t = " ".join(str(text).split())
    return t[:n] + ("…" if len(t) > n else "")


def user_text(d):
    if d.get("isMeta") or d.get("isSidechain"):
        return None
    c = (d.get("message") or {}).get("content")
    if isinstance(c, list):
        c = " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(c, str):
        return None
    c = c.strip()
    if not c or c.startswith("<") or c.startswith("Caveat:"):
        return None
    return c


def process_line(st, line, iso):
    if b'"type":"assistant"' in line:
        try:
            d = json.loads(line)
        except Exception:
            return
        if d.get("isSidechain"):
            return
        msg = d.get("message") or {}
        for b in msg.get("content") or []:
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                st["last_text"] = short(b["text"].strip().splitlines()[0], 80)
        ts = d.get("timestamp", "")
        st["last_ts"] = ts or st["last_ts"]
        mid, u = msg.get("id"), msg.get("usage") or {}
        if ts[:19] >= iso and mid and mid not in st["seen"]:
            st["seen"].add(mid)
            st["tokens"] += int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
    elif b'"type":"custom-title"' in line or b'"type":"ai-title"' in line or b'"type":"summary"' in line:
        try:
            d = json.loads(line)
        except Exception:
            return
        t = d.get("customTitle") or d.get("summary") or d.get("aiTitle")
        if t:
            prio = 3 if d.get("customTitle") else 2 if d.get("summary") else 1
            if prio >= st["title_prio"]:
                st["title"], st["title_prio"] = short(t, 70), prio
    elif not st["first_user"] and b'"type":"user"' in line:
        try:
            t = user_text(json.loads(line))
        except Exception:
            t = None
        if t:
            st["first_user"] = short(t, 60)


def read_new(st, path, iso):
    size = os.path.getsize(path)
    if size < st["offset"]:  # file was truncated or rewritten
        st.update(offset=0, buf=b"")
    if size == st["offset"]:
        return
    with open(path, "rb") as fh:
        if st["offset"] == 0:
            head = fh.read(512 * 1024)  # first user message
            for line in head.split(b"\n")[:-1]:
                if st["first_user"]:
                    break
                if b'"type":"user"' in line:
                    try:
                        t = user_text(json.loads(line))
                    except Exception:
                        t = None
                    if t:
                        st["first_user"] = short(t, 60)
            tail_from = max(0, size - 2 * 1024 * 1024)  # titles repeat, the tail is enough
            fh.seek(tail_from)
            for line in fh.read().split(b"\n"):
                if b'title"' in line or b'"type":"summary"' in line:
                    process_line(st, line, iso)
            st["offset"] = find_offset(fh, size, iso)
            fh.seek(st["offset"])
            if st["offset"]:
                fh.readline()
        else:
            fh.seek(st["offset"])
        while True:
            chunk = fh.read(8 * 1024 * 1024)
            if not chunk:
                break
            data = st["buf"] + chunk
            lines = data.split(b"\n")
            st["buf"] = lines.pop()
            for line in lines:
                process_line(st, line, iso)
        st["offset"] = fh.tell()


# Claude Code names each project folder after its path with every non-alphanumeric
# character replaced by "-", e.g. "<home>/code/app" -> "-<home>-code-app".
HOME_PREFIX = re.sub(r"[^A-Za-z0-9]", "-", HOME.rstrip("/"))


def project_name(d):
    n = d
    if HOME_PREFIX and (n == HOME_PREFIX or n.startswith(HOME_PREFIX + "-")):
        n = n[len(HOME_PREFIX):].lstrip("-")
        if not n:
            return "~ (home)"
    n = re.sub(r"--claude-worktrees-", " · ", n)
    return n.strip("-") or d


def scan_claude():
    iso, day = today_start_iso()
    now = time.time()
    files = []
    try:
        for d in os.listdir(PROJECTS):
            pd = os.path.join(PROJECTS, d)
            if not os.path.isdir(pd):
                continue
            for f in os.listdir(pd):
                if f.endswith(".jsonl"):
                    fp = os.path.join(pd, f)
                    try:
                        mt = os.path.getmtime(fp)
                    except OSError:
                        continue
                    if now - mt < 86400:
                        files.append((mt, fp, d))
    except OSError:
        pass
    files.sort(reverse=True)
    files = files[:MAX_SESSIONS]
    out = []
    for mt, fp, d in files:
        st = SESSIONS.get(fp)
        if st is None or st["day"] != day:
            st = SESSIONS[fp] = {"offset": 0, "buf": b"", "title": None, "title_prio": 0, "first_user": None,
                                 "last_text": "", "last_ts": "", "tokens": 0, "seen": set(), "day": day}
        try:
            read_new(st, fp, iso)
        except Exception as e:
            print("session read error:", os.path.basename(fp), e)
        age = now - mt
        out.append({
            "project": project_name(d),
            "id": os.path.basename(fp)[:8],
            "title": st["title"] or st["first_user"] or "(untitled)",
            "status": "working" if age < 60 else "idle" if age < 1800 else "asleep",
            "last_activity": int(mt),
            "last_text": st["last_text"],
            "tokens_today": st["tokens"],
        })
    for fp in list(SESSIONS):  # drop stale entries
        if fp not in {f[1] for f in files}:
            del SESSIONS[fp]
    return out


def claude_count():
    return sum(1 for l in run(["ps", "-Ao", "comm="]).splitlines() if os.path.basename(l.strip()) == "claude")


def claude_loop():
    while True:
        t0 = time.time()
        try:
            sessions = scan_claude()
            c = claude_count()
            with LOCK:
                CLAUDE.update(sessions=sessions, claude_procs=c,
                              tokens_today=sum(s["tokens_today"] for s in sessions), ts=int(time.time()))
        except Exception as e:
            print("Claude Code scan error:", e)
        time.sleep(max(1.0, 5.0 - (time.time() - t0)))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth(self, post=False):
        # Localhost only: the Host header must be local (protects against DNS rebinding), and
        # POST must carry a custom header that a foreign page cannot send without CORS approval.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        ok = host in ("127.0.0.1", "localhost", "::1")
        if ok and post:
            ok = self.headers.get("X-Mac-Monitor") == "1"
        if not ok:
            self._send(403, json.dumps({"error": "access only from this Mac"}))
        return ok

    def do_GET(self):
        if not self._auth():
            return
        path = urlparse(self.path).path
        if path == "/icon.png":
            return self._send(200, ICON, "image/png")
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/stats":
            with LOCK:
                body = {**(STATE["current"] or {}), "history": list(STATE["history"]), "interval": INTERVAL, "claude": dict(CLAUDE)}
            self._send(200, json.dumps(body))
        elif path == "/api/leftovers":
            self._send(200, json.dumps({"items": find_leftovers()}))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        if not self._auth(post=True):
            return
        if urlparse(self.path).path != "/api/optimize":
            return self._send(404, json.dumps({"error": "not found"}))
        try:
            n = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(n) or b"{}")
            pids = [int(x) for x in req.get("pids", [])]
        except Exception:
            return self._send(400, json.dumps({"error": "bad request"}))
        self._send(200, json.dumps(optimize(pids)))


def main():
    threading.Thread(target=sampler, daemon=True).start()
    threading.Thread(target=claude_loop, daemon=True).start()
    print("Mac monitor is running.")
    print(f"  Open: http://localhost:{PORT}/")
    print("  (Safari > File > Add to Dock opens it as a standalone window.)")
    print("Stop: Ctrl+C")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
