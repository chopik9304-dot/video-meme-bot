import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramNotFound, TelegramUnauthorizedError
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ==============================================================================
# 1. НАЛАШТУВАННЯ ТА ЛОГУВАННЯ
# ==============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("video-meme-bot")

# Рекомендується задавати токен у Railway -> Variables -> BOT_TOKEN.
# Залиш DEFAULT_BOT_TOKEN порожнім, якщо використовуєш Variables.
DEFAULT_BOT_TOKEN = ""

DATA_DIR = Path("bot_data")
DATA_DIR.mkdir(parents=True, exist_ok=True)

MAX_STANDARD_DOWNLOAD_MB = 20
MAX_STANDARD_UPLOAD_MB = 50


def get_clean_bot_token(default_token: str = DEFAULT_BOT_TOKEN) -> str:
    """Повертає очищений і перевірений Telegram BOT_TOKEN."""
    raw_token = os.getenv("BOT_TOKEN") or default_token or ""
    cleaned = re.sub(r"[\s\"'\u200b\ufeff]+", "", raw_token)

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


def find_ffmpeg_binaries() -> Tuple[str, Optional[str]]:
    """Знаходить шляхи до ffmpeg та ffprobe (системні або з imageio_ffmpeg)."""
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


FFMPEG_PATH: str = ""
FFPROBE_PATH: Optional[str] = None


# ==============================================================================
# 2. СТАН КОРИСТУВАЧІВ
# ==============================================================================


@dataclass
class UserSession:
    mode: str = "idle"  # idle | wait_main | wait_meme | wait_timestamps
    main_video: Optional[Path] = None
    memes: List[Path] = field(default_factory=list)
    processing: bool = False


SESSIONS: dict[int, UserSession] = {}


def get_session(user_id: int) -> UserSession:
    if user_id not in SESSIONS:
        user_dir = DATA_DIR / str(user_id)
        memes_dir = user_dir / "memes"
        memes_dir.mkdir(parents=True, exist_ok=True)
        existing_memes = sorted(memes_dir.glob("*.mp4"))
        main_path = user_dir / "main.mp4"
        SESSIONS[user_id] = UserSession(
            main_video=main_path if main_path.exists() else None,
            memes=existing_memes,
        )
    return SESSIONS[user_id]


def user_main_path(user_id: int) -> Path:
    d = DATA_DIR / str(user_id)
    d.mkdir(parents=True, exist_ok=True)
    return d / "main.mp4"


def user_memes_dir(user_id: int) -> Path:
    d = DATA_DIR / str(user_id) / "memes"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ==============================================================================
# 3. ПАРСИНГ ТАЙМКОДІВ ТА РОБОТА З FFmpeg
# ==============================================================================


def parse_timestamps(text: str, max_duration: Optional[float] = None) -> List[float]:
    """
    Парсить таймкоди з тексту.
    Приклади: "5, 18", "0:05 0:18", "00:05, 01:12.5", "3.5; 10"
    """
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


async def probe_video_info(
    ffmpeg_path: str, ffprobe_path: Optional[str], video_path: Path
) -> Tuple[float, int, int, bool]:
    """
    Повертає (duration_sec, width, height, has_audio).
    Працює навіть без ffprobe (парсить вивід ffmpeg -i).
    """
    if ffprobe_path:
        code, out, _ = await run_subprocess(
            ffprobe_path,
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,width,height",
            "-of",
            "json",
            str(video_path),
        )
        if code == 0 and out.strip():
            try:
                data = json.loads(out)
                duration = float(data.get("format", {}).get("duration", 0.0))
                width, height, has_audio = 720, 1280, False
                for st in data.get("streams", []):
                    if st.get("codec_type") == "video":
                        width = int(st.get("width") or width)
                        height = int(st.get("height") or height)
                    elif st.get("codec_type") == "audio":
                        has_audio = True
                if duration > 0:
                    return duration, width, height, has_audio
            except Exception:
                pass

    _, _, err = await run_subprocess(ffmpeg_path, "-i", str(video_path))
    dur_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    duration = 10.0
    if dur_match:
        h, m, s = dur_match.groups()
        duration = int(h) * 3600 + int(m) * 60 + float(s)

    res_match = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", err)
    width, height = (int(res_match.group(1)), int(res_match.group(2))) if res_match else (720, 1280)
    has_audio = bool(re.search(r"Stream #\d+:\d+.*Audio:", err))
    return duration, width, height, has_audio


