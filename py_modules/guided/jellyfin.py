"""Jellyfin music (1.6.17): sign-in, library (playlists + albums), tracks, search, server discovery, and a small local
proxy for audio and covers. Steam's UI is https; an http Jellyfin server would be blocked as mixed content there, while
http://127.0.0.1 is allowed - so streams and images go through 127.0.0.1:<port>/<key>/... (Range requests passed on for
seeking). Playback itself happens in the frontend (an <audio> element with Guided's own queue). The password is never
stored: only the access token Jellyfin hands out. stdlib only; calls are blocking (asyncio.to_thread)."""
import json
import os
import re
import secrets
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_cfg_path = None
_cfg = {}
_proxy = None
_key = secrets.token_hex(8)
VERSION = "1.0"


def setup(settings_dir: str, version: str) -> None:
    global _cfg_path, _cfg, VERSION
    VERSION = version or VERSION
    _cfg_path = os.path.join(settings_dir, "jellyfin.json")
    try:
        with open(_cfg_path, encoding="utf-8") as f:
            _cfg = json.load(f) or {}
    except (OSError, ValueError):
        _cfg = {}
    if not _cfg.get("device"):
        _cfg["device"] = secrets.token_hex(8)


def _save() -> None:
    if not _cfg_path:
        return
    tmp = _cfg_path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds the access token
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(_cfg, f)
    os.replace(tmp, _cfg_path)


def _auth_header(token: str = "") -> str:
    h = f'MediaBrowser Client="Guided", Device="Steam", DeviceId="{_cfg.get("device", "guided")}", Version="{VERSION}"'
    return h + (f', Token="{token}"' if token else "")


def _req(path: str, method: str = "GET", body=None, base: str = "", token: str | None = None, timeout: float = 10.0):
    base = base or _cfg.get("url", "")
    if not base:
        raise RuntimeError("not-configured")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method, headers={
        "Authorization": _auth_header(_cfg.get("token", "") if token is None else token),
        "Content-Type": "application/json", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def _base_url(host: str, port: str) -> str:
    host = str(host or "").strip().rstrip("/")
    if not host:
        raise ValueError("no-host")
    scheme = "http"
    m = re.match(r"^(https?)://(.*)$", host, re.I)
    if m:
        scheme, host = m.group(1).lower(), m.group(2)
    path = ""
    if "/" in host:
        host, path = host.split("/", 1)
        path = "/" + path.strip("/")
    if not re.fullmatch(r"[A-Za-z0-9._-]+|\[[0-9A-Fa-f:]+\]", host.split(":")[0] if not host.startswith("[") else host.split("]")[0] + "]"):
        raise ValueError("bad-host")
    p = str(port or "").strip()
    has_port = "]:" in host if host.startswith("[") else ":" in host
    if p and not has_port:
        if not p.isdigit() or not 0 < int(p) < 65536:
            raise ValueError("bad-port")
        host = f"{host}:{p}"
    return f"{scheme}://{host}{path}"


# --- discovery: Jellyfin answers "who is JellyfinServer?" on UDP 7359 with {Address, Id, Name} -----------------------
def discover(wait: float = 2.0) -> list:
    out, seen = [], set()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.3)
        s.sendto(b"who is JellyfinServer?", ("255.255.255.255", 7359))
        import time
        end = time.time() + wait
        while time.time() < end:
            try:
                data, _ = s.recvfrom(4096)
            except socket.timeout:
                continue
            try:
                info = json.loads(data.decode("utf-8", "replace"))
            except ValueError:
                continue
            addr = str(info.get("Address", ""))
            if addr and addr not in seen:
                seen.add(addr)
                u = urllib.parse.urlparse(addr)
                out.append({"name": str(info.get("Name", ""))[:80], "address": addr, "host": u.hostname or "", "port": str(u.port or (443 if u.scheme == "https" else 80))})
    finally:
        s.close()
    return out


def login(host: str, port: str, user: str, pw: str) -> dict:
    try:
        base = _base_url(host, port)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    try:
        info = _req("/System/Info/Public", base=base, token="", timeout=6)
    except Exception:
        return {"ok": False, "error": "unreachable"}
    try:
        r = _req("/Users/AuthenticateByName", "POST", {"Username": str(user or ""), "Pw": str(pw or "")}, base=base, token="", timeout=10)
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": "auth" if e.code in (401, 403) else f"http-{e.code}"}
    except Exception:
        return {"ok": False, "error": "unreachable"}
    _cfg.update({"url": base, "host": str(host or "").strip(), "port": str(port or "").strip(), "user": str((r.get("User") or {}).get("Name") or user),
                 "userId": r.get("User", {}).get("Id", ""), "token": r.get("AccessToken", ""), "server": str((info or {}).get("ServerName", ""))[:80]})
    _save()
    return {"ok": True, "server": _cfg["server"], "user": _cfg["user"]}


def logout() -> dict:
    token = _cfg.get("token")
    if token:
        try:
            _req("/Sessions/Logout", "POST", timeout=4)
        except Exception:
            pass
    for k in ("token", "userId"):
        _cfg.pop(k, None)
    _save()
    return {"ok": True}


