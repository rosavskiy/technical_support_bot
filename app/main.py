import asyncio
import secrets
import json
from datetime import datetime
import logging
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    Update,
    BotCommand,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CallbackQuery,
    BotCommandScopeDefault,
    BotCommandScopeChat,
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums.parse_mode import ParseMode
from aiohttp import web

from app.config import config
from app.storage import storage

# В памяти маппинг активной переписки: client_user_id <-> agent_user_id
# для быстрых направленных пересылок; авторитет — БД.
active_pairs: dict[int, int] = {}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("support-bot")

async def ensure_init():
    await storage.init()

async def generate_token() -> str:
    # 16-байтовый hex токен
    return secrets.token_urlsafe(12)

async def pick_default_agent_id(bot: Bot) -> Optional[int]:
    # Сначала выбираем из явных ID
    if config.allowed_agent_ids:
        try:
            return min(config.allowed_agent_ids)
        except Exception:
            return None
    # Если ID нет, попробуем разрешить username из конфигурации через API
    if config.allowed_agent_usernames:
        for uname in config.allowed_agent_usernames:
            try:
                # get_chat принимает '@username' or username
                chat = await bot.get_chat(f"@{uname}")
                if chat and getattr(chat, 'id', None):
                    return int(chat.id)
            except Exception as e:
                logger.debug("Could not resolve username %s: %s", uname, e)
    return None

async def handle_start(message: Message):
    text = (message.text or "").strip()
    # Любой старт от пользователя (не агента) — открываем сессию, без deep-link
    parts = text.split(maxsplit=1)
    args = parts[1] if len(parts) > 1 else ""
    # Если агент — показываем помощь, даже без токена
    if is_agent(message):
        # Настроим расширенное меню команд для агента в этом чате
        await ensure_agent_commands_for_user(message.bot, message.from_user.id)
        await cmd_help(message)
        return
    # Разрешаем старт без ссылки: создаём сессию и назначаем дефолтного агента
    token = await generate_token()
    default_agent = await pick_default_agent_id(message.bot)
    # Если не удалось найти numeric id, попробуем резолвить имена агентов через API прямо здесь
    if default_agent is None and config.allowed_agent_usernames:
        for au in config.allowed_agent_usernames:
            try:
                chat = await message.bot.get_chat(f"@{au}")
                if chat and getattr(chat, 'id', None):
                    default_agent = int(chat.id)
                    break
            except Exception as e:
                logger.debug("Failed to resolve agent username %s: %s", au, e)
    await storage.add_token(token, reserved_agent_id=default_agent)
    session_id = await storage.create_session(token, message.from_user.id)
    # Если есть агент — прикрепим и настроим маршрутизацию
    if default_agent is not None:
        await storage.attach_agent(session_id, default_agent)
        active_pairs[message.from_user.id] = default_agent
        active_pairs[default_agent] = message.from_user.id
        # Выберем активную сессию, если у агента ещё не выбрана
        selected = await storage.get_active_selected_session_for_agent(default_agent)
        if not selected:
            await storage.set_active_session_for_agent(default_agent, session_id)
        # Уведомим агента о новой сессии
        uname = (message.from_user.username or "").lower()
        caption = f"Новая сессия #{session_id} от клиента {message.from_user.id}"
        if uname:
            caption += f" (@{uname})"
        try:
            await message.bot.send_message(default_agent, caption)
        except Exception as e:
            logger.warning("Failed to notify agent %s: %s", default_agent, e)
    else:
        # Попытаться уведомить агентов по username, если numeric id не резолвится
        if config.allowed_agent_usernames:
            caption = f"Новая сессия #{session_id} от клиента {message.from_user.id}"
            uname0 = (message.from_user.username or "").lower()
            if uname0:
                caption += f" (@{uname0})"
            for au in config.allowed_agent_usernames:
                try:
                    await message.bot.send_message(f"@{au}", caption)
                except Exception as e:
                    logger.debug("Notify by username failed for %s: %s", au, e)
    await message.answer("Здравствуйте! Вы находитесь в главном меню техподдержки!")
    # Запустим сбор контактных данных
    uname = (message.from_user.username or "").lower() or None
    tg_name = (getattr(message.from_user, "full_name", None) or message.from_user.first_name or "").strip() or None
    await storage.upsert_session_meta(
        session_id,
        tg_username=uname,
        tg_name=tg_name,
        onboarding_stage="expect_name",
    )
    await message.answer(
        "Пожалуйста, представьтесь: как к вам обращаться? Затем укажите удобный контакт (телефон / email / @ник)."
    )
    return

    # Deep-link не поддерживается, блок кода удалён намеренно