def clamp_dimensions(width: int, height: int, max_side: int = 720) -> Tuple[int, int]:
    """Зменшує роздільну здатність до парних чисел (економія RAM на Railway)."""
    scale = min(1.0, max_side / max(width, height, 1))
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
) -> None:
    """Нормалізує відео-фрагмент під єдині параметри для надійного склеювання."""
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,"
        "fps=30,format=yuv420p"
    )

    cmd = [ffmpeg_path, "-y"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(src)]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]

    if not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]

    cmd += [
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "26",
        "-pix_fmt",
        "yuv420p",
    ]

    if has_audio:
        cmd += ["-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k"]
    else:
        cmd += [
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-shortest",
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "128k",
        ]

    cmd += ["-movflags", "+faststart", str(dst)]

    code, _, err = await run_subprocess(*cmd)
    if code != 0:
        raise RuntimeError(f"Помилка FFmpeg під час обробки сегмента:\n{err[-600:]}")


async def suggest_auto_timestamps(
    ffmpeg_path: str,
    main_video: Path,
    duration: float,
    meme_count: int,
) -> List[float]:
    """
    Автоматично визначає моменти для вставок мемів:
    1) Шукає зміни сцен через FFmpeg.
    2) Якщо не знайдено або коротке відео — рівномірно розподіляє по відео.
    """
    target_inserts = max(1, min(meme_count, max(1, int(duration // 6))))
    target_inserts = min(target_inserts, 5)

    _, _, err = await run_subprocess(
        ffmpeg_path,
        "-i",
        str(main_video),
        "-vf",
        "select='gt(scene,0.35)',showinfo",
        "-f",
        "null",
        "-",
    )
    scene_times = [
        round(float(m), 2)
        for m in re.findall(r"pts_time:(\d+(?:\.\d+)?)", err)
        if 1.0 <= float(m) <= max(1.5, duration - 1.0)
    ]

    chosen: List[float] = []
    min_gap = max(2.0, duration / (target_inserts + 1.5))
    for t in scene_times:
        if not chosen or (t - chosen[-1]) >= min_gap:
            chosen.append(t)
        if len(chosen) >= target_inserts:
            break

    if chosen:
        return chosen

    step = duration / (target_inserts + 1)
    return [round(step * (i + 1), 2) for i in range(target_inserts)]


async def render_meme_video(
    ffmpeg_path: str,
    ffprobe_path: Optional[str],
    main_video: Path,
    memes: List[Path],
    timestamps: List[float],
    output_path: Path,
) -> None:
    """Вставляє меми у вказані таймкоди основного відео та склеює результат."""
    duration, orig_w, orig_h, main_has_audio = await probe_video_info(
        ffmpeg_path, ffprobe_path, main_video
    )
    target_w, target_h = clamp_dimensions(orig_w, orig_h, max_side=720)

    valid_ts = [t for t in sorted(timestamps) if 0.2 <= t <= duration - 0.3]
    if not valid_ts:
        valid_ts = [round(duration / 2, 2)]

    with tempfile.TemporaryDirectory(prefix="meme_render_") as tmp:
        tmp_dir = Path(tmp)
        segments: List[Path] = []
        cursor = 0.0
        seg_idx = 0

        for i, ts in enumerate(valid_ts):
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
                )
                segments.append(seg_path)
                seg_idx += 1

            meme_src = memes[i % len(memes)]
            _, _, _, meme_has_audio = await probe_video_info(
                ffmpeg_path, ffprobe_path, meme_src
            )
            meme_seg = tmp_dir / f"seg_{seg_idx:03d}.mp4"
            await normalize_segment(
                ffmpeg_path,
                meme_src,
                meme_seg,
                target_w,
                target_h,
                meme_has_audio,
            )
            segments.append(meme_seg)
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


# ==============================================================================
# 4. КЛАВІАТУРА ТА ОБРОБНИКИ TELEGRAM
# ==============================================================================

router = Router()


def build_menu(session: UserSession) -> InlineKeyboardMarkup:
    main_status = "✅" if (session.main_video and session.main_video.exists()) else "⬜"
    memes_count = len([m for m in session.memes if m.exists()])

    buttons = [
        [
            InlineKeyboardButton(
                text=f"{main_status} Завантажити основне відео",
                callback_data="act_main",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🎭 Додати мем-кліп (зараз: {memes_count})",
                callback_data="act_meme",
            )
        ],
        [
            InlineKeyboardButton(
                text="⏱ Монтаж по таймкодах",
                callback_data="act_manual",
            ),
            InlineKeyboardButton(
                text="🤖 Авто-монтаж",
                callback_data="act_auto",
            ),
        ],
        [
            InlineKeyboardButton(
                text="🗑 Очистити меми",
                callback_data="act_clear_memes",
            )
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def status_text(session: UserSession) -> str:
    main_ok = "✅ завантажено" if (session.main_video and session.main_video.exists()) else "❌ ще немає"
    memes_count = len([m for m in session.memes if m.exists()])
    return (
        "🎬 <b>Video Meme Bot</b> готовий до роботи!\n\n"
        f"• Основне відео: <b>{main_ok}</b>\n"
        f"• Мем-кліпів у бібліотеці: <b>{memes_count}</b>\n\n"
        "<b>Як зробити монтаж:</b>\n"
        "1. Натисни «Завантажити основне відео» і скинь ролик (до 20 МБ).\n"
        "2. Натисни «Додати мем-кліп» і скинь 1 або кілька мемів.\n"
        "3. Обери «Монтаж по таймкодах» (наприклад, <code>0:05, 0:15</code>) або «Авто-монтаж»."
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
        "📹 Надішли зараз <b>основне відео</b> (до 20 МБ).",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data == "act_meme")
async def cb_wait_meme(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    session.mode = "wait_meme"
    await callback.message.answer(
        "🎭 Надішли <b>мем-кліп</b> (відео до 20 МБ). Можна надіслати кілька по черзі.",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data == "act_clear_memes")
async def cb_clear_memes(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    for m in list(session.memes):
        if m.exists():
            m.unlink(missing_ok=True)
    session.memes.clear()
    await callback.message.answer(
        "🗑 Усі мем-кліпи видалено.",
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
        await callback.answer("Спочатку додай хоча б 1 мем-кліп!", show_alert=True)
        return

    session.mode = "wait_timestamps"
    await callback.message.answer(
        "⏱ Напиши таймкоди, куди вставити меми (через кому або пробіл).\n"
        "Приклад: <code>0:05, 0:18</code> або <code>5, 18</code>",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data == "act_auto")
async def cb_auto(callback: CallbackQuery) -> None:
    session = get_session(callback.from_user.id)
    if session.processing:
        await callback.answer("Зачекай, попередній монтаж ще триває.", show_alert=True)
        return
    if not session.main_video or not session.main_video.exists():
        await callback.answer("Спочатку завантаж основне відео!", show_alert=True)
        return
    valid_memes = [m for m in session.memes if m.exists()]
    if not valid_memes:
        await callback.answer("Спочатку додай хоча б 1 мем-кліп!", show_alert=True)
        return

    await callback.answer("Запускаю авто-монтаж...")
    await run_render_flow(callback.message, session, valid_memes, timestamps=None)


@router.message(F.video | F.document)
async def handle_video(message: Message, bot: Bot) -> None:
    session = get_session(message.from_user.id)
    media = message.video or message.document

    if message.document and not (message.document.mime_type or "").startswith("video/"):
        await message.answer("⚠️ Надішли саме відеофайл (MP4/MOV).")
        return

    file_size = media.file_size or 0
    if file_size > MAX_STANDARD_DOWNLOAD_MB * 1024 * 1024:
        await message.answer(
            f"⚠️ Файл завеликий ({file_size / 1024 / 1024:.1f} МБ). "
            f"Через стандартний Telegram API обмеження — до {MAX_STANDARD_DOWNLOAD_MB} МБ."
        )
        return

    target_mode = session.mode
    if target_mode not in ("wait_main", "wait_meme"):
        target_mode = (
            "wait_main"
            if not (session.main_video and session.main_video.exists())
            else "wait_meme"
        )

    wait_msg = await message.answer("⏳ Завантажую відео...")
    try:
        tg_file = await bot.get_file(media.file_id)
        if target_mode == "wait_main":
            dest = user_main_path(message.from_user.id)
            await bot.download_file(tg_file.file_path, destination=dest)
            session.main_video = dest
            session.mode = "idle"
            dur, w, h, _ = await probe_video_info(FFMPEG_PATH, FFPROBE_PATH, dest)
            await wait_msg.edit_text(
                f"✅ Основне відео збережено ({dur:.1f} сек, {w}x{h}).",
                reply_markup=build_menu(session),
            )
        else:
            memes_dir = user_memes_dir(message.from_user.id)
            meme_idx = len(list(memes_dir.glob("*.mp4"))) + 1
            dest = memes_dir / f"meme_{meme_idx:03d}.mp4"
            await bot.download_file(tg_file.file_path, destination=dest)
            session.memes.append(dest)
            dur, _, _, _ = await probe_video_info(FFMPEG_PATH, FFPROBE_PATH, dest)
            await wait_msg.edit_text(
                f"✅ Мем #{len(session.memes)} додано ({dur:.1f} сек). Можеш скинути ще або тиснути монтаж:",
                reply_markup=build_menu(session),
            )
    except Exception as exc:
        logger.exception("Помилка завантаження відео")
        await wait_msg.edit_text(f"❌ Не вдалося завантажити відео: {exc}")


@router.message(F.text)
async def handle_text(message: Message) -> None:
    session = get_session(message.from_user.id)
    if session.mode != "wait_timestamps":
        await message.answer(
            "Обери дію кнопками нижче або надішли відео:",
            reply_markup=build_menu(session),
        )
        return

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
    ts_list = parse_timestamps(message.text or "", max_duration=dur)
    if not ts_list:
        await message.answer(
            f"⚠️ Не розпізнав жодного коректного таймкоду в межах відео (0.2 – {dur - 0.3:.1f} сек).\n"
            "Спробуй ще раз, наприклад: <code>0:04, 0:12</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    session.mode = "idle"
    await run_render_flow(message, session, valid_memes, timestamps=ts_list)


async def run_render_flow(
    message: Message,
    session: UserSession,
    valid_memes: List[Path],
    timestamps: Optional[List[float]],
) -> None:
    session.processing = True
    progress = await message.answer("⚙️ Аналізую відео та монтую меми... Це займе 15–60 сек.")
    out_file = DATA_DIR / f"result_{message.chat.id}_{os.getpid()}.mp4"

    try:
        dur, _, _, _ = await probe_video_info(FFMPEG_PATH, FFPROBE_PATH, session.main_video)
        final_ts = timestamps
        if final_ts is None:
            final_ts = await suggest_auto_timestamps(
                FFMPEG_PATH, session.main_video, dur, len(valid_memes)
            )

        ts_pretty = ", ".join(f"{t:.1f}с" for t in final_ts)
        await progress.edit_text(f"🎬 Вставляю меми на таймкодах: {ts_pretty}...")

        await render_meme_video(
            FFMPEG_PATH,
            FFPROBE_PATH,
            session.main_video,
            valid_memes,
            final_ts,
            out_file,
        )

        size_mb = out_file.stat().st_size / (1024 * 1024)
        if size_mb > MAX_STANDARD_UPLOAD_MB:
            await progress.edit_text(
                f"⚠️ Готове відео вийшло {size_mb:.1f} МБ (ліміт Telegram — {MAX_STANDARD_UPLOAD_MB} МБ). "
                "Спробуй коротше відео або менше мемів."
            )
            return

        await progress.edit_text("📤 Надсилаю готове відео...")
        await message.answer_video(
            video=FSInputFile(out_file),
            caption=f"✅ Готово! Вставки мемів: {ts_pretty}",
            reply_markup=build_menu(session),
        )
        await progress.delete()
    except Exception as exc:
        logger.exception("Помилка монтажу")
        await progress.edit_text(
            f"❌ Помилка під час монтажу:\n<code>{str(exc)[:3500]}</code>",
            parse_mode=ParseMode.HTML,
        )
    finally:
        session.processing = False
        out_file.unlink(missing_ok=True)


# ==============================================================================
# 5. ЗАПУСК БОТА З ПЕРЕВІРКОЮ ТОКЕНА
# ==============================================================================


async def main() -> None:
    global FFMPEG_PATH, FFPROBE_PATH
    FFMPEG_PATH, FFPROBE_PATH = find_ffmpeg_binaries()
    logger.info("Використовується FFmpeg: %s", FFMPEG_PATH)

    token = get_clean_bot_token()
    bot = Bot(token=token)
    dp = Dispatcher()
    dp.include_router(router)

    try:
        me = await bot.get_me()
        logger.info("Авторизація успішна! Бот: @%s (id=%s)", me.username, me.id)
    except (TelegramUnauthorizedError, TelegramNotFound) as exc:
        logger.error(
            "КРИТИЧНА ПОМИЛКА ТОКЕНА (%s): Telegram відхилив BOT_TOKEN. "
            "Перевір змінну BOT_TOKEN у Railway -> Variables.",
            type(exc).__name__,
        )
        await bot.session.close()
        raise SystemExit(1) from exc

    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except TelegramBadRequest as exc:
        logger.warning("Не вдалося очистити webhook: %s", exc)

    logger.info("Бот запущено! Старт polling...")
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

    await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
