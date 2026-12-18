# plugins/commands.py

import os
import sys
import base64
import types
import urllib.parse
import uuid
import json
import time
import asyncio
import html as _html

# NOTE: We need InlineKeyboardMarkup and InlineKeyboardButton for /status
from pyrogram import filters, enums, StopPropagation
from pyrogram.types import (Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, BotCommand,
                            BotCommandScopeDefault, BotCommandScopeAllPrivateChats,
                            BotCommandScopeAllGroupChats, BotCommandScopeAllChatAdministrators)
from pyrogram.errors import FloodWait

import shutil
from pathlib import Path
import config
from plugins import qbit as qb
from plugins import taskstore
from plugins import trackers
from plugins import usersettings as us
from plugins import ytdl
from plugins.caption_utils import build_caption, validate_template
from plugins.filename_utils import format_filename, has_rules, validate_swap

# ================= Global State and Helpers (Placeholders to be set by bot.py) =================
GLOBAL_STATE = {}
ARIA2_API = None
BOT_START = time.time()
try:
    import psutil as _ps
    _n0 = _ps.net_io_counters()
    _NET0 = (_n0.bytes_recv, _n0.bytes_sent)
except Exception:
    _NET0 = (0, 0)   # pyrogram Client has no start_time; uptime counts from import

# Uploads work like Leechv2: every task uploads its own files ONE AT A TIME, and all tasks
# upload at the same time (bandwidth is shared between them). MAX_UPLOADS > 0 optionally caps
# how many files upload at once across the whole bot (0 = no cap).
UPLOAD_SEMAPHORE = asyncio.Semaphore(config.MAX_UPLOADS) if config.MAX_UPLOADS > 0 else None


class _NoSlot:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

# --- Helper Functions ---

def progress_bar(done, total, size=13):
    # Matches the WZML-X-style reference look: solid filled cells, one
    # distinct "leading edge" cell, rest empty.
    FILLED, CURRENT, EMPTY = "■", "▨", "░"
    if total == 0:
        return f"[{EMPTY * size}] 0.00%"
    percent = min(100.0, (done / total) * 100)
    filled = int(percent / 100 * size)
    if filled >= size:
        bar = FILLED * size
    elif percent <= 0:
        bar = EMPTY * size
    else:
        bar = FILLED * filled + CURRENT + EMPTY * (size - filled - 1)
    return f"[{bar}] {percent:.2f}%"

def time_fmt(sec):
    if not isinstance(sec, (int, float)): sec = 0
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    if h > 0: return f"{h}h{m}m{s}s"
    elif m > 0: return f"{m}m{s}s"
    else: return f"{s}s"

def format_speed(bps):
    if bps == 0: return "0B/s"
    units = ['B/s', 'KB/s', 'MB/s', 'GB/s', 'TB/s', 'PB/s']
    unit = 0
    while bps >= 1024 and unit < len(units) - 1:
        bps /= 1024
        unit += 1
    return f"{bps:.1f}{units[unit]}"

def format_size(b): 
    if b == 0: return "0B"
    units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
    unit = 0
    while b >= 1024 and unit < len(units) - 1:
        b /= 1024
        unit += 1
    return f"{b:.2f}{units[unit]}"

# --- Filename Cleaner ---
# Strips site-tag junk like "[www.xxxmovies.xyz] Movie.mkv" or
# "www.xxx.com - Movie.mkv" down to just "Movie.mkv".
import re as _re
_SITE_TAG_RE = _re.compile(
    r'^\s*[\[\(]?\s*(?:www\.)?[\w-]+\.(?:xyz|com|net|org|info|cc|to|me|in|co|live|link|club|'
    r'site|online|fun|icu|mx|pw|sx|vip|cam|gg|click|download|mov|pro|biz|asia|tv|ws)'
    r'(?:\.[a-z]{2,4})?\s*[\]\)]?\s*[-_.:|]*\s*',
    _re.IGNORECASE
)

def clean_filename(name):
    base, ext = os.path.splitext(name)
    cleaned = _SITE_TAG_RE.sub('', base, count=1).strip(" -_.")
    if not cleaned:
        cleaned = base.strip(" -_.") or base
    return f"{cleaned}{ext}"


def _extract_rename_flag(args):
    """Pull `-n <new name>` (rest of args joined, so spaces work) out of an arg list."""
    if "-n" not in args:
        return args, None
    idx = args.index("-n")
    rename_to = " ".join(args[idx + 1:]).strip() or None
    return args[:idx], rename_to

def _parse_multi(args):
    """Pull `-i N` (multi: this message and the next N-1) out of an arg list -> (args, n|0)."""
    if "-i" not in args:
        return args, 0
    i = args.index("-i")
    n = 0
    if i + 1 < len(args) and args[i + 1].isdigit():
        n = int(args[i + 1])
        args = args[:i] + args[i + 2:]
    else:
        args = args[:i] + args[i + 1:]
        n = 1
    return args, max(n, 0)


def _parse_zip(args):
    """Pull `-z [password]` out of an arg list -> (args, None | password-or-"").
    The password is the token after -z unless it is another flag or a link."""
    if "-z" not in args:
        return args, None
    i = args.index("-z")
    pw = ""
    if i + 1 < len(args) and not args[i + 1].startswith("-") and not _URL_RE.match(args[i + 1]):
        pw = args[i + 1]
        return args[:i] + args[i + 2:], pw
    return args[:i] + args[i + 1:], pw


def _tg_media(msg):
    """(media_obj, filename) for a Telegram message that carries a file, else (None, None)."""
    if not msg or getattr(msg, "empty", False):
        return None, None
    for attr, ext in (("document", ""), ("video", ".mp4"), ("audio", ".mp3"), ("animation", ".mp4"),
                      ("voice", ".ogg"), ("video_note", ".mp4"), ("photo", ".jpg")):
        obj = getattr(msg, attr, None)
        if obj:
            name = getattr(obj, "file_name", None) or f"{attr}_{msg.id}{ext}"
            return obj, name.replace("/", "_")
    return None, None


# --- Async Helper Functions ---

async def edit_message_async(msg, content, parse_mode, max_retries=3, reply_markup=None):
    if msg.text == content and not reply_markup: return None
    retries = 0
    while retries < max_retries:
        try:
            return await msg.edit(content, parse_mode=parse_mode, reply_markup=reply_markup)
        except FloodWait as e:
            await asyncio.sleep(e.value)
            retries += 1
        except Exception:
            return None
    return None

async def reply_message_async(m, text, parse_mode=None, max_retries=3, reply_markup=None):
    retries = 0
    while retries < max_retries:
        try:
            return await m.reply(text, parse_mode=parse_mode, reply_markup=reply_markup)
        except FloodWait as e:
            await asyncio.sleep(e.value)
            retries += 1
        except Exception:
            return None
    return None

# --- 7zip Extraction Helper ---

async def extract_file(
    file_path, extract_dir,
    msg, name, download_index, user_first, user_id, loop,
    progress_gid=None
) -> tuple:
    """
    Extracts a .7z or .zip archive using py7zr with live progress UI.
    Supports: .7z, .zip
    Returns (success: bool, message: str)
    """
    import py7zr
    import zipfile
    import tarfile

    fp         = str(file_path)
    ed         = str(extract_dir)
    lower      = fp.lower()
    start_time = time.time()
    TAR_EXTS   = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")

    last_push = [0.0]

    def _send_progress(done, total, force=False):
        """Push live extraction stats into the dashboard (called from the worker thread).
        Throttled to ~1/s; also the place where a cancel stops the extraction (even mid-file)."""
        entry = GLOBAL_STATE["ACTIVE"].get(progress_gid) if progress_gid else None
        if entry is not None and entry.get("cancel"):
            raise Exception("Extraction cancelled by user.")
        now = time.time()
        if not force and now - last_push[0] < 1:
            return
        last_push[0] = now
        elapsed = now - start_time
        speed = done / elapsed if elapsed > 0 else 0
        if entry is not None:
            entry["progress"] = {"done": min(done, total) if total else done, "total": max(total, 1), "speed": speed}

    def _stream(src, dest, counter, total):
        """Copy src -> dest in 1 MiB chunks, reporting real-time progress (and honouring cancel) per chunk."""
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as out:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                counter[0] += len(chunk)
                _send_progress(counter[0], total)

    def _safe(path):
        """Join onto the extract dir; refuse anything that would land outside it ('../' tricks)."""
        base = os.path.realpath(ed)
        dest = os.path.realpath(os.path.join(ed, path))
        return dest if (dest == base or dest.startswith(base + os.sep)) else None

    # ── .7z extraction with py7zr callback ────────────────────────────────
    if lower.endswith(".7z"):
        def _extract_7z():
            with py7zr.SevenZipFile(fp, mode="r") as arc:
                total = sum((i.uncompressed or 0) for i in arc.list())
            _send_progress(0, total, force=True)

            done = [0]

            # py7zr >= 1.0: write every file ourselves through a writer factory. Every chunk passes
            # through write(), so progress is byte-exact AND a cancel really stops the extraction
            # (an exception raised from a py7zr *callback* only kills its reporter thread).
            class _DiskIO(py7zr.io.Py7zIO):
                def __init__(self, filename):
                    os.makedirs(os.path.dirname(filename) or ".", exist_ok=True)
                    self._f = open(filename, "wb")
                    self._n = 0

                def write(self, data):
                    _send_progress(done[0], total)              # raises on cancel
                    self._f.write(data)
                    self._n += len(data)
                    done[0] += len(data)
                    return len(data)

                def read(self, size=None): return b""
                def seek(self, offset, whence=0): return 0
                def flush(self): self._f.flush()
                def size(self): return self._n
                def close(self): self._f.close()

            class _DiskFactory(py7zr.io.WriterFactory):
                def create(self, filename):
                    return _DiskIO(filename)

            try:
                with py7zr.SevenZipFile(fp, mode="r") as arc:
                    arc.extractall(path=ed, factory=_DiskFactory())
                _send_progress(done[0], total, force=True)
                return True, "Extracted with py7zr."
            except TypeError:
                pass        # older py7zr without factory= : fall back to callbacks (no mid-file cancel)

            finished, cur = [0], [0]

            class _ProgressCB(py7zr.callbacks.ExtractCallback):
                def report_start_preparation(self): pass
                def report_postprocess(self):        pass
                def report_warning(self, w):         pass
                def report_start(self, path, size):  pass

                def report_update(self, decompressed_bytes):
                    try:
                        cur[0] += int(decompressed_bytes)
                    except (TypeError, ValueError):
                        return
                    _send_progress(finished[0] + cur[0], total)

                def report_end(self, path, wrote_bytes):
                    try:
                        finished[0] += int(wrote_bytes)
                    except (TypeError, ValueError):
                        pass
                    cur[0] = 0
                    _send_progress(finished[0], total)

            with py7zr.SevenZipFile(fp, mode="r") as arc:
                arc.extractall(path=ed, callback=_ProgressCB())
            entry = GLOBAL_STATE["ACTIVE"].get(progress_gid) if progress_gid else None
            if entry is not None and entry.get("cancel"):
                raise Exception("Extraction cancelled by user.")
            return True, "Extracted with py7zr."

        try:
            return await asyncio.to_thread(_extract_7z)
        except Exception as e:
            return False, str(e)

    # ── .zip extraction (streamed: progress moves inside big files too) ───
    elif lower.endswith(".zip"):
        def _extract_zip():
            with zipfile.ZipFile(fp, "r") as zf:
                infos = zf.infolist()
                total = sum(i.file_size for i in infos)
                _send_progress(0, total, force=True)
                done = [0]
                for info in infos:
                    dest = _safe(info.filename)
                    if dest is None:
                        continue                       # path traversal - skip, never write outside
                    if info.is_dir():
                        os.makedirs(dest, exist_ok=True)
                        continue
                    with zf.open(info) as src:
                        _stream(src, dest, done, total)
                _send_progress(done[0], total, force=True)
            return True, "Extracted with zipfile."

        try:
            return await asyncio.to_thread(_extract_zip)
        except Exception as e:
            return False, str(e)

    # ── .tar / .tar.gz / .tgz / .tar.bz2 / .tbz2 / .tar.xz / .txz ──────────
    elif lower.endswith(TAR_EXTS):
        def _extract_tar():
            with tarfile.open(fp, "r:*") as tf:
                members = tf.getmembers()
                total = sum(m.size for m in members if m.isfile())
                _send_progress(0, total, force=True)
                done = [0]
                for m in members:
                    dest = _safe(m.name)
                    if dest is None:
                        continue
                    if m.isdir():
                        os.makedirs(dest, exist_ok=True)
                    elif m.isfile():
                        src = tf.extractfile(m)
                        if src is not None:
                            with src:
                                _stream(src, dest, done, total)
                    # links / devices are skipped on purpose (safer than recreating them)
                _send_progress(done[0], total, force=True)
            return True, "Extracted with tarfile."

        try:
            return await asyncio.to_thread(_extract_tar)
        except Exception as e:
            return False, str(e)

    else:
        return False, (
            f"Unsupported format: `{os.path.basename(fp)}`\n"
            "Supported: `.7z` `.zip` `.tar` `.tar.gz` `.tgz` `.tar.bz2` `.tbz2` `.tar.xz` `.txz`\n"
            "(`.rar` needs the `unrar` binary — not bundled, add it yourself if needed)"
        )


# ================= ACCESS CONTROL =================

_OWNER_PLACEHOLDER = 123456789


def _split_mode(mode_tag):
    """'#Leech | #Aria2' -> (out_mode, in_mode)  (Leechv2 shows them as two lines)."""
    parts = [x.strip() for x in (mode_tag or "").split("|")]
    return (parts[0] if parts and parts[0] else "#Leech"), (parts[1] if len(parts) > 1 else "")


def _mention(name, uid):
    return f'<a href="tg://user?id={uid}">{_html.escape(str(name))}</a>' if uid else _html.escape(str(name))


def _who(m):
    """(first_name, id) — survives anonymous-admin / channel posts where from_user is None."""
    if m.from_user:
        return (m.from_user.first_name or "User"), m.from_user.id
    if getattr(m, "sender_chat", None):
        return (m.sender_chat.title or "Chat"), m.sender_chat.id
    return "User", 0


def _is_owner(uid):
    return config.OWNER_ID == _OWNER_PLACEHOLDER or uid == config.OWNER_ID


def is_authorized(m):
    """Owner, AUTH_USERS, or any message inside an AUTH_CHATS group.
    Open to everyone only while OWNER_ID is still the placeholder."""
    if config.OWNER_ID == _OWNER_PLACEHOLDER:
        return True
    _, uid = _who(m)
    return uid == config.OWNER_ID or uid in config.AUTH_USERS or m.chat.id in config.AUTH_CHATS


async def _deny(m):
    await reply_message_async(m, "⛔ You are not authorized to use this bot.", parse_mode=None)


# ================= SMALL HELPERS =================

_URL_RE = _re.compile(r"(magnet:\?\S+|https?://\S+)")
CANCEL_MSG = "Upload manually cancelled by user."
ARCHIVE_EXTS = (".7z", ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")


def _link_from_reply(m):
    r = m.reply_to_message
    if not r:
        return None
    mm = _URL_RE.search((r.text or r.caption or ""))
    return mm.group(1) if mm else None


def _rm_path(p):
    """Delete a file or directory tree, never raise."""
    try:
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p, ignore_errors=True)
        elif os.path.lexists(p):
            os.remove(p)
    except Exception:
        pass


async def _rm_paths(paths):
    for p in paths:
        if p:
            await asyncio.to_thread(_rm_path, p)


def _enough_disk(need):
    """True if DOWNLOAD_DIR has room for `need` bytes (+5%)."""
    try:
        return shutil.disk_usage(GLOBAL_STATE["DOWNLOAD_DIR"]).free >= need * 1.05
    except Exception:
        return True


def split_file(path, part_size, chunk=8 * 1024 * 1024):
    """Byte-split `path` into path.001, path.002 ... Returns the part paths."""
    size = os.path.getsize(path)
    parts = []
    with open(path, "rb") as src:
        for i in range(1, (size + part_size - 1) // part_size + 1):
            part = f"{path}.{i:03d}"
            remaining = min(part_size, size - (i - 1) * part_size)
            with open(part, "wb") as dst:
                while remaining > 0:
                    buf = src.read(min(chunk, remaining))
                    if not buf:
                        break
                    dst.write(buf)
                    remaining -= len(buf)
            parts.append(part)
    return parts


# ================= UPLOAD =================

def _upload_cancelled(gid):
    entry = GLOBAL_STATE["ACTIVE"].get(gid)
    return entry is None or bool(entry.get("cancel"))


async def _send_with_retry(app, chat_id, path, gid, offset, total, caption, kind="doc", thumb=None, extra=None):
    """send_document with progress, FloodWait handling and 2 retries on network
    errors (10s, 20s backoff). Cancel REALLY stops the transfer: the fork swallows exceptions raised
    in the progress callback, so we (1) ask pyrogram to stop_transmission() and (2) cancel the send
    task itself. Returns the sent Message."""
    start = time.time()

    def progress(current, _total):
        entry = GLOBAL_STATE["ACTIVE"].get(gid)
        if entry is None or entry.get("cancel"):
            stop = getattr(app, "stop_transmission", None)
            if stop:
                stop()                       # raises StopTransmission inside pyrogram's upload loop
            raise Exception(CANCEL_MSG)
        el = time.time() - start
        entry["progress"] = {"done": offset + current, "total": total,
                             "speed": current / el if el > 0 else 0}

    async def send():
        if kind == "video":
            return await app.send_video(
                chat_id, path, caption=caption, parse_mode=enums.ParseMode.HTML,
                thumb=thumb, progress=progress, **(extra or {})
            )
        return await app.send_document(
            chat_id, path, caption=caption, parse_mode=enums.ParseMode.HTML,
            thumb=thumb, progress=progress
        )

    delays = [10, 20]
    for attempt in range(len(delays) + 1):
        if _upload_cancelled(gid):
            raise Exception(CANCEL_MSG)
        task = asyncio.create_task(send())
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.5)
                if _upload_cancelled(gid) and not task.done():
                    task.cancel()
                    break
            try:
                res = await task
            except asyncio.CancelledError:
                if _upload_cancelled(gid):
                    raise Exception(CANCEL_MSG)
                raise
            if _upload_cancelled(gid):       # StopTransmission makes send_* return None quietly
                raise Exception(CANCEL_MSG)
            return res
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError) as e:
            if _upload_cancelled(gid) or not os.path.exists(path) or attempt >= len(delays):
                raise
            print(f"⚠️ Upload {gid} network error ({e!r}); retry in {delays[attempt]}s")
            await asyncio.sleep(delays[attempt])
        finally:
            if not task.done():
                task.cancel()                # outer cancel / error: never leave a send running
    raise RuntimeError("Upload failed after retries")


