"""
Melune — Telegram VC Music Bot (single file).

Requires (requirements.txt):
    kurigram>=2.1.38      # pyrogram-compatible fork, imports as `pyrogram`
    tgcrypto
    py-tgcalls>=2.1.0
    yt-dlp>=2024.10.0
    python-dotenv>=1.0.1
    Pillow
    aiohttp

Setup:
    1. Fill in .env (see .env.example) — API_ID, API_HASH, BOT_TOKEN,
       SESSION_STRING (generate with generate_session.py), FORCE_SUB_CHANNEL,
       FORCE_SUB_GROUP.
    2. Add both the bot AND the assistant account to your group.
    3. Start a voice chat in the group manually first.
    4. python bot.py
"""

import os
import asyncio
import signal
from aiohttp import web
import logging
import tempfile
import shutil
import atexit
import io
import time
import secrets
import re
import urllib.request
from PIL import Image, ImageOps, ImageDraw, ImageFont
from pathlib import Path

# Compatibility for libraries expecting a current loop at import time.
LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(LOOP)
from collections import deque, defaultdict, OrderedDict

from dotenv import load_dotenv

from pyrogram import Client, filters, enums
from pyrogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from pyrogram.errors import UserNotParticipant

from pytgcalls import PyTgCalls, filters as call_filters
from pytgcalls.types import MediaStream, AudioQuality
from pytgcalls.exceptions import NoActiveGroupCall

import yt_dlp

# =====================================================================
# CONFIG
# =====================================================================

load_dotenv()

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
SESSION_STRING = os.getenv("SESSION_STRING", "")

FORCE_SUB_CHANNEL = os.getenv("FORCE_SUB_CHANNEL", "pvthex")
FORCE_SUB_GROUP = os.getenv("FORCE_SUB_GROUP", "kernelproto")

DOWNLOADS_DIR = os.getenv("DOWNLOADS_DIR", "downloads")
os.makedirs(DOWNLOADS_DIR, exist_ok=True)
CACHE = Path(tempfile.mkdtemp(prefix="melune-", dir=os.getenv("MELUNE_CACHE_DIR") or None)).resolve()
atexit.register(shutil.rmtree, CACHE, ignore_errors=True)
if not all((API_ID, API_HASH, BOT_TOKEN, SESSION_STRING)):
    raise SystemExit("Missing API_ID, API_HASH, BOT_TOKEN or SESSION_STRING in .env")
if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
    raise SystemExit("Install FFmpeg and FFprobe and add them to PATH")

# ---------------------------------------------------------------------
# YouTube extraction hardening
# ---------------------------------------------------------------------
# Render (and most cloud hosts) serve from well-known datacenter IP ranges
# that YouTube rate-limits/blocks much more aggressively than a home IP —
# this is what produces the 429 -> 403 -> "Failed to extract any player
# response" chain. Two mitigations:
#   1. player_client fallback list — "android"/"ios"/"tv" clients use a
#      different auth path than "web" and are far less likely to hit the
#      PO-token / JS-challenge wall that triggered the 403 here.
#   2. optional cookies — if YouTube keeps blocking even with (1), export
#      cookies.txt from a logged-in browser session (Netscape format),
#      base64 it (`base64 -w0 cookies.txt`), and set it as the
#      MELUNE_YT_COOKIES_B64 env var (Render -> Environment -> Secret File
#      works too, see README). Authenticated requests are rate-limited far
#      more leniently than anonymous datacenter ones.
_cookiefile = None
_cookies_b64 = os.getenv("MELUNE_YT_COOKIES_B64", "")
if _cookies_b64:
    import base64
    _cookiefile = str(CACHE / "cookies.txt")
    with open(_cookiefile, "wb") as _f:
        _f.write(base64.b64decode(_cookies_b64))

YTDLP_PLAYER_CLIENTS = [
    c.strip() for c in os.getenv("MELUNE_YT_PLAYER_CLIENTS", "android,ios").split(",") if c.strip()
]
# Kept to 2 clients on purpose. Each extra client in the list is a full
# extra network round-trip to YouTube's player endpoint (yt-dlp queries
# every listed client to merge available formats before picking one) — 4
# clients means ~4x the requests for every single /play. android/ios also
# don't need JS-signature solving, unlike web/web_safari/tv, which spin up
# the deno runtime per request (added latency for no benefit here, since
# android/ios alone already fixed the 403s). Add more back via
# MELUNE_YT_PLAYER_CLIENTS only if android+ios start getting blocked again.


