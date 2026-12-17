# plugins/qbit.py
"""
qBittorrent engine for the bot (WebUI API via aioqbt, qBittorrent 5.x).

Only talks to the local qbittorrent-nox started by start.sh. Everything here
is engine plumbing: add / find / inspect / remove. The progress loop and the
upload pipeline live in plugins/commands.py so aria2 and qBit share them.
"""

import asyncio
import base64
import hashlib
import os
import re
import shutil
import subprocess
import time

import config
from plugins import trackers

try:
    from aioqbt.client import create_client
    from aioqbt.api import AddFormBuilder
    from aioqbt.exc import AddTorrentError
    QBIT_AVAILABLE = True
except ImportError:  # aioqbt missing -> /qb replies with a clear error
    QBIT_AVAILABLE = False
    AddTorrentError = Exception  # type: ignore

_client = None
_client_lock = None
_version = "?"

# libtorrent tuned for small boxes (Koyeb 512MB etc): POSIX disk IO instead of
# mmap (mmap pages count against the cgroup limit), tiny caches, few peers.
LOW_RAM_PREFS = {
    "disk_io_type": 2,
    "disk_cache": 32,
    "async_io_threads": 2,
    "file_pool_size": 20,
    "checking_memory_use": 32,
    "max_connec": 100,
    "max_connec_per_torrent": 40,
    "max_uploads": 4,
    "max_uploads_per_torrent": 2,
    "send_buffer_watermark": 500,
    "send_buffer_low_watermark": 10,
    "send_buffer_watermark_factor": 50,
    "max_active_checking_torrents": 1,
    "dht": True,
    "pex": True,
    "lsd": True,
    # faster peer discovery / better swarm use
    "announce_to_all_trackers": True,
    "announce_to_all_tiers": True,
    "upnp": False,                      # no router in a container, avoids log spam
    "natpmp": False,
    "enable_multi_connections_from_same_ip": True,
    "bittorrent_protocol": 0,           # TCP + uTP
    "dont_count_slow_torrents": True,   # stalled torrents must not hog the active slots
    "slow_torrent_dl_rate_threshold": 10,
    "slow_torrent_inactive_timer": 60,
    "max_ratio_enabled": True,          # safety net: never seed if a remove is missed
    "max_ratio": 0,
    "max_ratio_act": 0,
    "queueing_enabled": True,
}

# ───────────────────────── client ─────────────────────────

async def get_client():
    """Lazy singleton. Re-created if the session was closed."""
    global _client, _client_lock, _version
    if not QBIT_AVAILABLE:
        raise RuntimeError("aioqbt not installed (pip install aioqbt)")
    if _client_lock is None:
        _client_lock = asyncio.Lock()
    async with _client_lock:
        if _client is not None and not _client.closed:
            return _client
        if not await alive():
            # do NOT call create_client while qBit is down: a failed connect leaks an aiohttp session
            # ("Unclosed client session" in the log)
            raise RuntimeError("qBittorrent is not running (killed? out of memory?) - restarting it")
        url = f"http://{config.QBIT_HOST}:{config.QBIT_PORT}/api/v2/"
        user = config.QBIT_USERNAME or None
        pw = config.QBIT_PASSWORD or None
        _client = await create_client(url, user, pw)
        try:
            _version = (await _client.app.version()).lstrip("v")
        except Exception:
            _version = "?"
        await _apply_prefs(_client)
        return _client


def version():
    return _version


def active_limit():
    """Torrents downloading at once. QBIT_MAX_ACTIVE if set, else sized by RAM: a small box that
    runs too many torrents gets qBittorrent OOM-killed (= every task fails)."""
    n = int(config.QBIT_MAX_ACTIVE or 0)
    if n > 0:
        return n
    try:
        import psutil
        gb = psutil.virtual_memory().total / 2**30
    except Exception:
        return 3
    return 3 if gb <= 1.2 else 5 if gb <= 2.5 else 8 if gb <= 4.5 else 12


async def _apply_prefs(c):
    """Best effort, runs once per client. Unknown keys are ignored by qBit."""
    prefs = dict(LOW_RAM_PREFS)
    n = active_limit()
    prefs["max_active_downloads"] = n          # the rest wait in qBit's queue
    prefs["max_active_torrents"] = n + 5
    prefs["save_path"] = os.path.abspath(config.DOWNLOAD_DIR)
    prefs["add_trackers_enabled"] = True
    prefs["add_trackers"] = "\n".join(trackers.get())
    try:
        await c.app.set_preferences(prefs)
    except Exception as e:
        print(f"⚠️ qBit prefs not applied: {e}")