async def _copy_to_pm(sent, pm_chat, notes):
    """Copy the uploaded message (no re-upload) to the user's PM with the bot."""
    for _ in range(2):
        try:
            await sent.copy(pm_chat)
            return
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            msg = "PM copy failed - open the bot and send /start" if "PEER_ID_INVALID" in str(e) or "USER_IS_BLOCKED" in str(e) \
                else f"PM copy failed: {e.__class__.__name__}"
            print(f"⚠️ {msg}: {e!r}")
            if notes is not None and msg not in notes:
                notes.append(msg)
            return


def user_client():
    """Premium user-session client, or None (missing / not Premium / failed to start)."""
    uc = GLOBAL_STATE.get("USER_APP")
    return uc if uc is not None and GLOBAL_STATE.get("USER_PREMIUM") else None


def _user_can_post(chat_id):
    """User account can't post into a private chat with the bot - only groups / channels it joined."""
    try:
        return int(chat_id) < 0
    except Exception:
        return True      # @username of a channel / group


async def _copy_via_bot(app, from_chat, msg_id, pm_chat, notes):
    """Message was sent by the user account: bot copies it (server side, no re-upload) to the PM."""
    for _ in range(2):
        try:
            await app.copy_message(pm_chat, from_chat, msg_id)
            return
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            msg = "PM copy failed - open the bot and send /start" if "PEER_ID_INVALID" in str(e) or "USER_IS_BLOCKED" in str(e) \
                else f"PM copy failed (bot must be in the chat): {e.__class__.__name__}"
            print(f"⚠️ {msg}: {e!r}")
            if notes is not None and msg not in notes:
                notes.append(msg)
            return


async def upload_file(app, target_chat, file_path, name, file_size, gid, pm_chat=None, notes=None):
    """Upload one file (auto-split above SPLIT_SIZE). Returns (ok, error_text)."""
    async with (UPLOAD_SEMAPHORE or _NoSlot()):
        entry = GLOBAL_STATE["ACTIVE"].get(gid)
        parts = [file_path]
        ok, err = False, ""
        GLOBAL_STATE["UPLOAD_COUNT"] += 1
        try:
            if entry is None or entry.get("cancel"):
                raise Exception(CANCEL_MSG)
            entry["queued"] = False                 # this file is the active one now
            entry["start_time"] = time.time()
            prefs = await us.get(entry.get("user_id", 0))
            tpl = prefs.get("caption") or config.LEECH_CAPTION
            media = None
            _, media = await build_caption(tpl, file_path, name, file_size)   # primes ffprobe once

            limit = config.SPLIT_SIZE
            uc = user_client()
            use_user = bool(uc and _user_can_post(target_chat) and limit and file_size > limit
                            and file_size <= config.USER_SPLIT_SIZE)
            if use_user:
                limit = 0                                   # one piece, premium account uploads it
            elif uc and _user_can_post(target_chat) and limit and file_size > config.USER_SPLIT_SIZE:
                limit = config.USER_SPLIT_SIZE              # still fewer parts than the bot would need
                use_user = True
            elif uc and not _user_can_post(target_chat) and limit and file_size > limit and notes is not None:
                notes.append("4GB upload needs a dump chat (user account can't post in PM) - split instead")
            if limit and file_size > limit:
                entry["status"] = "Splitting"
                parts = await asyncio.to_thread(split_file, file_path, limit)
                await asyncio.to_thread(_rm_path, file_path)   # free disk, parts hold the data
                entry["status"] = "Upload"

            total = sum(os.path.getsize(p) for p in parts)
            offset = 0
            for part in list(parts):
                psize = os.path.getsize(part)
                pname = name if len(parts) == 1 else os.path.basename(part)
                kind, thumb, extra, auto_thumb = "doc", prefs["thumb"], None, None
                # video mode: only for whole (unsplit) video files — split parts aren't playable
                if prefs["mode"] == "video" and len(parts) == 1 and us.is_video(part):
                    dur, w, h = await us.probe_video(part)
                    if not thumb:
                        auto_thumb = thumb = await us.make_thumb(part, dur)
                    kind = "video"
                    extra = {"duration": int(dur), "width": w, "height": h, "supports_streaming": True}
                try:
                    cap, media = await build_caption(tpl, file_path, pname, psize, media)
                    sent = None
                    if use_user and uc is not None and psize > config.SPLIT_SIZE:
                        try:
                            sent = await _send_with_retry(uc, target_chat, part, gid, offset, total,
                                                          cap, kind, thumb, extra)
                        except Exception as ue:
                            if CANCEL_MSG in str(ue):
                                raise
                            print(f"⚠️ User-session upload failed ({ue!r}); falling back to bot + splitting")
                            if notes is not None:
                                notes.append(f"User account upload failed ({ue.__class__.__name__}) - used bot with splits")
                            use_user = False
                            if len(parts) > 1:
                                raise                     # parts too big for the bot; cannot recover
                            entry["status"] = "Splitting"
                            sub = await asyncio.to_thread(split_file, part, config.SPLIT_SIZE)
                            await asyncio.to_thread(_rm_path, part)
                            parts[:] = sub                # cleanup in `finally` sees the new parts
                            entry["status"] = "Upload"
                            for sp in sub:
                                ssize = os.path.getsize(sp)
                                scap, media = await build_caption(tpl, file_path, os.path.basename(sp), ssize, media)
                                ssent = await _send_with_retry(app, target_chat, sp, gid, offset, total,
                                                               scap, "doc", prefs["thumb"], None)
                                offset += ssize
                                if pm_chat and ssent is not None:
                                    await _copy_to_pm(ssent, pm_chat, notes)
                            psize = 0
                    else:
                        sent = await _send_with_retry(app, target_chat, part, gid, offset, total,
                                                      cap, kind, thumb, extra)
                    if pm_chat and sent is not None:
                        if getattr(sent, "_client", app) is app:
                            await _copy_to_pm(sent, pm_chat, notes)
                        else:
                            await _copy_via_bot(app, target_chat, sent.id, pm_chat, notes)
                finally:
                    if auto_thumb:
                        await asyncio.to_thread(_rm_path, auto_thumb)
                offset += psize
            ok = True
        except Exception as e:
            if CANCEL_MSG in str(e) or "cancelled by user" in str(e):
                err = "cancelled"
            else:
                err = str(e) or e.__class__.__name__
                print(f"❌ Upload {gid} failed: {e!r}")
        finally:
            GLOBAL_STATE["UPLOAD_COUNT"] -= 1
            GLOBAL_STATE["ACTIVE"].pop(gid, None)
            for p in set(parts + [file_path]):
                await asyncio.to_thread(_rm_path, p)
    return ok, err


# ================= COMMAND HANDLERS =================

async def start_handler(_, m):
    user_name = m.from_user.first_name if m.from_user else "there"
    await reply_message_async(
        m,
        f"👋 Hello, **{user_name}**!\n"
        "I leech links, torrents and videos to Telegram — **Aria2**, **qBittorrent** and **yt-dlp**.\n\n"
        "Type /help to see every command.",
        parse_mode=enums.ParseMode.MARKDOWN)


async def help_handler(_, m):
    help_message = (
        "⌬ <b>LeechDock · Command Guide</b>\n"
        "<i>Leech links, torrents and videos straight to Telegram.</i>\n"
        "\n"
        "📥 <b>Leech</b>\n"
        "╭ /leech  /l  <code>&lt;link&gt;</code> → direct link · Aria2\n"
        "┊ /qbleech  /ql  /qb  <code>&lt;magnet | .torrent&gt;</code> → qBittorrent\n"
        "┊ /aria  /al  <code>&lt;magnet&gt;</code> → torrent · Aria2\n"
        "┊ /ytdlleech  /yl  <code>&lt;url&gt;</code> → yt-dlp · quality buttons\n"
        "┊ /unzipleech  /uzl · /qbunzipleech  /quzl → leech + extract\n"
        "╰ Reply to a Telegram file with /l → re-upload it\n"
        "\n"
        "🎛 <b>Flags</b>\n"
        "╭ <code>-e</code> → extract archive\n"
        "┊ <code>-z [pass]</code> → zip (password = AES .7z)\n"
        "┊ <code>-n name</code> → rename\n"
        "╰ <code>-i 5</code> → batch · reply to the first, takes the next 4\n"
        "   <i>e.g. /l -i 5 · /ql -i 5</i>\n"
        "\n"
        "📊 <b>Status</b>\n"
        "╭ /status  /s → live dashboard\n"
        "┊ /stats  /st → system stats\n"
        "┊ /ping → bot speed\n"
        "╰ /c_&lt;id&gt; → cancel one task · /cancelall → cancel all <i>(owner)</i>\n"
        "\n"
        "⚙️ <b>My Settings</b>\n"
        "╭ /usetting  /us → open settings\n"
        "┊ /setthumb · /delthumb → thumbnail\n"
        "┊ /setdump · /deldump → dump chat <i>(+ copy to your PM)</i>\n"
        "┊ /setprefix · /setsuffix · /setswap → file names\n"
        "┊ /setcaption → caption template\n"
        "╰ /setcookies · /delcookies → yt-dlp login\n"
        "\n"
        "👑 <b>Owner</b>\n"
        "╭ /authorize  /a · /unauthorize  /ua\n"
        "┊ /log → bot log\n"
        "╰ /restart  /r → update repo + reboot\n"
        "\n"
        "⚡ <b>Good to know</b>\n"
        "╭ Tasks upload in parallel, files go one by one\n"
        "┊ Auto-retry on errors · big files split into <code>.001 .002</code>\n"
        "╰ Extract: zip · 7z · tar · tar.gz · tgz · tar.bz2 · tar.xz <i>(no rar)</i>"
    )
    await reply_message_async(m, help_message, parse_mode=enums.ParseMode.HTML)


async def ping_handler(_, m):
    t0 = time.time()
    msg = await reply_message_async(m, "🏓 Pong!", parse_mode=None)
    if msg:
        await edit_message_async(msg, f"🏓 Pong! `{(time.time() - t0) * 1000:.0f} ms`",
                                 parse_mode=enums.ParseMode.MARKDOWN)


# ----- Aria2: /l (direct link) -----

# Telegram->bot downloads: a few at a time only. Many parallel GetFile streams (e.g. /l -i 20)
# trigger FLOOD_WAIT "Waiting for N seconds (required by upload.GetFile)".
TG_DL_SEM = asyncio.Semaphore(max(1, int(getattr(config, "MAX_TG_DOWNLOADS", 2))))


def _tg_tracker(app, src):
    """Download a Telegram file (reply source) into the shared pipeline."""
    async def tracker(entry, gid):
        media, name = _tg_media(src)
        size = getattr(media, "file_size", 0) or 0
        entry["name"] = name
        entry["progress"] = {"done": 0, "total": size, "speed": 0}
        if size and not _enough_disk(size):
            entry["fail_reason"] = f"Not enough disk space for {format_size(size)}"
            return {"ok": False, "err": "no disk space", "name": name}
        folder = os.path.join(GLOBAL_STATE["DOWNLOAD_DIR"], f"tg_{gid}")
        target = os.path.join(folder, name)

        # wait for a free download slot (cancel works while queued)
        entry["status"] = "Queued"
        while True:
            try:
                await asyncio.wait_for(TG_DL_SEM.acquire(), timeout=1)
                break
            except asyncio.TimeoutError:
                if entry.get("cancel"):
                    return {"cancelled": True}
        try:
            entry["status"] = "Download"
            os.makedirs(folder, exist_ok=True)
            t0 = time.time()

            def progress(cur, tot):         # never raises: cancel = task.cancel() below, no log spam
                el = time.time() - t0
                entry["progress"] = {"done": cur, "total": tot or size, "speed": cur / el if el > 0 else 0}

            path = None
            for _try in range(4):           # FloodWait (upload.GetFile) -> wait it out, retry
                dl_task = asyncio.create_task(app.download_media(src, file_name=target, progress=progress))
                while not dl_task.done():
                    await asyncio.wait({dl_task}, timeout=1)
                    if entry.get("cancel") and not dl_task.done():
                        dl_task.cancel()
                        break
                try:
                    path = await dl_task
                    break
                except asyncio.CancelledError:
                    path = None
                    if not entry.get("cancel"):
                        raise               # the whole task was cancelled from outside
                    break
                except FloodWait as e:
                    if _try == 3:
                        await _rm_paths([folder])
                        return {"ok": False, "err": f"FloodWait {e.value}s (Telegram)", "name": name}
                    entry["status"] = f"FloodWait {e.value}s"
                    for _ in range(int(e.value) + 1):
                        if entry.get("cancel"):
                            break
                        await asyncio.sleep(1)
                    if entry.get("cancel"):
                        break
                    entry["status"] = "Download"
                except Exception as e:
                    await _rm_paths([folder])
                    return {"ok": False, "err": str(e) or e.__class__.__name__, "name": name}
        finally:
            TG_DL_SEM.release()
        if entry.get("cancel"):
            await _rm_paths([folder])
            return {"cancelled": True}
        if not path:
            await _rm_paths([folder])
            return {"ok": False, "err": "Telegram returned no file", "name": name}
        return {"ok": True, "gid": gid, "name": name, "paths": [str(path)], "cleanup": [folder]}

    return tracker


def _rec_label(link, src=None):
    """Short human name for a saved task (shown in the 'resuming' notice)."""
    try:
        if src is not None:
            return _tg_media(src)[1] or "Telegram file"
        if not link:
            return "torrent file"
        if link.startswith("magnet:"):
            dn = urllib.parse.parse_qs(urllib.parse.urlparse(link).query).get("dn")
            return dn[0] if dn else "magnet " + (qb.magnet_hash(link) or "")[:10]
        path = urllib.parse.unquote(urllib.parse.urlparse(link).path)
        return os.path.basename(path) or link
    except Exception:
        return str(link or "task")[:60]


def _new_rec(m, kind, extract_mode, rename_to, zip_opt, **kw):
    first, uid = _who(m)
    tb = kw.get("torrent_b64")
    if tb:                                    # keep Mongo small: the info-hash is enough for a big .torrent
        try:
            h = qb.torrent_hash(base64.b64decode(tb))
        except Exception:
            h = None
        kw["hash"] = h
        if len(tb) > 300_000 and h:
            kw["torrent_b64"], kw["link"] = None, f"magnet:?xt=urn:btih:{h}"
    return {"id": uuid.uuid4().hex[:12], "kind": kind, "chat_id": m.chat.id, "msg_id": m.id, "uid": uid,
            "first": first, "extract": bool(extract_mode), "rename": rename_to, "zip": zip_opt, **kw}


async def _leech_one(app, m, url, src, extract_mode, rename_to, zip_opt, new_dash=True, rec=None):
    """Start ONE leech task from a link (Aria2) or a Telegram message with a file."""
    if rec is None:
        rec = _new_rec(m, "tg" if src is not None else "url", extract_mode, rename_to, zip_opt,
                       link=url, label=_rec_label(url, src), src_chat=src.chat.id if src is not None else None,
                       src_id=src.id if src is not None else None)
    if src is not None:
        gid = f"tg{src.id}{int(time.time() * 1000) % 10**6:x}"
        return await _run_task(
            app, m, gid, _tg_tracker(app, src), extract_mode,
            mode_tag="#Extract | #Telegram" if extract_mode else "#Leech | #Telegram",
            rename_to=rename_to, engine=f"Telegram · Pyrogram v{_pyro_ver()}", zip_opt=zip_opt, new_dash=new_dash,
            rec=rec)
    try:
        options = {
            "dir": GLOBAL_STATE["DOWNLOAD_DIR"],
            "max-connection-per-server": "4",
            "min-split-size": "1M",
            "split": "4",
            "continue": "true",          # resume a partial file after a crash / restart
        }
        dl = await asyncio.to_thread(ARIA2_API.add_uris, [url], options)
    except Exception as e:
        return await reply_message_async(m, f"Failed to start download: {e}", parse_mode=None)
    await _run_task(
        app, m, dl.gid, _aria_tracker(dl), extract_mode,
        mode_tag="#Extract | #Aria2" if extract_mode else "#Leech | #Aria2",
        rename_to=rename_to, engine=f"Aria2 v{GLOBAL_STATE.get('ARIA_VER', '?')}",
        zip_opt=zip_opt, new_dash=new_dash, rec=rec)


MULTI_MAX = 20


async def leech_handler(app, m: Message):
    if not is_authorized(m):
        return await _deny(m)

    args = list(m.command[1:])
    extract_mode = "-e" in args or m.command[0].lower() in ("unzipleech", "uzl")
    args = [a for a in args if a != "-e"]
    args, multi = _parse_multi(args)
    args, zip_opt = _parse_zip(args)
    args, rename_to = _extract_rename_flag(args)
    r = m.reply_to_message

    # ── multi: /l -i N replying to the first message → it and the next N-1 messages ──
    if multi:
        if not r:
            return await reply_message_async(
                m, "Reply to the FIRST file/link with `/l -i <count>` (e.g. `/l -i 5`).",
                parse_mode=enums.ParseMode.MARKDOWN)
        n = min(multi, MULTI_MAX)
        try:
            got = await app.get_messages(m.chat.id, list(range(r.id, r.id + n)))
        except Exception as e:
            return await reply_message_async(m, f"❌ Could not read the messages: {e}", parse_mode=None)
        items = []
        for x in got if isinstance(got, list) else [got]:
            if not x or getattr(x, "empty", False) or x.id == m.id:
                continue
            media, _ = _tg_media(x)
            if media:
                items.append((None, x))
                continue
            mm = _URL_RE.search(x.text or x.caption or "")
            if mm and not mm.group(1).startswith("magnet:"):
                items.append((mm.group(1), None))
        if not items:
            return await reply_message_async(m, "⚠️ No files or links found in those messages.", parse_mode=None)
        await reply_message_async(
            m, f"📥 Starting <b>{len(items)}</b> task(s)" + (f" (limit {MULTI_MAX})" if multi > MULTI_MAX else ""),
            parse_mode=enums.ParseMode.HTML)
        rn = rename_to if len(items) == 1 else None      # -n only makes sense for one file

        async def go(i, url, src):
            await asyncio.sleep(i * 0.7)                 # stagger so Telegram / aria2 are not hammered
            await _leech_one(app, m, url, src, extract_mode, rn, zip_opt, new_dash=(i == 0))

        await asyncio.gather(*[go(i, u, sm) for i, (u, sm) in enumerate(items)])
        return

    # ── single: link in args > file in reply > link in reply ──
    url = args[0] if args else None
    src = None
    if not url:
        media, mname = _tg_media(r)
        if media:
            if mname.lower().endswith(".torrent"):
                return await reply_message_async(m, "That is a .torrent — use `/qb` (or `/aria`) on it.",
                                                 parse_mode=enums.ParseMode.MARKDOWN)
            src = r
        else:
            url = _link_from_reply(m)

    if not url and src is None:
        return await reply_message_async(
            m,
            "Usage:\n"
            "`/l <direct_url>`             — Leech and upload\n"
            "`/l <direct_url> -e`          — Leech, extract, then upload all files\n"
            "`/l <direct_url> -z [pass]`   — Leech, pack into zip (or password .7z), upload\n"
            "`/l <direct_url> -n <name>`   — Leech and rename before upload\n"
            "Reply to a message with a link OR a Telegram file with `/l`.\n"
            "`/l -i 5` replying to the first file/link — leech that message and the next 4.",
            parse_mode=enums.ParseMode.MARKDOWN
        )

    await _leech_one(app, m, url, src, extract_mode, rename_to, zip_opt)


