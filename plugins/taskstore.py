# plugins/taskstore.py
"""
Remember every running leech task so a crash / OOM kill / redeploy / /restart does not lose it.

A record is written when a task starts and removed when it ends (done, failed or cancelled).
Whatever is still in the store at startup was interrupted -> the bot resumes it.

Storage: a local JSON file (survives crashes and /restart on the same disk) mirrored to MongoDB
when DATABASE_URL is set (survives the container being replaced, e.g. a Koyeb redeploy / OOM
restart; the partial files are gone then, so those tasks start over from 0%).
"""

import asyncio
import datetime
import json
import os
import time

import config

try:
    from motor.motor_asyncio import AsyncIOMotorClient
except ImportError:
    AsyncIOMotorClient = None

JSON_PATH = os.path.abspath(".tasks.json")
_lock = asyncio.Lock()
_col = None
_col_failed = False
_indexed = False
STALE_SECS = 2 * 24 * 3600      # a record this old is dead (task long finished / abandoned): auto-deleted


def _collection():
    global _col, _col_failed
    if _col is not None or _col_failed:
        return _col
    if config.DATABASE_URL and AsyncIOMotorClient:
        try:
            _col = AsyncIOMotorClient(config.DATABASE_URL, serverSelectionTimeoutMS=6000)[config.DATABASE_NAME]["tasks"]
        except Exception as e:
            print(f"⚠️ taskstore: MongoDB connect failed, JSON file only: {e}")
            _col_failed = True
    return _col


def _read():
    try:
        with open(JSON_PATH, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write(d):
    tmp = JSON_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, JSON_PATH)             # atomic: a kill mid-write cannot corrupt the store


def has_pending():
    """Sync + dependency-free: start.sh / bot.py use it to decide whether to keep partial downloads."""
    return bool(config.RESUME_TASKS and _read())


async def add(rec):
    rec.setdefault("added", time.time())
    rec.setdefault("tries", 0)
    async with _lock:
        d = await asyncio.to_thread(_read)
        d[rec["id"]] = rec
        await asyncio.to_thread(_write, d)
    col = _collection()
    if col is not None:
        try:
            global _indexed
            if not _indexed:        # MongoDB itself deletes records older than STALE_SECS (safety net)
                await col.create_index("added_dt", expireAfterSeconds=STALE_SECS)
                _indexed = True
            doc = {"_id": rec["id"], **rec, "added_dt": datetime.datetime.utcfromtimestamp(rec["added"])}
            await col.replace_one({"_id": rec["id"]}, doc, upsert=True)
        except Exception as e:
            print(f"⚠️ taskstore: Mongo save failed: {e!r}")


async def remove(rid):
    """Delete the task's record from the JSON file AND MongoDB (retried: a leftover = a ghost resume)."""
    async with _lock:
        d = await asyncio.to_thread(_read)
        if d.pop(rid, None) is not None:
            await asyncio.to_thread(_write, d)
    col = _collection()
    if col is not None:
        for attempt in range(3):
            try:
                await col.delete_one({"_id": rid})
                return
            except Exception as e:
                print(f"⚠️ taskstore: Mongo delete failed (try {attempt + 1}/3): {e!r}")
                await asyncio.sleep(2)


async def load():
    """All interrupted tasks, oldest first (JSON file + Mongo merged)."""
    async with _lock:
        d = await asyncio.to_thread(_read)
    col = _collection()
    if col is not None:
        try:
            async for doc in col.find({}):
                rid = doc.pop("_id")
                doc.pop("added_dt", None)
                d.setdefault(rid, {**doc, "id": rid})
        except Exception as e:
            print(f"⚠️ taskstore: Mongo load failed: {e!r}")
    now = time.time()
    for rid in [k for k, r in d.items() if now - r.get("added", now) > STALE_SECS]:
        d.pop(rid)
        await remove(rid)                     # stale ghost: drop it from both stores
    return sorted(d.values(), key=lambda r: r.get("added", 0))
