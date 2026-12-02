import asyncio
import base64
import json
import logging
import os
import random
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import aiohttp
import yt_dlp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNotFound,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

try:
    from telethon import TelegramClient  # type: ignore
    from telethon.tl.types import DocumentAttributeVideo  # type: ignore
except ImportError:
    TelegramClient = None  # type: ignore
    DocumentAttributeVideo = None  # type: ignore

# ==============================================================================
# 1. НАЛАШТУВАННЯ ТА ЛОГУВАННЯ
# ==============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("video-meme-bot")

# Змінні у Railway -> Variables:
# BOT_TOKEN, GEMINI_API_KEY, TELEGRAM_API_ID, TELEGRAM_API_HASH, YT_COOKIES_B64 (або YT_COOKIES)
DEFAULT_BOT_TOKEN = ""
DEFAULT_GEMINI_API_KEY = ""

DATA_DIR = Path("bot_data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
LEARNED_STYLE_PATH = DATA_DIR / "learned_style.json"
TELETHON_SESSION_PATH = DATA_DIR / "telethon_bot"

STANDARD_DOWNLOAD_MB = 20
STANDARD_UPLOAD_MB = 50
MTPROTO_DOWNLOAD_MB = 1000
MTPROTO_UPLOAD_MB = 1000

DEFAULT_MEME_CLIP_SECONDS = 2.4
MIN_MEME_CLIP_SECONDS = 1.4
MAX_MEME_CLIP_SECONDS = 3.5
MAX_AUTO_INSERTS = 10

GEMINI_MODELS = (
    "gemini-3-flash-preview",
    "gemini-3.0-flash",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
)
DISCOVERED_GEMINI_MODELS: List[str] = []

# Популярні, реально існуючі на YouTube мем-вставки зі звуком (резерв)
FALLBACK_MEME_POOL = [
    "Джон Траволта в растерянности мем",
    "Ди Каприо с бокалом мем",
    "Шрек удивленный мем",
    "кот в шоке мем",
    "аплодисменты из фильма мем",
    "подозрительный взгляд мем",
    "это фиаско братан мем",
    "ну да ну да мем",
    "грустный сидит ждет мем",
    "что происходит мем из фильма",
    "вкуснотища мем",
    "неловкая пауза сверчки мем",
]

URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

FFMPEG_PATH: str = ""
FFPROBE_PATH: Optional[str] = None
TG_CLIENT: Optional[Any] = None


def clean_secret(value: Optional[str]) -> str:
    """Прибирає випадкові пробіли, переноси рядків, лапки та невидимі символи."""
    return re.sub(r"[\s\"'\u200b\ufeff]+", "", value or "")


def get_clean_bot_token(default_token: str = DEFAULT_BOT_TOKEN) -> str:
    cleaned = clean_secret(os.getenv("BOT_TOKEN") or default_token)
    if not cleaned:
        raise ValueError(
            "BOT_TOKEN порожній! Додай змінну BOT_TOKEN у Railway -> Variables."
        )
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", cleaned):
        raise ValueError(
            f"Неправильний формат BOT_TOKEN (довжина: {len(cleaned)}). "
            "Перевір, чи немає кирилиці, обрізаних цифр або зайвого тексту."
        )
    return cleaned


def get_clean_gemini_key(default_key: str = DEFAULT_GEMINI_API_KEY) -> str:
    return clean_secret(os.getenv("GEMINI_API_KEY") or default_key)


def get_telegram_api_credentials() -> Tuple[Optional[int], str]:
    raw_id = clean_secret(os.getenv("TELEGRAM_API_ID") or os.getenv("API_ID"))
    raw_hash = clean_secret(os.getenv("TELEGRAM_API_HASH") or os.getenv("API_HASH"))
    if not raw_id or not raw_hash:
        return None, ""
    try:
        return int(raw_id), raw_hash
    except ValueError:
        logger.warning("TELEGRAM_API_ID має бути числом, отримано: %s", raw_id)
        return None, ""


def is_mtproto_enabled() -> bool:
    return TG_CLIENT is not None


def get_max_download_mb() -> int:
    return MTPROTO_DOWNLOAD_MB if is_mtproto_enabled() else STANDARD_DOWNLOAD_MB


def get_max_upload_mb() -> int:
    return MTPROTO_UPLOAD_MB if is_mtproto_enabled() else STANDARD_UPLOAD_MB


def extract_video_url(text: str) -> Optional[str]:
    if not text:
        return None
    m = URL_REGEX.search(text.strip())
    if not m:
        return None
    return m.group(0).rstrip(".,!?)")


def prepare_yt_cookies_file(target_dir: Path) -> Optional[Path]:
    """
    Читає YouTube cookies із Railway Variables (YT_COOKIES_B64 або YT_COOKIES)
    та зберігає у тимчасовий файл Netscape cookies.txt для yt-dlp.
    """
    raw_b64 = clean_secret(os.getenv("YT_COOKIES_B64"))
    raw_txt = os.getenv("YT_COOKIES") or ""

    content = ""
    if raw_b64:
        try:
            padded = raw_b64 + "=" * (-len(raw_b64) % 4)
            content = base64.b64decode(padded).decode("utf-8", errors="replace")
        except Exception as exc:
            logger.warning("Не вдалося декодувати YT_COOKIES_B64: %s", exc)
    elif raw_txt.strip():
        content = raw_txt.replace("\\n", "\n").strip()

    if not content or len(content) < 20:
        return None

    lines = [ln for ln in content.splitlines() if ln.strip()]
    if not lines:
        return None
    if not lines[0].startswith("# Netscape HTTP Cookie File"):
        lines.insert(0, "# Netscape HTTP Cookie File")

    cookie_path = target_dir / "yt_cookies.txt"
    cookie_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cookie_path


def find_ffmpeg_binaries() -> Tuple[str, Optional[str]]:
    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")

    if not ffmpeg_path:
        try:
            import imageio_ffmpeg  # type: ignore

            ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception as exc:
            logger.warning("Не вдалося завантажити imageio_ffmpeg: %s", exc)

    if not ffmpeg_path:
        raise RuntimeError(
            "FFmpeg не знайдено! Додай imageio-ffmpeg у requirements.txt."
        )

    return ffmpeg_path, ffprobe_path


# ==============================================================================
# 2. САМОНАВЧАННЯ ТА ПАМ'ЯТЬ СТИЛЮ (learned_style.json)
# ==============================================================================


def default_learned_style() -> Dict[str, Any]:
    return {
        "learned_videos": 0,
        "avg_clip_duration": DEFAULT_MEME_CLIP_SECONDS,
        "avg_gap_seconds": 10.0,
        "style_notes": [],
        "successful_queries": [],
        "source_hits": {"YouTube": 0, "Coub": 0, "Своя бібліотека": 0},
    }


def load_learned_style() -> Dict[str, Any]:
    base = default_learned_style()
    if not LEARNED_STYLE_PATH.exists():
        return base
    try:
        data = json.loads(LEARNED_STYLE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            base.update({k: v for k, v in data.items() if k in base})
            if isinstance(data.get("source_hits"), dict):
                base["source_hits"].update(data["source_hits"])
    except Exception as exc:
        logger.warning("Не вдалося прочитати learned_style.json: %s", exc)
    return base


def save_learned_style(style: Dict[str, Any]) -> None:
    try:
        LEARNED_STYLE_PATH.write_text(
            json.dumps(style, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.warning("Не вдалося зберегти learned_style.json: %s", exc)


def record_successful_meme(query: str, source_name: str, clip_dur: float) -> None:
    style = load_learned_style()
    q_clean = re.sub(r"\s+", " ", (query or "").strip())
    if q_clean:
        existing = [x for x in style["successful_queries"] if x.lower() != q_clean.lower()]
        existing.append(q_clean)
        style["successful_queries"] = existing[-40:]

    hits = style.setdefault("source_hits", {"YouTube": 0, "Coub": 0, "Своя бібліотека": 0})
    hits[source_name] = int(hits.get(source_name, 0)) + 1

    prev_avg = float(style.get("avg_clip_duration") or DEFAULT_MEME_CLIP_SECONDS)
    clamped_dur = max(MIN_MEME_CLIP_SECONDS, min(MAX_MEME_CLIP_SECONDS, clip_dur))
    style["avg_clip_duration"] = round(prev_avg * 0.8 + clamped_dur * 0.2, 2)
    save_learned_style(style)


def integrate_video_learning(
    clip_durations: List[float],
    gaps: List[float],
    discovered_queries: List[str],
    notes: List[str],
) -> Dict[str, Any]:
    style = load_learned_style()
    style["learned_videos"] = int(style.get("learned_videos", 0)) + 1

    if clip_durations:
        avg_new_dur = sum(clip_durations) / len(clip_durations)
        avg_new_dur = max(
            MIN_MEME_CLIP_SECONDS, min(MAX_MEME_CLIP_SECONDS, avg_new_dur)
        )
        old_dur = float(style.get("avg_clip_duration") or DEFAULT_MEME_CLIP_SECONDS)
        style["avg_clip_duration"] = round(old_dur * 0.65 + avg_new_dur * 0.35, 2)

    if gaps:
        avg_new_gap = sum(gaps) / len(gaps)
        avg_new_gap = max(4.0, min(20.0, avg_new_gap))
        old_gap = float(style.get("avg_gap_seconds") or 10.0)
        style["avg_gap_seconds"] = round(old_gap * 0.65 + avg_new_gap * 0.35, 2)

    queries = list(style.get("successful_queries") or [])
    for q in discovered_queries:
        qc = re.sub(r"\s+", " ", (q or "").strip())
        if qc and qc.lower() not in {x.lower() for x in queries}:
            queries.append(qc)
    style["successful_queries"] = queries[-40:]

    existing_notes = list(style.get("style_notes") or [])
    for n in notes:
        nc = (n or "").strip()
        if nc and nc not in existing_notes:
            existing_notes.append(nc)
    style["style_notes"] = existing_notes[-10:]

    save_learned_style(style)
    return style


# ==============================================================================
# 3. СТАН КОРИСТУВАЧІВ І ЗАВАНТАЖЕННЯ/ВІДПРАВКА ФАЙЛІВ
# ==============================================================================


@dataclass
class UserSession:
    mode: str = "idle"  # idle | wait_main | wait_meme | wait_timestamps | wait_learn_video | wait_feedback
    main_video: Optional[Path] = None
    main_file_id: str = ""
    main_file_size: int = 0
    memes: List[Path] = field(default_factory=list)
    recent_queries: List[str] = field(default_factory=list)
    last_plan: List[Dict[str, Any]] = field(default_factory=list)
    last_mood: str = ""
    feedback_history: List[str] = field(default_factory=list)
    interactive_events: List[Dict[str, Any]] = field(default_factory=list)
    interactive_idx: int = 0
    interactive_choices: List[Dict[str, Any]] = field(default_factory=list)
    processing: bool = False


SESSIONS: dict[int, UserSession] = {}


def user_session_meta_path(user_id: int) -> Path:
    d = DATA_DIR / str(user_id)
    d.mkdir(parents=True, exist_ok=True)
    return d / "session.json"


def save_user_session(user_id: int, session: UserSession) -> None:
    try:
        meta = {
            "main_file_id": session.main_file_id,
            "main_file_size": session.main_file_size,
            "last_plan": session.last_plan,
            "last_mood": session.last_mood,
            "recent_queries": session.recent_queries[-30:],
            "feedback_history": session.feedback_history[-10:],
        }
        user_session_meta_path(user_id).write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.warning("Не вдалося зберегти session.json: %s", exc)


def get_session(user_id: int) -> UserSession:
    if user_id not in SESSIONS:
        user_dir = DATA_DIR / str(user_id)
        memes_dir = user_dir / "memes"
        memes_dir.mkdir(parents=True, exist_ok=True)
        existing_memes = sorted(memes_dir.glob("*.mp4"))
        main_path = user_dir / "main.mp4"
        sess = UserSession(
            main_video=main_path if main_path.exists() else None,
            memes=existing_memes,
        )
        meta_path = user_dir / "session.json"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(meta, dict):
                    sess.main_file_id = str(meta.get("main_file_id") or "")
                    sess.main_file_size = int(meta.get("main_file_size") or 0)
                    sess.last_plan = list(meta.get("last_plan") or [])
                    sess.last_mood = str(meta.get("last_mood") or "")
                    sess.recent_queries = list(meta.get("recent_queries") or [])
                    sess.feedback_history = list(meta.get("feedback_history") or [])
            except Exception as exc:
                logger.warning("Не вдалося прочитати session.json: %s", exc)
        SESSIONS[user_id] = sess
    else:
        # Завжди підхоплюємо main.mp4 з диска, якщо він там є
        main_path = DATA_DIR / str(user_id) / "main.mp4"
        if (not SESSIONS[user_id].main_video or not SESSIONS[user_id].main_video.exists()) and main_path.exists():
            SESSIONS[user_id].main_video = main_path
    return SESSIONS[user_id]


def user_main_path(user_id: int) -> Path:
    d = DATA_DIR / str(user_id)
    d.mkdir(parents=True, exist_ok=True)
    return d / "main.mp4"


def user_memes_dir(user_id: int) -> Path:
    d = DATA_DIR / str(user_id) / "memes"
    d.mkdir(parents=True, exist_ok=True)
    return d


async def ensure_main_video_ready(
    bot: Bot, message: Message, session: UserSession, user_id: int
) -> bool:
    """
    Гарантує, що основне відео доступне для переробки:
    1) якщо main.mp4 уже на диску — одразу повертає True;
    2) якщо користувач відповів (Reply) на відео — підхоплює його;
    3) якщо є збережений main_file_id — автоматично докачує його з Telegram.
    """
    if session.main_video and session.main_video.exists() and session.main_video.stat().st_size > 0:
        return True

    disk_path = user_main_path(user_id)
    if disk_path.exists() and disk_path.stat().st_size > 0:
        session.main_video = disk_path
        return True

    # Якщо користувач зробив Reply на відео (але не на вже змонтоване, якщо є збережений оригінал)
    rep = message.reply_to_message
    if rep and (rep.video or (rep.document and (rep.document.mime_type or "").startswith("video/"))):
        media = rep.video or rep.document
        try:
            await fetch_telegram_file(bot, rep, media.file_id, media.file_size or 0, disk_path)
            session.main_video = disk_path
            session.main_file_id = media.file_id
            session.main_file_size = media.file_size or 0
            save_user_session(user_id, session)
            return True
        except Exception as exc:
            logger.warning("Не вдалося підхопити відео з Reply: %s", exc)

    # Авто-відновлення за збереженим file_id (якщо файл <= 19 МБ)
    if session.main_file_id and session.main_file_size <= 19 * 1024 * 1024:
        try:
            tg_file = await bot.get_file(session.main_file_id)
            await bot.download_file(tg_file.file_path, destination=disk_path)
            if disk_path.exists() and disk_path.stat().st_size > 0:
                session.main_video = disk_path
                return True
        except Exception as exc:
            logger.warning("Не вдалося авто-відновити main.mp4 за file_id: %s", exc)

    return False


async def fetch_telegram_file(
    bot: Bot, message: Message, file_id: str, file_size: int, destination: Path
) -> None:
    if file_size > 19 * 1024 * 1024:
        if TG_CLIENT is None:
            raise RuntimeError(
                "Файл більший за 20 МБ, але Telethon не підключено. "
                "Додай telethon у requirements.txt і TELEGRAM_API_ID / TELEGRAM_API_HASH у Railway."
            )
        tl_msg = await TG_CLIENT.get_messages(message.chat.id, ids=message.message_id)
        if not tl_msg or not tl_msg.media:
            raise RuntimeError("Telethon не зміг знайти медіа у цьому повідомленні.")
        saved = await TG_CLIENT.download_media(tl_msg, file=str(destination))
        if not saved or not destination.exists() or destination.stat().st_size == 0:
            raise RuntimeError("Telethon не зміг зберегти відеофайл на диск.")
        return

    tg_file = await bot.get_file(file_id)
    await bot.download_file(tg_file.file_path, destination=destination)


async def send_video_smart(
    message: Message,
    video_path: Path,
    caption: str,
    reply_markup: InlineKeyboardMarkup,
    width: Optional[int] = None,
    height: Optional[int] = None,
    duration: Optional[int] = None,
) -> None:
    """
    Надсилає відео з явними width/height, щоб Telegram ніколи не розтягував прев'ю та плеєр.
    """
    size_mb = video_path.stat().st_size / (1024 * 1024)
    if size_mb > 48 and TG_CLIENT is not None:
        attrs = []
        if DocumentAttributeVideo is not None and width and height:
            attrs.append(
                DocumentAttributeVideo(
                    duration=int(duration or 0),
                    w=int(width),
                    h=int(height),
                    supports_streaming=True,
                )
            )
        await TG_CLIENT.send_file(
            message.chat.id,
            file=str(video_path),
            caption=caption[:1000],
            supports_streaming=True,
            attributes=attrs or None,
        )
        await message.answer("👇 Напиши правки текстом або обери дію:", reply_markup=reply_markup)
        return

    kwargs: Dict[str, Any] = {
        "video": FSInputFile(video_path),
        "caption": caption[:1000],
        "reply_markup": reply_markup,
        "supports_streaming": True,
    }
    if width and height:
        kwargs["width"] = int(width)
        kwargs["height"] = int(height)
    if duration:
        kwargs["duration"] = int(duration)

    await message.answer_video(**kwargs)


# ==============================================================================
# 4. ПАРСИНГ ТАЙМКОДІВ ТА JSON ВІД GEMINI
# ==============================================================================


def parse_timestamps(text: str, max_duration: Optional[float] = None) -> List[float]:
    tokens = re.findall(r"\d+(?::\d+){0,2}(?:\.\d+)?", text)
    result: List[float] = []

    for tok in tokens:
        parts = tok.split(":")
        try:
            if len(parts) == 1:
                sec = float(parts[0])
            elif len(parts) == 2:
                sec = int(parts[0]) * 60 + float(parts[1])
            elif len(parts) == 3:
                sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
            else:
                continue
        except ValueError:
            continue

        if sec < 0.2:
            continue
        if max_duration is not None and sec >= max_duration - 0.3:
            continue
        result.append(round(sec, 2))

    unique_sorted = sorted(set(result))
    filtered: List[float] = []
    for t in unique_sorted:
        if not filtered or (t - filtered[-1]) >= 0.5:
            filtered.append(t)
    return filtered


def format_mmss(sec: float) -> str:
    total = max(0, int(round(sec)))
    m, s = divmod(total, 60)
    return f"{m}:{s:02d}"


def parse_gemini_meme_plan(
    raw_text: str, max_duration: float, default_clip_sec: float = DEFAULT_MEME_CLIP_SECONDS
) -> Tuple[str, List[Dict[str, Any]]]:
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    match = re.search(r"(\{.*\}|\[.*\])", cleaned, re.DOTALL)
    if not match:
        return "", []

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return "", []

    mood = str(data.get("mood") or "").strip() if isinstance(data, dict) else ""
    items = data.get("inserts", []) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return mood, []

    plan: List[Dict[str, Any]] = []
    seen_queries: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_ts = item.get("timestamp")
        query = str(item.get("query") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if not query:
            continue

        norm_q = re.sub(r"\s+", " ", query.lower())
        if norm_q in seen_queries:
            continue

        try:
            if isinstance(raw_ts, str) and ":" in raw_ts:
                parsed = parse_timestamps(raw_ts, max_duration=max_duration)
                if not parsed:
                    continue
                ts = parsed[0]
            else:
                ts = float(raw_ts)
        except (TypeError, ValueError):
            continue

        try:
            clip_dur = float(item.get("duration", default_clip_sec))
        except (TypeError, ValueError):
            clip_dur = default_clip_sec
        clip_dur = max(
            MIN_MEME_CLIP_SECONDS, min(MAX_MEME_CLIP_SECONDS, round(clip_dur, 1))
        )

        if ts < 0.8 or ts >= max_duration - 0.6:
            continue

        seen_queries.add(norm_q)
        plan.append(
            {
                "timestamp": round(ts, 2),
                "query": query,
                "duration": clip_dur,
                "reason": reason,
            }
        )

    plan.sort(key=lambda x: x["timestamp"])
    filtered: List[Dict[str, Any]] = []
    for entry in plan:
        if not filtered or (entry["timestamp"] - filtered[-1]["timestamp"]) >= 2.5:
            filtered.append(entry)
    return mood, filtered[:MAX_AUTO_INSERTS]


def parse_interactive_events(
    raw_text: str, max_duration: float, default_clip_sec: float = DEFAULT_MEME_CLIP_SECONDS
) -> Tuple[str, List[Dict[str, Any]]]:
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    match = re.search(r"(\{.*\}|\[.*\])", cleaned, re.DOTALL)
    if not match:
        return "", []
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return "", []

    mood = str(data.get("mood") or "").strip() if isinstance(data, dict) else ""
    items = data.get("events", []) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return mood, []

    events: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_ts = item.get("timestamp")
        try:
            if isinstance(raw_ts, str) and ":" in raw_ts:
                parsed = parse_timestamps(raw_ts, max_duration=max_duration)
                if not parsed:
                    continue
                ts = parsed[0]
            else:
                ts = float(raw_ts)
        except (TypeError, ValueError):
            continue

        if ts < 0.8 or ts >= max_duration - 0.6:
            continue

        try:
            clip_dur = float(item.get("duration", default_clip_sec))
        except (TypeError, ValueError):
            clip_dur = default_clip_sec
        clip_dur = max(MIN_MEME_CLIP_SECONDS, min(MAX_MEME_CLIP_SECONDS, round(clip_dur, 1)))

        event_desc = str(item.get("event") or item.get("reason") or "Цікавий момент у кадрі").strip()
        rec = str(item.get("recommendation") or "Влучна реакція під цей момент").strip()
        raw_opts = item.get("options") or []
        opts: List[str] = []
        for o in raw_opts:
            os_clean = str(o or "").strip()
            if os_clean and os_clean.lower() not in {x.lower() for x in opts}:
                opts.append(os_clean)
        while len(opts) < 3:
            cand = random.choice(FALLBACK_MEME_POOL)
            if cand.lower() not in {x.lower() for x in opts}:
                opts.append(cand)

        events.append(
            {
                "timestamp": round(ts, 2),
                "duration": clip_dur,
                "event": event_desc,
                "recommendation": rec,
                "options": opts[:3],
            }
        )

    events.sort(key=lambda x: x["timestamp"])
    filtered: List[Dict[str, Any]] = []
    for ev in events:
        if not filtered or (ev["timestamp"] - filtered[-1]["timestamp"]) >= 2.5:
            filtered.append(ev)
    return mood, filtered[:MAX_AUTO_INSERTS]


def parse_meme_segments_from_gemini(
    raw_text: str, max_duration: float
) -> List[Dict[str, Any]]:
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    match = re.search(r"(\{.*\}|\[.*\])", cleaned, re.DOTALL)
    if not match:
        return []
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return []

    raw_items = data.get("clips", []) if isinstance(data, dict) else data
    if not isinstance(raw_items, list):
        return []

    clips: List[Dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            start = float(item.get("start", 0.0))
            dur = float(item.get("duration", DEFAULT_MEME_CLIP_SECONDS))
        except (TypeError, ValueError):
            continue
        dur = max(MIN_MEME_CLIP_SECONDS, min(MAX_MEME_CLIP_SECONDS, round(dur, 1)))
        if start < 0.0 or start >= max_duration - 0.5:
            continue
        if start + dur > max_duration:
            dur = round(max_duration - start, 2)
        if dur < 1.0:
            continue
        label = str(item.get("label") or "мем з добірки").strip()
        clips.append({"start": round(start, 2), "duration": dur, "label": label})
        if len(clips) >= 12:
            break

    return clips


def parse_learned_patterns_json(raw_text: str) -> Dict[str, Any]:
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    match = re.search(r"(\{.*\})", cleaned, re.DOTALL)
    if not match:
        return {"queries": [], "durations": [], "gaps": [], "notes": []}
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {"queries": [], "durations": [], "gaps": [], "notes": []}

    if not isinstance(data, dict):
        return {"queries": [], "durations": [], "gaps": [], "notes": []}

    queries = [str(q).strip() for q in (data.get("queries") or []) if str(q).strip()]
    durations = []
    for d in data.get("durations") or []:
        try:
            durations.append(float(d))
        except (TypeError, ValueError):
            pass
    gaps = []
    for g in data.get("gaps") or []:
        try:
            gaps.append(float(g))
        except (TypeError, ValueError):
            pass
    notes = [str(n).strip() for n in (data.get("notes") or []) if str(n).strip()]
    return {
        "queries": queries[:12],
        "durations": durations[:12],
        "gaps": gaps[:12],
        "notes": notes[:5],
    }


# ==============================================================================
# 5. GEMINI API (АНАЛІЗ ВІДЕО + УРАХУВАННЯ ПРАВОК КОРИСТУВАЧА)
# ==============================================================================


async def _prepare_gemini_analysis_clip(
    ffmpeg_path: str, video_path: Path, duration: float, tmp_dir: Path
) -> Path:
    """
    Створює легку проксі-копію 360p@8fps для довгих (>45с) або великих (>15 МБ) відео,
    щоб Gemini швидко аналізував ролик без таймаутів.
    """
    size_mb = video_path.stat().st_size / (1024 * 1024)
    if size_mb <= 15 and duration <= 45:
        return video_path

    proxy_path = tmp_dir / "gemini_proxy.mp4"
    code, _, _ = await run_subprocess(
        ffmpeg_path,
        "-y",
        "-i",
        str(video_path),
        "-vf",
        "scale=trunc(iw*sar/2)*2:ih,setsar=1,scale='min(360,iw)':-2,fps=8",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "34",
        "-c:a",
        "aac",
        "-b:a",
        "48k",
        "-ac",
        "1",
        str(proxy_path),
    )
    if code == 0 and proxy_path.exists() and proxy_path.stat().st_size > 0:
        return proxy_path
    return video_path


async def _upload_and_wait_gemini_file(
    http: aiohttp.ClientSession, api_key: str, video_path: Path
) -> Tuple[str, str]:
    video_bytes = video_path.read_bytes()
    upload_url = (
        f"https://generativelanguage.googleapis.com/upload/v1beta/files"
        f"?uploadType=media&key={api_key}"
    )
    async with http.post(
        upload_url,
        data=video_bytes,
        headers={"Content-Type": "video/mp4"},
    ) as resp:
        if resp.status >= 400:
            err_txt = await resp.text()
            raise RuntimeError(f"Gemini upload error ({resp.status}): {err_txt[:250]}")
        upload_data = await resp.json()

    file_obj = upload_data.get("file", upload_data)
    file_name = file_obj.get("name")
    file_uri = file_obj.get("uri")
    state = file_obj.get("state", "ACTIVE")

    if not file_name or not file_uri:
        raise RuntimeError("Gemini не повернув URI завантаженого файлу.")

    for _ in range(45):
        if state == "ACTIVE":
            break
        if state == "FAILED":
            raise RuntimeError("Gemini не зміг обробити відеофайл.")
        await asyncio.sleep(2)
        status_url = (
            f"https://generativelanguage.googleapis.com/v1beta/{file_name}?key={api_key}"
        )
        async with http.get(status_url) as st_resp:
            if st_resp.status == 200:
                st_data = await st_resp.json()
                state = st_data.get("state", state)

    if state != "ACTIVE":
        raise RuntimeError("Таймаут обробки відео на стороні Gemini.")

    return file_name, file_uri


async def _delete_gemini_file(
    http: aiohttp.ClientSession, api_key: str, file_name: Optional[str]
) -> None:
    if not file_name:
        return
    del_url = (
        f"https://generativelanguage.googleapis.com/v1beta/{file_name}?key={api_key}"
    )
    try:
        async with http.delete(del_url):
            pass
    except Exception:
        pass


async def _discover_gemini_models(
    http: aiohttp.ClientSession, api_key: str
) -> List[str]:
    """Автоматично отримує список доступних моделей Gemini для цього API-ключа."""
    global DISCOVERED_GEMINI_MODELS
    if DISCOVERED_GEMINI_MODELS:
        return DISCOVERED_GEMINI_MODELS

    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
    found: List[Tuple[Tuple[int, float, int, int], str]] = []
    skip_words = ("embedding", "aqa", "imagen", "veo", "tts", "audio", "robotics", "computer-use", "image")

    try:
        async with http.get(url) as resp:
            if resp.status == 200:
                data = await resp.json()
                for m in data.get("models") or []:
                    methods = m.get("supportedGenerationMethods") or []
                    if "generateContent" not in methods:
                        continue
                    raw_name = str(m.get("name") or "")
                    short_name = raw_name.removeprefix("models/")
                    low = short_name.lower()
                    if "gemini" not in low or any(sw in low for sw in skip_words):
                        continue
                    ver_match = re.search(r"gemini-(\d+(?:\.\d+)?)", low)
                    ver = float(ver_match.group(1)) if ver_match else 0.0
                    is_flash = 1 if "flash" in low else 0
                    not_lite = 1 if "lite" not in low else 0
                    not_exp = 1 if ("exp" not in low and "thinking" not in low) else 0
                    found.append(((is_flash, ver, not_lite, not_exp), short_name))
    except Exception as exc:
        logger.warning("Не вдалося отримати список моделей Gemini: %s", exc)

    found.sort(key=lambda x: x[0], reverse=True)
    ordered = [name for _, name in found]
    for fallback in GEMINI_MODELS:
        if fallback not in ordered:
            ordered.append(fallback)

    DISCOVERED_GEMINI_MODELS = ordered[:6]
    logger.info("Доступні моделі Gemini: %s", DISCOVERED_GEMINI_MODELS)
    return DISCOVERED_GEMINI_MODELS


async def _call_gemini_json(
    http: aiohttp.ClientSession,
    api_key: str,
    parts: List[Dict[str, Any]],
    temperature: float = 0.65,
) -> str:
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
        },
    }
    models_to_try = await _discover_gemini_models(http, api_key)
    errors: List[str] = []
    for model in models_to_try:
        gen_url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={api_key}"
        )
        async with http.post(gen_url, json=payload) as g_resp:
            if g_resp.status == 200:
                g_data = await g_resp.json()
                candidates = g_data.get("candidates") or []
                if candidates:
                    out_parts = candidates[0].get("content", {}).get("parts", [])
                    text = "".join(p.get("text", "") for p in out_parts)
                    if text.strip():
                        return text
                errors.append(f"{model}: порожня відповідь")
            else:
                err_body = (await g_resp.text())[:140]
                errors.append(f"{model}: HTTP {g_resp.status} {err_body}")
    raise RuntimeError(" | ".join(errors) or "Невідома помилка Gemini")


async def analyze_video_with_gemini(
    api_key: str,
    video_path: Path,
    duration: float,
    avoid_queries: Optional[List[str]] = None,
    user_instructions: Optional[str] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    style = load_learned_style()
    learned_dur = float(style.get("avg_clip_duration") or DEFAULT_MEME_CLIP_SECONDS)
    if duration <= 30:
        target_count = 3
    elif duration <= 75:
        target_count = 5
    elif duration <= 140:
        target_count = 6
    else:
        target_count = 7

    avoid_block = ""
    if avoid_queries:
        recent_str = ", ".join(f"'{q}'" for q in avoid_queries[-15:])
        avoid_block = f"\nНЕ повторюй ці меми: {recent_str}.\n"

    user_block = ""
    if user_instructions:
        user_block = (
            f"\nПЕРШОЧЕРГОВІ ПОБАЖАННЯ КОРИСТУВАЧА (ОБОВ'ЯЗКОВО ВИКОНАЙ):\n"
            f"{user_instructions}\n"
        )

    prompt = (
        f"Ти — топовий TikTok/Reels монтажер. Тривалість відео: {duration:.1f} секунд.\n"
        f"Уважно ПОДИВИСЬ на конкретні РУХИ, ЖЕСТИ, МІМІКУ та ДІЇ людини в кадрі (наприклад: вкусила/ковтнула їжу, "
        f"здивовано подивилася, махнула рукою, похитнулася, засміялася, різко повернулася, щось підняла чи впустила) та ПОСЛУХАЙ звук.\n"
        f"Підбери {target_count} найлогічніших і найсмішніших моментів рівномірно по всьому відео "
        f"(між 2.0с та {max(3.0, duration - 2.0):.1f}с), куди вставити короткий мем зі звуком з YouTube (1.6–2.8 сек).\n"
        f"{user_block}{avoid_block}\n"
        "ГОЛОВНІ ПРАВИЛА ЛОГІКИ ТА ВЛУЧАННЯ:\n"
        "1. ПРИВ'ЯЗКА ДО РУХУ/ДІЇ: кожен мем має бути прямою реакцією або пародією на КОНКРЕТНИЙ РУХ чи емоцію людини саме на цій секунді "
        "(наприклад: людина швидко їсть -> 'кот быстро ест мем' або 'вкуснотища мем'; здивування/погляд -> 'кот в шоке мем' або 'подозрительный взгляд мем'; "
        "незграбний рух/фейл -> 'это фиаско братан мем'; радість/танець -> 'радостный кот танцует мем'; схвалення/круто -> 'аплодисменты мем' або 'кайф мем').\n"
        "2. ТОЧНИЙ ТАЙМІНГ: став timestamp одразу ПІСЛЯ завершення ключового руху чи фрази (щоб мем виглядав як логічний панчлайн, а не перебивав дію на півслові).\n"
        "3. ТІЛЬКИ КАДРИ З ФІЛЬМІВ І МЕМ-НАРІЗКИ ДЛЯ МОНТАЖУ: поле query має бути назвою відомої короткої вставки для монтажу зі звуком "
        "(кадри з фільмів, реакції акторів, культові меми: наприклад 'Джон Траволта в растерянности мем', 'Ди Каприо с бокалом мем', "
        "'Шрек удивленный мем', 'грустный сидит ждет мем', 'ну да ну да мем', 'кот в шоке мем', 'аплодисменты из фильма мем'), "
        "2–5 слів, ТІЛЬКИ українською або російською.\n"
        "4. ДОРЕЧНІСТЬ: жодного рандому! Якщо в кадрі сім'я чи діти — тільки добрий гумор без трешу і матюків.\n\n"
        "Поверни ТІЛЬКИ JSON:\n"
        f'{{"mood": "коротко про що відео", "inserts": [{{"timestamp": 12.5, "duration": {min(2.4, learned_dur):.1f}, "query": "відомий мем під цей рух", "reason": "який саме рух/дія відбувається на цій секунді"}}]}}'
    )

    timeout = aiohttp.ClientTimeout(total=210)
    with tempfile.TemporaryDirectory(prefix="gem_ana_") as tmp:
        clip_for_ai = await _prepare_gemini_analysis_clip(
            FFMPEG_PATH, video_path, duration, Path(tmp)
        )
        async with aiohttp.ClientSession(timeout=timeout) as http:
            file_name: Optional[str] = None
            try:
                file_name, file_uri = await _upload_and_wait_gemini_file(
                    http, api_key, clip_for_ai
                )
                text = await _call_gemini_json(
                    http,
                    api_key,
                    [
                        {"fileData": {"mimeType": "video/mp4", "fileUri": file_uri}},
                        {"text": prompt},
                    ],
                    temperature=0.6,
                )
                mood, plan = parse_gemini_meme_plan(
                    text, max_duration=duration, default_clip_sec=learned_dur
                )
                if not plan:
                    raise RuntimeError("Gemini повернув порожній план вставок.")
                return mood, plan
            finally:
                await _delete_gemini_file(http, api_key, file_name)


async def analyze_video_interactive_with_gemini(
    api_key: str,
    video_path: Path,
    duration: float,
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Аналізує відео та для кожної ключової події/руху пропонує 3 варіанти
    кадрів із фільмів / мем-вставок для монтажу, щоб користувач міг сам обрати.
    """
    style = load_learned_style()
    learned_dur = float(style.get("avg_clip_duration") or DEFAULT_MEME_CLIP_SECONDS)
    if duration <= 25:
        target_count = 3
    elif duration <= 65:
        target_count = 5
    else:
        target_count = 6

    prompt = (
        f"Ти — режисер монтажу TikTok/Reels, який допомагає користувачу змонтувати відео тривалістю {duration:.1f} секунд.\n"
        f"Уважно ПОДИВИСЬ на конкретні РУХИ, ЖЕСТИ, МІМІКУ, ДІЇ людей у кадрі та ПОСЛУХАЙ звук.\n"
        f"Знайди {target_count} найкращих моментів (між 1.8с та {max(3.0, duration - 1.8):.1f}с) для мем-вставок.\n"
        f"Для КОЖНОГО моменту:\n"
        f"- коротко опиши, що відбувається в кадрі (поле event);\n"
        f"- дай коротку пораду, яка емоція/жарт сюди зайде (поле recommendation);\n"
        f"- запропонуй РІВНО 3 РІЗНИХ варіанти коротких вставок для монтажу зі звуком (поле options): "
        f"культові кадри з фільмів/серіалів, реакції акторів або популярні меми (наприклад: 'Джон Траволта в растерянности мем', "
        f"'Ди Каприо с бокалом мем', 'грустный сидит ждет мем', 'ну да ну да мем', 'кот в шоке мем', 'аплодисменты из фильма мем', 'Шрек удивленный мем').\n\n"
        "ПРАВИЛА:\n"
        "1. Тільки реальні короткі вставки для монтажу зі звуком (2–5 слів + 'мем'), ТІЛЬКИ українською або російською.\n"
        "2. Таймінг (timestamp) — одразу ПІСЛЯ ключового руху/жесту, щоб вставка була логічним панчлайном.\n"
        "3. Усі 3 варіанти в options мають бути різними за подачею (наприклад: кадр із фільму, смішна тварина/мульт, звукова реакція).\n\n"
        "Поверни ТІЛЬКИ JSON:\n"
        f'{{"mood": "коротко про що відео", "events": [{{"timestamp": 8.5, "duration": {min(2.4, learned_dur):.1f}, '
        '"event": "що саме робить людина в цей момент", "recommendation": "чому сюди пасує вставка", '
        '"options": ["варіант 1 мем", "варіант 2 мем", "варіант 3 мем"]}}]}}'
    )

    timeout = aiohttp.ClientTimeout(total=210)
    with tempfile.TemporaryDirectory(prefix="gem_int_") as tmp:
        clip_for_ai = await _prepare_gemini_analysis_clip(
            FFMPEG_PATH, video_path, duration, Path(tmp)
        )
        async with aiohttp.ClientSession(timeout=timeout) as http:
            file_name: Optional[str] = None
            try:
                file_name, file_uri = await _upload_and_wait_gemini_file(
                    http, api_key, clip_for_ai
                )
                text = await _call_gemini_json(
                    http,
                    api_key,
                    [
                        {"fileData": {"mimeType": "video/mp4", "fileUri": file_uri}},
                        {"text": prompt},
                    ],
                    temperature=0.65,
                )
                mood, events = parse_interactive_events(
                    text, max_duration=duration, default_clip_sec=learned_dur
                )
                if not events:
                    raise RuntimeError("Gemini повернув порожній список подій.")
                return mood, events
            finally:
                await _delete_gemini_file(http, api_key, file_name)


async def revise_plan_with_gemini(
    api_key: str,
    video_path: Path,
    duration: float,
    current_plan: List[Dict[str, Any]],
    current_mood: str,
    feedback_text: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Враховує текстові правки користувача та оновлює план вставок мемів.
    Якщо поточний план уже є — працює швидко, а за потреби переглядає відео.
    """
    plan_json = json.dumps(current_plan, ensure_ascii=False, indent=2)
    prompt = (
        f"Ти — відеомонтажер, який переробляє монтаж за правками користувача.\n"
        f"Тривалість відео: {duration:.1f} секунд. Попередній настрій: {current_mood or 'невідомо'}.\n"
        f"ПОТОЧНИЙ ПЛАН ВСТАВОК:\n{plan_json}\n\n"
        f"ПРАВКИ КОРИСТУВАЧА (ВИКОНАЙ ТОЧНО):\n{feedback_text}\n\n"
        "Правила:\n"
        "- Якщо користувач просить прибрати певний мем — видали його.\n"
        "- Якщо просить замінити мем або додати на конкретному таймкоді — заміни/додай саме там.\n"
        "- Якщо просить більше/менше мемів, іншу тему, іншу довжину (1.4–3.5с) — перебудуй план під його запит.\n"
        "- Поле query — короткий популярний запит відомого YouTube-мему зі звуком українською або російською (2–4 слова + 'мем').\n"
        "- Усі timestamp мають бути в межах від 1.0 до "
        f"{max(2.0, duration - 1.0):.1f} секунд.\n\n"
        "Поверни ТІЛЬКИ JSON:\n"
        '{"mood": "оновлений опис стилю", "inserts": [{"timestamp": 12.5, "duration": 2.3, "query": "популярний мем", "reason": "з урахуванням правки"}]}'
    )

    timeout = aiohttp.ClientTimeout(total=180)
    need_video = (not current_plan) or any(
        kw in feedback_text.lower()
        for kw in ("перероби все", "інші моменти", "додай ще", "більше мем", "подивись", "де ")
    )

    with tempfile.TemporaryDirectory(prefix="gem_rev_") as tmp:
        async with aiohttp.ClientSession(timeout=timeout) as http:
            file_name: Optional[str] = None
            try:
                parts: List[Dict[str, Any]] = []
                if need_video and video_path.exists():
                    clip_for_ai = await _prepare_gemini_analysis_clip(
                        FFMPEG_PATH, video_path, duration, Path(tmp)
                    )
                    file_name, file_uri = await _upload_and_wait_gemini_file(
                        http, api_key, clip_for_ai
                    )
                    parts.append({"fileData": {"mimeType": "video/mp4", "fileUri": file_uri}})
                parts.append({"text": prompt})

                text = await _call_gemini_json(http, api_key, parts, temperature=0.55)
                mood, plan = parse_gemini_meme_plan(
                    text, max_duration=duration, default_clip_sec=DEFAULT_MEME_CLIP_SECONDS
                )
                if not plan:
                    raise RuntimeError("Не вдалося сформувати оновлений план за правками.")
                return mood or current_mood, plan
            finally:
                await _delete_gemini_file(http, api_key, file_name)


async def learn_from_reference_video(
    api_key: str, video_path: Path, duration: float
) -> Dict[str, Any]:
    prompt = (
        f"Ти — аналітик вірусного відеомонтажу. Тривалість відео: {duration:.1f}с. "
        "Подивись це відео та розпізнай використані мем-вставки, їхню тривалість (сек), "
        "інтервал між вставками (сек) та прийом гумору.\n"
        "Поверни ТІЛЬКИ JSON:\n"
        '{"queries": ["пошуковий запит мему ua/ru"], "durations": [2.2], "gaps": [10.0], "notes": ["прийом гумору"]}'
    )
    timeout = aiohttp.ClientTimeout(total=180)
    with tempfile.TemporaryDirectory(prefix="gem_learn_") as tmp:
        clip_for_ai = await _prepare_gemini_analysis_clip(
            FFMPEG_PATH, video_path, duration, Path(tmp)
        )
        async with aiohttp.ClientSession(timeout=timeout) as http:
            file_name: Optional[str] = None
            try:
                file_name, file_uri = await _upload_and_wait_gemini_file(
                    http, api_key, clip_for_ai
                )
                text = await _call_gemini_json(
                    http,
                    api_key,
                    [
                        {"fileData": {"mimeType": "video/mp4", "fileUri": file_uri}},
                        {"text": prompt},
                    ],
                    temperature=0.5,
                )
                parsed = parse_learned_patterns_json(text)
                return integrate_video_learning(
                    parsed["durations"],
                    parsed["gaps"],
                    parsed["queries"],
                    parsed["notes"],
                )
            except Exception:
                return integrate_video_learning([], [], [], ["динамічні короткі вставки"])
            finally:
                await _delete_gemini_file(http, api_key, file_name)


# ==============================================================================
# 6. ПОШУК І ЗАВАНТАЖЕННЯ МЕМІВ ІЗ YOUTUBE (ГАРАНТОВАНО ЗІ ЗВУКОМ!)
# ==============================================================================


def _yt_client_profiles(cookies_file: Optional[Path]) -> List[Dict[str, Any]]:
    """
    Повертає набір профілів yt-dlp від найнадійнішого до резервного:
    1) з cookies (tv/web_safari/mweb),
    2) з cookies (стандартний клієнт yt-dlp),
    3) без cookies через android_vr/ios (часто обходить bot-check на датацентрах).
    """
    profiles: List[Dict[str, Any]] = []
    if cookies_file and cookies_file.exists():
        profiles.append(
            {
                "cookiefile": str(cookies_file),
                "extractor_args": {"youtube": {"player_client": ["tv", "web_safari", "mweb"]}},
            }
        )
        profiles.append({"cookiefile": str(cookies_file)})
    profiles.append(
        {"extractor_args": {"youtube": {"player_client": ["android_vr", "ios"]}}}
    )
    profiles.append(
        {"extractor_args": {"youtube": {"player_client": ["tv_embedded", "web"]}}}
    )
    return profiles


def pick_youtube_candidates(
    entries: List[Dict[str, Any]], max_sec: int = 25
) -> List[str]:
    """Повертає до 4 найкращих URL коротких мем-відео без довгих добірок."""
    scored: List[Tuple[float, str]] = []
    bad_words = (
        "подборка",
        "сборник",
        "компиляция",
        "1 час",
        "10 часов",
        "все мемы",
        "топ 10",
        "топ 50",
        "100 мемов",
    )
    for entry in entries:
        if not entry:
            continue
        vid_id = entry.get("id")
        url = (
            f"https://www.youtube.com/watch?v={vid_id}"
            if vid_id
            else (entry.get("webpage_url") or entry.get("url"))
        )
        if not url:
            continue
        title = str(entry.get("title") or "").lower()
        if any(bw in title for bw in bad_words):
            continue

        dur = entry.get("duration")
        if isinstance(dur, (int, float)):
            if dur < 1 or dur > max_sec:
                continue
            score = abs(dur - 4.0)
        else:
            score = 15.0

        if "мем" in title or "монтаж" in title or "реакц" in title or "meme" in title:
            score -= 2.0
        scored.append((score, url))

    scored.sort(key=lambda x: x[0])
    seen: set[str] = set()
    urls: List[str] = []
    for _, u in scored:
        if u not in seen:
            seen.add(u)
            urls.append(u)
        if len(urls) >= 4:
            break
    return urls


def build_youtube_search_queries(query: str) -> List[str]:
    base = re.sub(r"\s+", " ", query.strip())
    words = [w for w in base.split() if len(w) >= 2]
    queries: List[str] = []
    if "мем" in base.lower():
        queries.append(f"ytsearch8:{base} для монтажа")
        queries.append(f"ytsearch8:{base}")
    else:
        queries.append(f"ytsearch8:{base} мем для монтажа")
        queries.append(f"ytsearch8:{base} мем")
    if len(words) > 2:
        short = " ".join(words[:2])
        if "мем" not in short.lower():
            short += " мем"
        queries.append(f"ytsearch8:{short}")
    return queries


def _download_youtube_meme_sync(
    query: str,
    out_dir: Path,
    idx: int,
    ffmpeg_path: str,
    cookies_file: Optional[Path] = None,
) -> Tuple[Optional[Path], str]:
    """
    Шукає і скачує мем-кліп із YouTube зі звуком.
    Повертає (шлях_до_файлу, діагностична_помилка_якщо_не_вийшло).
    """
    profiles = _yt_client_profiles(cookies_file)
    search_queries = build_youtube_search_queries(query)
    candidate_urls: List[str] = []
    last_err = ""

    for sq in search_queries:
        for prof in profiles[:2]:
            search_opts: Dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "socket_timeout": 15,
                "extract_flat": "in_playlist",
                **prof,
            }
            try:
                with yt_dlp.YoutubeDL(search_opts) as ydl:
                    info = ydl.extract_info(sq, download=False)
                    entries = (info or {}).get("entries") or []
                    urls = pick_youtube_candidates(entries, max_sec=25)
                    if not urls:
                        urls = pick_youtube_candidates(entries, max_sec=60)
                    if urls:
                        candidate_urls.extend(u for u in urls if u not in candidate_urls)
                        break
            except Exception as exc:
                last_err = str(exc)[:180]
                logger.warning("YouTube search skip (%s): %s", sq, last_err)
        if len(candidate_urls) >= 3:
            break

    if not candidate_urls:
        return None, last_err or "YouTube не повернув коротких результатів"

    for c_idx, video_url in enumerate(candidate_urls[:3]):
        out_stem = f"yt_meme_{idx:02d}_{c_idx}"
        out_template = str(out_dir / f"{out_stem}.%(ext)s")

        for prof in profiles:
            dl_opts: Dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "socket_timeout": 20,
                "retries": 1,
                "ffmpeg_location": ffmpeg_path,
                "format": (
                    "best[ext=mp4][height<=720][acodec!=none][vcodec!=none]/"
                    "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
                    "bestvideo[height<=720]+bestaudio/"
                    "best[height<=720][acodec!=none]/best"
                ),
                "merge_output_format": "mp4",
                "outtmpl": out_template,
                "max_filesize": 25 * 1024 * 1024,
                **prof,
            }
            try:
                with yt_dlp.YoutubeDL(dl_opts) as ydl:
                    ydl.download([video_url])
                found = [
                    p
                    for p in sorted(out_dir.glob(f"{out_stem}.*"))
                    if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}
                    and p.stat().st_size > 1024
                ]
                if found:
                    return found[0], ""
            except Exception as exc:
                last_err = str(exc)[:180]
                logger.warning("YouTube dl fail (%s): %s", video_url, last_err)

    return None, last_err or "Не вдалося скачати відео з YouTube"


async def download_youtube_meme_with_audio(
    query: str,
    out_dir: Path,
    idx: int,
    ffmpeg_path: str,
    ffprobe_path: Optional[str],
    cookies_file: Optional[Path] = None,
) -> Tuple[Optional[Path], str]:
    path, err = await asyncio.to_thread(
        _download_youtube_meme_sync, query, out_dir, idx, ffmpeg_path, cookies_file
    )
    if not path or not path.exists():
        return None, err

    dur, _, _, has_audio = await probe_video_info(ffmpeg_path, ffprobe_path, path)
    if not has_audio or dur < 0.8:
        logger.warning("Пропускаємо YouTube-кліп без звуку або занадто короткий: %s", path.name)
        return None, "кліп без звуку"
    return path, ""


def _download_reference_video_sync(
    url: str, out_dir: Path, ffmpeg_path: str, cookies_file: Optional[Path] = None
) -> Optional[Path]:
    for prof in _yt_client_profiles(cookies_file):
        opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 25,
            "retries": 2,
            "ffmpeg_location": ffmpeg_path,
            "format": (
                "best[ext=mp4][height<=720][acodec!=none][vcodec!=none]/"
                "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
                "best[height<=720]/best"
            ),
            "merge_output_format": "mp4",
            "outtmpl": str(out_dir / "ref_pack.%(ext)s"),
            "max_filesize": 250 * 1024 * 1024,
            **prof,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
            files = sorted(out_dir.glob("ref_pack.*"))
            if files:
                return files[0]
        except Exception as exc:
            logger.warning("Reference download skip (%s): %s", url, exc)
    return None


async def download_reference_video_by_url(
    url: str, out_dir: Path, ffmpeg_path: str, cookies_file: Optional[Path] = None
) -> Optional[Path]:
    return await asyncio.to_thread(
        _download_reference_video_sync, url, out_dir, ffmpeg_path, cookies_file
    )


def extract_coub_media_urls(coub_item: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    fv = coub_item.get("file_versions") or {}
    html5 = fv.get("html5") or {}
    share = fv.get("share") or {}

    if isinstance(share, dict) and share.get("default"):
        return str(share["default"]), None

    video_dict = html5.get("video") or {}
    audio_dict = html5.get("audio") or {}

    video_url = None
    for q in ("high", "med", "higher"):
        cand = video_dict.get(q)
        if isinstance(cand, dict) and cand.get("url"):
            video_url = str(cand["url"])
            break

    audio_url = None
    for q in ("high", "med"):
        cand = audio_dict.get(q)
        if isinstance(cand, dict) and cand.get("url"):
            audio_url = str(cand["url"])
            break

    return video_url, audio_url


async def download_coub_meme_with_audio(
    query: str, out_dir: Path, idx: int, ffmpeg_path: str, ffprobe_path: Optional[str]
) -> Optional[Path]:
    """Резервний пошук на Coub — бере ТІЛЬКИ кліпи зі звуком."""
    clean_q = re.sub(r"\b(мем|для монтажа|реакция)\b", "", query, flags=re.IGNORECASE).strip()
    search_variants = [query.strip()]
    if clean_q and clean_q.lower() != query.strip().lower():
        search_variants.append(clean_q)

    timeout = aiohttp.ClientTimeout(total=20)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; VideoMemeBot/1.0)"}

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as http:
        picked: Tuple[Optional[str], Optional[str]] = (None, None)
        for variant in search_variants:
            url = (
                f"https://coub.com/api/v2/search/coubs"
                f"?q={quote_plus(variant)}&order_by=relevance&per_page=10"
            )
            try:
                async with http.get(url) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
                    for c in data.get("coubs") or []:
                        if c.get("age_restricted"):
                            continue
                        v_url, a_url = extract_coub_media_urls(c)
                        if v_url and (a_url or "share" in v_url):
                            picked = (v_url, a_url)
                            break
                    if picked[0]:
                        break
            except Exception as exc:
                logger.warning("Coub search err: %s", exc)

        video_url, audio_url = picked
        if not video_url:
            return None

        vid_path = out_dir / f"coub_v_{idx:02d}.mp4"
        out_path = out_dir / f"coub_meme_{idx:02d}.mp4"
        try:
            async with http.get(video_url) as v_resp:
                if v_resp.status != 200:
                    return None
                vid_path.write_bytes(await v_resp.read())

            if not audio_url:
                _, _, _, has_a = await probe_video_info(ffmpeg_path, ffprobe_path, vid_path)
                if not has_a:
                    return None
                vid_path.rename(out_path)
                return out_path

            aud_path = out_dir / f"coub_a_{idx:02d}.mp3"
            async with http.get(audio_url) as a_resp:
                if a_resp.status != 200:
                    return None
                aud_path.write_bytes(await a_resp.read())

            code, _, _ = await run_subprocess(
                ffmpeg_path,
                "-y",
                "-i",
                str(vid_path),
                "-i",
                str(aud_path),
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-shortest",
                str(out_path),
            )
            if code == 0 and out_path.exists():
                return out_path
        except Exception as exc:
            logger.warning("Coub dl err: %s", exc)
    return None


async def fetch_meme_youtube_first(
    query: str,
    out_dir: Path,
    idx: int,
    ffmpeg_path: str,
    ffprobe_path: Optional[str],
    cookies_file: Optional[Path],
    local_memes: List[Path],
) -> Tuple[Optional[Path], str, str]:
    """
    Пріоритет:
    1) Своя бібліотека (якщо користувач додав меми вручну),
    2) YouTube зі звуком (основне джерело),
    3) YouTube зі звуком за спрощеним запитом,
    4) Coub зі звуком (останній резерв).
    """
    if local_memes:
        return local_memes[idx % len(local_memes)], "Своя бібліотека", ""

    yt_file, yt_err = await download_youtube_meme_with_audio(
        query, out_dir, idx, ffmpeg_path, ffprobe_path, cookies_file=cookies_file
    )
    if yt_file and yt_file.exists():
        return yt_file, "YouTube", ""

    fb_query = random.choice(FALLBACK_MEME_POOL)
    yt_fb, yt_err2 = await download_youtube_meme_with_audio(
        fb_query, out_dir, idx + 50, ffmpeg_path, ffprobe_path, cookies_file=cookies_file
    )
    if yt_fb and yt_fb.exists():
        return yt_fb, "YouTube", ""

    coub_file = await download_coub_meme_with_audio(
        query, out_dir, idx, ffmpeg_path, ffprobe_path
    )
    if coub_file and coub_file.exists():
        return coub_file, "Coub", yt_err or yt_err2

    return None, "none", yt_err or yt_err2


# ==============================================================================
# 7. FFmpeg: ПРАВИЛЬНІ ПРОПОРЦІЇ (SAR -> DAR -> ROTATION) + BLUR-ФОН + ЗВУК
# ==============================================================================


async def run_subprocess(*cmd: str) -> Tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    return (
        proc.returncode or 0,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


def _apply_sar_and_rotation(
    width: int, height: int, sar_num: int, sar_den: int, rotation: int
) -> Tuple[int, int]:
    """Обчислює реальні розміри відображення (Display Width x Height) без розтягування."""
    disp_w = width
    disp_h = height
    if sar_num > 0 and sar_den > 0 and sar_num != sar_den:
        disp_w = int(round(width * sar_num / sar_den))
    if abs(rotation) % 180 == 90:
        disp_w, disp_h = disp_h, disp_w
    return max(2, disp_w), max(2, disp_h)


async def probe_video_info(
    ffmpeg_path: str, ffprobe_path: Optional[str], video_path: Path
) -> Tuple[float, int, int, bool]:
    """
    Визначає тривалість, реальні display width/height (з урахуванням SAR та повороту iPhone)
    і наявність аудіодоріжки.
    """
    if ffprobe_path:
        code, out, _ = await run_subprocess(
            ffprobe_path,
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,width,height,sample_aspect_ratio:stream_tags=rotate:stream_side_data=rotation",
            "-of",
            "json",
            str(video_path),
        )
        if code == 0 and out.strip():
            try:
                data = json.loads(out)
                duration = float(data.get("format", {}).get("duration", 0.0))
                width, height, has_audio = 720, 1280, False
                sar_num, sar_den, rotation = 1, 1, 0
                for st in data.get("streams", []):
                    if st.get("codec_type") == "video":
                        width = int(st.get("width") or width)
                        height = int(st.get("height") or height)
                        sar_str = str(st.get("sample_aspect_ratio") or "")
                        if ":" in sar_str:
                            parts = sar_str.split(":")
                            try:
                                sar_num, sar_den = int(parts[0]), int(parts[1])
                            except ValueError:
                                pass
                        tags = st.get("tags") or {}
                        if tags.get("rotate"):
                            try:
                                rotation = int(float(tags["rotate"]))
                            except ValueError:
                                pass
                        for sd in st.get("side_data_list") or []:
                            if "rotation" in sd:
                                try:
                                    rotation = int(float(sd["rotation"]))
                                except ValueError:
                                    pass
                    elif st.get("codec_type") == "audio":
                        has_audio = True
                if duration > 0:
                    disp_w, disp_h = _apply_sar_and_rotation(
                        width, height, sar_num, sar_den, rotation
                    )
                    return duration, disp_w, disp_h, has_audio
            except Exception:
                pass

    _, _, err = await run_subprocess(ffmpeg_path, "-i", str(video_path))
    dur_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    duration = 10.0
    if dur_match:
        h, m, s = dur_match.groups()
        duration = int(h) * 3600 + int(m) * 60 + float(s)

    res_match = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", err)
    width, height = (
        (int(res_match.group(1)), int(res_match.group(2)))
        if res_match
        else (720, 1280)
    )
    sar_match = re.search(r"SAR\s+(\d+):(\d+)", err)
    sar_num, sar_den = (
        (int(sar_match.group(1)), int(sar_match.group(2))) if sar_match else (1, 1)
    )
    rot_match = re.search(r"(?:rotate\s*:\s*|rotation of\s*)(-?\d+)", err)
    rotation = int(rot_match.group(1)) if rot_match else 0

    disp_w, disp_h = _apply_sar_and_rotation(width, height, sar_num, sar_den, rotation)
    has_audio = bool(re.search(r"Stream #\d+:\d+.*Audio:", err))
    return duration, disp_w, disp_h, has_audio


def clamp_dimensions(width: int, height: int, max_side: int = 720) -> Tuple[int, int]:
    """Зберігає точні пропорції відео, обмежуючи меншу або більшу сторону для швидкого рендеру."""
    max_long = 1280
    scale = min(1.0, max_long / max(width, height, 1))
    short_side = min(width, height) * scale
    if short_side > max_side:
        scale *= max_side / short_side
    w = max(2, int(round(width * scale / 2)) * 2)
    h = max(2, int(round(height * scale / 2)) * 2)
    return w, h


async def normalize_segment(
    ffmpeg_path: str,
    src: Path,
    dst: Path,
    width: int,
    height: int,
    has_audio: bool,
    start: Optional[float] = None,
    duration: Optional[float] = None,
    blur_bg: bool = False,
) -> None:
    """
    Конвертує сегмент у точні пропорції width x height:
    - СПОЧАТКУ приводить пікселі до квадратних (scale=trunc(iw*sar/2)*2:ih,setsar=1),
      що на 100% усуває розтягування картинки.
    - Для мемів (blur_bg=True) повністю вписує кадр із розмитим фоном.
    - Вирівнює гучність і додає плавний перехід звуку.
    """
    cmd = [ffmpeg_path, "-y"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(src)]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]

    if not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]

    pre_square = "scale=trunc(iw*sar/2)*2:ih,setsar=1"

    if blur_bg:
        filter_complex = (
            f"[0:v]{pre_square},split=2[bg][fg];"
            f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1,boxblur=16:2[bg_blur];"
            f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease,setsar=1[fg_fit];"
            "[bg_blur][fg_fit]overlay=(W-w)/2:(H-h)/2,fps=30,setsar=1,format=yuv420p[vout]"
        )
        cmd += ["-filter_complex", filter_complex, "-map", "[vout]"]
        if has_audio:
            cmd += ["-map", "0:a:0", "-af", "dynaudnorm=f=150:g=15"]
        else:
            cmd += ["-map", "1:a:0", "-shortest"]
    else:
        vf = (
            f"{pre_square},"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,"
            "setsar=1,fps=30,format=yuv420p"
        )
        cmd += ["-vf", vf]
        if not has_audio:
            cmd += ["-map", "0:v:0", "-map", "1:a:0", "-shortest"]

    cmd += [
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "25",
        "-threads",
        "2",
        "-video_track_timescale",
        "30000",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(dst),
    ]

    code, _, err = await run_subprocess(*cmd)
    if code != 0:
        raise RuntimeError(f"Помилка FFmpeg під час обробки сегмента:\n{err[-600:]}")


async def suggest_fallback_timestamps(
    ffmpeg_path: str, main_video: Path, duration: float, count: int
) -> List[float]:
    target_inserts = max(3, min(count, max(3, int(duration // 22))))
    target_inserts = min(target_inserts, MAX_AUTO_INSERTS)
    step = duration / (target_inserts + 1)
    return [round(step * (i + 1), 2) for i in range(target_inserts)]


async def render_meme_video(
    ffmpeg_path: str,
    ffprobe_path: Optional[str],
    main_video: Path,
    inserts: List[Tuple[float, Path, float]],
    output_path: Path,
) -> Tuple[int, int, int]:
    """Рендерить фінальне відео та повертає (target_w, target_h, total_duration_sec)."""
    duration, orig_w, orig_h, main_has_audio = await probe_video_info(
        ffmpeg_path, ffprobe_path, main_video
    )
    target_w, target_h = clamp_dimensions(orig_w, orig_h, max_side=720)

    valid_inserts = [
        (ts, path, clip_sec)
        for ts, path, clip_sec in sorted(inserts, key=lambda x: x[0])
        if 0.2 <= ts <= duration - 0.3 and path.exists()
    ]
    if not valid_inserts:
        raise RuntimeError("Немає жодної коректної вставки для монтажу.")

    total_dur = duration
    with tempfile.TemporaryDirectory(prefix="meme_render_") as tmp:
        tmp_dir = Path(tmp)
        segments: List[Path] = []
        cursor = 0.0
        seg_idx = 0

        for ts, meme_src, max_clip_sec in valid_inserts:
            part_dur = ts - cursor
            if part_dur >= 0.15:
                seg_path = tmp_dir / f"seg_{seg_idx:03d}.mp4"
                await normalize_segment(
                    ffmpeg_path,
                    main_video,
                    seg_path,
                    target_w,
                    target_h,
                    main_has_audio,
                    start=cursor,
                    duration=part_dur,
                    blur_bg=False,
                )
                segments.append(seg_path)
                seg_idx += 1

            meme_dur, _, _, meme_has_audio = await probe_video_info(
                ffmpeg_path, ffprobe_path, meme_src
            )
            clip_dur = min(meme_dur, max_clip_sec)
            meme_start = 0.3 if meme_dur > clip_dur + 1.0 else 0.0
            meme_seg = tmp_dir / f"seg_{seg_idx:03d}.mp4"
            await normalize_segment(
                ffmpeg_path,
                meme_src,
                meme_seg,
                target_w,
                target_h,
                meme_has_audio,
                start=meme_start,
                duration=clip_dur,
                blur_bg=True,
            )
            segments.append(meme_seg)
            total_dur += clip_dur
            seg_idx += 1
            cursor = ts

        tail_dur = duration - cursor
        if tail_dur >= 0.15:
            tail_path = tmp_dir / f"seg_{seg_idx:03d}.mp4"
            await normalize_segment(
                ffmpeg_path,
                main_video,
                tail_path,
                target_w,
                target_h,
                main_has_audio,
                start=cursor,
                duration=tail_dur,
                blur_bg=False,
            )
            segments.append(tail_path)

        concat_file = tmp_dir / "concat.txt"
        concat_lines = [f"file '{p.resolve().as_posix()}'" for p in segments]
        concat_file.write_text("\n".join(concat_lines), encoding="utf-8")

        code, _, err = await run_subprocess(
            ffmpeg_path,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(output_path),
        )
        if code != 0:
            raise RuntimeError(f"Помилка склеювання FFmpeg:\n{err[-600:]}")

    return target_w, target_h, int(round(total_dur))


async def extract_meme_clips_from_pack_video(
    api_key: Optional[str],
    pack_video: Path,
    duration: float,
    dest_memes_dir: Path,
    ffmpeg_path: str,
    ffprobe_path: Optional[str],
) -> List[Path]:
    _, _, _, has_audio = await probe_video_info(ffmpeg_path, ffprobe_path, pack_video)
    segments_plan: List[Dict[str, Any]] = []
    size_mb = pack_video.stat().st_size / (1024 * 1024)

    if api_key and size_mb <= 80:
        prompt = (
            f"Це відео-добірка мемів тривалістю {duration:.1f} секунд. "
            "Знайди до 8 найяскравіших коротких мем-моментів (по 1.5–2.8 сек кожен).\n"
            'Поверни ТІЛЬКИ JSON: {"clips": [{"start": 3.0, "duration": 2.2, "label": "опис мему"}]}'
        )
        timeout = aiohttp.ClientTimeout(total=180)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            file_name: Optional[str] = None
            try:
                file_name, file_uri = await _upload_and_wait_gemini_file(
                    http, api_key, pack_video
                )
                text = await _call_gemini_json(
                    http,
                    api_key,
                    [
                        {"fileData": {"mimeType": "video/mp4", "fileUri": file_uri}},
                        {"text": prompt},
                    ],
                    temperature=0.6,
                )
                segments_plan = parse_meme_segments_from_gemini(text, max_duration=duration)
            except Exception as exc:
                logger.warning("Gemini clip extraction fallback: %s", exc)
            finally:
                await _delete_gemini_file(http, api_key, file_name)

    if not segments_plan:
        count = min(8, max(2, int(duration // 6)))
        step = max(2.0, (duration - 3.0) / max(1, count))
        for i in range(count):
            st = min(max(0.0, i * step), max(0.0, duration - 2.5))
            segments_plan.append(
                {
                    "start": round(st, 2),
                    "duration": DEFAULT_MEME_CLIP_SECONDS,
                    "label": f"мем {i + 1}",
                }
            )

    added_files: List[Path] = []
    durs_learned: List[float] = []
    labels_learned: List[str] = []

    for seg in segments_plan:
        existing_count = len(list(dest_memes_dir.glob("*.mp4"))) + 1
        out_meme = dest_memes_dir / f"meme_{existing_count:03d}.mp4"
        await normalize_segment(
            ffmpeg_path,
            pack_video,
            out_meme,
            width=720,
            height=1280,
            has_audio=has_audio,
            start=seg["start"],
            duration=seg["duration"],
            blur_bg=True,
        )
        if out_meme.exists() and out_meme.stat().st_size > 0:
            added_files.append(out_meme)
            durs_learned.append(float(seg["duration"]))
            if seg.get("label"):
                labels_learned.append(f"{seg['label']} мем")

    if added_files:
        integrate_video_learning(
            durs_learned,
            gaps=[10.0],
            discovered_queries=labels_learned,
            notes=["меми з добірки за посиланням"],
        )

    return added_files


# ==============================================================================
# 8. КЛАВІАТУРА ТА ОБРОБНИКИ TELEGRAM (З РЕЖИМОМ ПРАВОК І ПЕРЕРОБКИ)
# ==============================================================================

router = Router()


def build_menu(session: UserSession) -> InlineKeyboardMarkup:
    main_status = "✅" if (session.main_video and session.main_video.exists()) else "⬜"
    memes_count = len([m for m in session.memes if m.exists()])
    style = load_learned_style()
    learned_cnt = int(style.get("learned_videos", 0))

    buttons = [
        [
            InlineKeyboardButton(
                text=f"{main_status} Завантажити основне відео",
                callback_data="act_main",
            )
        ],
        [
            InlineKeyboardButton(
                text="🔥 Авто AI-монтаж (сам підбере)",
                callback_data="act_ai_auto",
            )
        ],
        [
            InlineKeyboardButton(
                text="🎛 Спільний монтаж (поради + вибір мемів)",
                callback_data="act_interactive",
            )
        ],
    ]

    if session.main_video and session.main_video.exists():
        buttons.append(
            [
                InlineKeyboardButton(
                    text="✏️ Написати правки і переробити відео",
                    callback_data="act_feedback",
                )
            ]
        )

    buttons.extend(
        [
            [
                InlineKeyboardButton(
                    text=f"🧠 Навчити на відео / посиланні ({learned_cnt})",
                    callback_data="act_learn_video",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🎭 Додати свій мем ({memes_count})",
                    callback_data="act_meme",
                ),
                InlineKeyboardButton(
                    text=f"👀 Мої меми ({memes_count})",
                    callback_data="act_view_memes:0",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⏱ Монтаж по таймкодах",
                    callback_data="act_manual",
                ),
                InlineKeyboardButton(
                    text="🗑 Очистити меми",
                    callback_data="act_clear_memes",
                ),
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def status_text(session: UserSession) -> str:
    main_ok = (
        "✅ завантажено"
        if (session.main_video and session.main_video.exists())
        else "❌ ще немає"
    )
    memes_count = len([m for m in session.memes if m.exists()])
    ai_ok = "✅ підключено" if get_clean_gemini_key() else "⚠️ додай GEMINI_API_KEY"
    yt_ok = (
        "✅ cookies активні"
        if (os.getenv("YT_COOKIES_B64") or os.getenv("YT_COOKIES"))
        else "⬜ без cookies"
    )
    max_dl = get_max_download_mb()
    api_mode = (
        f"✅ Telethon MTProto (до {max_dl} МБ)"
        if is_mtproto_enabled()
        else f"⬜ Стандартний (до {max_dl} МБ)"
    )
    return (
        "🎬 <b>Video Meme Bot v12 (Авто + Спільний монтаж + Вибір мемів)</b>\n\n"
        f"• Режим файлів: <b>{api_mode}</b>\n"
        f"• Основне відео: <b>{main_ok}</b>\n"
        f"• Gemini AI: <b>{ai_ok}</b>\n"
        f"• YouTube джерело: <b>{yt_ok}</b>\n"
        f"• Своїх мемів у бібліотеці: <b>{memes_count}</b>\n\n"
        "💡 <b>Фішка:</b> після монтажу просто напиши мені текстом будь-які правки "
        "(наприклад: <i>«прибери 2-й мем, на 0:20 встав кота в шоці, зроби 6 мемів про їжу»</i>) — "
        "я врахую їх і перероблю відео!"
    )


@router.message(Command("start", "help"))
async def cmd_start(message: Message) -> None:
    session = get_session(message.from_user.id)
    session.mode = "idle"
    await message.answer(
        status_text(session),
        parse_mode=ParseMode.HTML,
        reply_markup=build_menu(session),
    )


@router.callback_query(F.data == "act_main")
async def cb_wait_main(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    session.mode = "wait_main"
    await callback.message.answer(
        f"📹 Надішли зараз <b>основне відео</b> (до {get_max_download_mb()} МБ).",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data == "act_feedback")
async def cb_wait_feedback(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    if not session.main_video or not session.main_video.exists():
        await callback.answer("Спочатку завантаж основне відео!", show_alert=True)
        return
    session.mode = "wait_feedback"
    await callback.message.answer(
        "✏️ <b>Напиши, що змінити або переробити у відео:</b>\n"
        "• <i>«Зроби 6 смішних мемів про їжу і апетит»</i>\n"
        "• <i>«Прибери 1-й мем, а на 0:45 встав кота в шоці»</i>\n"
        "• <i>«Зроби вставки коротшими по 1.8 сек і додай мем на 1:10»</i>",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data == "act_learn_video")
async def cb_wait_learn_video(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    session.mode = "wait_learn_video"
    await callback.message.answer(
        f"🧠 Надішли <b>посилання на відео-добірку мемів</b> або сам <b>відеофайл</b> (до {get_max_download_mb()} МБ).",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data == "act_meme")
async def cb_wait_meme(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    session.mode = "wait_meme"
    await callback.message.answer(
        f"🎭 Надішли <b>свій мем-кліп</b> (відео до {get_max_download_mb()} МБ). Можна кілька по черзі.",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("act_view_memes:"))
async def cb_view_memes(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    session = get_session(user_id)
    memes_dir = user_memes_dir(user_id)
    session.memes = sorted(memes_dir.glob("*.mp4"))

    if not session.memes:
        await callback.answer("У твоїй бібліотеці поки немає нарізаних чи доданих мемів.", show_alert=True)
        return

    try:
        offset = int((callback.data or "act_view_memes:0").split(":")[1])
    except (IndexError, ValueError):
        offset = 0

    page_size = 5
    total = len(session.memes)
    chunk = session.memes[offset : offset + page_size]
    if not chunk:
        await callback.answer("Більше мемів немає.", show_alert=True)
        return

    await callback.answer(f"Надсилаю меми {offset + 1}–{offset + len(chunk)} із {total}...")

    for idx, meme_path in enumerate(chunk, start=offset + 1):
        try:
            dur, w, h, _ = await probe_video_info(FFMPEG_PATH, FFPROBE_PATH, meme_path)
            del_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"🗑 Видалити мем #{idx}",
                            callback_data=f"del_meme:{meme_path.name}",
                        )
                    ]
                ]
            )
            await callback.message.answer_video(
                video=FSInputFile(meme_path),
                caption=f"🎭 <b>Мем #{idx} із {total}</b> ({dur:.1f}с) — <code>{meme_path.name}</code>",
                parse_mode=ParseMode.HTML,
                width=w,
                height=h,
                duration=int(round(dur)),
                supports_streaming=True,
                reply_markup=del_kb,
            )
        except Exception as exc:
            logger.warning("Не вдалося надіслати мем %s: %s", meme_path.name, exc)

    nav_buttons = []
    if offset + page_size < total:
        nav_buttons.append(
            InlineKeyboardButton(
                text=f"➡️ Наступні ({offset + page_size + 1}–{min(total, offset + page_size * 2)})",
                callback_data=f"act_view_memes:{offset + page_size}",
            )
        )
    if nav_buttons:
        await callback.message.answer(
            f"Показано {offset + len(chunk)} із {total} мемів:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[nav_buttons]),
        )


@router.callback_query(F.data.startswith("del_meme:"))
async def cb_delete_single_meme(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    session = get_session(user_id)
    filename = (callback.data or "").split(":", 1)[1]
    target = user_memes_dir(user_id) / Path(filename).name

    if target.exists():
        target.unlink(missing_ok=True)
    session.memes = sorted(user_memes_dir(user_id).glob("*.mp4"))

    await callback.answer("🗑 Мем видалено!")
    try:
        await callback.message.edit_caption(
            caption=f"🗑 Видалено (залишилось мемів у бібліотеці: <b>{len(session.memes)}</b>)",
            parse_mode=ParseMode.HTML,
            reply_markup=None,
        )
    except Exception:
        pass


@router.callback_query(F.data == "act_clear_memes")
async def cb_clear_memes(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    for m in list(session.memes):
        if m.exists():
            m.unlink(missing_ok=True)
    session.memes.clear()
    await callback.message.answer(
        "🗑 Усі мем-кліпи з бібліотеки видалено. Тепер бот братиме свіжі меми з YouTube.",
        reply_markup=build_menu(session),
    )
    await callback.answer()


@router.callback_query(F.data == "act_manual")
async def cb_manual(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    if not session.main_video or not session.main_video.exists():
        await callback.answer("Спочатку завантаж основне відео!", show_alert=True)
        return
    valid_memes = [m for m in session.memes if m.exists()]
    if not valid_memes:
        await callback.answer(
            "Для ручного режиму додай хоча б 1 мем або скинь посилання на добірку!",
            show_alert=True,
        )
        return

    session.mode = "wait_timestamps"
    await callback.message.answer(
        "⏱ Напиши таймкоди, куди вставити меми з бібліотеки (через кому або пробіл).\n"
        "Приклад: <code>0:05, 0:18</code> або <code>5, 18</code>",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


async def send_interactive_step(message: Message, session: UserSession) -> None:
    """Показує користувачу поточну подію відео та 3 рекомендовані меми на вибір."""
    events = session.interactive_events
    idx = session.interactive_idx

    if idx >= len(events):
        if not session.interactive_choices:
            await message.answer(
                "⚠️ Ти пропустив усі події. Натисни «🎛 Спільний монтаж» ще раз або «🔥 Авто AI-монтаж».",
                reply_markup=build_menu(session),
            )
            return
        summary_lines = "\n".join(
            f"{i + 1}. <b>{format_mmss(c['timestamp'])}</b> ({c['duration']:.1f}с) — <i>{c['query']}</i>"
            for i, c in enumerate(session.interactive_choices)
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=f"🎬 Змонтувати відео ({len(session.interactive_choices)} вставок)", callback_data="pick_finish")],
                [InlineKeyboardButton(text="🔄 Почати вибір заново", callback_data="act_interactive")],
            ]
        )
        await message.answer(
            f"✅ <b>План монтажу зібрано!</b>\n\n{summary_lines}\n\nТисни кнопку нижче, щоб змонтувати:",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    ev = events[idx]
    opts = ev["options"]
    local_count = len([m for m in session.memes if m.exists()])

    rows: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=f"1️⃣ {opts[0][:48]}", callback_data=f"pick_opt:{idx}:0")],
        [InlineKeyboardButton(text=f"2️⃣ {opts[1][:48]}", callback_data=f"pick_opt:{idx}:1")],
        [InlineKeyboardButton(text=f"3️⃣ {opts[2][:48]}", callback_data=f"pick_opt:{idx}:2")],
    ]
    action_row = [
        InlineKeyboardButton(text="✏️ Свій мем", callback_data=f"pick_custom:{idx}"),
        InlineKeyboardButton(text="⏭ Пропустити", callback_data=f"pick_skip:{idx}"),
    ]
    rows.append(action_row)
    if local_count > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🎭 Обрати зі своєї бібліотеки ({local_count})",
                    callback_data=f"pick_local_menu:{idx}",
                )
            ]
        )
    if session.interactive_choices:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🎬 Змонтувати вже обрані ({len(session.interactive_choices)})",
                    callback_data="pick_finish",
                )
            ]
        )

    await message.answer(
        f"🎛 <b>Подія {idx + 1} із {len(events)}</b> • ⏱ <b>{format_mmss(ev['timestamp'])}</b> ({ev['duration']:.1f}с)\n"
        f"👁 <b>У кадрі:</b> {ev['event']}\n"
        f"💡 <b>Порада AI:</b> {ev['recommendation']}\n\n"
        "Обери мем-вставку для цього моменту:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data == "act_interactive")
async def cb_interactive_start(callback: CallbackQuery, bot: Bot) -> None:
    user_id = callback.from_user.id
    session = get_session(user_id)
    if session.processing:
        await callback.answer("Зачекай, попередній монтаж ще триває.", show_alert=True)
        return
    has_vid = await ensure_main_video_ready(bot, callback.message, session, user_id)
    if not has_vid:
        await callback.answer("Спочатку завантаж основне відео!", show_alert=True)
        return

    await callback.answer("Аналізую відео і готую варіанти мемів...")
    session.processing = True
    progress = await callback.message.answer(
        "🧠 Дивлюсь твоє відео, шукаю ключові рухи та готую по 3 варіанти мемів на кожну подію..."
    )
    try:
        dur, _, _, _ = await probe_video_info(FFMPEG_PATH, FFPROBE_PATH, session.main_video)
        gemini_key = get_clean_gemini_key()
        mood = ""
        events: List[Dict[str, Any]] = []
        err_note = ""

        if gemini_key:
            try:
                mood, events = await analyze_video_interactive_with_gemini(
                    gemini_key, session.main_video, dur
                )
            except Exception as exc:
                err_note = f"⚠️ Gemini: {str(exc)[:140]}\n"
                logger.warning("Interactive Gemini fallback: %s", exc)

        if not events:
            ts_list = await suggest_fallback_timestamps(FFMPEG_PATH, session.main_video, dur, count=4)
            for ts in ts_list:
                opts = random.sample(FALLBACK_MEME_POOL, k=3)
                events.append(
                    {
                        "timestamp": ts,
                        "duration": DEFAULT_MEME_CLIP_SECONDS,
                        "event": f"Ключовий момент на {format_mmss(ts)}",
                        "recommendation": "Обери найвлучнішу реакцію під цей кадр",
                        "options": opts,
                    }
                )

        session.interactive_events = events
        session.interactive_idx = 0
        session.interactive_choices = []
        session.last_mood = mood
        session.mode = "idle"
        await progress.edit_text(
            f"{err_note}✅ Знайдено <b>{len(events)}</b> моментів"
            + (f" (настрій: <i>{mood}</i>)" if mood else "")
            + ". Давай разом оберемо меми!",
            parse_mode=ParseMode.HTML,
        )
        await send_interactive_step(callback.message, session)
    except Exception as exc:
        logger.exception("Помилка інтерактивного аналізу")
        await progress.edit_text(f"❌ Помилка аналізу: {exc}")
    finally:
        session.processing = False


@router.callback_query(F.data.startswith("pick_opt:"))
async def cb_pick_option(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await callback.answer()
        return
    ev_idx, opt_idx = int(parts[1]), int(parts[2])
    if ev_idx >= len(session.interactive_events):
        await callback.answer("Цей крок уже неактуальний.")
        return
    ev = session.interactive_events[ev_idx]
    chosen_query = ev["options"][opt_idx]
    session.interactive_choices = [
        c for c in session.interactive_choices if c["timestamp"] != ev["timestamp"]
    ]
    session.interactive_choices.append(
        {
            "timestamp": ev["timestamp"],
            "duration": ev["duration"],
            "query": chosen_query,
            "local_meme": None,
            "reason": ev["event"],
        }
    )
    session.interactive_idx = ev_idx + 1
    await callback.answer(f"✅ Обрано: {chosen_query}")
    try:
        await callback.message.edit_text(
            f"✅ <b>{format_mmss(ev['timestamp'])}</b> — обрано: <i>{chosen_query}</i>",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass
    await send_interactive_step(callback.message, session)


@router.callback_query(F.data.startswith("pick_skip:"))
async def cb_pick_skip(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    ev_idx = int((callback.data or "pick_skip:0").split(":")[1])
    if ev_idx < len(session.interactive_events):
        ev = session.interactive_events[ev_idx]
        session.interactive_idx = ev_idx + 1
        try:
            await callback.message.edit_text(
                f"⏭ <b>{format_mmss(ev['timestamp'])}</b> — пропущено.",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
    await callback.answer("Пропущено")
    await send_interactive_step(callback.message, session)


@router.callback_query(F.data.startswith("pick_custom:"))
async def cb_pick_custom(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    ev_idx = int((callback.data or "pick_custom:0").split(":")[1])
    if ev_idx >= len(session.interactive_events):
        await callback.answer("Крок неактуальний.")
        return
    ev = session.interactive_events[ev_idx]
    session.interactive_idx = ev_idx
    session.mode = "wait_custom_meme_query"
    await callback.answer()
    await callback.message.answer(
        f"✏️ Напиши назву мему або кадру з фільму для моменту <b>{format_mmss(ev['timestamp'])}</b> "
        "(наприклад: <i>«Ди Каприо смеется мем»</i> або <i>«Шрек смотрит мем»</i>):",
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("pick_local_menu:"))
async def cb_pick_local_menu(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    session = get_session(user_id)
    ev_idx = int((callback.data or "pick_local_menu:0").split(":")[1])
    memes = sorted(user_memes_dir(user_id).glob("*.mp4"))
    if not memes:
        await callback.answer("Бібліотека порожня.", show_alert=True)
        return
    rows = [
        [
            InlineKeyboardButton(
                text=f"🎭 Мем #{i + 1} ({m.name})",
                callback_data=f"pick_local:{ev_idx}:{m.name}",
            )
        ]
        for i, m in enumerate(memes[:8])
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"pick_back:{ev_idx}")])
    await callback.answer()
    await callback.message.edit_reply_markup(
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


@router.callback_query(F.data.startswith("pick_back:"))
async def cb_pick_back(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    ev_idx = int((callback.data or "pick_back:0").split(":")[1])
    session.interactive_idx = ev_idx
    await callback.answer()
    await send_interactive_step(callback.message, session)


@router.callback_query(F.data.startswith("pick_local:"))
async def cb_pick_local(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    session = get_session(user_id)
    parts = (callback.data or "").split(":", 2)
    if len(parts) != 3:
        await callback.answer()
        return
    ev_idx, filename = int(parts[1]), parts[2]
    target = user_memes_dir(user_id) / Path(filename).name
    if ev_idx >= len(session.interactive_events) or not target.exists():
        await callback.answer("Мем не знайдено.", show_alert=True)
        return
    ev = session.interactive_events[ev_idx]
    session.interactive_choices = [
        c for c in session.interactive_choices if c["timestamp"] != ev["timestamp"]
    ]
    session.interactive_choices.append(
        {
            "timestamp": ev["timestamp"],
            "duration": ev["duration"],
            "query": f"Свій мем ({target.name})",
            "local_meme": str(target),
            "reason": ev["event"],
        }
    )
    session.interactive_idx = ev_idx + 1
    await callback.answer(f"✅ Обрано: {target.name}")
    try:
        await callback.message.edit_text(
            f"✅ <b>{format_mmss(ev['timestamp'])}</b> — обрано зі своєї бібліотеки: <code>{target.name}</code>",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass
    await send_interactive_step(callback.message, session)


@router.callback_query(F.data == "pick_finish")
async def cb_pick_finish(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    session = get_session(user_id)
    if session.processing:
        await callback.answer("Монтаж уже триває!", show_alert=True)
        return
    if not session.interactive_choices:
        await callback.answer("Немає жодного обраного мему!", show_alert=True)
        return
    await callback.answer("Запускаю монтаж за твоїм вибором...")
    await run_interactive_render(callback.message, session, user_id)


async def run_interactive_render(
    message: Message, session: UserSession, user_id: int
) -> None:
    session.processing = True
    choices = sorted(session.interactive_choices, key=lambda x: x["timestamp"])
    progress = await message.answer(
        f"🔎 1/2: Завантажую обрані тобою меми зі звуком ({len(choices)} шт.)..."
    )
    out_file = DATA_DIR / f"coedit_result_{message.chat.id}_{os.getpid()}.mp4"

    try:
        _, orig_w, orig_h, _ = await probe_video_info(
            FFMPEG_PATH, FFPROBE_PATH, session.main_video
        )
        with tempfile.TemporaryDirectory(prefix="coedit_dl_") as dl_tmp:
            dl_dir = Path(dl_tmp)
            cookies_file = prepare_yt_cookies_file(dl_dir)
            inserts: List[Tuple[float, Path, float]] = []
            used_queries: List[str] = []
            final_plan: List[Dict[str, Any]] = []
            yt_last_err = ""

            for idx, item in enumerate(choices):
                local_p = Path(item["local_meme"]) if item.get("local_meme") else None
                if local_p and local_p.exists():
                    meme_file, source_name, err_txt = local_p, "Своя бібліотека", ""
                else:
                    meme_file, source_name, err_txt = await fetch_meme_youtube_first(
                        item["query"],
                        dl_dir,
                        idx,
                        FFMPEG_PATH,
                        FFPROBE_PATH,
                        cookies_file,
                        [],
                    )
                if err_txt and source_name != "YouTube":
                    yt_last_err = err_txt
                if meme_file and meme_file.exists():
                    inserts.append((item["timestamp"], meme_file, item["duration"]))
                    used_queries.append(
                        f"{len(inserts)}. {format_mmss(item['timestamp'])} — {item['query']} [{source_name}]"
                    )
                    final_plan.append({**item, "source": source_name})
                    if source_name != "Своя бібліотека":
                        record_successful_meme(item["query"], source_name, float(item["duration"]))

            session.last_plan = final_plan or choices
            save_user_session(user_id, session)

            if not inserts:
                diag = f"\nПричина YouTube: <code>{yt_last_err[:200]}</code>" if yt_last_err else ""
                await progress.edit_text(
                    f"⚠️ Не вдалося завантажити жодного обраного мему зі звуком.{diag}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_menu(session),
                )
                return

            await progress.edit_text(
                f"🎬 2/2: Монтую {len(inserts)} обраних вставок ({orig_w}x{orig_h}, без розтягування + розмитий фон)..."
            )
            out_w, out_h, out_dur = await render_meme_video(
                FFMPEG_PATH,
                FFPROBE_PATH,
                session.main_video,
                inserts,
                out_file,
            )

        max_up_mb = get_max_upload_mb()
        size_mb = out_file.stat().st_size / (1024 * 1024)
        if size_mb > max_up_mb:
            await progress.edit_text(
                f"⚠️ Готове відео вийшло {size_mb:.1f} МБ (ліміт відправки — {max_up_mb} МБ)."
            )
            return

        await progress.edit_text("📤 Надсилаю готове відео...")
        caption_text = (
            "🎛 Спільний монтаж готовий!\nОбрані вставки:\n"
            + "\n".join(used_queries)
            + "\n\n✏️ Хочеш щось змінити? Просто напиши правки текстом!"
        )
        await send_video_smart(
            message,
            out_file,
            caption=caption_text,
            reply_markup=build_menu(session),
            width=out_w,
            height=out_h,
            duration=out_dur,
        )
        await progress.delete()
    except Exception as exc:
        logger.exception("Помилка спільного монтажу")
        await progress.edit_text(
            f"❌ Помилка під час монтажу:\n<code>{str(exc)[:3500]}</code>",
            parse_mode=ParseMode.HTML,
        )
    finally:
        session.processing = False
        out_file.unlink(missing_ok=True)


@router.callback_query(F.data == "act_ai_auto")
async def cb_ai_auto(callback: CallbackQuery, bot: Bot) -> None:
    user_id = callback.from_user.id
    session = get_session(user_id)
    if session.processing:
        await callback.answer("Зачекай, попередній монтаж ще триває.", show_alert=True)
        return
    has_vid = await ensure_main_video_ready(bot, callback.message, session, user_id)
    if not has_vid:
        await callback.answer("Спочатку завантаж основне відео!", show_alert=True)
        return

    await callback.answer("Запускаю AI-монтаж з YouTube...")
    await run_ai_auto_flow(callback.message, session, feedback_text=None, user_id=callback.from_user.id)


async def run_learn_from_message_video(
    message: Message, session: UserSession, bot: Bot, media: Any
) -> None:
    gemini_key = get_clean_gemini_key()
    wait_msg = await message.answer("🧠 Завантажую приклад відео та нарізаю меми...")
    with tempfile.TemporaryDirectory(prefix="learn_vid_") as tmp:
        ref_path = Path(tmp) / "ref.mp4"
        try:
            await fetch_telegram_file(
                bot, message, media.file_id, media.file_size or 0, ref_path
            )
            dur, _, _, _ = await probe_video_info(FFMPEG_PATH, FFPROBE_PATH, ref_path)
            added = await extract_meme_clips_from_pack_video(
                gemini_key,
                ref_path,
                dur,
                user_memes_dir(message.from_user.id),
                FFMPEG_PATH,
                FFPROBE_PATH,
            )
            session.memes.extend(added)
            updated = (
                await learn_from_reference_video(gemini_key, ref_path, dur)
                if gemini_key
                else load_learned_style()
            )
            session.mode = "idle"
            await wait_msg.edit_text(
                f"✅ Підтягнуто мемів у бібліотеку: <b>+{len(added)}</b> (всього: <b>{len(session.memes)}</b>)\n"
                f"• Вивчено відео/добірок: <b>{updated['learned_videos']}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=build_menu(session),
            )
        except Exception as exc:
            logger.exception("Помилка обробки відео")
            await wait_msg.edit_text(f"❌ Не вдалося обробити відео: {exc}")


async def run_ingest_from_url(
    message: Message, session: UserSession, url: str
) -> None:
    if session.processing:
        await message.answer("⏳ Зачекай, поточний процес ще триває.")
        return

    session.processing = True
    wait_msg = await message.answer(
        "📥 Завантажую відео за посиланням та нарізаю меми..."
    )
    gemini_key = get_clean_gemini_key()

    try:
        with tempfile.TemporaryDirectory(prefix="url_pack_") as tmp:
            tmp_dir = Path(tmp)
            cookies_file = prepare_yt_cookies_file(tmp_dir)
            downloaded = await download_reference_video_by_url(
                url, tmp_dir, FFMPEG_PATH, cookies_file=cookies_file
            )
            if not downloaded or not downloaded.exists():
                await wait_msg.edit_text(
                    "⚠️ Не вдалося завантажити відео за посиланням (перевір <code>YT_COOKIES_B64</code> у Railway).",
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_menu(session),
                )
                return

            dur, _, _, _ = await probe_video_info(FFMPEG_PATH, FFPROBE_PATH, downloaded)
            added = await extract_meme_clips_from_pack_video(
                gemini_key,
                downloaded,
                dur,
                user_memes_dir(message.from_user.id),
                FFMPEG_PATH,
                FFPROBE_PATH,
            )
            session.memes.extend(added)
            updated = (
                await learn_from_reference_video(gemini_key, downloaded, dur)
                if gemini_key
                else load_learned_style()
            )

        session.mode = "idle"
        await wait_msg.edit_text(
            f"✅ Готово! Підтягнуто мемів у бібліотеку: <b>+{len(added)}</b> "
            f"(всього: <b>{len(session.memes)}</b>)\n"
            f"• Вивчено добірок/відео: <b>{updated['learned_videos']}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_menu(session),
        )
    except Exception as exc:
        logger.exception("Помилка завантаження за посиланням")
        await wait_msg.edit_text(
            f"❌ Помилка під час обробки посилання:\n<code>{str(exc)[:3500]}</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_menu(session),
        )
    finally:
        session.processing = False


@router.message(F.video | F.document)
async def handle_video(message: Message, bot: Bot) -> None:
    session = get_session(message.from_user.id)
    media = message.video or message.document

    if message.document and not (message.document.mime_type or "").startswith("video/"):
        await message.answer("⚠️ Надішли саме відеофайл (MP4/MOV).")
        return

    max_dl_mb = get_max_download_mb()
    file_size = media.file_size or 0
    if file_size > max_dl_mb * 1024 * 1024:
        extra_hint = (
            ""
            if is_mtproto_enabled()
            else "\nДодай <code>telethon</code> у requirements.txt та <code>TELEGRAM_API_ID</code> / <code>TELEGRAM_API_HASH</code> у Railway."
        )
        await message.answer(
            f"⚠️ Файл завеликий ({file_size / 1024 / 1024:.1f} МБ). "
            f"Поточне обмеження — до <b>{max_dl_mb} МБ</b>.{extra_hint}",
            parse_mode=ParseMode.HTML,
        )
        return

    if session.mode == "wait_learn_video":
        await run_learn_from_message_video(message, session, bot, media)
        return

    target_mode = session.mode
    if target_mode not in ("wait_main", "wait_meme"):
        target_mode = "wait_main"

    wait_msg = await message.answer("⏳ Завантажую відео...")
    try:
        if target_mode == "wait_main":
            dest = user_main_path(message.from_user.id)
            await fetch_telegram_file(bot, message, media.file_id, file_size, dest)
            session.main_video = dest
            session.main_file_id = media.file_id
            session.main_file_size = file_size
            session.last_plan.clear()
            session.last_mood = ""
            session.feedback_history.clear()
            session.mode = "idle"
            save_user_session(message.from_user.id, session)
            dur, w, h, _ = await probe_video_info(FFMPEG_PATH, FFPROBE_PATH, dest)
            await wait_msg.edit_text(
                f"✅ Основне відео збережено ({dur:.1f} сек, {w}x{h}).\n"
                "Тисни <b>«🔥 TikTok AI-монтаж (YouTube зі звуком)»</b> або одразу напиши побажання текстом!",
                parse_mode=ParseMode.HTML,
                reply_markup=build_menu(session),
            )
        else:
            memes_dir = user_memes_dir(message.from_user.id)
            meme_idx = len(list(memes_dir.glob("*.mp4"))) + 1
            dest = memes_dir / f"meme_{meme_idx:03d}.mp4"
            await fetch_telegram_file(bot, message, media.file_id, file_size, dest)
            session.memes.append(dest)
            dur, _, _, _ = await probe_video_info(FFMPEG_PATH, FFPROBE_PATH, dest)
            await wait_msg.edit_text(
                f"✅ Свій мем #{len(session.memes)} додано ({dur:.1f} сек).",
                reply_markup=build_menu(session),
            )
    except Exception as exc:
        logger.exception("Помилка завантаження відео")
        await wait_msg.edit_text(f"❌ Не вдалося завантажити відео: {exc}")


@router.message(F.text)
async def handle_text(message: Message, bot: Bot) -> None:
    session = get_session(message.from_user.id)
    text = (message.text or "").strip()

    if not text:
        return

    found_url = extract_video_url(text)
    if found_url and session.mode not in ("wait_timestamps", "wait_feedback"):
        await run_ingest_from_url(message, session, found_url)
        return

    if session.mode == "wait_custom_meme_query":
        session.mode = "idle"
        ev_idx = session.interactive_idx
        if ev_idx < len(session.interactive_events):
            ev = session.interactive_events[ev_idx]
            session.interactive_choices = [
                c for c in session.interactive_choices if c["timestamp"] != ev["timestamp"]
            ]
            session.interactive_choices.append(
                {
                    "timestamp": ev["timestamp"],
                    "duration": ev["duration"],
                    "query": text,
                    "local_meme": None,
                    "reason": ev["event"],
                }
            )
            session.interactive_idx = ev_idx + 1
            await message.answer(
                f"✅ Для <b>{format_mmss(ev['timestamp'])}</b> записано твій мем: <i>{text}</i>",
                parse_mode=ParseMode.HTML,
            )
            await send_interactive_step(message, session)
        return

    if session.mode == "wait_timestamps":
        if session.processing:
            await message.answer("⏳ Зачекай, поточний монтаж ще триває.")
            return
        if not session.main_video or not session.main_video.exists():
            session.mode = "idle"
            await message.answer(
                "⚠️ Основне відео не знайдено. Завантаж його ще раз.",
                reply_markup=build_menu(session),
            )
            return
        valid_memes = [m for m in session.memes if m.exists()]
        if not valid_memes:
            session.mode = "idle"
            await message.answer("⚠️ Немає жодного мем-кліпу.", reply_markup=build_menu(session))
            return

        dur, _, _, _ = await probe_video_info(FFMPEG_PATH, FFPROBE_PATH, session.main_video)
        ts_list = parse_timestamps(text, max_duration=dur)
        if not ts_list:
            await message.answer(
                f"⚠️ Не розпізнав жодного коректного таймкоду в межах відео (0.2 – {dur - 0.3:.1f} сек).\n"
                "Приклад: <code>0:04, 0:12</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        session.mode = "idle"
        inserts = [
            (ts, valid_memes[i % len(valid_memes)], DEFAULT_MEME_CLIP_SECONDS)
            for i, ts in enumerate(ts_list)
        ]
        await run_manual_render(message, session, inserts)
        return

    has_video = await ensure_main_video_ready(bot, message, session, message.from_user.id)
    if has_video:
        if session.processing:
            await message.answer("⏳ Зачекай, поточний монтаж ще триває.")
            return
        session.mode = "idle"
        await run_ai_auto_flow(message, session, feedback_text=text, user_id=message.from_user.id)
        return

    await message.answer(
        "Спочатку завантаж основне відео (або зроби Reply на потрібне відео зі своїми правками):",
        reply_markup=build_menu(session),
    )


async def run_ai_auto_flow(
    message: Message,
    session: UserSession,
    feedback_text: Optional[str] = None,
    user_id: Optional[int] = None,
) -> None:
    session.processing = True
    step1_text = (
        f"✏️ 1/3: Враховую твої правки:\n<i>«{feedback_text}»</i>..."
        if feedback_text
        else "🧠 1/3: Gemini аналізує відео та підбирає доречні моменти..."
    )
    progress = await message.answer(step1_text, parse_mode=ParseMode.HTML)
    out_file = DATA_DIR / f"ai_result_{message.chat.id}_{os.getpid()}.mp4"

    try:
        dur, orig_w, orig_h, _ = await probe_video_info(
            FFMPEG_PATH, FFPROBE_PATH, session.main_video
        )
        gemini_key = get_clean_gemini_key()
        style = load_learned_style()
        learned_dur = float(style.get("avg_clip_duration") or DEFAULT_MEME_CLIP_SECONDS)
        mood = session.last_mood
        plan: List[Dict[str, Any]] = []
        gemini_err_note = ""

        if gemini_key:
            try:
                if feedback_text and session.last_plan:
                    mood, plan = await revise_plan_with_gemini(
                        gemini_key,
                        session.main_video,
                        dur,
                        session.last_plan,
                        session.last_mood,
                        feedback_text,
                    )
                else:
                    mood, plan = await analyze_video_with_gemini(
                        gemini_key,
                        session.main_video,
                        dur,
                        avoid_queries=session.recent_queries,
                        user_instructions=feedback_text,
                    )
                if feedback_text:
                    session.feedback_history.append(feedback_text)
            except Exception as exc:
                gemini_err_note = f"⚠️ Gemini помилка: {str(exc)[:220]}\n"
                logger.warning("Gemini fallback: %s", exc)
        else:
            gemini_err_note = "⚠️ GEMINI_API_KEY не заданий (працює резервний підбір).\n"

        if not plan:
            fallback_ts = await suggest_fallback_timestamps(
                FFMPEG_PATH, session.main_video, dur, count=5
            )
            fresh_pool = [
                q for q in FALLBACK_MEME_POOL
                if q.lower() not in {x.lower() for x in session.recent_queries[-10:]}
            ] or list(FALLBACK_MEME_POOL)
            chosen_queries = random.sample(
                fresh_pool, k=min(len(fallback_ts), len(fresh_pool))
            )
            plan = [
                {
                    "timestamp": ts,
                    "query": chosen_queries[i % len(chosen_queries)],
                    "duration": learned_dur,
                    "reason": "авто-підбір",
                }
                for i, ts in enumerate(fallback_ts)
            ]

        mood_header = f"🎭 Настрій: <b>{mood}</b>\n" if mood else ""
        plan_lines = "\n".join(
            f"{i + 1}. <b>{format_mmss(p['timestamp'])}</b> ({p['duration']:.1f}с) — <i>{p['query']}</i>"
            for i, p in enumerate(plan)
        )
        await progress.edit_text(
            f"{gemini_err_note}{mood_header}🔎 2/3: Шукаю меми зі звуком на YouTube:\n{plan_lines}",
            parse_mode=ParseMode.HTML,
        )

        with tempfile.TemporaryDirectory(prefix="memes_dl_") as dl_tmp:
            dl_dir = Path(dl_tmp)
            cookies_file = prepare_yt_cookies_file(dl_dir)
            inserts: List[Tuple[float, Path, float]] = []
            used_queries: List[str] = []
            final_plan: List[Dict[str, Any]] = []
            yt_last_err = ""
            local_memes = [m for m in session.memes if m.exists()]

            for idx, item in enumerate(plan):
                meme_file, source_name, err_txt = await fetch_meme_youtube_first(
                    item["query"],
                    dl_dir,
                    idx,
                    FFMPEG_PATH,
                    FFPROBE_PATH,
                    cookies_file,
                    local_memes,
                )
                if err_txt and source_name != "YouTube":
                    yt_last_err = err_txt
                if meme_file and meme_file.exists():
                    inserts.append((item["timestamp"], meme_file, item["duration"]))
                    used_queries.append(
                        f"{len(inserts)}. {format_mmss(item['timestamp'])} — {item['query']} [{source_name}]"
                    )
                    final_plan.append({**item, "source": source_name})
                    session.recent_queries.append(item["query"])
                    record_successful_meme(
                        item["query"], source_name, float(item["duration"])
                    )

            session.recent_queries = session.recent_queries[-30:]
            session.last_plan = final_plan or plan
            session.last_mood = mood
            if user_id is not None:
                save_user_session(user_id, session)

            if not inserts:
                diag = f"\nПричина YouTube: <code>{yt_last_err[:200]}</code>" if yt_last_err else ""
                await progress.edit_text(
                    "⚠️ Не вдалося завантажити жодного мему зі звуком."
                    f"{diag}\nПеревір <code>YT_COOKIES_B64</code> у Railway або додай свої меми.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_menu(session),
                )
                return

            await progress.edit_text(
                f"🎬 3/3: Монтую {len(inserts)} вставок ({orig_w}x{orig_h}, без розтягування + розмитий фон)..."
            )
            out_w, out_h, out_dur = await render_meme_video(
                FFMPEG_PATH,
                FFPROBE_PATH,
                session.main_video,
                inserts,
                out_file,
            )

        max_up_mb = get_max_upload_mb()
        size_mb = out_file.stat().st_size / (1024 * 1024)
        if size_mb > max_up_mb:
            await progress.edit_text(
                f"⚠️ Готове відео вийшло {size_mb:.1f} МБ (ліміт відправки — {max_up_mb} МБ)."
            )
            return

        await progress.edit_text("📤 Надсилаю готове відео...")
        header = "✅ Перероблено за правками!" if feedback_text else "🔥 AI-монтаж готовий!"
        yt_warn = (
            f"\n⚠️ YouTube частково обмежив запит ({yt_last_err[:80]})"
            if yt_last_err and all("[YouTube]" not in q for q in used_queries)
            else ""
        )
        caption_text = (
            f"{header}\nВставки:\n"
            + "\n".join(used_queries)
            + yt_warn
            + "\n\n✏️ Напиши будь-які правки у відповідь — і я перероблю відео!"
        )
        await send_video_smart(
            message,
            out_file,
            caption=caption_text,
            reply_markup=build_menu(session),
            width=out_w,
            height=out_h,
            duration=out_dur,
        )
        await progress.delete()
    except Exception as exc:
        logger.exception("Помилка AI-монтажу")
        await progress.edit_text(
            f"❌ Помилка під час AI-монтажу:\n<code>{str(exc)[:3500]}</code>",
            parse_mode=ParseMode.HTML,
        )
    finally:
        session.processing = False
        out_file.unlink(missing_ok=True)


async def run_manual_render(
    message: Message,
    session: UserSession,
    inserts: List[Tuple[float, Path, float]],
) -> None:
    session.processing = True
    ts_pretty = ", ".join(format_mmss(ts) for ts, _, _ in inserts)
    progress = await message.answer(f"🎬 Вставляю твої меми на таймкодах: {ts_pretty}...")
    out_file = DATA_DIR / f"manual_result_{message.chat.id}_{os.getpid()}.mp4"

    try:
        out_w, out_h, out_dur = await render_meme_video(
            FFMPEG_PATH,
            FFPROBE_PATH,
            session.main_video,
            inserts,
            out_file,
        )
        max_up_mb = get_max_upload_mb()
        size_mb = out_file.stat().st_size / (1024 * 1024)
        if size_mb > max_up_mb:
            await progress.edit_text(
                f"⚠️ Готове відео вийшло {size_mb:.1f} МБ (ліміт відправки — {max_up_mb} МБ)."
            )
            return

        await progress.edit_text("📤 Надсилаю готове відео...")
        await send_video_smart(
            message,
            out_file,
            caption=f"✅ Готово! Вставки мемів: {ts_pretty}",
            reply_markup=build_menu(session),
            width=out_w,
            height=out_h,
            duration=out_dur,
        )
        await progress.delete()
    except Exception as exc:
        logger.exception("Помилка ручного монтажу")
        await progress.edit_text(
            f"❌ Помилка під час монтажу:\n<code>{str(exc)[:3500]}</code>",
            parse_mode=ParseMode.HTML,
        )
    finally:
        session.processing = False
        out_file.unlink(missing_ok=True)


# ==============================================================================
# 9. ЗАПУСК БОТА
# ==============================================================================


async def init_telethon(token: str) -> None:
    global TG_CLIENT
    api_id, api_hash = get_telegram_api_credentials()
    if TelegramClient is None:
        logger.warning("Бібліотека telethon не встановлена (ліміт 20 МБ).")
        return
    if not api_id or not api_hash:
        logger.warning("TELEGRAM_API_ID або TELEGRAM_API_HASH не задані (ліміт 20 МБ).")
        return

    try:
        client = TelegramClient(str(TELETHON_SESSION_PATH), api_id, api_hash)
        await client.start(bot_token=token)
        TG_CLIENT = client
        logger.info("Telethon MTProto підключено успішно (ліміт файлів до %s МБ).", MTPROTO_DOWNLOAD_MB)
    except Exception as exc:
        logger.error("Не вдалося запустити Telethon MTProto: %s", exc)
        TG_CLIENT = None


async def main() -> None:
    global FFMPEG_PATH, FFPROBE_PATH, TG_CLIENT
    FFMPEG_PATH, FFPROBE_PATH = find_ffmpeg_binaries()
    logger.info("Використовується FFmpeg: %s (ffprobe: %s)", FFMPEG_PATH, FFPROBE_PATH)

    if get_clean_gemini_key():
        logger.info("GEMINI_API_KEY знайдено — AI-монтаж і режим правок активні.")
    else:
        logger.warning("GEMINI_API_KEY не задано — працюватиме резервний авто-підбір.")

    if os.getenv("YT_COOKIES_B64") or os.getenv("YT_COOKIES"):
        logger.info("YouTube cookies знайдено — YouTube буде основним джерелом мемів зі звуком.")

    token = get_clean_bot_token()
    await init_telethon(token)

    bot = Bot(token=token)
    dp = Dispatcher()
    dp.include_router(router)

    try:
        me = await bot.get_me()
        logger.info("Авторизація успішна! Бот: @%s (id=%s)", me.username, me.id)
    except (TelegramUnauthorizedError, TelegramNotFound) as exc:
        logger.error("КРИТИЧНА ПОМИЛКА ТОКЕНА (%s): Telegram відхилив BOT_TOKEN.", type(exc).__name__)
        await bot.session.close()
        if TG_CLIENT is not None:
            await TG_CLIENT.disconnect()
        raise SystemExit(1) from exc

    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except TelegramBadRequest as exc:
        logger.warning("Не вдалося очистити webhook: %s", exc)

    logger.info("Бот запущено! Старт polling...")
    try:
        while True:
            try:
                await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
                break
            except (TelegramUnauthorizedError, TelegramNotFound) as exc:
                logger.error("Помилка токена під час роботи (%s). Зупинка.", type(exc).__name__)
                break
            except Exception as exc:
                logger.warning("Помилка опитування Telegram (очікування 15 сек): %s", exc)
                await asyncio.sleep(15)
    finally:
        await bot.session.close()
        if TG_CLIENT is not None:
            await TG_CLIENT.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
