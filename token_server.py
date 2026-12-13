#!/usr/bin/env python3
"""
AMBER voice - token + seat server for LiveKit (stdlib only, no pip needed).

Endpoints (all JSON, behind Caddy under /api/):
  POST /api/token        {room, name, device}         -> {token, url, identity}
  POST /api/seat         {seat}   (Bearer <token>)    -> {ok, seat}
  POST /api/leave        (Bearer <token>)             -> {ok}
  POST /api/admin/kick   {room, identity}  (X-Admin-Key)
  POST /api/admin/unseat {room, identity}  (X-Admin-Key)
  GET  /api/admin/list?room=...            (X-Admin-Key)
  GET  /api/health
"""
import base64, hashlib, hmac, json, os, re, sys, threading, time, uuid
import urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

API_KEY = os.environ["LIVEKIT_API_KEY"]
API_SECRET = os.environ["LIVEKIT_API_SECRET"]
LK_INTERNAL = os.environ.get("LIVEKIT_URL_INTERNAL", "http://127.0.0.1:7880").rstrip("/")
PUBLIC_WS_URL = os.environ["PUBLIC_WS_URL"]
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
SEATS = int(os.environ.get("SEATS", "20"))
MAX_LISTENERS = int(os.environ.get("MAX_LISTENERS", "200"))
BIND_HOST, BIND_PORT = os.environ.get("BIND", "127.0.0.1:8787").split(":")
RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "40"))          # per phone
RATE_IP_PER_MIN = int(os.environ.get("RATE_IP_PER_MIN", "1000"))  # per IP: high, VPN users share one
RATE_NOID_PER_MIN = int(os.environ.get("RATE_NOID_PER_MIN", "200"))  # old apps that send no device id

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


# ---------- user rooms ----------
ROOMS, BANNED = {}, set()
IDLE_DELETE = 3600


def clean(v, n):
    return re.sub(r"[\x00-\x1f<>]", "", str(v)).strip()[:n]


def say(r, name, text):
    r["seq"] += 1
    r["chat"] = (r["chat"] + [{"id": r["seq"], "name": name, "text": text}])[-100:]


def sweep():
    while True:
        time.sleep(60)
        for rid, r in list(ROOMS.items()):
            try:
                if participants(rid):
                    r["used"] = time.time()
                elif time.time() - r["used"] >= IDLE_DELETE:
                    ROOMS.pop(rid, None)
            except Exception:
                pass  # LiveKit unreachable: keep the room


def room_api(h, path):
    b = h.body()
    if path == "/api/rooms/create":
        name, dev = clean(b.get("name", ""), 40), clean(b.get("device", ""), 64)
        if not name or not dev or dev in BANNED:
            return h.send(403, {"error": "not allowed"})
        rid, owner = "r_" + uuid.uuid4().hex[:10], uuid.uuid4().hex
        ROOMS[rid] = {"name": name, "owner": owner, "used": time.time(), "chat": [],
                      "seq": 0, "list": [], "now": 0, "who": {}}
        return h.send(200, {"room": rid, "owner": owner})
    who = h.caller()
    rid = who[0] if who else str(b.get("room", ""))
    r = ROOMS.get(rid)
    if not r:
        return h.send(404, {"error": "room deleted"})
    admin = h.is_admin()
    boss = admin or hmac.compare_digest(str(b.get("owner", "")), r["owner"])
    if path == "/api/rooms/delete" and boss:
        for p in participants(rid):
            lk("RemoveParticipant", rid, {"room": rid, "identity": p["identity"]})
        ROOMS.pop(rid, None)
    elif path == "/api/rooms/ban" and admin:
        identity = str(b.get("identity", ""))
        if identity not in r["who"]:
            return h.send(404, {"error": "unknown user"})
        BANNED.add(r["who"][identity])
        lk("RemoveParticipant", rid, {"room": rid, "identity": identity})
    elif path == "/api/rooms/chat" and who:
        me = next((p for p in participants(rid) if p.get("identity") == who[1]), None)
        text = clean(b.get("text", ""), 300)
        if not me or not text:
            return h.send(403, {"error": "cannot chat"})
        say(r, me.get("name", "Guest"), text)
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

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/health":
            return self.send(200, {"ok": True, "seats": SEATS})
        if u.path == "/api/rooms":
            return self.send(200, {"rooms": [{"room": k, "name": r["name"]}
                                             for k, r in list(ROOMS.items())]})
        if u.path == "/api/rooms/state":
            who = self.caller()
            r = ROOMS.get(who[0]) if who else None
            if not r:
                return self.send(404, {"error": "room deleted"})
            return self.send(200, {"name": r["name"], "chat": r["chat"], "list": r["list"],
                                   "now": r["now"], "count": len(participants(who[0]))})
        if u.path == "/api/admin/list" and self.is_admin():
            room = (parse_qs(u.query).get("room") or [""])[0]
            if not ROOM_RE.match(room):
                return self.send(400, {"error": "bad room"})
            try:
                ps = participants(room)
            except Exception as e:
                return self.send(502, {"error": str(e)})
            return self.send(200, {"participants": [
                {"identity": p.get("identity"), "name": p.get("name"), "seat": seat_of(p)} for p in ps]})
        self.send(404, {"error": "not found"})

    def do_POST(self):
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
            if path in ("/api/admin/kick", "/api/admin/unseat"):
                return self.h_admin(path.rsplit("/", 1)[1])
        except urllib.error.URLError as e:
            return self.send(502, {"error": "livekit unreachable: %s" % e})
        except Exception as e:
            return self.send(500, {"error": str(e)})
        self.send(404, {"error": "not found"})

    def h_token(self):
        b = self.body()
        room = str(b.get("room", ""))
        name = re.sub(r"[\x00-\x1f<>]", "", str(b.get("name", "")).strip())[:24] or "Guest"
        if not ROOM_RE.match(room):
            return self.send(400, {"error": "bad room"})
        if len(participants(room)) >= MAX_LISTENERS:
            return self.send(409, {"error": "room full"})
        identity = uuid.uuid4().hex
        if room.startswith("r_"):
            r, dev = ROOMS.get(room), clean(b.get("device", ""), 64)
            if not r:
                return self.send(404, {"error": "room deleted"})
            if not dev or dev in BANNED:
                return self.send(403, {"error": "banned"})
            r["who"][identity], r["used"] = dev, time.time()
            say(r, name, "is coming")
        self.send(200, {"token": user_token(room, identity, name),
                        "url": PUBLIC_WS_URL, "identity": identity, "seats": SEATS})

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

    def h_admin(self, action):
        if not self.is_admin():
            return self.send(403, {"error": "forbidden"})
        b = self.body()
        room, identity = str(b.get("room", "")), str(b.get("identity", ""))
        if not ROOM_RE.match(room) or not identity:
            return self.send(400, {"error": "bad request"})
        if action == "kick":
            lk("RemoveParticipant", room, {"room": room, "identity": identity})
        else:
            set_seat(room, identity, 0)
        self.send(200, {"ok": True})


if __name__ == "__main__":
    threading.Thread(target=sweep, daemon=True).start()
    srv = ThreadingHTTPServer((BIND_HOST, int(BIND_PORT)), H)
    print("amber-voice token server on %s:%s" % (BIND_HOST, BIND_PORT), flush=True)
    srv.serve_forever()
