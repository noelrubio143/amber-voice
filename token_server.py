#!/usr/bin/env python3
"""
AMBER voice - token + seat server for LiveKit (stdlib only, no pip needed).

Endpoints (all JSON, behind Caddy under /api/):
  POST /api/token        {room, name, device}         -> {token, url, identity}
  POST /api/seat         {seat}   (Bearer <token>)    -> {ok, seat}
  POST /api/leave        (Bearer <token>)             -> {ok}
  POST /api/bye          (Bearer <token>)             -> {ok}   ("X left" notice)
  GET  /api/chat?room=&after=                         -> chat of a video room (no token needed)
  POST /api/chat         {room, name, text, device}   -> send to a video room (no token needed)
  POST /api/rooms/create|delete|lock|unlock|check|add|remove|next|chat   (user rooms)
  GET  /api/admin/check                    (X-Admin-Key)
  GET  /api/admin/list?room=...            (X-Admin-Key)
  GET  /api/admin/bans                     (X-Admin-Key)
  POST /api/admin/kick|unseat|ban {room, identity}   (X-Admin-Key)
  POST /api/admin/banroom {room}           (X-Admin-Key)  ban the room's creator + delete the room
  POST /api/admin/unban   {device}         (X-Admin-Key)
  --- customer support chat + group chat (GC), saved over restarts ---
  POST /api/support/send   {device, name, text}        customer -> owner
  GET  /api/support/msgs?after=   (X-Device)           customer reads own thread
  GET  /api/support/threads        (X-Admin-Key)       inbox of the owner
  GET  /api/support/thread?dev=&after=  (X-Admin-Key)  one customer's thread
  POST /api/support/reply  {dev, text}  (X-Admin-Key)  owner -> customer
  POST /api/support/delete {dev}        (X-Admin-Key)  clear a thread
  POST /api/support/delmsg {dev, id}       (X-Admin-Key)  delete one message
  POST /api/support/clear | /api/gc/clear  (X-Admin-Key)  delete all chats
  POST /api/gc/send        {device, name, text}        write in the group chat
  GET  /api/gc/msgs?after=                             read the group chat
  GET  /api/admin/gc/online                (X-Admin-Key)  who's online in the group chat right now
  POST /api/gc/delete {id} | /api/gc/ban {id}  (X-Admin-Key)
  --- long-poll alerts (the apps wait here and get woken when something new arrives) ---
  GET  /api/notify/admin?csup=&gc=&wait=   (X-Admin-Key)  new customer chat / GC message
  GET  /api/notify/user?sup=&gc=&wait=     (X-Device)     new owner reply / GC message
  --- calls (LiveKit): customer -> owner, and the group voice chat ---
  POST /api/call/start   {device, name}            customer rings the owner -> {token, url, room, identity}
  GET  /api/call/status  (X-Device | admin ?dev=)  ringing | active | ended | declined | missed | none
  GET  /api/call/ringing (X-Admin-Key)             who is ringing now
  POST /api/call/answer  {dev}  (X-Admin-Key)      owner picks up -> {token, url, room, identity}
  POST /api/call/end     {dev?} (X-Device | X-Admin-Key)  hang up / decline
  POST /api/gccall/join  {device, name}            join the group voice chat -> {token, url, room, identity}
  GET  /api/gccall/who                             names in the group voice chat
  GET  /api/staff/me                       (X-Staff-Key)  helper login check; staff keys can also use support/threads, thread, reply, gc/send, notify/admin
  GET  /api/health

Admin = whoever sends the right X-Admin-Key. An admin joins with an identity that starts with
"adm_" (the app shows a crown), can enter every room (locked, full, banned-proof), can kick /
ban / delete, and always has the permanent "Admin Room" that anybody may enter.
"""
import messenger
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
MAX_LISTENERS = int(os.environ.get("MAX_LISTENERS", "200"))
BIND_HOST, BIND_PORT = os.environ.get("BIND", "127.0.0.1:8787").split(":")
RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "40"))          # per phone
RATE_IP_PER_MIN = int(os.environ.get("RATE_IP_PER_MIN", "1000"))  # per IP: high, VPN users share one
RATE_NOID_PER_MIN = int(os.environ.get("RATE_NOID_PER_MIN", "200"))  # old apps that send no device id

