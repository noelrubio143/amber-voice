#!/usr/bin/env python3
"""
AMBER voice server for AMBERV2RAY and AMBERMANAGER (LiveKit + stdlib only, no pip needed).
Endpoints (JSON, behind Caddy under /api/):
  GET  /api/health
  Group voice:   POST /api/gccall/join    GET /api/gccall/who
  Group chat:    GET  /api/gc/msgs        POST /api/gc/send | ban | delete | clear
  Support chat:  POST /api/support/send   GET /api/support/msgs
                 GET  /api/support/threads | thread      POST /api/support/reply | delete | clear
  Customer call: POST /api/call/start | answer | end      GET /api/call/status | ringing
  Notify:        GET/POST /api/notify/user | admin
  Owner check:   GET  /api/admin/check    (X-Admin-Key)
"""
import base64, hashlib, hmac, json, os, re, secrets, sys, threading, time, uuid
import urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

API_KEY = os.environ["LIVEKIT_API_KEY"]
API_SECRET = os.environ["LIVEKIT_API_SECRET"]
LK_INTERNAL = os.environ.get("LIVEKIT_URL_INTERNAL", "http://127.0.0.1:7880").rstrip("/")
PUBLIC_WS_URL = os.environ["PUBLIC_WS_URL"]
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
# helpers for the AMBER ADMIN CHAT app: STAFF_KEYS="Juan:<key>,Maria:<key>" (key >= 16 chars).
# A staff key can only read/answer customer chats + write in the group chat. Nothing else.
STAFF = {}
for _p in os.environ.get("STAFF_KEYS", "").split(","):
    if ":" in _p:
        _n, _k = _p.split(":", 1)
        _n, _k = re.sub(r"[^\w .-]", "", _n.strip())[:24], _k.strip()
        if _n and len(_k) >= 16:
            STAFF[_k] = _n
SEATS = int(os.environ.get("SEATS", "10"))
BIND_HOST, BIND_PORT = os.environ.get("BIND", "127.0.0.1:8787").split(":")
RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "40"))          # per phone
RATE_IP_PER_MIN = int(os.environ.get("RATE_IP_PER_MIN", "1000"))  # per IP: high, VPN users share one
RATE_NOID_PER_MIN = int(os.environ.get("RATE_NOID_PER_MIN", "200"))  # old apps that send no device id

STATE_FILE = os.environ.get("STATE_FILE", "/var/lib/amber-voice/state.json")


