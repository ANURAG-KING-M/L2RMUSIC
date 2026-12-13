import asyncio
import os
import re
import time
from typing import Optional, Tuple, Union

import aiohttp
import yt_dlp
from motor.motor_asyncio import AsyncIOMotorClient
from py_yt import VideosSearch, Playlist
from pyrogram.enums import MessageEntityType
from pyrogram.types import Message

from L2RMUSIC import LOGGER, app
from L2RMUSIC.utils.formatters import time_to_seconds

try:
    import config as _cfg  # tumhara config.py (agar ho)
except Exception:  # pragma: no cover
    _cfg = None

# ==========================================================
# FIX 0: Purane Pyrogram ke "Peer id invalid: -100xxxxxxxxxx"
# Naye channels/groups ki ID 2147483647 se badi hoti hai, purana
# Pyrogram unhe reject kar deta hai. Isse cache-channel fallback
# aur reply-wale commands dono toot rahe the. Ye patch limit badha
# deta hai. (Behtar: requirements mein pyrogram ki jagah
# `pyrofork` ya `kurigram` use karo.)
# ==========================================================
try:
    import pyrogram.utils as _pgu

    _NEW_MIN = -1007852516352
    if getattr(_pgu, "MIN_CHANNEL_ID", _NEW_MIN) > _NEW_MIN:
        _pgu.MIN_CHANNEL_ID = _NEW_MIN
except Exception:
    pass


# ==========================================================
# CONFIG  (secrets hardcode MAT karo - env ya config.py se lo)
# ==========================================================
def _conf(name: str, default: str = "") -> str:
    val = os.getenv(name)
    if val:
        return val
    if _cfg is not None:
        val = getattr(_cfg, name, None)
        if val:
            return str(val)
    return default


try:
    PLAYLIST_ID = int(_conf("PLAYLIST_ID", "-1006012545284"))  # cache channel (-100...)
except ValueError:
    PLAYLIST_ID = -1006012545284

MONGO_DB_URI = _conf(
    "MONGO_DB_URI",
    "mongodb+srv://BWFMUSIC:BWFMUSIC@cluster0.xwnup2l.mongodb.net/?retryWrites=true&w=majority",
)
SHRUTI_API_URL = _conf("SHRUTI_API_URL", "http://api01.shrutibots.site").rstrip("/")
SHRUTI_API_KEY = _conf("SHRUTI_API_KEY", "ShrutiBots7EhoL3cMjnYD3VEhQDIA")
DOWNLOAD_DIR = _conf("DOWNLOAD_DIR", "downloads")
COOKIES_FILE = _conf("COOKIES_FILE", "cookies.txt")
COOKIES_CONTENT = os.getenv("COOKIES_CONTENT", "")  # cookies.txt ka text (optional)
# True = pehle channel cache check (fast + YouTube block se bacha)
CACHE_FIRST = _conf("CACHE_FIRST", "False").lower() in ("1", "true", "yes")
PRELOAD_ENABLED = _conf("PRELOAD", "True").lower() in ("1", "true", "yes")

MIN_SIZE = 2048
DEFAULT_THUMB = "https://telegra.ph/file/default.jpg"

logger = LOGGER(__name__)

if COOKIES_CONTENT and not os.path.exists(COOKIES_FILE):
    try:
        with open(COOKIES_FILE, "w", encoding="utf-8") as _f:
            _f.write(COOKIES_CONTENT)
        logger.info("cookies.txt COOKIES_CONTENT se bana di gayi.")
    except Exception as _e:
        logger.error(f"cookies.txt likh nahi paye: {_e}")

if not os.path.exists(COOKIES_FILE):
    logger.warning(
        "cookies.txt nahi mili - YouTube 'Sign in to confirm you're not a bot' "
        "de sakta hai. cookies.txt daalo ya COOKIES_CONTENT env set karo."
    )
if not PLAYLIST_ID:
    logger.warning("PLAYLIST_ID set nahi hai - channel cache fallback band rahega.")

# ==========================================================
# MONGODB
# ==========================================================
trackdb = None
if MONGO_DB_URI:
    try:
        _mongo_async_ = AsyncIOMotorClient(MONGO_DB_URI, serverSelectionTimeoutMS=5000)
        trackdb = _mongo_async_.L2RMUSIC.track_cache
        logger.info("MongoDB client created.")
    except Exception as e:
        logger.error(f"MongoDB Connection Error: {e}")