def state() -> dict:
    configured = bool(_cfg.get("token") and _cfg.get("userId") and _cfg.get("url"))
    out = {"configured": configured, "host": _cfg.get("host", ""), "port": _cfg.get("port", ""), "user": _cfg.get("user", ""), "server": _cfg.get("server", "")}
    if configured:
        out["base"] = _proxy_base()
    return out


# --- library ----------------------------------------------------------------------------------------------------------
def _img(item_id: str) -> str:
    return f"{_proxy_base()}i/{item_id}" if item_id else ""


def _items(params: dict) -> list:
    q = urllib.parse.urlencode({"Recursive": "true", "Fields": "PrimaryImageAspectRatio,ChildCount,AlbumArtist", **params})
    r = _req(f"/Users/{_cfg['userId']}/Items?{q}") or {}
    return r.get("Items") or []


def _track(t: dict) -> dict:
    album = t.get("AlbumId") if t.get("AlbumPrimaryImageTag") else ""
    return {"uri": t.get("Id", ""), "uid": "", "name": t.get("Name", ""), "sub": ", ".join(t.get("Artists") or []) or t.get("AlbumArtist", ""),
            "ms": int((t.get("RunTimeTicks") or 0) / 10000), "img": _img(album or (t.get("Id") if (t.get("ImageTags") or {}).get("Primary") else ""))}


def library() -> list:
    out = []
    for p in _items({"IncludeItemTypes": "Playlist", "SortBy": "SortName", "Limit": "300"}):
        if p.get("MediaType") not in (None, "", "Audio"):
            continue
        n = p.get("ChildCount")
        out.append({"uri": p["Id"], "kind": "playlist", "name": p.get("Name", ""), "by": "", "sub": "Playlist" + (f" • {n} Titel" if n else ""),
                    "img": _img(p["Id"] if (p.get("ImageTags") or {}).get("Primary") else "")})
    for a in _items({"IncludeItemTypes": "MusicAlbum", "SortBy": "AlbumArtist,SortName", "Limit": "1000"}):
        out.append({"uri": a["Id"], "kind": "album", "name": a.get("Name", ""), "by": a.get("AlbumArtist", ""), "sub": "",
                    "img": _img(a["Id"] if (a.get("ImageTags") or {}).get("Primary") else "")})
    return out


def tracks(item_id: str) -> list | None:
    if not re.fullmatch(r"[0-9a-fA-F-]{16,40}", item_id or ""):
        return None
    head = _req(f"/Users/{_cfg['userId']}/Items/{item_id}") or {}
    if head.get("Type") == "Playlist":
        r = _req(f"/Playlists/{item_id}/Items?" + urllib.parse.urlencode({"UserId": _cfg["userId"], "Limit": "1000"})) or {}
        items = r.get("Items") or []
    else:
        items = _items({"ParentId": item_id, "IncludeItemTypes": "Audio", "SortBy": "ParentIndexNumber,IndexNumber,SortName", "Limit": "1000"})
    return [_track(t) for t in items if t.get("Type") == "Audio"]


def search(term: str) -> list:
    term = str(term or "").strip()[:100]
    if not term:
        return []
    return [_track(t) for t in _items({"searchTerm": term, "IncludeItemTypes": "Audio", "Limit": "30"})]


# --- local proxy ------------------------------------------------------------------------------------------------------
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # quiet
        pass

    def do_GET(self):
        m = re.fullmatch(r"/([0-9a-f]+)/([ai])/([0-9a-fA-F-]{16,40})", self.path.split("?")[0])
        if not m or m.group(1) != _key or not _cfg.get("token"):
            self.send_error(404)
            return
        kind, item = m.group(2), m.group(3)
        tok = urllib.parse.quote(_cfg["token"])
        if kind == "a":
            url = (f"{_cfg['url'].rstrip('/')}/Audio/{item}/universal?UserId={_cfg['userId']}&DeviceId={_cfg.get('device', '')}&api_key={tok}"
                   "&Container=mp3,flac,aac,m4a,ogg,opus,webm,wav&TranscodingContainer=mp3&TranscodingProtocol=http&AudioCodec=mp3&MaxStreamingBitrate=320000000")
        else:
            url = f"{_cfg['url'].rstrip('/')}/Items/{item}/Images/Primary?maxHeight=300&quality=85&api_key={tok}"
        headers = {"Authorization": _auth_header(_cfg["token"])}
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        try:
            up = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20)
        except urllib.error.HTTPError as e:
            self.send_error(e.code)
            return
        except Exception:
            self.send_error(502)
            return
        try:
            self.send_response(up.status)
            for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Cache-Control"):
                if up.headers.get(h):
                    self.send_header(h, up.headers[h])
            if not up.headers.get("Content-Length"):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            while True:
                chunk = up.read(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass
        finally:
            up.close()


def _proxy_base() -> str:
    global _proxy
    if _proxy is None:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True, name="guided-jellyfin-proxy").start()
        _proxy = srv
    return f"http://127.0.0.1:{_proxy.server_address[1]}/{_key}/"


def shutdown() -> None:
    global _proxy
    if _proxy is not None:
        try:
            _proxy.shutdown()
            _proxy.server_close()
        except Exception:
            pass
        _proxy = None