# ----- Aria2: /ql (magnet / .torrent) -----

async def _download_torrent_doc(app, replied):
    """If `replied` is a .torrent document, download it and return its local path."""
    if not (replied and replied.document):
        return None
    fname = (replied.document.file_name or "").lower()
    if not (fname.endswith(".torrent") or replied.document.mime_type == "application/x-bittorrent"):
        return None
    target = os.path.join(GLOBAL_STATE["DOWNLOAD_DIR"], f"tor_{replied.document.file_unique_id}.torrent")
    os.makedirs(os.path.dirname(target), exist_ok=True)   # dir may be wiped by a cleanup
    last = None
    for _ in range(3):
        try:
            return await app.download_media(replied, file_name=target)
        except Exception as e:
            last = e
            os.makedirs(os.path.dirname(target), exist_ok=True)
            await asyncio.sleep(2)
    raise last


async def ql_handler(app, m: Message):
    if not is_authorized(m):
        return await _deny(m)

    args = list(m.command[1:])
    extract_mode = "-e" in args
    args = [a for a in args if a != "-e"]
    args, zip_opt = _parse_zip(args)
    args, rename_to = _extract_rename_flag(args)
    magnet_uri = args[0] if args else _link_from_reply(m)

    torrent_path = None
    try:
        torrent_path = await _download_torrent_doc(app, m.reply_to_message)
    except Exception as e:
        return await reply_message_async(m, f"❌ Failed to fetch .torrent file: {e}", parse_mode=None)

    if not torrent_path and not magnet_uri:
        return await reply_message_async(
            m,
            "Usage:\n"
            "`/aria <magnet_link>`          — Leech a magnet link (Aria2)\n"
            "`/aria <magnet_link> -e`       — Leech magnet, extract, then upload\n"
            "`/aria <magnet_link> -n <name>` — Leech magnet and rename before upload\n"
            "Reply to a `.torrent` file with `/aria` to leech it\n"
            "Want qBittorrent instead? Use `/ql`.",
            parse_mode=enums.ParseMode.MARKDOWN
        )

    if not torrent_path and not magnet_uri.startswith("magnet:"):
        return await reply_message_async(m, "❌ Not a valid magnet link (must start with `magnet:`).",
                                         parse_mode=enums.ParseMode.MARKDOWN)

    await _aria_torrent_one(app, m, magnet_uri, torrent_path, extract_mode, rename_to, zip_opt)


async def _aria_torrent_one(app, m, magnet_uri, torrent_path, extract_mode, rename_to, zip_opt, rec=None):
    """Aria2 magnet / .torrent task (shared by /aria and the resume-after-restart path)."""
    if rec is None:
        tb = None
        if torrent_path:
            try:
                tb = base64.b64encode(await asyncio.to_thread(Path(torrent_path).read_bytes)).decode()
            except Exception:
                tb = None
        rec = _new_rec(m, "aria", extract_mode, rename_to, zip_opt, link=magnet_uri, torrent_b64=tb,
                       label=_rec_label(magnet_uri))
    options = {
        "dir": GLOBAL_STATE["DOWNLOAD_DIR"],
        "max-connection-per-server": "4",
        "seed-time": "0",
        "bt-stop-timeout": "600",
        "bt-tracker": trackers.csv(),
        "bt-tracker-connect-timeout": "10",
        "bt-tracker-timeout": "10",
        "enable-dht": "true",
        "enable-peer-exchange": "true",
        "bt-max-peers": "200",
        "bt-request-peer-speed-limit": "50M",
        "continue": "true",
        "check-integrity": "true",       # verify what is already on disk, then continue
    }
    try:
        if torrent_path:
            dl = await asyncio.to_thread(ARIA2_API.add_torrent, torrent_path, options=options)
        else:
            dl = await asyncio.to_thread(ARIA2_API.add_magnet, magnet_uri, options=options)
    except Exception as e:
        if torrent_path:
            await asyncio.to_thread(_rm_path, torrent_path)
        return await reply_message_async(m, f"Failed to start torrent/magnet download: {e}", parse_mode=None)

    await _run_task(
        app, m, dl.gid, _aria_tracker(dl, extra_cleanup=[torrent_path] if torrent_path else []),
        extract_mode,
        mode_tag="#Extract | #Torrent" if extract_mode else "#Leech | #Magnet",
        rename_to=rename_to, engine=f"Aria2 v{GLOBAL_STATE.get('ARIA_VER', '?')}", zip_opt=zip_opt, rec=rec
    )


# ----- qBittorrent: /qb -----

async def _qb_one(app, m, source, torrent_bytes, extract_mode, rename_to, zip_opt, new_dash=True, rec=None):
    """Start ONE qBittorrent task from a magnet / .torrent URL (source) or raw .torrent bytes."""
    if rec is None:
        rec = _new_rec(m, "qb", extract_mode, rename_to, zip_opt, link=source, label=_rec_label(source),
                       torrent_b64=base64.b64encode(torrent_bytes).decode() if torrent_bytes else None)
    if torrent_bytes is not None and qb.torrent_hash(torrent_bytes) is None:
        return await reply_message_async(m, "❌ That file is not a valid .torrent.", parse_mode=None)

    tag = f"ldm{int(time.time() * 1000) % 10**10}"
    src = torrent_bytes if torrent_bytes is not None else source
    try:
        if not await qb.alive():                      # qBit down? give the supervisor a moment to restart it
            await qb.wait_ready(90)
        h = await qb.add(src, tag)
    except Exception as e:
        return await reply_message_async(
            m, f"❌ qBittorrent is down and did not come back in time: {e}\n"
               "It is usually killed for lack of RAM. The bot restarts it by itself - send the torrent again in a minute, "
               "and lower the number of parallel torrents (QBIT_MAX_ACTIVE) if this repeats.",
            parse_mode=None)

    gid = f"qb{h[:12]}"
    if gid in GLOBAL_STATE["ACTIVE"]:
        await qb.remove(h, False)   # same torrent already running here; don't double track
        return await reply_message_async(m, "⚠️ That torrent is already being leeched.", parse_mode=None)

    await _run_task(
        app, m, gid, _qbit_tracker(h, src), extract_mode,
        mode_tag="#Extract | #qBit" if extract_mode else "#Leech | #qBit",
        rename_to=rename_to, engine=f"qBittorrent v{qb.version()}", extra_state={"engine_id": "qbit", "hash": h},
        zip_opt=zip_opt, new_dash=new_dash, rec=rec
    )


async def _torrent_bytes_from(app, msg):
    """Bytes of a .torrent document in `msg`, else None. Temp file is removed."""
    tpath = await _download_torrent_doc(app, msg)
    if not tpath:
        return None
    try:
        return await asyncio.to_thread(Path(tpath).read_bytes)
    finally:
        await asyncio.to_thread(_rm_path, tpath)


async def qb_handler(app, m: Message):
    if not is_authorized(m):
        return await _deny(m)
    if not qb.QBIT_AVAILABLE:
        return await reply_message_async(m, "❌ `aioqbt` is not installed (`pip install aioqbt`).",
                                         parse_mode=enums.ParseMode.MARKDOWN)

    args = list(m.command[1:])
    extract_mode = "-e" in args or m.command[0].lower() in ("qbunzipleech", "quzl")
    args = [a for a in args if a != "-e"]
    args, multi = _parse_multi(args)
    args, zip_opt = _parse_zip(args)
    args, rename_to = _extract_rename_flag(args)
    r = m.reply_to_message

    # ── multi: /ql -i N replying to the first magnet/.torrent → it and the next N-1 messages ──
    if multi:
        if not r:
            return await reply_message_async(
                m, "Reply to the FIRST magnet / .torrent with `/ql -i <count>` (e.g. `/ql -i 5`).",
                parse_mode=enums.ParseMode.MARKDOWN)
        n = min(multi, MULTI_MAX)
        try:
            got = await app.get_messages(m.chat.id, list(range(r.id, r.id + n)))
        except Exception as e:
            return await reply_message_async(m, f"❌ Could not read the messages: {e}", parse_mode=None)
        items = []   # (source_link, torrent_msg)
        for x in got if isinstance(got, list) else [got]:
            if not x or getattr(x, "empty", False) or x.id == m.id:
                continue
            d = getattr(x, "document", None)
            if d and ((d.file_name or "").lower().endswith(".torrent") or d.mime_type == "application/x-bittorrent"):
                items.append((None, x))
                continue
            mm = _URL_RE.search(x.text or x.caption or "")
            if mm:
                items.append((mm.group(1), None))
        if not items:
            return await reply_message_async(m, "⚠️ No magnets or .torrent files found in those messages.",
                                             parse_mode=None)
        await reply_message_async(
            m, f"📥 Starting <b>{len(items)}</b> torrent(s)" + (f" (limit {MULTI_MAX})" if multi > MULTI_MAX else ""),
            parse_mode=enums.ParseMode.HTML)
        rn = rename_to if len(items) == 1 else None      # -n only makes sense for one torrent

        async def go(i, link, tmsg):
            await asyncio.sleep(i * 1.0)                 # stagger so qBit / Telegram are not hammered
            data = None
            if tmsg is not None:
                try:
                    data = await _torrent_bytes_from(app, tmsg)
                except Exception as e:
                    return await reply_message_async(m, f"❌ Failed to fetch .torrent file: {e}", parse_mode=None)
                if data is None:
                    return
            try:
                await _qb_one(app, m, link, data, extract_mode, rn, zip_opt, new_dash=(i == 0))
            except Exception as e:
                print(f"❌ /ql multi item {i} crashed: {e!r}")
                await reply_message_async(m, f"❌ Task {i + 1} failed: {e}", parse_mode=None)

        await asyncio.gather(*[go(i, lk, tm) for i, (lk, tm) in enumerate(items)])
        return

    # ── single: link in args > .torrent in reply > link in reply ──
    source = args[0] if args else _link_from_reply(m)

    torrent_bytes = None
    try:
        torrent_bytes = await _torrent_bytes_from(app, r)
    except Exception as e:
        return await reply_message_async(m, f"❌ Failed to fetch .torrent file: {e}", parse_mode=None)

    if torrent_bytes is None and not source:
        return await reply_message_async(
            m,
            "Usage (qBittorrent engine):\n"
            "`/qb <magnet>`             — Leech a magnet\n"
            "`/qb <.torrent URL>`       — Leech from a torrent link\n"
            "`/qb <magnet> -e`          — Leech, extract, then upload\n"
            "`/qb <magnet> -n <name>`   — Leech and rename (single-file torrents)\n"
            "Reply to a `.torrent` file (or a message with a link) with `/qb`.\n"
            "`/ql -i 5` replying to the first magnet/.torrent — leech it and the next 4.",
            parse_mode=enums.ParseMode.MARKDOWN
        )

    if torrent_bytes is None and not (source.startswith("magnet:") or source.startswith(("http://", "https://"))):
        return await reply_message_async(m, "❌ Give a `magnet:` link, a `.torrent` URL, or reply to a `.torrent` file.",
                                         parse_mode=enums.ParseMode.MARKDOWN)

    await _qb_one(app, m, source, torrent_bytes, extract_mode, rename_to, zip_opt)


# ================= TASK PIPELINE =================
# Every engine supplies a *tracker* coroutine: it polls its engine, keeps the
# dashboard entry fresh, and returns a result dict:
#   {"ok": True,  "gid": str, "name": str, "paths": [files], "cleanup": [paths]}
#   {"ok": False, "err": "...", "name": str}      failure
#   {"cancelled": True}                            user cancelled (tracker already cleaned up)
# The shared tail (_after_download) renames / extracts / uploads / cleans up.

def _rekey(old, new):
    if old != new and old in GLOBAL_STATE["ACTIVE"]:
        GLOBAL_STATE["ACTIVE"][new] = GLOBAL_STATE["ACTIVE"].pop(old)


def _aria_tracker(dl, extra_cleanup=()):
    async def tracker(entry, gid):
        nonlocal dl
        fails = 0
        disk_checked = False
        while True:
            if entry["cancel"]:
                try:
                    await asyncio.to_thread(dl.update)
                    paths = [str(f.path) for f in dl.files if f.path]
                except Exception:
                    paths = []
                try:
                    await asyncio.to_thread(ARIA2_API.remove, [dl], force=True, files=True)
                except Exception as e:
                    print(f"Aria2 remove failed for {gid}: {e}")
                await _rm_paths(paths + [p + ".aria2" for p in paths] + list(extra_cleanup))
                return {"cancelled": True}

            try:
                await asyncio.to_thread(dl.update)
                fails = 0
            except Exception as e:
                fails += 1
                if fails >= 5:
                    return {"ok": False, "err": f"aria2 RPC error: {e}", "name": entry.get("name", "?")}
                await asyncio.sleep(2)
                continue

            # Magnet metadata finished → aria2 spawns a NEW gid for the real download.
            followed = dl.followed_by_ids
            if dl.is_complete and followed:
                new_gid = followed[0]
                dl = await asyncio.to_thread(ARIA2_API.get_download, new_gid)
                _rekey(gid, new_gid)
                gid = new_gid
                continue

            if dl.has_failed:
                return {"ok": False, "err": dl.error_message or "aria2 error", "name": dl.name}
            if dl.is_removed:
                return {"ok": False, "err": "download was removed from aria2", "name": dl.name}
            if dl.is_complete:
                break

            entry["name"] = dl.name
            entry["progress"] = {"done": dl.completed_length, "total": dl.total_length, "speed": dl.download_speed}
            if dl.bittorrent and dl.connections is not None:
                entry["extra"] = f"🌱 <b>Seeders :</b> {dl.num_seeders} · 🔗 <b>Conn :</b> {dl.connections}"
            if not disk_checked and dl.total_length > 0:
                disk_checked = True
                if not _enough_disk(dl.total_length - dl.completed_length):
                    entry["cancel"] = True
                    entry["fail_reason"] = f"Not enough disk space for {format_size(dl.total_length)}"
            await asyncio.sleep(2)

        # complete
        files = [f for f in dl.files if f.selected and f.path and "[METADATA]" not in str(f.path)]
        paths = [str(f.path) for f in files]
        cleanup = [p + ".aria2" for p in paths] + list(extra_cleanup)
        root = os.path.join(str(dl.dir), dl.name)
        if len(paths) > 1 and os.path.isdir(root):
            cleanup.append(root)           # multi-file torrent folder
        return {"ok": True, "gid": gid, "name": dl.name, "paths": paths, "cleanup": cleanup}

    return tracker


def _qbit_tracker(h, source=None):
    async def tracker(entry, gid):
        nonlocal h
        fails = 0
        readds = 0
        meta_since = None
        disk_checked = False
        last_done, last_move, last_reann = -1, time.time(), 0
        while True:
            if entry["cancel"]:
                try:
                    await qb.remove(h, True)
                except Exception as e:
                    print(f"qBit remove failed for {h}: {e}")
                return {"cancelled": True}

            try:
                t = await qb.info(h)
                fails = 0 if t else fails + 1
            except Exception as e:
                t = None
                fails += 1
                print(f"qBit poll error: {e}")
            if t is None:
                if fails >= 5:
                    # qBit died (OOM kill?) or lost the torrent: wait for the supervisor to bring qBit
                    # back, then put the torrent back (files already on disk are rechecked, not re-downloaded)
                    if source is not None and readds < 3:
                        entry["status"] = "Waiting for qBittorrent…"
                        if await qb.wait_ready(150):
                            try:
                                t2 = await qb.info(h)
                            except Exception:
                                t2 = None
                            if t2 is None:
                                try:
                                    h = await qb.add(source, f"ldm{int(time.time() * 1000) % 10**10}")
                                    readds += 1
                                    print(f"♻️ qBit: torrent re-added after qBit restart ({readds}/3)")
                                except Exception as e:
                                    print(f"qBit re-add failed: {e!r}")
                                    readds += 1
                            fails = 0
                            await asyncio.sleep(2)
                            continue
                    return {"ok": False, "err": "qBittorrent stopped (probably out of RAM) and the torrent could not be restored - send it again",
                            "name": entry.get("name", "?")}
                await asyncio.sleep(2)
                continue

            state = str(getattr(t.state, "value", t.state))
            entry["name"] = t.name
            entry["status"] = qb.state_text(t.state)
            entry["progress"] = {"done": int(t.size * t.progress), "total": t.size, "speed": t.dlspeed}
            entry["extra"] = f"🌱 <b>Seeders :</b> {t.num_seeds} · 🧲 <b>Leechers :</b> {t.num_leechs}"

            if qb.is_error(t):
                try:
                    await qb.remove(h, True)
                except Exception:
                    pass
                return {"ok": False, "err": f"qBittorrent state: {state}", "name": t.name}

            if qb.is_done(t):
                break

            # magnet that never resolves metadata → give up after 10 min (same as aria2 bt-stop-timeout)
            if state == "metaDL":
                meta_since = meta_since or time.time()
                if time.time() - meta_since > 600:
                    try:
                        await qb.remove(h, True)
                    except Exception:
                        pass
                    return {"ok": False, "err": "no metadata after 10 min (dead magnet?)", "name": t.name}
            else:
                meta_since = None

            # stall watchdog: no new bytes for a while -> re-announce, then give up
            done_now = int(t.size * t.progress)
            now = time.time()
            # waiting in qBit's queue (or checking/allocating) is NOT a stall: only the
            # time spent actually trying to download counts
            waiting = state in ("queuedDL", "checkingDL", "checkingResumeData", "allocating", "moving",
                                "pausedDL", "stoppedDL", "queuedUP", "checkingUP")
            if done_now != last_done or state == "metaDL" or waiting:
                last_done, last_move = done_now, now
            else:
                idle = now - last_move
                if idle > 300 and now - last_reann > 300:
                    last_reann = now
                    await qb.reannounce(h)
                if config.QBIT_STALL_TIMEOUT and idle > config.QBIT_STALL_TIMEOUT:
                    try:
                        await qb.remove(h, True)
                    except Exception:
                        pass
                    return {"ok": False, "err": f"stalled, no progress for {int(idle // 60)} min", "name": t.name}

            if not disk_checked and t.size > 0:
                disk_checked = True
                if not _enough_disk(t.size - int(t.size * t.progress)):
                    entry["cancel"] = True
                    entry["fail_reason"] = f"Not enough disk space for {format_size(t.size)}"
            await asyncio.sleep(2)

        # complete → grab the file list, then drop the torrent from qBit (stops seeding,
        # frees RAM) but KEEP the files; we own them from here.
        fl = await qb.files(h)
        save_path = str(t.save_path)
        paths = [os.path.join(save_path, f.name) for f in fl if int(f.priority) != 0]
        cleanup = []
        if fl and "/" in fl[0].name:
            cleanup.append(os.path.join(save_path, fl[0].name.split("/")[0]))
        try:
            await qb.remove(h, False)
        except Exception as e:
            print(f"qBit remove (keep files) failed: {e}")
        return {"ok": True, "gid": gid, "name": t.name, "paths": paths, "cleanup": cleanup}

    return tracker