async def set_trackers(tracker_list):
    """Re-apply the extra tracker list (called after a live refresh). Best effort."""
    try:
        c = await get_client()
        await c.app.set_preferences({"add_trackers_enabled": True, "add_trackers": "\n".join(tracker_list)})
    except Exception as e:
        print(f"⚠️ qBit trackers not updated: {e}")


# ───────────────────────── keep qBit alive ─────────────────────────
# qbittorrent-nox can be killed (OOM!) while the bot lives on. start.sh only starts it once, so
# without this every torrent dies with "torrent vanished" / "Cannot connect to host 127.0.0.1".

_last_restart = 0.0


async def alive():
    """Raw WebUI probe (no client, no lock)."""
    try:
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as ses:
            async with ses.get(f"http://{config.QBIT_HOST}:{config.QBIT_PORT}/api/v2/app/version") as r:
                return r.status == 200
    except Exception:
        return False


async def restart_process():
    """Kill whatever is left of qbittorrent-nox and start it again with the same profile as start.sh.
    Its own session files bring the torrents back (progress is rechecked from disk)."""
    global _client, _last_restart
    exe = shutil.which("qbittorrent-nox")
    if not exe:
        return False
    _last_restart = time.time()
    old, _client = _client, None
    if old is not None:
        try:
            await old.close()                          # release its aiohttp session
        except Exception:
            pass
    try:
        k = await asyncio.create_subprocess_exec("pkill", "-9", "-f", "qbittorrent-nox",
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await k.wait()
    except Exception:
        pass
    await asyncio.sleep(2)
    prof = os.path.abspath(".qbit")
    conf = os.path.join(prof, "qBittorrent", "config", "qBittorrent.conf")
    if not os.path.exists(conf):                       # profile gone -> rebuild the same minimal config
        os.makedirs(os.path.dirname(conf), exist_ok=True)
        with open(conf, "w") as f:
            f.write("[LegalNotice]\nAccepted=true\n\n[Preferences]\nWebUI\\Address=127.0.0.1\n"
                    f"WebUI\\Port={config.QBIT_PORT}\nWebUI\\LocalHostAuth=false\nWebUI\\CSRFProtection=false\n"
                    "WebUI\\HostHeaderValidation=false\n"
                    f"Downloads\\SavePath={os.path.abspath(config.DOWNLOAD_DIR)}\n")
    log = open("qbit.log", "ab")
    subprocess.Popen([exe, f"--profile={prof}", "--confirm-legal-notice"], stdout=log, stderr=subprocess.STDOUT,
                     start_new_session=True)
    _client = None                                     # new session: re-create client + re-apply prefs
    return True


async def wait_ready(timeout=120):
    """Wait until the WebUI answers (the supervisor restarts it if it is down)."""
    end = time.time() + timeout
    while time.time() < end:
        if await alive():
            return True
        await asyncio.sleep(2)
    return False


async def supervise(on_event=None):
    """Background task: if qBit stops answering twice in a row, restart it."""
    if not (QBIT_AVAILABLE and shutil.which("qbittorrent-nox")):
        return
    down = 0
    while True:
        await asyncio.sleep(10)
        if await alive():
            down = 0
            continue
        down += 1
        if down < 2 or time.time() - _last_restart < 20:
            continue
        print("⚠️ qBittorrent is not answering - restarting it")
        ok = False
        try:
            ok = await restart_process()
            ok = ok and await wait_ready(60)
        except Exception as e:
            print(f"❌ qBittorrent restart failed: {e!r}")
        down = 0
        print("✅ qBittorrent restarted" if ok else "❌ qBittorrent did not come back")
        if not ok:
            try:
                import psutil
                print(f"   RAM used {psutil.virtual_memory().percent:.0f}% - qBit is usually killed by the OOM killer")
                with open("qbit.log", "rb") as f:
                    f.seek(max(0, os.path.getsize("qbit.log") - 800))
                    print("   qbit.log tail:", f.read().decode("utf-8", "replace").strip()[-600:])
            except Exception:
                pass
        if on_event:
            try:
                await on_event(ok)
            except Exception:
                pass


async def ping():
    try:
        await get_client()
        return True
    except Exception:
        return False


# ───────────────────────── hash helpers ─────────────────────────

def _bdecode(data: bytes, i: int = 0):
    """Tiny bencode decoder -> (value, next_index). Dict values keep raw span
    of the 'info' key in `_bdecode.info_span` so we can sha1 it exactly."""
    c = data[i:i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1:j]), j + 1
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            v, i = _bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            k, i = _bdecode(data, i)
            start = i
            v, i = _bdecode(data, i)
            if k == b"info":
                _bdecode.info_span = (start, i)
            out[k] = v
        return out, i + 1
    if c.isdigit():
        j = data.index(b":", i)
        n = int(data[i:j])
        return data[j + 1:j + 1 + n], j + 1 + n
    raise ValueError("bad bencode")


