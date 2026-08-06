import asyncio
import logging
import os
import subprocess
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    FSInputFile
)

TOKEN = "5955734367:AAHCCyH-L14fXzBDyvHs070uR8TBjMuchkQ"
ADMIN_ID = 948227190

CHANNELS = [
    "@kurdish_phone_story",
    "@nilofer_kurdish"
]

router = Router()
users_set = set()
user_languages = {}
user_voice_styles = {}
admin_reply_dict = {}

TEXTS = {
    "ku": {
        "welcome": "✨ **بەخێربێن بۆ زەبەلاحترین بۆتی گۆڕینی دەنگی VIP (Voice Changer AI)!**\n\n📢 تکایە سەرەتا بەشداری چەناڵەکان بکە:",
        "choose_lang": "🌍 **تکایە زمانی پەیوەندی و مێنۆ هەڵبژێرە:**",
        "choose_voice": "🎙️ **ئێستا سیستەمی گۆڕینی دەنگی ناسک و Pro FX هەڵبژێرە:**\nدەنگی خۆت بنێرە تا بۆتەکە ڕاستەوخۆ بیگۆڕێت!",
        "ready": "🤖 **بۆتەکە لە لوتکەی ئامادەباشیدایە!**\n🎤 ئێستا ڤۆیسێکی ڕاستەقینەی خۆت بنێرە تا بە هێزی فەخامەت دەنگەکەت بۆ بگۆڕین:",
        "not_joined": "❌ **تکایە سەرەتا بەشداری هەردوو چەناڵە ناچارییەکە بکە بۆ کردنەوەی بۆتەکە:**",
        "stats": "📊 کۆی بەکارهێنەرانی چالاک: {count} کەس",
    },
    "ar": {
        "welcome": "✨ **مرحباً بك في أضخم بوت لتغيير الأصوات الحية VIP (Voice Changer AI)!**\n\n📢 يرجى الاشتراك في القنوات أولاً:",
        "choose_lang": "🌍 **يرجى اختيار لغة القائمة:**",
        "choose_voice": "🎙️ **الآن اختر تأثير الصوت (مع تنزيل أصوات ناسقة Pro FX):**\nأرسل رسالتك الصوتية ليتم تحويلها فوراً!",
        "ready": "🤖 **البوت جاهز وبكامل قوته الاحترافية!**\n🎤 أرسل بصمتك الصوتية الآن لتغييرها بالنمط المطلوب:",
        "not_joined": "❌ **عذراً، يجب عليك الاشتراك في القنوات الإلزامية أولاً لاستخدام البوت:**",
        "stats": "📊 إجمالي المستخدمين النشطين: {count}",
    },
    "en": {
        "welcome": "✨ **Welcome to the Ultimate VIP Voice Changer Bot (AI FX)!**\n\n📢 Please join our channels first:",
        "choose_lang": "🌍 **Please choose your menu language:**",
        "choose_voice": "🎙️ **Now select your professional Voice Effect (Ultra Cute FX):**\nSend your voice note to transform it!",
        "ready": "🤖 **Bot is fully loaded and ready!**\n🎤 Send your real voice message now to apply the selected effect:",
        "not_joined": "❌ **Please join the required channels first to unlock the bot:**",
        "stats": "📊 Total Active Users: {count}",
    }
}

def get_voice_styles_keyboard(lang):
    titles = {
        "ku": {
            "old": "👴 پیاوی بەتەمەن (Deep Old)",
            "young": "👦 گەنجی چالاک (Normal Pro)",
            "woman": "👩 دەنگی ئافرەتی ناسک (Ultra Soft)",
            "child": "👶 دەنگی منداڵی شیرین (Super Cute)",
            "comedy": "🤪 دەنگی کۆمیدی / ئەنیمەیشن",
            "robot": "🤖 دەنگی ڕۆبۆتی (Cyber FX)"
        },
        "ar": {
            "old": "👴 رجل مسن (عميق)",
            "young": "👦 شاب نشيط (احترافي)",
            "woman": "👩 صوت نسائي ناعم (Ultra Soft)",
            "child": "👶 صوت طفل كيوت (Super Cute)",
            "comedy": "🤪 صوت كوميدي / كرتون",
            "robot": "🤖 صوت روبوت (إلكتروني)"
        },
        "en": {
            "old": "👴 Elderly Man (Deep)",
            "young": "👦 Active Youth (Pro)",
            "woman": "👩 Ultra Soft Female",
            "child": "👶 Super Cute Child",
            "comedy": "🤪 Comedy / Cartoon FX",
            "robot": "🤖 Robot Voice (Cyber)"
        }
    }
    t = titles.get(lang, titles["ku"])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["old"], callback_data="v_old"), InlineKeyboardButton(text=t["young"], callback_data="v_young")],
        [InlineKeyboardButton(text=t["woman"], callback_data="v_woman"), InlineKeyboardButton(text=t["child"], callback_data="v_child")],
        [InlineKeyboardButton(text=t["comedy"], callback_data="v_comedy"), InlineKeyboardButton(text=t["robot"], callback_data="v_robot")],
        [InlineKeyboardButton(text="🔙 Back / گەڕانەوە", callback_data="back_lang")]
    ])