STATE_FILE = os.environ.get("STATE_FILE", "/var/lib/amber-voice/state.json")
ADMIN_ROOM = "r_admin"
PASS_TRIES, PASS_WINDOW = 30, 600   # wrong passcodes allowed per room in 10 minutes

ROOM_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
LOCK = threading.Lock()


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


def user_token(room, identity, name):
    now = int(time.time())
    return jwt_encode({
        "iss": API_KEY, "sub": identity, "name": name,
        "nbf": now - 5, "exp": now + 6 * 3600,
        "video": {"room": room, "roomJoin": True, "canSubscribe": True,
                  "canPublish": False, "canPublishData": False},
    })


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


def seat_of(p):
    try:
        return int(json.loads(p.get("metadata") or "{}").get("seat", 0))
    except Exception:
        return 0


def set_seat(room, identity, seat):
    """seat > 0 gives mic permission, seat == 0 takes it away."""
    perm = {"canSubscribe": True, "canPublish": seat > 0, "canPublishData": False}
    if seat > 0:
        perm["canPublishSources"] = ["MICROPHONE"]
    lk("UpdateParticipant", room, {
        "room": room, "identity": identity,
        "metadata": json.dumps({"seat": seat}) if seat else "",
        "permission": perm})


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


# ---------- state (rooms, bans) ----------
ROOMS = {}      # r_xxx -> room dict (user rooms + the admin room)
CHATS = {}      # video room id -> {"chat", "seq", "used"} (chat of normal video rooms)
BANNED = {}     # device id -> {"name", "room", "t"}
WHO = {}        # identity -> {"dev", "name", "room", "t"}   (so an avatar can be banned)
PASS_FAILS = {}  # room id -> times of wrong passcodes
SUPPORT = {}    # device id -> {"name","msgs","seq","unread","t"}   (customer <-> owner chat)
GC = {"msgs": [], "seq": 0, "rev": 0}   # group chat; rev changes when something is deleted
GC_ONLINE = {}  # device id -> {"name", "t"}  last time that device checked the group chat
GC_ONLINE_SECS = 90  # a device not seen in this long is counted as offline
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
IDLE_DELETE = 3600
# Empty room = nobody in the voice room. After this many seconds empty, the room and ALL its
# messages are deleted (the Admin Room stays, but its chat is wiped). Short grace so a phone that
# drops its connection for a moment can come back.
EMPTY_GRACE = int(os.environ.get("EMPTY_GRACE", "60"))
STATE_LOCK = threading.Lock()
_save_warned = False


def clean(v, n):
    return re.sub(r"[\x00-\x1f<>]", "", str(v)).strip()[:n]


def pass_hash(rid, code):
    return hmac.new(API_SECRET.encode(), f"pass:{rid}:{code}".encode(), hashlib.sha256).hexdigest()


def dv_of(dev):
    return hashlib.sha256(("amber:" + dev).encode()).hexdigest()[:10] if dev else ""


def new_room(name, owner, dev):
    return {"name": name, "owner": owner, "dev": dev, "pass": None, "used": time.time(),
            "chat": [], "seq": 0, "list": [], "now": 0}


def save_state():
    """Keeps rooms and bans over a restart. Never fatal: the server works without it."""
    global _save_warned
    try:
        with STATE_LOCK:
            with SUP_LOCK:
                sup_copy = json.loads(json.dumps(SUPPORT))
                gc_copy = json.loads(json.dumps(GC))
            data = {"banned": dict(BANNED), "support": sup_copy, "gc": gc_copy,
                    "rooms": {k: {f: r.get(f) for f in ("name", "owner", "dev", "pass", "list", "now")}
                              for k, r in list(ROOMS.items())}}
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, STATE_FILE)
    except Exception as e:
        if not _save_warned:
            _save_warned = True
            sys.stderr.write("cannot save state (bans/rooms are lost on restart): %s\n" % e)


