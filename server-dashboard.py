#!/usr/bin/env python3
"""Home server dashboard: one web page with usage, temperatures, errors and app status.

Uses only Python's standard library and needs no root. Looking at the page changes nothing on the
server except its own files in ~/.local/share/server-dashboard. The Control page can start, stop and
restart this user's apps and run existing backups, but only after a password. Set it with:
    python3 server-dashboard.py --set-password
Once a day it looks for updates by asking
Ubuntu, the Docker registries, npm, PyPI and OSV. It never installs them.
Settings (environment): DASH_HOST, DASH_PORT, KUMA_URL, KUMA_SLUG, DASH_UPDATE_HOUR, DASH_TZ, DASH_LINKS.
"""
import collections, concurrent.futures, datetime, glob, hashlib, hmac, http.server, ipaddress, json, os, re, shutil, signal
import secrets, socket, sqlite3, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request, zoneinfo



def lan_ip():
    """This machine's address on the home network. Connecting a UDP socket sends nothing."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


HOST = os.environ.get("DASH_HOST") or lan_ip()
PORT = int(os.environ.get("DASH_PORT", "3002"))
KUMA = os.environ.get("KUMA_URL", "").rstrip("/")  # empty = Uptime Kuma is not used
SLUG = os.environ.get("KUMA_SLUG", "home")
PROC = os.environ.get("DASH_PROC", "/proc")
SYS = os.environ.get("DASH_SYS", "/sys")
DATA = os.environ.get("DASH_DATA", os.path.expanduser("~/.local/share/server-dashboard"))
CHECK_HOUR = int(os.environ.get("DASH_UPDATE_HOUR", "3"))
TZ = zoneinfo.ZoneInfo(os.environ["DASH_TZ"]) if os.environ.get("DASH_TZ") else None  # None = the server's own time zone
LINKS = os.environ.get("DASH_LINKS", os.path.expanduser("~/.config/server-dashboard/links.json"))
SAMPLE, KEEP_DAYS, GAP = 5, 35, 60

lock = threading.Lock()
NO_GPU = {"present": False, "state": "none", "name": "", "use": None, "temp": None, "watts": None, "used": 0, "total": 0}
state = {"backup": {"ok": False, "jobs": [], "paused": [], "usb": [], "files": []}, "space": None, "updates": None, "checking": False, "gpu": dict(NO_GPU), "apps": {"ok": False, "list": []}, "docker": {"ok": False, "running": 0, "bad": []},
         "errors": {"ok": False, "total": 0, "capped": False, "list": []}}


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return default


def num(path):
    try:
        return int(read(path))
    except ValueError:
        return None


# ---------- readings ----------
def cpu_times():
    v = [int(x) for x in read(PROC + "/stat").splitlines()[0].split()[1:9]]
    return sum(v), v[3] + v[4]


def memory():
    m = {}
    for line in read(PROC + "/meminfo").splitlines():
        k, v = line.split(":", 1)
        m[k] = int(v.split()[0]) * 1024
    used = m["MemTotal"] - m["MemAvailable"]
    return {"total": m["MemTotal"], "used": used, "pct": 100 * used / m["MemTotal"],
            "swap_total": m.get("SwapTotal", 0), "swap_used": m.get("SwapTotal", 0) - m.get("SwapFree", 0)}


def temps():
    cpu, ssd, fan = [], [], None
    base = SYS + "/class/hwmon"
    for d in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        p, name = f"{base}/{d}", read(f"{base}/{d}/name")
        for f in sorted(os.listdir(p)):
            if re.fullmatch(r"temp\d+_input", f):
                v = num(f"{p}/{f}")
                if v is None or not 0 < v < 150000:
                    continue
                label = read(f"{p}/{f[:-6]}_label").lower()
                if name in ("coretemp", "k10temp", "zenpower"):
                    cpu.append((0 if "package" in label or label in ("tctl", "tdie") else 1, -v))
                elif name in ("nvme", "drivetemp"):
                    ssd.append((0 if label in ("composite", "") else 1, -v))
            elif re.fullmatch(r"fan\d+_input", f):
                v = num(f"{p}/{f}")
                if v is not None:
                    fan = max(fan or 0, v)
    if not cpu:
        tz = SYS + "/class/thermal"
        for d in sorted(os.listdir(tz)) if os.path.isdir(tz) else []:
            v = num(f"{tz}/{d}/temp") if d.startswith("thermal_zone") else None
            if v and 0 < v < 150000:
                cpu.append((0 if "pkg" in read(f"{tz}/{d}/type") else 1, -v))
    first = lambda s: -min(s)[1] / 1000 if s else None
    return {"cpu": first(cpu), "ssd": first(ssd), "fan": fan}


def disk():
    s = os.statvfs("/")
    used, free = (s.f_blocks - s.f_bfree) * s.f_frsize, s.f_bavail * s.f_frsize
    return {"total": s.f_blocks * s.f_frsize, "used": used, "free": free, "pct": 100 * used / max(1, used + free)}


def disk_io():
    """Bytes read and written so far by real disks (not partitions, loop or memory devices)."""
    rd = wr = 0
    for line in read(PROC + "/diskstats").splitlines():
        v = line.split()
        if len(v) > 9 and os.path.exists(f"{SYS}/block/{v[2]}/device"):
            rd, wr = rd + int(v[5]) * 512, wr + int(v[9]) * 512
    return rd, wr


def net_bytes():
    """Physical network cards only, so container traffic isn't counted twice."""
    rx = tx = 0
    for line in read(PROC + "/net/dev").splitlines()[2:]:
        name, v = line.split(":", 1)
        name = name.strip()
        if os.path.exists(f"{SYS}/class/net/{name}/device"):
            v = v.split()
            rx, tx = rx + int(v[0]), tx + int(v[8])
    return rx, tx


def facts():
    m = re.search(r'^PRETTY_NAME="?([^"\n]+)', read("/etc/os-release"), re.M)
    n = re.search(r"^model name\s*:\s*(.+)", read(PROC + "/cpuinfo"), re.M)
    name = re.sub(r"\((R|TM)\)|\bCPU\b|\bProcessor\b|@.*|\bwith .*|\d+th Gen ", "", n.group(1)) if n else ""
    return {"os": m.group(1) if m else "Linux", "cpu_name": " ".join(name.split()), "ip": HOST}


def boot_time():
    m = re.search(r"^btime (\d+)", read(PROC + "/stat"), re.M)
    return int(m.group(1)) if m else 0


# ---------- slower checks ----------
def run(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=20)


PCI_IDS = os.environ.get("DASH_PCI_IDS", "/usr/share/misc/pci.ids")