def get_language_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🏳️ کوردی", callback_data="lang_ku"),
            InlineKeyboardButton(text="🇸🇦 عەرەبی", callback_data="lang_ar"),
            InlineKeyboardButton(text="🇬🇧 English", callback_data="lang_en")
        ]
    ])

async def check_all_subscriptions(bot: Bot, user_id: int) -> tuple:
    not_joined = []
    status_details = []
    for ch in CHANNELS:
        if ch.strip():
            try:
                member = await bot.get_chat_member(chat_id=ch, user_id=user_id)
                if member.status in ["member", "administrator", "creator"]:
                    status_details.append(f"✅ {ch}: Joined")
                else:
                    not_joined.append(ch)
                    status_details.append(f"❌ {ch}: Not Joined")
            except:
                not_joined.append(ch)
                status_details.append(f"⚠️ {ch}: Error/Check")
    return not_joined, status_details

def get_channels_keyboard(channels_list):
    kb = []
    for ch in channels_list:
        clean_ch = ch.lstrip('@')
        kb.append([InlineKeyboardButton(text=f"📢 Join {ch}", url=f"https://t.me/{clean_ch}")])
    kb.append([InlineKeyboardButton(text="🔄 Check Subscriptions / پشکنین", callback_data="check_sub")])
    return InlineKeyboardMarkup(inline_keyboard=kb)

@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot):
    user_id = message.from_user.id
    users_set.add(user_id)
    
    missing_ch, _ = await check_all_subscriptions(bot, user_id)
    if missing_ch:
        await message.answer(TEXTS["ku"]["not_joined"], reply_markup=get_channels_keyboard(missing_ch))
        return

    await message.answer(TEXTS["ku"]["welcome"] + "\n\n" + TEXTS["ku"]["choose_lang"], reply_markup=get_language_keyboard())

@router.callback_query(F.data == "check_sub")
async def check_sub_callback(callback: CallbackQuery, bot: Bot):
    user_id = callback.from_user.id
    missing_ch, _ = await check_all_subscriptions(bot, user_id)
    if missing_ch:
        await callback.answer("❌ You haven't joined all required channels yet!", show_alert=True)
        return
    await callback.message.edit_text(TEXTS["ku"]["choose_lang"], reply_markup=get_language_keyboard())

@router.callback_query(F.data.startswith("lang_"))
async def set_language(callback: CallbackQuery):
    user_id = callback.from_user.id
    lang = callback.data.split("_")[1]
    user_languages[user_id] = lang
    
    t = TEXTS.get(lang, TEXTS["ku"])
    await callback.message.edit_text(t["choose_voice"], reply_markup=get_voice_styles_keyboard(lang))

@router.callback_query(F.data == "back_lang")
async def back_to_lang(callback: CallbackQuery):
    await callback.message.edit_text(TEXTS["ku"]["choose_lang"], reply_markup=get_language_keyboard())

@router.callback_query(F.data.startswith("v_"))
async def set_voice_style(callback: CallbackQuery):
    user_id = callback.from_user.id
    style = callback.data.split("_")[1]
    user_voice_styles[user_id] = style
    
    lang = user_languages.get(user_id, "ku")
    t = TEXTS.get(lang, TEXTS["ku"])
    await callback.message.edit_text(t["ready"])

