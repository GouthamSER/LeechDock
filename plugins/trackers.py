"""Public tracker list shared by qBittorrent and Aria2.

More (and UDP) trackers = more peers found fast. Built-in list works offline; on start (and every 6h)
the live ngosang list is merged in, so dead trackers drop out and new ones appear. Failure = keep built-in.
"""
import asyncio
import urllib.request

import config

BUILTIN = [
    # UDP (fast, low overhead) first
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.tracker.cl:1337/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.qu.ax:6969/announce",
    "udp://tracker-udp.gbitt.info:80/announce",
    "udp://tracker.theoks.net:6969/announce",
    "udp://tracker.corpscorp.online:80/announce",
    "udp://tracker.bittor.pw:1337/announce",
    "udp://tracker.startwork.cv:1337/announce",
    "udp://tracker2.dler.org:80/announce",
    "udp://retracker01-msk-virt.corbina.net:80/announce",
    "udp://explodie.org:6969/announce",
    "udp://tracker.tryhackx.org:6969/announce",
    "udp://tracker.t-rb.org:6969/announce",
    "udp://tracker.ixuexi.click:6969/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://tracker.dler.org:6969/announce",
    "udp://opentracker.i2p.rocks:6969/announce",
    "udp://tracker.moeking.me:6969/announce",
    "udp://tracker.internetwarriors.net:1337/announce",
    "udp://tracker.cyberia.is:6969/announce",
    "udp://tracker.tiny-vps.com:6969/announce",
    "udp://ipv4.tracker.harry.lu:80/announce",
    "udp://p4p.arenabg.com:1337/announce",
    "udp://tracker.leechers-paradise.org:6969/announce",
    # HTTP(S) fallbacks (work when UDP is blocked)
    "http://tracker.dler.org:6969/announce",
    "http://tracker.dler.com:6969/announce",
    "http://tracker.openbittorrent.com:80/announce",
    "http://tracker.opentrackr.org:1337/announce",
    "https://tracker.gbitt.info:443/announce",
    "https://tracker.tamersunion.org:443/announce",
]

LIVE_URLS = [
    "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt",
    "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_all_udp.txt",
]
MAX_TRACKERS = 60
MAX_HTTP = 10
REFRESH_EVERY = 6 * 3600

_live = []


def get():
    """Built-in + live trackers, de-duplicated, UDP first, capped."""
    seen, out = set(), []
    for t in BUILTIN + _live:
        k = t.strip().rstrip("/").lower()
        if t.strip() and k not in seen:
            seen.add(k)
            out.append(t.strip())
    udp = [t for t in out if t.startswith("udp://")][:MAX_TRACKERS - MAX_HTTP]
    web = [t for t in out if not t.startswith("udp://")][:MAX_HTTP]     # keep a few for networks that block UDP
    return udp + web


def csv():
    return ",".join(get())


def _fetch_blocking():
    urls = [u.strip() for u in str(getattr(config, "TRACKERS_URL", "") or "").split(",") if u.strip()] or LIVE_URLS
    found = []
    for u in urls:
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "ldm-bot"}), timeout=15) as r:
                for line in r.read().decode("utf-8", "ignore").splitlines():
                    line = line.strip()
                    if line.startswith(("udp://", "http://", "https://")):
                        found.append(line)
        except Exception as e:
            print(f"⚠️ tracker list fetch failed ({u}): {e!r}")
    return found


async def refresh():
    """Fetch the live list (thread, never raises). Returns number of live trackers."""
    global _live
    if not getattr(config, "TRACKERS_LIVE", True):
        return 0
    found = await asyncio.to_thread(_fetch_blocking)
    if found:
        _live = found
    print(f"✅ Trackers: {len(get())} in use ({len(found)} live fetched)")
    return len(found)


async def auto_refresh(on_change=None):
    """Background loop: refresh now, then every 6h; on_change(trackers) re-applies them to qBit."""
    while True:
        try:
            await refresh()
            if on_change:
                await on_change(get())
        except Exception as e:
            print(f"⚠️ tracker refresh error: {e!r}")
        await asyncio.sleep(REFRESH_EVERY)