else:
    logger.warning("MONGO_DB_URI not set - DB cache disabled.")

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# ==========================================================
# INTERNAL STATE
# ==========================================================
_locks: dict = {}          # per-video download lock
_uploaded: set = set()     # db_ids jo channel mein hain
_preloading: set = set()   # abhi preload ho rahe videos
_tasks: set = set()        # task refs (GC se bachane ke liye)
_unavailable: set = set()  # YouTube se hata hua / private videos
_fail_until: dict = {}     # preload ke liye failure cooldown
_sems: dict = {}
_channel_ready = False
_channel_retry_at = 0.0
_api_down_until = 0.0

VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([0-9A-Za-z_-]{11})")

_PERMANENT_ERRORS = (
    "video is not available",
    "video unavailable",
    "private video",
    "has been removed",
    "no longer available",
    "account associated with this video has been terminated",
)
# yt-dlp ko alag-alag YouTube clients se try karte hain
_CLIENT_ATTEMPTS = [None, ["tv"], ["mweb"], ["android_vr"]]


def _sem(name: str, n: int) -> asyncio.Semaphore:
    s = _sems.get(name)
    if s is None:
        s = _sems[name] = asyncio.Semaphore(n)
    return s


def _spawn(coro):
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def extract_video_id(link: str) -> Optional[str]:
    """Extract video ID from various YouTube URL formats (or a bare ID)."""
    if not link:
        return None
    link = link.strip()
    m = VIDEO_ID_RE.search(link)
    if m:
        return m.group(1)
    if re.fullmatch(r"[0-9A-Za-z_-]{11}", link):
        return link
    return None


def _ok(path: Optional[str]) -> bool:
    return bool(path) and os.path.exists(path) and os.path.getsize(path) > MIN_SIZE


def _safe_remove(path: str):
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


async def _ensure_channel() -> bool:
    """Cache channel ko ek baar resolve karo (warning spam nahi hoga)."""
    global _channel_ready, _channel_retry_at
    if _channel_ready:
        return True
    if not PLAYLIST_ID or time.time() < _channel_retry_at:
        return False
    try:
        await app.get_chat(PLAYLIST_ID)
        _channel_ready = True
        logger.info(f"✅ Cache channel ready: {PLAYLIST_ID}")
    except Exception as e:
        _channel_retry_at = time.time() + 120
        logger.warning(
            f"Cache channel {PLAYLIST_ID} accessible nahi: {e} | "
            f"Check: (1) PLAYLIST_ID sahi hai (-100 se shuru), (2) bot channel "
            f"mein admin hai, (3) Pyrogram purana ho to pyrofork/kurigram lagao."
        )
    return _channel_ready


# ==========================================================
# DOWNLOAD SOURCES
# ==========================================================
async def _api_download(vid_id: str, is_video: bool) -> Optional[str]:
    """Source: Shruti API (sirf tab jab URL+KEY set ho aur server zinda ho)."""
    global _api_down_until
    if not SHRUTI_API_URL or not SHRUTI_API_KEY:
        return None
    if time.time() < _api_down_until:
        return None

    ext = "mp4" if is_video else "mp3"
    file_path = os.path.join(DOWNLOAD_DIR, f"{vid_id}.{ext}")
    tmp_path = file_path + ".part"
    timeout = aiohttp.ClientTimeout(
        total=600 if is_video else 300, connect=5, sock_connect=5
    )
    try:
        logger.info(f"🛡️ Shruti API: {vid_id}")
        async with aiohttp.ClientSession(timeout=timeout) as session:
            params = {
                "url": vid_id,
                "type": "video" if is_video else "audio",
                "api_key": SHRUTI_API_KEY,
            }
            async with session.get(f"{SHRUTI_API_URL}/download", params=params) as resp:
                if resp.status != 200:
                    logger.error(f"Shruti API returned {resp.status}")
                    return None
                with open(tmp_path, "wb") as f:
                    async for chunk in resp.content.iter_chunked(131072):
                        f.write(chunk)
        if _ok(tmp_path):
            os.replace(tmp_path, file_path)
            return file_path
        logger.warning("API file too small, removed.")
    except aiohttp.ClientConnectorError as e:
        # server/DNS down -> 10 min tak dobara try mat karo (delay bachao)
        _api_down_until = time.time() + 600
        logger.warning(f"Shruti API down, 10 min ke liye skip: {e}")
    except Exception as e:
        logger.error(f"API Download Failed: {e}")
    finally:
        _safe_remove(tmp_path)
    return None


