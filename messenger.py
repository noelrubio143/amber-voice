"""AMBER messenger: name sign-up, 1:1 chat and voice calls under /api/m/."""
import hmac, json, os, secrets, threading, time
from urllib.parse import urlparse, parse_qs

FILE = os.environ.get("MSG_FILE", "/var/lib/amber-voice/messenger.json")
HERE = os.path.dirname(os.path.abspath(__file__))
LOCK = threading.Lock()
DB = {"users": {}, "msgs": [], "seq": 0, "groups": {}, "ver": 0}   # users: key -> {name}
SEEN, CALLS, SIGNUPS, ADMIN_FAILS = {}, {}, {}, {}
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
GCALLS = {}   # gid -> last time someone was in the group call
try:
    with open(FILE) as f:
        DB.update(json.load(f))
except (OSError, ValueError):
    pass

def save():
    try:
        with open(FILE + ".tmp", "w") as f:
            json.dump(DB, f)
        os.replace(FILE + ".tmp", FILE)
    except OSError as e:
        print("messenger save failed:", e)

def call_of(name):
    for cid, c in list(CALLS.items()):
        if (c["status"] == "ringing" and time.time() - c["t"] > 40) or time.time() - max(SEEN.get(c["from"], 0), SEEN.get(c["to"], 0)) > 30:
            CALLS.pop(cid)
        elif name in (c["from"], c["to"]):
            return dict(c, id=cid)