def load_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        BANNED.update(data.get("banned", {}))
        SUPPORT.update(data.get("support") or {})
        g = data.get("gc") or {}
        GC["msgs"], GC["seq"] = g.get("msgs") or [], int(g.get("seq") or 0)
        GC["rev"] = int(g.get("rev") or 0)
        for rid, d in data.get("rooms", {}).items():
            r = new_room(d.get("name", "Room"), d.get("owner", ""), d.get("dev", ""))
            r["pass"], r["list"], r["now"] = d.get("pass"), d.get("list") or [], d.get("now") or 0
            ROOMS[rid] = r
    except FileNotFoundError:
        pass
    except Exception as e:
        sys.stderr.write("cannot read state: %s\n" % e)
    if ADMIN_ROOM not in ROOMS:  # the admin's own room, open to everybody, never deleted
        ROOMS[ADMIN_ROOM] = new_room("Admin Room \U0001F451", secrets.token_hex(16), "admin")
    ROOMS[ADMIN_ROOM]["pass"] = None
    ROOMS[ADMIN_ROOM]["name"] = "Admin Room \U0001F451"


def say(r, name, text, sys_=False, adm=False, dv=""):
    r["seq"] += 1
    m = {"id": r["seq"], "name": name, "text": text}
    if sys_:
        m["sys"] = True
    if adm:
        m["adm"] = True
    if dv:
        m["dv"] = dv
    r["chat"] = (r["chat"] + [m])[-100:]


def chat_store(room, create=False):
    """Chat storage of any room: user rooms keep it inside ROOMS, video rooms in CHATS."""
    if room in ROOMS:
        return ROOMS[room]
    if room.startswith("r_"):
        return None
    st = CHATS.get(room)
    if st is None and create:
        if len(CHATS) >= 3000:  # memory guard: drop the least recently used
            oldest = min(CHATS, key=lambda k: CHATS[k]["used"])
            CHATS.pop(oldest, None)
        st = CHATS[room] = {"chat": [], "seq": 0, "used": time.time()}
    return st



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
    """A token that may listen AND speak (the normal user_token is listen-only)."""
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
        for rid, r in list(ROOMS.items()):
            try:
                if now - r.get("used", now) < EMPTY_GRACE:
                    continue
                if participants(rid):
                    r["used"] = time.time()
                    continue
                # empty for longer than the grace time
                if rid == ADMIN_ROOM:
                    if r["chat"]:
                        r["chat"] = []   # wipe the Admin Room chat; the room itself stays
                    continue
                ROOMS.pop(rid, None)     # the room and its messages are gone
                PASS_FAILS.pop(rid, None)
                for k in [k for k, v in list(WHO.items()) if v.get("room") == rid]:
                    WHO.pop(k, None)
                save_state()
            except Exception:
                pass  # LiveKit unreachable: keep the room
        for k, v in list(CHATS.items()):  # chats of video rooms
            try:
                if now - v["used"] < EMPTY_GRACE:
                    continue
                if participants(k):
                    v["used"] = time.time()
                else:
                    CHATS.pop(k, None)
            except Exception:
                pass
        for k in [k for k, v in list(WHO.items()) if now - v["t"] > 7 * 3600]:
            WHO.pop(k, None)
        with SUP_LOCK:
            for k in [k for k, v in list(SUPPORT.items()) if now - v.get("t", now) > SUP_KEEP_DAYS * 86400]:
                SUPPORT.pop(k, None)
                save_soon()


def delete_room(rid):
    try:
        for p in participants(rid):
            lk("RemoveParticipant", rid, {"room": rid, "identity": p["identity"]})
    except Exception:
        pass
    ROOMS.pop(rid, None)
    PASS_FAILS.pop(rid, None)
    save_state()


def remove_quiet(room, identity):
    try:
        lk("RemoveParticipant", room, {"room": room, "identity": identity})
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise


