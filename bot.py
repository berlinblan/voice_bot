"""VoiceChanger Pro — standalone build. Install aiogram==3.34.0, FFmpeg/FFprobe; no python-dotenv needed. The supplied bot token is configured in this private copy; keep the file private. Admin ID and channels are preconfigured."""
from __future__ import annotations


# ===== EFFECTS =====

import asyncio
import shutil
import math
import json
import hashlib
import hmac
import secrets
from urllib.parse import parse_qsl, urlsplit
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
            INSERT OR IGNORE INTO totals VALUES ('ad_rewards', 0);
            INSERT OR IGNORE INTO totals VALUES ('sponsor_rewards', 0);
            CREATE TABLE IF NOT EXISTS studio_settings (key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS ad_passes (
                user_id INTEGER PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
                until INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ad_attempts (
                ymid TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                created INTEGER NOT NULL,
                rewarded INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS ad_attempts_user_created ON ad_attempts(user_id, created);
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

    def get_setting(self, key):
        row = self.db.execute("SELECT value FROM studio_settings WHERE key=?",(key,)).fetchone()
        return row[0] if row else None

    def set_setting(self,key,value):
        with self.db:
            self.db.execute("INSERT INTO studio_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(key,value))

    def active_until(self, user_id: int) -> int:
        row = self.db.execute("SELECT until FROM ad_passes WHERE user_id=?", (user_id,)).fetchone()
        return int(row[0]) if row else 0

    def ad_attempt(self, user_id: int) -> str | None:
        now = int(time.time())
        with self.db:
            # Monetag retries may take ~38 hours; retain attempts for 48 hours.
            self.db.execute("DELETE FROM ad_attempts WHERE created < ?", (now - 172800,))
            if self.active_until(user_id) > now:
                return None
            recent = self.db.execute(
                "SELECT created FROM ad_attempts WHERE user_id=? ORDER BY created DESC LIMIT 1", (user_id,)
            ).fetchone()
            if recent and recent[0] > now - 30:
                raise ValueError("WAIT")
            ymid = "m-" + secrets.token_urlsafe(24)
            self.db.execute("INSERT INTO ad_attempts(ymid,user_id,created) VALUES(?,?,?)", (ymid,user_id,now))
        return ymid

    def sponsor_attempt(self, uid: int) -> str:
        now = int(time.time())
        row = self.db.execute("SELECT ymid FROM ad_attempts WHERE user_id=? AND ymid LIKE 's-%' AND rewarded=0 AND created>=? ORDER BY created DESC LIMIT 1",
            (uid,now-300)).fetchone()
        if row:
            return row[0]
        ymid = "s-" + secrets.token_urlsafe(18)
        with self.db:
            self.db.execute("DELETE FROM ad_attempts WHERE created < ?",(now-172800,))
            self.db.execute("INSERT INTO ad_attempts(ymid,user_id,created) VALUES(?,?,?)",(ymid,uid,now))
        return ymid

    def claim_sponsor(self, ymid: str, uid: int) -> str:
        if not ymid.startswith("s-"):
            return "invalid"
        row = self.db.execute("SELECT user_id,created,rewarded FROM ad_attempts WHERE ymid=?",(ymid,)).fetchone()
        if not row or row["user_id"] != uid:
            return "invalid"
        if row["rewarded"]:
            return "done" if self.active_until(uid) > time.time() else "invalid"
        age = int(time.time()) - row["created"]
        if age < 5:
            return "wait"
        if age > 300:
            return "invalid"
        return "done" if self.reward_ad(ymid,str(uid),sponsor=True) else "invalid"

    def reward_ad(self, ymid: str, telegram_id: str = "", sponsor=False) -> bool:
        if sponsor != ymid.startswith("s-"):
            return False
        now = int(time.time())
        # One atomic reward per unique show. Retries/clicks cannot double-credit.
        with self.db:
            row = self.db.execute("SELECT user_id,created,rewarded FROM ad_attempts WHERE ymid=?", (ymid,)).fetchone()
            if not row or row["rewarded"] or row["created"] < now - 172800:
                return False
            uid = row["user_id"]
            if telegram_id and telegram_id != str(uid):
                return False
            self.db.execute("UPDATE ad_attempts SET rewarded=1 WHERE ymid=?", (ymid,))
            self.db.execute("""
                INSERT INTO ad_passes(user_id,until) VALUES (?,?)
                ON CONFLICT(user_id) DO UPDATE SET until=MAX(ad_passes.until,excluded.until)
            """, (uid,now + 1200))
            self.db.execute("UPDATE totals SET value=value+1 WHERE key=?",("sponsor_rewards" if sponsor else "ad_rewards",))
            return True

    def extra_stats(self) -> dict:
        now = int(time.time())
        row = self.db.execute(
            "SELECT COUNT(*) AS active FROM users WHERE last_seen>=?", (now-30*86400,)
        ).fetchone()
        return {
            "active30": row["active"],
            "converted_users": self.db.execute("SELECT COUNT(*) FROM users WHERE conversions>0").fetchone()[0],
            "unlocked": self.db.execute("SELECT COUNT(*) FROM ad_passes WHERE until>?", (now,)).fetchone()[0],
            "ad_rewards": self.db.execute("SELECT value FROM totals WHERE key='ad_rewards'").fetchone()[0],
            "sponsor_rewards": self.db.execute("SELECT value FROM totals WHERE key='sponsor_rewards'").fetchone()[0],
        }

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
EXTRA = {
    "ku": {
        "support_btn": "💬 پەیوەندی بە ئەدمین",
        "support_prompt": "💬 <b>پەیوەندی بە ئەدمین</b>\n\nپەیامێکی نووسراو بنێرە. ئەم پەیامە و ئایدییەکەت بۆ ئەدمین دەنێردرێن؛ ڤۆیسەکان بە شێوەی خۆکار نانێردرێن.",
        "support_hint": "بۆ ناردنی نامە بە ئەدمین، دوگمەی پەیوەندی بە ئەدمین دابگرە.",
        "support_cancel": "↩️ پاشگەزبوونەوە",
        "ad_btn": "🎁 ڕێکلام • ٢٠ خولەک",
        "ad_locked": "🔒 <b>ستودیۆی دەنگ</b>\n\nڕێکلامێکی پشتڕاستکراو ببینە بۆ ٢٠ خولەک بەکارهێنانی هەموو کاریگەرییەکان. پاش تەواوبوونەوە ڤۆیسەکەت دووبارە بنێرە.",
        "ad_active": "🟢 ماوەی بەکارهێنان: <b>{time}</b>",
        "ad_watch": "▶️ بینینی ڕێکلام",
        "ad_check": "🔄 پشکنینی ماوە",
        "ad_off": "🎁 ڕێکلام هێشتا چالاک نەکراوە؛ ستودیۆ بەخۆڕایی بەردەستە.",
    },
    "ar": {
        "support_btn": "💬 التواصل مع الإدارة",
        "support_prompt": "💬 <b>التواصل مع الإدارة</b>\n\nأرسل رسالة نصية. سيتم إرسال هذه الرسالة ومعرّفك للإدارة؛ لا تُرسل المقاطع الصوتية تلقائياً.",
        "support_hint": "لإرسال رسالة للإدارة اضغط زر التواصل مع الإدارة.",
        "support_cancel": "↩️ إلغاء",
        "ad_btn": "🎁 إعلان • 20 دقيقة",
        "ad_locked": "🔒 <b>استوديو الصوت</b>\n\nشاهد إعلاناً مؤكداً لتفعيل جميع المؤثرات لمدة 20 دقيقة. بعد التفعيل أعد إرسال المقطع.",
        "ad_active": "🟢 الوقت المتبقي: <b>{time}</b>",
        "ad_watch": "▶️ مشاهدة إعلان",
        "ad_check": "🔄 تحقق من الوقت",
        "ad_off": "🎁 الإعلانات غير مفعلة بعد؛ الاستوديو مجاني.",
    },
    "en": {
        "support_btn": "💬 Contact admin",
        "support_prompt": "💬 <b>Contact admin</b>\n\nSend one text message. This message and your user ID will be shared with the admin. Audio is not automatically forwarded.",
        "support_hint": "To message the admin, tap Contact admin.",
        "support_cancel": "↩️ Cancel",
        "ad_btn": "🎁 Reward ad • 20 min",
        "ad_locked": "🔒 <b>Unlock your studio</b>\n\nWatch a verified ad to use all effects for 20 minutes. After unlocking, resend your voice note.",
        "ad_active": "🟢 Studio pass remaining: <b>{time}</b>",
        "ad_watch": "▶️ Watch reward ad",
        "ad_check": "🔄 Check pass",
        "ad_off": "🎁 Ads are not enabled yet; the studio is free.",
    },
}
for _locale, _values in EXTRA.items():
    L[_locale].update(_values)
L["ku"]["privacy"] += "\n\nئەگەر ڕێکلام چالاک بێت، Monetag دەکرێت ئایدی تێلەگرام و زانیارییەکانی ڕێکلام بۆ پشکنین بەکاربهێنێت. بۆت ماوەی دەستپێگەیشتن و ناسێنەری ڕێکلام هەڵدەگرێت."
L["ar"]["privacy"] += "\n\nعند تفعيل الإعلانات قد يعالج Monetag معرّف تيليجرام وبيانات الإعلان للتحقق. يخزن البوت معرّف الإعلان ووقت صلاحية الوصول."
L["ku"]["privacy"] += "\nڕێکلامی سپۆنسەر: ماوەی چاوەڕوانی و کردنیەوەی ٢٠ خولەک تۆمار دەکرێت."
L["ar"]["privacy"] += "\nإعلانات الرعاة: يتم تسجيل وقت الانتظار وتفعيل 20 دقيقة."
L["en"]["privacy"] += "\nDirect sponsor ads record the wait and the 20-minute unlock."
L["en"]["privacy"] += "\n\nIf ads are enabled, Monetag may process your Telegram ID and ad interaction data. The bot stores ad session identifiers and pass expiry."

SPONSOR_COPY = {
 "ku":{"sponsor_title":"📢 <b>ڕێکلامی سپۆنسەر</b>","sponsor_instruction":"پاش ٥ چرکە، دوگمەی بەردەوامبوون دابگرە بۆ ٢٠ خولەک. کلیک لە لینکی ڕێکلام ناچاری نییە.","sponsor_claim":"✅ بەردەوامبوون • ٢٠ خولەک","sponsor_wait":"تکایە ٥ چرکە چاوەڕێ بکە.","sponsor_link":"🔗 زیاتر بزانە","sponsor_done":"✅ ٢٠ خولەک چالاکە!"},
 "ar":{"sponsor_title":"📢 <b>إعلان الراعي</b>","sponsor_instruction":"بعد 5 ثوانٍ اضغط متابعة لتفعيل 20 دقيقة. فتح رابط الإعلان اختياري.","sponsor_claim":"✅ متابعة • 20 دقيقة","sponsor_wait":"انتظر 5 ثوانٍ.","sponsor_link":"🔗 اعرف المزيد","sponsor_done":"✅ تم تفعيل 20 دقيقة!"},
 "en":{"sponsor_title":"📢 <b>Sponsored message</b>","sponsor_instruction":"After 5 seconds, tap Continue for 20 minutes. Opening the advertiser link is optional.","sponsor_claim":"✅ Continue • 20 min","sponsor_wait":"Please wait 5 seconds.","sponsor_link":"🔗 Learn more","sponsor_done":"✅ Your 20-minute pass is active!"}
}
for _locale,_values in SPONSOR_COPY.items():
    L[_locale].update(_values)
L["ku"]["sponsor_locked"]="🔒 <b>ستودیۆی دەنگ</b>\n\nڕێکلامی سپۆنسەر ببینە بۆ ٢٠ خولەک بەکارهێنانی هەموو کاریگەرییەکان."
L["ar"]["sponsor_locked"]="🔒 <b>استوديو الصوت</b>\n\nاعرض إعلان الراعي لتفعيل جميع المؤثرات لمدة 20 دقيقة."
L["en"]["sponsor_locked"]="🔒 <b>Unlock the studio</b>\n\nView a sponsored message for 20 minutes of access."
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

def menu_keyboard(lang, is_admin=False, ads_enabled=False):
    rows = [[button(t(lang, "effects_btn"), "effects", primary=True)],
            [button(t(lang, "format_btn"), "formats"), button(t(lang, "lang_btn"), "languages")],
            [button(t(lang, "help_btn"), "help"), button(t(lang, "privacy_btn"), "privacy")]]
    rows.append([button(t(lang, "support_btn"), "support:open", primary=True)])
    if ads_enabled and not is_admin:
        rows.append([button(t(lang, "ad_btn"), "ads", primary=True)])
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
from dataclasses import dataclass, replace
from html import escape
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BotCommand, BotCommandScopeChat, CallbackQuery, FSInputFile, Message, WebAppInfo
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
    monetag_zone: str = ""
    monetag_sdk_url: str = ""
    postback_secret: str = ""
    public_base_url: str = ""
    sponsor_text: str = ""
    sponsor_url: str = ""

    @property
    def sponsor_enabled(self) -> bool:
        return bool(0 < len(self.sponsor_text) <= 2500)

    @property
    def ads_enabled(self) -> bool:
        return self.sponsor_enabled or self.monetag_enabled

    @property
    def monetag_enabled(self) -> bool:
        sdk = urlsplit(self.monetag_sdk_url)
        base = urlsplit(self.public_base_url)
        return bool(
            self.monetag_zone.isdigit() and 1 <= len(self.monetag_zone) <= 16
            and sdk.scheme == "https" and sdk.hostname and not sdk.username and not sdk.password
            and base.scheme == "https" and base.hostname and base.path in ("", "/")
            and not base.query and not base.fragment and not base.username and not base.password
            and len(self.postback_secret) >= 32
        )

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
            monetag_zone=os.getenv("MONETAG_ZONE_ID", "").strip(),
            monetag_sdk_url=os.getenv("MONETAG_SDK_URL", "").strip(),
            postback_secret=os.getenv("MONETAG_POSTBACK_SECRET", "").strip(),
            public_base_url=(os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/"),
            sponsor_text=os.getenv("SPONSOR_TEXT", "").strip(),
            sponsor_url=os.getenv("SPONSOR_URL", "").strip(),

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
        saved_sponsor = storage.get_setting("sponsor_text")
        self.config = replace(config,sponsor_text=saved_sponsor) if saved_sponsor is not None else config
        self.db = storage
        self.rubberband = rubberband
        self.sem = asyncio.Semaphore(config.parallel_jobs)
        self.processing: set[int] = set()
        self.support_rate: dict[int, float] = {}
        self.support_waiting: dict[int, float] = {}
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
        r.message.register(self.ads_command, Command("ads"))
        r.message.register(self.sponsor_command, Command("sponsor"))
        r.message.register(self.sponsor_off, Command("sponsoroff"))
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

    def ad_seconds(self, uid: int) -> int:
        return max(0, self.db.active_until(uid) - int(time.time()))

    def can_convert(self, uid: int) -> bool:
        return uid == self.config.admin_id or not self.config.ads_enabled or self.ad_seconds(uid) > 0

    def ad_menu(self, lang, uid):
        seconds = self.ad_seconds(uid)
        if not self.config.ads_enabled or uid == self.config.admin_id:
            return header(lang, t(lang, "ad_off")), back_keyboard(lang)
        if seconds:
            remaining = f"{seconds//60:02d}:{seconds%60:02d}"
            return header(lang, t(lang,"ad_active",time=remaining)), keyboard(
                [button(t(lang,"ad_check"), "ads")], [button(t(lang,"back"),"menu")])
        if self.config.sponsor_enabled:
            return header(lang,t(lang,"sponsor_locked")), keyboard(
                [button(t(lang,"ad_watch"),"sponsor:open",primary=True)],
                [button(t(lang,"ad_check"),"ads"),button(t(lang,"back"),"menu")])
        url = f"{self.config.public_base_url}/ads?lang={lang}"
        return header(lang,t(lang,"ad_locked")), keyboard(
            [Button(text=t(lang,"ad_watch"),web_app=WebAppInfo(url=url))],
            [button(t(lang,"ad_check"),"ads"),button(t(lang,"back"),"menu")])

    async def open_menu(self, event: Message | CallbackQuery, user):
        lang, uid = user["lang"], user["user_id"]
        content = menu_text(user)
        if self.config.ads_enabled and uid != self.config.admin_id:
            seconds = self.ad_seconds(uid)
            content += "\n\n" + (t(lang,"ad_active",time=f"{seconds//60:02d}:{seconds%60:02d}") if seconds else t(lang,"sponsor_locked" if self.config.sponsor_enabled else "ad_locked"))
        self.support_waiting.pop(uid, None)
        return await self.show(event, content, menu_keyboard(lang, uid == self.config.admin_id, self.config.ads_enabled))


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

    async def ads_command(self,message: Message,bot: Bot):
        user = self.db.touch(message.from_user.id)
        lang = user["lang"]
        if await self.require_member(message,bot,lang):
            content,kb = self.ad_menu(lang,user["user_id"])
            return await self.show(message,content,kb)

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
        self.support_waiting.pop(uid, None)
        await message.answer(t(lang, "deleted"))

    async def support(self, message: Message, command: CommandObject, bot: Bot):
        uid = message.from_user.id
        lang = self.db.touch(uid)["lang"]
        content = (command.args or "").strip()
        if not content:
            return await self.open_support(message, uid, lang)
        await self.send_support(message, bot, uid, lang, content)

    async def open_support(self, event, uid, lang):
        now = time.monotonic()
        self.support_waiting = {k:v for k,v in self.support_waiting.items() if v > now}
        self.support_waiting[uid] = now + 300
        return await self.show(event, header(lang,t(lang,"support_prompt")), keyboard(
            [button(t(lang,"support_cancel"),"support:cancel")]))

    async def send_support(self, message, bot, uid, lang, content):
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
            self.support_waiting.pop(uid, None)
            await message.answer(t(lang, "support_sent"), reply_markup=back_keyboard(lang))
        except TelegramAPIError:
            await message.answer(t(lang, "unavailable"))

    def admin_text(self):
        info = {**self.db.stats(), **self.db.extra_stats()}
        mode = "Rubber Band HD" if self.rubberband else "Standard DSP"
        return (
            "🛡 <b>VOICE CHANGER | ADMIN</b>\n━━━━━━━━━━━━━━\n\n"
            f"👥 Registered users: <b>{info['total']:,}</b>\n"
            f"🟢 Active (24h): <b>{info['active']:,}</b>\n"
            f"📅 Active (30 days): <b>{info['active30']:,}</b>\n"
            f"🎤 Users with conversions: <b>{info['converted_users']:,}</b>\n"
            f"🎁 Verified ad rewards: <b>{info['ad_rewards']:,}</b>\n"
            f"⏱ Active 20-min passes: <b>{info['unlocked']:,}</b>\n"
            f"📢 Sponsor unlocks: <b>{info['sponsor_rewards']:,}</b>\n"
            f"💰 Monetag: <b>{'Enabled' if self.config.monetag_enabled else 'Not configured'}</b>\n"
            f"📣 Direct sponsor: <b>{'Enabled' if self.config.sponsor_enabled else 'Not configured'}</b>\n"
            f"🎧 Successful conversions: <b>{info['conversions']:,}</b>\n"
            f"⚙️ Pending/processing: <b>{len(self.processing)}</b>\n"
            f"🎛 Engine: <b>{mode}</b>\n\n"
            "📣 /sponsor — set a direct ad\n/sponsoroff — turn it off\n\n"
            "📢 <b>Required channels</b>\n" + "\n".join(CHANNELS) +
            "\n\n🔒 Audio is never automatically forwarded. Reply to support requests here."
        )

    async def sponsor_command(self,message: Message,command: CommandObject):
        if message.from_user.id != self.config.admin_id:
            return
        text = (command.args or "").strip()
        if not text or len(text)>2500:
            return await message.answer("📢 <b>Direct sponsor ads</b>\nSend: <code>/sponsor Your advertisement</code>\nUse /sponsoroff to disable direct ads.\nOne ad unlocks the studio for 20 minutes.")
        self.db.set_setting("sponsor_text",text)
        self.config = replace(self.config,sponsor_text=text)
        await message.answer("✅ Sponsor advertisement saved. Each user receives a 20-minute pass after the sponsored message.")

    async def sponsor_off(self,message: Message):
        if message.from_user.id != self.config.admin_id:
            return
        self.db.set_setting("sponsor_text","")
        self.config = replace(self.config,sponsor_text="")
        await message.answer("✅ Direct sponsor ads disabled.")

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
        if action == "sponsor:open" or action.startswith("sponsor:claim:"):
            if not self.config.sponsor_enabled:
                return
            if not await self.require_member(query,bot,lang):
                return
            if self.ad_seconds(uid) > 0 or uid == self.config.admin_id:
                content,kb = self.ad_menu(lang,uid)
                return await self.show(query,content,kb)
            if action.startswith("sponsor:claim:"):
                result = self.db.claim_sponsor(action.split(":",2)[2],uid)
                if result == "done":
                    content,kb = self.ad_menu(lang,uid)
                    return await self.show(query,t(lang,"sponsor_done")+"\n\n"+content,kb)
                if result == "wait":
                    return await query.message.answer(t(lang,"sponsor_wait"))
            nonce = self.db.sponsor_attempt(uid)
            rows = []
            url = urlsplit(self.config.sponsor_url)
            if url.scheme == "https" and url.hostname and not url.username and not url.password:
                rows.append([Button(text=t(lang,"sponsor_link"),url=self.config.sponsor_url)])
            rows.append([button(t(lang,"sponsor_claim"),"sponsor:claim:"+nonce,primary=True)])
            rows.append([button(t(lang,"back"),"menu")])
            content = header(lang,t(lang,"sponsor_title")+"\n\n"+escape(self.config.sponsor_text)+"\n\n"+t(lang,"sponsor_instruction"))
            return await self.show(query,content,keyboard(*rows))
        if action == "support:open":
            return await self.open_support(query, uid, lang)
        if action == "support:cancel":
            self.support_waiting.pop(uid, None)
            return await self.open_menu(query, user)
        if action == "ads":
            if await self.require_member(query, bot, lang):
                content, kb = self.ad_menu(lang, uid)
                return await self.show(query,content,kb)
            return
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
        if not self.can_convert(uid):
            content, kb = self.ad_menu(lang,uid)
            return await message.answer(content,reply_markup=kb)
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
        uid = message.from_user.id
        lang = self.db.touch(uid)["lang"]
        if message.text and self.support_waiting.get(uid,0) > time.monotonic():
            return await self.send_support(message, bot, uid, lang, message.text.strip())
        if await self.require_member(message, bot, lang):
            await message.answer(t(lang,"send_audio") + "\n\n" + t(lang,"support_hint"),
                reply_markup=menu_keyboard(lang,uid == self.config.admin_id,self.config.ads_enabled))

async def configure_commands(bot: Bot, config: Config):
    commands = [
        BotCommand(command="start", description="Start VoiceChanger Pro"),
        BotCommand(command="menu", description="Open voice studio"),
        BotCommand(command="language", description="Change language"),
        BotCommand(command="help", description="How to use"),
        BotCommand(command="privacy", description="Privacy and stored data"),
        BotCommand(command="support", description="Contact admin (your choice)"),
        BotCommand(command="ads", description="Check your 20-minute studio pass"),
        BotCommand(command="delete_my_data", description="Delete stored database data"),
    ]
    await bot.set_my_commands(commands)
    try:
        await bot.set_my_commands(
            [*commands, BotCommand(command="admin", description="Admin dashboard"), BotCommand(command="sponsor", description="Set direct sponsored message"), BotCommand(command="sponsoroff", description="Disable direct sponsor ads")],
            scope=BotCommandScopeChat(chat_id=config.admin_id),
        )
    except TelegramAPIError:
        LOG.warning("Admin must start the bot to enable their private command menu.")

def valid_tg_user(init_data: str, token: str, max_age: int = 3600) -> int:
    """Verify Telegram Mini App HMAC and reject stale/replayed authentication."""
    if not isinstance(init_data,str) or not 0 < len(init_data) <= 8192:
        raise ValueError("invalid initData")
    pairs = parse_qsl(init_data,keep_blank_values=True,strict_parsing=True,max_num_fields=32)
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate fields")
    signature = data.pop("hash","")
    check_string = "\n".join(f"{k}={v}" for k,v in sorted(data.items()))
    key = hmac.new(b"WebAppData",token.encode(),hashlib.sha256).digest()
    expected = hmac.new(key,check_string.encode(),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature,expected):
        raise ValueError("invalid signature")
    age = int(time.time()) - int(data["auth_date"])
    if not -30 <= age <= max_age:
        raise ValueError("expired authentication")
    uid = json.loads(data["user"])["id"]
    if isinstance(uid,bool) or not isinstance(uid,int) or not 0 < uid < 2**53:
        raise ValueError("invalid user")
    return uid

AD_PAGE = r"""<!doctype html>
<html lang="__LANG__" dir="__DIR__">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="referrer" content="no-referrer">
<title>VoiceChanger Pro | Studio Pass</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{color-scheme:dark;--blue:#6f9cff;--ink:#0d1423;--card:#192338;--muted:#a9b6ce}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 50% 0%,#253b65,#0d1423 65%);color:#f3f7ff;font:16px system-ui,sans-serif;min-height:100vh;padding:24px 18px}
main{max-width:440px;margin:auto}header{font-size:12px;font-weight:800;letter-spacing:.16em;color:#95b6ff;margin:10px 0 30px;text-align:center}
.card{background:linear-gradient(165deg,#23314a,#151f32);border:1px solid #354760;padding:28px 23px;border-radius:28px;text-align:center;box-shadow:0 24px 60px #0004}
.orb{display:grid;place-items:center;width:104px;height:104px;margin:0 auto 18px;border-radius:50%;background:#2f4778;border:1px solid #799df8;box-shadow:0 0 30px #5994ff30;font-size:46px}
.badge{display:inline-block;font-size:11px;color:#abd2ff;border-radius:30px;background:#304567;padding:7px 13px;font-weight:800;letter-spacing:.08em}h1{font-size:29px;line-height:1.2;margin:14px 0}p{color:var(--muted);line-height:1.65}
.timer{font-size:46px;font-variant-numeric:tabular-nums;letter-spacing:.03em;font-weight:800;margin:20px 0;color:#d9e7ff}
button{width:100%;padding:16px;border-radius:15px;border:0;background:#75a1ff;color:#09162b;font:inherit;font-weight:850;cursor:pointer;min-height:55px}
button:disabled{opacity:.55;cursor:default}button.secondary{background:#293952;color:#d5e4ff;margin-top:10px}
.status{min-height:60px;font-size:14px;padding:10px 0 0;color:#bcd2ff;line-height:1.55}
small{display:block;color:#95a4bd;line-height:1.6;text-align:center;padding:18px 5px}
</style></head>
<body><main>
<header>🎙 VOICE CHANGER | PRO</header>
<section class="card">
<div class="orb" aria-hidden="true">🎧</div><div class="badge">STUDIO PASS</div>
<h1 id="title"></h1><p id="desc"></p><div id="timer" class="timer">20:00</div>
<button id="watch"></button><button id="close" class="secondary"></button>
<div class="status" id="status" role="status" aria-live="polite"></div></section>
<small id="privacy"></small>
</main>
<script>
"use strict";
const lang=__LANG_JSON__, zone=__ZONE_JSON__, sdk=__SDK_JSON__;
const strings={
ku:{title:"٢٠ خولەک ستودیۆی Pro",desc:"ڕێکلامێکی پشتڕاستکراو ببینە و هەموو کاریگەرییەکانی دەنگ بکەرەوە.",watch:"▶ بینینی ڕێکلام",close:"گەڕانەوە بۆ بۆت",privacy:"ڕێکلام بە Monetag پیشان دەدرێت. پاداشت تەنیا پاش پشتڕاستکردنەوە دەدرێت. پێویست ناکات کلیک لە ڕێکلام بکەیت.",open:"لە ناو تێلەگرام ئەم پەڕەیە بکەرەوە.",loading:"چاوەڕێی بارکردنی ڕێکلام بکە...",verifying:"چاوەڕێی پشتڕاستکردنەوە...",success:"✅ ٢٠ خولەک بەکارهێنان چالاکە!",error:"ڕێکلام ئێستا بەردەست نییە یان پشتڕاست نەکراوە؛ دواتر هەوڵ بدە.",blocked:"تکایە سەرەتا بەشداری هەردوو چەناڵ بکە.",pending:"پشتڕاستکردنەوە هێشتا تەواو نییە؛ دەتوانیت لە بۆت پشکنین بکەیت."},
ar:{title:"20 دقيقة في استوديو Pro",desc:"شاهد إعلاناً مؤكداً لفتح جميع المؤثرات الصوتية.",watch:"▶ شاهد الإعلان",close:"العودة للبوت",privacy:"الإعلانات من Monetag. تمنح المكافأة بعد التحقق فقط. لا يلزم النقر على الإعلان.",open:"افتح الصفحة في تيليجرام.",loading:"جارٍ تحميل الإعلان...",verifying:"جارٍ التحقق...",success:"✅ تم تفعيل 20 دقيقة!",error:"الإعلان غير متاح أو غير مؤكد، حاول لاحقاً.",blocked:"اشترك أولاً في القناتين.",pending:"لم يكتمل التأكيد، تحقق من البوت."},
en:{title:"20 minutes of Pro studio",desc:"Watch a verified reward ad and unlock all voice effects.",watch:"▶ Watch reward ad",close:"Return to bot",privacy:"Ads are provided by Monetag. Rewards require provider confirmation. Clicking an advertisement is not required.",open:"Open this page inside Telegram.",loading:"Loading an ad…",verifying:"Waiting for provider confirmation…",success:"✅ Your 20-minute pass is active!",error:"Ad unavailable or unverified. Please try again later.",blocked:"Join both required channels first.",pending:"Confirmation is still pending. Check your pass in the bot."}
};
const tr=strings[lang]||strings.en, $=id=>document.getElementById(id);
for (const id of ["title","desc","watch","close","privacy"]) $(id).textContent=tr[id];
const tg=window.Telegram?.WebApp;
let activeUntil=0, sdkPromise=null, busy=false;
function status(text){$("status").textContent=text}
if(tg){tg.ready();tg.expand()}
$("close").onclick=()=>tg?.close();
function render(){let n=Math.max(0,activeUntil-Math.floor(Date.now()/1000));$("timer").textContent=n?String(Math.floor(n/60)).padStart(2,"0")+":"+String(n%60).padStart(2,"0"):"20:00";$("watch").disabled=busy||n>0||!tg?.initData}
setInterval(render,1000);render();
async function api(path){
const res=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({initData:tg.initData}),cache:"no-store"});
if(!res.ok)throw Error(res.status===403?"blocked":"error");return res.json()
}
async function refresh(){const d=await api("/api/ad/status");activeUntil=d.until||0;render();return activeUntil>Math.floor(Date.now()/1000)}
function loadSDK(){
 if(sdkPromise)return sdkPromise;
 sdkPromise=new Promise((resolve,reject)=>{
 const el=document.createElement("script");el.src=sdk;el.dataset.zone=zone;el.dataset.sdk="show_"+zone;el.async=true;
 el.onload=()=>typeof window["show_"+zone]==="function"?resolve():reject(Error("error"));
 el.onerror=()=>{el.remove();reject(Error("error"))};document.head.append(el);
 }).catch(e=>{sdkPromise=null;throw e});return sdkPromise;
}
if(!tg?.initData){status(tr.open)}else{refresh().then(v=>{if(v)status(tr.success)}).catch(()=>status(tr.error))}
$("watch").onclick=async()=>{
 if(busy||!tg?.initData)return;busy=true;render();
 try{
  if(await refresh()){status(tr.success);return}
  status(tr.loading);await loadSDK();
  const d=await api("/api/ad/start");
  if(d.until){activeUntil=d.until;status(tr.success);return}
  let adError=false;
  try{await window["show_"+zone]({ymid:d.ymid,requestVar:"voice_pass"})}catch(e){adError=true}
  // The SDK result is deliberately not accepted as a reward. Poll our server for the provider postback.
  status(tr.verifying);
  for(let i=0;i<12;i++){if(await refresh()){status(tr.success);return}if(adError && i>=2)break;await new Promise(r=>setTimeout(r,1800))}
  status(adError?tr.error:tr.pending)
 }catch(e){status(e.message==="blocked"?tr.blocked:tr.error)}
 finally{busy=false;render()}
};
</script></body></html>
"""

def configure_ad_routes(app, studio, bot):
    config, db = studio.config, studio.db
    async def page(request):
        lang = request.query.get("lang","ku")
        if lang not in LANGS:
            lang = "ku"
        # Values are JSON-encoded and '<' escaped to avoid script-context injection.
        def js(value):
            return json.dumps(value).replace("<","\\u003c")
        content = AD_PAGE.replace("__LANG__",lang).replace("__DIR__","rtl" if lang!="en" else "ltr").replace(
            "__LANG_JSON__",js(lang)).replace("__ZONE_JSON__",js(config.monetag_zone)).replace("__SDK_JSON__",js(config.monetag_sdk_url))
        return web.Response(text=content,content_type="text/html",headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})

    async def authenticated_user(request):
        try:
            if request.content_length and request.content_length > 12288:
                raise ValueError("body too large")
            fields = await request.json()
            uid = valid_tg_user(fields["initData"],config.token)
            if not db.db.execute("SELECT 1 FROM users WHERE user_id=?",(uid,)).fetchone():
                raise ValueError("not registered")
            return uid
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
            raise web.HTTPUnauthorized()

    async def ad_status(request):
        uid = await authenticated_user(request)
        return web.json_response({"until":db.active_until(uid)},headers={"Cache-Control":"no-store"})

    async def ad_start(request):
        uid = await authenticated_user(request)
        if not (await check_subscriptions(bot,uid)).allowed:
            raise web.HTTPForbidden()
        try:
            ymid = db.ad_attempt(uid)
        except ValueError:
            raise web.HTTPTooManyRequests()
        return web.json_response({"ymid":ymid} if ymid else {"until":db.active_until(uid)},headers={"Cache-Control":"no-store"})

    async def postback(request):
        args = request.query
        if not hmac.compare_digest(args.get("secret","").encode(),config.postback_secret.encode()):
            raise web.HTTPForbidden()
        if args.get("zone_id") != config.monetag_zone:
            raise web.HTTPForbidden()
        if args.get("sub_zone_id") != config.monetag_zone or args.get("request_var") != "voice_pass":
            return web.Response(text="ignored")
        if args.get("event_type") not in ("click","impression") or args.get("reward_event_type") != "valued":
            return web.Response(text="ignored")
        ymid = args.get("ymid","")
        if not ymid.startswith("m-") or len(ymid)>64:
            raise web.HTTPBadRequest()
        db.reward_ad(ymid,args.get("telegram_id",""))
        # Always acknowledge duplicates; Monetag will retry non-200 responses.
        return web.Response(text="OK")

    app.router.add_get("/ads",page)
    app.router.add_post("/api/ad/start",ad_start)
    app.router.add_post("/api/ad/status",ad_status)
    app.router.add_get("/postback",postback)


async def start_render_health_server(studio=None, bot=None):
    """Render Web Services need an HTTP listener; a worker needs no port."""
    port = os.getenv("PORT")
    if not port:
        return None

    async def health(request):
        return web.Response(text="VoiceChanger Pro is running", content_type="text/plain")

    app = web.Application(client_max_size=16384)
    app.router.add_get("/", health)
    app.router.add_get("/healthz", health)
    if studio is not None and studio.config.monetag_enabled:
        configure_ad_routes(app, studio, bot)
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
        health_runner = await start_render_health_server(studio, bot)
        if config.monetag_enabled and health_runner is None:
            raise RuntimeError("Monetag requires a public HTTPS Web Service and PORT.")
        LOG.info("Ads: %s", "direct sponsor" if studio.config.sponsor_enabled else "Monetag" if config.monetag_enabled else "not configured; free mode")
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