async def _run_task(app, m, gid, tracker, extract_mode, mode_tag, rename_to, engine, extra_state=None,
                    zip_opt=None, new_dash=True, rec=None):
    """Runs one task. `rec` (taskstore record) is kept while it runs, so a crash / OOM / restart
    leaves it behind and the bot resumes it on the next start."""
    if rec:
        try:
            await taskstore.add(rec)
        except Exception as e:
            print(f"⚠️ taskstore add failed: {e!r}")
    try:
        await _run_task_inner(app, m, gid, tracker, extract_mode, mode_tag, rename_to, engine, extra_state,
                              zip_opt, new_dash)
    except asyncio.CancelledError:
        raise                                   # bot is shutting down: keep the record -> resumes next start
    except Exception as e:
        print(f"❌ task crashed: {e!r}")
    if rec:                                     # finished (done / failed / cancelled): forget it
        try:
            await taskstore.remove(rec["id"])
        except Exception as e:
            print(f"⚠️ taskstore remove failed: {e!r}")


async def _run_task_inner(app, m, gid, tracker, extract_mode, mode_tag, rename_to, engine, extra_state=None,
                          zip_opt=None, new_dash=True):
    GLOBAL_STATE["DOWNLOAD_COUNTER"] += 1
    start_time = time.time()
    first, uid = _who(m)

    await _ensure_dashboard(app, m.chat.id, force_new=new_dash)

    entry = {
        "cancel": False, "kind": "⬇️ DL", "name": "Fetching info...", "status": "Download",
        "engine": engine, "progress": {"done": 0, "total": 0, "speed": 0},
        "start_time": start_time, "root_start": start_time, "chat_id": m.chat.id,
        "user_first": first, "user_id": uid, "mode_tag": mode_tag,
    }
    entry.update(extra_state or {})
    GLOBAL_STATE["ACTIVE"][gid] = entry
    GLOBAL_STATE["DOWNLOAD_COUNT"] += 1

    res = {"ok": False, "err": "unknown error", "name": "?"}
    try:
        res = await tracker(entry, gid)
    except Exception as e:
        print(f"❌ tracker crashed: {e!r}")
        res = {"ok": False, "err": f"internal error: {e}", "name": entry.get("name", "?")}
    finally:
        GLOBAL_STATE["DOWNLOAD_COUNT"] -= 1
        # tracker may have re-keyed the entry (aria2 magnet handoff)
        for k in [k for k, v in GLOBAL_STATE["ACTIVE"].items() if v is entry]:
            GLOBAL_STATE["ACTIVE"].pop(k, None)

    if res.get("cancelled"):
        reason = entry.get("fail_reason")
        text = f"🛑 {reason}" if reason else "🛑 Download cancelled."
        return await reply_message_async(m, text, parse_mode=None)

    if not res.get("ok"):
        reason = entry.get("fail_reason") or res.get("err", "unknown")
        return await reply_message_async(
            m, f"❌ Download <b>{_html.escape(str(res.get('name', '?')))}</b> failed.\n"
               f"Reason: {_html.escape(str(reason))}",
            parse_mode=enums.ParseMode.HTML
        )

    try:
        await _after_download(app, m, res["gid"], res["paths"], res["cleanup"], extract_mode,
                              mode_tag, rename_to, res["name"], start_time, zip_opt)
    except Exception as e:
        print(f"❌ post-download crashed: {e!r}")
        await _rm_paths(res.get("cleanup", []) + res.get("paths", []))
        await reply_message_async(m, f"❌ Post-processing failed: {e}", parse_mode=None)


def _pack_archive(paths, out_path, password, entry):
    """Blocking. password None-safe: '' -> plain .zip (stored, fast), 'x' -> AES-256 .7z.
    Updates entry['progress']; raises nothing (returns (ok, error))."""
    import zipfile
    sizes = []
    for p in paths:
        try:
            sizes.append(os.path.getsize(p))
        except OSError:
            sizes.append(0)
    total = max(sum(sizes), 1)
    try:
        base = os.path.commonpath([os.path.dirname(p) for p in paths])
    except ValueError:
        base = os.path.dirname(paths[0])
    names = [os.path.relpath(p, base).replace(os.sep, "/") for p in paths]
    t0 = time.time()
    done = 0

    def tick(n):
        nonlocal done
        done += n
        if entry.get("cancel"):
            raise Exception("Archive cancelled by user.")
        el = time.time() - t0
        entry["progress"] = {"done": done, "total": total, "speed": done / el if el > 0 else 0}

    try:
        if password:
            import py7zr
            filters = [{"id": py7zr.FILTER_COPY}, {"id": py7zr.FILTER_CRYPTO_AES256_SHA256}]
            with py7zr.SevenZipFile(out_path, "w", password=password, filters=filters) as arc:
                for p, nm, sz in zip(paths, names, sizes):
                    arc.write(p, nm)
                    tick(sz)
        else:
            with zipfile.ZipFile(out_path, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                for p, nm in zip(paths, names):
                    zi = zipfile.ZipInfo.from_file(p, nm)
                    zi.compress_type = zipfile.ZIP_STORED
                    with open(p, "rb") as src, zf.open(zi, "w", force_zip64=True) as dst:
                        while True:
                            chunk = src.read(8 * 1024 * 1024)
                            if not chunk:
                                break
                            dst.write(chunk)
                            tick(len(chunk))
        return True, ""
    except Exception as e:
        _rm_path(out_path)
        return False, str(e) or e.__class__.__name__


async def _after_download(app, m, gid, paths, cleanup, extract_mode, mode_tag, rename_to, dl_name, start_time,
                          zip_opt=None):
    first, uid = _who(m)
    uprefs = await us.get(uid)
    target_chat = uprefs["dump"] or config.LEECH_DUMP or m.chat.id
    # dump set -> files go to the dump chat AND are copied to the user's PM with the bot
    pm_chat = uid if (us.pm_enabled(uprefs) and uid and target_chat != m.chat.id and target_chat != uid) else None
    notes = []
    cleanup = list(cleanup)

    # ── 1. validate downloaded files ───────────────────────────────────────
    files = []
    for p in paths:
        try:
            if os.path.isfile(p) and os.path.getsize(p) > 0:
                files.append(p)
        except OSError:
            pass
    if not files:
        await _rm_paths(cleanup + paths)
        return await reply_message_async(m, "❌ Download complete but no usable files (missing or empty).",
                                         parse_mode=None)

    # ── 2. rename: -n wins for a single file (no rules, like Leechv2); else site-tag
    #       cleanup + Leechv2 name-swap / prefix / suffix rules ──────────────────
    prefs = await us.get(uid)
    renamed = []
    for p in files:
        original = os.path.basename(p)
        if rename_to and len(files) == 1 and zip_opt is None:
            _, orig_ext = os.path.splitext(original)
            _, new_ext = os.path.splitext(rename_to)
            new_name = rename_to if new_ext else f"{rename_to}{orig_ext}"
        else:
            new_name = clean_filename(original)
            if has_rules(prefs):
                new_name = format_filename(new_name, prefs)
        new_name = new_name.replace("/", "_")
        if new_name != original:
            dest = os.path.join(os.path.dirname(p), new_name)
            if not os.path.exists(dest):
                try:
                    os.rename(p, dest)
                    p = dest
                except OSError:
                    pass
        renamed.append(p)
    files = renamed

    # ── 3. extract (-e): archives are unpacked, other files pass through ────
    jobs = []
    fresh = set()   # files that came out of an archive -> still need the name rules
    if extract_mode:
        for i, p in enumerate(files, 1):
            if not p.lower().endswith(ARCHIVE_EXTS):
                jobs.append(p)
                continue
            name = os.path.basename(p)
            extract_dir = os.path.join(GLOBAL_STATE["DOWNLOAD_DIR"], f"extracted_{gid}_{i}")
            os.makedirs(extract_dir, exist_ok=True)
            cleanup.append(extract_dir)
            ex_key = f"{gid}_x{i}"
            GLOBAL_STATE["ACTIVE"][ex_key] = {
                "cancel": False, "chat_id": m.chat.id, "name": name, "kind": "🗜️ EX",
                "progress": {"done": 0, "total": 1, "speed": 0}, "start_time": time.time(), "root_start": start_time,
                "user_first": first, "user_id": uid, "mode_tag": mode_tag,
                "status": "Extract", "engine": "pExtract v2",
            }
            await _ensure_dashboard(app, m.chat.id)
            ok, msg_text = await extract_file(
                p, extract_dir, None, name, 0, first, uid, asyncio.get_running_loop(), progress_gid=ex_key
            )
            was_cancelled = GLOBAL_STATE["ACTIVE"].get(ex_key, {}).get("cancel", False)
            GLOBAL_STATE["ACTIVE"].pop(ex_key, None)
            await asyncio.to_thread(_rm_path, p)       # archive no longer needed
            if not ok:
                await asyncio.to_thread(_rm_path, extract_dir)
                if not was_cancelled:
                    await reply_message_async(
                        m, f"❌ <b>Extraction failed</b> for <code>{_html.escape(name)}</code>:\n"
                           f"<code>{_html.escape(msg_text)}</code>", parse_mode=enums.ParseMode.HTML)
                continue
            for root, _, fnames in os.walk(extract_dir):
                for fname in sorted(fnames):
                    jobs.append(os.path.join(root, fname))
                    fresh.add(jobs[-1])
    else:
        jobs = files

    # ── 3b. zip (-z [password]): pack everything into ONE archive ───────────
    if zip_opt is not None and jobs:
        stem = os.path.splitext(rename_to)[0] if rename_to else (
            os.path.splitext(dl_name)[0] if dl_name and dl_name != "?" else os.path.splitext(os.path.basename(jobs[0]))[0])
        stem = (stem or "archive").replace("/", "_")
        zdir = os.path.join(GLOBAL_STATE["DOWNLOAD_DIR"], f"zip_{gid}")
        os.makedirs(zdir, exist_ok=True)
        cleanup.append(zdir)
        out_path = os.path.join(zdir, stem + (".7z" if zip_opt else ".zip"))
        z_key = f"{gid}_z"
        GLOBAL_STATE["ACTIVE"][z_key] = {
            "cancel": False, "chat_id": m.chat.id, "name": os.path.basename(out_path), "kind": "🗜️ ZIP",
            "progress": {"done": 0, "total": 1, "speed": 0}, "start_time": time.time(), "root_start": start_time,
            "user_first": first, "user_id": uid, "mode_tag": mode_tag,
            "status": "Archive", "engine": "py7zr (AES)" if zip_opt else "zipfile",
        }
        await _ensure_dashboard(app, m.chat.id)
        ok, zerr = await asyncio.to_thread(_pack_archive, jobs, out_path, zip_opt, GLOBAL_STATE["ACTIVE"][z_key])
        was_cancelled = GLOBAL_STATE["ACTIVE"].get(z_key, {}).get("cancel", False)
        GLOBAL_STATE["ACTIVE"].pop(z_key, None)
        if not ok:
            await _rm_paths(cleanup + jobs)
            if not was_cancelled:
                await reply_message_async(m, f"❌ <b>Archive failed:</b> <code>{_html.escape(zerr)}</code>",
                                          parse_mode=enums.ParseMode.HTML)
            return
        await _rm_paths(jobs)                          # sources no longer needed, frees disk
        jobs = [out_path]
        fresh = set() if rename_to else {out_path}

    if not jobs:
        await _rm_paths(cleanup)
        return await reply_message_async(m, "⚠️ Nothing to upload (extraction produced no files).", parse_mode=None)

    # ── 4. queue uploads; semaphore caps real concurrency ──────────────────
    await _ensure_dashboard(app, m.chat.id)
    upload_jobs = []
    for idx, p in enumerate(jobs, 1):
        original = os.path.basename(p)
        name = original
        if p in fresh:
            name = clean_filename(original)
            if has_rules(prefs):
                name = format_filename(name, prefs)
        if name != original:
            dest = os.path.join(os.path.dirname(p), name)
            if not os.path.exists(dest):
                try:
                    os.rename(p, dest)
                    p = dest
                except OSError:
                    name = original
            else:
                name = original
        size = os.path.getsize(p)
        sub = f"{gid}_u{idx}"
        GLOBAL_STATE["ACTIVE"][sub] = {
            "cancel": False, "file_path": p, "name": name, "kind": "⬆️ UL",
            "queued": idx > 1, "file_no": idx, "file_count": len(jobs),
            "progress": {"done": 0, "total": size, "speed": 0},
            "base_gid": gid, "cleanup": cleanup,
            "chat_id": m.chat.id, "start_time": time.time(), "root_start": start_time,
            "user_first": first, "user_id": uid, "mode_tag": mode_tag,
            "status": "Upload", "engine": f"{GLOBAL_STATE.get('ENGINE_NAME', 'Pyrogram')} v{_pyro_ver()}",
        }
        upload_jobs.append((p, name, size, sub))

    # one file at a time per task (like Leechv2); other tasks upload in parallel with this one
    results = []
    for p, name, size, sub in upload_jobs:
        results.append(await upload_file(app, target_chat, p, name, size, sub, pm_chat, notes))

    # ── 5. cleanup + completion report ─────────────────────────────────────
    await _rm_paths(cleanup)

    ok_count = sum(1 for ok, _ in results if ok)
    cancelled = any(err == "cancelled" for ok, err in results if not ok)
    if cancelled:
        return   # cancel handler already told the user

    total_size = sum(j[2] for j in upload_jobs)
    elapsed = time_fmt(time.time() - start_time)
    out_mode, in_mode = _split_mode(mode_tag)
    lines = [
        f"<blockquote><b><i>{_html.escape(dl_name)}</i></b></blockquote>",
        "",
        f"┌ <b>Task Size:</b> {format_size(total_size)}",
        f"├ <b>Time Taken:</b> {elapsed}",
        f"├ <b>In Mode:</b> {_html.escape(in_mode)}",
        f"├ <b>Out Mode:</b> {_html.escape(out_mode)}",
        f"├ <b>Total Files:</b> {ok_count}" + ("" if ok_count == len(results) else f"/{len(results)}"),
        f"└ <b>Task By:</b> {_mention(first, uid)}",
    ]
    if ok_count != len(results):
        lines.insert(0, "⚠️ <b>Finished with errors</b>")
    for note in notes:
        lines.append("")
        lines.append(f"⚠️ {_html.escape(note)}")
    fails = [(job[1], err) for job, (ok, err) in zip(upload_jobs, results) if not ok]
    if fails:
        lines.append("")
        lines.append("<b>Failed:</b>")
        for fname, err in fails[:8]:
            lines.append(f"• <code>{_html.escape(fname)}</code> — {_html.escape(err[:120])}")
    await reply_message_async(m, "\n".join(lines), parse_mode=enums.ParseMode.HTML)


# ================= CANCEL =================

async def _cancel_task(task_id, uid):
    """Cancel one task by id. Returns the reply text."""
    info = GLOBAL_STATE["ACTIVE"].get(task_id)
    if not info:
        return f"Task <b>{_html.escape(task_id)}</b> not found or already complete."
    if not (_is_owner(uid) or info.get("user_id") == uid):
        return "⛔ That task belongs to someone else."

    info["cancel"] = True
    base = info.get("base_gid")

    if "file_path" in info:   # ── upload (one of possibly many siblings) ──
        sibs = [k for k, v in list(GLOBAL_STATE["ACTIVE"].items()) if base and v.get("base_gid") == base] or [task_id]
        doomed = list(info.get("cleanup") or [])
        for k in sibs:
            v = GLOBAL_STATE["ACTIVE"].get(k)
            if v:
                v["cancel"] = True
                doomed.append(v.get("file_path"))
        await _rm_paths(doomed)
        return f"🛑 Upload <b>{_html.escape(info['name'])}</b> stopped; files deleted."

    if info.get("kind") == "🗜️ EX":
        return f"🛑 Cancelling extraction of <b>{_html.escape(info['name'])}</b>…"

    if info.get("kind") == "🗜️ ZIP":
        return f"🛑 Cancelling archive <b>{_html.escape(info['name'])}</b>…"

    # ── download: the engine tracker sees the flag and cleans up itself ──
    return f"🛑 Cancelling download <b>{_html.escape(str(info.get('name', task_id)))}</b>…"


async def cancel_handler(_, m: Message):
    if not is_authorized(m):
        return await _deny(m)
    token = ((m.text or "").split() or [""])[0].split("@")[0]       # drop args and @botname
    mt = _re.match(r"^/(?:cancel|c)\d*_(\S+)", token)               # /c_gid  /cancel_gid  /cancel3_gid
    if not mt:
        return
    task_id = mt.group(1)
    _, uid = _who(m)
    await reply_message_async(m, await _cancel_task(task_id, uid), parse_mode=enums.ParseMode.HTML)


async def cancelall_handler(_, m: Message):
    _, uid = _who(m)
    if not _is_owner(uid):
        return await reply_message_async(m, "⛔ Owner only.", parse_mode=None)
    ids = list(GLOBAL_STATE["ACTIVE"].keys())
    done = 0
    for tid in ids:
        if tid in GLOBAL_STATE["ACTIVE"] and "file_path" not in GLOBAL_STATE["ACTIVE"][tid]:
            await _cancel_task(tid, uid)
            done += 1
    # uploads last (their cancel also wipes sibling files)
    for tid in ids:
        if tid in GLOBAL_STATE["ACTIVE"] and "file_path" in GLOBAL_STATE["ACTIVE"][tid]:
            await _cancel_task(tid, uid)
            done += 1
    await reply_message_async(m, f"🛑 Cancel signal sent to {done} task(s).", parse_mode=None)


async def status_handler(app, m: Message):
    """/status spawns a fresh auto-refreshing dashboard message."""
    if not is_authorized(m):
        return await _deny(m)
    await _ensure_dashboard(app, m.chat.id, force_new=True)


async def status_callback_handler(app, cq: CallbackQuery):
    await cq.answer()


# ================= DASHBOARD (WZML-X style) =================
# One single message per chat, auto-refreshing, paginated. Stops refreshing by
# itself once nothing is active (no endless edits / `top` spawns while idle).

DASH_PAGE_SIZE        = 4   # Leechv2 STATUS_LIMIT (4 keeps the message under Telegram's 4096 chars)
DASH_REFRESH_INTERVAL = 8   # seconds (lower = Telegram edit FloodWait in groups)
DASH_IDLE_STOP        = 3   # empty refreshes in a row before the loop parks itself


def _pyro_ver():
    try:
        import pyrogram
        return pyrogram.__version__
    except Exception:
        return "?"


def leech_bar(pct):
    """Dashboard bar: ▰▰▰▱▱... 12 cells."""
    p = min(max(float(pct or 0), 0), 100)
    full = int(p / 100 * 12)
    return "▰" * full + "▱" * (12 - full)


def _dashboard_tasks(chat_id):
    """Snapshot of all active DL / EX / UL tasks for this chat (insertion order)."""
    tasks = []
    for gid, info in list(GLOBAL_STATE["ACTIVE"].items()):
        if info.get("chat_id") != chat_id or "kind" not in info or info.get("queued"):
            continue
        prog = info.get("progress") or {}
        kind = info["kind"]
        default_status = {"⬇️ DL": "Download", "⬆️ UL": "Upload"}.get(kind, "Extract")
        out_mode, in_mode = _split_mode(info.get("mode_tag", ""))
        tasks.append({
            "gid": gid, "kind": kind,
            "name": info.get("name", "?") + (f"  [{info['file_no']}/{info['file_count']}]" if info.get("file_count", 1) > 1 else ""),
            "done": prog.get("done", 0), "total": prog.get("total", 0), "speed": prog.get("speed", 0),
            "status": info.get("status", default_status),
            "engine": info.get("engine", "?"),
            "in_mode": in_mode, "out_mode": out_mode,
            "extra": info.get("extra", ""),
            "start_time": info.get("start_time", time.time()),
            "root_start": info.get("root_start", info.get("start_time", 0)),
            "user_first": info.get("user_first", "?"),
            "user_id": info.get("user_id", 0),
        })
    # stable order: by when the TASK began, so a task keeps its number when it moves Download -> Upload
    tasks.sort(key=lambda t: (t["root_start"], str(t["gid"])))
    return tasks


def _cbar(pct, cells=12):
    """[●●●●○○○○○○○○] bar used by the dashboard and /stats pages."""
    p = min(max(float(pct or 0), 0), 100)
    full = int(round(p / 100 * cells))
    return "[" + "●" * full + "○" * (cells - full) + "]"


def _bot_stats(snap, uptime, dl_speed, ul_speed, n, page=1, pages=1):
    """BOT STATS footer: Page | Tasks, a rule, then paired bold-label rows."""
    return (
        f"<b>Page:</b> {page}/{pages} | <b>Tasks:</b> {n}\n"
        "▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬\n"
        f"<b>CPU:</b> {snap['cpu']:.1f}% | <b>RAM:</b> {snap['ram']:.1f}%\n"
        f"<b>Free:</b> {format_size(snap['free'])} | <b>Uptime:</b> {uptime}\n"
        f"<b>IN:</b> {format_size(snap['net_in'])} | <b>OUT:</b> {format_size(snap['net_out'])}\n"
        f"<b>DL:</b> {format_size(dl_speed)}/s | <b>UL:</b> {format_size(ul_speed)}/s"
    )


def _sys_snapshot():
    snap = {"cpu": 0.0, "ram": 0.0, "free": 0, "total": 1, "net_in": 0, "net_out": 0}
    try:
        import psutil
        snap["cpu"] = psutil.cpu_percent(interval=None)
        snap["ram"] = psutil.virtual_memory().percent
        n = psutil.net_io_counters()
        snap["net_in"] = max(n.bytes_recv - _NET0[0], 0)       # total since bot start
        snap["net_out"] = max(n.bytes_sent - _NET0[1], 0)
    except Exception:
        pass
    try:
        du = shutil.disk_usage(GLOBAL_STATE["DOWNLOAD_DIR"])
        snap["free"], snap["total"] = du.free, du.total
    except Exception:
        pass
    return snap


async def _get_system_stats(app):
    """(cpu%, ram%, free_gb, free_pct, uptime) as display strings."""
    s = await asyncio.to_thread(_sys_snapshot)
    return (f"{s['cpu']:.1f}", f"{s['ram']:.1f}", f"{s['free'] / 1024**3:.1f}",
            f"{s['free'] * 100 / max(s['total'], 1):.0f}", time_fmt(time.time() - BOT_START))


def _render_overview(chat_id):
    """☰ Tasks Overview: counts per stage + total speeds (opened with the 📜 TStats button)."""
    tasks = _dashboard_tasks(chat_id)
    cnt = lambda k: sum(1 for t in tasks if t["kind"] == k)
    dl = sum(t["speed"] for t in tasks if t["kind"] == "⬇️ DL")
    ul = sum(t["speed"] for t in tasks if t["kind"] == "⬆️ UL")
    zips = cnt("🗜️ ZIP")
    ffm = sum(1 for t in tasks if "ffmpeg" in str(t["engine"]).lower())
    cap = getattr(config, "MAX_TASKS", 0)
    avail = "∞" if not cap else max(cap - len(tasks), 0)
    text = (
        "☰ <b>Tasks Overview :</b>\n\n"
        f"┌ <b>Download:</b> {cnt('⬇️ DL')} | <b>Upload:</b> {cnt('⬆️ UL')}\n"
        f"├ <b>Archive:</b> {zips} | <b>Extract:</b> {cnt('🗜️ EX')}\n"
        f"├ <b>Split:</b> 0 | <b>FFmpeg:</b> {ffm}\n"
        f"├ <b>Tasks:</b> {len(tasks)} | <b>Avail:</b> {avail}\n"
        "│\n"
        f"├ <b>Total Download Speed:</b> {format_speed(dl)}\n"
        f"└ <b>Total Upload Speed:</b> {format_speed(ul)}"
    )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="dash_back")]])
    return text, kb