def ban_device(dev, name, room):
    """Bans a phone for good, removes it from every room it is in and deletes the rooms it made."""
    BANNED[dev] = {"name": name, "room": room, "t": int(time.time())}
    for ident, w in list(WHO.items()):
        if w.get("dev") == dev:
            try:
                remove_quiet(w["room"], ident)
            except Exception:
                pass
    for rid, r in list(ROOMS.items()):
        if rid != ADMIN_ROOM and r.get("dev") == dev:
            delete_room(rid)
    save_state()


def check_pass(rid, code):
    """None when the passcode is right (or the room is not locked), else (status, body)."""
    r = ROOMS.get(rid)
    if not r or not r.get("pass"):
        return None
    now = time.time()
    fails = [t for t in PASS_FAILS.get(rid, []) if now - t < PASS_WINDOW]
    PASS_FAILS[rid] = fails
    if len(fails) >= PASS_TRIES:
        return 429, {"error": "too many wrong passcodes, try again later", "locked": True}
    if not code:
        return 403, {"error": "passcode required", "locked": True}
    if re.fullmatch(r"\d{4}", code) and hmac.compare_digest(pass_hash(rid, code), r["pass"]):
        return None
    fails.append(now)
    return 403, {"error": "wrong passcode", "locked": True}


def is_owner(r, b):
    given = str(b.get("owner", ""))
    return bool(given) and hmac.compare_digest(given, r["owner"])


