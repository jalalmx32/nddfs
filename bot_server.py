"""
بات تلگرام + میزبان فایل، برای فایل‌های تا ۲ گیگابایت
--------------------------------------------------------
این نسخه به یک Local Bot API Server (سرویس جدا) وصل می‌شه تا محدودیت
۲۰ مگابایتی API عمومی تلگرام رو دور بزنه، فایل رو دانلود می‌کنه،
و از طریق یک وب‌سرور داخلی (aiohttp) لینک دانلود عمومی می‌سازه.

متغیرهای محیطی لازم:
    BOT_TOKEN         توکن بات (از BotFather)
    LOCAL_API_HOST     آدرس داخلی سرویس telegram-bot-api (مثلاً telegram-bot-api.railway.internal)
    LOCAL_API_PORT     پیش‌فرض 8081
    PUBLIC_BASE_URL    آدرس عمومی این سرویس (مثلاً https://xxxx.up.railway.app)
                       اگه ست نشه، از RAILWAY_PUBLIC_DOMAIN استفاده می‌شه.
    PORT               پورتی که Railway به‌صورت خودکار می‌ده (برای وب‌سرور)
    FILE_TTL_HOURS     چند ساعت فایل روی دیسک بمونه قبل از پاک شدن (پیش‌فرض 24)
    STORAGE_DIR        مسیر ذخیره‌سازی فایل‌ها. اگه یک Volume توی Railway وصل کردی،
                       این رو به همون مسیر ماونت (مثلاً /data) تنظیم کن تا فایل‌ها
                       بین ری‌دیپلوی‌ها از بین نرن. پیش‌فرض یه پوشه‌ی موقت محلیه.
"""

import asyncio
import logging
import os
import secrets
import time
from pathlib import Path

from aiohttp import web
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
LOCAL_API_HOST = os.environ.get("LOCAL_API_HOST", "")
LOCAL_API_PORT = os.environ.get("LOCAL_API_PORT", "8081")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL") or (
    f"https://{os.environ['RAILWAY_PUBLIC_DOMAIN']}"
    if os.environ.get("RAILWAY_PUBLIC_DOMAIN")
    else ""
)
PORT = int(os.environ.get("PORT", "8080"))
FILE_TTL_HOURS = float(os.environ.get("FILE_TTL_HOURS", "24"))

STORAGE_DIR = Path(os.environ.get("STORAGE_DIR", "storage"))
STORAGE_DIR.mkdir(parents=True, exist_ok=True)

# token -> (file_path, expire_at)
FILES: dict[str, tuple[Path, float]] = {}


def guess_filename(tg_file_obj, message) -> str:
    if message.document and message.document.file_name:
        return message.document.file_name
    if message.video and message.video.file_name:
        return message.video.file_name
    if message.audio and message.audio.file_name:
        return message.audio.file_name
    ext = "bin"
    if message.photo:
        ext = "jpg"
    elif message.voice:
        ext = "ogg"
    elif message.video:
        ext = "mp4"
    elif message.audio:
        ext = "mp3"
    return f"file.{ext}"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "سلام! هر فایلی (تا ۲ گیگابایت) برام بفرست، لینک دانلود مستقیم برات می‌سازم."
    )


async def handle_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message

    tg_file_obj = None
    if message.document:
        tg_file_obj = message.document
    elif message.photo:
        tg_file_obj = message.photo[-1]
    elif message.video:
        tg_file_obj = message.video
    elif message.audio:
        tg_file_obj = message.audio
    elif message.voice:
        tg_file_obj = message.voice

    if not tg_file_obj:
        await message.reply_text("لطفاً یک فایل (سند/عکس/ویدیو/صدا) بفرست.")
        return

    status_msg = await message.reply_text("در حال دریافت فایل...")

    try:
        file = await context.bot.get_file(tg_file_obj.file_id)

        token = secrets.token_urlsafe(8)
        folder = STORAGE_DIR / token
        folder.mkdir(parents=True, exist_ok=True)
        filename = guess_filename(tg_file_obj, message)
        dest_path = folder / filename

        await file.download_to_drive(custom_path=str(dest_path))

        expire_at = time.time() + FILE_TTL_HOURS * 3600
        FILES[token] = (dest_path, expire_at)

        if not PUBLIC_BASE_URL:
            await status_msg.edit_text(
                "فایل دریافت شد ولی PUBLIC_BASE_URL تنظیم نشده، لینک عمومی نمی‌تونم بسازم."
            )
            return

        download_url = f"{PUBLIC_BASE_URL}/download/{token}/{filename}"
        await status_msg.edit_text(
            f"✅ لینک دانلود فایل شما:\n{download_url}\n\n"
            f"⏳ این لینک تا {int(FILE_TTL_HOURS)} ساعت دیگه معتبره."
        )
    except Exception as e:
        logger.exception("خطا در دریافت فایل")
        await status_msg.edit_text(f"مشکلی پیش اومد: {e}")


async def handle_download(request: web.Request) -> web.StreamResponse:
    token = request.match_info["token"]
    entry = FILES.get(token)
    if not entry:
        raise web.HTTPNotFound(text="لینک نامعتبر یا منقضی شده.")
    path, expire_at = entry
    if time.time() > expire_at or not path.exists():
        FILES.pop(token, None)
        raise web.HTTPGone(text="این لینک منقضی شده.")
    return web.FileResponse(path)


async def cleanup_task():
    while True:
        now = time.time()
        expired = [t for t, (_, exp) in FILES.items() if now > exp]
        for t in expired:
            path, _ = FILES.pop(t)
            try:
                if path.exists():
                    path.unlink()
                    path.parent.rmdir()
            except OSError:
                pass
        await asyncio.sleep(600)


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("متغیر محیطی BOT_TOKEN تنظیم نشده.")
    if not LOCAL_API_HOST:
        raise RuntimeError("متغیر محیطی LOCAL_API_HOST تنظیم نشده.")

    base_url = f"http://{LOCAL_API_HOST}:{LOCAL_API_PORT}/bot"
    base_file_url = f"http://{LOCAL_API_HOST}:{LOCAL_API_PORT}/file/bot"

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .base_url(base_url)
        .base_file_url(base_file_url)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(
        MessageHandler(
            filters.Document.ALL
            | filters.PHOTO
            | filters.VIDEO
            | filters.AUDIO
            | filters.VOICE,
            handle_file,
        )
    )

    web_app = web.Application()
    web_app.router.add_get("/download/{token}/{filename}", handle_download)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"وب‌سرور روی پورت {PORT} بالا اومد")

    asyncio.create_task(cleanup_task())

    async with application:
        await application.start()
        await application.updater.start_polling()
        logger.info("بات در حال اجراست...")
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