async def _ytdlp_download(vid_id: str, is_video: bool) -> Optional[str]:
    """Source: yt-dlp (cookies + multiple YouTube clients)."""
    link = f"https://www.youtube.com/watch?v={vid_id}"
    base_opts = {
        "format": (
            "best[height<=720][ext=mp4]/best[ext=mp4]/best"
            if is_video
            else "bestaudio[ext=m4a]/bestaudio/best"
        ),
        "outtmpl": os.path.join(DOWNLOAD_DIR, f"{vid_id}.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "geo_bypass": True,
        "retries": 3,
        "socket_timeout": 30,
    }
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        base_opts["cookiefile"] = COOKIES_FILE

    def _run(opts):
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(link, download=True)
            done = info.get("requested_downloads") or []
            if done and done[0].get("filepath"):
                return done[0]["filepath"]
            return ydl.prepare_filename(info)

    loop = asyncio.get_running_loop()
    last_err = None
    for clients in _CLIENT_ATTEMPTS:
        opts = dict(base_opts)
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        try:
            logger.info(f"🔄 yt-dlp: {vid_id} (client={clients or 'default'})")
            path = await loop.run_in_executor(None, _run, opts)
            if _ok(path):
                return path
        except Exception as e:
            last_err = str(e)
            low = last_err.lower()
            if any(p in low for p in _PERMANENT_ERRORS):
                _unavailable.add(vid_id)
                logger.error(f"Video unavailable on YouTube: {vid_id}")
                return None
            logger.warning(f"yt-dlp attempt failed ({clients or 'default'}): {last_err[:160]}")
    if last_err:
        logger.error(f"yt-dlp failed: {last_err[:200]}")
    return None


# ==========================================================
# CHANNEL CACHE (search + download)
# ==========================================================
def _media_of(msg, is_video: bool):
    if not msg or getattr(msg, "empty", False):
        return None
    if is_video:
        if msg.video:
            return msg.video
        d = msg.document
        if d and (d.mime_type or "").startswith("video"):
            return d
        return None
    if msg.audio:
        return msg.audio
    if msg.voice:
        return msg.voice
    d = msg.document
    if d and not (d.mime_type or "").startswith("video"):
        return d
    return None


async def _channel_candidates(vid_id: str, is_video: bool, title: Optional[str], deep: bool):
    """Channel ke possible messages yield karta hai (best match pehle)."""
    seen = set()

    def _new(m) -> bool:
        if not m or getattr(m, "empty", False) or m.id in seen:
            return False
        seen.add(m.id)
        return True

    db_id = f"{vid_id}_video" if is_video else vid_id

    # 1) DB se exact video-id
    if trackdb is not None:
        try:
            doc = await asyncio.wait_for(trackdb.find_one({"vid_id": db_id}), timeout=5.0)
            if doc and doc.get("message_id"):
                m = await app.get_messages(PLAYLIST_ID, doc["message_id"])
                if _new(m):
                    yield m
        except Exception as e:
            logger.warning(f"Cache DB lookup failed: {e}")

    if not deep:
        return

    # 2) DB se same title (alag upload / alag video-id, same song)
    if trackdb is not None and title:
        try:
            query = {
                "title": {"$regex": f"^{re.escape(title)}$", "$options": "i"},
                "type": "video" if is_video else {"$ne": "video"},
            }
            docs = await asyncio.wait_for(trackdb.find(query).limit(3).to_list(3), timeout=5.0)
            for doc in docs:
                if not doc.get("message_id"):
                    continue
                m = await app.get_messages(PLAYLIST_ID, doc["message_id"])
                if _new(m):
                    yield m
        except Exception as e:
            logger.warning(f"Cache title lookup failed: {e}")

    # 3) Channel mein caption search (ID, phir title)
    for q in [vid_id, title]:
        if not q:
            continue
        try:
            async for m in app.search_messages(PLAYLIST_ID, query=q, limit=10):
                cap = (m.caption or "").lower()
                if q.lower() not in cap:
                    continue
                if _media_of(m, is_video) and _new(m):
                    yield m
        except Exception as e:
            logger.debug(f"Channel search unavailable: {e}")


async def _channel_fetch(
    vid_id: str, is_video: bool, title: Optional[str] = None, deep: bool = False
) -> Optional[str]:
    """Channel mein saved song dhundo aur download karo."""
    if not await _ensure_channel():
        return None

    if deep and not title:
        t = await _fetch_title(vid_id)
        title = None if t == vid_id else t

    db_id = f"{vid_id}_video" if is_video else vid_id
    target = os.path.join(DOWNLOAD_DIR, f"{vid_id}.{'mp4' if is_video else 'mp3'}")

    async for msg in _channel_candidates(vid_id, is_video, title, deep):
        if not _media_of(msg, is_video):
            continue
        for _ in range(2):
            try:
                file = await app.download_media(msg, file_name=target)
                if _ok(file):
                    logger.info(f"✅ Telegram cache se mila: {file}")
                    _uploaded.add(db_id)
                    return file
                break
            except Exception as e:
                logger.error(f"Channel download failed: {e}")
                await asyncio.sleep(1)
    return None


# ==========================================================
# CHANNEL UPLOAD (auto-cache)
# ==========================================================
async def _fetch_title(vid_id: str) -> str:
    try:
        res = VideosSearch(f"https://www.youtube.com/watch?v={vid_id}", limit=1)
        for r in (await res.next())["result"]:
            return r["title"]
    except Exception:
        pass
    return vid_id


async def _upload_to_cache(vid_id: str, file_path: str, title: Optional[str], is_video: bool):
    """Channel mein upload karo + DB mein message id save karo."""
    db_id = f"{vid_id}_video" if is_video else vid_id
    if db_id in _uploaded or not _ok(file_path):
        return
    if not await _ensure_channel():
        return
    try:
        if trackdb is not None:
            if await trackdb.find_one({"vid_id": db_id}):
                _uploaded.add(db_id)
                return

        if not title or title == vid_id:
            title = await _fetch_title(vid_id)

        logger.info(f"📤 Uploading to channel: {title}")
        mention = app.me.mention if getattr(app, "me", None) else "Bot"
        cap = f"**Song:** {title}\n**ID:** `{vid_id}`\n**Saved by:** {mention}"

        try:
            if is_video:
                msg = await app.send_video(PLAYLIST_ID, file_path, caption=cap, supports_streaming=True)
            else:
                msg = await app.send_audio(PLAYLIST_ID, file_path, caption=cap, title=title)
        except Exception as first_err:
            logger.warning(f"send media failed ({first_err}), trying as document")
            try:
                msg = await app.send_document(PLAYLIST_ID, file_path, caption=cap)
            except Exception as send_err:
                logger.warning(f"Cannot send to channel {PLAYLIST_ID}: {send_err}")
                return

        _uploaded.add(db_id)
        if msg and trackdb is not None:
            await trackdb.update_one(
                {"vid_id": db_id},
                {"$set": {
                    "message_id": msg.id,
                    "title": title,
                    "type": "video" if is_video else "audio",
                }},
                upsert=True,
            )
        logger.info(f"✅ Channel upload done (Msg ID: {getattr(msg, 'id', '?')})")
    except Exception as e:
        logger.error(f"Cache Upload Error: {e}")


# ==========================================================
# CORE FETCH LOGIC
# ==========================================================
async def fetch_media(vid_id: str, is_video: bool = False, title: Optional[str] = None) -> Optional[str]:
    """
    local -> channel (fast) -> API -> yt-dlp -> channel (deep search by id/title)
    Successful download hamesha channel mein bhi save hota hai.
    """
    key = f"{vid_id}_{'v' if is_video else 'a'}"
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        # 1. Local file
        path = _find_file_static(vid_id, is_video)
        if path:
            _spawn(_upload_to_cache(vid_id, path, title, is_video))
            return path

        # 2. Channel cache (fast, YouTube block se bacha leta hai)
        if CACHE_FIRST:
            path = await _channel_fetch(vid_id, is_video, title, deep=False)
            if path:
                return path

        # 3. Network sources (API -> yt-dlp)
        if vid_id not in _unavailable:
            async with _sem("dl", 3):
                path = await _api_download(vid_id, is_video)
                if not path:
                    path = await _ytdlp_download(vid_id, is_video)
            if path:
                _spawn(_upload_to_cache(vid_id, path, title, is_video))
                return path

        # 4. Last resort: channel mein poori khoj (video-id, title, caption)
        path = await _channel_fetch(vid_id, is_video, title, deep=True)
        if path:
            return path

        _fail_until[key] = time.time() + 300
        logger.error(f"All sources failed for {vid_id}")
        return None


def _find_file_static(vid_id: str, is_video: bool = False) -> Optional[str]:
    if not os.path.exists(DOWNLOAD_DIR):
        return None
    # video ke liye audio-only file na uthao
    exts = ["mp4", "webm"] if is_video else ["mp3", "m4a", "webm", "opus", "mp4"]
    for ext in exts:
        p = os.path.join(DOWNLOAD_DIR, f"{vid_id}.{ext}")
        if os.path.exists(p):
            if os.path.getsize(p) > MIN_SIZE:
                return os.path.abspath(p)
            _safe_remove(p)
    return None


async def _preload(vid_id: str, title: Optional[str] = None):
    """Background mein song channel mein save karo (audio), ek-ek karke."""
    if not PRELOAD_ENABLED or not vid_id:
        return
    if vid_id in _uploaded or vid_id in _preloading or vid_id in _unavailable:
        return
    if time.time() < _fail_until.get(f"{vid_id}_a", 0):
        return
    _preloading.add(vid_id)
    try:
        if trackdb is not None:
            try:
                if await trackdb.find_one({"vid_id": vid_id}):
                    _uploaded.add(vid_id)
                    return
            except Exception:
                pass
        async with _sem("preload", 1):
            await fetch_media(vid_id, False, title)
    except Exception as e:
        logger.error(f"Preload error: {e}")
    finally:
        _preloading.discard(vid_id)


def schedule_preload(vid_id: str, title: Optional[str] = None):
    if vid_id and PRELOAD_ENABLED:
        _spawn(_preload(vid_id, title))


# ==========================================================
# STANDALONE FUNCTIONS (song.py plugin ke liye)
# ==========================================================
async def download_song(link: str) -> Optional[str]:
    vid = extract_video_id(link)
    return await fetch_media(vid, False) if vid else None


async def download_video(link: str) -> Optional[str]:
    vid = extract_video_id(link)
    return await fetch_media(vid, True) if vid else None


# ==========================================================
# MAIN YOUTUBE API CLASS
# ==========================================================
class YouTubeAPI:
    def __init__(self):
        self.base = "https://www.youtube.com/watch?v="
        self.regex = r"(?:youtube\.com|youtu\.be)"
        self.listbase = "https://youtube.com/playlist?list="
        self.valid_exts = ["m4a", "mp4", "mp3", "webm"]

    def _find_file(self, vid_id: str, is_video: bool = False) -> Optional[str]:
        return _find_file_static(vid_id, is_video)

    def _clean(self, link: str, videoid=None, base=None) -> str:
        if videoid:
            link = (base or self.base) + link
        if "&" in link:
            link = link.split("&")[0]
        return link

    async def download(
        self,
        link: str,
        mystic,
        video: Union[bool, str] = None,
        videoid: Union[bool, str] = None,
        songaudio: Union[bool, str] = None,
        songvideo: Union[bool, str] = None,
        format_id: Union[bool, str] = None,
        title: Union[bool, str] = None,
    ) -> Tuple[Optional[str], bool]:
        """Returns (file_path, success). Fail hone par ek baar dobara try karta hai."""
        link = self._clean(link, videoid)
        vid_id = extract_video_id(link)
        if not vid_id:
            logger.error("Invalid YouTube link")
            return None, False

        is_video = bool(video or songvideo)
        t = title if isinstance(title, str) else None
        path = None
        for attempt in (1, 2):
            path = await fetch_media(vid_id, is_video, t)
            if path or vid_id in _unavailable:
                break
            if attempt == 1:
                logger.warning(f"Retrying {vid_id} once more...")
                await asyncio.sleep(1.5)
        return (path, True) if path else (None, False)

    # ---------- Metadata ----------
    async def exists(self, link: str, videoid: Union[bool, str] = None) -> bool:
        if videoid:
            link = self.base + link
        return bool(re.search(self.regex, link))

    async def url(self, message_1: Message) -> Optional[str]:
        messages = [message_1]
        if message_1.reply_to_message:
            messages.append(message_1.reply_to_message)
        for message in messages:
            text = message.text or message.caption or ""
            for ent_list in (message.entities, message.caption_entities):
                for entity in ent_list or []:
                    if entity.type == MessageEntityType.URL:
                        return text[entity.offset: entity.offset + entity.length]
                    if entity.type == MessageEntityType.TEXT_LINK:
                        return entity.url
        return None

    async def details(self, link: str, videoid: Union[bool, str] = None):
        link = self._clean(link, videoid)
        try:
            results = VideosSearch(link, limit=1)
            for result in (await results.next())["result"]:
                title = result["title"]
                duration_min = result["duration"]
                thumbnail = result["thumbnails"][0]["url"].split("?")[0]
                vidid = result["id"]
                duration_sec = int(time_to_seconds(duration_min)) if duration_min else 0
                schedule_preload(vidid, title)
                return title, duration_min, duration_sec, thumbnail, vidid
        except Exception as e:
            logger.error(f"details error: {e}")
        return "Unknown", "0:00", 0, DEFAULT_THUMB, ""

    async def title(self, link: str, videoid: Union[bool, str] = None) -> str:
        link = self._clean(link, videoid)
        try:
            results = VideosSearch(link, limit=1)
            for result in (await results.next())["result"]:
                return result["title"]
        except Exception as e:
            logger.error(f"title error: {e}")
        return "Unknown"

    async def duration(self, link: str, videoid: Union[bool, str] = None) -> str:
        link = self._clean(link, videoid)
        try:
            results = VideosSearch(link, limit=1)
            for result in (await results.next())["result"]:
                return result["duration"]
        except Exception as e:
            logger.error(f"duration error: {e}")
        return "0:00"

    async def thumbnail(self, link: str, videoid: Union[bool, str] = None) -> str:
        link = self._clean(link, videoid)
        try:
            results = VideosSearch(link, limit=1)
            for result in (await results.next())["result"]:
                return result["thumbnails"][0]["url"].split("?")[0]
        except Exception as e:
            logger.error(f"thumbnail error: {e}")
        return DEFAULT_THUMB

    async def playlist(self, link, limit, user_id, videoid: Union[bool, str] = None):
        link = self._clean(link, videoid, self.listbase)
        try:
            plist = await Playlist.get(link)
            videos = plist.get("videos") or []
            ids = [d.get("id") for d in videos[:limit] if d.get("id")]
            for vid in ids:
                schedule_preload(vid)
            return ids
        except Exception as e:
            logger.error(f"playlist error: {e}")
            return []

    async def track(self, link: str, videoid: Union[bool, str] = None):
        link = self._clean(link, videoid)
        try:
            results = VideosSearch(link, limit=1)
            for result in (await results.next())["result"]:
                vidid = result["id"]
                schedule_preload(vidid, result["title"])
                return {
                    "title": result["title"],
                    "link": result["link"],
                    "vidid": vidid,
                    "duration_min": result["duration"],
                    "thumb": result["thumbnails"][0]["url"].split("?")[0],
                }, vidid
        except Exception as e:
            logger.error(f"track error: {e}")
        raise ValueError("Track not found")

    async def formats(self, link: str, videoid: Union[bool, str] = None):
        link = self._clean(link, videoid)
        ytdl_opts = {"quiet": True, "no_warnings": True}
        if COOKIES_FILE and os.path.exists(COOKIES_FILE):
            ytdl_opts["cookiefile"] = COOKIES_FILE

        def _get_formats():
            with yt_dlp.YoutubeDL(ytdl_opts) as ydl:
                out = []
                r = ydl.extract_info(link, download=False)
                for f in r.get("formats", []):
                    if "dash" not in str(f.get("format", "")).lower():
                        out.append({
                            "format": f.get("format"),
                            "filesize": f.get("filesize"),
                            "format_id": f.get("format_id"),
                            "ext": f.get("ext"),
                            "format_note": f.get("format_note"),
                            "yturl": link,
                        })
                return out

        try:
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, _get_formats)
            return res, link
        except Exception as e:
            logger.error(f"formats error: {e}")
            return [], link

    async def slider(self, link: str, query_type: int, videoid: Union[bool, str] = None):
        link = self._clean(link, videoid)
        try:
            a = VideosSearch(link, limit=10)
            res = (await a.next()).get("result", [])
            result = res[query_type] if query_type < len(res) else res[0]
            return (
                result["title"],
                result["duration"],
                result["thumbnails"][0]["url"].split("?")[0],
                result["id"],
            )
        except Exception as e:
            logger.error(f"slider error: {e}")
            return "Unknown", "0:00", DEFAULT_THUMB, ""


# Global instance
YouTube = YouTubeAPI()
