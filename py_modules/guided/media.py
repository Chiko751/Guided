"""Media Player tab (1.36): Spotify (the installed desktop app, controlled over MPRIS, playlists read from its own UI
through Chromium's debugger) and YouTube Music (a tiny Steam BrowserView the frontend creates; controlled through Steam's
CEF debugger on port 8080). stdlib only; every call is blocking and meant for asyncio.to_thread."""
import base64
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import time
import urllib.request

STEAM_CDP = 8080
SPOTIFY_CDP = 9229
MPRIS = "org.mpris.MediaPlayer2.spotify"
FLATPAK_ID = "com.spotify.Client"


# --- minimal Chrome DevTools client ---------------------------------------------------------------------------------
class _WS:
    def __init__(self, port: int, path: str, timeout: float = 8.0):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.s.recv(1)
            if not chunk:
                raise ConnectionError("devtools handshake closed")
            head += chunk
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError("devtools handshake failed")
        self.buf = b""

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass

    def send(self, obj) -> None:
        data = json.dumps(obj).encode()
        n = len(data)
        hdr = bytes([0x81])
        if n < 126:
            hdr += bytes([0x80 | n])
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("devtools closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        msg = b""
        while True:
            b0, b1 = self._read(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(n)
            op = b0 & 0x0F
            if op == 8:
                raise ConnectionError("devtools closed")
            if op in (9, 10):
                continue
            msg += payload
            if b0 & 0x80:
                return json.loads(msg)


def _targets(port: int):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=3) as r:
        return json.load(r)


def _page(port: int, match) -> dict | None:
    try:
        return next((t for t in _targets(port) if t.get("type") == "page" and match(t)), None)
    except (OSError, ValueError):
        return None


def cdp_eval(port: int, match, expression: str, timeout: float = 10.0):
    """Evaluate an expression (awaiting promises) in the first page target `match` accepts; None if there is none."""
    target = _page(port, match)
    if not target:
        return None
    ws = _WS(port, "/devtools/page/" + target["webSocketDebuggerUrl"].rsplit("/", 1)[1], timeout)
    try:
        ws.send({"id": 1, "method": "Runtime.evaluate",
                 "params": {"expression": expression, "awaitPromise": True, "returnByValue": True}})
        while True:
            msg = ws.recv()
            if msg.get("id") == 1:
                res = msg.get("result", {})
                if "exceptionDetails" in res:
                    raise RuntimeError(str(res["exceptionDetails"].get("exception", {}).get("description", "error"))[:300])
                return res.get("result", {}).get("value")
    finally:
        ws.close()


# --- Spotify ---------------------------------------------------------------------------------------------------------
def _user_env() -> dict:
    env = dict(os.environ)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    env.setdefault("DISPLAY", ":0")
    return env


def _busctl(*args: str, timeout: float = 4.0) -> str:
    r = subprocess.run(["busctl", "--user", *args], capture_output=True, text=True, timeout=timeout, env=_user_env())
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:200])
    return r.stdout