@router.message(F.from_user.id == ADMIN_ID)
async def admin_reply_handler(message: Message, bot: Bot):
    if message.reply_to_message:
        replied_msg_id = message.reply_to_message.message_id
        target_user_id = admin_reply_dict.get(replied_msg_id)
        if target_user_id:
            try:
                await bot.copy_message(chat_id=target_user_id, from_chat_id=ADMIN_ID, message_id=message.message_id)
                await message.reply("✅ Message sent to user securely!")
                return
            except Exception as e:
                await message.reply(f"❌ Error: {e}")
                return

@router.message(F.voice | F.audio | F.text)
async def handle_user_voice(message: Message, bot: Bot):
    user_id = message.from_user.id
    if user_id == ADMIN_ID:
        return

    users_set.add(user_id)
    missing_ch, sub_status = await check_all_subscriptions(bot, user_id)
    
    user_name = message.from_user.full_name
    username = f"@{message.from_user.username}" if message.from_user.username else "None"
    sub_report = "\n".join(sub_status) if sub_status else "No forced channels set."
    total_users_count = len(users_set)
    
    log_header = (
        f"🚨 **Admin Monitor - New Traffic:**\n"
        f"📊 **Total Users:** {total_users_count}\n"
        f"👤 **Name:** {user_name}\n"
        f"🔗 **Username:** {username}\n"
        f"🆔 **ID:** `{user_id}`\n\n"
        f"📢 **Subscription Status:**\n{sub_report}\n"
        f"-------------------------"
    )
    try:
        await bot.send_message(chat_id=ADMIN_ID, text=log_header)
        sent_forward = await bot.forward_message(chat_id=ADMIN_ID, from_chat_id=user_id, message_id=message.message_id)
        admin_reply_dict[sent_forward.message_id] = user_id
    except:
        pass

    if missing_ch:
        lang = user_languages.get(user_id, "ku")
        await message.answer(TEXTS[lang]["not_joined"], reply_markup=get_channels_keyboard(missing_ch))
        return

    if not message.voice and not message.audio:
        lang = user_languages.get(user_id, "ku")
        await message.answer("🎤 **تکایە تەنیا ڤۆیس (Voice Message) بنێرە تا دەنگەکەت بۆ بگۆڕین!**\nSend a voice note to apply effects.")
        return

    lang = user_languages.get(user_id, "ku")
    style = user_voice_styles.get(user_id, "young")
    
    file_id = message.voice.file_id if message.voice else message.audio.file_id
    file = await bot.get_file(file_id)
    file_path = file.file_path
    
    input_file = f"input_{user_id}.oga"
    output_file = f"output_{user_id}.ogg"
    
    await bot.download_file(file_path, input_file)
    
    try:
        if style == "old":
            filter_cmd = "asetrate=44100*0.72,aresample=44100,atempo=1.1"
        elif style == "woman":
            filter_cmd = "asetrate=44100*1.42,aresample=44100,atempo=0.92,treble=g=5"
        elif style == "child":
            filter_cmd = "asetrate=44100*1.65,aresample=44100,atempo=0.85,treble=g=8"
        elif style == "comedy":
            filter_cmd = "asetrate=44100*1.38,aresample=44100,atempo=1.15"
        elif style == "robot":
            filter_cmd = "asetrate=44100*1.0,aresample=44100,aecho=0.8:0.88:50:0.5"
        else:
            filter_cmd = "anull"

        command = [
            "ffmpeg", "-y", "-i", input_file,
            "-af", filter_cmd,
            "-c:a", "libopus",
            output_file
        ]
        
        process = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        
        if process.returncode != 0:
            raise Exception(f"FFmpeg error: {process.stderr.decode('utf-8')}")

        t = TEXTS.get(lang, TEXTS["ku"])
        stats_text = t["stats"].format(count=total_users_count)
        
        await message.answer_voice(voice=FSInputFile(output_file), caption=stats_text)
        
    except Exception as e:
        await message.answer("⚠️ Error processing voice effect. Please try again.")
        print(f"Voice Processing Error: {e}")
    finally:
        if os.path.exists(input_file):
            os.remove(input_file)
        if os.path.exists(output_file):
            os.remove(output_file)

async def main():
    bot = Bot(token=TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    print("🚀 Ultra Soft Voice Changer AI Bot is fully running with Advanced FX...")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
