"""VoiceChanger Pro — standalone build. Install aiogram==3.34.0, FFmpeg/FFprobe; no python-dotenv needed. The supplied bot token is configured in this private copy; keep the file private. Admin ID and channels are preconfigured."""
from __future__ import annotations


# ===== EFFECTS =====

import asyncio
import shutil
import math
from pathlib import Path

# Pitch ratios are deliberately tuned for intelligibility, not voice impersonation.
# (pitch ratio, speed, optional preset-specific filter chain)
EFFECTS = {
    "natural": (1.00, 1.00, "anull"),
    "old":     (0.78, 0.95, "equalizer=f=180:t=q:w=1.0:g=3,treble=g=-3"),
    "young":   (1.11, 1.02, "treble=g=2"),
    "woman":   (1.25, 1.00, "highpass=f=110,equalizer=f=2500:t=q:w=1.1:g=2.5"),
    "child":   (1.47, 1.03, "highpass=f=140,treble=g=3"),
    "comedy":  (1.57, 1.12, "vibrato=f=4:d=0.18"),
    "robot":   (0.96, 1.00, "tremolo=f=36:d=0.72,highpass=f=180,lowpass=f=3800,aecho=0.85:0.7:44:0.30"),
    "deep":    (0.68, 1.00, "bass=g=5,treble=g=-2"),
    "radio":   (1.00, 1.00, "highpass=f=300,lowpass=f=3400,acompressor=threshold=0.075:ratio=5:attack=4:release=100"),
    "echo":    (1.00, 1.00, "aecho=0.8:0.7:100|210:0.4|0.22"),
    "alien":   (1.18, 1.00, "vibrato=f=7:d=0.45,tremolo=f=16:d=0.38"),
    "slow":    (0.92, 0.80, "treble=g=-1.5"),
}

# Reject playlist/network demuxers and unexpected containers.
INPUT_DEMUXERS = "ogg,mp3,wav,flac,aac,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,asf,aiff,amr"

FORMATS = {
    "voice": ("ogg", ["-c:a", "libopus", "-b:a", "96k", "-vbr", "on", "-application", "voip"]),
    "mp3": ("mp3", ["-c:a", "libmp3lame", "-b:a", "192k"]),
}

async def run_process(args: list[str], timeout: float) -> bytes:
    """No shell; kill and reap subprocesses on timeout or shutdown."""
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.communicate()
        raise
    if process.returncode:
        raise RuntimeError(f"Audio engine failed ({process.returncode})")
    return stdout

async def check_engine(ffmpeg: str = "ffmpeg") -> bool:
    if not shutil.which(ffmpeg):
        raise RuntimeError("FFmpeg not installed or not on PATH.")
    if not shutil.which("ffprobe"):
        raise RuntimeError("FFprobe not installed or not on PATH.")
    filters = (await run_process([ffmpeg, "-hide_banner", "-filters"], 15)).decode()
    encoders = (await run_process([ffmpeg, "-hide_banner", "-encoders"], 15)).decode()
    if "libopus" not in encoders or "libmp3lame" not in encoders:
        raise RuntimeError("FFmpeg must include libopus and libmp3lame.")
    return "rubberband" in filters

def filter_chain(style: str, use_rubberband: bool) -> str:
    pitch, speed, extra = EFFECTS[style]
    pieces = ["aformat=sample_rates=48000:channel_layouts=mono", "highpass=f=65"]
    if pitch != 1.0 or speed != 1.0:
        if use_rubberband:
            pieces.append(f"rubberband=pitch={pitch}:tempo={speed}:pitchq=quality:formant=preserved")
        else:
            # Change pitch and compensate for the resulting speed change.
            pieces.extend([
                f"asetrate={round(48000 * pitch)}",
                "aresample=48000",
                f"atempo={speed / pitch:.6f}",
            ])
    if extra != "anull":
        pieces.append(extra)
    # Gentle speech dynamics and peak protection; avoid clipping on hot input.
    pieces += ["acompressor=threshold=0.16:ratio=2.5:attack=8:release=120:makeup=1.25",
               "alimiter=limit=0.92:attack=5:release=50:level=false"]
    return ",".join(pieces)

async def source_duration(source: Path) -> float | None:
    """Inspect duration where available; reject unexpected container formats."""
    result = await run_process([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-format_whitelist", INPUT_DEMUXERS, "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(source)
    ], 15)
    try:
        duration = float(result.strip())
        return duration if math.isfinite(duration) and duration > 0 else None
    except ValueError:
        return None

async def convert(source: Path, destination: Path, style: str, output_format: str,
                  use_rubberband: bool, max_duration: int = 300, timeout: int = 120,
                  ffmpeg: str = "ffmpeg") -> None:
    _, codec = FORMATS[output_format]
    args = [
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-protocol_whitelist", "file,pipe", "-format_whitelist", INPUT_DEMUXERS, "-threads", "2",
        "-t", str(max_duration), "-i", str(source),
        "-map", "0:a:0", "-vn", "-sn", "-dn", "-map_metadata", "-1",
        "-filter_threads", "1", "-af", filter_chain(style, use_rubberband),
        "-ar", "48000", "-ac", "1", *codec, str(destination),
    ]
    await run_process(args, timeout)
    if not destination.is_file() or destination.stat().st_size == 0:
        raise RuntimeError("Audio output was empty.")


