import asyncio
import html
import json
import logging
import os
import random
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path

import imageio_ffmpeg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
LOCAL_API_URL = os.getenv("LOCAL_API_URL", "").strip()

if not BOT_TOKEN or not GEMINI_API_KEY:
    raise RuntimeError("Потрібно задати BOT_TOKEN та GEMINI_API_KEY у змінних середовища або .env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = Path(__file__).parent
MEMES_DIR = BASE_DIR / "memes"
WORK_DIR = BASE_DIR / "work"
MEMES_DIR.mkdir(exist_ok=True)
WORK_DIR.mkdir(exist_ok=True)
INDEX_FILE = MEMES_DIR / "index.json"

gemini_client = genai.Client(api_key=GEMINI_API_KEY)
router = Router()

USER_STATE: dict[int, dict] = {}

STYLE_PROMPTS = {
    "shorts": (
        "Стиль: Динамічний Shorts / TikTok / Reels. "
        "Зроби яскраву вставку-гачок у перші 2–5 секунд, далі вставляй меми кожні 5–9 секунд "
        "на емоційних фразах, паузах або несподіваних моментах."
    ),
    "vlog": (
        "Стиль: Розмовна історія / Влог. "
        "Вставляй меми рідше (раз на 15–25 секунд) суто під жарти, панчлайни, "
        "емоційні реакції або переходи між думками."
    ),
    "beat": (
        "Стиль: Під біт / Екшн. "
        "Прив'язуй вставки до різких змін сцен, піків звуку, падінь, фейлів або сильних ударів ритму."
    ),
}


def get_ffmpeg_bin() -> str:
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


FFMPEG_BIN = get_ffmpeg_bin()


# --- Робота з базою мемів ---

def load_index() -> dict[str, list[str]]:
    if not INDEX_FILE.exists():
        return {}
    return json.loads(INDEX_FILE.read_text(encoding="utf-8"))


def save_index(data: dict[str, list[str]]) -> None:
    INDEX_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_meme_by_tag(tag: str) -> Path | None:
    index = load_index()
    files = index.get(tag.lower().strip(), [])
    existing = [MEMES_DIR / f for f in files if (MEMES_DIR / f).exists()]
    if not existing:
        return None
    return random.choice(existing)


# --- FFmpeg (без потреби в системному ffprobe) ---

async def run_cmd(cmd: list[str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    return proc.returncode, stdout.decode(errors="ignore"), stderr.decode(errors="ignore")


async def probe_video(path: Path) -> dict:
    cmd = [FFMPEG_BIN, "-hide_banner", "-i", str(path)]
    _, _, err = await run_cmd(cmd)

    dur_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    duration = 0.0
    if dur_match:
        h, m, s = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
        duration = h * 3600 + m * 60 + s

    width, height = 1080, 1920
    video_line = re.search(r"Stream #.*Video:.*", err)
    if video_line:
        res_match = re.search(r",\s*(\d{2,5})x(\d{2,5})", video_line.group(0))
        if res_match:
            width = int(res_match.group(1))
            height = int(res_match.group(2))

    rot_match = re.search(r"rotation of\s+(-?\d+(?:\.\d+)?)\s+degrees", err)
    if not rot_match:
        rot_match = re.search(r"rotate\s*:\s*(-?\d+)", err)
    if rot_match:
        angle = abs(int(round(float(rot_match.group(1))))) % 360
        if angle in (90, 270):
            width, height = height, width

    has_audio = bool(re.search(r"Stream #.*Audio:", err))

    width -= width % 2
    height -= height % 2
    return {"width": width, "height": height, "duration": duration, "has_audio": has_audio}


async def normalize_clip(
    src: Path,
    dst: Path,
    width: int,
    height: int,
    has_audio: bool,
    start: float | None = None,
    end: float | None = None,
) -> None:
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps=30"
    )
    cmd = [FFMPEG_BIN, "-y"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(src)]
    if start is not None and end is not None:
        cmd += ["-t", f"{max(0.1, end - start):.3f}"]

    if not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]

    cmd += ["-vf", vf]
    if has_audio:
        cmd += ["-map", "0:v:0", "-map", "0:a:0"]
    else:
        cmd += ["-map", "0:v:0", "-map", "1:a:0", "-shortest"]

    cmd += [
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-video_track_timescale", "30000",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "44100",
        "-ac", "2",
        "-movflags", "+faststart",
        str(dst),
    ]
    code, _, err = await run_cmd(cmd)
    if code != 0:
        raise RuntimeError(f"Помилка FFmpeg під час обробки фрагмента: {err[-400:]}")


async def render_montage(main_video: Path, cuts: list[tuple[float, Path]], output_path: Path) -> None:
    main_info = await probe_video(main_video)
    width = main_info["width"]
    height = main_info["height"]
    duration = main_info["duration"]
    main_has_audio = main_info["has_audio"]

    valid_cuts: list[tuple[float, Path]] = []
    for ts, meme_path in sorted(cuts, key=lambda x: x[0]):
        if 0.4 <= ts <= max(0.5, duration - 0.4):
            if not valid_cuts or (ts - valid_cuts[-1][0]) >= 1.2:
                valid_cuts.append((ts, meme_path))

    if not valid_cuts:
        raise RuntimeError("Не вдалося підібрати жодного коректного таймкоду в межах тривалості відео.")

    with tempfile.TemporaryDirectory(dir=WORK_DIR) as tmp:
        tmp_dir = Path(tmp)
        clips: list[Path] = []
        cursor = 0.0
        idx = 0

        for ts, meme_path in valid_cuts:
            seg_path = tmp_dir / f"clip_{idx:03d}.mp4"
            await normalize_clip(main_video, seg_path, width, height, main_has_audio, start=cursor, end=ts)
            clips.append(seg_path)
            idx += 1

            meme_info = await probe_video(meme_path)
            meme_norm = tmp_dir / f"clip_{idx:03d}.mp4"
            await normalize_clip(meme_path, meme_norm, width, height, meme_info["has_audio"])
            clips.append(meme_norm)
            idx += 1
            cursor = ts

        if cursor < duration - 0.15:
            tail_path = tmp_dir / f"clip_{idx:03d}.mp4"
            await normalize_clip(main_video, tail_path, width, height, main_has_audio, start=cursor, end=duration)
            clips.append(tail_path)

        list_file = tmp_dir / "list.txt"
        list_file.write_text(
            "\n".join(f"file '{c.as_posix()}'" for c in clips),
            encoding="utf-8",
        )

        concat_cmd = [
            FFMPEG_BIN, "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(list_file),
            "-c", "copy",
            "-movflags", "+faststart",
            str(output_path),
        ]
        code, _, err = await run_cmd(concat_cmd)
        if code != 0:
            raise RuntimeError(f"Помилка склеювання відео: {err[-400:]}")


# --- Парсер ручних таймкодів і ШІ-режисер ---

def parse_manual_cuts(text: str) -> tuple[list[tuple[float, Path]], list[str]]:
    cuts: list[tuple[float, Path]] = []
    missing_tags: list[str] = []

    for line in text.strip().splitlines():
        match = re.match(r"^\s*(?:(\d+):)?(\d+(?:\.\d+)?)\s+(.+?)\s*$", line)
        if not match:
            continue
        mins = int(match.group(1)) if match.group(1) else 0
        secs = float(match.group(2))
        tag = match.group(3).strip().lower()
        total_sec = mins * 60 + secs

        meme = get_meme_by_tag(tag)
        if meme:
            cuts.append((total_sec, meme))
        else:
            missing_tags.append(tag)

    return cuts, missing_tags


def _gemini_analyze_sync(video_path: Path, duration: float, tags: list[str], style_key: str) -> list[dict]:
    uploaded = gemini_client.files.upload(file=str(video_path))
    try:
        while str(uploaded.state).endswith("PROCESSING"):
            time.sleep(2)
            uploaded = gemini_client.files.get(name=uploaded.name)

        if str(uploaded.state).endswith("FAILED"):
            raise RuntimeError("Gemini не зміг обробити відеофайл.")

        prompt = (
            f"Ти — професійний режисер монтажу смішних відео. Тривалість відео: {duration:.1f} секунд.\n"
            f"{STYLE_PROMPTS[style_key]}\n"
            f"Доступні теги мемів у базі користувача: {', '.join(tags)}.\n"
            "Проаналізуй відеоряд, голос, паузи та ритм. Підбери найкращі моменти для врізок.\n"
            "Поверни ВИКЛЮЧНО JSON-масив об'єктів формату:\n"
            '[{"time": 4.5, "tag": "шок", "reason": "коротко чому тут"}]\n'
            "Правила:\n"
            "1. Використовуй ЛИШЕ теги зі списку доступних.\n"
            f"2. Значення time у секундах має бути строго між 1.0 та {max(1.5, duration - 1.0):.1f}.\n"
            "3. Між сусідніми вставками має бути щонайменше 3 секунди."
        )

        response = gemini_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[uploaded, prompt],
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        return json.loads(response.text)
    finally:
        try:
            gemini_client.files.delete(name=uploaded.name)
        except Exception:
            pass


async def ai_pick_cuts(video_path: Path, style_key: str) -> tuple[list[tuple[float, Path]], list[str]]:
    index = load_index()
    available_tags = [tag for tag, files in index.items() if any((MEMES_DIR / f).exists() for f in files)]
    if not available_tags:
        raise RuntimeError("База мемів порожня! Спочатку додай меми командою /add тег.")

    info = await probe_video(video_path)
    plan = await asyncio.to_thread(
        _gemini_analyze_sync, video_path, info["duration"], available_tags, style_key
    )

    cuts: list[tuple[float, Path]] = []
    report_lines: list[str] = []
    for item in plan:
        ts = float(item.get("time", 0))
        tag = str(item.get("tag", "")).lower().strip()
        reason = html.escape(str(item.get("reason", "")))
        meme = get_meme_by_tag(tag)
        if meme:
            cuts.append((ts, meme))
            mm, ss = divmod(int(ts), 60)
            report_lines.append(f"• <code>{mm}:{ss:02d}</code> — <b>{html.escape(tag)}</b> ({reason})")

    return cuts, report_lines


# --- Клавіатура ---

def mode_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✍️ Вказати таймкоди вручну", callback_data="mode:manual")],
            [InlineKeyboardButton(text="⚡ Авто: Динамічний Shorts", callback_data="mode:shorts")],
            [InlineKeyboardButton(text="🎬 Авто: Розмовний / Влог", callback_data="mode:vlog")],
            [InlineKeyboardButton(text="🎵 Авто: Під біт / Екшн", callback_data="mode:beat")],
        ]
    )