async def render_dashboard(app, chat_id, page):
    """Leechv2 (NEO-WZML) status layout: ⬢⬡ bar, Process/Processed/Status/Speed/Time/Engine/
    In-Out Mode/User/ID/Stop tree, footer with CPU/RAM/FREE, IN/OUT, DL/UL/UP, ☰ ♻️ buttons."""
    tasks = _dashboard_tasks(chat_id)
    n = len(tasks)
    pages = max(1, (n + DASH_PAGE_SIZE - 1) // DASH_PAGE_SIZE)
    page = (page - 1) % pages + 1 if page > pages else (pages - (abs(page) % pages) if page < 1 else page)
    start = (page - 1) * DASH_PAGE_SIZE

    snap = await asyncio.to_thread(_sys_snapshot)
    uptime = time_fmt(time.time() - BOT_START)
    dl_speed = sum(t["speed"] for t in tasks if t["kind"] == "⬇️ DL")
    ul_speed = sum(t["speed"] for t in tasks if t["kind"] == "⬆️ UL")

    if not tasks:
        msg = (
            "🌑 <b>Dark and empty.</b>\n\n"
            "⌬ <b>Bot Stats</b>\n"
            f"╭ <b>CPU</b> → {snap['cpu']:.1f}%\n"
            f"┊ <b>RAM</b> → {snap['ram']:.2f}%\n"
            f"┊ <b>Free</b> → {format_size(snap['free'])}\n"
            f"┊ <b>IN</b> → {format_size(snap['net_in'])}\n"
            f"┊ <b>OUT</b> → {format_size(snap['net_out'])}\n"
            f"╰ <b>UP</b> → {uptime}"
        )
    else:
        blocks = []
        for idx, t in enumerate(tasks[start:start + DASH_PAGE_SIZE], start=start + 1):
            pct = (t["done"] / t["total"] * 100) if t["total"] else 0
            if t["speed"] > 0 and t["total"] > t["done"]:
                eta = (t["total"] - t["done"]) / t["speed"]
                eta_str = time_fmt(eta)
            else:
                eta_str = "~"
            icon = {"⬇️ DL": "📥", "⬆️ UL": "📤"}.get(t["kind"], "🗜")
            elapsed = time.time() - t["root_start"]
            mode = t["out_mode"] or t["in_mode"]

            def _kv(k, v):
                return f"<code>{k:<7}: </code>{v}"
            rows = [
                f"<b>Task By</b> {_mention(t['user_first'], t['user_id'])}",
                f"{leech_bar(pct)}  <b>{pct:.2f}%</b>",
                _kv("Status", _html.escape(t["status"])),
                _kv("Done", format_size(t["done"])),
                _kv("Total", format_size(t["total"])),
                _kv("Speed", format_speed(t["speed"])),
                _kv("ETA", eta_str),
                _kv("Past", time_fmt(elapsed)),
                _kv("Engine", _html.escape(str(t["engine"]))),
                _kv("Mode", _html.escape(mode)),
            ]
            if t["extra"]:
                rows.append(t["extra"])
            body = "<blockquote>" + "\n".join(rows) + "</blockquote>" + f"\n<b>Stop :</b> /c_{t['gid']}"
            blocks.append((idx, icon, str(t["name"]), body))

        # full file names; if the page would pass Telegram's 4096 limit, cut names down
        for cut in (None, 80, 50, 30):
            msg = "".join(f"{i}. {ic} <i>{_html.escape(nm if cut is None else nm[:cut])}</i>\n{body}\n\n"
                          for i, ic, nm, body in blocks)
            if len(msg) <= 3300:
                break
        msg += _bot_stats(snap, uptime, dl_speed, ul_speed, n, page, pages)

    rows = [[InlineKeyboardButton("📜 TStats", callback_data="dash_tstats"),
             InlineKeyboardButton("♻️ Refresh", callback_data="dash_refresh")]]
    if pages > 1:
        rows.append([InlineKeyboardButton("❮❮", callback_data="dash_prev"),
                     InlineKeyboardButton(f"{page}/{pages}", callback_data="dash_refresh"),
                     InlineKeyboardButton("❯❯", callback_data="dash_next")])
    keyboard = InlineKeyboardMarkup(rows)
    return msg, keyboard, page


_DASH_LOCKS = {}


async def _ensure_dashboard(app, chat_id, force_new=False):
    """
    Auto-opens the dashboard for this chat.
    - force_new=False: reuse the running dashboard if there is one.
    - force_new=True (new /l, /ql, /qb or /status): freeze the old message in place
      (buttons stripped, never deleted) and pop a fresh one.
    """
    lock = _DASH_LOCKS.setdefault(chat_id, asyncio.Lock())
    async with lock:                      # /l -i N starts many tasks at once: only one dashboard
        existing = GLOBAL_STATE["DASHBOARDS"].get(chat_id)

        if existing and existing.get("running") and not force_new:
            return
        if existing:                          # /status or new task: delete the old dashboard, no stale copies
            existing["running"] = False
            try:
                await existing["msg"].delete()
            except Exception:
                pass

        text, keyboard, page = await render_dashboard(app, chat_id, 1)
        msg = None
        for _ in range(3):
            try:
                msg = await app.send_message(chat_id, text, parse_mode=enums.ParseMode.HTML, reply_markup=keyboard)
                break
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
            except Exception as e:
                print(f"⚠️ dashboard send failed: {e!r}")
                return
        if msg is None:
            return
        gen = time.time()
        GLOBAL_STATE["DASHBOARDS"][chat_id] = {"msg": msg, "page": 1, "running": True, "gen": gen, "last": text}
        asyncio.create_task(_dashboard_loop(app, chat_id, gen))


async def _dashboard_loop(app, chat_id, gen):
    """Auto-refresh; exits when superseded (gen mismatch) or after DASH_IDLE_STOP empty refreshes."""
    idle = 0
    while True:
        entry = GLOBAL_STATE["DASHBOARDS"].get(chat_id)
        if not entry or not entry.get("running") or entry.get("gen") != gen:
            return
        try:
            if entry.get("view") == "ov":          # Tasks Overview is open: keep IT fresh, never close the dashboard
                text, keyboard = _render_overview(chat_id)
                if text != entry.get("last"):
                    entry["last"] = text
                    await edit_message_async(entry["msg"], text, parse_mode=enums.ParseMode.HTML, reply_markup=keyboard)
                await asyncio.sleep(DASH_REFRESH_INTERVAL)
                continue
            text, keyboard, page = await render_dashboard(app, chat_id, entry["page"])
            entry["page"] = page
            idle = idle + 1 if not _dashboard_tasks(chat_id) else 0
            if idle >= DASH_IDLE_STOP:
                entry["running"] = False
                await edit_message_async(entry["msg"], text, parse_mode=enums.ParseMode.HTML, reply_markup=None)
                return
            if text != entry.get("last"):          # identical text = needless edit = flood risk
                entry["last"] = text
                await edit_message_async(entry["msg"], text, parse_mode=enums.ParseMode.HTML, reply_markup=keyboard)
        except Exception as e:                     # one bad render must not kill the dashboard
            print(f"⚠️ dashboard refresh error: {e!r}")
        await asyncio.sleep(DASH_REFRESH_INTERVAL)


async def dashboard_callback_handler(app, cq: CallbackQuery):
    chat_id = cq.message.chat.id
    uid = cq.from_user.id if cq.from_user else 0
    if config.OWNER_ID != _OWNER_PLACEHOLDER and not (
            uid == config.OWNER_ID or uid in config.AUTH_USERS or chat_id in config.AUTH_CHATS):
        return await cq.answer("Not authorized.", show_alert=True)

    entry = GLOBAL_STATE["DASHBOARDS"].get(chat_id)
    if not entry:
        return await cq.answer("Dashboard expired — start a new /l, /ql, /qb or /y.", show_alert=True)

    if cq.data == "dash_close":
        entry["running"] = False
        GLOBAL_STATE["DASHBOARDS"].pop(chat_id, None)
        try:
            await cq.edit_message_text("📊 Dashboard closed.")
        except Exception:
            pass
        return await cq.answer("Closed.")

    if cq.data == "dash_tstats":                 # 📜 TStats -> Tasks Overview page (Back returns)
        entry["view"] = "ov"
    elif cq.data == "dash_back":
        entry["view"] = None

    if cq.data == "dash_ov":   # ☰ overview popup
        tasks = _dashboard_tasks(chat_id)
        c = lambda k: sum(1 for t in tasks if t["kind"] == k)
        snap = await asyncio.to_thread(_sys_snapshot)
        txt = (f"Tasks: {len(tasks)} (DL {c('⬇️ DL')} | UL {c('⬆️ UL')} | EX {c('🗜️ EX')})\n"
               f"CPU {snap['cpu']:.1f}% | RAM {snap['ram']:.1f}%\n"
               f"FREE {format_size(snap['free'])}\nUP {time_fmt(time.time() - BOT_START)}")
        return await cq.answer(txt, show_alert=True)

    if cq.data == "dash_prev":
        entry["page"] -= 1
    elif cq.data == "dash_next":
        entry["page"] += 1

    if entry.get("view") == "ov":
        text, keyboard = _render_overview(chat_id)
    else:
        text, keyboard, page = await render_dashboard(app, chat_id, entry["page"])
        entry["page"] = page
    entry["last"] = text
    try:
        await cq.edit_message_text(text, parse_mode=enums.ParseMode.HTML, reply_markup=keyboard)
        await cq.answer()
    except FloodWait as e:
        await cq.answer(f"Flood control: {e.value}s", show_alert=True)
    except Exception:
        await cq.answer()


# ================= STATS (/stats, /st) =================
# Menu message with buttons -> Bot / OS / Repo / Pkgs / Task Limits pages, each with Back + Close.

def _st_kb(main=False):
    if main:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("Bot Stats", callback_data="st_bot"), InlineKeyboardButton("OS Stats", callback_data="st_os")],
            [InlineKeyboardButton("Repo Stats", callback_data="st_repo"), InlineKeyboardButton("Pkgs Stats", callback_data="st_pkg")],
            [InlineKeyboardButton("Task Limits", callback_data="st_lim"), InlineKeyboardButton("Close", callback_data="st_close")],
        ])
    return InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="st_back"),
                                  InlineKeyboardButton("Close", callback_data="st_close")]])


async def _stats_main():
    return "⌬ <b>Bot &amp; OS Statistics!</b>", _st_kb(True)


def _tree(title, rows):
    """⌬ TITLE :\n┌ a\n├ b\n└ c"""
    out = [f"⌬ <b>{title} :</b>"]
    for i, r in enumerate(rows):
        out.append(("┌ " if i == 0 and len(rows) > 1 else "└ " if i == len(rows) - 1 else "├ ") + r)
    return "\n".join(out)


def _gb(n):
    return format_size(n)


def _page_bot():
    import psutil
    vm, sw = psutil.virtual_memory(), psutil.swap_memory()
    try:
        du = shutil.disk_usage(GLOBAL_STATE["DOWNLOAD_DIR"])
    except Exception:
        du = None
    try:
        io = psutil.disk_io_counters()
        rd, wr = _gb(io.read_bytes), _gb(io.write_bytes)
    except Exception:
        rd = wr = "n/a"
    parts = [_tree("BOT STATISTICS", [
        f"Bot Uptime : <b>{time_fmt(time.time() - BOT_START)}</b>",
        f"Uploader : <b>{_html.escape(str(GLOBAL_STATE.get('ENGINE_NAME', '?')))} v{_pyro_ver()}</b>",
    ])]
    parts.append(_tree("RAM ( MEMORY )", [
        f"<code>{_cbar(vm.percent)}</code> {vm.percent:.1f}%",
        f"U : {_gb(vm.used)} | F : {_gb(vm.available)} | T : {_gb(vm.total)}"]))
    parts.append(_tree("SWAP MEMORY", [
        f"<code>{_cbar(sw.percent)}</code> {sw.percent:.1f}%",
        f"U : {_gb(sw.used)} | F : {_gb(sw.free)} | T : {_gb(sw.total)}"]))
    if du:
        parts.append(_tree("DISK", [
            f"<code>{_cbar(du.used * 100 / du.total)}</code> {du.used * 100 / du.total:.1f}%",
            f"Total Disk Read : {rd}", f"Total Disk Write : {wr}",
            f"U : {_gb(du.used)} | F : {_gb(du.free)} | T : {_gb(du.total)}"]))
    return "\n\n".join(parts)