# ===== STORAGE =====

import sqlite3
import time
from pathlib import Path

class Storage:
    def __init__(self, path: str | Path):
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                lang TEXT NOT NULL DEFAULT 'ku',
                style TEXT NOT NULL DEFAULT 'natural',
                format TEXT NOT NULL DEFAULT 'voice',
                created INTEGER NOT NULL,
                last_seen INTEGER NOT NULL,
                conversions INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS tickets (
                admin_message_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                created INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS totals (
                key TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO totals VALUES ('conversions', 0);
        """)
        self.db.commit()

    def touch(self, user_id: int) -> sqlite3.Row:
        now = int(time.time())
        with self.db:
            self.db.execute("""
                INSERT INTO users(user_id, created, last_seen) VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET last_seen=excluded.last_seen
            """, (user_id, now, now))
        return self.db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()

    def preference(self, user_id: int, key: str, value: str) -> None:
        if key not in {"lang", "style", "format"}:
            raise ValueError("Invalid settings key")
        self.touch(user_id)
        with self.db:
            self.db.execute(f"UPDATE users SET {key}=? WHERE user_id=?", (value, user_id))

    def converted(self, user_id: int) -> None:
        with self.db:
            self.db.execute("UPDATE users SET conversions=conversions+1 WHERE user_id=?", (user_id,))
            self.db.execute("UPDATE totals SET value=value+1 WHERE key='conversions'")

    def stats(self) -> dict[str, int]:
        row = self.db.execute("""
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(last_seen >= ?), 0) AS active
            FROM users
        """, (int(time.time()) - 86400,)).fetchone()
        conversions = self.db.execute("SELECT value FROM totals WHERE key='conversions'").fetchone()[0]
        return {"total": row["total"], "active": row["active"], "conversions": conversions}

    def add_ticket(self, message_id: int, user_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM tickets WHERE created < ?", (int(time.time()) - 30 * 86400,))
            # If the user deletes their settings while the request is sending, do not recreate them.
            self.db.execute("""
                INSERT OR IGNORE INTO tickets(admin_message_id, user_id, created)
                SELECT ?, user_id, ? FROM users WHERE user_id=?
            """, (message_id, int(time.time()), user_id))

    def ticket_user(self, message_id: int) -> int | None:
        row = self.db.execute("SELECT user_id FROM tickets WHERE admin_message_id=? AND created>=?",
                              (message_id, int(time.time()) - 30 * 86400)).fetchone()
        return row[0] if row else None

    def delete(self, user_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM users WHERE user_id=?", (user_id,))

    def close(self) -> None:
        self.db.close()


# ===== UI =====

from html import escape
from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard

LANGS = ("ku", "ar", "en")
# Same keys in every locale; labels kept short for mobile screens.
L = {
    "ku": {
        "brand": "🎙 <b>VOICE CHANGER | PRO</b>\n<i>ستودیۆی گۆڕینی دەنگ</i>",
        "gate": "🔐 <b>کردنەوەی بۆت</b>\nبۆ بەکارهێنانی بۆت، سەرەتا بەشداری ئەم دوو چەناڵە بکە. پاشان دوگمەی پشکنین دابگرە.",
        "join": "➕ بەشداری",
        "check": "✅ پشکنینی بەشداری",
        "missing": "هێشتا بەشداری هەموو چەناڵەکانت نەکردووە.",
        "unavailable": "پشکنین کاتییەکی بەردەست نییە؛ تکایە دواتر هەوڵ بدە.",
        "menu": "✨ <b>ستودیۆی دەنگەکەت ئامادەیە!</b>\n\n🎚 جۆری دەنگ: <b>{style}</b>\n💎 فۆرمات: <b>{format}</b>\n\nڤۆیس یان فایلێکی دەنگی بنێرە، یان جۆری دەنگەکە بگۆڕە.",
        "effects": "🎚 <b>جۆری دەنگ هەڵبژێرە</b>\n١٢ کاریگەری بۆ گۆڕینی دەنگ. ئەوەی هەڵت بژاردووە نیشانەی ✅ هەیە.",
        "effects_btn": "🎚 جۆرەکانی دەنگ",
        "lang": "🌐 <b>زمانی بۆتەکەت هەڵبژێرە</b>",
        "lang_btn": "🌐 زمان",
        "format_title": "💎 <b>فۆرماتی دەرهێنان</b>\n🎙 ڤۆیس: OGG / Opus 96 kbps\n🎵 فایل: MP3 192 kbps\nکوالێتی سەرەکی بە دەنگە نێردراوەکەوە بەستراوە.",
        "format_btn": "💎 فۆرمات",
        "voice": "🎙 ڤۆیسی HD",
        "mp3": "🎵 فایل MP3",
        "help_btn": "❔ یارمەتی",
        "privacy_btn": "🔒 نهێنی",
        "back": "↩️ مێنیوی سەرەکی",
        "help": "📖 <b>چۆنیەتی بەکارهێنان</b>\n١. جۆری دەنگ هەڵبژێرە.\n٢. ڤۆیس یان فایلێکی دەنگ بنێرە.\n٣. چاوەڕێی ئەنجام بکە.\n\n📏 زۆرترین قەبارە: {mb} MB\n⏱ زۆرترین ماوە: {seconds} چرکە\n\n/support پەیام — بۆ پەیوەندی بە ئەدمین.\n/menu — مێنیو",
        "privacy": "🔒 <b>نهێنی و زانیارییەکان</b>\nڤۆیسەکان بۆ گۆڕین بە کاتی دادەگیرێن و دوای کارکردن دەسڕدرێنەوە. ڤۆیسەکان بۆ ئەدمین نانێردرێن. بۆت ئایدی، ڕێکخستن، کاتی بەکارهێنان و ژمارەی گۆڕینەکان هەڵدەگرێت.\nپەیامی /support بە خواستی خۆت لەگەڵ ئایدیت بۆ ئەدمین دەنێردرێت.\n/delete_my_data — سڕینەوەی زانیارییە هەڵگیراوەکان لە داتابەیسی بۆت. ئەمە چاتی تێلەگرام ناسڕێتەوە.",
        "send_audio": "🎤 تکایە ڤۆیس یان فایلێکی دەنگی بنێرە.",
        "busy": "⏳ دەنگێکت لە ئێستادا لە گۆڕیندایە؛ تکایە چاوەڕێ بکە.",
        "queued": "⏳ <b>دەنگەکەت لە ڕیزدایە...</b>",
        "working": "🎛 <b>دەنگەکەت لە ستودیۆدا دەگۆڕدرێت...</b>",
        "done": "✨ <b>دەنگەکەت ئامادەیە!</b>\n🎚 {style} • {format}",
        "too_big": "⚠️ فایلەکە گەورەیە. زۆرترین قەبارە {mb} MB ـە.",
        "too_long": "⚠️ دەنگەکە درێژە. زۆرترین ماوە {seconds} چرکەیە.",
        "error": "⚠️ دەنگەکە نەگۆڕدرا. فایلێکی تر بنێرە یان دواتر هەوڵ بدە.",
        "support_usage": "💬 بۆ ناردنی پەیامێک بە ئەدمین بنووسە:\n<code>/support پەیامەکەت</code>\nئەم پەیامە و ئایدیت بۆ ئەدمین دەنێردرێن.",
        "support_sent": "✅ پەیامەکەت بۆ ئەدمین نێردرا.",
        "support_reply": "💬 <b>وەڵامی پشتگیری:</b>",
        "deleted": "✅ زانیارییەکانی تۆ لە داتابەیس سڕدرانەوە. /start بۆ دەستپێکردنەوە.",
        "unknown": "❓ ئەم هەڵبژاردنە بەردەست نییە.",
        "admin": "🛡 بەڕێوەبردن",
        "refresh": "🔄 نوێکردنەوە",
    },
    "ar": {
        "brand": "🎙 <b>VOICE CHANGER | PRO</b>\n<i>استوديو تغيير الصوت</i>",
        "gate": "🔐 <b>فتح البوت</b>\nاشترك في القناتين أولاً ثم اضغط على زر التحقق.",
        "join": "➕ اشترك",
        "check": "✅ تحقق من الاشتراك",
        "missing": "لم تشترك في جميع القنوات المطلوبة بعد.",
        "unavailable": "التحقق غير متاح مؤقتاً؛ حاول لاحقاً.",
        "menu": "✨ <b>استوديو الصوت جاهز!</b>\n\n🎚 التأثير: <b>{style}</b>\n💎 الصيغة: <b>{format}</b>\n\nأرسل رسالة صوتية أو ملفاً صوتياً أو غيّر التأثير.",
        "effects": "🎚 <b>اختر التأثير</b>\n١٢ تأثيراً صوتياً. يشير ✅ إلى التأثير الحالي.",
        "effects_btn": "🎚 المؤثرات الصوتية",
        "lang": "🌐 <b>اختر لغة البوت</b>",
        "lang_btn": "🌐 اللغة",
        "format_title": "💎 <b>صيغة الإخراج</b>\n🎙 صوت: OGG / Opus 96 kbps\n🎵 ملف: MP3 192 kbps\nتعتمد الجودة أيضاً على التسجيل الأصلي.",
        "format_btn": "💎 الصيغة",
        "voice": "🎙 رسالة صوتية HD",
        "mp3": "🎵 ملف MP3",
        "help_btn": "❔ مساعدة",
        "privacy_btn": "🔒 الخصوصية",
        "back": "↩️ القائمة الرئيسية",
        "help": "📖 <b>طريقة الاستخدام</b>\n١. اختر التأثير.\n٢. أرسل مقطعاً صوتياً.\n٣. انتظر النتيجة.\n\n📏 الحد: {mb} MB\n⏱ المدة: {seconds} ثانية\n\n/support رسالة — تواصل مع الإدارة.\n/menu — القائمة",
        "privacy": "🔒 <b>الخصوصية</b>\nتُحفظ المقاطع مؤقتاً للمعالجة ثم تُحذف. لا تُرسل مقاطعك للإدارة. يحتفظ البوت بمعرّفك وإعداداتك وأوقات الاستخدام وعدد التحويلات.\nترسل /support رسالتك ومعرّفك إلى الإدارة باختيارك.\n/delete_my_data — حذف بياناتك من قاعدة بيانات البوت، وليس من محادثات تيليجرام.",
        "send_audio": "🎤 أرسل رسالة أو ملفاً صوتياً.",
        "busy": "⏳ جارٍ تحويل مقطعك الحالي، يرجى الانتظار.",
        "queued": "⏳ <b>مقطعك في قائمة الانتظار...</b>",
        "working": "🎛 <b>جارٍ معالجة صوتك في الاستوديو...</b>",
        "done": "✨ <b>صوتك جاهز!</b>\n🎚 {style} • {format}",
        "too_big": "⚠️ الملف كبير. الحد {mb} MB.",
        "too_long": "⚠️ المقطع طويل. الحد {seconds} ثانية.",
        "error": "⚠️ تعذرت معالجة الصوت. جرّب ملفاً آخر أو حاول لاحقاً.",
        "support_usage": "💬 راسل الإدارة عبر:\n<code>/support رسالتك</code>\nسيتم إرسال رسالتك ومعرّفك للإدارة.",
        "support_sent": "✅ تم إرسال رسالتك للإدارة.",
        "support_reply": "💬 <b>رد الدعم:</b>",
        "deleted": "✅ حُذفت بياناتك من قاعدة البيانات. /start للبدء مجدداً.",
        "unknown": "❓ هذا الخيار غير متاح.",
        "admin": "🛡 الإدارة",
        "refresh": "🔄 تحديث",
    },
    "en": {
        "brand": "🎙 <b>VOICE CHANGER | PRO</b>\n<i>Your personal voice FX studio</i>",
        "gate": "🔐 <b>Unlock the studio</b>\nJoin both required channels and tap Verify to continue.",
        "join": "➕ Join",
        "check": "✅ Verify subscriptions",
        "missing": "You have not joined all required channels yet.",
        "unavailable": "Verification is temporarily unavailable; try again shortly.",
        "menu": "✨ <b>Your studio is ready!</b>\n\n🎚 Effect: <b>{style}</b>\n💎 Format: <b>{format}</b>\n\nSend a voice note or audio file, or customize your effect.",
        "effects": "🎚 <b>Choose an effect</b>\n12 carefully tuned voice effects. ✅ marks your current preset.",
        "effects_btn": "🎚 Voice effects",
        "lang": "🌐 <b>Choose your language</b>",
        "lang_btn": "🌐 Language",
        "format_title": "💎 <b>Output format</b>\n🎙 Voice: OGG / Opus 96 kbps\n🎵 File: MP3 192 kbps\nActual quality also depends on the source recording.",
        "format_btn": "💎 Output",
        "voice": "🎙 HD voice note",
        "mp3": "🎵 MP3 file",
        "help_btn": "❔ Help",
        "privacy_btn": "🔒 Privacy",
        "back": "↩️ Main menu",
        "help": "📖 <b>How to use</b>\n1. Choose an effect.\n2. Send a voice note or audio file.\n3. Wait for the result.\n\n📏 Max file: {mb} MB\n⏱ Max length: {seconds} seconds\n\n/support message — contact the admin.\n/menu — open menu",
        "privacy": "🔒 <b>Privacy</b>\nAudio is downloaded temporarily for processing and deleted afterward. Voice notes are not sent to the admin. The bot stores your user ID, preferences, usage times and conversion count.\n/support sends your chosen message and ID to the admin.\n/delete_my_data removes stored bot database records, not Telegram chats.",
        "send_audio": "🎤 Send a voice note or an audio file.",
        "busy": "⏳ Your previous conversion is still running. Please wait.",
        "queued": "⏳ <b>Your audio is queued...</b>",
        "working": "🎛 <b>Processing your voice in the studio...</b>",
        "done": "✨ <b>Your voice is ready!</b>\n🎚 {style} • {format}",
        "too_big": "⚠️ File too large. Maximum: {mb} MB.",
        "too_long": "⚠️ Audio too long. Maximum: {seconds} seconds.",
        "error": "⚠️ Could not process that audio. Try a different file or try later.",
        "support_usage": "💬 Contact the admin via:\n<code>/support your message</code>\nYour message and user ID will be sent to the admin.",
        "support_sent": "✅ Your message was sent to the admin.",
        "support_reply": "💬 <b>Support reply:</b>",
        "deleted": "✅ Your stored database records were deleted. /start to begin again.",
        "unknown": "❓ This option is not available.",
        "admin": "🛡 Administration",
        "refresh": "🔄 Refresh",
    },
}
TITLES = {
    "ku": ("🎙 سروشتی", "👴 بەتەمەن", "👦 گەنج", "👩 ناسک", "👶 منداڵ", "🤪 کۆمیدی",
           "🤖 ڕۆبۆت", "🦁 قووڵ", "📻 ڕادیۆ", "🌌 دەنگدانەوە", "👽 بێگانە", "🐢 هێواش"),
    "ar": ("🎙 طبيعي", "👴 مسن", "👦 شاب", "👩 ناعم", "👶 طفل", "🤪 كوميدي",
           "🤖 روبوت", "🦁 عميق", "📻 راديو", "🌌 صدى", "👽 فضائي", "🐢 بطيء"),
    "en": ("🎙 Natural", "👴 Elderly", "👦 Young", "👩 Soft", "👶 Child", "🤪 Cartoon",
           "🤖 Robot", "🦁 Deep", "📻 Radio", "🌌 Echo", "👽 Alien", "🐢 Slow"),
}
NAMES = {lang: dict(zip(EFFECTS, names, strict=True)) for lang, names in TITLES.items()}

def t(lang, key, **kwargs):
    return L.get(lang, L["ku"])[key].format(**kwargs)

def title(lang, style):
    return NAMES[lang][style]

def button(text, action, *, primary=False):
    kwargs = {"style": "primary"} if primary and "style" in Button.model_fields else {}
    return Button(text=text, callback_data=action, **kwargs)

def keyboard(*rows):
    return Keyboard(inline_keyboard=list(rows))

def language_keyboard(lang, back=True):
    rows = [[button("کوردی", "lang:ku"), button("العربية", "lang:ar"), button("English", "lang:en")]]
    if back:
        rows.append([button(t(lang, "back"), "menu")])
    return keyboard(*rows)

def gate_keyboard(lang, channels):
    rows = [[Button(text=f"{t(lang, 'join')} {ch}", url=f"https://t.me/{ch.lstrip('@')}")]
            for ch in channels]
    rows.append([button(t(lang, "check"), "check", primary=True)])
    rows.extend(language_keyboard(lang, back=False).inline_keyboard)
    return keyboard(*rows)

def menu_keyboard(lang, is_admin=False):
    rows = [[button(t(lang, "effects_btn"), "effects", primary=True)],
            [button(t(lang, "format_btn"), "formats"), button(t(lang, "lang_btn"), "languages")],
            [button(t(lang, "help_btn"), "help"), button(t(lang, "privacy_btn"), "privacy")]]
    if is_admin:
        rows.append([button(t(lang, "admin"), "admin")])
    return keyboard(*rows)

def effects_keyboard(lang, selected):
    buttons = [button(("✅ " if key == selected else "") + title(lang, key), f"fx:{key}",
                      primary=key == selected) for key in EFFECTS]
    return keyboard(*(buttons[i:i + 2] for i in range(0, len(buttons), 2)),
                    [button(t(lang, "back"), "menu")])

def formats_keyboard(lang, selected):
    return keyboard(*([button(("✅ " if selected == f else "") + t(lang, f),
                              f"format:{f}", primary=selected == f)] for f in ("voice", "mp3")),
                    [button(t(lang, "back"), "menu")])

def back_keyboard(lang):
    return keyboard([button(t(lang, "back"), "menu")])

def result_keyboard(lang):
    return keyboard([button(t(lang, "effects_btn"), "effects", primary=True),
                     button(t(lang, "back"), "menu")])

def admin_keyboard(lang):
    return keyboard([button(t(lang, "refresh"), "admin", primary=True)], [button(t(lang, "back"), "menu")])

def header(lang, content):
    return f"{t(lang, 'brand')}\n━━━━━━━━━━━━━━\n\n{content}"

def menu_text(user):
    lang = user["lang"]
    return header(lang, t(lang, "menu", style=escape(title(lang, user["style"])),
                           format=escape(t(lang, user["format"]))))


# ===== BOT =====

import asyncio
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from html import escape
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BotCommand, BotCommandScopeChat, CallbackQuery, FSInputFile, Message
from aiohttp import web


LOG = logging.getLogger("voicechanger")
CHANNELS = ("@kurdish_phone_story", "@nilofer_kurdish")
DEFAULT_ADMIN_ID = 5583813672
# Private credential: do not share or publish this file.
TOKEN = "5955734367:AAHCCyH-L14fXzBDyvHs070uR8TBjMuchkQ"

@dataclass(frozen=True)
class Config:
    token: str
    admin_id: int = DEFAULT_ADMIN_ID
    database_path: str = "data/voicechanger.sqlite3"
    max_mb: int = 19
    max_seconds: int = 300
    parallel_jobs: int = 3
    timeout: int = 120

    @classmethod
    def from_env(cls):
        token = (os.getenv("BOT_TOKEN") or TOKEN).strip()
        if not token or token == "YOUR_NEW_BOT_TOKEN_HERE":
            raise RuntimeError("Set BOT_TOKEN in the environment or in the TOKEN constant.")
        config = cls(
            token=token,
            admin_id=int(os.getenv("ADMIN_ID", str(DEFAULT_ADMIN_ID))),
            database_path=os.getenv("DATABASE_PATH", "data/voicechanger.sqlite3"),
            max_mb=int(os.getenv("MAX_AUDIO_MB", "19")),
            max_seconds=int(os.getenv("MAX_AUDIO_SECONDS", "300")),
            parallel_jobs=int(os.getenv("MAX_PARALLEL_JOBS", "3")),
            timeout=int(os.getenv("CONVERSION_TIMEOUT", "120")),
        )
        if not (config.admin_id > 0 and 1 <= config.max_mb <= 19 and
                1 <= config.max_seconds <= 600 and 1 <= config.parallel_jobs <= 8 and
                15 <= config.timeout <= 600):
            raise RuntimeError("Invalid configuration limits; see .env.example.")
        return config

@dataclass(frozen=True)
class Subscription:
    missing: tuple[str, ...]
    errors: tuple[str, ...]

    @property
    def allowed(self) -> bool:
        return not self.missing and not self.errors

async def check_subscriptions(bot: Bot, user_id: int) -> Subscription:
    async def check(channel: str):
        try:
            member = await asyncio.wait_for(bot.get_chat_member(channel, user_id), timeout=8)
            approved = member.status in {
                ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR,
            } or (member.status == ChatMemberStatus.RESTRICTED and getattr(member, "is_member", False))
            return channel, "ok" if approved else "missing"
        except (TelegramAPIError, asyncio.TimeoutError):
            LOG.warning("Membership check unavailable for %s", channel)
            return channel, "error"
    rows = await asyncio.gather(*(check(ch) for ch in CHANNELS))
    return Subscription(
        tuple(ch for ch, value in rows if value == "missing"),
        tuple(ch for ch, value in rows if value == "error"),
    )

class VoiceStudio:
    def __init__(self, config: Config, storage: Storage, rubberband: bool):
        self.config = config
        self.db = storage
        self.rubberband = rubberband
        self.sem = asyncio.Semaphore(config.parallel_jobs)
        self.processing: set[int] = set()
        self.support_rate: dict[int, float] = {}
        self.router = Router(name="voice_studio")
        self.router.message.filter(F.chat.type == ChatType.PRIVATE)
        self.router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)
        self.register_handlers()

    def register_handlers(self):
        r = self.router
        r.message.register(self.start, CommandStart())
        r.message.register(self.menu, Command("menu"))
        r.message.register(self.language, Command("language"))
        r.message.register(self.help_command, Command("help"))
        r.message.register(self.privacy_command, Command("privacy"))
        r.message.register(self.delete_data, Command("delete_my_data"))
        r.message.register(self.support, Command("support"))
        r.message.register(self.admin, Command("admin", "stats"))
        r.message.register(self.admin_reply, F.from_user.id == self.config.admin_id, F.reply_to_message, F.text)
        r.message.register(self.audio, F.voice | F.audio | F.document)
        r.message.register(self.other)
        r.callback_query.register(self.callback)

    def gate_text(self, lang, status: Subscription):
        return header(lang, t(lang, "gate") + ("\n\n⚠️ " + t(lang, "unavailable" if status.errors else "missing")))

    async def show(self, event: Message | CallbackQuery, content: str, markup=None):
        if isinstance(event, Message):
            return await event.answer(content, reply_markup=markup)
        message = event.message
        if not isinstance(message, Message):
            return await event.bot.send_message(event.from_user.id, content, reply_markup=markup)
        if message.text is not None:
            try:
                return await message.edit_text(content, reply_markup=markup)
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return None
                # E.g. a very old message cannot be edited.
        return await message.answer(content, reply_markup=markup)

    async def require_member(self, event: Message | CallbackQuery, bot: Bot, lang: str) -> bool:
        status = await check_subscriptions(bot, event.from_user.id)
        if status.allowed:
            return True
        await self.show(event, self.gate_text(lang, status), gate_keyboard(lang, CHANNELS))
        return False

    async def open_menu(self, event: Message | CallbackQuery, user):
        return await self.show(event, menu_text(user), menu_keyboard(user["lang"], user["user_id"] == self.config.admin_id))

    async def start(self, message: Message, bot: Bot):
        user = self.db.touch(message.from_user.id)
        lang = user["lang"]
        if await self.require_member(message, bot, lang):
            await self.show(message, header(lang, t(lang, "lang")), language_keyboard(lang))

    async def menu(self, message: Message, bot: Bot):
        user = self.db.touch(message.from_user.id)
        if await self.require_member(message, bot, user["lang"]):
            await self.open_menu(message, user)

    async def language(self, message: Message):
        lang = self.db.touch(message.from_user.id)["lang"]
        await self.show(message, header(lang, t(lang, "lang")), language_keyboard(lang))

    def help_text(self, lang):
        return header(lang, t(lang, "help", mb=self.config.max_mb, seconds=self.config.max_seconds))

    async def help_command(self, message: Message):
        lang = self.db.touch(message.from_user.id)["lang"]
        await self.show(message, self.help_text(lang), back_keyboard(lang))

    async def privacy_command(self, message: Message):
        lang = self.db.touch(message.from_user.id)["lang"]
        await self.show(message, header(lang, t(lang, "privacy")), back_keyboard(lang))

    async def delete_data(self, message: Message):
        uid = message.from_user.id
        user = self.db.db.execute("SELECT lang FROM users WHERE user_id=?", (uid,)).fetchone()
        lang = user[0] if user else "ku"
        if uid in self.processing:
            return await message.answer(t(lang, "busy"))
        self.db.delete(uid)
        self.support_rate.pop(uid, None)
        await message.answer(t(lang, "deleted"))

    async def support(self, message: Message, command: CommandObject, bot: Bot):
        uid = message.from_user.id
        lang = self.db.touch(uid)["lang"]
        content = (command.args or "").strip()
        if not content or len(content) > 1500:
            return await message.answer(t(lang, "support_usage"))
        now = time.monotonic()
        if now - self.support_rate.get(uid, -100) < 30:
            return await message.answer(t(lang, "busy"))
        # Limit support spam without retaining an unbounded in-memory dictionary.
        self.support_rate = {k: v for k, v in self.support_rate.items() if now - v < 300}
        self.support_rate[uid] = now
        try:
            ticket = await bot.send_message(
                self.config.admin_id,
                "💬 <b>New support request</b>\n"
                f"User ID: <code>{uid}</code>\n\n{escape(content)}\n\n"
                "<i>Reply to this message to answer the user.</i>",
            )
            self.db.add_ticket(ticket.message_id, uid)
            await message.answer(t(lang, "support_sent"))
        except TelegramAPIError:
            await message.answer(t(lang, "unavailable"))

    def admin_text(self):
        info = self.db.stats()
        mode = "Rubber Band HD" if self.rubberband else "Standard DSP"
        return (
            "🛡 <b>VOICE CHANGER | ADMIN</b>\n━━━━━━━━━━━━━━\n\n"
            f"👥 Registered users: <b>{info['total']:,}</b>\n"
            f"🟢 Active (24h): <b>{info['active']:,}</b>\n"
            f"🎧 Successful conversions: <b>{info['conversions']:,}</b>\n"
            f"⚙️ Pending/processing: <b>{len(self.processing)}</b>\n"
            f"🎛 Engine: <b>{mode}</b>\n\n"
            "📢 <b>Required channels</b>\n" + "\n".join(CHANNELS) +
            "\n\n🔒 Audio is never automatically forwarded. Reply to support requests here."
        )

    async def admin(self, message: Message):
        lang = self.db.touch(message.from_user.id)["lang"]
        if message.from_user.id != self.config.admin_id:
            return await message.answer(t(lang, "unknown"))
        await self.show(message, self.admin_text(), admin_keyboard(lang))

    async def admin_reply(self, message: Message, bot: Bot):
        uid = self.db.ticket_user(message.reply_to_message.message_id)
        if uid is None:
            return await message.answer("⚠️ No active support request linked to this message.")
        row = self.db.db.execute("SELECT lang FROM users WHERE user_id=?", (uid,)).fetchone()
        if row is None:
            return await message.answer("⚠️ This user has deleted their data.")
        try:
            content = t(row[0], "support_reply") + "\n\n" + escape(message.text[:3500])
            await bot.send_message(uid, content)
            await message.answer("✅ Support reply delivered.")
        except TelegramAPIError:
            await message.answer("⚠️ Could not deliver the reply.")

    async def callback(self, query: CallbackQuery, bot: Bot):
        uid = query.from_user.id
        user = self.db.touch(uid)
        lang, action = user["lang"], query.data or ""
        # Acknowledge immediately rather than leaving the Telegram spinner active.
        try:
            await query.answer()
        except TelegramAPIError:
            pass
        if action.startswith("lang:"):
            chosen = action.split(":", 1)[1]
            if chosen not in LANGS:
                return
            self.db.preference(uid, "lang", chosen)
            user = self.db.touch(uid)
            if await self.require_member(query, bot, chosen):
                await self.show(query, header(chosen, t(chosen, "effects")), effects_keyboard(chosen, user["style"]))
            return
        if action == "help":
            return await self.show(query, self.help_text(lang), back_keyboard(lang))
        if action == "privacy":
            return await self.show(query, header(lang, t(lang, "privacy")), back_keyboard(lang))
        if action == "languages":
            return await self.show(query, header(lang, t(lang, "lang")), language_keyboard(lang))
        if action == "admin":
            if uid == self.config.admin_id:
                return await self.show(query, self.admin_text(), admin_keyboard(lang))
            return
        # Enforce membership not only on /start but on every effect/menu entry.
        if not await self.require_member(query, bot, lang):
            return
        if action == "check":
            return await self.show(query, header(lang, t(lang, "lang")), language_keyboard(lang))
        if action == "menu":
            return await self.open_menu(query, user)
        if action == "effects":
            return await self.show(query, header(lang, t(lang, "effects")), effects_keyboard(lang, user["style"]))
        if action == "formats":
            return await self.show(query, header(lang, t(lang, "format_title")), formats_keyboard(lang, user["format"]))
        if action.startswith("fx:") and action.split(":", 1)[1] in EFFECTS:
            self.db.preference(uid, "style", action.split(":", 1)[1])
            return await self.open_menu(query, self.db.touch(uid))
        if action.startswith("format:") and action.split(":", 1)[1] in FORMATS:
            self.db.preference(uid, "format", action.split(":", 1)[1])
            return await self.open_menu(query, self.db.touch(uid))
        return await self.open_menu(query, user)

    async def progress_edit(self, status: Message, content: str):
        try:
            await status.edit_text(content)
        except TelegramAPIError:
            pass

    async def audio(self, message: Message, bot: Bot):
        uid = message.from_user.id
        user = self.db.touch(uid)
        lang, style, output_format = user["lang"], user["style"], user["format"]
        media = message.voice or message.audio or message.document
        if message.document:
            # Regular Telegram audio attachments are supported; reject other document types.
            mime = message.document.mime_type or ""
            if not mime.startswith("audio/"):
                return await message.answer(t(lang, "send_audio"))
        if not await self.require_member(message, bot, lang):
            return
        if (media.file_size or 0) > self.config.max_mb * 1024 * 1024:
            return await message.answer(t(lang, "too_big", mb=self.config.max_mb))
        if (getattr(media, "duration", 0) or 0) > self.config.max_seconds:
            return await message.answer(t(lang, "too_long", seconds=self.config.max_seconds))
        if uid in self.processing or len(self.processing) >= self.config.parallel_jobs * 8:
            return await message.answer(t(lang, "busy"))
        self.processing.add(uid)
        status = None
        try:
            status = await message.answer(t(lang, "queued"))
            async with self.sem:
                # Membership could have changed while the job was queued.
                membership = await check_subscriptions(bot, uid)
                if not membership.allowed:
                    await self.progress_edit(status, t(lang, "unavailable" if membership.errors else "missing"))
                    return await self.show(message, self.gate_text(lang, membership), gate_keyboard(lang, CHANNELS))
                await self.progress_edit(status, t(lang, "working"))
                try:
                    await bot.send_chat_action(uid, ChatAction.RECORD_VOICE)
                except TelegramAPIError:
                    pass
                with tempfile.TemporaryDirectory(prefix="voicefx-") as tmp:
                    # Constant safe names; unique directory for each job.
                    ext, _ = FORMATS[output_format]
                    source, target = Path(tmp) / "source.bin", Path(tmp) / f"VoiceChanger_Pro.{ext}"
                    file = await asyncio.wait_for(bot.get_file(media.file_id), timeout=20)
                    if not file.file_path or (file.file_size or 0) > self.config.max_mb * 1024 * 1024:
                        raise RuntimeError("File unavailable or exceeds size limit.")
                    await asyncio.wait_for(bot.download_file(file.file_path, destination=source), timeout=70)
                    if not source.is_file() or source.stat().st_size > self.config.max_mb * 1024 * 1024:
                        raise RuntimeError("Media exceeds download limit.")
                    duration = await source_duration(source)
                    if duration is not None and duration > self.config.max_seconds + 0.1:
                        return await self.progress_edit(status, t(lang, "too_long", seconds=self.config.max_seconds))
                    await convert(source, target, style, output_format, self.rubberband,
                                  self.config.max_seconds, self.config.timeout)
                    caption = t(lang, "done", style=title(lang, style), format=t(lang, output_format))
                    if output_format == "voice":
                        await message.answer_voice(FSInputFile(target), caption=caption, reply_markup=result_keyboard(lang))
                    else:
                        await message.answer_audio(FSInputFile(target), caption=caption,
                                                   title=f"VoiceChanger Pro - {style}", performer="VoiceChanger Pro",
                                                   reply_markup=result_keyboard(lang))
                    self.db.converted(uid)
                try:
                    await status.delete()
                except TelegramAPIError:
                    pass
        except Exception as exc:
            # Do not leak raw FFmpeg logs, identifiers, file contents or credentials.
            LOG.warning("Conversion failed: %s", type(exc).__name__)
            if status:
                await self.progress_edit(status, t(lang, "error"))
            else:
                await message.answer(t(lang, "error"))
        finally:
            self.processing.discard(uid)

    async def other(self, message: Message, bot: Bot):
        lang = self.db.touch(message.from_user.id)["lang"]
        if await self.require_member(message, bot, lang):
            await message.answer(t(lang, "send_audio"), reply_markup=menu_keyboard(lang, message.from_user.id == self.config.admin_id))

async def configure_commands(bot: Bot, config: Config):
    commands = [
        BotCommand(command="start", description="Start VoiceChanger Pro"),
        BotCommand(command="menu", description="Open voice studio"),
        BotCommand(command="language", description="Change language"),
        BotCommand(command="help", description="How to use"),
        BotCommand(command="privacy", description="Privacy and stored data"),
        BotCommand(command="support", description="Contact admin (your choice)"),
        BotCommand(command="delete_my_data", description="Delete stored database data"),
    ]
    await bot.set_my_commands(commands)
    try:
        await bot.set_my_commands(
            [*commands, BotCommand(command="admin", description="Admin dashboard")],
            scope=BotCommandScopeChat(chat_id=config.admin_id),
        )
    except TelegramAPIError:
        LOG.warning("Admin must start the bot to enable their private command menu.")

async def start_render_health_server():
    """Render Web Services need an HTTP listener; a worker needs no port."""
    port = os.getenv("PORT")
    if not port:
        return None

    async def health(request):
        return web.Response(text="VoiceChanger Pro is running", content_type="text/plain")

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/healthz", health)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", int(port)).start()
    except BaseException:
        await runner.cleanup()
        raise
    LOG.info("HTTP health check listening on port %s", port)
    return runner

async def main():
    config = Config.from_env()
    rubberband = await check_engine()
    # Restrict ordinary filesystem permissions on newly created private DB/files.
    os.umask(0o077)
    Path(config.database_path).parent.mkdir(parents=True, exist_ok=True)
    db = Storage(config.database_path)
    bot = Bot(config.token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    studio = VoiceStudio(config, db, rubberband)
    dp = Dispatcher()
    dp.include_router(studio.router)
    health_runner = None
    try:
        await configure_commands(bot, config)
        await bot.delete_webhook(drop_pending_updates=False)
        health_runner = await start_render_health_server()
        LOG.info("VoiceChanger Pro running — %s", "Rubber Band" if rubberband else "Standard DSP")
        # Only one polling process should operate on this token.
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(),
                               tasks_concurrency_limit=64, tasks_shutdown_timeout=30,
                               close_bot_session=False)
    finally:
        if health_runner is not None:
            await health_runner.cleanup()
        await bot.session.close()
        db.close()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