# --- Команди та обробники ---

@router.message(Command("start"))
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Привіт! Я бот для автоматичного монтажу відео зі вставками мемів.\n\n"
        "<b>1. Додай меми в базу:</b>\n"
        "Надішли коротке смішне відео з підписом <code>/add шок</code> "
        "(можна кілька тегів через кому: <code>/add шок, фейл</code>).\n\n"
        "<b>2. Змонтуй відео:</b>\n"
        "Надішли своє відео:\n"
        "• Без підпису — обери ручний режим або один із 3 ШІ-режимів кнопками.\n"
        "• Або одразу напиши таймкоди в підписі, наприклад:\n"
        "<code>0:04 шок</code>\n<code>0:12 фейл</code>\n\n"
        "<b>Команди:</b>\n"
        "<code>/memes</code> — показати базу мемів\n"
        "<code>/del тег</code> — видалити тег із бази",
        parse_mode="HTML",
    )


@router.message(Command("memes"))
async def cmd_memes(message: Message) -> None:
    index = load_index()
    if not index:
        await message.answer(
            "База мемів поки порожня. Надішли смішне відео з підписом <code>/add шок</code>.",
            parse_mode="HTML",
        )
        return
    lines = ["<b>Збережені теги мемів:</b>"]
    for tag, files in sorted(index.items()):
        count = sum(1 for f in files if (MEMES_DIR / f).exists())
        if count:
            lines.append(f"• <code>{html.escape(tag)}</code> — {count} шт.")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("del"))