def handle(h, method, call_token, ws_url):
    u = urlparse(h.path)
    path = u.path[len("/api/m/"):]
    if method == "GET" and path == "app":
        with open(os.path.join(HERE, "chat.html"), "rb") as f:
            data = f.read()
        h.send_response(200)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        return h.wfile.write(data)
    b = h.body() if method == "POST" else {}
    with LOCK:
        if path == "join":
            name = " ".join(str(b.get("name", "")).split())[:24]
            hits = [t for t in SIGNUPS.get(h.ip(), []) if time.time() - t < 3600]
            if len(hits) >= 20:
                return h.send(429, {"error": "Subukan ulit mamaya"})
            if len(name) < 2 or name.startswith("#") or name.lower() in (x["name"].lower() for x in DB["users"].values()):
                return h.send(409, {"error": "May gumagamit na o masyadong maikli ang pangalan"})
            SIGNUPS[h.ip()] = hits + [time.time()]
            key = secrets.token_hex(24)
            DB["users"][key] = {"name": name}
            save()
            return h.send(200, {"key": key, "name": name})
        if path in ("admin/check", "admin/delete"):
            hits = [t for t in ADMIN_FAILS.get(h.ip(), []) if time.time() - t < 3600]
            if len(hits) >= 10:
                return h.send(429, {"error": "Subukan ulit mamaya"})
            given = h.headers.get("X-Admin-Key", "")
            if not ADMIN_KEY or not hmac.compare_digest(given.encode(), ADMIN_KEY.encode()):
                ADMIN_FAILS[h.ip()] = hits + [time.time()]
                return h.send(403, {"error": "Mali ang admin secret"})
            if path == "admin/check":
                return h.send(200, {"ok": True})
            want = " ".join(str(b.get("name", "")).split()).lower()
            ukey = next((k for k, v in DB["users"].items() if v["name"].lower() == want), None)
            if ukey is None:
                return h.send(404, {"error": "Walang ganyang user"})
            gone = DB["users"].pop(ukey)["name"]
            for gid in list(DB["groups"]):
                mem = [n for n in DB["groups"][gid]["members"] if n != gone]
                if mem:
                    DB["groups"][gid]["members"] = mem
                else:
                    DB["groups"].pop(gid)
            DB["msgs"] = [x for x in DB["msgs"] if gone not in (x["from"], x["to"])]
            for cid, c in list(CALLS.items()):
                if gone in (c["from"], c["to"]):
                    CALLS.pop(cid)
            SEEN.pop(gone, None)
            DB["ver"] += 1
            save()
            return h.send(200, {"ok": True})
        user = DB["users"].get(h.headers.get("X-Key", ""))
        if not user:
            return h.send(401, {"error": "Mag-sign up ulit"})
        me = user["name"]
        SEEN[me] = time.time()
        names = [x["name"] for x in DB["users"].values()]
        to = str(b.get("to", ""))
        gs = {g: v for g, v in DB["groups"].items() if me in v["members"]}
        if path == "rename":
            new = " ".join(str(b.get("name", "")).split())[:24]
            if len(new) < 2 or new.startswith("#") or new.lower() in (n.lower() for n in names if n != me):
                return h.send(409, {"error": "Hindi puwede o may gumagamit na"})
            if call_of(me):
                return h.send(409, {"error": "Tapusin muna ang tawag"})
            user["name"] = new
            for m in DB["msgs"]:
                for k in ("from", "to"):
                    if m[k] == me:
                        m[k] = new
            for g in gs.values():
                g["members"] = [new if n == me else n for n in g["members"]]
            SEEN[new] = SEEN.pop(me)
            DB["ver"] += 1
            save()
            return h.send(200, {"ok": True})
        if path == "group":
            title = str(b.get("name", "")).strip()[:30]
            if not title:
                return h.send(400, {"error": "Lagyan ng pangalan ang GC"})
            DB["groups"][secrets.token_hex(6)] = {"name": title, "members": [me]}
            save()
            return h.send(200, {"ok": True})
        if path in ("add", "leave", "gtoken"):
            g = to[1:]
            if g not in gs:
                return h.send(403, {"error": "Hindi ka member"})
            if path == "gtoken":
                GCALLS[g] = time.time()
                return h.send(200, {"url": ws_url, "token": call_token("gc_" + g, secrets.token_hex(8), me)})
            members = gs[g]["members"]
            if path == "leave":
                members.remove(me)
                if not members:
                    DB["groups"].pop(g)
            else:
                who = str(b.get("who", "")).strip().lower()
                found = [n for n in names if n.lower() == who and n not in members]
                if not found:
                    return h.send(404, {"error": "Walang ganyang user o member na"})
                members.append(found[0])
            DB["ver"] += 1
            save()
            return h.send(200, {"ok": True})
        if path == "sync":
            q = parse_qs(u.query)
            after = int((q.get("after") or ["0"])[0])
            inside = (q.get("gc") or [""])[0][1:]
            if inside in gs:
                GCALLS[inside] = time.time()
            return h.send(200, {
                "me": me, "ver": DB["ver"],
                "groups": [{"id": "#" + g, "name": v["name"], "count": len(v["members"]),
                            "call": time.time() - GCALLS.get(g, 0) < 10} for g, v in gs.items()],
                "users": [{"name": n, "online": time.time() - SEEN.get(n, 0) < 10} for n in names if n != me],
                "msgs": [m for m in DB["msgs"] if m["id"] > after and (me in (m["from"], m["to"]) or m["to"][1:] in gs and m["to"][0] == "#")],
                "call": call_of(me)})
        if path == "send":
            text = str(b.get("text", "")).strip()[:500]
            if not text or not (to in names or to[:1] == "#" and to[1:] in gs):
                return h.send(400, {"error": "Walang laman"})
            DB["seq"] += 1
            DB["msgs"] = (DB["msgs"] + [{"id": DB["seq"], "from": me, "to": to, "text": text}])[-5000:]
            save()
            return h.send(200, {"ok": True})
        c = call_of(me)
        if path == "call":
            if to not in names or to == me or c or call_of(to):
                return h.send(409, {"error": "Busy o hindi makita"})
            CALLS[secrets.token_hex(8)] = {"from": me, "to": to, "status": "ringing", "t": time.time()}
            return h.send(200, {"ok": True})
        if path == "answer" and c and c["to"] == me:
            CALLS[c["id"]]["status"] = "active"
            return h.send(200, {"ok": True})
        if path == "end":
            if c:
                CALLS.pop(c["id"], None)
            return h.send(200, {"ok": True})
        if path == "token" and c and c["status"] == "active":
            return h.send(200, {"url": ws_url, "token": call_token("dm_" + c["id"], secrets.token_hex(8), me)})
    h.send(404, {"error": "not found"})