# ---------- tiny JWT (HS256) ----------
def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64u_dec(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jwt_encode(payload):
    h = b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    p = b64u(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(API_SECRET.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
    return f"{h}.{p}.{b64u(sig)}"


def jwt_decode(token):
    try:
        h, p, s = token.split(".")
        good = hmac.new(API_SECRET.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(good, b64u_dec(s)):
            return None
        data = json.loads(b64u_dec(p))
        if data.get("exp", 0) < time.time() or data.get("iss") != API_KEY:
            return None
        return data
    except Exception:
        return None


def admin_token(room):
    now = int(time.time())
    return jwt_encode({"iss": API_KEY, "nbf": now - 5, "exp": now + 60,
                       "video": {"room": room, "roomAdmin": True, "roomList": True}})


# ---------- LiveKit RoomService (twirp/json) ----------
def lk(method, room, body):
    req = urllib.request.Request(
        f"{LK_INTERNAL}/twirp/livekit.RoomService/{method}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + admin_token(room)})
    with urllib.request.urlopen(req, timeout=6) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def participants(room):
    try:
        return lk("ListParticipants", room, {"room": room}).get("participants", [])
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise


# ---------- rate limit ----------
# Every phone is counted by its own id (device header, or its join token), NOT by its IP,
# so many people on the same VPN / carrier address never block each other.
# The IP only has a high ceiling against floods.
HITS_IP, HITS_WHO = {}, {}


def _hit(table, key, limit):
    now = time.time()
    arr = [t for t in table.get(key, []) if now - t < 60]
    arr.append(now)
    table[key] = arr
    if len(table) > 5000:
        for k in [k for k, v in table.items() if not v or now - v[-1] >= 60]:
            table.pop(k, None)
        if len(table) > 5000:
            table.clear()
    return len(arr) > limit


def limited(ip, who):
    if _hit(HITS_IP, ip, RATE_IP_PER_MIN):
        return True
    if who:
        return _hit(HITS_WHO, who, RATE_PER_MIN)
    return _hit(HITS_WHO, "ip:" + ip, RATE_NOID_PER_MIN)


# ---------- state (bans, group chat, support chat) ----------
BANNED = {}     # device id -> {"name", "room", "t"}
SUPPORT = {}    # device id -> {"name","msgs","seq","unread","t"}   (customer <-> owner chat)
GC = {"msgs": [], "seq": 0, "rev": 0}   # group chat; rev changes when something is deleted
GC_ONLINE = {}  # device id -> {"name", "t"}  last time that device checked the group chat
SUP_LOCK = threading.Lock()
EVT = threading.Condition()          # woken on every new chat message (long-poll alerts)
STATS = {"csup": 0, "waiters": 0}    # csup = customer messages since the server started
LAST_SUP = {"v": None}               # latest customer message {name, text}
MAX_WAITERS = 3000  # phones waiting for alerts at the same time (one small thread each)
CALLS = {}                  # device id -> {"name","status","t"}   (customer -> owner calls, memory only)
CALL_RING_SECS = 45
GC_CALL_ROOM, GC_CALL_MAX = "gc_call", int(os.environ.get("GC_CALL_MAX", "0"))  # 0 = no limit
STATS["ring"] = 0           # calls started since the server started
DIRTY = {"v": False}
SUP_MAX_MSGS, SUP_MAX_THREADS, SUP_KEEP_DAYS, GC_MAX_MSGS = 200, 3000, 60, 300
# Empty room = nobody in the voice room. After this many seconds empty, the room and ALL its
# messages are deleted (the Admin Room stays, but its chat is wiped). Short grace so a phone that
# drops its connection for a moment can come back.
STATE_LOCK = threading.Lock()
_save_warned = False


def clean(v, n):
    return re.sub(r"[\x00-\x1f<>]", "", str(v)).strip()[:n]


def dv_of(dev):
    return hashlib.sha256(("amber:" + dev).encode()).hexdigest()[:10] if dev else ""


def save_state():
    """Keeps bans and the group and support chats over a restart. Never fatal: the server works without it."""
    global _save_warned
    try:
        with STATE_LOCK:
            with SUP_LOCK:
                sup_copy = json.loads(json.dumps(SUPPORT))
                gc_copy = json.loads(json.dumps(GC))
            data = {"banned": dict(BANNED), "support": sup_copy, "gc": gc_copy}
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, STATE_FILE)
    except Exception as e:
        if not _save_warned:
            _save_warned = True
            sys.stderr.write("cannot save state (bans/chats are lost on restart): %s\n" % e)


def load_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        BANNED.update(data.get("banned", {}))
        SUPPORT.update(data.get("support") or {})
        g = data.get("gc") or {}
        GC["msgs"], GC["seq"] = g.get("msgs") or [], int(g.get("seq") or 0)
        GC["rev"] = int(g.get("rev") or 0)
    except FileNotFoundError:
        pass
    except Exception as e:
        sys.stderr.write("cannot read state: %s\n" % e)


# ---------- support chat + group chat ----------
def save_soon():
    DIRTY["v"] = True


def bump():
    with EVT:
        EVT.notify_all()


def saver_loop():
    while True:
        time.sleep(5)
        if DIRTY["v"]:
            DIRTY["v"] = False
            save_state()


def new_rev():
    """A new number whenever messages are removed, so open chats reload instead of keeping old bubbles."""
    return int(time.time() * 1000)


def sup_thread(dev, name="", create=False):
    t = SUPPORT.get(dev)
    if t is None and create:
        if len(SUPPORT) >= SUP_MAX_THREADS:  # drop the oldest thread
            oldest = min(SUPPORT, key=lambda k: SUPPORT[k].get("t", 0))
            SUPPORT.pop(oldest, None)
        t = SUPPORT[dev] = {"name": name or "Customer", "msgs": [], "seq": 0, "unread": 0, "t": time.time(), "rev": new_rev()}
    return t


def sup_add(t, who, text):
    t["seq"] += 1
    t["msgs"] = (t["msgs"] + [{"id": t["seq"], "from": who, "text": text, "t": int(time.time())}])[-SUP_MAX_MSGS:]
    t["t"] = time.time()


def msgs_after(msgs, after):
    return [m for m in msgs if m["id"] > after]


def gc_public(m, me_dv):
    out = {k: m[k] for k in ("id", "name", "text", "t") if k in m}
    if m.get("adm"):
        out["adm"] = True
    if m.get("dv") and m["dv"] == me_dv:
        out["mine"] = True
    return out


# ---------- calls ----------
def call_token(room, identity, name):
    """A token that may listen and speak."""
    now = int(time.time())
    return jwt_encode({
        "iss": API_KEY, "sub": identity, "name": name,
        "nbf": now - 5, "exp": now + 3 * 3600,
        "video": {"room": room, "roomJoin": True, "canSubscribe": True,
                  "canPublish": True, "canPublishData": False},
    })


def call_room(dev):
    return "call_" + dv_of(dev)


def call_live(dev):
    """The call of a phone, with a ring that ran out turned into "missed"."""
    c = CALLS.get(dev)
    if c and c["status"] == "ringing" and time.time() - c["t"] > CALL_RING_SECS:
        c["status"] = "missed"
        bump()
    return c


def ringing_calls():
    out = []
    for dev in list(CALLS.keys()):
        c = call_live(dev)
        if c and c["status"] == "ringing":
            out.append({"dev": dev, "name": c["name"], "t": int(c["t"])})
    out.sort(key=lambda x: -x["t"])
    return out


def kick_call_room(dev):
    try:
        room = call_room(dev)
        for p in participants(room):
            remove_quiet(room, p["identity"])
    except Exception:
        pass


def sweep():
    while True:
        time.sleep(20)
        now = time.time()
        with SUP_LOCK:
            for k in [k for k, v in list(SUPPORT.items()) if now - v.get("t", now) > SUP_KEEP_DAYS * 86400]:
                SUPPORT.pop(k, None)
                save_soon()


def remove_quiet(room, identity):
    try:
        lk("RemoveParticipant", room, {"room": room, "identity": identity})
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise


def ban_device(dev, name, room):
    """Bans a phone for good."""
    BANNED[dev] = {"name": name, "room": room, "t": int(time.time())}
    save_state()


class H(BaseHTTPRequestHandler):
    server_version = "amber-voice"

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (self.client_address[0], fmt % a))

    def ip(self):
        return self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()

    def who_key(self):
        """Who is asking, for rate limiting: the phone's id, or its join token, else None."""
        dev = clean(self.headers.get("X-Device", ""), 64)
        if dev:
            return "d:" + dev
        c = self.caller()
        return "t:" + c[1] if c else None

    def send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4096:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def caller(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        data = jwt_decode(auth[7:])
        if not data:
            return None
        return data["video"]["room"], data["sub"]

    def is_admin(self):
        k = self.headers.get("X-Admin-Key", "")
        return bool(ADMIN_KEY) and hmac.compare_digest(k, ADMIN_KEY)

    def staff_name(self):
        k = self.headers.get("X-Staff-Key", "")
        if not k:
            return None
        for sk, nm in STAFF.items():
            if hmac.compare_digest(k, sk):
                return nm
        return None

    def is_helper(self):
        """The owner (admin key) or a staff helper (staff key)."""
        return self.is_admin() or self.staff_name() is not None

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/health":
            return self.send(200, {"ok": True, "seats": SEATS})
        if u.path in ("/api/notify/admin", "/api/notify/user"):
            return self.notify_get(u)
        if u.path in ("/api/call/status", "/api/call/ringing", "/api/gccall/who"):
            return self.call_get(u)
        if u.path.startswith("/api/support/") or u.path == "/api/gc/msgs":
            return self.support_get(u)
        if u.path == "/api/admin/check" and self.is_admin():
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if limited(self.ip(), self.who_key()):
            return self.send(429, {"error": "slow down"})
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/support/") or path.startswith("/api/gc/"):
                return self.support_post(path)
            if path.startswith("/api/call/") or path == "/api/gccall/join":
                return self.call_post(path)
        except urllib.error.URLError as e:
            return self.send(502, {"error": "livekit unreachable: %s" % e})
        except Exception as e:
            return self.send(500, {"error": str(e)})
        self.send(404, {"error": "not found"})

    # ----- support chat + group chat -----
    def dev_header(self):
        return clean(self.headers.get("X-Device", ""), 64)

    def call_get(self, u):
        q = parse_qs(u.query)
        admin = self.is_admin()
        if u.path == "/api/gccall/who":
            try:
                names = [p.get("name") or "Guest" for p in participants(GC_CALL_ROOM)]
            except Exception:
                names = []
            return self.send(200, {"count": len(names), "names": names[:GC_CALL_MAX or None]})
        if u.path == "/api/call/ringing":
            if not admin:
                return self.send(403, {"error": "forbidden"})
            return self.send(200, {"calls": ringing_calls()})
        dev = clean((q.get("dev") or [""])[0], 64) if admin else self.dev_header()
        if not dev:
            return self.send(400, {"error": "no device"})
        c = call_live(dev)
        self.send(200, {"status": c["status"] if c else "none", "name": c["name"] if c else ""})

    def call_post(self, path):
        b = self.body()
        admin = self.is_admin()
        dev = clean(b.get("device") or b.get("dev") or self.dev_header(), 64)
        name = clean(b.get("name", ""), 24) or "Customer"
        if path == "/api/gccall/join":
            if not admin and (not dev or dev in BANNED):
                return self.send(403, {"error": "not allowed"})
            if GC_CALL_MAX and len(participants(GC_CALL_ROOM)) >= GC_CALL_MAX and not admin:
                return self.send(409, {"error": "the group call is full"})
            identity = ("adm_" if admin else "g_") + uuid.uuid4().hex
            nm = "Admin" if admin else name
            return self.send(200, {"token": call_token(GC_CALL_ROOM, identity, nm), "url": PUBLIC_WS_URL,
                                   "room": GC_CALL_ROOM, "identity": identity})
        if path == "/api/call/start":
            if not dev or dev in BANNED:
                return self.send(403, {"error": "not allowed"})
            with SUP_LOCK:
                c = call_live(dev)
                if not c or c["status"] not in ("ringing", "active"):
                    CALLS[dev] = c = {"name": name, "status": "ringing", "t": time.time()}
                    STATS["ring"] += 1
                else:
                    c["name"] = name
            if len(CALLS) > 3000:
                for k in [k for k, v in list(CALLS.items()) if time.time() - v["t"] > 3600][:1000]:
                    CALLS.pop(k, None)
            bump()
            room = call_room(dev)
            identity = "c_" + uuid.uuid4().hex
            return self.send(200, {"token": call_token(room, identity, name), "url": PUBLIC_WS_URL,
                                   "room": room, "identity": identity})
        if path == "/api/call/answer":
            if not admin:
                return self.send(403, {"error": "forbidden"})
            c = call_live(dev)
            if not c or c["status"] != "ringing":
                return self.send(409, {"error": "the call is over"})
            c["status"] = "active"
            bump()
            room = call_room(dev)
            identity = "adm_" + uuid.uuid4().hex
            return self.send(200, {"token": call_token(room, identity, "Admin"), "url": PUBLIC_WS_URL,
                                   "room": room, "identity": identity, "name": c["name"]})
        if path == "/api/call/end":
            c = CALLS.get(dev)
            if c and c["status"] in ("ringing", "active"):
                c["status"] = "declined" if (admin and c["status"] == "ringing") else "ended"
                bump()
            kick_call_room(dev)
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})

    def notify_get(self, u):
        """Long-poll: answers at once when what the app already knows is out of date, else waits up to `wait` seconds."""
        q = parse_qs(u.query)

        def num(name, default=-1):
            try:
                return int((q.get(name) or [str(default)])[0])
            except ValueError:
                return default

        wait = max(0, min(25, num("wait", 25)))
        admin = u.path.endswith("/admin")
        if admin and not self.is_helper():
            return self.send(403, {"error": "forbidden"})
        dev = self.dev_header()
        if not admin and not dev:
            return self.send(400, {"error": "no device"})
        if not admin and dev:
            GC_ONLINE[dev] = {"name": GC_ONLINE.get(dev, {}).get("name", ""), "t": time.time()}
        known = (num("csup"), num("gc"), num("ring"), num("rc")) if admin else (num("sup"), num("gc"))
        me = dv_of(dev)

        def snap():
            with SUP_LOCK:
                g = GC["msgs"][-1] if GC["msgs"] else None
                if admin:
                    gl = next((x for x in reversed(GC["msgs"]) if not x.get("adm")), None)
                    rg = ringing_calls()
                    return ({"csup": STATS["csup"], "unread": sum(t.get("unread", 0) for t in SUPPORT.values()),
                             "last": LAST_SUP["v"], "gc": GC["seq"],
                             "gclast": {"id": gl["id"], "name": gl["name"], "text": gl["text"][:120]} if gl else None,
                             "ring": len(rg), "ringseq": STATS["ring"],
                             "ringname": rg[0]["name"] if rg else "", "ringdev": rg[0]["dev"] if rg else ""},
                            (STATS["csup"], GC["seq"], STATS["ring"], len(rg)))
                t = SUPPORT.get(dev)
                tl = t["msgs"][-1] if t and t["msgs"] else None
                return ({"sup": t["seq"] if t else 0,
                         "suprev": t.get("rev", 0) if t else 0,
                         "suplast": {"from": tl["from"], "text": tl["text"][:120]} if tl else None,
                         "gc": GC["seq"],
                         "gclast": {"id": g["id"], "name": g["name"], "text": g["text"][:120], "mine": g.get("dv") == me,
                                    "adm": bool(g.get("adm"))} if g else None},
                        (t["seq"] if t else 0, GC["seq"]))

        with EVT:
            if STATS["waiters"] >= MAX_WAITERS:
                wait = 0
            STATS["waiters"] += 1
        try:
            deadline = time.time() + wait
            while True:
                data, now_vals = snap()
                if known[0] < 0 or now_vals != known:
                    data["changed"] = known[0] >= 0
                    return self.send(200, data)
                left = deadline - time.time()
                if left <= 0:
                    data["changed"] = False
                    return self.send(200, data)
                with EVT:
                    EVT.wait(timeout=min(left, 5))
        finally:
            with EVT:
                STATS["waiters"] -= 1

    def support_get(self, u):
        q = parse_qs(u.query)
        try:
            after = int((q.get("after") or ["0"])[0])
        except ValueError:
            after = 0
        have = (q.get("rev") or [None])[0]  # the rev the app already shows (old apps send none)

        def stale(rev):
            return have is not None and have != str(rev)

        if u.path == "/api/gc/msgs":
            dev = self.dev_header()
            if dev:
                GC_ONLINE[dev] = {"name": GC_ONLINE.get(dev, {}).get("name", ""), "t": time.time()}
            me = dv_of(dev)
            with SUP_LOCK:
                reset = after > GC["seq"] or stale(GC["rev"])
                msgs = msgs_after(GC["msgs"], 0 if reset else after)
                return self.send(200, {"msgs": [gc_public(m, me) for m in msgs], "seq": GC["seq"],
                                       "reset": reset, "rev": GC["rev"]})
        if u.path == "/api/support/msgs":
            dev = self.dev_header()
            if not dev:
                return self.send(400, {"error": "no device"})
            with SUP_LOCK:
                t = SUPPORT.get(dev)
                if not t:
                    return self.send(200, {"msgs": [], "seq": 0, "reset": after > 0 or stale(0), "rev": 0})
                reset = after > t["seq"] or stale(t.get("rev", 0))
                return self.send(200, {"rev": t.get("rev", 0), "msgs": msgs_after(t["msgs"], 0 if reset else after),
                                       "seq": t["seq"], "reset": reset})
        if not self.is_helper():
            return self.send(403, {"error": "forbidden"})
        if u.path == "/api/support/threads":
            with SUP_LOCK:
                rows = []
                for dev, t in SUPPORT.items():
                    last = t["msgs"][-1] if t["msgs"] else None
                    rows.append({"dev": dev, "name": t["name"], "unread": t.get("unread", 0),
                                 "t": int(t.get("t", 0)), "last": (last or {}).get("text", ""),
                                 "from": (last or {}).get("from", "")})
            rows.sort(key=lambda r: (r["unread"] == 0, -r["t"]))
            return self.send(200, {"threads": rows, "unread": sum(r["unread"] for r in rows)})
        if u.path == "/api/support/thread":
            dev = clean((q.get("dev") or [""])[0], 64)
            with SUP_LOCK:
                t = SUPPORT.get(dev)
                if not t:
                    return self.send(404, {"error": "no thread"})
                if (q.get("mark") or ["0"])[0] == "1" and t.get("unread"):
                    t["unread"] = 0
                    save_soon()
                reset = after > t["seq"] or stale(t.get("rev", 0))
                return self.send(200, {"rev": t.get("rev", 0), "name": t["name"], "msgs": msgs_after(t["msgs"], 0 if reset else after),
                                       "seq": t["seq"], "reset": reset})
        self.send(404, {"error": "not found"})

    def support_post(self, path):
        b = self.body()
        admin = self.is_admin()
        staff = None if admin else self.staff_name()
        dev = clean(b.get("device") or self.dev_header(), 64)
        name = clean(b.get("name", ""), 24) or "Customer"
        text = clean(b.get("text", ""), 300)
        if path == "/api/support/send":
            if not dev or dev in BANNED:
                return self.send(403, {"error": "not allowed"})
            if not text:
                return self.send(400, {"error": "empty"})
            with SUP_LOCK:
                t = sup_thread(dev, name, create=True)
                t["name"] = name
                sup_add(t, "c", text)
                t["unread"] = t.get("unread", 0) + 1
                STATS["csup"] += 1
                LAST_SUP["v"] = {"name": name, "text": text[:120]}
            save_soon()
            bump()
            return self.send(200, {"ok": True})
        if path == "/api/gc/send":
            if admin:
                name = "Admin"
            elif staff:
                name = staff
            elif not dev or dev in BANNED:
                return self.send(403, {"error": "not allowed"})
            if not text:
                return self.send(400, {"error": "empty"})
            with SUP_LOCK:
                GC["seq"] += 1
                m = {"id": GC["seq"], "name": name, "text": text, "t": int(time.time()),
                     "dv": dv_of(dev), "dev": dev}
                if admin or staff:
                    m["adm"] = True
                GC["msgs"] = (GC["msgs"] + [m])[-GC_MAX_MSGS:]
            if dev and not admin:
                GC_ONLINE[dev] = {"name": name, "t": time.time()}
            save_soon()
            bump()
            return self.send(200, {"ok": True})
        if not (admin or staff):
            return self.send(403, {"error": "forbidden"})
        if path == "/api/support/reply":
            tdev = clean(b.get("dev", ""), 64)
            if not text:
                return self.send(400, {"error": "empty"})
            with SUP_LOCK:
                t = SUPPORT.get(tdev)
                if not t:
                    return self.send(404, {"error": "no thread"})
                sup_add(t, "a", text)
            save_soon()
            bump()
            return self.send(200, {"ok": True})
        if not admin:
            return self.send(403, {"error": "owner only"})
        if path == "/api/support/delete":
            with SUP_LOCK:
                SUPPORT.pop(clean(b.get("dev", ""), 64), None)
            save_soon()
            bump()
            return self.send(200, {"ok": True})
        if path == "/api/support/clear":  # every customer's support chat
            with SUP_LOCK:
                SUPPORT.clear()
                LAST_SUP["v"] = None
            save_soon()
            bump()
            return self.send(200, {"ok": True})
        if path == "/api/gc/clear":  # the whole group chat (seq keeps counting up)
            with SUP_LOCK:
                GC["msgs"] = []
                GC["rev"] = new_rev()
            save_soon()
            bump()
            return self.send(200, {"ok": True})
        if path in ("/api/gc/delete", "/api/gc/ban"):
            try:
                mid = int(b.get("id", 0))
            except (TypeError, ValueError):
                return self.send(400, {"error": "bad id"})
            with SUP_LOCK:
                m = next((x for x in GC["msgs"] if x["id"] == mid), None)
                if not m:
                    return self.send(404, {"error": "no message"})
                if path == "/api/gc/delete":
                    GC["msgs"] = [x for x in GC["msgs"] if x["id"] != mid]
                else:
                    bad = m.get("dev")
                    if not bad or m.get("adm"):
                        return self.send(400, {"error": "cannot ban"})
                    GC["msgs"] = [x for x in GC["msgs"] if x.get("dev") != bad]
                GC["rev"] = new_rev()
            if path == "/api/gc/ban":
                ban_device(bad, m.get("name", ""), "gc")
            save_soon()
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})

if __name__ == "__main__":
    threading.stack_size(256 * 1024)  # thousands of waiting threads must stay light
    ThreadingHTTPServer.request_queue_size = 256
    try:
        import resource
        hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    except Exception:
        pass
    load_state()
    save_state()
    threading.Thread(target=sweep, daemon=True).start()
    threading.Thread(target=saver_loop, daemon=True).start()
    srv = ThreadingHTTPServer((BIND_HOST, int(BIND_PORT)), H)
    print("amber-voice token server on %s:%s" % (BIND_HOST, BIND_PORT), flush=True)
    srv.serve_forever()