_bdecode.info_span = None


def torrent_hash(data: bytes):
    """v1 info-hash (hex) of .torrent bytes, or None if unreadable."""
    try:
        _bdecode.info_span = None
        top, _ = _bdecode(data)
        if not isinstance(top, dict) or not _bdecode.info_span:
            return None
        s, e = _bdecode.info_span
        return hashlib.sha1(data[s:e]).hexdigest()
    except Exception:
        return None


def torrent_name(data: bytes):
    try:
        top, _ = _bdecode(data)
        return top[b"info"][b"name"].decode("utf-8", "replace")
    except Exception:
        return None


def magnet_hash(uri: str):
    m = re.search(r"xt=urn:btih:([A-Za-z0-9]+)", uri)
    if not m:
        return None
    h = m.group(1)
    if len(h) == 40:
        return h.lower()
    if len(h) == 32:
        try:
            return base64.b32decode(h.upper()).hex()
        except Exception:
            return None
    return None


# ───────────────────────── operations ─────────────────────────

async def _find(client, h):
    res = await client.torrents.info(hashes=[h])
    return res[0] if res else None


async def add(source, tag, save_path=None):
    """
    Add a magnet (str) or .torrent (bytes). Returns the info-hash (hex).
    On 409 (already in qBit, e.g. leftover from a crashed run) the old entry
    and its files are wiped and the add is retried once.
    """
    client = await get_client()
    save_path = save_path or os.path.abspath(config.DOWNLOAD_DIR)
    is_magnet = isinstance(source, str)
    want_hash = magnet_hash(source) if is_magnet else torrent_hash(source)

    def build():
        b = AddFormBuilder.with_client(client).savepath(save_path).tags([tag])
        if is_magnet:
            return b.include_url(source).build()
        return b.include_file(source, "task.torrent").build()

    try:
        await client.torrents.add(build())
    except AddTorrentError:
        if not want_hash:
            raise
        try:
            await client.torrents.delete([want_hash], True)
        except Exception:
            pass
        await asyncio.sleep(2)
        await client.torrents.add(build())

    # Find it. Try info-hash, then our unique tag, then a scan of every torrent
    # (v1/v2/hybrid hashes can differ from what we computed). Magnets show up
    # at once; .torrent / URL adds can take a few seconds.
    for _ in range(40):
        t = None
        if want_hash:
            t = await _find(client, want_hash)
        if not t:
            lst = await client.torrents.info(tag=tag)
            t = lst[0] if lst else None
        if not t and want_hash:
            for x in await client.torrents.info():
                if want_hash in (getattr(x, "hash", ""), getattr(x, "infohash_v1", ""),
                                 getattr(x, "infohash_v2", "")) or x.hash.startswith(want_hash[:40]):
                    t = x
                    break
        if t:
            return t.hash
        await asyncio.sleep(1)

    # Not found: surface qBittorrent's own reason instead of a vague message.
    reason = ""
    try:
        logs = await client.log.main(normal=False, info=False, warning=True, critical=True)
        reason = " | ".join(l.message for l in logs[-3:])
    except Exception:
        pass
    raise RuntimeError(
        "qBittorrent accepted the request but the torrent never appeared"
        + (f" — qBit log: {reason}" if reason else " (check qbit.log; save path writable? valid magnet/torrent?)"))


async def info(h):
    client = await get_client()
    return await _find(client, h)


async def files(h):
    client = await get_client()
    return await client.torrents.files(h)


async def reannounce(h):
    """Ask all trackers for fresh peers (used when a torrent looks stalled). Best effort."""
    try:
        client = await get_client()
        await client.torrents.reannounce([h])
    except Exception:
        pass


async def remove(h, delete_files=True):
    client = await get_client()
    await client.torrents.delete([h], delete_files)


def state_text(state):
    s = str(getattr(state, "value", state))
    return {
        "metaDL": "Fetching metadata",
        "downloading": "Download",
        "stalledDL": "Stalled",
        "forcedDL": "Download",
        "queuedDL": "Queued",
        "checkingDL": "Checking",
        "checkingResumeData": "Checking",
        "allocating": "Allocating",
        "moving": "Moving",
        "stoppedDL": "Stopped",
        "pausedDL": "Stopped",
        "error": "Error",
        "missingFiles": "Missing files",
    }.get(s, s)


def is_done(t):
    """Fully downloaded (qBit flips to an *UP / stopped state when complete)."""
    s = str(getattr(t.state, "value", t.state))
    return t.progress >= 1.0 or s in (
        "uploading", "stalledUP", "queuedUP", "forcedUP", "checkingUP", "stoppedUP", "pausedUP"
    )


def is_error(t):
    return str(getattr(t.state, "value", t.state)) in ("error", "missingFiles")