def _page_os():
    import platform
    import psutil
    n = psutil.net_io_counters()
    try:
        freq = f"{psutil.cpu_freq().current / 1000:.2f} GHz"
    except Exception:
        freq = "n/a"
    try:
        la = [x / (os.cpu_count() or 1) * 100 for x in os.getloadavg()]
        load = f"{la[0]:.2f}%, {la[1]:.2f}%, {la[2]:.2f}% (1m, 5m, 15m)"
    except Exception:
        load = "n/a"
    phys, logical = psutil.cpu_count(logical=False) or 0, psutil.cpu_count(logical=True) or 0
    try:
        usable = len(os.sched_getaffinity(0))
    except Exception:
        usable = logical
    cpu = psutil.cpu_percent(interval=None)
    parts = [
        _tree("OS SYSTEM", [
            f"OS Uptime : <b>{time_fmt(time.time() - psutil.boot_time())}</b>",
            f"OS Version : <b>{_html.escape(platform.version())}</b>",
            f"OS Arch : <b>{_html.escape(platform.platform())}</b>"]),
        _tree("NETWORK STATS", [
            f"Upload Data : <b>{_gb(n.bytes_sent)}</b>",
            f"Download Data : <b>{_gb(n.bytes_recv)}</b>",
            f"Pkts Sent : <b>{n.packets_sent // 1000}k</b>",
            f"Pkts Received : <b>{n.packets_recv // 1000}k</b>",
            f"Total I/O Data : <b>{_gb(n.bytes_sent + n.bytes_recv)}</b>"]),
        _tree("CPU", [
            f"<code>{_cbar(cpu)}</code> {cpu:.1f}%",
            f"CPU Frequency : <b>{freq}</b>",
            f"System Avg Load : <b>{load}</b>",
            f"P-Core(s) : <b>{phys}</b> | V-Core(s) : <b>{max(logical - phys, 0)}</b>",
            f"Total Core(s) : <b>{logical}</b>",
            f"Usable CPU(s) : <b>{usable}</b>"]),
    ]
    return "\n\n".join(parts)


async def _git_out(*args):
    try:
        p = await asyncio.create_subprocess_exec(
            "git", "-c", "safe.directory=*", *args, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        out, _ = await asyncio.wait_for(p.communicate(), 15)
        return out.decode().strip() if p.returncode == 0 else ""
    except Exception:
        return ""


async def _page_repo():
    cur = await _git_out("rev-parse", "--short", "HEAD")
    when = await _git_out("log", "-1", "--format=%cd (%cr)", "--date=format:%d/%m/%Y")
    msg = await _git_out("log", "-1", "--format=%s")
    branch = os.environ.get("UPSTREAM_BRANCH", "") or await _git_out("rev-parse", "--abbrev-ref", "HEAD") or "main"
    latest = ""
    if await _git_out("remote"):
        r = await _git_out("ls-remote", "origin", f"refs/heads/{branch}")
        latest = r.split()[0][:7] if r else ""
    if not cur:
        return _tree("REPO STATISTICS", ["Not a git checkout (no update info)"])
    if latest and latest != cur:
        remark = "Update available. Send /restart to update."
    elif latest:
        remark = "Bot is up to date"
    else:
        remark = "Could not reach the repo"
    return (_tree("REPO STATISTICS", [
        f"Bot Updated : <b>{_html.escape(when or '?')}</b>",
        f"Current Version : <b>{cur}</b>",
        f"Latest Version : <b>{latest or '?'}</b>",
        f"Last ChangeLog : {_html.escape(msg or '?')[:120]}"])
        + f"\n\n⌬ <b>REMARKS :</b> {remark}")


async def _page_pkg():
    import platform

    async def ver(cmd):
        try:
            p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(), 8)
            return out.decode().splitlines()[0] if out else "?"
        except Exception:
            return "n/a"
    ff = await ver(["ffmpeg", "-version"])
    ff = ff.split()[2] if ff.startswith("ffmpeg version") else "n/a"
    try:
        import py7zr
        z7 = py7zr.version.__version__
    except Exception:
        z7 = "n/a"
    try:
        import aiohttp
        aio = aiohttp.__version__
    except Exception:
        aio = "n/a"
    qbv = f"v{qb.version()}" if qb.QBIT_AVAILABLE and await qb.ping() else "not running"
    rows = [f"python: <b>v{platform.python_version()}</b>",
            f"aria2: <b>v{GLOBAL_STATE.get('ARIA_VER', '?')}</b>",
            f"qBittorrent: <b>{qbv}</b>",
            f"yt-dlp: <b>v{_html.escape(str(ytdl.version()))}</b>",
            f"ffmpeg: <b>{'v' + _html.escape(ff) if ff != 'n/a' else ff}</b>",
            f"py7zr: <b>{'v' + z7 if z7 != 'n/a' else z7}</b>",
            f"Aiohttp: <b>{'v' + aio if aio != 'n/a' else aio}</b>",
            f"Pyrogram: <b>v{_pyro_ver()}</b>"]
    return _tree("Packages Statistics", rows)


def _page_limits():
    act = GLOBAL_STATE["ACTIVE"]
    dls = sum(1 for i in act.values() if i.get("kind") == "⬇️ DL")
    uls = sum(1 for i in act.values() if i.get("kind") == "⬆️ UL")
    mu = config.MAX_UPLOADS or "unlimited"
    return _tree("TASK LIMITS", [
        f"Active Downloads : <b>{dls}</b>",
        f"Active Uploads : <b>{uls}</b>",
        f"Max Uploads : <b>{mu}</b>",
        f"Max TG Downloads : <b>{config.MAX_TG_DOWNLOADS}</b>",
        f"Parallel Transmissions : <b>{config.MAX_TRANSMISSIONS}</b>",
        f"Dashboard Page Size : <b>{DASH_PAGE_SIZE}</b>",
        f"Torrent Stall Timeout : <b>{(str(config.QBIT_STALL_TIMEOUT // 60) + ' min') if config.QBIT_STALL_TIMEOUT else 'off'}</b>",
        f"Upload PM Copy : <b>{'on' if config.LEECH_PM else 'off'}</b>",
    ])


async def stats_handler(app, m: Message):
    if not is_authorized(m):
        return await _deny(m)
    text, kb = await _stats_main()
    await reply_message_async(m, text, parse_mode=enums.ParseMode.HTML, reply_markup=kb)


async def stats_callback_handler(app, cq: CallbackQuery):
    chat_id = cq.message.chat.id
    uid = cq.from_user.id if cq.from_user else 0
    if config.OWNER_ID != _OWNER_PLACEHOLDER and not (
            uid == config.OWNER_ID or uid in config.AUTH_USERS or chat_id in config.AUTH_CHATS):
        return await cq.answer("Not authorized.", show_alert=True)
    d = cq.data
    if d == "st_close":
        try:
            await cq.message.delete()
        except Exception:
            pass
        return await cq.answer()
    try:
        if d == "st_back":
            text, kb = await _stats_main()
        else:
            kb = _st_kb()
            text = {"st_bot": lambda: asyncio.to_thread(_page_bot),
                    "st_os": lambda: asyncio.to_thread(_page_os),
                    "st_repo": _page_repo,
                    "st_pkg": _page_pkg,
                    "st_lim": lambda: asyncio.to_thread(_page_limits)}[d]
            text = await text()
        await cq.edit_message_text(text, parse_mode=enums.ParseMode.HTML, reply_markup=kb)
        await cq.answer()
    except FloodWait as e:
        await cq.answer(f"Flood control: {e.value}s", show_alert=True)
    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" not in str(e):
            print(f"⚠️ stats page error: {e!r}")
        await cq.answer()


# ================= yt-dlp (/y) =================

def _cookie_hint(err):
    low = err.lower()
    if any(k in low for k in ("sign in", "cookies", "login required", "confirm you", "not a bot", "age")):
        return err + "\n\n🍪 This site wants a logged-in session: send a cookies.txt with /setcookies (see /settings)."
    return err


def _ytdl_tracker(url, outdir, choice, is_playlist, no_playlist, title, cookiefile=None):
    async def tracker(entry, gid):
        entry["name"] = title
        entry["name_locked"] = is_playlist          # keep the playlist title, not each video's
        fmt, codec, acq = choice
        try:
            await asyncio.to_thread(ytdl.download_blocking, url, outdir, fmt, codec, acq,
                                    is_playlist, entry, no_playlist, cookiefile)
        except Exception as e:
            await _rm_paths([outdir])
            if entry["cancel"]:
                return {"cancelled": True}
            return {"ok": False, "err": _cookie_hint(str(e))[:500], "name": title}
        if entry["cancel"]:
            await _rm_paths([outdir])
            return {"cancelled": True}
        files = await asyncio.to_thread(ytdl.collect_files, outdir)
        if not files:
            await _rm_paths([outdir])
            return {"ok": False, "err": "yt-dlp produced no files (private/removed/geo-blocked video?)", "name": title}
        return {"ok": True, "gid": gid, "name": title, "paths": files, "cleanup": [outdir]}
    return tracker


async def ytdl_handler(app, m: Message):
    if not is_authorized(m):
        return await _deny(m)
    if not ytdl.YTDL_AVAILABLE:
        return await reply_message_async(m, "❌ `yt-dlp` is not installed (`pip install yt-dlp[default]`).",
                                         parse_mode=enums.ParseMode.MARKDOWN)

    args = list(m.command[1:])
    no_playlist = "-np" in args
    args = [a for a in args if a != "-np"]
    quality = None
    if "-q" in args:
        i = args.index("-q")
        quality = args[i + 1] if i + 1 < len(args) else None
        args = args[:i] + args[i + 2:]
    args, zip_opt = _parse_zip(args)
    args, rename_to = _extract_rename_flag(args)
    url = args[0] if args else _link_from_reply(m)

    if not url or not url.startswith(("http://", "https://")):
        return await reply_message_async(
            m,
            "Usage (yt-dlp):\n"
            "`/y <url>`                — pick quality with buttons\n"
            "`/y <url> -q 720`         — skip the picker (`best` `audio` `mp3` `720` or a yt-dlp format)\n"
            "`/y <url> -n <name>`      — rename (single video)\n"
            "`/y <url> -np`            — single video only, ignore the playlist\n"
            "Or reply to a message containing a link with `/y`.",
            parse_mode=enums.ParseMode.MARKDOWN)

    first, uid = _who(m)
    cookiefile, cookie_src = await us.cookie_for(uid)
    status = await reply_message_async(
        m, "🔍 Fetching info…" + (f" 🍪 ({cookie_src} cookies)" if cookiefile else ""), parse_mode=None)
    try:
        info = await asyncio.to_thread(ytdl.extract_info, url, no_playlist, cookiefile)
    except Exception as e:
        err = _html.escape(_cookie_hint(str(e))[:700])
        if status:
            return await edit_message_async(status, f"❌ <b>yt-dlp failed</b>\n<code>{err}</code>",
                                            parse_mode=enums.ParseMode.HTML)
        return

    is_playlist = info.get("_type") == "playlist" or "entries" in info
    title = info.get("title") or info.get("id") or "yt-dlp"

    if quality is not None:
        choice = ytdl.parse_quality(quality)
    else:
        key = ytdl.new_pending(uid)
        rows = ytdl.picker_buttons(info, key)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])
        count = info.get("playlist_count") or len(info.get("entries") or [])
        head = (f"📋 <b>{_html.escape(title)}</b>\n<i>Playlist · {count} videos</i>" if is_playlist
                else f"🎬 <b>{_html.escape(title)}</b>")
        if status:
            await edit_message_async(status, f"{head}\n\nChoose quality (120s):",
                                     parse_mode=enums.ParseMode.HTML, reply_markup=kb)
        pend = ytdl.PENDING[key]
        try:
            await asyncio.wait_for(pend["event"].wait(), timeout=120)
        except asyncio.TimeoutError:
            ytdl.PENDING.pop(key, None)
            if status:
                await edit_message_async(status, "⌛ Timed out. Task cancelled.", parse_mode=None)
            return
        choice = pend["choice"]
        ytdl.PENDING.pop(key, None)
        if choice is None:
            if status:
                await edit_message_async(status, "🛑 Task cancelled.", parse_mode=None)
            return
    if status:
        try:
            await status.delete()
        except Exception:
            pass

    gid = f"yt{int(time.time() * 1000) % 10**9:x}"
    outdir = os.path.join(GLOBAL_STATE["DOWNLOAD_DIR"], f"ytdl_{gid}")
    os.makedirs(outdir, exist_ok=True)
    await _run_task(
        app, m, gid, _ytdl_tracker(url, outdir, choice, is_playlist, no_playlist, title, cookiefile),
        False, mode_tag="#Leech | #YtDlp", rename_to=rename_to, engine=f"yt-dlp v{ytdl.version()}",
        zip_opt=zip_opt
    )


async def ytq_callback_handler(app, cq: CallbackQuery):
    parts = (cq.data or "").split()
    if len(parts) < 3:
        return await cq.answer()
    pend = ytdl.PENDING.get(parts[1])
    if not pend:
        return await cq.answer("Expired.", show_alert=True)
    uid = cq.from_user.id if cq.from_user else 0
    if uid != pend["uid"] and not _is_owner(uid):
        return await cq.answer("Not your task.", show_alert=True)
    pend["choice"] = ytdl.decode_choice(parts[2])
    pend["event"].set()
    await cq.answer("Cancelled" if pend["choice"] is None else "Starting…")


# ================= FILENAME RULES (Leechv2 name swap / prefix / suffix) =================

_RULE_HELP = {
    "name_swap": (
        "Name Swap",
        "Regex swaps on the filename (extension untouched).\n"
        "Format: <code>pattern:replacement|pattern2:replacement2[:count]</code>\n"
        "Empty replacement removes the match.\n"
        "Example: <code>\\[.*?\\]::|www\\.\\S+::|Hindi:Tamil</code>\n"
        "(removes [brackets] and www urls, swaps Hindi → Tamil)",
    ),
    "prefix": ("Prefix", "Text put in front of the filename. <code>\\s</code> = space. Example: <code>@mychannel\\s-\\s</code>"),
    "caption": (
        "Caption",
        "Leech caption template (HTML ok, multi-line ok).\n"
        "Placeholders: <code>{filename} {size} {duration} {quality} {languages} {subtitles} {md5_hash}</code>\n"
        "Lines with video-only placeholders are dropped for non-video files.\n"
        "Replace text: <code>{filename|old:new}</code>",
    ),
    "suffix": ("Suffix", "Text put after the filename (before the extension). <code>\\s</code> = space. Example: <code>\\s[1080p]</code>"),
}


async def _rule_cmd(m, key):
    if not is_authorized(m):
        return await _deny(m)
    _, uid = _who(m)
    label, help_text = _RULE_HELP[key]
    parts = (m.text or "").split(None, 1)
    value = parts[1].strip() if len(parts) > 1 else ""
    cmd = {"name_swap": "setswap", "prefix": "setprefix", "suffix": "setsuffix", "caption": "setcaption"}[key]
    cur = (await us.get(uid)).get(key, "")
    if not value:
        return await reply_message_async(
            m, f"<b>{label}</b>\nCurrent: <code>{_html.escape(cur) if cur else 'none'}</code>\n\n{help_text}\n\n"
               f"Set: <code>/{cmd} &lt;value&gt;</code>   Clear: <code>/{cmd} clear</code>",
            parse_mode=enums.ParseMode.HTML)
    if value.lower() in ("clear", "none", "off", "del"):
        await us.set_rule(uid, key, "")
        return await reply_message_async(m, f"🗑 {label} cleared.", parse_mode=None)
    if key == "caption":
        err = validate_template(value)
        if err:
            return await reply_message_async(m, f"❌ {err}", parse_mode=None)
    if key == "name_swap":
        err = validate_swap(value)
        if err:
            return await reply_message_async(m, f"❌ {err}", parse_mode=None)
    await us.set_rule(uid, key, value)
    await reply_message_async(m, f"✅ {label} saved: <code>{_html.escape(value)}</code>", parse_mode=enums.ParseMode.HTML)


async def setswap_handler(_, m: Message):
    await _rule_cmd(m, "name_swap")


async def setprefix_handler(_, m: Message):
    await _rule_cmd(m, "prefix")


async def setsuffix_handler(_, m: Message):
    await _rule_cmd(m, "suffix")


async def setcaption_handler(_, m: Message):
    await _rule_cmd(m, "caption")



# ================= yt-dlp COOKIES (Leechv2 logic, stored in MongoDB) =================

async def setcookies_handler(app, m: Message):
    """Reply to a cookies.txt (or send it with the caption /setcookies). Owner: `/setcookies default`."""
    if not is_authorized(m):
        return await _deny(m)
    _, uid = _who(m)
    want_default = len(m.command) > 1 and m.command[1].lower() == "default"
    if want_default and not _is_owner(uid):
        return await reply_message_async(m, "⛔ Only the owner can set the default cookies.", parse_mode=None)

    doc = m.document or (m.reply_to_message.document if m.reply_to_message else None)
    if not doc:
        return await reply_message_async(
            m,
            "🍪 <b>yt-dlp cookies</b>\n"
            "Reply to a <code>cookies.txt</code> (Netscape format) with <code>/setcookies</code>, "
            "or send the file with that caption.\n"
            "Export it from a logged-in browser with a “Get cookies.txt” extension.\n"
            "Owner: <code>/setcookies default</code> sets the bot-wide file.\n"
            "Remove: <code>/delcookies</code>  (<code>/delcookies default</code>)\n\n"
            "<i>Do this in a private chat — cookies are your login.</i>",
            parse_mode=enums.ParseMode.HTML)
    try:
        buf = await app.download_media(doc, in_memory=True)
        data = bytes(buf.getbuffer())
    except Exception as e:
        return await reply_message_async(m, f"❌ Couldn't read the file: {e}", parse_mode=None)
    err = us.valid_cookies(data)
    if err:
        return await reply_message_async(m, f"❌ {err}", parse_mode=None)
    if want_default:
        await us.set_default_cookie(data)
        label = "Default cookies saved (everyone without personal cookies uses them)."
    else:
        await us.set_cookie(uid, data)
        label = "Your cookies saved. yt-dlp will use them for your downloads."
    # don't leave a login file lying in the chat
    for msg in (m, m.reply_to_message):
        if msg and msg.document:
            try:
                await msg.delete()
            except Exception:
                pass
    await app.send_message(m.chat.id, f"✅ {label}")