def gpu_name(p):
    """The model of a sleeping NVIDIA GPU, from Linux's own lists, so nothing wakes it."""
    want, inside = read(p + "/device")[2:], False
    try:
        with open(PCI_IDS, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line[:1] not in "\t#\n":
                    inside = line.startswith("10de ")
                elif inside and want and line.startswith("\t" + want + " "):
                    full = line.split(None, 1)[1].strip()
                    m = re.search(r"\[(.+)\]", full)
                    return re.sub(r"^GeForce ", "", m[1] if m else full)
    except OSError:
        pass
    m = re.search(r"Model:\s*(.+)", read(f"{PROC}/driver/nvidia/gpus/{os.path.basename(p)}/information"))
    return re.sub(r"^NVIDIA (GeForce )?", "", m[1].strip()) if m else "NVIDIA GPU"


woken = threading.Event()


def check_gpu():
    """NVIDIA through nvidia-smi, AMD through the kernel. A sleeping laptop GPU is left asleep."""
    base, nvidia, amd = SYS + "/bus/pci/devices", [], []
    for d in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        p = f"{base}/{d}"
        if read(p + "/class").startswith("0x03"):
            v = read(p + "/vendor")
            if v == "0x10de":
                nvidia.append(p)
            elif v == "0x1002" and num(p + "/gpu_busy_percent") is not None:
                amd.append(p)
    n = lambda s: float(s) if re.fullmatch(r"-?\d+(\.\d+)?", s) else None
    gpus = []
    if nvidia and not amd and not shutil.which("nvidia-smi"):
        return {**NO_GPU, "present": True, "state": "missing", "name": gpu_name(nvidia[0])}
    if nvidia:
        if all(read(p + "/power/runtime_status") == "suspended" for p in nvidia):
            with lock:
                old = dict(state["gpu"])
            if not old["total"]:  # not awake since this program started: use what was saved last time
                try:
                    with open(os.path.join(DATA, "gpu.json")) as f:
                        seen = json.load(f)
                    if seen["ids"] == [read(p + "/device") for p in nvidia]:
                        old["name"], old["total"] = seen["name"], seen["total"]
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            if not old["name"]:
                old["name"] = gpu_name(nvidia[0]) if len(nvidia) == 1 else f"{len(nvidia)} GPUs"
            wake = not old["total"] and not woken.is_set()  # its memory size can only be read while it is awake, so wake it once
            woken.set()
            if not wake:
                return {**old, "present": True, "state": "asleep", "use": 0, "temp": None, "watts": None, "used": 0}
        try:
            q = run("nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw", "--format=csv,noheader,nounits")
            lines = q.stdout.splitlines() if q.returncode == 0 else []
        except FileNotFoundError:
            lines = []
        for line in lines:
            f = [x.strip() for x in line.split(",")]
            if len(f) == 6:
                gpus.append((re.sub(r"^NVIDIA (GeForce )?", "", f[0]), n(f[1]), (n(f[2]) or 0) * 2**20, (n(f[3]) or 0) * 2**20, n(f[4]), n(f[5])))
        if not gpus and not amd:
            return {**NO_GPU, "present": True, "state": "nodriver", "name": gpu_name(nvidia[0])}
    for p in amd:
        hw = p + "/hwmon"
        h = f"{hw}/{sorted(os.listdir(hw))[0]}" if os.path.isdir(hw) and os.listdir(hw) else ""
        t, w = num(h + "/temp1_input"), num(h + "/power1_average")
        gpus.append(("AMD Radeon", num(p + "/gpu_busy_percent"), num(p + "/mem_info_vram_used") or 0, num(p + "/mem_info_vram_total") or 0,
                     t / 1000 if t else None, w / 1e6 if w else None))
    if not gpus:
        return dict(NO_GPU)
    top = lambda i: max((g[i] for g in gpus if g[i] is not None), default=None)
    watts = [g[5] for g in gpus if g[5] is not None]
    d = {"present": True, "state": "ok", "name": gpus[0][0] if len(gpus) == 1 else f"{len(gpus)} GPUs", "use": top(1), "temp": top(4),
            "watts": sum(watts) if watts else None, "used": sum(g[2] for g in gpus), "total": sum(g[3] for g in gpus)}
    with lock:
        new = (d["name"], d["total"]) != (state["gpu"]["name"], state["gpu"]["total"])
    if nvidia and new:
        try:
            with open(os.path.join(DATA, "gpu.json"), "w") as f:
                json.dump({"ids": [read(p + "/device") for p in nvidia], "name": d["name"], "total": d["total"]}, f)
        except OSError:
            pass
    return d


def hide_secrets(s):
    s = re.sub(r"([?&][\w.-]+=)[^&\s\"']+", r"\1…", s)
    s = re.sub(r"(?i)\b(pass(?:word|wd)?|token|secret|api[_-]?key|authorization|bearer)(\s*[=:]\s*|\s+)\S+", r"\1\2…", s)
    s = re.sub(r"(://[^/\s:@]+:)[^@\s]+@", r"\1…@", s)
    return re.sub(r"\b[A-Za-z0-9_\-]{32,}\b", "…", s)


def check_errors():
    r = run("journalctl", "-p", "err", "--since", "-24h", "-n", "500", "-o", "json", "--no-pager", "-q")
    if r.returncode:
        return {"ok": False, "total": 0, "capped": False, "list": []}
    groups, total = {}, 0
    for line in r.stdout.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        msg = e.get("MESSAGE")
        if isinstance(msg, list):
            msg = bytes(msg).decode("utf-8", "replace")
        if not msg:
            continue
        total += 1
        src = str(e.get("SYSLOG_IDENTIFIER") or e.get("_COMM") or "system")
        msg = hide_secrets(" ".join(str(msg).split()))[:240]
        g = groups.setdefault((src, re.sub(r"0x[0-9a-f]+|\d+", "#", msg)), {"src": src, "n": 0})
        g["n"] += 1
        g["msg"], g["t"] = msg, int(e["__REALTIME_TIMESTAMP"]) / 1e6
    out = sorted(groups.values(), key=lambda g: -g["t"])
    return {"ok": True, "total": total, "capped": total >= 500, "list": out[:12]}


names, mem_cache = {}, {"t": 0, "v": None}


def owner(pid, comm):
    """Which app a program belongs to: its container, its service, or else its own name."""
    cg = read(f"{PROC}/{pid}/cgroup")
    m = re.search(r"docker[-/]([0-9a-f]{64})", cg)
    if m:
        return names.get(m[1], "Container " + m[1][:8]), "Docker"
    units = [u for u in re.findall(r"/([^/\n]+)\.service", cg) if not u.startswith("user@")]
    if units:
        return units[-1].replace("\\x2d", "-"), "Service"
    return comm, "Program"


def memory_users():
    if time.time() - mem_cache["t"] < 4:
        return mem_cache["v"]
    g = {}
    for pid in filter(str.isdigit, os.listdir(PROC)):
        s = dict(re.findall(r"^(Name|RssAnon|RssShmem|VmSwap):\s*(\S+)", read(f"{PROC}/{pid}/status"), re.M))
        ram, swap = int(s.get("RssAnon", 0)), int(s.get("VmSwap", 0))
        if ram + swap == 0:
            continue
        name, kind = owner(pid, s.get("Name", "?"))
        x = g.setdefault((name, kind), {"name": name, "kind": kind, "ram": 0, "swap": 0, "n": 0})
        x["ram"] += ram * 1024
        x["swap"] += swap * 1024
        x["n"] += 1
    m = memory()
    rows = sorted(g.values(), key=lambda x: -x["ram"])
    big, small = rows[:20], rows[20:]
    if small:
        big.append({"name": f"{len(small)} smaller ones", "kind": "", "ram": sum(x["ram"] for x in small), "swap": sum(x["swap"] for x in small), "n": 0})
    rest = m["used"] - sum(x["ram"] for x in rows)
    if rest > 0:
        big.append({"name": "Linux itself and shared memory", "kind": "", "ram": rest, "swap": 0, "n": 0})
    mem_cache.update(t=time.time(), v={"total": m["total"], "used": m["used"], "list": big})
    return mem_cache["v"]


def folder_sizes(path, depth):
    """Uses the least disk priority. Folders this user can't open are simply missing from the total."""
    q = subprocess.run(["ionice", "-c3", "nice", "-n", "19", "du", "-x", "-B1", "-d", str(depth), "--", path], capture_output=True, text=True, errors="replace", timeout=1800)
    out = {}
    for line in q.stdout.splitlines():
        n, _, p = line.partition("\t")
        if n.isdigit():
            out[p] = int(n)
    return out


def docker_bytes(s):
    m = re.match(r"([\d.]+)\s*([kKMGT]?)B", s)
    return int(float(m[1]) * {"": 1, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}[m[2]]) if m else 0


def check_space():
    home, rows = os.path.expanduser("~"), []
    f = folder_sizes(home, 2)
    tops = {p: n for p, n in f.items() if os.path.dirname(p) == home}
    for p, n in tops.items():
        kids = sorted(((v, k) for k, v in f.items() if os.path.dirname(k) == p), reverse=True)
        note = f"mostly {os.path.basename(kids[0][1])}" if kids and kids[0][0] > n * .5 and n > 5e8 else ""
        rows.append({"name": "~/" + os.path.basename(p), "kind": "Folder", "size": n, "note": note})
    loose = f.get(home, 0) - sum(tops.values())
    rows.append({"name": "Files in your home folder", "kind": "", "size": max(0, loose), "note": ""})
    label = {"Images": "Docker images", "Containers": "Docker containers", "Local Volumes": "Docker volumes (app data)", "Build Cache": "Docker build cache"}
    q = subprocess.run(["docker", "system", "df", "--format", "{{.Type}}\t{{.Size}}\t{{.Reclaimable}}"], capture_output=True, text=True, timeout=300)
    for line in q.stdout.splitlines():
        t, size, free = (line.split("\t") + ["", ""])[:3]
        fb = docker_bytes(free)
        rows.append({"name": label.get(t, "Docker " + t.lower()), "kind": "", "size": docker_bytes(size), "note": "", "unused": fb if fb > 1e8 else 0})
    for p, name in (("/usr", "Ubuntu programs"), ("/var/log", "Logs"), ("/var/cache", "Package cache"), ("/var/lib/snapd", "Snap apps"), ("/opt", "Extra programs")):
        if os.path.isdir(p):
            rows.append({"name": name, "kind": p, "size": folder_sizes(p, 0).get(p, 0), "note": ""})
    for line in read(PROC + "/swaps").splitlines()[1:]:
        v = line.split()
        if len(v) > 2 and v[1] == "file":
            rows.append({"name": "Swap file", "kind": v[0], "size": int(v[2]) * 1024, "note": ""})
    rows.sort(key=lambda x: -x["size"])
    big, small = [x for x in rows if x["size"] >= 1e8][:22], []
    small = [x for x in rows if x not in big]
    if sum(x["size"] for x in small) > 1e7:
        big.append({"name": "Everything smaller", "kind": "", "size": sum(x["size"] for x in small), "note": ""})
    rest = disk()["used"] - sum(x["size"] for x in rows)
    if rest > 1e8:
        big.append({"name": "Other system files", "kind": "", "size": rest, "note": ""})
    return {"t": time.time(), "list": big}


def other_disks():
    out, seen = [], {os.stat("/").st_dev}
    for line in read(PROC + "/mounts").splitlines():
        dev, mnt = line.split()[:2]
        if not dev.startswith("/dev/") or dev.startswith("/dev/loop"):
            continue
        try:
            mnt = mnt.replace("\\040", " ")
            st = os.stat(mnt).st_dev
            s = os.statvfs(mnt)
        except OSError:
            continue
        if st not in seen and s.f_blocks:
            seen.add(st)
            out.append({"name": mnt, "used": (s.f_blocks - s.f_bfree) * s.f_frsize, "total": s.f_blocks * s.f_frsize})
    return out


def check_docker():
    r = run("docker", "ps", "-a", "--no-trunc", "--format", "{{.Names}}\t{{.State}}\t{{.Status}}\t{{.ID}}")
    if r.returncode:
        return {"ok": False, "running": 0, "bad": []}
    running, bad, every = 0, [], []
    for line in r.stdout.splitlines():
        name, st, status, cid = (line.split("\t") + ["", "", ""])[:4]
        names[cid] = name
        every.append({"name": name, "state": st, "status": status})
        running += st == "running"
        if st in ("restarting", "dead") or "(unhealthy)" in status:
            bad.append({"name": name, "status": status})
    return {"ok": True, "running": running, "bad": bad, "all": every}


def fetch(path):
    with urllib.request.urlopen(KUMA + path, timeout=8) as r:
        return json.loads(r.read(4_000_000))


def check_apps():
    if not KUMA:
        return {"ok": True, "off": True, "list": []}
    page = fetch("/api/status-page/" + urllib.parse.quote(SLUG))
    beats = fetch("/api/status-page/heartbeat/" + urllib.parse.quote(SLUG))
    out = []
    for g in page.get("publicGroupList", []):
        for m in g.get("monitorList", []):
            b = beats.get("heartbeatList", {}).get(str(m["id"])) or []
            out.append({"name": m["name"], "status": b[-1]["status"] if b else None,
                        "up24": beats.get("uptimeList", {}).get(f"{m['id']}_24"),
                        "ping": b[-1].get("ping") if b else None, "at": b[-1].get("time") if b else None, "beats": [x.get("status") for x in b[-60:]]})
    return {"ok": True, "list": out, "url": KUMA}


def slow_loop(key, fn, every):
    misses = 0
    while True:
        try:
            v, misses = fn(), 0
        except Exception as e:  # a failed check must never stop the dashboard
            misses += 1
            print(f"{key} check failed: {type(e).__name__}", file=sys.stderr, flush=True)
            v = None
        with lock:
            if v is not None:
                state[key] = v
            elif key == "space":
                state[key] = state[key] or {"t": None, "list": []}
            elif misses >= 2:
                state[key] = {**state[key], "ok": False} if key != "gpu" else {**state[key], "state": "error", "use": None, "temp": None, "watts": None, "used": 0}
                if key == "apps":
                    state[key]["list"] = [{**a, "status": None} for a in state[key]["list"]]
        time.sleep(every)


# ---------- daily update check (looks only, never installs) ----------
UA = {"User-Agent": "home-server-dashboard"}
SKIP = {"node_modules", ".git", ".next", "dist", "build", "__pycache__", "backups", "backup", "site-packages", ".cache"}
check_now = threading.Event()


def web(url, data=None, headers=None, method=None, limit=8_000_000):
    if not url.startswith("https://"):
        raise ValueError("https only")
    q = urllib.request.Request(url, data=data, headers={**UA, **(headers or {})}, method=method)
    with urllib.request.urlopen(q, timeout=20) as r:
        return r.headers, r.read(limit)


def many(fn, items):
    """Runs a few lookups at a time. One failure doesn't stop the rest; returns results and the failure count."""
    def safe(x):
        try:
            return fn(x)
        except Exception:
            return False
    with concurrent.futures.ThreadPoolExecutor(6) as ex:
        res = list(ex.map(safe, items))
    return [x for x in res if x], sum(x is False for x in res)


def newer(new, old):
    """True if new is a later release. Test versions such as 2.0.0-beta are ignored."""
    key = lambda v: [int(x) for x in re.findall(r"\d+", v.split("+")[0].split("-")[0])]
    return bool(new) and not re.search(r"\d(-|a|b|rc|\.dev)", new.split("+")[0]) and key(new) > key(old)


def upd_ubuntu():
    opts, stamp = [], "/var/lib/apt/periodic/update-success-stamp"
    fresh = os.path.exists(stamp) and time.time() - os.stat(stamp).st_mtime < 26 * 3600
    if not fresh:  # Ubuntu hasn't refreshed its own list lately, so keep a private copy. This needs no root.
        d = os.path.join(DATA, "apt")
        os.makedirs(d + "/lists/partial", exist_ok=True)
        os.makedirs(d + "/cache/archives/partial", exist_ok=True)
        opts = ["-o", f"Dir::State::Lists={d}/lists", "-o", f"Dir::Cache={d}/cache", "-o", "Debug::NoLocking=1"]
        q = subprocess.run(["apt-get", *opts, "-qq", "update"], capture_output=True, text=True, timeout=300)
        if q.returncode:
            raise RuntimeError("apt update failed")
    q = subprocess.run(["apt-get", *opts, "-s", "-o", "Debug::NoLocking=1", "dist-upgrade"], capture_output=True, text=True, timeout=120, env={**os.environ, "LC_ALL": "C"})
    if q.returncode:
        raise RuntimeError("apt check failed")
    items = []
    for m in re.finditer(r"^Inst (\S+) (?:\[([^\]]+)\] )?\((\S+) ([^)]*)\)", q.stdout, re.M):
        items.append({"name": m[1], "old": m[2] or "new", "new": m[3], "sec": "-security" in m[4]})
    return [{"group": "Ubuntu", "items": items}]


def upd_snaps():
    q = run("snap", "refresh", "--list")
    if q.returncode:
        raise RuntimeError("snap failed")
    rows = [x.split() for x in q.stdout.splitlines()[1:]] if q.stdout.startswith("Name") else []
    return [{"group": "Snap apps", "items": [{"name": x[0], "old": "", "new": x[1], "sec": False} for x in rows if len(x) > 1]}]


def remote_digest(ref):
    host, _, path = ref.partition("/")
    if not path or not ("." in host or ":" in host or host == "localhost"):
        host, path = "registry-1.docker.io", ref if "/" in ref else "library/" + ref
    elif host == "docker.io":
        host = "registry-1.docker.io"
    name, _, tag = path.partition(":")
    url = f"https://{host}/v2/{name}/manifests/{tag or 'latest'}"
    h = {"Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"}
    try:
        return web(url, headers=h, method="HEAD")[0].get("Docker-Content-Digest")
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise
        a = dict(re.findall(r'(\w+)="([^"]*)"', e.headers.get("WWW-Authenticate", "")))
    q = urllib.parse.urlencode({"service": a.get("service", ""), "scope": f"repository:{name}:pull"})
    t = json.loads(web(a["realm"] + "?" + q)[1])
    h["Authorization"] = "Bearer " + (t.get("token") or t.get("access_token"))
    return web(url, headers=h, method="HEAD")[0].get("Docker-Content-Digest")


def upd_docker():
    ids = run("docker", "ps", "-q").stdout.split()
    if not ids:
        return []
    seen = {}
    for line in run("docker", "inspect", "-f", "{{.Config.Image}}\t{{.Image}}\t{{.Name}}", *ids).stdout.splitlines():
        ref, iid, name = line.split("\t")
        seen.setdefault((ref, iid), []).append(name.strip("/"))
    todo = []
    for (ref, iid), names in seen.items():
        d = json.loads(run("docker", "image", "inspect", "-f", "{{json .RepoDigests}}", iid).stdout.strip() or "null")
        if d and "@" not in ref and not ref.startswith("sha256:"):  # images built on this server have no digest
            todo.append((ref, {x.split("@")[1] for x in d}, names))

    def one(x):
        r = remote_digest(x[0])
        if not r:
            raise ValueError("no answer")
        return None if r in x[1] else {"name": x[0], "old": "used by " + ", ".join(x[2])[:80], "new": "newer image", "sec": False}
    items, bad = many(one, todo)
    return [{"group": "Docker images", "items": items, "unchecked": bad}]


def project_roots():
    roots = set()
    ids = run("docker", "ps", "-q").stdout.split()
    if ids:
        q = run("docker", "inspect", "-f", '{{index .Config.Labels "com.docker.compose.project.working_dir"}}', *ids)
        roots |= {x for x in q.stdout.splitlines() if x.startswith("/")}
    units = run("systemctl", "--user", "list-units", "--type=service", "--state=running", "--no-legend", "--plain").stdout
    for u in (x.split()[0] for x in units.splitlines() if x.split()):
        s = run("systemctl", "--user", "show", u, "-p", "WorkingDirectory", "-p", "ExecStart").stdout
        for p in re.findall(r"WorkingDirectory=(/\S+)", s) + [re.sub(r"/(?:\.?venv|env)/bin/.*|/[^/]*$", "", x) for x in re.findall(r"(/home/[^\s;]+)", s)]:
            roots.add(p)
    home = os.path.expanduser("~")
    roots = {os.path.realpath(r) for r in roots}
    return sorted(r for r in roots if r.startswith(home + "/") and os.path.isdir(r) and not r.startswith((home + "/.local", home + "/.config", home + "/.cache")))


def find_projects(roots):
    out = {}
    for root in roots:
        for d, dirs, files in os.walk(root):
            if "pyvenv.cfg" in files:
                out[d] = "venv"
                dirs[:] = []
                continue
            dirs[:] = [x for x in dirs if x not in SKIP] if d[len(root):].count("/") < 3 else []
            for f in ("package-lock.json", "pnpm-lock.yaml"):
                if f in files and "package.json" in files:
                    out[d] = f
                    break
    return dict(list(out.items())[:40])


def npm_versions(d, kind):
    """Returns ({direct package: installed version}, {package: set of installed versions}); development tools are left out."""
    with open(d + "/package.json") as f:
        want = set(json.load(f).get("dependencies", {}))
    direct, every = {}, collections.defaultdict(set)
    with open(f"{d}/{kind}") as f:
        text = f.read(40_000_000)
    if kind == "package-lock.json":
        for path, p in json.loads(text).get("packages", {}).items():
            if "node_modules/" not in path or p.get("dev") or p.get("link") or not p.get("version"):
                continue
            name = p.get("name") or path.split("node_modules/")[-1]
            every[name].add(p["version"])
            if path == "node_modules/" + name and name in want:
                direct[name] = p["version"]
    else:
        for n, v in re.findall(r"^  '?/?(@?[^\s'@]+)@(\d[^\s'(:]*)", text, re.M):
            every[n].add(v)
        for n in want & set(every):
            direct[n] = max(every[n], key=lambda v: [int(x) for x in re.findall(r"\d+", v)])
    return direct, every


npm_latest_cache = {}


def npm_latest(name):
    if name not in npm_latest_cache:
        npm_latest_cache[name] = json.loads(web("https://registry.npmjs.org/-/package/" + urllib.parse.quote(name, safe="@") + "/dist-tags")[1]).get("latest", "")
    return npm_latest_cache[name]


def npm_items(direct, every):
    items = {}

    def one(kv):
        v = npm_latest(kv[0])
        return {"name": kv[0], "old": kv[1], "new": v, "sec": False} if newer(v, kv[1]) else None
    found, bad = many(one, direct.items())
    for x in found:
        items[x["name"]] = x
    if every:
        body = json.dumps({k: sorted(v) for k, v in every.items()}).encode()
        try:
            adv = json.loads(web("https://registry.npmjs.org/-/npm/v1/security/advisories/bulk", body, {"Content-Type": "application/json"})[1])
        except Exception:
            adv, bad = {}, bad + len(every)
        for name, a in adv.items():
            top = max(a, key=lambda x: {"moderate": 1, "high": 2, "critical": 3}.get(x.get("severity"), 0))
            worst = top.get("severity")
            if worst in ("high", "critical"):
                it = items.setdefault(name, {"name": name, "old": ", ".join(sorted(every[name])), "new": ""})
                it.update(sec=True, note=f"{worst}: {top.get('title', 'known security problem')}"[:120])
    return list(items.values()), bad


def venv_items(d):
    direct, every = {}, {}
    for sp in glob.glob(d + "/lib/python*/site-packages"):
        for m in glob.glob(glob.escape(sp) + "/*.dist-info/METADATA"):
            head = read(m).split("\n\n", 1)[0]
            n, v = re.search(r"^Name: (\S+)", head, re.M), re.search(r"^Version: (\S+)", head, re.M)
            if n and v:
                every[n[1]] = v[1]
                if os.path.exists(os.path.dirname(m) + "/REQUESTED"):
                    direct[n[1]] = v[1]

    def one(kv):
        v = json.loads(web(f"https://pypi.org/pypi/{urllib.parse.quote(kv[0])}/json", limit=60_000_000)[1])["info"]["version"]
        return {"name": kv[0], "old": kv[1], "new": v, "sec": False} if newer(v, kv[1]) else None
    found, bad = many(one, direct.items())
    items = {x["name"]: x for x in found}
    names = list(every)
    if names:
        body = json.dumps({"queries": [{"package": {"name": n, "ecosystem": "PyPI"}, "version": every[n]} for n in names]}).encode()
        try:
            res = json.loads(web("https://api.osv.dev/v1/querybatch", body, {"Content-Type": "application/json"})[1])["results"]
        except Exception:
            res, bad = [], bad + len(names)
        for n, r in zip(names, res):
            if r and r.get("vulns"):
                items.setdefault(n, {"name": n, "old": every[n], "new": ""}).update(sec=True, note=f"{len(r['vulns'])} known security problem" + ("s" if len(r["vulns"]) > 1 else ""))
    return list(items.values()), bad


def upd_projects():
    out, home = [], os.path.expanduser("~") + "/"
    for d, kind in find_projects(project_roots()).items():
        label = (os.path.dirname(d) if kind == "venv" else d).replace(home, "", 1)
        try:
            items, bad = venv_items(d) if kind == "venv" else npm_items(*npm_versions(d, kind))
            out.append({"group": label, "items": items, "unchecked": bad})
        except Exception as e:
            print(f"update check for {label} failed: {type(e).__name__}", file=sys.stderr, flush=True)
            out.append({"group": label, "items": [], "failed": True})
    return out


def upd_tools():
    if not shutil.which("npm"):
        return []
    root, direct = run("npm", "root", "-g").stdout.strip(), {}
    for p in glob.glob(glob.escape(root) + "/*/package.json") + glob.glob(glob.escape(root) + "/@*/*/package.json") if root else []:
        j = json.loads(read(p, "{}"))
        if j.get("name") and j.get("version"):
            direct[j["name"]] = j["version"]
    if not direct:
        return []
    items, bad = npm_items(direct, {})
    return [{"group": "Tools", "items": items, "unchecked": bad}]


def check_updates():
    npm_latest_cache.clear()
    groups = []
    for label, fn in (("Ubuntu", upd_ubuntu), ("Snap apps", upd_snaps), ("Docker images", upd_docker), ("App dependencies", upd_projects), ("Tools", upd_tools)):
        if label == "Snap apps" and not shutil.which("snap"):
            continue
        try:
            groups += fn()
        except Exception as e:
            print(f"update check for {label} failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            groups.append({"group": label, "items": [], "failed": True})
    for g in groups:
        g["items"].sort(key=lambda x: (not x["sec"], x["name"].lower()))
    r = {"t": time.time(), "groups": groups}
    tmp = os.path.join(DATA, "updates.tmp")
    with open(tmp, "w") as f:
        json.dump(r, f)
    os.replace(tmp, os.path.join(DATA, "updates.json"))
    return r


def updates_loop():
    try:
        with open(os.path.join(DATA, "updates.json")) as f:
            r = json.load(f)
        with lock:
            state["updates"] = r
        last = r["t"]
    except (OSError, ValueError, KeyError):
        last = 0
    time.sleep(20)
    while True:
        now = datetime.datetime.now(TZ)
        due = now.replace(hour=CHECK_HOUR, minute=0, second=0, microsecond=0)
        if due > now:
            due -= datetime.timedelta(days=1)
        if check_now.is_set() or last < due.timestamp():
            check_now.clear()
            with lock:
                state["checking"] = True
            try:
                r = check_updates()
                with lock:
                    state["updates"] = r
            except Exception as e:
                print(f"update check failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            with lock:
                state["checking"] = False
            last = time.time()
        check_now.wait(60)


def updates_summary(u):
    if not u:
        return None
    rows = [{"group": g["group"], "n": len(g["items"]), "sec": sum(x["sec"] for x in g["items"]), "failed": bool(g.get("failed"))} for g in u["groups"]]
    return {"t": u["t"], "rows": rows}


# ---------- backups and USB sticks ----------
def backup_jobs():
    """Backup lines from this user's own crontab. Lines that are commented out are listed as paused."""
    jobs, paused = [], []
    for line in (run("crontab", "-l").stdout if shutil.which("crontab") else "").splitlines():
        body, _, note = line.strip().partition(" # ")
        if "backup" not in line.lower():
            continue
        name = (note or "Backup").strip().replace("-", " ").replace("_", " ")
        if body.startswith("#"):
            if re.match(r"#\s*\w*\s*[\d*]", body):
                paused.append(name)
            continue
        f = body.split(None, 5)
        if len(f) < 6 or not re.fullmatch(r"[\d*/,\-]+", f[0]):
            continue
        cmd = f[5].replace("\\%", "%")
        cd, out = re.search(r"\bcd\s+(\S+)", cmd), re.search(r">>?\s*([^\s&]+)", cmd)
        base = os.path.expanduser(cd[1]) if cd else os.path.expanduser("~")
        log = os.path.normpath(os.path.join(base, os.path.expanduser(out[1]))) if out and out[1] != "/dev/null" else None
        jobs.append({"id": hashlib.sha256(line.encode()).hexdigest()[:12], "name": name, "cmd": cmd, "base": base, "log": log,
                     "daily": [int(f[1]), int(f[0])] if f[0].isdigit() and f[1].isdigit() and f[2:5] == ["*"] * 3 else None})
    return jobs, paused


def usb_sticks():
    out = []

    def walk(d, usb, model):
        usb = usb or d.get("tran") == "usb"
        model = (d.get("model") or model or "").strip()
        kids = d.get("children") or []
        if usb and (d.get("fstype") or not kids):
            m = d.get("mountpoint")
            x = {"name": d.get("label") or model or d["name"], "dev": "/dev/" + d["name"], "size": int(d["size"] or 0), "fs": d.get("fstype") or "", "mount": m, "free": None}
            if m:
                try:
                    s = os.statvfs(m)
                    x["free"], x["size"] = s.f_bavail * s.f_frsize, s.f_blocks * s.f_frsize
                except OSError:
                    pass
            if x["size"]:
                out.append(x)
        for k in kids:
            walk(k, usb, model)
    if not shutil.which("lsblk"):
        return out
    for d in json.loads(run("lsblk", "-J", "-b", "-o", "NAME,SIZE,FSTYPE,LABEL,MOUNTPOINT,TRAN,MODEL").stdout or "{}").get("blockdevices", []):
        walk(d, False, "")
    return out


def newest_backups(places):
    found = {}
    for top in places:
        for d, dirs, files in os.walk(top):
            deep = d[len(top):].count("/")
            dirs[:] = [x for x in dirs if x not in SKIP - {"backup", "backups"} and not x.startswith(".")] if deep < 3 else []
            if "backup" not in d.lower():
                continue
            for f in files:
                if re.search(r"\.(gz|tgz|zip|sql|dump|zst|xz|tar|bak|db|7z|age|gpg)$", f):
                    try:
                        s = os.stat(os.path.join(d, f))
                    except OSError:
                        continue
                    found[(s.st_dev, s.st_ino)] = {"name": f, "where": d, "size": s.st_size, "t": s.st_mtime}
    return sorted(found.values(), key=lambda x: -x["t"])[:8]


def check_backups():
    jobs, paused = backup_jobs()
    usb = usb_sticks()
    done = {x["target"]: x for x in reversed(history_log()) if x["action"] == "backup"}
    for j in jobs:
        j["t"], j["ok"], j["last"] = None, None, ""
        if j["log"] and os.path.exists(j["log"]):
            j["t"] = os.stat(j["log"]).st_mtime
            try:
                with open(j["log"], "rb") as f:
                    f.seek(max(0, os.stat(j["log"]).st_size - 4000))
                    tail = [x.strip() for x in f.read().decode("utf-8", "replace").splitlines() if x.strip()]
                j["last"] = hide_secrets(tail[-1])[:200] if tail else ""
                j["ok"] = not re.search(r"(?i)\b(error|failed|failure|denied|no space|not found|cannot)\b", " ".join(tail[-3:])) if tail else None
            except OSError:
                pass
        d = done.get(j["id"])
        if d and (j["t"] is None or d["t"] >= j["t"] - 120):
            j["t"], j["ok"] = d["t"], d["ok"]
        if j["daily"]:
            lt = time.localtime()
            n = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, j["daily"][0], j["daily"][1], 0, 0, 0, -1))
            j["next"] = n if n > time.time() else n + 86400
    places = {os.path.dirname(j["base"]) if os.path.dirname(j["base"]) != os.path.dirname(os.path.expanduser("~")) else j["base"] for j in jobs}
    return {"ok": True, "jobs": jobs, "paused": paused, "usb": usb, "files": newest_backups(sorted(places) + [u["mount"] for u in usb if u["mount"]])}


# ---------- actions (password needed) ----------
AUTH, LOG = os.path.join(DATA, "auth.json"), os.path.join(DATA, "actions.jsonl")
sessions, fails, job = {}, [], {"name": None, "start": 0}
job_lock = threading.Lock()


def set_password():
    import getpass
    os.makedirs(DATA, mode=0o700, exist_ok=True)
    a = getpass.getpass("New dashboard password (8 or more characters): ")
    if len(a) < 8:
        sys.exit("Too short. Nothing was changed.")
    if a != getpass.getpass("Type it again: "):
        sys.exit("They don't match. Nothing was changed.")
    salt = os.urandom(16)
    fd = os.open(AUTH + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"salt": salt.hex(), "hash": hashlib.scrypt(a.encode(), salt=salt, n=2**14, r=8, p=1).hex()}, f)
    os.replace(AUTH + ".new", AUTH)
    print("Password saved. You can unlock the Control page now.")