async def forward_from_client(message: Message):
    client_id = message.from_user.id
    agent_id: Optional[int] = active_pairs.get(client_id)
    if not agent_id:
        # Попробуем восстановить из БД
        s = await storage.get_active_session_by_client(client_id)
        if s and s.agent_user_id:
            active_pairs[client_id] = s.agent_user_id
            active_pairs[s.agent_user_id] = client_id
            agent_id = s.agent_user_id
        else:
            return
    # Копируем сообщение агенту, сохраняя тип (фото, документ и т.д.)
    try:
        sent = await message.copy_to(agent_id)
        # Логируем в БД
        s = await storage.get_active_session_by_client(client_id)
        if s:
            await storage.save_message(
                session_id=s.id,
                sender_role="client",
                tg_message_id=message.message_id,
                content_type=message.content_type.value if hasattr(message.content_type, 'value') else str(message.content_type),
                text=message.text or message.caption,
                file_id=extract_file_id(message),
            )
    except Exception as e:
        logger.exception("forward_from_client failed: %s", e)

async def forward_from_agent(message: Message):
    agent_id = message.from_user.id
    client_id: Optional[int] = active_pairs.get(agent_id)
    if not client_id:
        # Для мультисессий используем выбранную активную сессию агента
        s = await storage.get_active_selected_session_for_agent(agent_id)
        if s and s.client_user_id:
            active_pairs[agent_id] = s.client_user_id
            active_pairs[s.client_user_id] = agent_id
            client_id = s.client_user_id
        else:
            await message.answer("Нет активной сессии. Откройте /sessions и выберите 'Сделать активной'.")
            return
    try:
        sent = await message.copy_to(client_id)
        # Логируем в БД (в выбранную активную сессию)
        s = await storage.get_active_selected_session_for_agent(agent_id)
        if s:
            await storage.save_message(
                session_id=s.id,
                sender_role="agent",
                tg_message_id=message.message_id,
                content_type=message.content_type.value if hasattr(message.content_type, 'value') else str(message.content_type),
                text=message.text or message.caption,
                file_id=extract_file_id(message),
            )
    except Exception as e:
        logger.exception("forward_from_agent failed: %s", e)

# Удалено: функционал генерации персональных ссылок больше не используется

async def cmd_close(message: Message):
    if not is_agent(message):
        await reply_not_agent(message)
        return
    s = await storage.get_active_selected_session_for_agent(message.from_user.id)
    if not s:
        await message.answer("Нет активной сессии. Откройте /sessions и выберите 'Сделать активной'.")
        return
    await storage.close_session(s.id)
    # Снимаем привязки в памяти
    client_id = s.client_user_id
    agent_id = message.from_user.id
    active_pairs.pop(client_id, None)
    active_pairs.pop(agent_id, None)
    await message.answer("Сессия закрыта.")

async def cmd_who(message: Message):
    if not is_agent(message):
        await reply_not_agent(message)
        return
    s = await storage.get_active_selected_session_for_agent(message.from_user.id)
    if not s:
        await message.answer("Нет активной сессии. Откройте /sessions и выберите 'Сделать активной'.")
        return
    meta = await storage.get_session_meta(s.id)
    uname = meta.get("tg_username") if meta else None
    tg_name = meta.get("tg_name") if meta else None
    contact_name = meta.get("contact_name") if meta else None
    contact_info = meta.get("contact_info") if meta else None
    parts = [f"ID: <code>{s.client_user_id}</code>"]
    if uname:
        parts.append(f"Username: @{escape_html(uname)}")
    if tg_name:
        parts.append(f"Имя в Telegram: {escape_html(tg_name)}")
    if contact_name:
        parts.append(f"Контактное имя: {escape_html(contact_name)}")
    if contact_info:
        parts.append(f"Доп. связь: {escape_html(contact_info)}")
    await message.answer("Клиент:\n" + "\n".join(parts))

async def cmd_help(message: Message):
    if not is_agent(message):
        await reply_not_agent(message)
        return
    await message.answer(
        "/who — показать текущего клиента\n"
        "/close — закрыть активную сессию\n"
        "/export — экспорт переписки текущей сессии в JSON\n"
        "/sessions — список сессий и выбор активной\n"
    )