async def cmd_del(message: Message) -> None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Вкажи тег, наприклад: <code>/del шок</code>", parse_mode="HTML")
        return
    tag = parts[1].strip().lower()
    index = load_index()
    if tag not in index:
        await message.answer(f"Тегу <code>{html.escape(tag)}</code> немає в базі.", parse_mode="HTML")
        return
    for fname in index.pop(tag):
        p = MEMES_DIR / fname
        if p.exists():
            p.unlink()
    save_index(index)
    await message.answer(f"Тег <code>{html.escape(tag)}</code> видалено.", parse_mode="HTML")


async def download_tg_video(bot: Bot, message: Message, dest: Path) -> None:
    video = message.video or message.document
    try:
        await bot.download(video, destination=dest)
    except TelegramBadRequest as e:
        if "file is too big" in str(e).lower():
            raise RuntimeError(
                "Відео більше 20 МБ. Поки працює стандартний Telegram API, "
                "стисни файл до 20 МБ — коли додамо Local Bot API, ліміт зросте до 2 ГБ."
            ) from e
        raise


@router.message(F.video | (F.document & F.document.mime_type.startswith("video/")))
async def handle_video(message: Message, bot: Bot) -> None:
    caption = (message.caption or "").strip()

    if caption.lower().startswith("/add"):
        tags_raw = caption[4:].strip()
        tags = [t.strip().lower() for t in tags_raw.split(",") if t.strip()]
        if not tags:
            await message.answer("Вкажи хоча б один тег після команди, наприклад: <code>/add шок</code>", parse_mode="HTML")
            return
        fname = f"{uuid.uuid4().hex}.mp4"
        dest = MEMES_DIR / fname
        try:
            await download_tg_video(bot, message, dest)
        except Exception as e:
            await message.answer(f"Помилка завантаження: {e}")
            return

        index = load_index()
        for t in tags:
            index.setdefault(t, []).append(fname)
        save_index(index)
        tags_fmt = ", ".join(f"<code>{html.escape(t)}</code>" for t in tags)
        await message.answer(f"Мем збережено під тегами: {tags_fmt}", parse_mode="HTML")
        return

    user_id = message.from_user.id
    old = USER_STATE.get(user_id)
    if old and old.get("video_path") and Path(old["video_path"]).exists():
        Path(old["video_path"]).unlink(missing_ok=True)

    status = await message.answer("Завантажую відео...")
    video_path = WORK_DIR / f"src_{user_id}_{uuid.uuid4().hex}.mp4"
    try:
        await download_tg_video(bot, message, video_path)
    except Exception as e:
        await status.edit_text(str(e))
        return

    USER_STATE[user_id] = {"video_path": video_path, "waiting_manual": False}

    if caption:
        cuts, missing = parse_manual_cuts(caption)
        if cuts:
            await execute_render(status, message, video_path, cuts, missing)
            return

    await status.edit_text("Відео отримано. Обери режим монтажу:", reply_markup=mode_keyboard())