def password_ok(text):
    try:
        with open(AUTH) as f:
            a = json.load(f)
    except (OSError, ValueError):
        return False
    h = hashlib.scrypt(text.encode(), salt=bytes.fromhex(a["salt"]), n=2**14, r=8, p=1)
    return hmac.compare_digest(h, bytes.fromhex(a["hash"]))


def history_log():
    out = []
    for line in read(LOG).splitlines()[-60:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out[::-1]


def user_services():
    d, out = os.path.expanduser("~/.config/systemd/user"), []
    for f in sorted(glob.glob(d + "/*.service")):
        n = os.path.basename(f)[:-8]
        if n != "server-dashboard" and "@" not in n:
            out.append({"name": n, "on": run("systemctl", "--user", "is-active", n + ".service").stdout.strip() == "active"})
    return out


def plan(action, target):
    """Turns a request into one fixed command. Anything not on these lists is refused."""
    if action in ("restart", "start", "stop"):
        with lock:
            known = {c["name"] for c in state["docker"].get("all", [])}
        if target in known:
            return f"{action.capitalize()} {target}", ["docker", action, target]
    if action in ("svc-restart", "svc-start", "svc-stop") and target in {s["name"] for s in user_services()}:
        return f"{action[4:].capitalize()} {target}", ["systemctl", "--user", action[4:], target + ".service"]
    if action == "backup":
        for j in backup_jobs()[0]:
            if j["id"] == target:
                return "Back up: " + j["name"], ["systemd-run", "--user", "--wait", "--collect", "--quiet", "-p", "Nice=10", "-p", "WorkingDirectory=" + os.path.expanduser("~"), "--", "/bin/sh", "-c", j["cmd"]]
    if action == "updates":
        return "Check for updates", None
    if action == "space":
        return "Measure folder sizes", None
    return None


def refresh(*keys):
    for key, fn in (("docker", check_docker), ("backup", check_backups)):
        if key in keys:
            try:
                v = fn()
                with lock:
                    state[key] = v
            except Exception:
                pass


def do(action, target, title, cmd):
    ok, msg = True, ""
    try:
        if action == "updates":
            check_now.set()
        elif action == "space":
            v = check_space()
            with lock:
                state["space"] = v
        else:
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=4 * 3600)
            ok = r.returncode == 0
            msg = "" if ok else hide_secrets((r.stderr or r.stdout).strip())[-200:] or f"Stopped with code {r.returncode}"
    except Exception as e:
        ok, msg = False, type(e).__name__
    with open(LOG, "a") as f:
        f.write(json.dumps({"t": time.time(), "action": action, "target": target, "title": title, "ok": ok, "msg": msg}) + "\n")
    refresh("docker", "backup")
    job.update(name=None)
    job_lock.release()