def ytdlp_base_opts() -> dict:
    """Common yt-dlp options shared by every call (search AND download)."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 3,
    }
    if _cookiefile:
        opts["cookiefile"] = _cookiefile
    return opts


def ytdlp_download_opts() -> dict:
    """Options for actually fetching a video's audio (not search).

    The player_client override is ONLY safe here. YouTube's search endpoint
    (/youtubei/v1/search) is not served by the android/ios/tv innertube
    clients — forcing them on search silently returns zero results (this is
    what caused "No matching tracks found" on every query). The player page
    (what download hits) is a separate endpoint that DOES support client
    override, and that's the one that was hitting the 403/PO-token wall.
    """
    return {
        **ytdlp_base_opts(),
        "extractor_args": {"youtube": {"player_client": YTDLP_PLAYER_CLIENTS}},
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/125.0.0.0 Mobile Safari/537.36"
        },
    }

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("musicbot")


# =====================================================================
# CLIENTS
# =====================================================================

bot = Client("music_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, parse_mode=enums.ParseMode.DISABLED)
assistant = Client("assistant", api_id=API_ID, api_hash=API_HASH, session_string=SESSION_STRING)
call_py = PyTgCalls(assistant)


# =====================================================================
# TRACK MODEL + QUEUE STATE
# =====================================================================

class Track:
    __slots__ = ("title", "duration", "url", "file_path", "thumbnail", "requested_by", "artist", "seconds")

    def __init__(self, title, duration, url, file_path, thumbnail=None, requested_by=None, artist=None, seconds=0):
        self.title = title
        self.duration = duration
        self.url = url
        self.file_path = file_path
        self.thumbnail = thumbnail
        self.requested_by = requested_by
        self.artist = artist or "Unknown artist"
        self.seconds = seconds or 0


queues: dict[int, deque] = {}
active: dict[int, bool] = {}
locks = defaultdict(asyncio.Lock)
request_locks = defaultdict(asyncio.Lock)
current = {}
started = {}
paused_at = {}
cards = {}
card_locks = defaultdict(asyncio.Lock)
generations = defaultdict(int)
download_slots = asyncio.Semaphore(max(1, min(2, int(os.getenv("MELUNE_DOWNLOAD_SLOTS", "1")))))
autoplay = defaultdict(lambda: True)
prefetch = {}
history = defaultdict(lambda: deque(maxlen=30))
background = set()
TREND_QUERY = os.getenv("AUTOPLAY_QUERY", "latest popular Hindi Punjabi songs official audio")
PREFETCH_ENABLED = os.getenv("MELUNE_PREFETCH", "1") == "1"
ARTWORK_ENABLED = os.getenv("MELUNE_ARTWORK", "1") == "1"
DOWNLOAD_RATE = int(os.getenv("MELUNE_DOWNLOAD_RATE", "262144"))

def spawn(coro):
    task = asyncio.create_task(coro)
    background.add(task)
    task.add_done_callback(background.discard)
    return task


def cleanup(track):
    if track:
        shutil.rmtree(Path(track.file_path).parent, ignore_errors=True)


def error_reason(e: Exception, limit: int = 300) -> str:
    """Short, chat-safe description of an exception — so failures are
    visible right in Telegram instead of needing to dig through Render's
    log viewer (which lags/truncates and is easy to lose the right line
    in). Full traceback still goes to logger.exception() as before."""
    text = str(e).strip()
    # yt-dlp errors are often multi-line with the useful part on the last
    # line (e.g. "ERROR: [youtube] <id>: <actual reason>")
    text = text.splitlines()[-1].strip() if text else type(e).__name__
    text = text.replace(str(CACHE), "<cache>")
    if _cookiefile:
        text = text.replace(_cookiefile, "<cookies>")
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text or type(e).__name__


def get_queue(chat_id: int) -> deque:
    if chat_id not in queues:
        queues[chat_id] = deque()
    return queues[chat_id]


def format_duration(seconds) -> str:
    if not seconds:
        return "Live/Unknown"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# =====================================================================
# YOUTUBE SEARCH / DOWNLOAD
# =====================================================================

def _search_and_download(query: str) -> dict:
    folder = Path(tempfile.mkdtemp(dir=CACHE))
    opts = {
        **ytdlp_download_opts(),
        # Cap bitrate — pytgcalls re-encodes to opus for the VC stream
        # anyway, so there's no point fetching a 256kbps+ source just to
        # throw the extra bits away. Smaller download = faster every time.
        "format": "bestaudio[abr<=160]/bestaudio/best",
        "outtmpl": str(folder / "audio.%(ext)s"),
        "noplaylist": True, "default_search": "ytsearch1",
        # 4 parallel fragment downloads instead of 1 — only throttled back
        # down via ratelimit below when another chat is actively streaming.
        "concurrent_fragment_downloads": 4, "max_filesize": 100 * 1024 * 1024,
        "match_filter": yt_dlp.utils.match_filter_func("duration <= 1800 & !is_live"),
    }
    try:
        if DOWNLOAD_RATE > 0 and any(active.values()):
            opts["ratelimit"] = DOWNLOAD_RATE
        last_error = None
        for attempt in range(3):
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(query, download=True)
                if info and "entries" in info:
                    info = next((x for x in info["entries"] if x), None)
                if not info:
                    raise ValueError("No playable track found (maximum 30 minutes)")
                path = Path(ydl.prepare_filename(info))
                if not path.is_file():
                    raise ValueError("Audio download did not complete")
                return dict(title=info.get("title", "Unknown"), duration=info.get("duration", 0),
                            url=info.get("webpage_url", query), thumbnail=info.get("thumbnail"),
                            artist=info.get("artist") or info.get("uploader") or info.get("channel"),
                            file_path=str(path))
            except (yt_dlp.utils.DownloadError, yt_dlp.utils.ExtractorError) as e:
                last_error = e
                logger.warning("yt-dlp attempt %s/3 failed: %s", attempt + 1, e)
                time.sleep(2 * (attempt + 1))  # backoff before retrying (429 cooldown)
        raise last_error
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


async def get_track(query: str, requested_by: str = None) -> Track:
    logger.info("Audio download queued")
    async with download_slots:
        logger.info("Audio download started")
        data = await asyncio.to_thread(_search_and_download, query)
        logger.info("Audio download completed: %s bytes", Path(data["file_path"]).stat().st_size)
    return Track(
        title=data["title"],
        duration=format_duration(data["duration"]),
        url=data["url"],
        file_path=data["file_path"],
        thumbnail=data["thumbnail"],
        requested_by=requested_by, artist=data["artist"], seconds=data["duration"],
    )


# =====================================================================
# VC PLAYBACK CONTROL
# =====================================================================

async def join_and_play(chat_id, track):
    try:
        logger.info("VC play requested for chat %s", chat_id)
        await call_py.play(chat_id, MediaStream(track.file_path,
            audio_parameters=AudioQuality.HIGH))
    except NoActiveGroupCall as exc:
        raise RuntimeError("Start a voice chat in the group first") from exc
    logger.info("VC play accepted for chat %s", chat_id)
    cleanup(current.get(chat_id))
    current[chat_id] = track
    active[chat_id] = True
    started[chat_id] = time.monotonic()
    paused_at.pop(chat_id, None)
    history[chat_id].append(track.url)
    if PREFETCH_ENABLED and autoplay[chat_id] and not get_queue(chat_id):
        schedule_prefetch(chat_id)

async def enqueue(chat_id, track, generation):
    async with locks[chat_id]:
        if generation != generations[chat_id]:
            raise RuntimeError("Request cancelled by stop")
        q = get_queue(chat_id)
        if len(q) >= 20:
            raise RuntimeError("Queue is full (20 tracks)")
        if not active.get(chat_id) or chat_id not in current:
            if q:
                q.append(track)
                await _next(chat_id)
                return 0 if current.get(chat_id) is track else len(q)
            await join_and_play(chat_id, track)
            return 0
        q.append(track)
        await discard_prefetch(chat_id)
        return len(q)

def schedule_prefetch(chat_id):
    if chat_id not in prefetch and autoplay[chat_id]:
        prefetch[chat_id] = spawn(fetch_auto(chat_id, generations[chat_id]))

async def fetch_auto(chat_id, generation):
    track = None
    try:
        results = await search_tracks(TREND_QUERY)
        for item in results:
            if item["url"] in history[chat_id]:
                continue
            try:
                track = await get_track(item["url"], "autoplay")
                break
            except Exception:
                logger.warning("Autoplay candidate unavailable")
        if generation != generations[chat_id] or not autoplay[chat_id]:
            cleanup(track)
            return None
        return track
    except Exception:
        logger.exception("Autoplay preparation failed")
        cleanup(track)
        return None

async def discard_prefetch(chat_id):
    task = prefetch.pop(chat_id, None)
    if task:
        async def discard():
            try:
                cleanup(await task)
            except Exception:
                logger.exception("Prefetch cleanup failed")
        spawn(discard())

async def _next(chat_id):
    q = get_queue(chat_id)
    while q:
        track = q.popleft()
        try:
            await join_and_play(chat_id, track)
            return track
        except Exception:
            logger.exception("Could not play queued track")
            cleanup(track)
    if autoplay[chat_id]:
        schedule_prefetch(chat_id)
        task = prefetch.pop(chat_id, None)
        if task and task.done():
            track = task.result()
            if track:
                try:
                    await join_and_play(chat_id, track)
                    return track
                except Exception:
                    cleanup(track)
                    logger.exception("Autoplay failed")
        elif task:
            generation = generations[chat_id]
            async def finish():
                track = await task
                if not track:
                    return
                async with locks[chat_id]:
                    if generation != generations[chat_id] or not autoplay[chat_id] or active.get(chat_id) or get_queue(chat_id):
                        cleanup(track)
                        return
                    try:
                        await join_and_play(chat_id, track)
                    except Exception:
                        cleanup(track)
                        logger.exception("Autoplay failed")
                        return
                await send_card(chat_id, track)
            spawn(finish())
    await _leave(chat_id)
    return None

async def _leave(chat_id):
    active[chat_id] = False
    started.pop(chat_id, None)
    paused_at.pop(chat_id, None)
    try:
        await call_py.leave_call(chat_id)
    except Exception:
        logger.debug("Leave failed", exc_info=True)
    cleanup(current.pop(chat_id, None))

async def play_next(chat_id):
    async with locks[chat_id]:
        return await _next(chat_id)

async def skip(chat_id):
    return await play_next(chat_id)

async def stop(chat_id):
    async with locks[chat_id]:
        generations[chat_id] += 1
        await discard_prefetch(chat_id)
        for token, entry in list(selections.items()):
            if entry[1] == chat_id:
                selections.pop(token, None)
        q = get_queue(chat_id)
        while q:
            cleanup(q.popleft())
        await _leave(chat_id)

async def pause(chat_id):
    async with locks[chat_id]:
        if active.get(chat_id):
            await call_py.pause(chat_id)
            paused_at.setdefault(chat_id, time.monotonic())

async def resume(chat_id):
    async with locks[chat_id]:
        if active.get(chat_id):
            await call_py.resume(chat_id)
            if chat_id in paused_at:
                started[chat_id] += time.monotonic() - paused_at.pop(chat_id)

@call_py.on_update(call_filters.stream_end())
async def _on_stream_end(_, update):
    chat_id = update.chat_id
    kind = getattr(update, "stream_type", None)
    if kind is not None and "video" in str(getattr(kind, "name", kind)).lower():
        return
    observed = current.get(chat_id)
    async with locks[chat_id]:
        if observed is None or current.get(chat_id) is not observed:
            return
        nxt = await _next(chat_id)
    if nxt:
        try:
            await send_card(chat_id, nxt)
        except Exception:
            logger.exception("Could not send now-playing message")


# =====================================================================
# UI — AESTHETIC TEXT + KEYBOARDS
# =====================================================================

def join_required_text() -> str:
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━┓\n"
        "   ◈  A C C E S S   L O C K E D  ◈\n"
        "┗━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        "❖ Is bot ko use karne ke liye\n"
        "   neeche diye gaye dono se\n"
        "   joined hona zaroori hai.\n\n"
        "▸ Channel aur Group join karo\n"
        "▸ Phir « I've Joined » dabao"
    )


def join_required_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("◈ Join Channel", url=f"https://t.me/{FORCE_SUB_CHANNEL}")],
            [InlineKeyboardButton("◈ Join Group", url=f"https://t.me/{FORCE_SUB_GROUP}")],
            [InlineKeyboardButton("✓ I've Joined", callback_data="check_join")],
        ]
    )


def start_text(first_name: str) -> str:
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━┓\n"
        "   ◈  W E L C O M E  ◈\n"
        "┗━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        f"❖ Hey {first_name}\n"
        "❖ Premium voice-chat music engine\n"
        "❖ Fast search · clean queue · local audio\n\n"
        "▸▸▸▸▸▸▸▸▸▸▸▸▸▸▸▸▸▸▸▸▸▸▸▸\n\n"
        "/play  ⟶  search & stream a track\n"
        "/autoplay on/off  ⟶  continuous music\n"
        "/queue ⟶  view current queue\n"
        "/skip  ⟶  next track\n"
        "/stop  ⟶  stop & leave VC"
    )


def start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("◈ Channel", url=f"https://t.me/{FORCE_SUB_CHANNEL}"),
            InlineKeyboardButton("◈ Group", url=f"https://t.me/{FORCE_SUB_GROUP}"),
        ]]
    )


def short(value, limit=56):
    value = re.sub(r"\s+", " ", str(value or "Unknown")).strip()
    value = re.sub(r"\s*[\[(](?:official[^)\]]*|lyrics?|audio|video|4k|hd)[)\]]", "", value, flags=re.I)
    return value if len(value) <= limit else value[:limit-1].rstrip() + "…"

def now_playing_text(track, queued=False, position=0):
    return (f"𝑚𝑒𝑙𝑢𝑛𝑒 — {'queued' if queued else 'now playing'} ☾\n\n"
            f"{short(track.title)}\n{short(track.artist, 38)}\n"
            f"◷ {track.duration}  ·  {short(track.requested_by or 'listener', 24)}\n"
            + (f"Queue position: {position}\n" if queued else "")
            + "\nsound, without the noise.")


def player_keyboard(paused: bool = False) -> InlineKeyboardMarkup:
    toggle = ("➤ Resume", "resume") if paused else ("❚❚ Pause", "pause")
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(toggle[0], callback_data=toggle[1]),
                InlineKeyboardButton("➤➤ Skip", callback_data="skip"),
                InlineKeyboardButton("■ Stop", callback_data="stop"),
            ],
            [
                InlineKeyboardButton("≡ Queue", callback_data="queue"),
                InlineKeyboardButton("✕ Close", callback_data="close"),
            ],
        ]
    )


def searching_text(query: str) -> str:
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━┓\n"
        "   ◈  S E A R C H I N G  ◈\n"
        "┗━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        f"❖ Query : {query}\n"
        "▸ Fetching best match..."
    )


def error_text(message: str) -> str:
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━┓\n"
        "   ◈  E R R O R  ◈\n"
        "┗━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        f"❖ {message}"
    )


def queue_text(tracks) -> str:
    if not tracks:
        return (
            "┏━━━━━━━━━━━━━━━━━━━━━┓\n"
            "   ◈  Q U E U E  ◈\n"
            "┗━━━━━━━━━━━━━━━━━━━━━┛\n\n"
            "❖ Queue is empty"
        )
    lines = "\n".join(f"{i+1:02d} · {short(t.title, 45)}  ·  {t.duration}" for i, t in enumerate(tracks))
    return (
        "┏━━━━━━━━━━━━━━━━━━━━━┓\n"
        "   ◈  Q U E U E  ◈\n"
        "┗━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        f"{lines}"
    )


# =====================================================================
# FORCE-SUBSCRIBE GATE
# =====================================================================

async def is_subscribed(user_id: int) -> bool:
    for target in (FORCE_SUB_CHANNEL, FORCE_SUB_GROUP):
        try:
            await bot.get_chat_member(f"@{target}", user_id)
        except UserNotParticipant:
            return False
        except Exception as e:
            logger.warning(f"Force-sub check failed for @{target}: {e}")
            return False
    return True


async def guard(message: Message) -> bool:
    if message.from_user and await is_subscribed(message.from_user.id):
        return True
    await message.reply_text(join_required_text(), reply_markup=join_required_keyboard())
    return False


# =====================================================================
# COMMAND HANDLERS
# =====================================================================

@bot.on_message(filters.command("start"))
async def start_cmd(_, message: Message):
    if not await guard(message):
        return
    await message.reply_text(start_text(message.from_user.first_name), reply_markup=start_keyboard())


@bot.on_message(filters.command("play") & filters.group)
async def play_cmd(_, message: Message):
    if not await guard(message):
        return
    if len(message.command) < 2:
        await message.reply_text(error_text("Usage : /play <song name or link>"))
        return

    generation = generations[message.chat.id]
    query = message.text.split(None, 1)[1].strip()
    status = await message.reply_text("𝑚𝑒𝑙𝑢𝑛𝑒 ☾  ·  searching…")
    if query.startswith(("https://www.youtube.com/", "https://youtu.be/", "https://music.youtube.com/")):
        await prepare_selection(status, query, message.from_user.first_name, generation)
        return
    try:
        results = await search_tracks(query)
        if not results:
            await status.edit_text("No matching tracks found.")
            return
        token = secrets.token_hex(6)
        now = time.monotonic()
        if len(selections) >= 300:
            await status.edit_text("Search busy. Try again shortly.")
            return
        selections[token] = (now + 30, message.chat.id, message.from_user.id, generation, results)
        buttons = [[InlineKeyboardButton(f"{i+1}. {short(r['title'], 42)} · {format_duration(r['duration'])}", callback_data=f"pick:{token}:{i}")] for i,r in enumerate(results)]
        await status.edit_text(f"𝑚𝑒𝑙𝑢𝑛𝑒 — search ☾\n\n{query[:200]}\nChoose a track · auto-select in 30s", reply_markup=InlineKeyboardMarkup(buttons))
        async def auto_pick():
            await asyncio.sleep(30)
            entry = selections.pop(token, None)
            if entry and generation == generations[message.chat.id]:
                await prepare_selection(status, results[0]["url"], message.from_user.first_name, generation)
        spawn(auto_pick())
    except Exception as e:
        logger.exception("Search failed")
        await status.edit_text(f"Search unavailable.\n\n{error_reason(e)}")


selections = {}
search_cache = OrderedDict()
search_slots = asyncio.Semaphore(1)

def _search(query):
    opts = {**ytdlp_base_opts(), "extract_flat": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        data = ydl.extract_info(("ytsearch15:" if query == TREND_QUERY else "ytsearch5:") + query, download=False)
    return [dict(title=x.get("title") or "Unknown", duration=x.get("duration"), url="https://www.youtube.com/watch?v="+x["id"]) for x in data.get("entries", []) if x and x.get("id") and x.get("duration") and x["duration"] <= 1800]

async def search_tracks(query):
    key = query.casefold()
    hit = search_cache.get(key)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    async with search_slots:
        logger.info("Music search started")
        results = await asyncio.to_thread(_search, query)
        logger.info("Music search completed: %s results", len(results))
    search_cache[key] = (time.monotonic(), results)
    while len(search_cache) > 200:
        search_cache.popitem(last=False)
    return results


def artwork(track):
    from urllib.parse import urlparse
    canvas = Image.new("RGB", (960, 540), "#11121b")
    url = track.thumbnail or ""
    if urlparse(url).hostname in {"i.ytimg.com", "img.youtube.com"}:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                raw = response.read(4_000_001)
            if len(raw) <= 4_000_000:
                art = Image.open(io.BytesIO(raw)).convert("RGB")
                canvas.paste(ImageOps.fit(art, (420,420)), (40,60))
        except Exception:
            pass
    d = ImageDraw.Draw(canvas)
    def font(size):
        for name in ("C:/Windows/Fonts/segoeui.ttf", "DejaVuSans.ttf"):
            try: return ImageFont.truetype(name, size)
            except OSError: pass
        return ImageFont.load_default()
    d.text((500,70), "melune / on air", font=font(25), fill="#a9a6c5")
    import textwrap
    for i,line in enumerate(textwrap.wrap(short(track.title, 65), width=20)[:3]):
        d.text((500,150+i*48), line, font=font(32), fill="#f2efff")
    d.text((500,330), short(track.artist, 25), font=font(22), fill="#bcb9cf")
    d.text((500,390), track.duration, font=font(24), fill="#bcb9cf")
    d.text((790,500), "@aerivue", font=font(20), fill="#777486")
    out = io.BytesIO(); canvas.save(out, "JPEG", quality=88); out.seek(0); out.name="melune.jpg"
    return out

async def send_card(chat_id, track):
    async with card_locks[chat_id]:
        if current.get(chat_id) is not track:
            return
        image = await asyncio.to_thread(artwork, track) if ARTWORK_ENABLED else None
        if current.get(chat_id) is not track:
            return
        old = cards.get(chat_id)
        try:
            if image is None:
                card = await bot.send_message(chat_id, now_playing_text(track), reply_markup=player_keyboard(chat_id in paused_at))
            else:
                card = await bot.send_photo(chat_id, image, caption=now_playing_text(track), reply_markup=player_keyboard(chat_id in paused_at))
        except Exception:
            card = await bot.send_message(chat_id, now_playing_text(track), reply_markup=player_keyboard(chat_id in paused_at))
        cards[chat_id] = card
        if old:
            try:
                await old.edit_reply_markup(None)
            except Exception:
                pass

async def watchdog():
    while True:
        await asyncio.sleep(3)
        for chat_id in list(current):
            try:
                async with locks[chat_id]:
                    track = current.get(chat_id)
                    if not track or chat_id in paused_at or not track.seconds:
                        continue
                    if time.monotonic() - started.get(chat_id, time.monotonic()) < track.seconds + 12:
                        continue
                    nxt = await _next(chat_id)
                if nxt:
                    await send_card(chat_id, nxt)
            except Exception:
                logger.exception("Playback watchdog failed")

async def prepare_selection(status, url, name, generation):
    if generation != generations[status.chat.id]:
        return
    track = None
    try:
        await status.edit_text("𝑚𝑒𝑙𝑢𝑛𝑒 ☾  ·  preparing audio…", reply_markup=None)
        track = await get_track(url, name)
        position = await enqueue(status.chat.id, track, generation)
    except Exception as e:
        cleanup(track)
        logger.exception("Playback preparation failed")
        await status.edit_text(f"Unable to prepare playback.\n\n{error_reason(e)}")
        return
    if position:
        await status.edit_text(now_playing_text(track, True, position), reply_markup=player_keyboard(status.chat.id in paused_at))
    else:
        await status.edit_text("☾  playing now")
        await send_card(status.chat.id, current.get(status.chat.id) or track)

@bot.on_callback_query(filters.regex(r"^pick:[a-f0-9]+:[0-4]$"))
async def pick_cb(_, cq):
    _, token, index = cq.data.split(":")
    entry = selections.get(token)
    if not entry or entry[0] < time.monotonic():
        await cq.answer("Search expired. Use /play again.", show_alert=True); return
    _, chat, owner, generation, results = entry
    if cq.from_user.id != owner or cq.message.chat.id != chat:
        await cq.answer("Only the requester can select.", show_alert=True); return
    if not await is_subscribed(owner):
        await cq.answer("Join required chats first.", show_alert=True); return
    if time.monotonic() >= entry[0] or int(index) >= len(results) or selections.pop(token, None) is None:
        await cq.answer("Already selected."); return
    await cq.answer("Preparing audio")
    await prepare_selection(cq.message, results[int(index)]["url"], cq.from_user.first_name, generation)


@bot.on_message(filters.command("autoplay") & filters.group)
async def autoplay_cmd(_, message):
    if not await guard(message):
        return
    chat = message.chat.id
    arg = message.command[1].lower() if len(message.command) > 1 else ""
    async with locks[chat]:
        if arg == "on":
            autoplay[chat] = True
            if PREFETCH_ENABLED and active.get(chat):
                schedule_prefetch(chat)
        elif arg == "off":
            autoplay[chat] = False
            await discard_prefetch(chat)
    await message.reply_text(f"melune / autoplay: {'on' if autoplay[chat] else 'off'}\n/autoplay on · /autoplay off")

@bot.on_message(filters.command("skip") & filters.group)
async def skip_cmd(_, message: Message):
    if not await guard(message):
        return
    nxt = await skip(message.chat.id)
    if nxt:
        await send_card(message.chat.id, nxt)
    else:
        await message.reply_text(error_text("Queue empty · autoplay may be preparing"))


@bot.on_message(filters.command("pause") & filters.group)
async def pause_cmd(_, message: Message):
    if not await guard(message):
        return
    await pause(message.chat.id)
    await message.reply_text("❖ Paused", reply_markup=player_keyboard(paused=True))


@bot.on_message(filters.command("resume") & filters.group)
async def resume_cmd(_, message: Message):
    if not await guard(message):
        return
    await resume(message.chat.id)
    await message.reply_text("❖ Resumed", reply_markup=player_keyboard(paused=False))


@bot.on_message(filters.command("stop") & filters.group)
async def stop_cmd(_, message: Message):
    if not await guard(message):
        return
    await stop(message.chat.id)
    await message.reply_text(error_text("Stopped — left the voice chat"))


@bot.on_message(filters.command("queue") & filters.group)
async def queue_cmd(_, message: Message):
    if not await guard(message):
        return
    await message.reply_text(queue_text(list(get_queue(message.chat.id))), reply_markup=player_keyboard(message.chat.id in paused_at))


@bot.on_message(filters.command(["now", "remove", "clear", "shuffle"]) & filters.group)
async def manage_queue(_, message):
    if not await guard(message):
        return
    chat = message.chat.id
    cmd = message.command[0].lower()
    async with locks[chat]:
        q = get_queue(chat)
        if cmd == "now":
            track = current.get(chat)
            text = now_playing_text(track) if track else "melune / idle"
        elif cmd == "remove":
            try:
                index = int(message.command[1]) - 1
                if not 0 <= index < len(q):
                    raise ValueError()
                track = q[index]; del q[index]; cleanup(track)
                text = "Removed · " + short(track.title)
            except (ValueError, IndexError):
                text = "Usage: /remove 1 (queue position)"
        elif cmd == "clear":
            while q:
                cleanup(q.popleft())
            text = "Upcoming queue cleared."
        else:
            import random
            items = list(q); random.shuffle(items); q.clear(); q.extend(items)
            text = "Queue shuffled."
    await message.reply_text(text, reply_markup=player_keyboard(chat in paused_at))

# =====================================================================
# CALLBACK BUTTON HANDLERS
# =====================================================================

@bot.on_callback_query(filters.regex("^check_join$"))
async def check_join_cb(_, cq: CallbackQuery):
    if await is_subscribed(cq.from_user.id):
        await cq.message.edit_text(start_text(cq.from_user.first_name), reply_markup=start_keyboard())
    else:
        await cq.answer("❖ Still not joined — join both first", show_alert=True)


@bot.on_callback_query(filters.regex("^pause$"))
async def pause_cb(_, cq: CallbackQuery):
    if not await is_subscribed(cq.from_user.id):
        await cq.answer("Join the required chats first", show_alert=True)
        return
    await pause(cq.message.chat.id)
    await cq.edit_message_reply_markup(player_keyboard(paused=True))
    await cq.answer("Paused")


@bot.on_callback_query(filters.regex("^resume$"))
async def resume_cb(_, cq: CallbackQuery):
    if not await is_subscribed(cq.from_user.id):
        await cq.answer("Join the required chats first", show_alert=True)
        return
    await resume(cq.message.chat.id)
    await cq.edit_message_reply_markup(player_keyboard(paused=False))
    await cq.answer("Resumed")


@bot.on_callback_query(filters.regex("^skip$"))
async def skip_cb(_, cq: CallbackQuery):
    if not await is_subscribed(cq.from_user.id):
        await cq.answer("Join the required chats first", show_alert=True)
        return
    nxt = await skip(cq.message.chat.id)
    if nxt:
        await send_card(cq.message.chat.id, nxt)
    else:
        await bot.send_message(cq.message.chat.id, "Queue empty · autoplay may be preparing")
    await cq.answer()


@bot.on_callback_query(filters.regex("^stop$"))
async def stop_cb(_, cq: CallbackQuery):
    if not await is_subscribed(cq.from_user.id):
        await cq.answer("Join the required chats first", show_alert=True)
        return
    await stop(cq.message.chat.id)
    await cq.message.delete()
    await bot.send_message(cq.message.chat.id, "Playback stopped")
    await cq.answer("Stopped")


@bot.on_callback_query(filters.regex("^queue$"))
async def queue_cb(_, cq: CallbackQuery):
    if not await is_subscribed(cq.from_user.id):
        await cq.answer("Join the required chats first", show_alert=True)
        return
    q = list(get_queue(cq.message.chat.id))
    await cq.answer("Queue empty" if not q else f"{len(q)} track(s) in queue")
    if q:
        await cq.message.reply_text(queue_text(q))


@bot.on_callback_query(filters.regex("^close$"))
async def close_cb(_, cq: CallbackQuery):
    if not await is_subscribed(cq.from_user.id):
        await cq.answer("Join the required chats first", show_alert=True)
        return
    await cq.message.delete()


# =====================================================================
# ENTRYPOINT
# =====================================================================

# HTTP hosting layer (shares the Telegram asyncio loop).
WEB_STARTED = time.monotonic()
WEB_READY = False


def telegram_ready():
    return bool(WEB_READY and bot.is_connected and assistant.is_connected)


async def health(request):
    return web.json_response({"service": "Melune", "status": "alive",
                              "telegram_ready": telegram_ready(),
                              "uptime_seconds": int(time.monotonic() - WEB_STARTED)},
                             headers={"Cache-Control": "no-store"})


async def readiness(request):
    ready = telegram_ready()
    return web.json_response({"ready": ready}, status=200 if ready else 503,
                             headers={"Cache-Control": "no-store"})


async def homepage(request):
    status = "Ready" if telegram_ready() else "Starting or disconnected"
    return web.Response(content_type="text/html", text=f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="30"><title>Melune | Status</title>
<style>body{{background:#11121b;color:#eee9ff;font:16px system-ui;display:grid;place-items:center;min-height:95vh;margin:0}}main{{padding:2rem;border:1px solid #39364d;border-radius:20px;width:min(80%,480px)}}h1{{font-size:2.5rem;margin:0}}p{{color:#bcb9cf}}a{{color:#b9aaff;margin-right:1rem}}strong{{color:#a7e8ca}}</style></head>
<body><main><h1>melune ☾</h1><p>Telegram voice chat music engine</p><p>HTTP service: <strong>Online</strong></p><p>Telegram: {status}</p><a href="/health">Health JSON</a><a href="/ready">Readiness</a><p>sound, without the noise.</p></main></body></html>""", headers={"Cache-Control": "no-store"})


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", homepage)
    app.router.add_get("/health", health)
    app.router.add_get("/ready", readiness)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
    except BaseException:
        await runner.cleanup()
        raise
    logger.info("HTTP server listening on PORT=%s", os.getenv("PORT", "10000"))
    return runner


async def main():
    global WEB_READY
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown.set)
        except (NotImplementedError, RuntimeError):
            pass
    runner = await start_web_server()
    monitor = None
    try:
        await call_py.start()
        await bot.start()
        WEB_READY = True
        logger.info("Bot and assistant started. Listening...")
        monitor = spawn(watchdog()) if os.getenv("MELUNE_WATCHDOG", "1") == "1" else None
        await shutdown.wait()
    finally:
        WEB_READY = False
        if monitor:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        try:
            for chat_id in set(current) | set(queues) | set(prefetch):
                try:
                    await asyncio.wait_for(stop(chat_id), timeout=5)
                except Exception:
                    logger.exception("Chat shutdown failed")
            if bot.is_connected:
                await bot.stop()
        finally:
            try:
                if assistant.is_connected:
                    await assistant.stop()
            finally:
                await runner.cleanup()


if __name__ == "__main__":
    LOOP.run_until_complete(main())