@router.callback_query(F.data.startswith("mode:"))
async def handle_mode(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    state = USER_STATE.get(user_id)
    if not state or not Path(state["video_path"]).exists():
        await callback.answer("Відео не знайдено, надішли його ще раз.", show_alert=True)
        return

    mode = callback.data.split(":", 1)[1]
    await callback.answer()

    if mode == "manual":
        state["waiting_manual"] = True
        await callback.message.edit_text(
            "Напиши таймкоди та теги мемів (кожен з нового рядка), наприклад:\n"
            "<code>0:04 шок</code>\n<code>0:12 фейл</code>\n\nПодивитися свої теги: <code>/memes</code>",
            parse_mode="HTML",
        )
        return

    status = await callback.message.edit_text("ШІ аналізує відео та підбирає моменти для мемів...")
    try:
        cuts, report = await ai_pick_cuts(state["video_path"], mode)
    except Exception as e:
        await status.edit_text(f"Не вдалося проаналізувати відео: {e}")
        return

    plan_text = "<b>План вставок від ШІ:</b>\n" + "\n".join(report) + "\n\nМонтую відео..."
    await status.edit_text(plan_text, parse_mode="HTML")
    await execute_render(status, callback.message, state["video_path"], cuts, [])


@router.message(F.text & ~F.text.startswith("/"))
async def handle_manual_text(message: Message) -> None:
    user_id = message.from_user.id
    state = USER_STATE.get(user_id)
    if not state or not state.get("waiting_manual"):
        return

    state["waiting_manual"] = False
    cuts, missing = parse_manual_cuts(message.text or "")
    if not cuts:
        state["waiting_manual"] = True
        extra = f"\nНе знайдено теги: {', '.join(html.escape(m) for m in missing)}" if missing else ""
        await message.answer(
            f"Не розпізнав жодного таймкоду.{extra}\nПриклад: <code>0:05 шок</code>",
            parse_mode="HTML",
        )
        return

    status = await message.answer("Монтую відео за твоїми таймкодами...")
    await execute_render(status, message, state["video_path"], cuts, missing)


async def execute_render(
    status_msg: Message,
    reply_target: Message,
    video_path: Path,
    cuts: list[tuple[float, Path]],
    missing: list[str],
) -> None:
    out_path = WORK_DIR / f"out_{uuid.uuid4().hex}.mp4"
    try:
        await render_montage(video_path, cuts, out_path)
        note = f"\n(Пропущено відсутні теги: {', '.join(missing)})" if missing else ""
        await status_msg.edit_text(f"Готово! Надсилаю змонтоване відео...{note}")
        await reply_target.answer_video(FSInputFile(out_path), caption="Готовий монтаж")
        await status_msg.delete()
    except Exception as e:
        await status_msg.edit_text(f"Помилка під час монтажу: {e}")
    finally:
        out_path.unlink(missing_ok=True)


async def main() -> None:
    logging.info("Використовується FFmpeg: %s", FFMPEG_BIN)

    session = None
    if LOCAL_API_URL:
        logging.info("Підключення через Local Bot API: %s", LOCAL_API_URL)
        session = AiohttpSession(api=TelegramAPIServer.from_base(LOCAL_API_URL, is_local=True))

    bot = Bot(token=BOT_TOKEN, session=session)
    dp = Dispatcher()
    dp.include_router(router)
    logging.info("Бот запущено!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