async def cmd_export(message: Message):
    if not is_agent(message):
        return
    # Экспорт для выбранной активной сессии агента
    s = await storage.get_active_selected_session_for_agent(message.from_user.id)
    if not s:
        await message.answer("Нет активной сессии. Откройте /sessions и выберите 'Сделать активной'.")
        return
    data = await storage.export_session_messages(s.id)
    text = json.dumps({"session_id": s.id, "messages": data}, ensure_ascii=False, indent=2)
    if len(text) <= 3900:
        await message.answer(f"<pre>{escape_html(text)}</pre>", parse_mode="HTML")
    else:
        # Отправим как файл
        from io import BytesIO
        bio = BytesIO(text.encode("utf-8"))
        bio.name = f"session_{s.id}.json"
        await message.answer_document(bio, caption="Экспорт переписки")

async def on_message(message: Message):
    # Роутинг: если пишет разрешённый агент — шлём клиенту; иначе — считаем клиентом и шлём агенту
    # Игнорируем команды здесь, чтобы не слать их клиенту
    if (message.text or "").startswith("/"):
        # Обновим команды для агента в его чате (персональный scope)
        if is_agent(message):
            await ensure_agent_commands_for_user(message.bot, message.from_user.id)
        return
    if is_agent(message):
        # На всякий случай поднастроим команды при любой активности агента
        await ensure_agent_commands_for_user(message.bot, message.from_user.id)
        await forward_from_agent(message)
    else:
        # Убедимся, что у клиента есть активная сессия; если нет — создадим и уведомим агента
        s = await storage.get_active_session_by_client(message.from_user.id)
        if not s:
            token = await generate_token()
            default_agent = await pick_default_agent_id(message.bot)
            # Если не определился numeric id — попытка резолва по username
            if default_agent is None and config.allowed_agent_usernames:
                for au in config.allowed_agent_usernames:
                    try:
                        chat = await message.bot.get_chat(f"@{au}")
                        if chat and getattr(chat, 'id', None):
                            default_agent = int(chat.id)
                            break
                    except Exception as e:
                        logger.debug("Failed to resolve agent username %s: %s", au, e)
            await storage.add_token(token, reserved_agent_id=default_agent)
            session_id = await storage.create_session(token, message.from_user.id)
            if default_agent is not None:
                await storage.attach_agent(session_id, default_agent)
                active_pairs[message.from_user.id] = default_agent
                active_pairs[default_agent] = message.from_user.id
                selected = await storage.get_active_selected_session_for_agent(default_agent)
                if not selected:
                    await storage.set_active_session_for_agent(default_agent, session_id)
                # Уведомим агента о новой сессии
                uname = (message.from_user.username or "").lower()
                caption = f"Новая сессия #{session_id} от клиента {message.from_user.id}"
                if uname:
                    caption += f" (@{uname})"
                try:
                    await message.bot.send_message(default_agent, caption)
                except Exception as e:
                    logger.warning("Failed to notify agent %s: %s", default_agent, e)
            else:
                # Попробовать уведомить агентов по username
                if config.allowed_agent_usernames:
                    caption = f"Новая сессия #{session_id} от клиента {message.from_user.id}"
                    uname0 = (message.from_user.username or "").lower()
                    if uname0:
                        caption += f" (@{uname0})"
                    for au in config.allowed_agent_usernames:
                        try:
                            await message.bot.send_message(f"@{au}", caption)
                        except Exception as e:
                            logger.debug("Notify by username failed for %s: %s", au, e)
            # Сохраним базовую инфо и попросим контакты
            uname = (message.from_user.username or "").lower() or None
            tg_name = (getattr(message.from_user, "full_name", None) or message.from_user.first_name or "").strip() or None
            await storage.upsert_session_meta(
                session_id,
                tg_username=uname,
                tg_name=tg_name,
                onboarding_stage="expect_name",
            )
            await message.answer(
                "Здравствуйте! Мы открыли обращение и передали его в техподдержку.\n"
                "Пожалуйста, представьтесь: как к вам обращаться? Затем укажите удобный контакт (телефон / email / @ник)."
            )
            # Обновим ссылку на сессию для дальнейшей логики
            s = await storage.get_active_session_by_client(message.from_user.id)

        # Сбор контактных данных не блокирует пересылку сообщения агенту
        if s:
            meta = await storage.get_session_meta(s.id)
            stage = meta.get("onboarding_stage") if meta else None
            if stage == "expect_name":
                name = (message.text or message.caption or "").strip()
                if name:
                    await storage.upsert_session_meta(s.id, contact_name=name, onboarding_stage="expect_contact")
                    await message.answer("Спасибо! Теперь укажите дополнительный контакт (телефон / e-mail / @ник в Telegram).")
            elif stage == "expect_contact":
                info = (message.text or message.caption or "").strip()
                if info:
                    # ВАЖНО: явно сбрасываем стадию в NULL, чтобы не писать подсказку опять
                    await storage.upsert_session_meta(s.id, contact_info=info, onboarding_stage=None)
                    await message.answer("Принято! Сохранили контакты. Можете продолжать описание проблемы.")
        await forward_from_client(message)