async def delcookies_handler(_, m: Message):
    if not is_authorized(m):
        return await _deny(m)
    _, uid = _who(m)
    if len(m.command) > 1 and m.command[1].lower() == "default":
        if not _is_owner(uid):
            return await reply_message_async(m, "⛔ Owner only.", parse_mode=None)
        await us.del_default_cookie()
        return await reply_message_async(m, "🗑 Default cookies removed.", parse_mode=None)
    await us.del_cookie(uid)
    await reply_message_async(m, "🗑 Your cookies removed.", parse_mode=None)


# ================= USER SETTINGS (upload type + thumbnail) =================

def _cookie_status(prefs):
    mine = bool(prefs.get("cookie"))
    dflt = us.default_cookie_exists()
    if mine and not prefs.get("use_default_cookie"):
        return "🍪 personal (in use)" + (" · default available" if dflt else "")
    if dflt:
        return "🍪 default (in use)" + (" · personal saved" if mine else "")
    return "none"


_RULES = {"name_swap": "Name Swap", "prefix": "Prefix", "suffix": "Suffix"}
_US_PENDING = {}          # (chat_id, uid) -> {"key", "msg", "ts"}   waiting for the user's next message
_US_PENDING_TTL = 120


def _onoff(flag):
    return "✅ On" if flag else "❌ Off"


def _rule_state(prefs, key):
    """(enabled, shown value)"""
    cfg = {"name_swap": config.LEECH_NAME_SWAP, "prefix": config.LEECH_PREFIX, "suffix": config.LEECH_SUFFIX}[key]
    val = prefs.get(key) or cfg or ""
    return (bool(val) and not us.rule_off(prefs, key)), val


def _dump_text(prefs):
    if prefs["dump"]:
        return f"<code>{prefs['dump']}</code>"
    if config.LEECH_DUMP:
        return f"<code>{config.LEECH_DUMP}</code> (global)"
    return "❌ none (same chat)"


def _settings_view(prefs, name="You"):
    mode = prefs["mode"]
    swap_on, swap_v = _rule_state(prefs, "name_swap")
    pre_on, pre_v = _rule_state(prefs, "prefix")
    suf_on, suf_v = _rule_state(prefs, "suffix")

    def rule(on, v):
        if not v:
            return "none"
        return f"{_onoff(on)} · <code>{_html.escape(v[:40])}</code>"
    text = (
        f"⌬ <b>User Settings</b> — {_html.escape(str(name))}\n\n"
        f"┌ <b>Upload As</b> → {'🎬 Video' if mode == 'video' else '📄 Document'}\n"
        f"├ <b>PM Copy</b> → {_onoff(us.pm_enabled(prefs))}\n"
        f"├ <b>Thumbnail</b> → {'✅ Set' if prefs['thumb'] else '❌ none (auto from video)'}\n"
        f"├ <b>Leech Dump</b> → {_dump_text(prefs)}\n"
        f"├ <b>Name Swap</b> → {rule(swap_on, swap_v)}\n"
        f"├ <b>Prefix</b> → {rule(pre_on, pre_v)}\n"
        f"├ <b>Suffix</b> → {rule(suf_on, suf_v)}\n"
        f"├ <b>Caption</b> → {'✅ custom' if prefs.get('caption') else 'default'}\n"
        f"├ <b>Cookies</b> → {_cookie_status(prefs)}\n"
        f"└ <b>Saved In</b> → {us.backend()}"
    )
    B = InlineKeyboardButton
    rows = [
        [B(f"{'🎬 Video' if mode == 'video' else '📄 Document'} · switch", callback_data="us_mode"),
         B(f"📩 PM Copy: {'✅' if us.pm_enabled(prefs) else '❌'}", callback_data="us_pm")],
        [B("🖼 Thumbnail", callback_data="us_thumb"), B("📂 Leech Dump", callback_data="us_dump")],
        [B(f"✏️ Name Swap {'✅' if swap_on else '❌'}", callback_data="us_rule:name_swap"),
         B("📝 Caption", callback_data="us_rule:caption")],
        [B(f"🔤 Prefix {'✅' if pre_on else '❌'}", callback_data="us_rule:prefix"),
         B(f"🔡 Suffix {'✅' if suf_on else '❌'}", callback_data="us_rule:suffix")],
        [B("🍪 Cookies", callback_data="us_ck"), B("❌ Close", callback_data="us_close")],
    ]
    return text, InlineKeyboardMarkup(rows)


def _sub_view(prefs, page, key=None):
    """Sub menus: rule / thumb / dump / ck. Every one has Back + Close."""
    B = InlineKeyboardButton
    nav = [B("⬅️ Back", callback_data="us_home"), B("❌ Close", callback_data="us_close")]
    if page == "rule":
        label, help_text = _RULE_HELP[key]
        if key == "caption":
            cur = prefs.get("caption") or ""
            text = (f"⌬ <b>{label}</b>\n┌ <b>Current</b> → {('<code>' + _html.escape(cur) + '</code>') if cur else 'default'}\n"
                    f"└ <b>Template</b> → {_html.escape(config.LEECH_CAPTION[:60]) if not cur else 'custom'}\n\n{help_text}")
            rows = [[B("✏️ Set", callback_data=f"us_set:{key}"), B("🗑 Remove", callback_data=f"us_clr:{key}")], nav]
        else:
            on, val = _rule_state(prefs, key)
            text = (f"⌬ <b>{label}</b>\n┌ <b>Status</b> → {_onoff(on)}\n"
                    f"└ <b>Value</b> → {('<code>' + _html.escape(val) + '</code>') if val else 'none'}\n\n{help_text}")
            rows = [[B(f"{'✅ Enabled — tap to disable' if not us.rule_off(prefs, key) else '❌ Disabled — tap to enable'}",
                       callback_data=f"us_tog:{key}")],
                    [B("✏️ Set", callback_data=f"us_set:{key}"), B("🗑 Remove", callback_data=f"us_clr:{key}")], nav]
    elif page == "thumb":
        text = (f"⌬ <b>Thumbnail</b>\n└ <b>Status</b> → {'✅ Set' if prefs['thumb'] else '❌ none (auto from video)'}\n\n"
                "Used for your uploads. Send a photo after tapping Set.")
        rows = [[B("🔄 Change" if prefs["thumb"] else "➕ Add", callback_data="us_set:thumb")]]
        if prefs["thumb"]:
            rows[0] += [B("🖼 View", callback_data="us_view")]
            rows.append([B("🗑 Remove", callback_data="us_clr:thumb")])
        rows.append(nav)
    elif page == "dump":
        text = (f"⌬ <b>Leech Dump</b>\n└ <b>Chat</b> → {_dump_text(prefs)}\n\n"
                "Uploads go to the dump chat and a copy to your PM (if PM Copy is on).\nBot must be admin there. Tap <b>This chat</b> inside the target group/channel, or Set and send its id.")
        rows = [[B("➕ Set id", callback_data="us_set:dump"), B("📍 This chat", callback_data="us_here")]]
        if prefs["dump"]:
            rows.append([B("🗑 Clear", callback_data="us_clr:dump")])
        rows.append(nav)
    else:  # cookies
        text = (f"⌬ <b>yt-dlp Cookies</b>\n└ <b>Status</b> → {_cookie_status(prefs)}\n\n"
                "Send a <code>cookies.txt</code> (Netscape) after tapping Add. Do this in a private chat.")
        rows = [[B("🔄 Change" if prefs.get("cookie") else "➕ Add", callback_data="us_set:cookies")]]
        if prefs.get("cookie"):
            rows[0].append(B("🗑 Delete", callback_data="us_clr:cookies"))
            if us.default_cookie_exists():
                use = "Use default 🍪" if not prefs.get("use_default_cookie") else "Use mine 🍪"
                rows.append([B(use, callback_data="us_cktoggle")])
        rows.append(nav)
    return text, InlineKeyboardMarkup(rows)


_PROMPTS = {
    "name_swap": "Send the <b>Name Swap</b> pattern now.\n<code>pattern:replacement|pattern2:replacement2</code>",
    "prefix": "Send the <b>Prefix</b> text now. <code>\\s</code> = space.",
    "suffix": "Send the <b>Suffix</b> text now. <code>\\s</code> = space.",
    "caption": "Send the <b>Caption</b> template now (HTML ok).\nPlaceholders: <code>{filename} {size} {duration} {quality} {languages} {subtitles} {md5_hash}</code>",
    "thumb": "Send a <b>photo</b> now to use as your thumbnail.",
    "dump": "Send the dump <b>chat id</b> now (e.g. <code>-1001234567890</code>) or <code>here</code>.",
    "cookies": "Send your <b>cookies.txt</b> file now.",
}


async def _render_menu(prefs, page, name, key=None):
    if page == "home":
        return _settings_view(prefs, name)
    return _sub_view(prefs, page, key)


async def settings_handler(_, m: Message):
    if not is_authorized(m):
        return await _deny(m)
    first, uid = _who(m)
    text, kb = _settings_view(await us.get(uid), first)
    await reply_message_async(m, text, parse_mode=enums.ParseMode.HTML, reply_markup=kb)


async def setthumb_handler(app, m: Message):
    if not is_authorized(m):
        return await _deny(m)
    _, uid = _who(m)
    r = m.reply_to_message
    media = None
    if r:
        if r.photo:
            media = r
        elif r.document and (r.document.mime_type or "").startswith("image/"):
            media = r
    if not media:
        return await reply_message_async(m, "Reply to a **photo** with `/setthumb`.", parse_mode=enums.ParseMode.MARKDOWN)
    try:
        buf = await app.download_media(media, in_memory=True)
        await us.set_thumb(uid, bytes(buf.getbuffer()))
    except Exception as e:
        return await reply_message_async(m, f"❌ Thumbnail failed: {e}", parse_mode=None)
    await reply_message_async(m, "✅ Thumbnail saved. Applies to your next uploads.", parse_mode=None)


async def delthumb_handler(_, m: Message):
    if not is_authorized(m):
        return await _deny(m)
    _, uid = _who(m)
    await us.del_thumb(uid)
    await reply_message_async(m, "🗑 Thumbnail deleted.", parse_mode=None)


async def setdump_handler(app, m: Message):
    if not is_authorized(m):
        return await _deny(m)
    _, uid = _who(m)
    arg = m.command[1] if len(m.command) > 1 else ""
    if arg.lower() in ("here", "this"):
        chat_id = m.chat.id
    else:
        try:
            chat_id = int(arg)
        except ValueError:
            return await reply_message_async(
                m, "Usage: `/setdump <chat_id>` (e.g. `-1001234567890`) or `/setdump here` inside the target group/channel.\n"
                   "Bot must be admin there. `/deldump` to clear.", parse_mode=enums.ParseMode.MARKDOWN)
    try:   # prove the bot can post there before saving
        probe = await app.send_message(chat_id, "✅ Leech dump set.")
        try:
            await probe.delete()
        except Exception:
            pass
    except Exception as e:
        return await reply_message_async(m, f"❌ Bot can't post in `{chat_id}`: {e}\nAdd the bot as admin first.",
                                         parse_mode=enums.ParseMode.MARKDOWN)
    await us.set_dump(uid, chat_id)
    await reply_message_async(m, f"✅ Leech dump set to `{chat_id}`. Uploads go there" + (" and a copy to your PM with the bot (send /start to the bot once)." if config.LEECH_PM else "."), parse_mode=enums.ParseMode.MARKDOWN)


async def deldump_handler(_, m: Message):
    if not is_authorized(m):
        return await _deny(m)
    _, uid = _who(m)
    await us.set_dump(uid, 0)
    await reply_message_async(m, "🗑 Leech dump cleared.", parse_mode=None)


async def settings_callback_handler(app, cq: CallbackQuery):
    uid = cq.from_user.id
    chat_id = cq.message.chat.id
    name = cq.from_user.first_name or "You"
    d = cq.data
    arg = d.split(":", 1)[1] if ":" in d else None
    prefs = await us.get(uid)
    _US_PENDING.pop((chat_id, uid), None)          # leaving a prompt cancels it
    page, key, toast = "home", None, None

    if d == "us_close":
        try:
            await cq.message.delete()
        except Exception:
            pass
        return await cq.answer()
    if d == "us_view":
        if prefs["thumb"]:
            await app.send_photo(chat_id, prefs["thumb"], caption="🖼 Your thumbnail")
        return await cq.answer()

    if d in ("us_mode", "us_doc", "us_vid"):
        new = {"us_doc": "doc", "us_vid": "video"}.get(d, "video" if prefs["mode"] == "doc" else "doc")
        await us.set_mode(uid, new)
        toast = "Upload as " + ("Video" if new == "video" else "Document")
    elif d == "us_pm":
        toast = "PM Copy " + ("on" if await us.toggle_pm(uid) else "off")
    elif d.startswith("us_rule:"):
        page, key = "rule", arg
    elif d.startswith("us_tog:"):
        page, key = "rule", arg
        toast = f"{_RULES[arg]} " + ("enabled" if await us.toggle_rule(uid, arg) else "disabled")
    elif d in ("us_thumb", "us_dump", "us_ck"):
        page = {"us_thumb": "thumb", "us_dump": "dump", "us_ck": "ck"}[d]
    elif d.startswith("us_clr:"):
        if arg in ("name_swap", "prefix", "suffix", "caption"):
            await us.set_rule(uid, arg, "")
            page, key = "rule", arg
        elif arg == "thumb":
            await us.del_thumb(uid)
            page = "thumb"
        elif arg == "dump":
            await us.set_dump(uid, 0)
            page = "dump"
        elif arg == "cookies":
            await us.del_cookie(uid)
            page = "ck"
        toast = "Removed"
    elif d == "us_deldump":
        await us.set_dump(uid, 0)
    elif d == "us_cktoggle":
        await us.set_use_default(uid, not prefs.get("use_default_cookie"))
        page, toast = "ck", "Saved"
    elif d == "us_ckdel":
        await us.del_cookie(uid)
        page, toast = "ck", "Removed"
    elif d == "us_here":
        try:
            probe = await app.send_message(chat_id, "✅ Leech dump set.")
            await probe.delete()
            await us.set_dump(uid, chat_id)
            toast = "Dump set to this chat"
        except Exception as e:
            return await cq.answer(f"Bot can't post here: {e}"[:190], show_alert=True)
        page = "dump"
    elif d.startswith("us_set:"):
        page = {"thumb": "thumb", "dump": "dump", "cookies": "ck"}.get(arg, "rule")
        key = arg if page == "rule" else None
        _US_PENDING[(chat_id, uid)] = {"key": arg, "msg": cq.message, "ts": time.time(), "page": page, "name": name}
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✖️ Cancel", callback_data={"rule": f"us_rule:{arg}", "thumb": "us_thumb", "dump": "us_dump", "ck": "us_ck"}[page])]])
        try:
            await cq.edit_message_text(f"⌬ {_PROMPTS[arg]}\n\n<i>Waiting {_US_PENDING_TTL}s… or /cancel</i>",
                                       parse_mode=enums.ParseMode.HTML, reply_markup=kb)
        except Exception:
            pass
        return await cq.answer()

    text, kb = await _render_menu(await us.get(uid), page, name, key)
    try:
        await cq.edit_message_text(text, parse_mode=enums.ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass
    await cq.answer(toast or "")


def _us_pending_filter(_, __, m):
    if not m.from_user:
        return False
    p = _US_PENDING.get((m.chat.id, m.from_user.id))
    if not p:
        return False
    if time.time() - p["ts"] > _US_PENDING_TTL:
        _US_PENDING.pop((m.chat.id, m.from_user.id), None)
        return False
    if m.text and m.text.startswith("/"):
        return m.text.split()[0].split("@")[0].lower() == "/cancel"
    return True


async def settings_input_handler(app, m: Message):
    """Next message after Set/Add on a settings button: text, photo or cookies file."""
    k = (m.chat.id, m.from_user.id)
    p = _US_PENDING.pop(k, None)
    uid = m.from_user.id
    if not p:
        return
    key, menu = p["key"], p["msg"]
    err, delete_input = None, False
    text = (m.text or "").strip()
    try:
        if text.lower().split("@")[0] == "/cancel":
            err = "Cancelled."
        elif key in ("name_swap", "prefix", "suffix", "caption"):
            if not text:
                err = "Send text, please."
            elif key == "caption" and validate_template(text):
                err = validate_template(text)
            elif key == "name_swap" and validate_swap(text):
                err = validate_swap(text)
            else:
                await us.set_rule(uid, key, text)
        elif key == "thumb":
            ok = m.photo or (m.document and (m.document.mime_type or "").startswith("image/"))
            if not ok:
                err = "That is not a photo."
            else:
                buf = await app.download_media(m, in_memory=True)
                await us.set_thumb(uid, bytes(buf.getbuffer()))
        elif key == "dump":
            if text.lower() in ("here", "this"):
                cid = m.chat.id
            else:
                try:
                    cid = int(text)
                except ValueError:
                    cid = None
            if cid is None:
                err = "Send a numeric chat id like -1001234567890, or `here`."
            else:
                probe = await app.send_message(cid, "✅ Leech dump set.")
                try:
                    await probe.delete()
                except Exception:
                    pass
                await us.set_dump(uid, cid)
        elif key == "cookies":
            delete_input = True
            if not m.document:
                err = "Send the cookies.txt as a file."
            else:
                buf = await app.download_media(m.document, in_memory=True)
                err = us.valid_cookies(bytes(buf.getbuffer()))
                if not err:
                    await us.set_cookie(uid, bytes(buf.getbuffer()))
    except Exception as e:
        err = f"{e}"[:200]
    if delete_input or key in ("name_swap", "prefix", "suffix", "caption", "thumb", "dump"):
        try:
            await m.delete()                 # keep the chat clean (cookies = login, always delete)
        except Exception:
            pass
    page = p["page"]
    rk = key if page == "rule" else None
    body, kb = await _render_menu(await us.get(uid), page, p["name"], rk)
    if err:
        body = f"❌ {_html.escape(err)}\n\n" + body if err != "Cancelled." else body
    try:
        await menu.edit_text(body, parse_mode=enums.ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass
    raise StopPropagation


# ================= OWNER TOOLS: restart, log, authorize =================

RESTART_FILE = ".restartmsg"


async def restart_handler(_, m: Message):
    _, uid = _who(m)
    if not _is_owner(uid):
        return await reply_message_async(m, "⛔ Owner only.", parse_mode=None)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Yes!", callback_data="botrestart confirm"),
                                InlineKeyboardButton("No!", callback_data="botrestart cancel")]])
    await reply_message_async(m, "<i>Are you really sure you want to restart the bot ?</i>",
                              parse_mode=enums.ParseMode.HTML, reply_markup=kb)