def app_links():
    """The buttons under Control > Open, from links.json: [{"name": "...", "url": "http..."}]."""
    try:
        with open(LINKS) as f:
            return [{"name": str(x["name"])[:40], "url": str(x["url"])} for x in json.load(f) if re.match(r"https?://", str(x["url"]))][:24]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def control_info(open_):
    d = {"links": app_links(), "set": os.path.exists(AUTH), "open": open_, "job": job["name"], "since": job["start"], "log": [{k: x[k] for k in ("t", "title", "ok", "msg")} for x in history_log()[:12]]}
    if open_:
        with lock:
            d["containers"] = list(state["docker"].get("all", []))
        d["services"] = user_services()
    return d


# ---------- history ----------
def db():
    c = sqlite3.connect(os.path.join(DATA, "history.db"), timeout=10)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def init_db():
    os.makedirs(DATA, mode=0o700, exist_ok=True)
    c = db()
    c.executescript("""CREATE TABLE IF NOT EXISTS m(t INTEGER PRIMARY KEY,cpu REAL,mem REAL,temp REAL,rx REAL,tx REAL);
      CREATE TABLE IF NOT EXISTS outage(start INTEGER PRIMARY KEY,end INTEGER,kind TEXT);
      CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY,v INTEGER);""")
    have = {x[1] for x in c.execute("PRAGMA table_info(m)")}
    for col in ("gpu", "vram", "dsk"):  # added later, so older history files get the new columns
        if col not in have:
            c.execute(f"ALTER TABLE m ADD COLUMN {col} REAL")
    now = int(time.time())
    c.execute("INSERT OR IGNORE INTO kv VALUES('since',?)", (now,))
    last = c.execute("SELECT v FROM kv WHERE k='alive'").fetchone()
    # Only a reboot counts as "server off". If just this dashboard was restarted, nothing is recorded.
    boot = read(PROC + "/sys/kernel/random/boot_id")  # a new one for every start of the machine
    was = c.execute("SELECT v FROM kv WHERE k='boot'").fetchone()
    if last and now - last[0] > 20 and (boot != was[0] if was and boot else boot_time() > last[0]):
        c.execute("INSERT OR IGNORE INTO outage VALUES(?,?,'off')", (last[0], now))
    c.execute("INSERT OR REPLACE INTO kv VALUES('boot',?)", (boot,))
    c.commit()
    return c


def level(v, warn, crit):
    return "good" if v is None or v < warn else "warn" if v < crit else "crit"


def sampler(c):
    prev_io = disk_io()
    prev, prev_net, prev_t, prev_boot = cpu_times(), net_bytes(), time.monotonic(), time.clock_gettime(time.CLOCK_BOOTTIME)
    minute, recent, busy = [], collections.deque(maxlen=3), collections.deque(maxlen=60)
    while True:
        time.sleep(SAMPLE)
        try:
            now, mono, bt = time.time(), time.monotonic(), time.clock_gettime(time.CLOCK_BOOTTIME)
            if (bt - prev_boot) - (mono - prev_t) > GAP:  # the laptop was suspended
                c.execute("INSERT OR IGNORE INTO outage VALUES(?,?,'sleep')", (int(now - (bt - prev_boot)), int(now)))
            cur, net = cpu_times(), net_bytes()
            cpu = 100 * (1 - (cur[1] - prev[1]) / max(1, cur[0] - prev[0]))
            dt = max(.1, mono - prev_t)
            rx, tx = (max(0, a - b) / dt for a, b in zip(net, prev_net))
            io = disk_io()
            rd, wr = (max(0, a - b) / dt for a, b in zip(io, prev_io))
            prev_io = io
            prev, prev_net, prev_t, prev_boot = cur, net, mono, bt
            cpu = min(100, max(0, cpu))
            recent.append(cpu); busy.append(cpu)
            mem, tmp, dsk = memory(), temps(), disk()
            with lock:
                g = dict(state["gpu"])
            avg5 = sum(busy) / len(busy)
            lv = {"cpu": level(avg5, 85, 95), "mem": level(mem["pct"], 85, 95), "disk": level(dsk["pct"], 80, 90),
                  "temp": max(level(tmp["cpu"], 82, 93), level(tmp["ssd"], 68, 78), level(g["temp"], 86, 93), key=["good", "warn", "crit"].index)}
            with lock:
                state["now"] = {"t": now, "cpu": sum(recent) / len(recent), "cores": os.cpu_count(), "load": float(read(PROC + "/loadavg", "0").split()[0]),
                                "mem": mem, "temps": tmp, "disk": dsk, "net": {"rx": rx, "tx": tx}, "io": {"rd": rd, "wr": wr}, "levels": {**lv, "gpu": level(g["temp"], 86, 93)}}
            minute.append((cpu, mem["pct"], tmp["cpu"], rx, tx, g["use"], 100 * g["used"] / g["total"] if g["total"] else None, dsk["pct"]))
            if len(minute) * SAMPLE >= 60:
                cols = [[x for x in col if x is not None] for col in zip(*minute)]
                c.execute("INSERT OR REPLACE INTO m(t,cpu,mem,temp,rx,tx,gpu,vram,dsk) VALUES(?,?,?,?,?,?,?,?,?)", (int(now), *[sum(x) / len(x) if x else None for x in cols]))
                c.execute("DELETE FROM m WHERE t<?", (int(now) - KEEP_DAYS * 86400,))
                minute = []
            c.execute("INSERT OR REPLACE INTO kv VALUES('alive',?)", (int(now),))
            c.commit()
        except Exception as e:
            print(f"sample failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def api_now():
    with lock:
        u = state["updates"]
        s = json.loads(json.dumps({k: v for k, v in state.items() if k not in ("updates", "space")}))
    b = s["backup"]
    times = [j["t"] for j in b["jobs"] if j.get("t")]
    bad = [j["name"] for j in b["jobs"] if j.get("ok") is False]
    late = [j["name"] for j in b["jobs"] if j.get("daily") and j.get("t") and time.time() - j["t"] > 2 * 86400]
    s["docker"].pop("all", None)
    for a in s["apps"]["list"]:
        a.pop("beats", None)
    if "now" not in s or time.time() - s["now"]["t"] > 60:
        return None
    d = {**s["now"], "apps": s["apps"], "gpu": s["gpu"], "docker": s["docker"], "errors": s["errors"], "host": socket.gethostname(), "version": VERSION, **FACTS,
         "updates": updates_summary(u), "checking": s["checking"],
         "backup": {"ok": b["ok"], "jobs": len(b["jobs"]), "t": min(times) if times else None, "bad": bad, "late": late, "usb": b["usb"]}, "reboot": os.path.exists("/run/reboot-required")}
    now = time.time()
    c = db()
    try:
        since = max(c.execute("SELECT v FROM kv WHERE k='since'").fetchone()[0], now - KEEP_DAYS * 86400)
        lt = time.localtime(now)
        month = int(time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1)))
        rx, tx, first = c.execute("SELECT coalesce(sum(rx),0)*60,coalesce(sum(tx),0)*60,min(t) FROM m WHERE t>=?", (month,)).fetchone()
        d["month"] = {"rx": rx, "tx": tx, "since": first or now, "partial": (first or now) - month > 7200}
        outs = c.execute("SELECT start,end,kind FROM outage WHERE end>? ORDER BY start DESC", (since,)).fetchall()
    finally:
        c.close()
    lost = sum(e - max(a, since) for a, e, _ in outs)
    d["outages"] = [{"start": a, "end": e, "kind": k} for a, e, k in outs[:10]]
    d["uptime"] = {"secs": now - boot_time(), "since": since, "pct": max(0, 100 * (1 - lost / max(1, now - since)))}
    a, L = [], d["levels"]
    for x in d["apps"]["list"]:
        if x["status"] == 0:
            a.append({"level": "crit", "text": x["name"] + " is down"})
    if not d["apps"]["ok"] and now - START > 60:
        a.append({"level": "warn", "text": "Uptime Kuma isn't answering"})
    for b in d["docker"]["bad"]:
        a.append({"level": "warn", "text": f"Container {b['name']} has a problem"})
    for n in d["backup"]["bad"]:
        a.append({"level": "warn", "text": f"Backup may have failed: {n}"})
    for n in d["backup"]["late"]:
        a.append({"level": "warn", "text": f"Backup is late: {n}"})
    for k, text in (("temp", "Running hot"), ("disk", "Disk is filling up"), ("mem", "Memory is nearly full"), ("cpu", "CPU has been busy for 5 minutes")):
        if L[k] != "good":
            a.append({"level": L[k], "text": text})
    d["alerts"] = sorted(a, key=lambda x: x["level"])
    return d


def api_history(rng):
    span, step = {"1h": (3600, 60), "24h": (86400, 300), "7d": (604800, 1800)}[rng]
    now = int(time.time())
    c = db()
    try:
        first = c.execute("SELECT min(t) FROM m WHERE t>?", (now - span,)).fetchone()[0]
        start = now - span if first is None or first < now - span * .9 else min(first, now - 600)
        if now - start < 3 * 3600:
            step = 60
        tot = c.execute("SELECT coalesce(sum(rx),0)*60,coalesce(sum(tx),0)*60 FROM m WHERE t>=?", (start,)).fetchone()
        rows = c.execute("SELECT max(t),avg(cpu),avg(mem),avg(temp),avg(rx),avg(tx),avg(gpu),avg(vram),avg(dsk) FROM m WHERE t>=? GROUP BY t/? ORDER BY 1", (start, step)).fetchall()
    finally:
        c.close()
    r = lambda v: None if v is None else round(v, 2)
    return {"range": rng, "from": start, "to": now, "step": step, "total_rx": tot[0], "total_tx": tot[1],
            "points": [{"t": x[0], "cpu": r(x[1]), "mem": r(x[2]), "temp": r(x[3]), "rx": r(x[4]), "tx": r(x[5]), "gpu": r(x[6]), "vram": r(x[7]), "dsk": r(x[8])} for x in rows]}