def room_api(h, path):
    b = h.body()
    admin = h.is_admin()
    if path == "/api/rooms/create":
        name, dev = clean(b.get("name", ""), 40), clean(b.get("device", ""), 64)
        if not name or not dev or dev in BANNED:
            return h.send(403, {"error": "not allowed"})
        rid, owner = "r_" + uuid.uuid4().hex[:10], uuid.uuid4().hex
        ROOMS[rid] = new_room(name, owner, dev)
        save_state()
        return h.send(200, {"room": rid, "owner": owner})
    who = h.caller()
    rid = who[0] if who else str(b.get("room", ""))
    r = ROOMS.get(rid)
    if not r:
        return h.send(404, {"error": "room deleted"})
    boss = admin or is_owner(r, b)
    changed = True
    if path == "/api/rooms/check":
        changed = False
        bad = None if (boss or not r.get("pass")) else check_pass(rid, str(b.get("passcode", "")))
        if bad:
            return h.send(*bad)
    elif path == "/api/rooms/delete" and boss:
        if rid == ADMIN_ROOM:
            return h.send(409, {"error": "the admin room cannot be deleted"})
        delete_room(rid)
    elif path == "/api/rooms/ban" and admin:  # old app: same as /api/admin/ban
        return h.admin_ban(str(b.get("identity", "")), rid)
    elif path == "/api/rooms/lock" and boss:
        code = str(b.get("passcode", ""))
        if rid == ADMIN_ROOM:
            return h.send(400, {"error": "the admin room is always open"})
        if not re.fullmatch(r"\d{4}", code):
            return h.send(400, {"error": "passcode must be 4 numbers"})
        r["pass"] = pass_hash(rid, code)
        PASS_FAILS.pop(rid, None)
    elif path == "/api/rooms/unlock" and boss:
        r["pass"] = None
    elif path == "/api/rooms/chat" and who:
        changed = False
        me = next((p for p in participants(rid) if p.get("identity") == who[1]), None)
        text = clean(b.get("text", ""), 300)
        if not me or not text:
            return h.send(403, {"error": "cannot chat"})
        say(r, me.get("name", "Guest"), text, adm=who[1].startswith("adm_"))
    elif path == "/api/rooms/add" and boss:
        url, title = clean(b.get("url", ""), 300), clean(b.get("title", ""), 150)
        if not url.startswith("https://"):
            return h.send(400, {"error": "bad url"})
        r["list"].append({"id": uuid.uuid4().hex[:8], "url": url, "title": title})
    elif path == "/api/rooms/remove" and boss:
        i = next((n for n, x in enumerate(r["list"]) if x["id"] == b.get("id")), None)
        if i is not None:
            r["list"].pop(i)
            if i < r["now"]:
                r["now"] -= 1
    elif path == "/api/rooms/next" and boss:
        r["now"] = (r["now"] + 1) % max(1, len(r["list"]))
    else:
        return h.send(403, {"error": "forbidden"})
    if changed and path != "/api/rooms/delete":
        save_state()
    h.send(200, {"ok": True})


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
        if self.path.startswith("/api/m/"):
            return messenger.handle(self, "GET", call_token, PUBLIC_WS_URL)
        u = urlparse(self.path)
        if u.path == "/api/health":
            return self.send(200, {"ok": True, "seats": SEATS})
        if u.path == "/api/staff/me":
            nm = self.staff_name()
            if nm is None:
                return self.send(403, {"error": "forbidden"})
            return self.send(200, {"ok": True, "name": nm})
        if u.path == "/api/rooms":
            rooms = [{"room": k, "name": r["name"], "locked": bool(r.get("pass")),
                      "admin": k == ADMIN_ROOM} for k, r in list(ROOMS.items())]
            rooms.sort(key=lambda x: not x["admin"])  # the admin room is always first
            return self.send(200, {"rooms": rooms})
        if u.path == "/api/chat":
            return self.h_chat_get(parse_qs(u.query))
        if u.path == "/api/rooms/state":
            who = self.caller()
            r = ROOMS.get(who[0]) if who else None
            if not r:
                return self.send(404, {"error": "room deleted"})
            return self.send(200, {"name": r["name"], "chat": r["chat"], "list": r["list"],
                                   "now": r["now"], "count": len(participants(who[0])),
                                   "locked": bool(r.get("pass"))})
        if u.path in ("/api/notify/admin", "/api/notify/user"):
            return self.notify_get(u)
        if u.path in ("/api/call/status", "/api/call/ringing", "/api/gccall/who"):
            return self.call_get(u)
        if u.path.startswith("/api/support/") or u.path == "/api/gc/msgs":
            return self.support_get(u)
        if u.path == "/api/admin/check" and self.is_admin():
            return self.send(200, {"ok": True})
        if u.path == "/api/admin/bans" and self.is_admin():
            return self.send(200, {"banned": [dict(v, device=k) for k, v in list(BANNED.items())]})
        if u.path == "/api/admin/gc/online" and self.is_admin():
            now = time.time()
            rows = [{"device": d, "name": v.get("name") or "", "seconds_ago": int(now - v["t"])}
                    for d, v in list(GC_ONLINE.items()) if now - v["t"] <= GC_ONLINE_SECS]
            rows.sort(key=lambda r: r["seconds_ago"])
            return self.send(200, {"count": len(rows), "online": rows})
        if u.path == "/api/admin/online" and self.is_admin():
            out = []
            total = 0
            for rid, r in list(ROOMS.items()):
                try:
                    ps = participants(rid)
                except Exception:
                    ps = []
                if not ps:
                    continue
                total += len(ps)
                out.append({
                    "room": rid, "name": r["name"], "count": len(ps),
                    "participants": [
                        {"identity": p.get("identity"), "name": p.get("name"),
                         "seat": seat_of(p),
                         "admin": str(p.get("identity", "")).startswith("adm_")}
                        for p in ps
                    ],
                })
            out.sort(key=lambda x: -x["count"])
            return self.send(200, {"total": total, "rooms": out})
        if u.path == "/api/admin/list" and self.is_admin():
            room = (parse_qs(u.query).get("room") or [""])[0]
            if not ROOM_RE.match(room):
                return self.send(400, {"error": "bad room"})
            try:
                ps = participants(room)
            except Exception as e:
                return self.send(502, {"error": str(e)})
            return self.send(200, {"participants": [
                {"identity": p.get("identity"), "name": p.get("name"), "seat": seat_of(p),
                 "admin": str(p.get("identity", "")).startswith("adm_")} for p in ps]})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.startswith("/api/m/"):
            return messenger.handle(self, "POST", call_token, PUBLIC_WS_URL)
        if limited(self.ip(), self.who_key()):
            return self.send(429, {"error": "slow down"})
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/rooms/"):
                return room_api(self, path)
            if path == "/api/token":
                return self.h_token()
            if path == "/api/seat":
                return self.h_seat()
            if path == "/api/leave":
                return self.h_leave()
            if path == "/api/bye":
                return self.h_bye()
            if path == "/api/chat":
                return self.h_chat_post()
            if path.startswith("/api/support/") or path.startswith("/api/gc/"):
                return self.support_post(path)
            if path.startswith("/api/call/") or path == "/api/gccall/join":
                return self.call_post(path)
            if path in ("/api/admin/kick", "/api/admin/unseat", "/api/admin/ban",
                        "/api/admin/banroom", "/api/admin/unban"):
                return self.h_admin(path.rsplit("/", 1)[1])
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
            WHO[identity] = {"dev": dev, "name": nm, "room": GC_CALL_ROOM, "t": time.time()}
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
            WHO[identity] = {"dev": dev, "name": name, "room": room, "t": time.time()}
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
        if path == "/api/support/delmsg":  # remove one message from a customer's chat
            try:
                mid = int(b.get("id", 0))
            except (TypeError, ValueError):
                return self.send(400, {"error": "bad id"})
            with SUP_LOCK:
                t = SUPPORT.get(clean(b.get("dev", ""), 64))
                if not t:
                    return self.send(404, {"error": "no thread"})
                t["msgs"] = [x for x in t["msgs"] if x["id"] != mid]
                t["rev"] = new_rev()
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

    def h_token(self):
        b = self.body()
        room = str(b.get("room", ""))
        admin = self.is_admin()
        name = re.sub(r"[\x00-\x1f<>]", "", str(b.get("name", "")).strip())[:24] or ("Admin" if admin else "Guest")
        if not ROOM_RE.match(room):
            return self.send(400, {"error": "bad room"})
        dev = clean(b.get("device") or self.headers.get("X-Device", ""), 64)
        if not admin:
            if dev and dev in BANNED:
                return self.send(403, {"error": "banned"})
            if len(participants(room)) >= MAX_LISTENERS:
                return self.send(409, {"error": "room full"})
        # an admin identity always starts with adm_ (the app shows a crown); nobody else can get one
        identity = ("adm_" if admin else "") + uuid.uuid4().hex
        if room.startswith("r_"):
            r = ROOMS.get(room)
            if not r:
                return self.send(404, {"error": "room deleted"})
            if not admin:
                if not dev:
                    return self.send(403, {"error": "banned"})
                if r.get("pass") and not is_owner(r, b):
                    bad = check_pass(room, str(b.get("passcode", "")))
                    if bad:
                        return self.send(*bad)
            r["used"] = time.time()
        else:
            r = chat_store(room, create=True)
            r["used"] = time.time()
        WHO[identity] = {"dev": dev, "name": name, "room": room, "t": time.time()}
        say(r, name, "joined", sys_=True, adm=admin)
        self.send(200, {"token": user_token(room, identity, name),
                        "url": PUBLIC_WS_URL, "identity": identity, "seats": SEATS})

    # ----- chat of video rooms: works without joining the voice room -----
    def h_chat_get(self, q):
        room = (q.get("room") or [""])[0]
        if not ROOM_RE.match(room) or room.startswith("r_"):
            return self.send(400, {"error": "bad room"})
        try:
            after = int((q.get("after") or ["0"])[0])
        except ValueError:
            after = 0
        me = dv_of(clean(self.headers.get("X-Device", ""), 64))
        st = CHATS.get(room)
        if not st:
            return self.send(200, {"chat": [], "seq": 0, "reset": after > 0})
        reset = after > st["seq"]  # the server restarted: start over
        if reset:
            after = 0
        items = []
        for m in st["chat"]:
            if m["id"] > after:
                o = {k: v for k, v in m.items() if k != "dv"}
                o["me"] = bool(me) and m.get("dv") == me
                items.append(o)
        self.send(200, {"chat": items, "seq": st["seq"], "reset": reset})

    def h_chat_post(self):
        b = self.body()
        room = str(b.get("room", ""))
        if not ROOM_RE.match(room) or room.startswith("r_"):
            return self.send(400, {"error": "bad room"})
        dev = clean(b.get("device") or self.headers.get("X-Device", ""), 64)
        if not dev:
            return self.send(400, {"error": "device id required"})
        if dev in BANNED:
            return self.send(403, {"error": "banned"})
        text = clean(b.get("text", ""), 300)
        if not text:
            return self.send(400, {"error": "empty message"})
        admin = self.is_admin()
        name = clean(b.get("name", ""), 24) or ("Admin" if admin else "Guest")
        st = chat_store(room, create=True)
        st["used"] = time.time()
        say(st, name, text, adm=admin, dv=dv_of(dev))
        self.send(200, {"ok": True})

    def h_bye(self):
        auth = self.headers.get("Authorization", "")
        data = jwt_decode(auth[7:]) if auth.startswith("Bearer ") else None
        if not data:
            return self.send(401, {"error": "bad token"})
        st = chat_store(data["video"]["room"], create=True)
        if st:
            say(st, data.get("name") or "Guest", "left", sys_=True, adm=str(data["sub"]).startswith("adm_"))
        self.send(200, {"ok": True})

    def h_seat(self):
        who = self.caller()
        if not who:
            return self.send(401, {"error": "bad token"})
        room, identity = who
        try:
            seat = int(self.body().get("seat", 0))
        except Exception:
            seat = 0
        if not 1 <= seat <= SEATS:
            return self.send(400, {"error": "bad seat"})
        with LOCK:
            ps = participants(room)
            if not any(p.get("identity") == identity for p in ps):
                return self.send(404, {"error": "not in room"})
            for p in ps:
                if seat_of(p) == seat and p.get("identity") != identity:
                    return self.send(409, {"error": "seat taken"})
            set_seat(room, identity, seat)
        self.send(200, {"ok": True, "seat": seat})

    def h_leave(self):
        who = self.caller()
        if not who:
            return self.send(401, {"error": "bad token"})
        room, identity = who
        with LOCK:
            set_seat(room, identity, 0)
        self.send(200, {"ok": True})

    def admin_ban(self, identity, room):
        w = WHO.get(identity)
        if identity.startswith("adm_"):
            return self.send(400, {"error": "cannot ban an admin"})
        if not w or not w.get("dev"):
            return self.send(404, {"error": "unknown user (no device id)"})
        ban_device(w["dev"], w.get("name", ""), room)
        self.send(200, {"ok": True})

    def h_admin(self, action):
        if not self.is_admin():
            return self.send(403, {"error": "forbidden"})
        b = self.body()
        room, identity = str(b.get("room", "")), str(b.get("identity", ""))
        if action == "unban":
            BANNED.pop(clean(b.get("device", ""), 64), None)
            save_state()
            return self.send(200, {"ok": True})
        if not ROOM_RE.match(room):
            return self.send(400, {"error": "bad request"})
        if action == "banroom":
            r = ROOMS.get(room)
            if not r or room == ADMIN_ROOM:
                return self.send(404, {"error": "no such room"})
            if not r.get("dev"):
                return self.send(404, {"error": "creator unknown (old room): just delete it"})
            ban_device(r["dev"], r["name"], room)
            ROOMS.pop(room, None)  # in case ban_device left it
            save_state()
            return self.send(200, {"ok": True})
        if not identity:
            return self.send(400, {"error": "bad request"})
        if action == "kick":
            remove_quiet(room, identity)
        elif action == "ban":
            return self.admin_ban(identity, room)
        else:
            set_seat(room, identity, 0)
        self.send(200, {"ok": True})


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