async def restart_callback_handler(app, cq: CallbackQuery):
    uid = cq.from_user.id if cq.from_user else 0
    if not _is_owner(uid):
        return await cq.answer("Owner only.", show_alert=True)
    if cq.data.endswith("cancel"):
        await cq.answer()
        try:
            return await cq.message.delete()
        except Exception:
            return
    await cq.answer("Restarting…")
    try:
        await cq.edit_message_text("<i>Restarting...</i>", parse_mode=enums.ParseMode.HTML)
    except Exception:
        pass
    # drop every running transfer so nothing is orphaned in aria2 / qBittorrent
    try:
        for dl in await asyncio.to_thread(ARIA2_API.get_downloads):
            try:
                await asyncio.to_thread(ARIA2_API.remove, [dl], force=True, files=True)
            except Exception:
                pass
    except Exception:
        pass
    try:
        if qb.QBIT_AVAILABLE and await qb.ping():
            c = await qb.get_client()
            hashes = [t.hash for t in await c.torrents.info()]
            if hashes:
                await c.torrents.delete(hashes, True)
    except Exception:
        pass
    try:
        with open(RESTART_FILE, "w") as f:
            json.dump([cq.message.chat.id, cq.message.id], f)
    except Exception:
        pass
    await asyncio.sleep(1)
    # restart = pull the latest code first (update.py --run), then start the bot again
    if os.path.isfile("update.py"):
        os.execl(sys.executable, sys.executable, "update.py", "--run")
    os.execl(sys.executable, sys.executable, *sys.argv)


async def log_handler(app, m: Message):
    _, uid = _who(m)
    if not _is_owner(uid):
        return await reply_message_async(m, "⛔ Owner only.", parse_mode=None)
    if not os.path.exists("bot.log"):
        return await reply_message_async(m, "No bot.log yet.", parse_mode=None)
    tail = "bot.tail.log"
    def cut():
        with open("bot.log", "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 1_500_000))
            data = f.read()
        with open(tail, "wb") as f:
            f.write(data)
    await asyncio.to_thread(cut)
    try:
        await app.send_document(m.chat.id, tail, caption="📑 Bot log (last 1.5MB)", reply_to_message_id=m.id)
    finally:
        await asyncio.to_thread(_rm_path, tail)


async def _auth_cmd(m: Message, grant: bool):
    _, uid = _who(m)
    if not _is_owner(uid):
        return await reply_message_async(m, "⛔ Owner only.", parse_mode=None)
    r = m.reply_to_message
    if r and r.from_user:
        target, label = r.from_user.id, f"user {r.from_user.id}"
        lst = config.AUTH_USERS
    else:
        target, label = m.chat.id, f"chat {m.chat.id}"
        lst = config.AUTH_CHATS
    if grant and target not in lst:
        lst.append(target)
    elif not grant and target in lst:
        lst.remove(target)
    await us.save_auth(config.AUTH_USERS, config.AUTH_CHATS)
    await reply_message_async(m, f"{'✅ Authorized' if grant else '🗑 Removed'} {label}.", parse_mode=None)


async def authorize_handler(_, m: Message):
    await _auth_cmd(m, True)


async def unauthorize_handler(_, m: Message):
    await _auth_cmd(m, False)


# Leechv2-style "/" menu. First name of each command is what Telegram lists.
BOT_COMMANDS = [
    ("leech", "[link/file] Leech files to Upload to Telegram"),
    ("unzipleech", "[link/file] Leech and extract archive"),
    ("qbleech", "[magnet/torrent] Leech files to Upload to Telegram using qbit"),
    ("qbunzipleech", "[magnet/torrent] QBit Leech and extract archive"),
    ("aria", "[magnet/torrent] Leech a magnet using Aria2"),
    ("ytdlleech", "[link] Leech YouTube, m3u8, Social Media and yt-dlp supported urls"),
    ("usetting", "User personal settings"),
    ("setthumb", "[reply to photo] Set your custom thumbnail"),
    ("setdump", "[chat_id|here] Set your leech dump chat"),
    ("setswap", "[pattern:replacement|...] Filename Name Swap (regex)"),
    ("setprefix", "[text] Filename prefix"),
    ("setsuffix", "[text] Filename suffix"),
    ("setcaption", "[template] Leech caption"),
    ("setcookies", "[reply to cookies.txt] Set yt-dlp cookies"),
    ("delcookies", "Remove your yt-dlp cookies"),
    ("ping", "Ping Bot to test Response Speed"),
    ("status", "[id/me] Tasks Status of Bot"),
    ("stats", "Bot, OS, Repo & System full Statistics"),
    ("cancelall", "Cancel all Tasks on the Bot"),
    ("help", "Detailed help usage of the bot"),
    ("authorize", "[OWNER] Authorize a chat or a replied user"),
    ("unauthorize", "[OWNER] Remove authorization"),
    ("log", "[OWNER] Get Bot Logs for Internal Working"),
    ("restart", "[OWNER] Reboot bot"),
]


async def on_startup(app):
    """Called once after the client connects: saved auth, command menu, restart notice."""
    # 1) command menu FIRST + retried: a MongoDB / network hiccup below must never block it
    if config.SET_COMMANDS:
        cmds = [BotCommand(n[:32].lower(), d[:256]) for n, d in BOT_COMMANDS]
        # Telegram shows the MOST SPECIFIC list: an old list set for private chats / groups (or by
        # BotFather) hides the default one. So push the same list to every scope, each one on its own
        # (one failing scope must never block the others - default scope goes first).
        scopes = [("default", BotCommandScopeDefault()), ("private", BotCommandScopeAllPrivateChats()),
                  ("groups", BotCommandScopeAllGroupChats()), ("admins", BotCommandScopeAllChatAdministrators())]
        okay = []
        for sname, sc in scopes:
            for attempt in range(1, 4):
                try:
                    if sname != "default":
                        try:
                            await app.delete_bot_commands(scope=sc)      # drop stale list first (best effort)
                        except Exception:
                            pass
                    await app.set_bot_commands(cmds, scope=sc)
                    okay.append(sname)
                    break
                except FloodWait as e:
                    print(f"⏳ set_bot_commands[{sname}] FloodWait {e.value}s")
                    await asyncio.sleep(int(e.value) + 1)
                except Exception as e:
                    print(f"⚠️ set_bot_commands[{sname}] failed (try {attempt}/3): {e!r}")
                    await asyncio.sleep(3 * attempt)
        if "default" in okay:
            print(f"✅ Bot command menu set ({len(cmds)} commands; scopes: {', '.join(okay)})")
        else:
            print("❌ Bot command menu NOT set - use BotFather /setcommands with the list in the README")
    else:
        print("ℹ️ SET_COMMANDS is off - command menu not pushed")

    # live public tracker list -> qBit + Aria2 (background, built-in list works offline)
    try:
        asyncio.create_task(trackers.auto_refresh(qb.set_trackers))
    except Exception as e:
        print(f"⚠️ tracker refresh not started: {e!r}")

    # 2) saved auth / cookies (MongoDB) - each step isolated
    try:
        users, chats = await us.load_auth()
        for u in users:
            if u not in config.AUTH_USERS:
                config.AUTH_USERS.append(u)
        for c in chats:
            if c not in config.AUTH_CHATS:
                config.AUTH_CHATS.append(c)
    except Exception as e:
        print(f"⚠️ load_auth failed: {e!r}")
    try:
        if await us.load_default_cookie():
            print("✅ Default yt-dlp cookies restored from MongoDB")
    except Exception as e:
        print(f"⚠️ load_default_cookie failed: {e!r}")

    if os.path.exists(RESTART_FILE):
        try:
            chat_id, msg_id = json.load(open(RESTART_FILE))
            now = time.strftime("%d/%m/%y"), time.strftime("%I:%M:%S %p"), time.strftime("%Z") or "UTC"
            upd = ""
            try:
                with open(".update_info", encoding="utf-8") as f:
                    upd = f.read().strip()
                os.remove(".update_info")
            except OSError:
                pass
            await app.edit_message_text(
                chat_id, msg_id,
                "<blockquote><b><i>Restarted Successfully!</i></b></blockquote>\n"
                f" • <b>Date:</b> {now[0]}\n • <b>Time:</b> {now[1]}\n • <b>TimeZone:</b> {now[2]}"
                + (f"\n • <b>Repo:</b> <code>{_html.escape(upd)}</code>" if upd else ""),
                parse_mode=enums.ParseMode.HTML)
        except Exception as e:
            print(f"⚠️ restart notice failed: {e}")
        finally:
            _rm_path(RESTART_FILE)

    # 3) keep qBittorrent alive (it gets OOM-killed on small hosts) and tell the owner when it was restarted
    async def _qb_event(ok):
        if config.OWNER_ID != _OWNER_PLACEHOLDER:
            await app.send_message(config.OWNER_ID, "⚠️ qBittorrent had stopped (probably out of RAM) — " +
                                   ("restarted, running torrents are re-attached." if ok else "restart FAILED, check qbit.log."))
    asyncio.create_task(qb.supervise(_qb_event))

    # 4) tasks that were running when the bot crashed / was OOM-killed / restarted
    asyncio.create_task(resume_tasks(app))


# ================= RESUME AFTER CRASH / OOM / RESTART =================

class _ShimMsg:
    """Stand-in for the original command message when Telegram will not give it back."""
    def __init__(self, app, chat_id, msg_id, uid, first):
        self._app = app
        self.id = msg_id
        self.chat = types.SimpleNamespace(id=chat_id, type=None)
        self.from_user = types.SimpleNamespace(id=uid, first_name=first) if uid else None
        self.sender_chat = None

    async def reply(self, text, parse_mode=None, reply_markup=None, **kw):
        return await self._app.send_message(self.chat.id, text, parse_mode=parse_mode, reply_markup=reply_markup)


async def _resume_one(app, rec, i, first_in_chat):
    await asyncio.sleep(i * 2.5)                              # stagger: aria2 / qBit / Telegram are not hammered
    try:
        m = None
        try:
            m = await app.get_messages(rec["chat_id"], rec["msg_id"])
            if not m or getattr(m, "empty", False) or not getattr(m, "from_user", None):
                m = None
        except Exception:
            m = None
        if m is None:
            m = _ShimMsg(app, rec["chat_id"], rec["msg_id"], rec.get("uid", 0), rec.get("first", "User"))
        kind, ex, rn, zp = rec["kind"], rec.get("extract"), rec.get("rename"), rec.get("zip")
        if kind == "url":
            await _leech_one(app, m, rec["link"], None, ex, rn, zp, new_dash=first_in_chat, rec=rec)
        elif kind == "tg":
            src = await app.get_messages(rec["src_chat"], rec["src_id"])
            if not src or getattr(src, "empty", False):
                raise RuntimeError("the original Telegram file message is gone")
            await _leech_one(app, m, None, src, ex, rn, zp, new_dash=first_in_chat, rec=rec)
        elif kind == "qb":
            data = base64.b64decode(rec["torrent_b64"]) if rec.get("torrent_b64") else None
            await _qb_one(app, m, rec.get("link"), data, ex, rn, zp, new_dash=first_in_chat, rec=rec)
        elif kind == "aria":
            tpath = None
            if rec.get("torrent_b64"):
                tpath = os.path.join(GLOBAL_STATE["DOWNLOAD_DIR"], f"tor_resume_{rec['id']}.torrent")
                os.makedirs(os.path.dirname(tpath), exist_ok=True)
                await asyncio.to_thread(Path(tpath).write_bytes, base64.b64decode(rec["torrent_b64"]))
            await _aria_torrent_one(app, m, rec.get("link"), tpath, ex, rn, zp, rec=rec)
        else:
            raise RuntimeError(f"unknown task kind {kind}")
        await taskstore.remove(rec["id"])          # call returned = task over (even an early failure): no ghost
    except Exception as e:
        print(f"❌ resume of {rec.get('id')} failed: {e!r}")
        await taskstore.remove(rec["id"])
        try:
            await app.send_message(rec["chat_id"], f"❌ Could not resume a task after the restart: {e}")
        except Exception:
            pass


async def resume_tasks(app):
    """Re-start every task that was running when the bot died. Called once after startup."""
    if not config.RESUME_TASKS:
        return
    try:
        recs = await taskstore.load()
    except Exception as e:
        print(f"⚠️ resume: could not read the task store: {e!r}")
        return
    if not recs:
        return
    # engines (aria2 / qBit) come up just before the bot; give them a moment
    for _ in range(20):
        try:
            await asyncio.to_thread(ARIA2_API.get_global_options)
            break
        except Exception:
            await asyncio.sleep(1.5)

    todo, gave_up = [], []
    for r in recs:
        r["tries"] = int(r.get("tries", 0)) + 1
        if r["tries"] > config.RESUME_MAX_TRIES:
            gave_up.append(r)                                  # keeps crashing the bot: stop retrying it
        else:
            todo.append(r)
            await taskstore.add(r)                             # persist the new try count first
    for r in gave_up:
        await taskstore.remove(r["id"])
    # tell every affected user: mention in the chat they started it in + a PM copy
    by_user = {}
    for r in todo:
        by_user.setdefault((r["chat_id"], r.get("uid", 0), r.get("first", "User")), []).append(r)
    for (chat_id, uid, first), rs in by_user.items():
        lines = "\n".join(f"{i}. <code>{_html.escape(str(r.get('label') or r['kind'])[:60])}</code>"
                          f"{' · try ' + str(r['tries']) if r['tries'] > 1 else ''}"
                          for i, r in enumerate(rs[:10], 1))
        more = f"\n… and {len(rs) - 10} more" if len(rs) > 10 else ""
        text = (f"♻️ <b>Bot restarted</b> — {_mention(first, uid)}, your <b>{len(rs)}</b> interrupted "
                f"task(s) are being restarted:\n{lines}{more}\n"
                "<i>Partial files continue if still on disk, otherwise the task starts over.</i>")
        try:
            await app.send_message(chat_id, text, parse_mode=enums.ParseMode.HTML)
        except Exception as e:
            print(f"⚠️ resume notice to chat {chat_id} failed: {e!r}")
        if uid and uid != chat_id:                                   # started in a group -> PM too
            try:
                await app.send_message(uid, text.replace(f"{_mention(first, uid)}, your", "your"),
                                       parse_mode=enums.ParseMode.HTML)
            except Exception:
                pass                                                 # user never opened the bot / blocked it
    for r in gave_up:
        try:
            await app.send_message(r["chat_id"], f"⚠️ Gave up on a task after {config.RESUME_MAX_TRIES} restarts "
                                                 f"(it keeps crashing the bot): <code>{_html.escape(str(r.get('link') or r['kind'])[:120])}</code>",
                                   parse_mode=enums.ParseMode.HTML)
        except Exception:
            pass
    seen = set()
    for i, r in enumerate(todo):
        first = r["chat_id"] not in seen
        seen.add(r["chat_id"])
        asyncio.create_task(_resume_one(app, r, i, first))
    print(f"♻️ Resuming {len(todo)} interrupted task(s), gave up on {len(gave_up)}")


# ================= REGISTRATION =================

def register_handlers(app, aria2_api, state_vars):
    global ARIA2_API, GLOBAL_STATE
    ARIA2_API = aria2_api
    GLOBAL_STATE = state_vars

    # command names follow Leechv2's BotCommands exactly
    cmd = filters.command
    app.on_message(cmd("start"))(start_handler)
    app.on_message(cmd(["help", "h"]))(help_handler)
    app.on_message(cmd("ping"))(ping_handler)
    app.on_message(cmd(["cancelall", "call"]))(cancelall_handler)
    app.on_message(filters.regex(r"^/(?:cancel|c)\d*_\S+"))(cancel_handler)
    app.on_message(cmd(["restart", "r", "restartall"]))(restart_handler)
    app.on_message(cmd("log"))(log_handler)
    app.on_message(cmd(["authorize", "a"]))(authorize_handler)
    app.on_message(cmd(["unauthorize", "ua"]))(unauthorize_handler)

    app.on_callback_query(filters.regex("^status_"))(status_callback_handler)
    app.on_callback_query(filters.regex("^dash_"))(dashboard_callback_handler)
    app.on_callback_query(filters.regex("^st_"))(stats_callback_handler)
    app.on_callback_query(filters.regex("^us_"))(settings_callback_handler)
    app.on_callback_query(filters.regex("^ytq "))(ytq_callback_handler)
    app.on_callback_query(filters.regex("^botrestart"))(restart_callback_handler)

    app.on_message(cmd(["settings", "usetting", "us"]))(settings_handler)
    app.on_message(filters.create(_us_pending_filter), group=-2)(settings_input_handler)
    app.on_message(cmd("setthumb"))(setthumb_handler)
    app.on_message(cmd("delthumb"))(delthumb_handler)
    app.on_message(cmd("setdump"))(setdump_handler)
    app.on_message(cmd("deldump"))(deldump_handler)
    app.on_message(cmd("setswap"))(setswap_handler)
    app.on_message(cmd("setprefix"))(setprefix_handler)
    app.on_message(cmd("setsuffix"))(setsuffix_handler)
    app.on_message(cmd("setcaption"))(setcaption_handler)
    app.on_message(cmd("setcookies"))(setcookies_handler)
    app.on_message(cmd("delcookies"))(delcookies_handler)

    @app.on_message(cmd(["leech", "l", "unzipleech", "uzl"]))
    async def leech_wrapper(client, message):
        await leech_handler(client, message)

    @app.on_message(cmd(["qbleech", "ql", "qb", "qbunzipleech", "quzl"]))
    async def qb_wrapper(client, message):
        await qb_handler(client, message)

    @app.on_message(cmd(["aria", "al"]))
    async def aria_wrapper(client, message):
        await ql_handler(client, message)

    @app.on_message(cmd(["ytdl", "y", "ytdlleech", "yl"]))
    async def ytdl_wrapper(client, message):
        await ytdl_handler(client, message)

    @app.on_message(cmd(["status", "s", "statusall", "sall"]))
    async def status_wrapper(client, message):
        await status_handler(client, message)

    @app.on_message(cmd(["stats", "st"]))
    async def stats_wrapper(client, message):
        await stats_handler(client, message)