# ---------- web ----------
class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 15
    server_version, sys_version = "dashboard", ""

    def log_message(self, *a):
        pass

    def send(self, code, body, kind="application/json"):
        self.send_response(code)
        for k, v in (("Content-Type", kind + "; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                     ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "SAMEORIGIN"), ("Referrer-Policy", "no-referrer"),
                     ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src data:")):
            self.send_header(k, v)
        if self.cookie:
            self.send_header("Set-Cookie", self.cookie)
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):
        """Only answer to an IP address or a plain local name, so other websites can't read this page."""
        h = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        try:
            ipaddress.ip_address(h)
            return True
        except ValueError:
            return h == "localhost" or (h != "" and "." not in h) or h.endswith(".local")

    def session(self):
        m = re.search(r"(?:^|;\s*)dash=([\w-]{20,})", self.headers.get("Cookie") or "")
        t = m and m[1]
        if t and sessions.get(t, 0) > time.time():
            sessions[t] = time.time() + 1800  # locks itself again after 30 quiet minutes
            return t
        sessions.pop(t, None)
        return None

    def do_POST(self):
        reply = lambda code, **k: self.send(code, json.dumps(k).encode())
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        # The special header and the Origin check stop other websites from pressing these buttons.
        if not self.host_ok() or self.headers.get("X-Dash") != "1" or self.headers.get("Origin") != "http://" + (self.headers.get("Host") or "") or not 0 < size <= 4096:
            self.close_connection = True
            return reply(403, error="Not allowed")
        try:
            q = json.loads(self.rfile.read(size))
            action, target = str(q.get("action", "")), str(q.get("target", ""))
        except (ValueError, AttributeError):
            return reply(400, error="Bad request")
        if self.path == "/api/login":
            with lock:
                fails[:] = [t for t in fails if t > time.time() - 300]
                if len(fails) >= 5:
                    return reply(429, error="Too many tries. Wait 5 minutes.")
                fails.append(time.time())
            if not password_ok(str(q.get("password", ""))):
                return reply(401, error="Wrong password")
            with lock:
                fails.clear()
                for t in [t for t, e in sessions.items() if e < time.time()]:
                    del sessions[t]
            t = secrets.token_urlsafe(32)
            sessions[t] = time.time() + 1800
            self.cookie = f"dash={t}; Path=/; HttpOnly; SameSite=Strict"
            return reply(200, ok=True)
        t = self.session()
        if not t:
            return reply(401, error="Locked. Enter your password.")
        if self.path == "/api/logout":
            sessions.pop(t, None)
            return reply(200, ok=True)
        if self.path != "/api/do":
            return reply(404, error="Not found")
        p = plan(action, target)
        if not p:
            return reply(400, error="That isn't something this page can do")
        if not job_lock.acquire(blocking=False):
            return reply(409, error="Something else is still running")
        job.update(name=p[0], start=time.time())
        threading.Thread(target=do, args=(action, target, *p), daemon=True).start()
        reply(200, ok=True)

    cookie = None

    def do_GET(self):
        if not self.host_ok():
            return self.send(421, b'{"error":"wrong address"}')
        u = urllib.parse.urlsplit(self.path)
        try:
            if u.path == "/":
                return self.send(200, PAGE.encode(), "text/html")
            if u.path == "/favicon.ico":
                return self.send(204, b"")
            if u.path == "/api/now":
                d = api_now()
                return self.send(200, json.dumps(d).encode()) if d else self.send(503, b'{"error":"starting"}')
            if u.path == "/api/apps":
                with lock:
                    x = {"apps": state["apps"], "docker": state["docker"]}
                    x = json.dumps(x).encode()
                return self.send(200, x)
            if u.path == "/api/control":
                return self.send(200, json.dumps(control_info(bool(self.session()))).encode())
            if u.path == "/api/backup":
                with lock:
                    x = json.loads(json.dumps(state["backup"]))
                for j in x["jobs"]:
                    j.pop("cmd", None)
                return self.send(200, json.dumps({**x, "job": job["name"]}).encode())
            if u.path == "/api/disk":
                with lock:
                    x = state["space"]
                return self.send(200, json.dumps({"space": x, "others": other_disks()}).encode())
            if u.path == "/api/memory":
                return self.send(200, json.dumps(memory_users()).encode())
            if u.path == "/api/updates":
                with lock:
                    x = state["updates"] or {"t": None, "groups": []}
                return self.send(200, json.dumps(x).encode())
            if u.path == "/api/history":
                rng = urllib.parse.parse_qs(u.query).get("range", ["24h"])[0]
                if rng not in ("1h", "24h", "7d"):
                    return self.send(400, b'{"error":"bad range"}')
                return self.send(200, json.dumps(api_history(rng)).encode())
            self.send(404, b'{"error":"not found"}')
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        print("request failed:", sys.exc_info()[0].__name__, file=sys.stderr, flush=True)


def main():
    init_db().close()

    def sample():
        sampler(db())
    threading.Thread(target=sample, daemon=True).start()
    signal.signal(signal.SIGUSR1, lambda *_: check_now.set())  # asks for an update check right now
    threading.Thread(target=updates_loop, daemon=True).start()
    for key, fn, every in (("apps", check_apps, 20), ("docker", check_docker, 30), ("gpu", check_gpu, 10), ("space", check_space, 6 * 3600), ("backup", check_backups, 300), ("errors", check_errors, 60)):
        threading.Thread(target=slow_loop, args=(key, fn, every), daemon=True).start()
    while True:  # after a restart the network address may not be ready yet
        try:
            srv = Server((HOST, PORT), Handler)
            break
        except OSError as e:
            if time.time() - START > 180:
                sys.exit(f"Can't use {HOST}:{PORT}: {e}")
            time.sleep(3)
    print(f"Dashboard ready at http://{HOST}:{PORT}", flush=True)
    srv.serve_forever()


START, FACTS = time.time(), facts()
PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Server dashboard</title>
<style>
:root{color-scheme:dark;--bg:#0f0f12;--card:#1a1a1f;--line:#2d2d34;--track:#33333c;--t1:#f5f5f7;--t2:#b9b9c0;--t3:#94949c;--ac:#8d7dff;--ac2:#d9682f;--good:#0aac23;--warn:#fbb315;--crit:#dc3c3d;--pill:#12381c;--pillt:#6fdc85;--on:#34343c}
:root[data-theme=light]{color-scheme:light;--bg:#f3f3f5;--card:#fff;--line:#e2e2e7;--track:#e6e4fb;--t1:#17171b;--t2:#55555e;--t3:#6d6d77;--ac:#5c46dd;--ac2:#c2541d;--pill:#d9f5e0;--pillt:#0b6b28;--on:#e4e4ea}
*{box-sizing:border-box;margin:0}
html,body{height:100%;background:var(--bg);color:var(--t1);font-family:Roboto,system-ui,"Segoe UI",sans-serif;-webkit-tap-highlight-color:transparent}
body{overflow:hidden}
#root{position:absolute;left:0;top:0;transform-origin:0 0;padding:18px 20px;display:flex;flex-direction:column;gap:14px;background:var(--bg)}
header{display:flex;align-items:center;gap:12px;flex:none;min-height:56px}
#overall{display:flex;align-items:center;gap:14px;min-width:0;flex:1}
#overall .ic{width:40px;height:40px;flex:none}#overall>div{min-width:0}
h1{font-size:26px;font-weight:600;line-height:1.15;display:flex;align-items:center;gap:10px;white-space:nowrap}
.pill{font-size:15px;font-weight:500;padding:4px 11px;border-radius:20px;background:var(--pill);color:var(--pillt)}
.pill.warn{background:#fbb315;color:#0b0b0b}.pill.crit{background:#c42f31;color:#fff}
#why{font-size:16px;color:var(--t2);line-height:1.3;margin-top:3px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#clock{text-align:right;flex:none;margin-left:6px}
#time{font-size:34px;font-weight:600;line-height:1;font-variant-numeric:tabular-nums}
#date{font-size:15px;color:var(--t2);margin-top:5px}
button{font:inherit;color:var(--t1);background:var(--card);border:1px solid var(--line);border-radius:12px;cursor:pointer}
button:focus-visible,.card:focus-visible{outline:2px solid var(--ac);outline-offset:2px}
.sq{width:48px;height:48px;flex:none;display:grid;place-items:center}
.ranges{display:flex;flex:none}
.ranges button{height:48px;min-width:50px;padding:0 9px;font-size:16px;border-radius:0;color:var(--t2);margin-left:-1px}
.ranges button:first-child{border-radius:12px 0 0 12px}.ranges button:last-child{border-radius:0 12px 12px 0}
.ranges button[aria-pressed=true]{background:var(--on);color:var(--t1);font-weight:600}
#cards{display:grid;gap:14px;grid-template-columns:repeat(4,minmax(0,1fr));grid-auto-rows:130px;flex:none}
.portrait #cards{grid-template-columns:repeat(2,minmax(0,1fr));grid-auto-rows:122px}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:13px 16px;display:flex;flex-direction:column;position:relative;min-width:0;overflow:hidden}
.card[tabindex]{cursor:pointer}
.val{font-size:34px;font-weight:600;line-height:1.1;margin-top:7px;white-space:nowrap}
.val small{font-size:18px;font-weight:400;color:var(--t2);margin-left:5px}
.sub{font-size:15px;color:var(--t2);margin-top:auto;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;position:relative}
.spark{position:absolute;right:16px;top:44px;width:43%;height:46px}
.spark svg,.chart svg{position:absolute;inset:0;width:100%;height:100%;display:block;pointer-events:none;overflow:visible}
.portrait .spark{top:40px;height:42px}
.g{display:none}.gpu .g{display:flex}
.gpu #cards{grid-template-columns:repeat(5,minmax(0,1fr))}.gpu.portrait #cards{grid-template-columns:repeat(2,minmax(0,1fr));grid-auto-rows:108px}
.gpu:not(.portrait) .val{font-size:30px}.gpu:not(.portrait) .val small{font-size:16px}.gpu:not(.portrait) .spark,.gpu:not(.portrait) .meter{width:40%}.gpu.portrait .card{padding:10px 16px}.gpu.portrait .val{margin-top:3px;font-size:32px}.gpu.portrait .spark{top:34px;height:38px}.gpu.portrait .meter{top:52px;bottom:auto}
main{flex:1;min-height:0;display:grid;gap:14px;grid-template-columns:repeat(4,minmax(0,1fr));grid-template-rows:auto minmax(0,1fr);grid-template-areas:"app det upd err" "app out upd err"}
.portrait main{grid-template-columns:repeat(2,minmax(0,1fr));grid-template-rows:auto 128px minmax(0,1fr);grid-template-areas:"app det" "app out" "upd err"}
section{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:14px 16px;display:flex;flex-direction:column;min-width:0;min-height:0;overflow:hidden}
h2{font-size:17px;font-weight:500;color:var(--t1);display:flex;justify-content:space-between;align-items:center;gap:8px;flex:none;white-space:nowrap}
h2 span{font-size:15px;color:var(--t3);font-weight:400}
h2 .badge{display:inline-flex;align-items:center;gap:5px;color:var(--t1)}
h2 .go{font-size:20px;line-height:1}
.meter{position:absolute;right:16px;bottom:19px;width:43%;height:10px;border-radius:5px;background:var(--track);overflow:hidden}
.meter i{display:block;height:100%;border-radius:0 4px 4px 0;background:var(--ac)}
.kv{margin-top:6px}.kv div{display:flex;justify-content:space-between;gap:12px;font-size:16px;padding:6px 0;border-top:1px solid var(--line)}.kv div:first-child{border-top:0}
.kv span{color:var(--t2);flex:none}.kv b{font-weight:400;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#big{position:absolute;inset:0;background:var(--bg);display:none;flex-direction:column;gap:14px;padding:18px 20px;z-index:3}
#big.on{display:flex}#big header h1{flex:1;font-size:26px}
.chart{flex:1;min-height:0;position:relative;touch-action:none;background:var(--card);border-radius:18px;border:1px solid var(--line)}
ul{list-style:none;padding:0;margin-top:8px;flex:1;min-height:0;overflow-y:auto;scrollbar-width:none}
ul::-webkit-scrollbar{display:none}
#apps li{display:flex;align-items:center;gap:10px;padding:9px 0;border-top:1px solid var(--line);font-size:18px}
#apps li:first-child,#errs li:first-child,#outs li:first-child{border-top:0}
#apps b{font-weight:500;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#apps span{font-size:15px;color:var(--t2);white-space:nowrap}
.ic{width:20px;height:20px;flex:none}
#ctl{display:flex;align-items:center;gap:8px;height:48px;padding:0 15px;font-size:16px;font-weight:500;flex:none}
.bbtn{position:absolute;right:14px;top:46px;height:38px;padding:0 13px;font-size:15px;font-weight:500;background:var(--on);border-color:transparent}
.portrait .bbtn{top:38px}.gpu:not(.portrait) .bbtn{right:12px;padding:0 10px;font-size:14px}.gpu.portrait .bbtn{top:32px;height:36px}
.tl{display:flex;flex-wrap:wrap;gap:10px;margin:8px 0 4px}
.tl a,.tl button{display:inline-flex;align-items:center;min-height:48px;padding:0 17px;border-radius:12px;background:var(--on);border:0;color:var(--t1)!important;text-decoration:none;font-size:17px!important;font-weight:500}
.tl .pr,#pw button{background:#5c46dd;color:#fff!important}
#bigL button:disabled{opacity:.45;cursor:default}
#pw{display:flex;gap:10px;margin:10px 0;flex-wrap:wrap}
#pw input{font:inherit;font-size:17px;height:48px;width:270px;max-width:100%;padding:0 14px;border-radius:12px;border:1px solid var(--line);background:var(--bg);color:var(--t1)}
#pw input:focus{outline:2px solid var(--ac)}#pw button{height:48px;padding:0 20px;border:0;font-weight:500}
.rw{display:flex;align-items:center;gap:10px;padding:7px 0;border-top:1px solid var(--line);font-size:16px;min-height:44px}
.rw b{font-weight:500;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.rw b small{font-size:15px;color:var(--t2);font-weight:400;margin-left:8px}
.rw em{font-style:normal;color:var(--t2);font-size:15px;white-space:nowrap}
.rw button{height:40px;padding:0 13px;font-size:15px;background:var(--on);border:0;flex:none}
.cmd{padding:10px 0;border-top:1px solid var(--line);font-size:16px}.cmd b{font-weight:500;margin-right:8px}.cmd span{color:var(--t2)}
.cmd div{display:flex;gap:10px;align-items:center;margin-top:6px}
.cmd code{flex:1;min-width:0;font:15px/1.5 "Roboto Mono",Consolas,monospace;background:var(--bg);border-radius:10px;padding:9px 13px;overflow-x:auto;white-space:nowrap}
.cmd button{height:42px;padding:0 15px;font-size:15px;background:var(--on);border:0}
#bigL .note{color:var(--t1);background:var(--on);border-radius:12px;padding:12px 15px;margin:12px 0 4px}
#ask{position:absolute;inset:0;background:rgba(0,0,0,.6);display:none;align-items:center;justify-content:center;z-index:4;padding:20px}
#ask.on{display:flex}.flow #ask{position:fixed}
#ask>div{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:24px;width:460px;max-width:100%}
#ask p{font-size:19px;line-height:1.4}#ask p+p{font-size:16px;color:var(--t2);margin-top:8px}#ask .tl{justify-content:flex-end;margin-top:20px}
.flow .bbtn{left:12px;right:12px;top:66px;height:34px}.flow #ctl{padding:0 12px}.flow .rw{flex-wrap:wrap}.flow .rw b{flex-basis:55%}.flow .rw b small{display:block;margin:0;white-space:normal}
#upds li{display:flex;align-items:center;gap:10px;padding:8px 0;border-top:1px solid var(--line);font-size:16px}#upds li:first-child{border-top:0}
#upds b{font-weight:500;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}#upds span{font-size:15px;color:var(--t2);white-space:nowrap}
#bigL{display:none;flex:1;min-height:0;overflow-y:auto;background:var(--card);border:1px solid var(--line);border-radius:18px;padding:6px 20px 16px}
.list #bigL{display:block}#bigL .a{display:grid;grid-template-columns:22px minmax(0,1fr) minmax(0,1.5fr) 190px;gap:4px 14px;align-items:center;padding:10px 0;border-top:1px solid var(--line);font-size:17px}
#bigL .a b{font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}#bigL .a em{font-style:normal;color:var(--t2);text-align:right;font-size:16px;white-space:nowrap}
.bts{display:flex;gap:2px;height:22px;justify-content:flex-end}.bts i{flex:1;max-width:8px;border-radius:2px;background:var(--track)}.bts .s1{background:var(--good)}.bts .s0{background:var(--crit)}.bts .s2,.bts .s3{background:var(--warn)}
#bigL .cg{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));column-gap:36px}#bigL .cg .a{grid-template-columns:22px minmax(0,1fr) auto;font-size:16px}
.portrait #bigL .cg,.flow #bigL .cg{grid-template-columns:minmax(0,1fr)}.portrait #bigL .a{grid-template-columns:22px minmax(0,1fr) minmax(0,1.2fr) 170px}.portrait #bigL .cg .a{grid-template-columns:22px minmax(0,1fr) auto}
.flow #bigL .a{grid-template-columns:22px minmax(0,1fr) auto;font-size:16px}.flow #bigL .a em{font-size:14px}.flow #bigL .bts{grid-column:1/4;grid-row:2}
#bigL a{color:var(--ac);font-size:16px}
.list .chart,.list .ranges{display:none}
.memv .chart{flex:none;height:30%}.memv #bigL{display:block;padding-top:14px}
#bigL .m{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,1fr) 150px;gap:4px 16px;align-items:center;padding:8px 0;border-top:1px solid var(--line);font-size:17px}
#bigL .m b{font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}#bigL .m b small{font-size:15px;font-weight:400;color:var(--t2);margin-left:8px}#bigL .m em{font-style:normal;text-align:right;white-space:nowrap}
#bigL .m i{display:block;height:10px;border-radius:5px;background:var(--track);overflow:hidden}#bigL .m i u{display:block;height:100%;background:var(--ac);border-radius:0 4px 4px 0}
.flow #bigL .m{grid-template-columns:minmax(0,1fr) auto}.flow #bigL .m i{grid-column:1/3;grid-row:2}
#bigL h3{font-size:19px;font-weight:600;margin:18px 0 4px;display:flex;justify-content:space-between;gap:12px}#bigL h3 span{font-weight:400;font-size:16px;color:var(--t2)}
#bigL p{font-size:16px;color:var(--t2);line-height:1.4}#bigL .r{display:grid;grid-template-columns:22px minmax(0,1.1fr) minmax(0,1fr);gap:2px 10px;align-items:center;padding:8px 0;border-top:1px solid var(--line);font-size:16px}
#bigL .r b{font-weight:500;overflow-wrap:anywhere}#bigL .r em{font-style:normal;color:var(--t2);text-align:right;overflow-wrap:anywhere}#bigL .r small{grid-column:2/4;font-size:15px;color:var(--t2)}
#errs li{padding:9px 0;border-top:1px solid var(--line)}
#errs p{font-size:14px;color:var(--t2);display:flex;justify-content:space-between;gap:8px}
#errs p b{color:var(--t1);font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#errs p em{font-style:normal;white-space:nowrap}
#errs div{font-size:15px;line-height:1.35;color:var(--t2);margin-top:3px;overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
#outs li{display:flex;justify-content:space-between;gap:10px;font-size:16px;padding:7px 0;border-top:1px solid var(--line)}
#outs li span{color:var(--t2);white-space:nowrap}
.empty{color:var(--t2);font-size:16px;padding-top:4px;line-height:1.4}
#down{position:absolute;inset:0;color:#fff;background:#a51f22;display:none;flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:40px;z-index:5}
#down.on{display:flex}
#down strong{font-size:88px;line-height:1;font-weight:700}#down p{font-size:32px;margin-top:22px}#down p+p{font-size:22px;margin-top:14px;color:#ffe1e1}
.flow{overflow:auto}
.flow #root{position:relative;height:auto!important;width:auto!important;min-height:100%;transform:none!important;padding:14px}
.flow header{flex-wrap:wrap}.flow #overall{flex-basis:100%}.flow #why{white-space:normal}.flow #clock{margin-left:auto}
.flow.flow #cards{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;grid-auto-rows:136px}.flow .card{padding:12px}.flow .val{font-size:25px;margin-top:5px}.flow .val small{font-size:14px}.flow .sub{font-size:13px}
.flow .spark{left:12px;right:12px;width:auto!important;top:68px;height:30px}.flow .meter{left:12px;right:12px;width:auto!important;top:78px;bottom:auto}
.flow main{display:flex;flex-direction:column}.flow section{overflow:visible}.flow ul{overflow:visible}
.flow #down,.flow #big{position:fixed}.flow #big header{flex-wrap:nowrap}.flow #big header h1{font-size:20px}.flow #down strong{font-size:48px}.flow #down p{font-size:22px}
</style></head><body><div id="root">
<header><div id="overall"><svg class="ic" id="oic"></svg><div><h1 id="state">Connecting…</h1><div id="why"></div></div></div>
<div class="ranges" role="group" aria-label="Chart range"><button data-r="1h">1H</button><button data-r="24h">24H</button><button data-r="7d">7D</button></div>
<button id="ctl" data-open="ctl"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M4 7h9M19 7h1M4 17h1M11 17h9"/><circle cx="16" cy="7" r="2.6"/><circle cx="8" cy="17" r="2.6"/></svg>Control</button>
<div id="clock"><div id="time"></div><div id="date"></div></div></header>
<div id="cards"><div class="card" tabindex=0 role=button data-open=cpu><h2>CPU usage <span id="cpuB"><span class=go>›</span></span></h2><div class="val" id="cpuV">–</div><div class=spark data-k=cpu></div><div class="sub" id="cpuS"></div></div><div class="card" tabindex=0 role=button data-open=mem><h2>Memory usage <span id="memB"><span class=go>›</span></span></h2><div class="val" id="memV">–</div><div class=spark data-k=mem></div><div class="sub" id="memS"></div></div><div class="card" tabindex=0 role=button data-open=dsk><h2>Disk usage <span id="dskB"><span class=go>›</span></span></h2><div class="val" id="dskV">–</div><div class="meter"><i id="dskM"></i></div><div class="sub" id="dskS"></div></div><div class="card" tabindex=0 role=button data-open=temp><h2>Temperature <span id="tempB"><span class=go>›</span></span></h2><div class="val" id="tempV">–</div><div class=spark data-k=temp></div><div class="sub" id="tempS"></div></div><div class="card g" tabindex=0 role=button data-open=gpu><h2>GPU usage <span id="gpuB"><span class=go>›</span></span></h2><div class="val" id="gpuV">–</div><div class=spark data-k=gpu></div><div class="sub" id="gpuS"></div></div><div class="card g" tabindex=0 role=button data-open=vram><h2>GPU memory <span id="vramB"><span class=go>›</span></span></h2><div class="val" id="vramV">–</div><div class=spark data-k=vram></div><div class="sub" id="vramS"></div></div><div class="card" tabindex=0 role=button data-open=rx><h2>Incoming traffic <span id="rxB"><span class=go>›</span></span></h2><div class="val" id="rxV">–</div><div class=spark data-k=rx></div><div class="sub" id="rxS"></div></div><div class="card" tabindex=0 role=button data-open=tx><h2>Outgoing traffic <span id="txB"><span class=go>›</span></span></h2><div class="val" id="txV">–</div><div class=spark data-k=tx></div><div class="sub" id="txS"></div></div><div class="card"><h2>Bandwidth <span id="bwB"></span></h2><div class="val" id="bwV">–</div><div class="sub" id="bwS"></div></div><div class="card" tabindex=0 role=button data-open=bk><h2>Backup <span id="bkB"><span class=go>›</span></span></h2><div class="val" id="bkV">–</div><button class="bbtn" data-bk>Back up</button><div class="sub" id="bkS"></div></div></div>
<main><section style="grid-area:app;cursor:pointer" tabindex=0 role=button data-open=apps><h2>Apps <span><span id="appN"></span> <span class="go">›</span></span></h2><ul id="apps"></ul></section>
<section style="grid-area:det"><h2>Server details</h2><div class="kv" id="det"></div></section>
<section style="grid-area:out"><h2>Server uptime <span id="upN"></span></h2><ul id="outs"></ul></section>
<section style="grid-area:upd;cursor:pointer" tabindex=0 role=button data-open=updates><h2>Updates <span class="go">›</span></h2><ul id="upds"></ul><div class="sub" id="updT" style="padding-top:8px"></div></section>
<section style="grid-area:err"><h2>Errors <span id="errN"></span></h2><ul id="errs"></ul></section></main>
<div id="big"><header><h1 id="bigT"></h1><div class="ranges" role="group" aria-label="Chart range"><button data-r="1h">1H</button><button data-r="24h">24H</button><button data-r="7d">7D</button></div><button id="close" class="sq" aria-label="Close"><svg width="22" height="22" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M5 5l14 14M19 5L5 19"/></svg></button></header><div class="chart" id="bigC"></div><div id="bigL"></div></div>
<div id="ask" role="dialog" aria-modal="true"><div><p id="askT"></p><p id="askN"></p><div class="tl"><button id="askNo">Cancel</button><button id="askYes" class="pr">Yes</button></div></div></div>
<div id="down" role="alert"><strong>SERVER DOWN</strong><p id="dsince"></p><p>Checking again every 5 seconds</p></div>
</div><script>
"use strict";
const $=i=>document.getElementById(i),root=$("root"),store={get(k){try{return localStorage.getItem(k)}catch(e){return null}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
let rot=+(new URLSearchParams(location.search).get("rotate")??store.get("rot"))||0,range=store.get("range")||"24h",hist=null,now=null,lastOk=0,firstTry=Date.now(),fails=0,ver=null;
if(![0,90,180,270].includes(rot))rot=0;
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const shapes={good:'<circle cx="12" cy="12" r="11" fill="#0aac23"/><path d="M7 12.5l3.4 3.4L17.2 9" fill="none" stroke="#fff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>',
warn:'<path d="M12 1.8L23 21.5H1z" fill="#fbb315"/><path d="M12 9v5.5M12 18v.2" stroke="#0b0b0b" stroke-width="2.4" stroke-linecap="round"/>',
crit:'<circle cx="12" cy="12" r="11" fill="#dc3c3d"/><path d="M8 8l8 8M16 8l-8 8" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/>',
up:'<circle cx="12" cy="12" r="11" fill="#5c46dd"/><path d="M12 17.5V7M7.5 11.2L12 6.7l4.5 4.5" fill="none" stroke="#fff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>',
idle:'<circle cx="12" cy="12" r="11" fill="#55555b"/><path d="M7 12h10" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/>'};
const icon=k=>`<svg class="ic" viewBox="0 0 24 24" aria-hidden="true">${shapes[k]}</svg>`;
const t12=ms=>new Date(ms).toLocaleTimeString("en-CA",{hour:"numeric",minute:"2-digit",hour12:true}).replace(/\./g,"").toUpperCase();
const day=ms=>new Date(ms).toDateString()===new Date().toDateString()?"Today":new Date(ms).toLocaleDateString("en-CA",{month:"short",day:"numeric"});
const dur=s=>{s=Math.round(s);if(s<90)return s+" sec";const m=Math.round(s/60);if(m<60)return m+" min";const h=Math.floor(m/60);if(h<48)return h+" h "+(m%60)+" min";return Math.floor(h/24)+" days "+(h%24)+" h"};
const gb=b=>b>=1e12?(b/1e12).toFixed(1)+" TB":b>=1e11?Math.round(b/1e9)+" GB":b>=1e9?(b/1e9).toFixed(1)+" GB":b>=1e6?Math.round(b/1e6)+" MB":Math.round(b/1e3)+" KB";
const rate=b=>b==null?"–":b*8>=1e6?(b*8/1e6).toFixed(1)+" Mbps":Math.round(b*8/1e3)+" kbps";
const badge=(id,l,t)=>{const go=T[id.slice(0,-1)]?"<span class=go>›</span>":"";$(id).innerHTML=l==="good"?go:icon(l)+esc(t);$(id).className="badge"};
function fit(){const vw=innerWidth,vh=innerHeight,side=rot%180!==0,ew=side?vh:vw,eh=side?vw:vh;
 const flow=ew<700&&rot===0;document.body.classList.toggle("flow",flow);root.classList.toggle("portrait",!flow&&eh>ew);
 if(!flow){const p=eh>ew,s=Math.min(ew/(p?800:1280),eh/(p?1280:800)),W=ew/s,H=eh/s;root.style.width=W+"px";root.style.height=H+"px";
 const x=rot===90?eh:rot===180?ew:0,y=rot===180?eh:rot===270?ew:0;root.style.transform=`translate(${x}px,${y}px) rotate(${rot}deg) scale(${s})`}
 draw()}
const turn=()=>{rot=(rot+90)%360;store.set("rot",rot);if(location.search)history.replaceState(null,"",location.pathname);fit()};
document.querySelectorAll(".ranges button").forEach(b=>b.onclick=()=>{range=b.dataset.r;store.set("range",range);marks();loadHist()});
const RN={"1h":"Last hour","24h":"Last 24 hours","7d":"Last 7 days"};
function marks(){document.querySelectorAll(".ranges button").forEach(b=>b.setAttribute("aria-pressed",b.dataset.r===range))}
function tick(){const d=new Date();$("time").textContent=t12(+d);$("date").textContent=d.toLocaleDateString("en-CA",{weekday:"long",month:"long",day:"numeric"})}
const T={bk:"Backups",ctl:"Control",dsk:"Disk usage",cpu:"CPU usage",mem:"Memory usage",temp:"Temperature",gpu:"GPU usage",vram:"GPU memory",rx:"Incoming traffic",tx:"Outgoing traffic"};let open=null;
const isNet=k=>k==="rx"||k==="tx",fmt=(k,p)=>isNet(k)?rate(p[k]):p[k].toFixed(0)+(k==="temp"?"°C":"%"),when=t=>(range==="7d"?day(t*1e3)+", ":"")+t12(t*1e3);
function top_(k){if(!isNet(k))return 100;const m=Math.max(...hist.points.map(p=>p[k]||0))*8/1e6;return[.05,.1,.2,.5,1,2,5,10,20,50,100,200,500,1000,2500,10000].find(v=>v>=m)||m}
function paths(k,fx,fy,bot){let d="",a="",seg=[],prev=null;const flush=()=>{if(seg.length){const q=seg.map(p=>p[0].toFixed(1)+" "+p[1].toFixed(1)).join("L");d+="M"+q+(seg.length===1?"h1":"");a+="M"+seg[0][0].toFixed(1)+" "+bot+"L"+q+"L"+seg[seg.length-1][0].toFixed(1)+" "+bot+"Z"}seg=[]};
 let last=null;hist.points.forEach(p=>{if(p[k]==null||(prev&&p.t-prev>hist.step*2.6))flush();if(p[k]!=null){last=[fx(p.t),fy(p[k])];seg.push(last);prev=p.t}});flush();
 return[`<path d="${a}" style="fill:var(--ac)" opacity=".13"/><path d="${d}" fill="none" style="stroke:var(--ac)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`,last]}
const near=(k,t)=>hist.points.reduce((b,q)=>q[k]!=null&&(!b||Math.abs(q.t-t)<Math.abs(b.t-t))?q:b,null);
function draw(){document.querySelectorAll(".spark").forEach(el=>{const k=el.dataset.k,w=el.clientWidth,h=el.clientHeight;if(!hist||!w||hist.points.filter(p=>p[k]!=null).length<2){el.innerHTML="";return}
  const mx=isNet(k)?Math.max(1,...hist.points.map(p=>p[k]||0)):100,fx=t=>(t-hist.from)/(hist.to-hist.from)*(w-6)+1,fy=v=>h-2-Math.min(1,v/mx)*(h-6),r=paths(k,fx,fy,h);
  el.innerHTML=`<svg viewBox="0 0 ${w} ${h}">${r[0]}<circle cx="${r[1][0]}" cy="${r[1][1]}" r="4" style="fill:var(--ac);stroke:var(--card)" stroke-width="2"/></svg>`});
 subs();if(open&&!LV[open])big()}
function subs(){if(!now)return;const n=RN[range];$("cpuS").textContent=n;$("memS").textContent=gb(now.mem.used)+" of "+gb(now.mem.total);if(hist)["rx","tx"].forEach(k=>{const v=size(hist["total_"+k]);$(k+"V").innerHTML=v[0]+"<small>"+v[1]+"</small>";$(k+"S").textContent="Now "+rate(now.net[k])})}
function big(at){const k=open,el=$("bigC"),w=el.clientWidth,h=el.clientHeight;$("bigT").textContent=T[k];if(!hist||hist.points.filter(p=>p[k]!=null).length<2){el.innerHTML='<div class="empty" style="padding:20px">Collecting data. Check back in a few minutes.</div>';return}
 const L=92,x0=hist.from,x1=hist.to,tp=46,bot=h-44,mx=top_(k),fx=t=>L+(t-x0)/(x1-x0)*(w-L-26),fy=v=>bot-Math.min(1,(isNet(k)?v*8/1e6:v)/mx)*(bot-tp);
 let s=`<svg viewBox="0 0 ${w} ${h}" font-size="15" style="fill:var(--t3)">`;
 [0,.25,.5,.75,1].forEach(f=>{const y=bot-f*(bot-tp),v=+(mx*f).toPrecision(3);s+=`<path d="M${L} ${y}H${w-26}" style="stroke:var(--line)"/><text x="${L-10}" y="${y+5}" text-anchor="end">${v}${isNet(k)?" Mbps":k==="temp"?"°C":"%"}</text>`});
 const nt=w>900?6:w>520?4:2;for(let i=0;i<=nt;i++){const t=x0+(x1-x0)*i/nt;s+=`<text x="${fx(t)}" y="${h-16}" text-anchor="${i===0?"start":i===nt?"end":"middle"}">${i===nt?"now":range==="7d"&&x1-x0>2e5?day(t*1e3):t12(t*1e3)}</text>`}
 s+=paths(k,fx,fy,bot)[0];
 if(at!=null){const p=near(k,x0+(at-L)/(w-L-26)*(x1-x0)),x=fx(p.t),f=fmt(k,p)+" · "+when(p.t),tw=f.length*9+22,tx=Math.max(L,Math.min(w-tw-8,x-tw/2));
  s+=`<path d="M${x} ${tp}V${bot}" style="stroke:var(--t3)"/><circle cx="${x}" cy="${fy(p[k])}" r="6" style="fill:var(--ac);stroke:var(--card)" stroke-width="2"/><rect x="${tx}" y="8" width="${tw}" height="30" rx="8" style="fill:var(--on)"/><text x="${tx+tw/2}" y="28" text-anchor="middle" font-size="16" style="fill:var(--t1)">${f}</text>`}
 el.innerHTML=s+"</svg>"}
document.querySelectorAll("[data-open]").forEach(c=>{const f=()=>{open=c.dataset.open;const u=!!LV[open];$("big").classList.toggle("list",u);$("big").classList.toggle("memv",open==="mem"||open==="dsk");$("bigL").innerHTML="";$("big").classList.add("on");u?LV[open]():big();if(open==="mem"||open==="dsk"){$("bigL").scrollTop=0;open==="mem"?mems():disks()}idle()};c.onclick=f;c.onkeydown=e=>{if(e.target===c&&(e.key==="Enter"||e.key===" ")){e.preventDefault();f()}}});
async function ups(){$("bigT").textContent="Updates";const L=$("bigL");L.scrollTop=0;L.innerHTML='<p style="padding-top:14px">Loading…</p>';let d;try{d=await get("/api/updates")}catch(e){L.innerHTML='<p style="padding-top:14px">Can\'t load the list right now.</p>';return}
 L.innerHTML=(d.t?`<p style="padding-top:14px">Checked ${day(d.t*1e3)}, ${t12(d.t*1e3)}. Nothing is installed automatically.</p>`:'<p style="padding-top:14px">The first check hasn\'t finished yet.</p>')+d.groups.map(g=>`<h3>${esc(g.group)}<span>${g.failed?"Couldn't check":g.items.length?g.items.length+(g.items.length===1?" update":" updates"):"Up to date"}</span></h3>`+g.items.map(x=>`<div class="r">${icon(x.sec?"warn":"up")}<b>${esc(x.name)}</b><em>${esc(x.old)}${x.new?(x.old?" → ":"")+esc(x.new):""}</em>${x.note?`<small>${esc(x.note)}</small>`:x.sec?"<small>Security update</small>":""}</div>`).join("")+(g.unchecked?`<p>${g.unchecked} couldn't be checked</p>`:"")).join("")}
async function post(u,b){const c=new AbortController(),t=setTimeout(()=>c.abort(),9000);
 try{const r=await fetch(u,{method:"POST",signal:c.signal,headers:{"Content-Type":"application/json","X-Dash":"1"},body:JSON.stringify(b)});return await r.json()}catch(e){return{error:"No answer from the server"}}finally{clearTimeout(t)}}
let msg="",yes=null;
const ask=(t,n,f)=>{$("askT").textContent=t;$("askN").textContent=n||"";yes=f;$("ask").classList.add("on");$("askNo").focus()};
$("askNo").onclick=()=>$("ask").classList.remove("on");$("askYes").onclick=()=>{$("ask").classList.remove("on");if(yes)yes()};
const go2=k=>{open=k;$("big").classList.remove("memv");$("big").classList.add("on","list");$("bigL").innerHTML="";$("bigL").scrollTop=0;LV[k]();idle()};
async function act(a,t){const r=await post("/api/do",{action:a,target:t||""});msg=r.error||"";idle();
 if(r.error&&r.error.startsWith("Locked")&&open!=="ctl")go2("ctl");else if(open==="ctl"||open==="bk"){LV[open]();setTimeout(()=>{if(open==="ctl"||open==="bk")LV[open]()},1500)}}
const CMDS=[["Update Ubuntu","Shows the list and asks before installing","sudo apt update && sudo apt upgrade"],["Restart the server","Everything goes offline for a few minutes","sudo reboot"],["See live activity","Press q to close it","top"],["Read the latest errors","Only shows them","journalctl -p err -n 30 --no-pager"]];
const stamp=t=>day(t*1e3).replace("Today","today")+", "+t12(t*1e3);
async function ctl(){$("bigT").textContent="Control";let d;try{d=await get("/api/control")}catch(e){return}
 const i0=$("pwi");if(open!=="ctl"||(i0&&(i0.value||document.activeElement===i0)&&!d.open))return;
 const L=$("bigL"),y=L.scrollTop,E=d.job?"disabled":"",dep=n=>/db|postgres|redis|synapse|caddy/.test(n);
 let h="<h3>Open</h3>"+(kiosk?"<p>Links to your apps show here on your PC and phone. They're hidden here because this screen has no Back button.</p>":d.links.length?`<div class="tl">${d.links.map((l,i)=>`<a href="${esc(l.url)}" target="_blank" rel="noopener noreferrer"${i?"":' class="pr"'}>${esc(l.name)}</a>`).join("")}</div>`:"<p>Add your own app links in links.json. The setup guide shows how.</p>");
 h+=`<h3>Actions<span>${d.open?"Unlocked":"Locked"}</span></h3>`+(d.job?`<p class="note">Running: ${esc(d.job)} (${dur(Math.max(0,Date.now()/1e3-d.since))})</p>`:"")+(msg?`<p class="note" role="alert">${esc(msg)}</p>`:"");
 if(!d.set)h+='<p>Set a password first. Run this on the server, then come back here:</p><div class="cmd" style="border:0"><div><code>python3 ~/server-dashboard.py --set-password</code><button data-copy="python3 ~/server-dashboard.py --set-password">Copy</button></div></div>';
 else if(!d.open)h+='<form id="pw"><input id="pwi" type="password" autocomplete="current-password" placeholder="Dashboard password" aria-label="Dashboard password"><button>Unlock</button></form>';
 else{const bt=(a,n,q,w)=>`<button data-a="${a}" data-t="${esc(n)}" data-q="${q}" data-w="${esc(w)}" ${E}>${q}</button>`;
  h+=`<div class="tl"><button class="pr" data-go="bk">Back up now</button><button data-a="updates" ${E}>Check for updates</button><button data-a="space" ${E}>Measure disk again</button><button data-lock="1">Lock</button></div>`;
  if(d.services.length)h+="<h3>Services</h3>"+d.services.map(x=>`<div class="rw">${icon(x.on?"good":"idle")}<b>${esc(x.name)}</b>${x.on?bt("svc-restart",x.name,"Restart","It will be offline for a moment.")+bt("svc-stop",x.name,"Stop","It stays off until you start it."):bt("svc-start",x.name,"Start","")}</div>`).join("");
  d.containers.sort((a,b)=>(b.state==="running")-(a.state==="running")||a.name.localeCompare(b.name));
  h+="<h3>Docker containers</h3>"+d.containers.map(x=>`<div class="rw">${icon(x.state==="running"?"good":"idle")}<b>${esc(x.name)}</b>${x.state==="running"?bt("restart",x.name,"Restart",dep(x.name)?"Apps that depend on it will stop working for a moment.":"It will be offline for a moment.")+bt("stop",x.name,"Stop",dep(x.name)?"Apps that depend on it will stop working until you start it again.":"It stays off until you start it again."):bt("start",x.name,"Start","If this was a one-time job, it will run again.")}</div>`).join("")}
 h+="<h3>Needs the terminal</h3><p>These change the whole system, so log in to the server and run them yourself.</p>"+CMDS.map(c=>`<div class="cmd"><b>${c[0]}</b><span>${c[1]}</span><div><code>${esc(c[2])}</code><button data-copy="${esc(c[2])}">Copy</button></div></div>`).join("");
 if(d.log.length)h+="<h3>Recent actions</h3>"+d.log.map(x=>`<div class="rw">${icon(x.ok?"good":"warn")}<b>${esc(x.title)}<small>${esc(x.msg||"")}</small></b><em>${stamp(x.t)}</em></div>`).join("");
 h+='<h3>Screen</h3><div class="tl"><button data-turn="1">Rotate</button><button data-flip="1">Light or dark</button></div>';
 L.innerHTML=h;L.scrollTop=y;
 const f=$("pw");if(f)f.onsubmit=async e=>{e.preventDefault();const i=$("pwi"),v=i.value;i.value="";i.blur();const r=await post("/api/login",{password:v});msg=r.error||"";fit();ctl()}}
async function bk(){$("bigT").textContent="Backups";let d;try{d=await get("/api/backup")}catch(e){return}if(open!=="bk")return;const L=$("bigL"),y=L.scrollTop;
 L.innerHTML=(d.job?`<p class="note">Running: ${esc(d.job)}</p>`:"")+(msg?`<p class="note" role="alert">${esc(msg)}</p>`:"")
 +"<h3>Backup jobs</h3>"+(d.jobs.length?d.jobs.map(j=>`<div class="rw">${icon(j.ok===false?"warn":j.t?"good":"idle")}<b>${esc(j.name)}<small>${j.t?"last "+stamp(j.t):"never run"}${j.next?" · next "+t12(j.next*1e3):""}</small></b><button data-a="backup" data-t="${j.id}" data-n="${esc(j.name)}" data-q="Back up" data-w="This runs your existing backup now." ${d.job?"disabled":""}>Back up now</button></div>${j.last?`<p style="padding-bottom:8px;overflow-wrap:anywhere">Log: ${esc(j.last)}</p>`:""}`).join(""):"<p>No backup job found in your schedule.</p>")
 +d.paused.map(p=>`<div class="rw">${icon("idle")}<b>${esc(p)}</b><em>Paused</em></div>`).join("")
 +"<h3>USB sticks</h3>"+(d.usb.length?d.usb.map(u=>`<div class="rw">${icon(u.mount?"good":"idle")}<b>${esc(u.name)}<small>${esc([u.dev,u.fs,u.mount].filter(Boolean).join(" · "))}</small></b><em>${u.free!=null?gb(u.free)+" free of "+gb(u.size):gb(u.size)+", not mounted"}</em></div>`).join(""):"<p>None plugged in.</p>")
 +"<h3>Newest backup files</h3>"+(d.files.length?d.files.map(f=>`<div class="rw"><b>${esc(f.name)}<small>${esc(f.where)}</small></b><em>${gb(f.size)} · ${stamp(f.t)}</em></div>`).join(""):"<p>None found.</p>");L.scrollTop=y}
$("bigL").addEventListener("click",e=>{const b=e.target.closest("button");if(!b||b.disabled)return;const s=b.dataset;
 if(s.go){msg="";go2(s.go)}else if(s.turn)turn();else if(s.flip)flip();else if(s.lock)post("/api/logout",{x:1}).then(()=>{msg="";ctl()});
 else if(s.copy){const t=document.createElement("textarea");t.value=s.copy;document.body.append(t);t.select();document.execCommand("copy");t.remove();b.textContent="Copied";setTimeout(()=>b.textContent="Copy",1500)}
 else if(s.a){msg="";if(s.q)ask(`${s.q} ${s.n||s.t}?`,s.w,()=>act(s.a,s.t));else act(s.a,s.t)}});
document.querySelector("[data-bk]").onclick=e=>{e.stopPropagation();msg="";go2("bk")};
setInterval(()=>{if(open==="ctl")ctl();if(open==="bk")bk()},4000);
const LV={bk,ctl,updates:ups,apps:()=>{$("bigL").scrollTop=0;appv()}},kiosk=/; wv\)/.test(navigator.userAgent);
async function appv(){$("bigT").textContent="App status";let d;try{d=await get("/api/apps")}catch(e){return}if(open!=="apps")return;const A=d.apps.list,D=d.docker.all||[],bad=new Set(d.docker.bad.map(b=>b.name));
 const rk=c=>bad.has(c.name)?0:c.state==="running"?1:2;D.sort((a,b)=>rk(a)-rk(b)||a.name.localeCompare(b.name));
 const M={1:["good","Up"],0:["crit","Down"],2:["warn","Checking"],3:["idle","Maintenance"]},up=A.filter(a=>a.status===1).length,run=D.filter(c=>c.state==="running").length;
 $("bigL").innerHTML=`<h3>Apps<span>${d.apps.off?"":d.apps.ok?up+" of "+A.length+" up":"Uptime Kuma isn't answering"}</span></h3>`+(d.apps.off?"<p>Connect Uptime Kuma to see if your apps are up. The setup guide shows how.</p>":"")+A.map(a=>{const m=M[a.status]||["idle","No data"];return`<div class="a">${icon(m[0])}<b>${esc(a.name)}</b><div class="bts">${(a.beats||[]).map(b=>`<i class="s${+b}"></i>`).join("")}</div><em>${m[1]}${a.ping!=null?" · "+Math.round(a.ping)+" ms":""}${a.up24!=null?" · "+(a.up24>=.99995?"100":(a.up24*100).toFixed(1))+"%":""}</em></div>`}).join("")
  +(d.docker.ok?`<h3>Docker containers<span>${run} running${D.length>run?", "+(D.length-run)+" stopped":""}</span></h3><div class="cg">`+D.map(c=>`<div class="a">${icon(bad.has(c.name)?"warn":c.state==="running"?"good":"idle")}<b>${esc(c.name)}</b><em>${esc(c.status.replace(/About /,"").replace(/^Exited \((\d+)\)/,"Stopped"))}</em></div>`).join("")+"</div>":"<p>Can't read Docker right now.</p>")
  +(kiosk||!d.apps.url?"":`<p style="padding-top:18px"><a href="${esc(d.apps.url.replace(/\/\/(localhost|127\.0\.0\.1)/,"//"+location.hostname))}" target="_blank" rel="noopener">Open Uptime Kuma</a></p>`)}
setInterval(()=>{if(open==="apps")appv()},10000);
async function mems(){let d;try{d=await get("/api/memory")}catch(e){return}if(open!=="mem")return;const mx=Math.max(...d.list.map(x=>x.ram));
 $("bigL").innerHTML=`<p style="padding-bottom:10px">What's using the ${gb(d.used)} right now. Swap is memory moved to disk.</p>`+d.list.map(x=>`<div class="m"><b>${esc(x.name)}<small>${[x.kind,x.swap>2e7?gb(x.swap)+" swap":""].filter(Boolean).join(" · ")}</small></b><i><u style="width:${100*x.ram/mx}%"></u></i><em>${gb(x.ram)}</em></div>`).join("")}
const spd=b=>b>=1e6?(b/1e6).toFixed(1)+" MB/s":Math.round(b/1e3)+" KB/s";
async function disks(){let d;try{d=await get("/api/disk")}catch(e){return}if(open!=="dsk")return;const S=d.space,L=S?S.list:[],mx=Math.max(1,...L.map(x=>x.size));
 $("bigL").innerHTML=`<p style="padding-bottom:10px">${gb(now.disk.used)} used, ${gb(now.disk.free)} free. Reading ${spd(now.io.rd)}, writing ${spd(now.io.wr)}.${S&&S.t?` Folder sizes measured ${day(S.t*1e3).replace("Today","today")}, ${t12(S.t*1e3)}.`:""}</p>`
 +(S?L.length?L.map(x=>`<div class="m"><b>${esc(x.name)}<small>${esc([x.note||x.kind,x.unused?gb(x.unused)+" not in use":""].filter(Boolean).join(" · "))}</small></b><i><u style="width:${100*x.size/mx}%"></u></i><em>${gb(x.size)}</em></div>`).join(""):"<p>Couldn't measure folder sizes.</p>":"<p>Measuring folder sizes. This can take a few minutes the first time.</p>")
 +(d.others.length?`<h3>Other disks and partitions</h3>`+d.others.map(x=>`<div class="m"><b>${esc(x.name)}</b><i><u style="width:${100*x.used/x.total}%"></u></i><em>${gb(x.used)} / ${gb(x.total)}</em></div>`).join(""):"")}
setInterval(()=>{if(open==="mem")mems();if(open==="dsk")disks()},10000);
$("bigL").addEventListener("scroll",()=>idle());
const shut=()=>{open=null;msg="";$("ask").classList.remove("on");$("big").classList.remove("on")};$("close").onclick=shut;addEventListener("keydown",e=>{if(e.key==="Escape")shut()});
let it;const idle=()=>{clearTimeout(it);it=setTimeout(shut,120000)};
{const el=$("bigC"),go=e=>{if(e.target===el&&open&&!LV[open]&&hist){big(e.offsetX);idle()}};el.addEventListener("pointermove",go);el.addEventListener("pointerdown",go);el.addEventListener("pointerleave",e=>{if(e.pointerType==="mouse"&&open&&!LV[open])big()})}
const setTheme=t=>{document.documentElement.dataset.theme=t;store.set("theme",t)};setTheme(store.get("theme")||"dark");const flip=()=>setTheme(document.documentElement.dataset.theme==="dark"?"light":"dark");
const size=b=>b==null?["–",""]:b>=1e12?[(b/1e12).toFixed(2),"TB"]:b>=1e10?[Math.round(b/1e9),"GB"]:b>=1e9?[(b/1e9).toFixed(1),"GB"]:b>=1e7?[Math.round(b/1e6),"MB"]:[(b/1e6).toFixed(1),"MB"];
const gib=b=>{const v=b/2**30;return v>=10?Math.round(v):+v.toFixed(1)};
const W={good:"",warn:"High",crit:"Very high"};
function show(d){now=d;const L=d.levels,n1=(b,u)=>(b/(u||1e9)).toFixed(b/1e9<10?1:0);
 $("cpuV").innerHTML=Math.round(d.cpu)+"<small>%</small>";badge("cpuB",L.cpu,W[L.cpu]);
 $("memV").innerHTML=Math.round(d.mem.pct)+"<small>%</small>";badge("memB",L.mem,W[L.mem]);
 $("dskV").innerHTML=n1(d.disk.used)+`<small>/ ${gb(d.disk.total)}</small>`;$("dskS").textContent=Math.round(d.disk.pct)+"% used";$("dskM").style.width=d.disk.pct+"%";badge("dskB",L.disk,{warn:"Filling up",crit:"Almost full"}[L.disk]||"");
 $("tempV").innerHTML=d.temps.cpu==null?"–":Math.round(d.temps.cpu)+"<small>°C</small>";$("tempS").textContent=[d.temps.ssd!=null?`SSD ${Math.round(d.temps.ssd)}°C`:null,d.temps.fan!=null?(d.temps.fan?`fan ${d.temps.fan} rpm`:"fan off"):null].filter(Boolean).join(" · ")||(d.temps.cpu==null?"No sensor found":"CPU");badge("tempB",L.temp,{warn:"Hot",crit:"Too hot"}[L.temp]||"");
 const g=d.gpu,gs=g.state;if(root.classList.contains("gpu")!==g.present){root.classList.toggle("gpu",g.present);setTimeout(draw)}
 if(g.present){$("gpuV").innerHTML=g.use==null?"–":Math.round(g.use)+"<small>%</small>";$("gpuS").textContent={asleep:"Asleep, saving power",missing:"Driver not installed",nodriver:"Driver not working",error:"Can't read GPU"}[gs]||[g.temp!=null?Math.round(g.temp)+"°C":null,g.watts!=null?Math.round(g.watts)+" W":null].filter(Boolean).join(" · ")||g.name;badge("gpuB",L.gpu,{warn:"Hot",crit:"Too hot"}[L.gpu]||"");
  $("vramV").innerHTML=g.total?gib(g.used)+`<small>/ ${gib(g.total)} GB</small>`:"–";$("vramS").textContent=g.total?Math.round(100*g.used/g.total)+"% used":g.name}
 const bw=size(d.month.rx+d.month.tx);$("bwV").innerHTML=bw[0]+"<small>"+bw[1]+"</small>";$("bwS").textContent="This month"+(d.month.partial?", since "+day(d.month.since*1e3).replace("Today","today"):"");
 $("upN").textContent=(d.uptime.pct>=99.9995?"100":d.uptime.pct.toFixed(2))+"% · on "+dur(d.uptime.secs).replace(/ \d+ (min|h)$/,"");
 const B=d.backup,ub=B.usb.find(u=>u.mount)||B.usb[0],ago=B.t?Date.now()/1e3-B.t:null;
 $("bkV").innerHTML=!B.ok?"–":ago==null?"–<small>none yet</small>":ago<3600?Math.max(1,Math.round(ago/60))+"<small>min ago</small>":ago<172800?Math.round(ago/3600)+"<small>h ago</small>":Math.round(ago/86400)+"<small>days</small>";
 $("bkS").textContent=ub?(ub.mount&&ub.free!=null?"USB "+gb(ub.free)+" free":"USB not mounted"):"No USB stick";badge("bkB",B.bad.length||B.late.length?"warn":"good","Check");
 $("det").innerHTML=[["OS",d.os],["IP address",d.ip],["Processor",d.cpu_name||d.cores+" cores"],g.present?["GPU",g.name+(g.total?" · "+Math.round(g.total/2**30)+" GB":"")]:["Load",d.load.toFixed(2)+" on "+d.cores+" cores"],["Swap used",d.mem.swap_total?gb(d.mem.swap_used)+" of "+gb(d.mem.swap_total):"none"]].map(r=>`<div><span>${r[0]}</span><b>${esc(r[1])}</b></div>`).join("");
 const A=d.apps.list.slice().sort((a,b)=>(a.status===1)-(b.status===1));$("appN").textContent=d.apps.off?"":d.apps.ok?`${A.filter(a=>a.status===1).length} of ${A.length} up`:"";
 $("apps").innerHTML=(d.apps.off?`<li>${icon("idle")}<b>Uptime Kuma not set up</b></li>`:d.apps.ok?"":`<li>${icon("warn")}<b>Uptime Kuma isn't answering</b></li>`)+A.map(a=>{const m={1:["good","Up"],0:["crit","Down"],2:["warn","Checking"],3:["idle","Maintenance"]}[a.status]||["idle","No data"];return`<li>${icon(m[0])}<b>${esc(a.name)}</b><span>${m[1]}${a.up24!=null?" · "+(a.up24>=.99995?"100":(a.up24*100).toFixed(1))+"%":""}</span></li>`}).join("")
  +(d.docker.ok?`<li>${icon(d.docker.bad.length?"warn":"good")}<b>Docker</b><span>${d.docker.bad.length?esc(d.docker.bad.map(b=>b.name).join(", ")):d.docker.running+" running"}</span></li>`:"");
 const n={off:"Server off",sleep:"Server asleep"};$("outs").innerHTML=d.outages.length?d.outages.map(o=>`<li>${n[o.kind]||"Down"} ${dur(o.end-o.start)}<span>${day(o.start*1e3)}, ${t12(o.start*1e3)}</span></li>`).join(""):'<li class="empty">No outages recorded yet</li>';
 const U=d.updates;$("upds").innerHTML=(d.reboot?`<li>${icon("warn")}<b>Restart needed</b></li>`:"")+(U?U.rows.slice().sort((a,b)=>b.sec-a.sec||b.n-a.n).map(g=>`<li>${icon(g.failed?"idle":g.sec?"warn":g.n?"up":"good")}<b>${esc(g.group)}</b><span>${g.failed?"Not checked":g.sec?g.sec+" security":g.n?g.n+" new":"Up to date"}</span></li>`).join(""):'<li class="empty">First check is running. It can take a few minutes.</li>');
 $("updT").textContent=d.checking?"Checking now…":U?`Checked ${day(U.t*1e3).toLowerCase()==="today"?"today":day(U.t*1e3)}, ${t12(U.t*1e3)}`:"";
 const E=d.errors;$("errN").textContent=E.ok?(E.total?`${E.capped?"500+":E.total} in 24 h`:"last 24 h"):"";
 $("errs").innerHTML=!E.ok?'<li class="empty">Can\'t read the system log. This user may need access to it.</li>':E.list.length?E.list.map(e=>`<li><p><b>${esc(e.src)}</b><em>${e.n>1?e.n+"× · ":""}${day(e.t*1e3)==="Today"?"":day(e.t*1e3)+", "}${t12(e.t*1e3)}</em></p><div>${esc(e.msg)}</div></li>`).join(""):`<li class="empty">${icon("good").replace('class="ic"','class="ic" style="vertical-align:-4px;margin-right:8px"')}No system errors</li>`;
 const lv=d.alerts.some(a=>a.level==="crit")?"crit":d.alerts.length?"warn":"good";$("oic").innerHTML=shapes[lv];$("oic").setAttribute("viewBox","0 0 24 24");
 $("state").innerHTML=esc(d.host)+`<span class="pill ${lv==="good"?"":lv}">${lv==="good"?"Running":lv==="warn"?"Check":"Problem"}</span>`;
 $("why").textContent=d.alerts.length?d.alerts.map(a=>a.text).join(" · "):d.os+" · "+d.ip;draw()}
async function get(u){const c=new AbortController(),t=setTimeout(()=>c.abort(),4500);try{const r=await fetch(u,{signal:c.signal,cache:"no-store"});if(!r.ok)throw Error(r.status);return await r.json()}finally{clearTimeout(t)}}
async function poll(){try{const d=await get("/api/now");if(ver&&d.version!==ver){location.reload();return}ver=d.version;const was=fails>=4;fails=0;lastOk=Date.now();$("down").classList.remove("on");show(d);if(was)loadHist()}
 catch(e){if(!(e instanceof TypeError&&now===null&&fails<0))fails++;if(fails>=4){const s=lastOk||firstTry;$("dsince").textContent=`Since ${day(s)==="Today"?"":day(s)+", "}${t12(s)} · ${dur((Date.now()-s)/1e3)}`;$("down").classList.add("on")}}
 setTimeout(poll,5000)}
async function loadHist(){const r=range;try{const h=await get("/api/history?range="+r);if(r===range){hist=h;draw()}}catch(e){}}
marks();tick();setInterval(tick,1000);addEventListener("resize",()=>{if(!document.activeElement||document.activeElement.tagName!=="INPUT")fit()});fit();poll();loadHist();setInterval(loadHist,60000);
</script></body></html>"""
VERSION = hashlib.sha256(PAGE.encode()).hexdigest()[:12]

if __name__ == "__main__":
    set_password() if sys.argv[1:] == ["--set-password"] else main()