def is_agent(message: Message) -> bool:
    uid_ok = message.from_user.id in config.allowed_agent_ids
    uname = (message.from_user.username or "").lower()
    uname_ok = uname in config.allowed_agent_usernames if uname else False
    return uid_ok or uname_ok

def extract_file_id(message: Message) -> Optional[str]:
    # Пытаемся достать file_id для медиа
    if message.document:
        return message.document.file_id
    if message.photo:
        return message.photo[-1].file_id
    if message.audio:
        return message.audio.file_id
    if message.voice:
        return message.voice.file_id
    if message.video:
        return message.video.file_id
    if message.sticker:
        return message.sticker.file_id
    if message.video_note:
        return message.video_note.file_id
    return None

def escape_html(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

async def main():
    if not config.bot_token:
        raise RuntimeError("BOT_TOKEN не задан в окружении")

    await ensure_init()

    bot = Bot(token=config.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()

    # Настроим меню команд бота
    await configure_bot_commands(bot)

    dp.message.register(handle_start, CommandStart())
    # Удалено: команда newlink больше не регистрируется
    dp.message.register(cmd_close, Command("close"))
    dp.message.register(cmd_who, Command("who"))
    dp.message.register(cmd_help, Command("help"))
    dp.message.register(cmd_export, Command("export"))
    dp.message.register(cmd_me, Command("me"))
    dp.message.register(cmd_menu, Command("menu"))
    dp.message.register(cmd_hidemenu, Command("hidemenu"))
    dp.message.register(cmd_sessions, Command("sessions"))
    dp.message.register(cmd_history, Command("history"))
    dp.callback_query.register(cb_set_active, F.data.startswith("set_active:"))
    dp.callback_query.register(cb_history_page, F.data.startswith("hist:"))

    # Пересылка любых сообщений (текст/медиа) — регистрируем последним, без фильтров
    dp.message.register(on_message)

    if config.use_webhook:
        # AIOHTTP web server for webhook
        app = web.Application()

        async def handle(request: web.Request):
            if config.webhook_secret:
                if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != config.webhook_secret:
                    return web.Response(status=401, text="unauthorized")
            data = await request.json()
            update = Update.model_validate(data)
            await dp.feed_update(bot, update)
            return web.Response(text="ok")

        path = config.webhook_path or "/webhook"
        app.router.add_post(path, handle)

        # Устанавливаем вебхук у Telegram (полный URL)
        url = config.webhook_url or ''
        if not url:
            # Если задан только домен (например через реверс-прокси), конечный URL будет домен + path
            logger.warning("WEBHOOK_URL не задан, используем path=%s; убедитесь, что прокси направляет запросы к этому пути", path)
        else:
            await bot.set_webhook(url=url, secret_token=(config.webhook_secret or None), drop_pending_updates=True)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host=config.web_host, port=config.web_port)
        logger.info("Starting webhook server on %s:%s path=%s", config.web_host, config.web_port, path)
        await site.start()
        # Блокируемся навсегда
        while True:
            await asyncio.sleep(3600)
    else:
        await dp.start_polling(bot)

def sessions_keyboard(sessions: list[tuple[int, int]]) -> InlineKeyboardMarkup:
    # sessions: list of (session_id, client_user_id)
    rows = []
    for sid, cuid in sessions:
        rows.append([InlineKeyboardButton(text=f"Клиент {cuid} — Сделать активной", callback_data=f"set_active:{sid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def cmd_sessions(message: Message):
    if not is_agent(message):
        await reply_not_agent(message)
        return
    lst = await storage.get_active_sessions_by_agent(message.from_user.id)
    if not lst:
        await message.answer("У вас нет активных сессий.")
        return
    data = [(s.id, s.client_user_id) for s in lst]
    kb = sessions_keyboard(data)
    await message.answer("Ваши активные сессии:", reply_markup=kb)

async def cb_set_active(query: CallbackQuery):
    agent_id = query.from_user.id
    # Проверяем права по пользователю, нажавшему кнопку (а не по автору сообщения)
    uid_ok = agent_id in config.allowed_agent_ids
    uname = (query.from_user.username or "").lower()
    uname_ok = uname in config.allowed_agent_usernames if uname else False
    if not (uid_ok or uname_ok):
        await query.answer("Нет прав", show_alert=True)
        return
    try:
        sid = int(query.data.split(":", 1)[1])
    except Exception:
        await query.answer("Некорректные данные", show_alert=True)
        return
    s = await storage.get_session_by_id(sid)
    if not s or s.agent_user_id != agent_id or s.closed_at is not None:
        await query.answer("Сессия недоступна", show_alert=True)
        return
    await storage.set_active_session_for_agent(agent_id, sid)
    # Обновим in-memory пары для быстрого роутинга
    active_pairs[agent_id] = s.client_user_id
    active_pairs[s.client_user_id] = agent_id
    await query.answer("Активная сессия переключена")
    await query.message.edit_text(f"Активная сессия: клиент {s.client_user_id}")
    # Покажем последние сообщения для контекста
    body, kb = await build_history_page(s.id, offset=0, page_size=15)
    if body:
        await query.message.answer(body, reply_markup=kb)

def agent_commands_list() -> list[BotCommand]:
    return [
        BotCommand(command="start", description="Начать"),
        BotCommand(command="who", description="Текущий клиент"),
        BotCommand(command="close", description="Закрыть сессию"),
        BotCommand(command="export", description="Экспорт истории"),
        BotCommand(command="history", description="История сессии"),
        BotCommand(command="sessions", description="Список/выбор сессии"),
        BotCommand(command="help", description="Помощь"),
        BotCommand(command="me", description="Мои данные"),
        BotCommand(command="menu", description="Показать клавиатуру"),
        BotCommand(command="hidemenu", description="Скрыть клавиатуру"),
    ]

def user_commands_list() -> list[BotCommand]:
    # Минимальный набор для клиентов, чтобы не светить агентские команды
    return [
        BotCommand(command="start", description="Начать"),
    ]

async def configure_bot_commands(bot: Bot):
    # По умолчанию — клиентское меню для всех
    await bot.set_my_commands(user_commands_list(), scope=BotCommandScopeDefault())

async def ensure_agent_commands_for_user(bot: Bot, user_id: int):
    try:
        await bot.set_my_commands(agent_commands_list(), scope=BotCommandScopeChat(chat_id=user_id))
    except Exception as e:
        logger.warning("Failed to set agent commands for %s: %s", user_id, e)

def build_agent_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="/who"), KeyboardButton(text="/sessions")],
            [KeyboardButton(text="/close"), KeyboardButton(text="/export")],
            [KeyboardButton(text="/history"), KeyboardButton(text="/help")],
            [KeyboardButton(text="/me"), KeyboardButton(text="/hidemenu")],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Команды агента",
    )

async def cmd_menu(message: Message):
    if not is_agent(message):
        await reply_not_agent(message)
        return
    await message.answer("Клавиатура команд включена.", reply_markup=build_agent_keyboard())

async def cmd_hidemenu(message: Message):
    await message.answer("Клавиатура скрыта.", reply_markup=ReplyKeyboardRemove())

async def reply_not_agent(message: Message):
    uname = (message.from_user.username or "").lower()
    await message.answer(
        "У вас нет прав агента.\n"
        f"ID: <code>{message.from_user.id}</code>\n"
        f"Username: <code>{uname or '—'}</code>\n"
        "Передайте эти данные администратору для добавления в .env (ALLOWED_AGENT_IDS/ALLOWED_AGENT_USERNAMES)."
    )

async def cmd_me(message: Message):
    uname = (message.from_user.username or "").lower()
    await message.answer(
        f"Ваш ID: <code>{message.from_user.id}</code>\n"
        f"Username: <code>{uname or '—'}</code>\n"
        f"Роль: <b>{'agent' if is_agent(message) else 'user'}</b>"
    )

# ===== История переписки активной сессии =====
def history_keyboard(offset: int, page_size: int) -> InlineKeyboardMarkup:
    prev_off = max(0, offset - page_size)
    next_off = offset + page_size
    buttons = []
    if offset > 0:
        buttons.append(InlineKeyboardButton(text="⟵ Назад", callback_data=f"hist:{prev_off}"))
    buttons.append(InlineKeyboardButton(text="Вперёд ⟶", callback_data=f"hist:{next_off}"))
    return InlineKeyboardMarkup(inline_keyboard=[buttons])

RU_MONTHS = {
    1: "января",
    2: "февраля",
    3: "марта",
    4: "апреля",
    5: "мая",
    6: "июня",
    7: "июля",
    8: "августа",
    9: "сентября",
    10: "октября",
    11: "ноября",
    12: "декабря",
}

def format_ts(ts: int) -> str:
    try:
        dt = datetime.fromtimestamp(int(ts))
        return f"{dt.day} {RU_MONTHS.get(dt.month, dt.month)} {dt.year}, {dt:%H:%M}"
    except Exception:
        return str(ts)

def detect_media_label(item: dict) -> str | None:
    ct = (item.get("content_type") or "").lower()
    # Наиболее частые типы aiogram: text, photo, document, video, audio, voice, sticker, video_note
    mapping = {
        "text": None,
        "photo": "фото",
        "document": "документ",
        "video": "видео",
        "audio": "аудио",
        "voice": "голосовое",
        "sticker": "стикер",
        "video_note": "кружок",
    }
    # Точный матч
    if ct in mapping:
        return mapping[ct]
    # Частичный матч на всякий случай
    for key, val in mapping.items():
        if key in ct:
            return val
    return "медиа"

def render_message_row(item: dict) -> str:
    ts = item.get("created_at")
    sender = "Агент" if item.get("sender") == "agent" else "Клиент"
    text = item.get("text")
    media_label = detect_media_label(item)
    if text:
        content = escape_html(text)
    else:
        # Покажем тип медиа
        label = media_label or "медиа"
        content = f"({label})"
    return f"[{format_ts(ts)}] {sender}: {content}"

async def build_history_page(session_id: int, offset: int, page_size: int) -> tuple[str, InlineKeyboardMarkup | None]:
    items = await storage.get_session_messages(session_id, limit=page_size, offset=max(0, offset))
    if not items:
        return ("", None)
    # Поворачиваем в хронологический порядок
    items = list(reversed(items))
    body = "\n".join(render_message_row(x) for x in items)
    kb = history_keyboard(max(0, offset), page_size)
    # Ограничение телеграма 4096 символов — если вдруг больше, режем хвост
    if len(body) > 3800:
        body = body[-3800:]
    return (body, kb)

async def cmd_history(message: Message):
    if not is_agent(message):
        await reply_not_agent(message)
        return
    s = await storage.get_active_selected_session_for_agent(message.from_user.id)
    if not s:
        await message.answer("Нет активной сессии. Откройте /sessions и выберите 'Сделать активной'.")
        return
    body, kb = await build_history_page(s.id, offset=0, page_size=15)
    if not body:
        await message.answer("История пуста.")
        return
    await message.answer(body, reply_markup=kb)

async def cb_history_page(query: CallbackQuery):
    agent_id = query.from_user.id
    uid_ok = agent_id in config.allowed_agent_ids
    uname = (query.from_user.username or "").lower()
    uname_ok = uname in config.allowed_agent_usernames if uname else False
    if not (uid_ok or uname_ok):
        await query.answer("Нет прав", show_alert=True)
        return
    s = await storage.get_active_selected_session_for_agent(agent_id)
    if not s:
        await query.answer("Нет активной сессии", show_alert=True)
        return
    try:
        offset = int(query.data.split(":", 1)[1])
    except Exception:
        await query.answer("Ошибка навигации", show_alert=True)
        return
    body, kb = await build_history_page(s.id, offset=max(0, offset), page_size=15)
    if not body:
        await query.answer("Больше нет сообщений", show_alert=False)
        return
    await query.message.edit_text(body, reply_markup=kb)
    await query.answer()

if __name__ == "__main__":
    asyncio.run(main())