def _props(*names: str) -> dict:
    """Several MPRIS properties in one busctl call (one JSON value per line, in order)."""
    out = _busctl("--json=short", "get-property", MPRIS, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player", *names)
    values = [json.loads(line).get("data") for line in out.splitlines() if line.strip()]
    return dict(zip(names, values))


def _prop(name: str):
    out = _busctl("--json=short", "get-property", MPRIS, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player", name)
    return json.loads(out).get("data")


_CMD_CACHE: dict = {"at": 0.0, "cmd": None}


def _spotify_cmd() -> list | None:
    """How to start Spotify (Flatpak or a spotify binary). `flatpak info` costs ~25 ms: cached for a minute."""
    import time
    now = time.monotonic()
    if now - _CMD_CACHE["at"] < 60:
        return _CMD_CACHE["cmd"]
    _CMD_CACHE["cmd"] = _spotify_cmd_uncached()
    _CMD_CACHE["at"] = now
    return _CMD_CACHE["cmd"]


def _spotify_cmd_uncached() -> list | None:
    if shutil.which("flatpak"):
        r = subprocess.run(["flatpak", "info", FLATPAK_ID], capture_output=True, timeout=5, env=_user_env())
        if r.returncode == 0:
            return ["flatpak", "run", FLATPAK_ID]
    exe = shutil.which("spotify")
    return [exe] if exe else None


def _spotify_running() -> bool:
    try:
        _busctl("status", MPRIS, timeout=2)
        return True
    except Exception:
        return False


def _spotify_user() -> str | None:
    for base in ("~/.var/app/com.spotify.Client/config/spotify/prefs", "~/.config/spotify/prefs",
                 os.path.expandvars(r"%APPDATA%\Spotify\prefs"),
                 os.path.expandvars(r"%LOCALAPPDATA%\Packages\SpotifyAB.SpotifyMusic_zpdnekdrzrea0\LocalState\Spotify\prefs")):
        try:
            with open(os.path.expanduser(base), encoding="utf-8") as f:
                m = re.search(r'autologin\.canonical_username="([^"]+)"', f.read())
                if m:
                    return m.group(1)
        except OSError:
            continue
    return None


def spotify_state() -> dict:
    """installed / running / debuggable (playlists readable) plus the current track."""
    if _WIN:
        return _win_state()
    cmd = _spotify_cmd()
    state = {"installed": bool(cmd), "running": _spotify_running(), "library": False}
    if not state["running"]:
        return state
    state["library"] = _page(SPOTIFY_CDP, lambda t: "xpui" in t.get("url", "")) is not None
    if not state["library"]:
        # setup (1.6.19): debug port answers at all (started by Guided) / the app shows its sign-in page
        try:
            pages = [t for t in _targets(SPOTIFY_CDP) if t.get("type") == "page"]
        except (OSError, ValueError):
            pages = None
        state["debug"] = pages is not None
        state["login"] = any("login" in str(t.get("url", "")).lower() for t in pages or [])
    try:
        p = _props("PlaybackStatus", "Metadata", "Position", "Volume", "Shuffle", "LoopStatus")
        md = p.get("Metadata") or {}
        get = lambda k: (md.get(k) or {}).get("data")
        artists = get("xesam:artist") or []
        state.update({
            "status": p.get("PlaybackStatus"),
            "title": get("xesam:title") or "",
            "artist": ", ".join(artists) if isinstance(artists, list) else str(artists),
            "album": get("xesam:album") or "",
            "art": get("mpris:artUrl") or "",
            "length": int(get("mpris:length") or 0) // 1000,
            "position": int(p.get("Position") or 0) // 1000,
            "volume": round(float(p.get("Volume") or 0) * 100),
            "shuffle": bool(p.get("Shuffle")),
            "repeat": {"Playlist": "all", "Track": "one"}.get(str(p.get("LoopStatus") or ""), "none"),
        })
    except Exception:
        pass
    return state


def spotify_start(restart: bool = False) -> dict:
    """Start Spotify in the background (gamescope keeps Steam focused, so its window stays hidden). With `restart` a
    running Spotify without the debug port is restarted so its playlists become readable."""
    if _WIN:
        return _win_start(restart)
    cmd = _spotify_cmd()
    if not cmd:
        return {"ok": False, "error": "not-installed"}
    if _spotify_running():
        if not restart:
            return {"ok": True}
        subprocess.run(["pkill", "-x", "spotify"], timeout=5)
        for _ in range(20):
            if not _spotify_running():
                break
            subprocess.run(["sleep", "0.3"])
    subprocess.Popen(cmd + [f"--remote-debugging-port={SPOTIFY_CDP}"], env=_user_env(), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return {"ok": True, "started": True}


_PLAYER = (MPRIS, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player")


def _sp_follow_default_sink() -> None:
    """1.6.16: Spotify's audio stream stays on the output that was the default when it started (seen: HDMI while the
    default had become Sunshine's sink - no sound). Steam (YouTube Music) follows the default; Spotify is moved there too."""
    if _WIN or not shutil.which("pactl"):
        return
    try:
        env = _user_env()
        run = lambda *a: subprocess.run(["pactl", *a], capture_output=True, text=True, timeout=3, env=env).stdout
        default = run("get-default-sink").strip()
        if not default:
            return
        sinks = {ln.split("\t")[0]: ln.split("\t")[1] for ln in run("list", "short", "sinks").splitlines() if ln.count("\t") >= 1}
        cur, sid = None, None
        for ln in run("list", "sink-inputs").splitlines():
            ln = ln.strip()
            if ln.startswith("Sink Input #"):
                cur, sink = ln[12:], None
            elif ln.startswith("Sink:"):
                sink = ln[5:].strip()
            elif ln == 'application.name = "Spotify"' and cur:
                if sinks.get(sink) != default:
                    run("move-sink-input", cur, default)
                cur = None
    except Exception:
        pass


def spotify_control(action: str, uri: str = "") -> dict:
    if _WIN and action not in ("track", "open"):
        return _win_control(action, uri)
    if action in ("stop", "shuffle", "volume", "repeat") and not _spotify_running():
        return {"ok": False, "error": "not-running"}
    if action == "stop":  # Spotify's own Stop does nothing visible: pause and rewind
        _busctl("call", *_PLAYER, "Pause")
        _busctl("call", *_PLAYER, "Seek", "x", "--", "-100000000000")
        return {"ok": True}
    if action == "repeat":  # off -> whole list -> this track -> off, like Spotify's own button
        nxt = {"None": "Playlist", "Playlist": "Track"}.get(str(_prop("LoopStatus") or "None"), "None")
        _busctl("set-property", *_PLAYER, "LoopStatus", "s", nxt)
        return {"ok": True, "repeat": {"Playlist": "all", "Track": "one"}.get(nxt, "none")}
    if action == "shuffle":
        on = not bool(_prop("Shuffle"))
        _busctl("set-property", *_PLAYER, "Shuffle", "b", "true" if on else "false")
        return {"ok": True, "shuffle": on}
    if action == "volume":
        try:
            vol = max(0, min(100, int(float(uri))))
        except ValueError:
            return {"ok": False, "error": "bad-volume"}
        _busctl("set-property", *_PLAYER, "Volume", "d", str(vol / 100))
        return {"ok": True, "volume": vol}
    method = {"toggle": "PlayPause", "play": "Play", "pause": "Pause", "next": "Next", "prev": "Previous"}.get(action)
    if action in ("toggle", "play", "track", "open"):
        _sp_follow_default_sink()
    if action == "track":
        ctx, track, uid = (uri.split("\n") + ["", "", ""])[:3]
        if ctx == "liked":
            ctx = _liked_uri()
        if not re.fullmatch(r"spotify:[A-Za-z0-9:._-]+", ctx) or not re.fullmatch(r"spotify:(track|episode):[A-Za-z0-9]+", track) or not re.fullmatch(r"[A-Za-z0-9]*", uid):
            return {"ok": False, "error": "bad-uri"}
        return {"ok": bool(_sp_eval(_SP_PLAY_TRACK_JS + f"({json.dumps(ctx)}, {json.dumps(track)}, {json.dumps(uid)})"))}
    if action == "open":
        if uri == "liked":
            uri = _liked_uri()
        if not re.fullmatch(r"spotify:[A-Za-z0-9:._-]+", uri or ""):
            return {"ok": False, "error": "bad-uri"}
        if _WIN:
            return {"ok": _sp_eval(_SP_CONTROL_JS + f"('open', {json.dumps(uri)})") == "ok"}
        _busctl("call", MPRIS, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player", "OpenUri", "s", uri)
        return {"ok": True}
    if not method:
        return {"ok": False, "error": "bad-action"}
    if action == "pause" and not _spotify_running():
        return {"ok": True}
    _busctl("call", MPRIS, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player", method)
    return {"ok": True}


_SPOTIFY_LIBRARY_JS = r"""JSON.stringify([...document.querySelectorAll('[role=row]')].map(r => {
  const l = r.querySelector('[aria-labelledby^="listrow-title-"]');
  if (!l) return null;
  const img = r.querySelector('img')?.src || '';
  const uri = l.getAttribute('aria-labelledby').replace('listrow-title-', '').split(' ')[0];
  return { uri: /liked-songs/.test(img) ? 'liked' : uri, name: r.querySelector('[data-encore-id=listRowTitle]')?.textContent?.trim() || '',
           sub: r.querySelector('[data-encore-id=listRowSubtitle]')?.textContent?.trim() || '', img };
}).filter(x => x && x.name))"""


# Spotify's own platform API (the object its React tree hands around, the same one Spicetify uses): library, playlist
# and album tracks, and playing one track inside its playlist/album. Found by walking the React fibers once.
_SP_PLATFORM_JS = r"""const gxSp = (() => {
  let p = window.__gxPlat;
  if (!p?.getRegistry) {
    p = null;
    const el = [...document.querySelectorAll('body *')].find(e => Object.keys(e).some(k => k.startsWith('__reactFiber$')));
    let f = el && el[Object.keys(el).find(k => k.startsWith('__reactFiber$'))];
    while (f?.return) f = f.return;
    const stack = f ? [f] : [];
    while (stack.length && !p) { const x = stack.pop(); const v = x.memoizedProps?.value;
      if (v && typeof v === 'object' && typeof v.getCollectionPlatformAPI === 'function' && typeof v.getRegistry === 'function') p = v;
      if (x.child) stack.push(x.child); if (x.sibling) stack.push(x.sibling); }
    window.__gxPlat = p;
  }
  if (!p) return null;
  const reg = p.getRegistry(), api = (n) => reg.resolve([...reg._map.keys()].find(k => k.description === n));
  return { p, api };
})();
const gxImg = (u) => { const m = /^spotify:(?:image|mosaic):([0-9a-f]{20,})/.exec(u || ''); return m ? 'https://i.scdn.co/image/' + m[1] : (u || ''); };
"""

_SP_LIBRARY_API_JS = _SP_PLATFORM_JS + r"""(async () => {
  if (!gxSp) return null;
  const lib = gxSp.api('LibraryAPI');
  const out = [{ uri: 'liked', kind: 'liked', name: 'Lieblingssongs', sub: 'Playlist', img: 'https://misc.scdn.co/liked-songs/liked-songs-300.png' }];
  const add = async (folderUri) => {
    const r = await lib.getContents({ limit: 400, offset: 0, ...(folderUri ? { folderUri } : {}) });
    for (const i of r.items || []) {
      if (i.type === 'folder') { await add(i.uri); continue; }
      const kind = i.type === 'your-episodes' ? 'playlist' : i.type;
      const by = i.type === 'album' ? (i.artists || []).map(a => a.name).join(', ') : i.type === 'show' ? (i.publisher || '') : (i.owner?.name || i.madeForName || '');
      const label = { playlist: 'Playlist', album: 'Album', artist: 'Künstler', show: 'Podcast' }[kind] || '';
      out.push({ uri: i.uri, kind, name: i.name || '', by, sub: [label, by].filter(Boolean).join(' • '), img: gxImg(i.images?.[0]?.url) });
    }
  };
  await add(null);
  return JSON.stringify(out);
})()"""

_SP_TRACKS_JS = _SP_PLATFORM_JS + r"""(async (uri) => {
  if (!gxSp) return null;
  const row = (t, uid) => ({ uri: t.uri, uid: uid || t.uid || '', name: t.name || '', sub: (t.artists || []).map(a => a.name || a.profile?.name).filter(Boolean).join(', '),
    ms: t.duration?.milliseconds ?? t.duration?.totalMilliseconds ?? 0, img: gxImg(t.album?.images?.[0]?.url) });
  // 1.5.24: page through (was one call of 400), up to 1000 tracks
  const pages = async (get) => {
    const all = [];
    for (let off = 0; off < 1000; off += 200) {
      const r = await get(off);
      const items = r?.items || [];
      all.push(...items);
      if (items.length < 200 || (r.totalLength && all.length >= r.totalLength)) break;
    }
    return all;
  };
  if (uri === 'liked') {
    const items = await pages(off => gxSp.api('LibraryAPI').getTracks({ limit: 200, offset: off }));
    return JSON.stringify(items.map(t => row(t)));
  }
  if (uri.startsWith('spotify:playlist:')) {
    const items = await pages(off => gxSp.api('PlaylistAPI').getContents(uri, { limit: 200, offset: off }));
    return JSON.stringify(items.filter(t => t.type === 'track' || t.type === 'episode').map(t => row(t)));
  }
  if (uri.startsWith('spotify:album:')) {
    let hash = window.__gxAlbumHash;
    if (!hash) for (const id in window.__webpack_modules__ || {}) { const m = String(window.__webpack_modules__[id]).match(/"queryAlbumTracks","query","([0-9a-f]{64})"/); if (m) { hash = window.__gxAlbumHash = m[1]; break; } }
    if (!hash) return null;
    const r = await gxSp.p.getGraphQLLoader()({ name: 'queryAlbumTracks', operation: 'query', sha256Hash: hash, value: null }, { uri, offset: 0, limit: 300, locale: '' });
    return JSON.stringify((r?.data?.albumUnion?.tracksV2?.items || []).map(x => ({ ...row({ ...x.track, artists: x.track.artists?.items }), uid: x.uid || '' })));
  }
  return null;
})"""

# 1.5.29: song search. Spotify has no search API in its platform: its own GraphQL operation "searchTracks" (persisted
# hash from its webpack modules; the search page's code loads on first use, so it is opened once in the hidden app and the
# previous page restored)
_SP_SEARCH_JS = _SP_PLATFORM_JS + r"""(async (term) => {
  if (!gxSp) return null;
  const find = () => { for (const id in window.__webpack_modules__ || {}) { const m = String(window.__webpack_modules__[id]).match(/"searchTracks","query","([0-9a-f]{64})"/); if (m) return m[1]; } return null; };
  let hash = window.__gxSearchHash || find();
  if (!hash) {
    const h = gxSp.p.getHistory(), back = h.location.pathname;
    h.push('/search');
    for (let i = 0; i < 30 && !hash; i++) { await new Promise(r => setTimeout(r, 150)); hash = find(); }
    h.push(back || '/');
  }
  if (!hash) return null;
  window.__gxSearchHash = hash;
  const r = await gxSp.p.getGraphQLLoader()({ name: 'searchTracks', operation: 'query', sha256Hash: hash, value: null },
    { searchTerm: term, offset: 0, limit: 30, numberOfTopResults: 5, includeAudiobooks: false, includePreReleases: false, includeAuthors: false });
  return JSON.stringify((r?.data?.searchV2?.tracksV2?.items || []).map(x => x.item?.data).filter(d => d?.uri).map(d => ({ uri: d.uri, uid: '', name: d.name || '',
    sub: (d.artists?.items || []).map(a => a.profile?.name).filter(Boolean).join(', '), ms: d.duration?.totalMilliseconds || 0,
    img: ((d.albumOfTrack?.coverArt?.sources || [])[0] || {}).url || '' })));
})"""


def spotify_search(term: str) -> list | None:
    term = str(term or "").strip()[:100]
    if not term:
        return []
    raw = _sp_eval(_SP_SEARCH_JS + f"({json.dumps(term)})", 25)
    return None if raw is None else json.loads(raw)


_SP_PLAY_TRACK_JS = _SP_PLATFORM_JS + r"""(async (ctx, uri, uid) => {
  if (!gxSp) return false;
  await gxSp.api('PlayerAPI').play({ uri: ctx }, {}, { skipTo: uid ? { uri, uid } : { uri } });
  return true;
})"""


# 1.6.15: queue. Spotify's PlayerAPI: getQueue() -> current, queued (added by the user), nextUp (rest of the playlist /
# autoplay); addToQueue, removeFromQueue, reorderQueue and skipTo take {uri, uid} (live-tested, also for nextUp items)
_SP_QUEUE_JS = _SP_PLATFORM_JS + r"""(async () => {
  if (!gxSp) return null;
  const q = await gxSp.api('PlayerAPI').getQueue();
  const row = (t, queued) => ({ uri: t.uri, uid: t.uid || '', name: t.name || '', sub: (t.artists || []).map(a => a.name).filter(Boolean).join(', '),
    ms: t.duration?.milliseconds || 0, img: gxImg(((t.album?.images || []).find(i => i.label === 'small') || (t.album?.images || [])[0] || {}).url), queued });
  return JSON.stringify({ current: q.current ? row(q.current, false) : null,
    items: [...(q.queued || []).map(t => row(t, true)), ...(q.nextUp || []).map(t => row(t, false))].filter(t => t.uri && !t.uri.startsWith('spotify:delimiter')).slice(0, 80) });
})()"""

_SP_QUEUE_OP_JS = _SP_PLATFORM_JS + r"""(async (op, a, b) => {
  if (!gxSp) return false;
  const P = gxSp.api('PlayerAPI');
  if (op === 'add' || op === 'next') {
    await P.addToQueue([{ uri: a.uri }]);
    if (op === 'next') {
      // to the front of the user's own queue (Spotify plays that right after the current track)
      for (let i = 0; i < 10; i++) {
        const q = await P.getQueue(), list = q.queued || [], mine = list[list.length - 1];
        if (mine && mine.uri === a.uri) { if (list.length > 1) await P.reorderQueue([{ uri: mine.uri, uid: mine.uid }], { before: { uri: list[0].uri, uid: list[0].uid } }); break; }
        await new Promise(r => setTimeout(r, 150));
      }
    }
    return true;
  }
  if (op === 'clear') { await P.clearQueue(); return true; }
  if (op === 'remove') { await P.removeFromQueue([{ uri: a.uri, uid: a.uid }]); return true; }
  if (op === 'move') { await P.reorderQueue([{ uri: a.uri, uid: a.uid }], b.before ? { before: b.before } : { after: b.after }); return true; }
  if (op === 'play') { await P.skipTo({ uri: a.uri, uid: a.uid }); return true; }
  return false;
})"""


def spotify_queue() -> dict | None:
    raw = _sp_eval(_SP_QUEUE_JS, 10)
    return None if raw is None else json.loads(raw)


def _sp_ref(x) -> dict | None:
    if not isinstance(x, dict) or not re.fullmatch(r"spotify:(track|episode):[A-Za-z0-9]+", str(x.get("uri", ""))) or not re.fullmatch(r"[A-Za-z0-9_-]{0,64}", str(x.get("uid", ""))):
        return None
    return {"uri": x["uri"], "uid": x.get("uid", "")}


def spotify_queue_op(op: str, arg: str = "") -> dict:
    try:
        a = json.loads(arg or "{}")
    except ValueError:
        return {"ok": False, "error": "bad-arg"}
    if op == "clear":  # 1.6.23: the songs added to the queue (Spotify keeps what follows from the playlist itself)
        return {"ok": bool(_sp_eval(_SP_QUEUE_OP_JS + '("clear", {}, {})', 15))}
    item, extra = _sp_ref(a.get("item")), {}
    if op not in ("add", "next", "remove", "move", "play") or not item:
        return {"ok": False, "error": "bad-arg"}
    if op == "move":
        side = "before" if a.get("before") else "after"
        ref = _sp_ref(a.get(side))
        if not ref:
            return {"ok": False, "error": "bad-arg"}
        extra = {side: ref}
    return {"ok": bool(_sp_eval(_SP_QUEUE_OP_JS + f"({json.dumps(op)}, {json.dumps(item)}, {json.dumps(extra)})", 15))}


def _sp_eval(expr: str, timeout: float = 20.0):
    # a block so the helper consts do not collide between evaluations; its last expression is the result
    return cdp_eval(SPOTIFY_CDP, lambda t: "xpui" in t.get("url", ""), "{\n" + expr + "\n}", timeout)


def _liked_uri() -> str:
    user = _spotify_user()
    return f"spotify:user:{user}:collection" if user else "spotify:collection:tracks"


def spotify_tracks(uri: str) -> list | None:
    if uri != "liked" and not re.fullmatch(r"spotify:(playlist|album):[A-Za-z0-9]+", uri or ""):
        return None
    raw = _sp_eval(_SP_TRACKS_JS + f"({json.dumps(uri)})")
    return None if raw is None else json.loads(raw)


def spotify_library() -> list | None:
    try:
        raw = _sp_eval(_SP_LIBRARY_API_JS)
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    # fallback: read the rows of its library sidebar
    raw = cdp_eval(SPOTIFY_CDP, lambda t: "xpui" in t.get("url", ""), _SPOTIFY_LIBRARY_JS)
    if raw is None:
        return None
    seen, out = set(), []
    for item in json.loads(raw):
        if item["uri"] in seen:
            continue
        seen.add(item["uri"])
        # "PinnedPlaylist • Name" -> "Playlist • Name"
        item["sub"] = re.sub(r"^Pinned", "", item.get("sub", ""))
        item["kind"] = "liked" if item["uri"] == "liked" else item["uri"].split(":")[1] if item["uri"].count(":") >= 2 else ""
        # Spotify's internal image URIs (spotify:image:<id>, spotify:mosaic:<id>:<id>...) -> its CDN
        m = re.match(r"spotify:(?:image|mosaic):([0-9a-f]{20,})", item.get("img", ""))
        if m:
            item["img"] = "https://i.scdn.co/image/" + m.group(1)
        out.append(item)
    return out


# --- Spotify on Windows (1.3.2) ---------------------------------------------------------------------------------------
# No MPRIS there: Spotify (desktop or Microsoft Store version) is started minimised with its debug port, and everything –
# state, play/pause, skip, shuffle, volume – goes through its own platform API over CDP, like the library already does.
_WIN = os.name == "nt"
_NO_CONSOLE = 0x08000000  # CREATE_NO_WINDOW: no console window flashing up over Big Picture


def _win_run(args: list, timeout: float = 6.0):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, creationflags=_NO_CONSOLE)


def _win_exe() -> str | None:
    for c in (os.path.expandvars(r"%APPDATA%\Spotify\Spotify.exe"),
              os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WindowsApps\Spotify.exe"),  # Microsoft Store alias
              shutil.which("spotify")):
        if c and os.path.exists(c):
            return c
    return None


def _win_running() -> bool:
    try:
        r = _win_run(["tasklist", "/FI", "IMAGENAME eq Spotify.exe", "/NH", "/FO", "CSV"])
        return '"spotify.exe"' in r.stdout.lower()
    except Exception:
        return False


_SP_STATE_JS = _SP_PLATFORM_JS + r"""(async () => {
  if (!gxSp) return null;
  const st = await gxSp.api('PlayerAPI').getState();
  const it = st && st.item;
  let vol = null;
  try { vol = await gxSp.api('PlaybackAPI').getVolume(); } catch (e) {}
  const pos = !st ? 0 : st.isPaused ? st.positionAsOfTimestamp : st.positionAsOfTimestamp + (Date.now() - st.timestamp) * (st.speed || 1);
  const img = (it && ((it.images || [])[0] || ((it.album || {}).images || [])[0])) || {};
  return JSON.stringify({ status: !it ? 'Stopped' : st.isPaused ? 'Paused' : 'Playing', title: (it && it.name) || '',
    artist: ((it && it.artists) || []).map(a => a.name).join(', '), album: (it && it.album && it.album.name) || '',
    art: gxImg(img.url || ''), length: Math.round((st && st.duration) || (it && it.duration && it.duration.milliseconds) || 0),
    position: Math.max(0, Math.round(pos || 0)), volume: vol == null ? null : Math.round(vol * 100), shuffle: !!(st && st.shuffle),
    repeat: ['none', 'all', 'one'][(st && st.repeat) || 0] || 'none' });
})()"""

_SP_CONTROL_JS = _SP_PLATFORM_JS + r"""(async (a, v) => {
  if (!gxSp) return 'no-platform';
  const pl = gxSp.api('PlayerAPI'), pb = gxSp.api('PlaybackAPI');
  const st = await pl.getState();
  if (a === 'toggle') await (st && st.isPaused ? pl.resume() : pl.pause());
  else if (a === 'play') await pl.resume();
  else if (a === 'pause') await pl.pause();
  else if (a === 'next') await pl.skipToNext();
  else if (a === 'prev') await pl.skipToPrevious();
  else if (a === 'stop') { await pl.pause(); await pl.seekTo(0); }
  else if (a === 'shuffle') {
    // Spotify reports the new shuffle state with a delay: remember what we set for a few seconds (quick double presses)
    const mem = window.__gxShuf, cur = mem && Date.now() - mem.at < 4000 ? mem.v : !!(st && st.shuffle);
    await pl.setShuffle(!cur);
    window.__gxShuf = { v: !cur, at: Date.now() };
    return String(!cur);
  }
  else if (a === 'repeat') { const n = (((st && st.repeat) || 0) + 1) % 3; await pl.setRepeat(n); return ['none', 'all', 'one'][n]; }
  else if (a === 'volume') await pb.setVolume(Math.max(0, Math.min(1, v / 100)));
  else if (a === 'open') await pl.play({ uri: v }, {}, {});
  else return 'bad-action';
  return 'ok';
})"""


def _win_state() -> dict:
    state = {"installed": bool(_win_exe()), "running": _win_running(), "library": False}
    if not state["running"]:
        return state
    try:
        raw = _sp_eval(_SP_STATE_JS, timeout=4)
    except Exception:
        raw = None
    if raw:  # the debug port answers: library and controls work
        state["library"] = True
        state.update({k: v for k, v in json.loads(raw).items() if v is not None})
    return state


def _win_start(restart: bool) -> dict:
    exe = _win_exe()
    if not exe:
        return {"ok": False, "error": "not-installed"}
    if _win_running():
        if not restart:
            return {"ok": True}
        _win_run(["taskkill", "/IM", "Spotify.exe", "/F"])
        for _ in range(20):
            if not _win_running():
                break
            time.sleep(0.3)
    subprocess.Popen([exe, f"--remote-debugging-port={SPOTIFY_CDP}", "--minimized"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x00000008 | _NO_CONSOLE)
    return {"ok": True, "started": True}


def _win_control(action: str, uri: str = "") -> dict:
    if not _win_running():
        return {"ok": action == "pause", "error": "not-running"}
    if action == "volume":
        try:
            vol = max(0, min(100, int(float(uri))))
        except ValueError:
            return {"ok": False, "error": "bad-volume"}
        r = _sp_eval(_SP_CONTROL_JS + f"('volume', {vol})")
        return {"ok": r == "ok", "volume": vol}
    if action not in ("toggle", "play", "pause", "next", "prev", "stop", "shuffle", "repeat"):
        return {"ok": False, "error": "bad-action"}
    r = _sp_eval(_SP_CONTROL_JS + f"({json.dumps(action)}, 0)")
    if action == "repeat":
        return {"ok": r in ("none", "all", "one"), "repeat": r}
    if action == "shuffle":
        return {"ok": r in ("true", "false"), "shuffle": r == "true"}
    return {"ok": r == "ok", **({} if r == "ok" else {"error": str(r)})}


# --- YouTube Music (page lives in the frontend's BrowserView) -------------------------------------------------------
def _is_ytm(t) -> bool:
    return t.get("url", "").startswith("https://music.youtube.com/")


_yt_id = None
_yt_dead: set = set()  # views whose page stopped answering (skipped; the frontend replaces its view)
_yt_slow: dict = {}


def _yt_timeout(page_id: str) -> None:
    _yt_slow[page_id] = _yt_slow.get(page_id, 0) + 1
    if _yt_slow[page_id] >= 2:
        _yt_dead.add(page_id)


def _yt_pages() -> list:
    try:
        return [t for t in _targets(STEAM_CDP) if t.get("type") == "page" and _is_ytm(t)]
    except (OSError, ValueError):
        return []


def _yt_ours():
    """Match for the guide's own YouTube Music view: the tiny one (Steam's web browser may have YouTube Music open too)."""
    global _yt_id
    pages = _yt_pages()
    if _yt_id and any(t["id"] == _yt_id for t in pages):
        return lambda t: t.get("id") == _yt_id
    _yt_id = None
    for t in pages:
        if t["id"] in _yt_dead:
            continue
        try:
            if (cdp_eval(STEAM_CDP, lambda x, i=t["id"]: x.get("id") == i, "innerWidth", 4) or 9999) < 50:
                _yt_id = t["id"]
                _yt_slow.pop(_yt_id, None)
                return lambda x: x.get("id") == _yt_id
        except (TimeoutError, socket.timeout):
            _yt_timeout(t["id"])
        except Exception:
            continue
    return lambda t: False


_YT_STATE_JS = r"""(() => {
  const v = document.querySelector('video'), m = navigator.mediaSession?.metadata;
  const art = m?.artwork?.length ? m.artwork[m.artwork.length - 1].src : '';
  return JSON.stringify({ logged: !!window.ytcfg?.get?.('LOGGED_IN'), ready: !!window.ytcfg?.get?.('INNERTUBE_CONTEXT') && document.readyState === 'complete', url: location.pathname + location.search,
    status: !v || !m ? 'Stopped' : v.paused ? 'Paused' : 'Playing', title: m?.title || '', artist: m?.artist || '',
    album: m?.album || '', art, volume: document.querySelector('#movie_player')?.isMuted?.() ? 0 : (document.querySelector('#movie_player')?.getVolume?.() ?? 100), position: v ? Math.round(v.currentTime * 1000) : 0,
    length: v && isFinite(v.duration) ? Math.round(v.duration * 1000) : 0,
    repeat: ({ ALL: 'all', ONE: 'one' })[(document.querySelector('ytmusic-player-bar.ytmusic-app') || document.querySelector('ytmusic-player-bar'))?.getAttribute('repeat-mode')] || 'none' });
})()"""

_YT_LIBRARY_JS = r"""(async () => {
  const sap = (document.cookie.match(/(?:^|; )(?:__Secure-3PAPISID|SAPISID)=([^;]+)/) || [])[1];
  const h = { 'Content-Type': 'application/json', 'X-Goog-AuthUser': '0', 'X-Origin': location.origin };
  if (sap) {
    const ts = Math.floor(Date.now() / 1000);
    const d = await crypto.subtle.digest('SHA-1', new TextEncoder().encode(ts + ' ' + sap + ' ' + location.origin));
    h.Authorization = 'SAPISIDHASH ' + ts + '_' + [...new Uint8Array(d)].map(b => b.toString(16).padStart(2, '0')).join('');
  }
  const logged = !!window.ytcfg?.get?.('LOGGED_IN');
  const browse = async (id) => (await fetch('/youtubei/v1/browse?prettyPrint=false', { method: 'POST', credentials: 'include',
    headers: h, body: JSON.stringify({ context: ytcfg.get('INNERTUBE_CONTEXT'), browseId: id }) })).json();
  const out = [], seen = new Set();
  const walk = (o) => {
    if (!o || typeof o !== 'object') return;
    const x = o.musicTwoRowItemRenderer;
    if (x) {
      const s = JSON.stringify(x), pl = (s.match(/"playlistId":"([^"]+)"/) || [])[1];
      const thumbs = x.thumbnailRenderer?.musicThumbnailRenderer?.thumbnail?.thumbnails || [];
      if (pl && !seen.has(pl)) { seen.add(pl); out.push({ uri: pl, kind: pl.startsWith('RDAMVM') ? 'radio' : 'ytlist', name: (x.title?.runs || []).map(r => r.text).join(''),
        sub: (x.subtitle?.runs || []).map(r => r.text).join(''), img: thumbs.length ? thumbs[thumbs.length - 1].url : '' }); }
      return;
    }
    for (const k in o) walk(o[k]);
  };
  walk(await browse(logged ? 'FEmusic_liked_playlists' : 'FEmusic_home'));
  return JSON.stringify({ logged, items: out.slice(0, 60) });
})()"""


_YT_TRACKS_JS = r"""(async (list) => {
  const sap = (document.cookie.match(/(?:^|; )(?:__Secure-3PAPISID|SAPISID)=([^;]+)/) || [])[1];
  const h = { 'Content-Type': 'application/json', 'X-Goog-AuthUser': '0', 'X-Origin': location.origin };
  if (sap) {
    const ts = Math.floor(Date.now() / 1000);
    const d = await crypto.subtle.digest('SHA-1', new TextEncoder().encode(ts + ' ' + sap + ' ' + location.origin));
    h.Authorization = 'SAPISIDHASH ' + ts + '_' + [...new Uint8Array(d)].map(b => b.toString(16).padStart(2, '0')).join('');
  }
  const call = (body) => fetch('/youtubei/v1/browse?prettyPrint=false', { method: 'POST', credentials: 'include', headers: h,
    body: JSON.stringify({ context: ytcfg.get('INNERTUBE_CONTEXT'), ...body }) }).then(x => x.json());
  const out = [], seen = new Set();
  // the next page's token: new responses carry a continuationItemRenderer, older ones nextContinuationData
  const nextToken = (o) => {
    let tok = null;
    const find = (x) => {
      if (tok || !x || typeof x !== 'object') return;
      if (x.continuationItemRenderer) { tok = x.continuationItemRenderer.continuationEndpoint?.continuationCommand?.token || null; return; }
      if (x.nextContinuationData?.continuation) { tok = x.nextContinuationData.continuation; return; }
      for (const k in x) find(x[k]);
    };
    find(o);
    return tok;
  };
  const text = (c) => (c?.musicResponsiveListItemFlexColumnRenderer?.text?.runs || []).map(x => x.text).join('');
  const walk = (o) => {
    if (!o || typeof o !== 'object') return;
    const x = o.musicResponsiveListItemRenderer;
    if (x) {
      const vid = x.playlistItemData?.videoId || (JSON.stringify(x.overlay || {}).match(/"videoId":"([^"]+)"/) || [])[1];
      if (vid && !seen.has(vid)) { seen.add(vid);
        const th = x.thumbnail?.musicThumbnailRenderer?.thumbnail?.thumbnails || [];
        const len = (x.fixedColumns || []).map(c => (c.musicResponsiveListItemFixedColumnRenderer?.text?.runs || []).map(r => r.text).join('')).join('');
        const [m, sec] = (len.match(/(\d+):(\d+)$/) || []).slice(1).map(Number);
        out.push({ uri: vid, uid: '', name: text(x.flexColumns?.[0]), sub: text(x.flexColumns?.[1]), ms: m >= 0 ? (m * 60 + sec) * 1000 : 0, img: th.length ? th[0].url : '' }); }
      return;
    }
    for (const k in o) walk(o[k]);
  };
  // 1.5.24: all pages (a 184-song playlist showed only the first ~100), up to 1000 tracks
  let r = await call({ browseId: 'VL' + list });
  for (let page = 0; r && page < 20; page++) {
    const before = out.length;
    walk(r);
    const tok = out.length < 1000 && out.length > before ? nextToken(r) : null;
    if (!tok) break;
    r = await call({ continuation: tok });
  }
  return JSON.stringify(out.slice(0, 1000));
})"""


# 1.5.29: YT Music song search (innertube search, "Songs" filter; the same item format as playlist tracks)
_YT_SEARCH_JS = _YT_TRACKS_JS.split("  // 1.5.24: all pages")[0].replace("(async (list) => {", "(async (term) => {").replace("/youtubei/v1/browse?", "/youtubei/v1/search?") + r"""  let r = await call({ query: term, params: 'EgWKAQIIAWoKEAkQBRAKEAMQBA%3D%3D' });
  walk(r);
  if (!out.length) { r = await call({ query: term }); walk(r); }
  return JSON.stringify(out.slice(0, 30));
})"""


def yt_search(term: str) -> list | None:
    term = str(term or "").strip()[:100]
    if not term:
        return []
    raw = cdp_eval(STEAM_CDP, _yt_ours(), _YT_SEARCH_JS + f"({json.dumps(term)})", 20)
    return None if raw is None else json.loads(raw)


def yt_tracks(list_id: str) -> list | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,80}", list_id or ""):
        return None
    raw = cdp_eval(STEAM_CDP, _yt_ours(), _YT_TRACKS_JS + f"({json.dumps(list_id)})", 40)
    return None if raw is None else json.loads(raw)


# 1.6.15: queue of the guide's YouTube Music page: its redux store on <ytmusic-player-queue> (items, selectedItemIndex);
# adding = /music/get_queue for the video (WITHOUT queueContextParams - with them the answer has no queueDatas) and
# ADD_ITEMS; MOVE_ITEM / REMOVE_ITEM by index (live-tested); playing an item = its row in the queue panel clicked
_YT_QUEUE_JS = r"""(() => {
  const q = document.querySelector('ytmusic-player-queue');
  const st = q?.getState?.().queue;
  if (!st) return JSON.stringify({ current: null, items: [], at: -1 });
  const r = (x) => x.playlistPanelVideoRenderer || x.playlistPanelVideoWrapperRenderer?.primaryRenderer?.playlistPanelVideoRenderer || null;
  const t = (o) => (o?.runs || []).map(x => x.text).join('') || o?.simpleText || '';
  const ms = (s) => { const p = String(s || '').split(':').map(Number); return p.some(isNaN) ? 0 : p.reduce((a, b) => a * 60 + b, 0) * 1000; };
  const row = (x, i) => { const v = r(x); if (!v) return null; const th = v.thumbnail?.thumbnails || [];
    return { uri: v.videoId, uid: String(i), index: i, name: t(v.title), sub: t(v.shortBylineText) || t(v.longBylineText).split(' • ')[0], ms: ms(t(v.lengthText)), img: th.length ? th[0].url : '' }; };
  const at = st.selectedItemIndex ?? -1;
  const all = st.items.map(row);
  return JSON.stringify({ current: at >= 0 ? all[at] : null, at, items: all.slice(at + 1).filter(Boolean).slice(0, 80) });
})()"""

_YT_QUEUE_OP_JS = r"""(async (op, a, b) => {
  const q = document.querySelector('ytmusic-player-queue');
  const st = () => q.getState().queue;
  const vid = (x) => (x.playlistPanelVideoRenderer || x.playlistPanelVideoWrapperRenderer?.primaryRenderer?.playlistPanelVideoRenderer)?.videoId;
  if (!q?.dispatch) return false;
  if (op === 'clear') {
    // everything after the song that plays now, from the end
    const s = st();
    for (let k = s.items.length - 1; k > s.selectedItemIndex; k--) q.dispatch({ type: 'REMOVE_ITEM', payload: k });
    return true;
  }
  if (op === 'add' || op === 'next') {
    const r = await document.querySelector('ytmusic-app').networkManager.fetch('/music/get_queue', { videoIds: [a.uri] });
    const items = (r?.queueDatas || []).map(x => x.content).filter(Boolean);
    if (!items.length) return false;
    const s = st(), index = op === 'next' && s.selectedItemIndex >= 0 ? s.selectedItemIndex + 1 : s.items.length;
    q.dispatch({ type: 'ADD_ITEMS', payload: { nextQueueItemId: s.nextQueueItemId, index, items, shuffleEnabled: false, shouldAssignIds: true } });
    return true;
  }
  const i = Number(a.uid);
  if (!(i >= 0) || vid(st().items[i] || {}) !== a.uri) return false; // the queue changed meanwhile
  if (op === 'remove') { q.dispatch({ type: 'REMOVE_ITEM', payload: i }); return true; }
  if (op === 'move') { const to = Number(b.to); if (!(to >= 0) || to >= st().items.length) return false; q.dispatch({ type: 'MOVE_ITEM', payload: { fromIndex: i, toIndex: to } }); return true; }
  if (op === 'play') {
    const rows = document.querySelectorAll('ytmusic-player-queue ytmusic-player-queue-item');
    const el = rows[i];
    if (el) { (el.querySelector('.song-info') || el).click(); return true; }
    try { q.queue.selectQueueItem(st().items[i]); return true; } catch { return false; }
  }
  return false;
})"""


def yt_queue() -> dict | None:
    raw = cdp_eval(STEAM_CDP, _yt_ours(), _YT_QUEUE_JS, 8)
    return None if raw is None else json.loads(raw)


def yt_queue_op(op: str, arg: str = "") -> dict:
    try:
        a = json.loads(arg or "{}")
    except ValueError:
        return {"ok": False, "error": "bad-arg"}
    if op == "clear":
        return {"ok": bool(cdp_eval(STEAM_CDP, _yt_ours(), _YT_QUEUE_OP_JS + '("clear", {}, {})', 15))}
    item = a.get("item") if isinstance(a.get("item"), dict) else {}
    uri, uid = str(item.get("uri", "")), str(item.get("uid", ""))
    if op not in ("add", "next", "remove", "move", "play") or not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", uri) or not re.fullmatch(r"\d{0,5}", uid):
        return {"ok": False, "error": "bad-arg"}
    extra = {"to": int(a.get("to", -1))} if op == "move" and str(a.get("to", "")).lstrip("-").isdigit() else {}
    ok = cdp_eval(STEAM_CDP, _yt_ours(), _YT_QUEUE_OP_JS + f"({json.dumps(op)}, {json.dumps({'uri': uri, 'uid': uid})}, {json.dumps(extra)})", 15)
    return {"ok": bool(ok)}


def yt_state() -> dict:
    global _yt_id
    ours = _yt_ours()
    try:
        raw = cdp_eval(STEAM_CDP, ours, _YT_STATE_JS, 6)
    except (TimeoutError, socket.timeout):
        # the page hangs (seen once after a plugin reload): after a second time it is skipped, and the frontend
        # creates a new view once it has seen no page for a while
        if _yt_id:
            _yt_timeout(_yt_id)
            if _yt_id in _yt_dead:
                _yt_id = None
        return {"page": False}
    if _yt_id:
        _yt_slow.pop(_yt_id, None)
    if raw is None:
        consent = _page(STEAM_CDP, lambda t: "consent.youtube.com" in t.get("url", ""))
        return {"page": False, "consent": bool(consent)}
    st = json.loads(raw)
    st["page"] = True
    if st.get("ready") and not st.get("logged") and st.get("url") == "/":
        # signed in meanwhile in Steam's browser (shared cookies): the frontend reloads our view
        for t in _yt_pages():
            if not ours(t):
                try:
                    if cdp_eval(STEAM_CDP, lambda x, i=t["id"]: x.get("id") == i, "!!window.ytcfg?.get?.('LOGGED_IN')", 4):
                        st["otherLogged"] = True
                        break
                except Exception:
                    continue
    return st


def yt_library():
    raw = cdp_eval(STEAM_CDP, _yt_ours(), _YT_LIBRARY_JS, timeout=15)
    return None if raw is None else json.loads(raw)


def yt_control(action: str, uri: str = "") -> dict:
    if action == "video":
        if not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", uri or ""):
            return {"ok": False, "error": "bad-id"}
        action, target = "open", f"watch?v={uri}"
    elif action == "track":
        list_id, vid = (uri.split("\n") + ["", ""])[:2]
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,80}", list_id) or not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid):
            return {"ok": False, "error": "bad-id"}
        action, uri, target = "open", list_id, f"watch?v={vid}&list={list_id}"
    else:
        target = f"watch?list={uri}"
    if action == "open":
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,80}", uri or ""):
            return {"ok": False, "error": "bad-id"}
        # a new page starts at full volume: carry the current one over
        vol = cdp_eval(STEAM_CDP, _yt_ours(), "(() => { const p = document.querySelector('#movie_player'); return p?.getVolume ? (p.isMuted() ? 0 : p.getVolume()) : null; })()")
        ok = cdp_eval(STEAM_CDP, _yt_ours(), f"(location.href = 'https://music.youtube.com/{target}', true)")
        if isinstance(vol, (int, float)) and vol < 100:
            import time
            for _ in range(24):
                time.sleep(0.25)
                try:
                    if yt_control("volume", str(vol)).get("ok"):
                        break
                except Exception:
                    continue
        return {"ok": bool(ok)}
    elif action == "stop":
        js = "(() => { const v = document.querySelector('video'); if (!v) return false; v.pause(); v.currentTime = 0; return true; })()"
    elif action == "volume":
        try:
            vol = max(0, min(100, int(float(uri))))
        except ValueError:
            return {"ok": False, "error": "bad-volume"}
        js = (f"(() => {{ const p = document.querySelector('#movie_player'); if (!p?.setVolume) return false; p.setVolume({vol}); "
              f"{vol} ? p.unMute() : p.mute(); return true; }})()")
    elif action == "reload":
        js = "(location.href = 'https://music.youtube.com/', true)"
    elif action == "pause":
        js = "(() => { const v = document.querySelector('video'); if (v && !v.paused) v.pause(); return true; })()"
    else:
        sel = {"toggle": ".play-pause-button", "next": ".next-button", "prev": ".previous-button", "shuffle": ".shuffle", "repeat": ".repeat"}.get(action)
        if not sel:
            return {"ok": False, "error": "bad-action"}
        js = (f"(() => {{ const b = document.querySelector('ytmusic-player-bar.ytmusic-app {sel}') || document.querySelector('ytmusic-player-bar {sel}'); "
              "if (!b) return false; b.click(); return true; })()")
    ok = cdp_eval(STEAM_CDP, _yt_ours(), js)
    return {"ok": bool(ok)}
