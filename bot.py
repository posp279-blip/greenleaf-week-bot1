import asyncio
import csv
import json
import os
import sqlite3
import tempfile
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

DB_PATH = os.getenv("DB_PATH", "greenleaf_week_bot.db")
BOT_TOKEN = os.getenv("BOT_TOKEN")
ACCESS_CODE = os.getenv("ACCESS_CODE", "GL-MOVE7")
EVENING_TIME = os.getenv("EVENING_TIME", "20:00 МСК")
DEFAULT_CURRENT_DAY = int(os.getenv("CURRENT_DAY", "1"))
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()
}
MENTOR_CONTACT = os.getenv("MENTOR_CONTACT", "@green7979")

router = Router()


# ─────────────────────────────────────────────────────────────────────────────
# База данных
# ─────────────────────────────────────────────────────────────────────────────

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                username TEXT,
                tg_full_name TEXT,
                name TEXT,
                city TEXT,
                mentor TEXT,
                has_partner_access INTEGER DEFAULT 0,
                code_confirmed INTEGER DEFAULT 0,
                registered_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                day INTEGER NOT NULL,
                answers_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                day INTEGER,
                case_type TEXT NOT NULL,
                text TEXT,
                file_id TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        cur = conn.execute("SELECT value FROM settings WHERE key='current_day'")
        if cur.fetchone() is None:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES('current_day', ?)",
                (str(DEFAULT_CURRENT_DAY),),
            )


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def get_current_day() -> int:
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='current_day'").fetchone()
    try:
        day = int(row["value"] if row else DEFAULT_CURRENT_DAY)
    except Exception:
        day = DEFAULT_CURRENT_DAY
    return max(1, min(7, day))


def set_current_day(day: int) -> None:
    day = max(1, min(7, day))
    with db() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('current_day', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(day),),
        )


def get_user(telegram_id: int) -> Optional[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE telegram_id=?", (telegram_id,)
        ).fetchone()


def is_registered(telegram_id: int) -> bool:
    user = get_user(telegram_id)
    return bool(user and user["code_confirmed"] == 1)


def save_user_start(message: Message) -> None:
    with db() as conn:
        conn.execute(
            """
            INSERT INTO users(telegram_id, username, tg_full_name, created_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                username=excluded.username,
                tg_full_name=excluded.tg_full_name
            """,
            (
                message.from_user.id,
                message.from_user.username,
                message.from_user.full_name,
                now_iso(),
            ),
        )


def complete_registration(telegram_id: int, data: Dict[str, Any]) -> None:
    with db() as conn:
        conn.execute(
            """
            UPDATE users
            SET name=?, city=?, mentor=?, has_partner_access=1,
                code_confirmed=1, registered_at=?
            WHERE telegram_id=?
            """,
            (
                data.get("name", ""),
                data.get("city", ""),
                data.get("mentor", ""),
                now_iso(),
                telegram_id,
            ),
        )


def add_report(telegram_id: int, day: int, answers: Dict[str, Any]) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO reports(telegram_id, day, answers_json, created_at) VALUES(?, ?, ?, ?)",
            (telegram_id, day, json.dumps(answers, ensure_ascii=False), now_iso()),
        )


def add_case(telegram_id: int, day: Optional[int], case_type: str, text: str = "", file_id: str = "") -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO cases(telegram_id, day, case_type, text, file_id, created_at) VALUES(?, ?, ?, ?, ?, ?)",
            (telegram_id, day, case_type, text, file_id, now_iso()),
        )


def get_all_registered_users() -> List[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE code_confirmed=1 ORDER BY registered_at DESC"
        ).fetchall()


# ─────────────────────────────────────────────────────────────────────────────
# Клавиатуры
# ─────────────────────────────────────────────────────────────────────────────

def pre_registration_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Зарегистрироваться")]],
        resize_keyboard=True,
    )


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Миссия дня")],
            [KeyboardButton(text="Сдать отчёт"), KeyboardButton(text="Отправить кейс на разбор")],
            [KeyboardButton(text="Расписание разборов"), KeyboardButton(text="Помощь")],
        ],
        resize_keyboard=True,
    )


def inline_buttons(items: List[Tuple[str, str]]) -> Any:
    kb = InlineKeyboardBuilder()
    for text, data in items:
        kb.button(text=text, callback_data=data)
    kb.adjust(1)
    return kb.as_markup()


def normalize_code(code: str) -> str:
    return code.strip().replace(" ", "").replace("-", "-").upper()


# ─────────────────────────────────────────────────────────────────────────────
# Тексты миссий
# ─────────────────────────────────────────────────────────────────────────────

MISSIONS: Dict[int, str] = {
    1: """
<b>День 1. Точка старта</b>

Сегодня задача — не писать людям сразу, а подготовить рабочую базу.

Открой <b>Greenleaf Coach</b> → партнёрская часть → раздел <b>«Люди»</b>.

Что сделать:

1. Проверь свою базу людей.
2. Добавь контакты, если их мало.
3. Выбери минимум <b>20 человек</b> для работы на неделю.
4. В боте распределишь их по ощущениям:
   • продукт;
   • доход / бизнес;
   • возврат / спящие.
5. Выбери первых <b>5 человек</b> для будущего касания.

Важно: раздел «Люди» не меняем ради недели. Используем его как рабочую базу.

Главная мысль дня: людей чаще всего нет не в телефоне, а в голове стоит фильтр.
""".strip(),
    2: """
<b>День 2. Первое касание через приложение</b>

Сегодня задача — сделать первые 3–5 касаний не хаотично, а через Greenleaf Coach.

Маршрут:

1. Открой <b>Greenleaf Coach</b> → <b>Люди</b>.
2. Выбери 3–5 человек из базы.
3. Открой карточку человека.
4. Посмотри категорию, стадию, что важно, что тормозит, следующий шаг.
5. Нажми <b>«Что делать?»</b>.
6. Используй предложенный инструмент или выбери нужный в разделе <b>Инструменты</b>.
7. Подготовь сообщение.
8. Отправь человеку в мессенджере.
9. Вернись в карточку и зафиксируй касание в истории как <b>«Написал»</b>.

Главная мысль: первое касание должно открыть диалог, а не продать весь Greenleaf.
""".strip(),
    3: """
<b>День 3. Не слить первый ответ</b>

Сегодня работаем с ответами после первого касания.

Маршрут:

1. Открой <b>Greenleaf Coach</b> → <b>Люди</b>.
2. Найди людей, кому писал вчера.
3. Открой карточку человека.
4. Посмотри ответ, категорию, стадию, заметки и следующий шаг.
5. Нажми <b>«Что делать?»</b>.
6. Если инструмент подходит — используй его.
7. Если есть реальная переписка и нужен разбор, но приложение не предложило его само — зайди в <b>Инструменты → Анализ переписки</b> и проведи анализ самостоятельно.
8. Подготовь ответ.
9. Отправь человеку.
10. Зафиксируй касание в истории.

Главная мысль: первый ответ человека — не повод читать лекцию. Это шанс аккуратно продолжить диалог.
""".strip(),
    4: """
<b>День 4. Довести до следующего шага</b>

Сегодня задача — не просто продолжать переписку, а перевести интерес в конкретное действие.

Результатом может быть:
• встреча;
• созвон;
• Zoom;
• короткий показ;
• совместный звонок с наставником;
• повторный контакт с конкретной датой.

Маршрут:

1. Открой <b>Greenleaf Coach</b> → <b>Люди</b>.
2. Найди 1–3 человека, с кем уже есть диалог.
3. Открой карточку.
4. Нажми <b>«Что делать?»</b>.
5. Если нужно — зайди в <b>Инструменты</b> и выбери <b>«Пригласить на встречу»</b> или <b>«Совместный звонок»</b>.
6. Подготовь сообщение.
7. Отправь человеку.
8. Зафиксируй касание и следующий шаг в карточке.

Главная мысль: не надо давить, но надо вести.
""".strip(),
    5: """
<b>День 5. Возражение — это не отказ</b>

Сегодня работаем с сомнениями и возражениями.

Подойдут любые реальные ответы:
• дорого;
• нет денег;
• нет времени;
• это пирамида?;
• это сетевой?;
• я не умею продавать;
• я подумаю;
• мне не интересно.

Маршрут:

1. Открой <b>Greenleaf Coach</b> → <b>Люди</b>.
2. Найди человека с вопросом или возражением.
3. Открой карточку.
4. Нажми <b>«Что делать?»</b>.
5. Если нужно — самостоятельно зайди в <b>Инструменты</b>:
   • Работа с возражением;
   • Анализ переписки;
   • Как назвать сумму.
6. Подготовь спокойный ответ.
7. Отправь человеку.
8. Зафиксируй касание.

Формула: понял → уточнил → спокойно объяснил → вернул к следующему шагу.
""".strip(),
    6: """
<b>День 6. Расширить круг</b>

Сегодня два варианта задания.

<b>Если есть спящие / выпавшие:</b>
работаем с ними через карточку, «Что делать?», «Возобновление контакта» или «Повторное касание».

<b>Если спящих пока нет:</b>
расширяем базу и добавляем новых людей.

Что сделать:

1. Открой <b>Greenleaf Coach</b> → <b>Люди</b>.
2. Выбери свой вариант:
   • вернуть спящих / выпавших;
   • расширить базу;
   • сделать оба варианта.
3. Найди или добавь 3–5 человек.
4. Подготовь касание через приложение.
5. Отправь сообщение.
6. Зафиксируй действие в карточке.

Главная мысль: база — это не список тех, кто точно согласится. Это список людей, с кем можно начать нормальный контакт.
""".strip(),
    7: """
<b>День 7. Мой рабочий маршрут в Greenleaf Coach</b>

Сегодня задача — собрать всю неделю в понятный рабочий маршрут.

Пройди полный круг по одному реальному человеку:

<b>Люди → карточка человека → Что делать? → инструмент → касание → история → следующий шаг</b>

Что сделать:

1. Открой <b>Greenleaf Coach</b> → <b>Люди</b>.
2. Выбери одного человека из базы.
3. Открой карточку.
4. Посмотри контекст.
5. Нажми <b>«Что делать?»</b>.
6. Если рекомендация подходит — используй её.
7. Если нет — зайди в <b>Инструменты</b> и выбери нужный инструмент вручную.
8. Подготовь действие.
9. Отправь или запланируй касание.
10. Зафиксируй действие в истории.
11. Запиши следующий шаг.

Главная мысль: партнёр должен уйти с пониманием, как работать в приложении каждый день.
""".strip(),
}

EVENING_TOPICS: Dict[int, str] = {
    1: "Почему партнёры говорят: «мне некому писать»",
    2: "Почему первое сообщение часто выглядит как спам",
    3: "Почему мы теряем людей после первого ответа",
    4: "Почему партнёры пишут, но не доводят до встречи",
    5: "Почему партнёры спорят с возражениями и теряют доверие",
    6: "Почему база заканчивается только в голове",
    7: "Как работать в Greenleaf Coach после этой недели",
}

REPORT_QUESTIONS: Dict[int, List[Tuple[str, List[str]]]] = {
    1: [
        ("Сколько людей выбрал для работы на неделю?", ["меньше 10", "10–19", "20+", "50+"]),
        ("Сколько примерно под продукт?", []),
        ("Сколько примерно под доход / бизнес?", []),
        ("Сколько возврат / спящие?", []),
        ("Выбрал первых 5 человек для будущего касания?", ["Да", "Пока нет"]),
        ("Что было сложнее всего?", ["Мало людей в базе", "Не понимаю, кому писать", "Страшно писать знакомым", "Боюсь навязаться", "Всё сделал спокойно"]),
        ("Есть вопрос на вечерний разбор?", []),
    ],
    2: [
        ("Сколько человек выбрал для касания через раздел «Люди»?", ["1–2", "3–5", "больше 5", "пока никого"]),
        ("Открывал карточки людей перед сообщением?", ["Да", "Нет"]),
        ("Нажимал кнопку «Что делать?»?", ["Да", "Нет", "Не нашёл кнопку"]),
        ("Какой инструмент использовал чаще всего?", ["Первое сообщение", "Разбор кандидата", "Возобновление контакта", "Повторное касание", "Пригласить на встречу", "Другой"]),
        ("Скольким людям реально отправил сообщение?", ["1–2", "3–5", "больше 5", "пока не отправил"]),
        ("Зафиксировал касание в истории карточки?", ["Да", "Нет", "Не понял, где фиксировать"]),
        ("Что было сложнее всего?", ["Выбрать человека", "Открыть карточку", "Нажать «Что делать?»", "Отправить сообщение", "Зафиксировать касание", "Боялся навязаться", "Всё сделал спокойно"]),
        ("Хочешь отправить своё сообщение на вечерний разбор?", ["Да", "Нет"]),
    ],
    3: [
        ("Сколько людей ответили после первого касания?", ["0", "1–2", "3–5", "больше 5"]),
        ("Что чаще всего отвечали?", ["А что там?", "Сколько стоит?", "Мне не интересно", "Нет времени", "Подумаю", "Это сетевой?", "Пока молчат", "Другое"]),
        ("Через что разбирал ответ человека?", ["Через «Что делать?»", "Анализ переписки", "Работа с возражением", "Повторное касание", "Другой инструмент", "Пока не разбирал"]),
        ("Если приложение не предложило «Анализ переписки», но он был нужен — зашёл в Инструменты самостоятельно?", ["Да", "Нет", "Не было такой ситуации", "Не знал, что так можно"]),
        ("Отправил ответ человеку?", ["Да", "Нет", "Жду разбора", "Человек пока молчит"]),
        ("Зафиксировал новое касание в истории карточки?", ["Да", "Нет", "Не понял, где фиксировать"]),
        ("Есть переписка на вечерний разбор?", ["Да", "Нет"]),
    ],
    4: [
        ("Сколько человек сегодня доводил до следующего шага?", ["1", "2–3", "больше 3", "пока никого"]),
        ("Через что работал в приложении?", ["Через «Что делать?»", "Пригласить на встречу", "Совместный звонок", "Разбор кандидата", "Анализ переписки", "Другой инструмент"]),
        ("Какой следующий шаг предложил?", ["Встреча", "Созвон", "Zoom", "Совместный звонок с наставником", "Короткий показ", "Повторный контакт", "Пока не предложил"]),
        ("Получилось договориться на конкретное время?", ["Да", "Нет", "Человек думает", "Пока не ответил"]),
        ("Зафиксировал это в карточке?", ["Да", "Нет", "Не понял, где фиксировать"]),
        ("Что было сложнее всего?", ["Предложить конкретное время", "Не уйти в длинные объяснения", "Позвать на созвон", "Подключить наставника", "Страх навязаться", "Всё сделал спокойно"]),
        ("Есть ситуация на вечерний разбор?", ["Да", "Нет"]),
    ],
    5: [
        ("Сколько возражений или сомнений разобрал?", ["1", "2–3", "больше 3", "пока ни одного"]),
        ("Какое возражение было главным?", ["Дорого", "Нет денег", "Нет времени", "Это пирамида", "Это сетевой", "Не умею продавать", "Подумаю", "Не интересно", "Другое"]),
        ("Через что работал в приложении?", ["Через «Что делать?»", "Работа с возражением", "Анализ переписки", "Как назвать сумму", "Разбор кандидата", "Другой инструмент", "Пока не использовал"]),
        ("Отправил человеку ответ?", ["Да", "Нет", "Сначала хочу разобрать", "Человек пока не ответил"]),
        ("Зафиксировал касание в карточке?", ["Да", "Нет", "Не понял, где фиксировать"]),
        ("Что было сложнее всего?", ["Не спорить", "Не оправдываться", "Ответить коротко", "Не бояться денег", "Не давить", "Всё сделал спокойно"]),
        ("Хочешь отправить возражение на вечерний разбор?", ["Да", "Нет"]),
    ],
    6: [
        ("Какой вариант задания выбрал?", ["Работал со спящими / выпавшими", "Расширял базу", "Делал оба варианта"]),
        ("Сколько новых людей добавил или выбрал для работы?", ["1–2", "3–5", "6–10", "больше 10", "пока никого"]),
        ("Откуда брал людей?", ["Телефонная книга", "Старые чаты", "Соцсети", "Бывшие коллеги", "Клиенты / знакомые", "Спящие контакты", "Другое"]),
        ("Сколько касаний сделал сегодня?", ["1–2", "3–5", "больше 5", "пока не сделал"]),
        ("Через что работал в приложении?", ["Раздел «Люди»", "Что делать?", "Первое сообщение", "Возобновление контакта", "Повторное касание", "Другой инструмент"]),
        ("Что было сложнее всего?", ["Найти новых людей", "Не решать заранее", "Написать после паузы", "Не бояться знакомых", "Понять, кому писать", "Всё сделал спокойно"]),
        ("Есть ситуация на вечерний разбор?", ["Да", "Нет"]),
    ],
    7: [
        ("Ты прошёл полный рабочий маршрут в приложении?", ["Да", "Частично", "Пока нет"]),
        ("С какого раздела начинается работа с конкретными людьми?", ["Люди", "Инструменты", "Материалы", "AI-наставник", "Пока не понял"]),
        ("Что сделал по выбранному человеку?", ["Первое сообщение", "Повторное касание", "Анализ переписки", "Ответ на возражение", "Приглашение на встречу", "Возврат в контакт", "Следующий шаг новичка", "Другое"]),
        ("Использовал кнопку «Что делать?»?", ["Да", "Нет", "Не нашёл", "Использовал другой инструмент вручную"]),
        ("Зафиксировал действие в истории карточки?", ["Да", "Нет", "Не понял, где фиксировать"]),
        ("Записал следующий шаг по человеку?", ["Да", "Нет", "Пока не нужен", "Не понял, какой шаг поставить"]),
        ("После недели стало понятнее, как работать в Greenleaf Coach?", ["Да, стало понятнее", "Частично", "Есть вопросы", "Нужен личный разбор"]),
        ("Где ещё нужна помощь?", ["Как вести людей", "Как писать сообщения", "Как разбирать переписки", "Как отвечать на возражения", "Как доводить до встречи", "Как пользоваться приложением", "Пока всё понятно"]),
    ],
}


# ─────────────────────────────────────────────────────────────────────────────
# FSM
# ─────────────────────────────────────────────────────────────────────────────

class Registration(StatesGroup):
    name = State()
    city = State()
    mentor = State()
    access = State()
    code = State()


class ReportFlow(StatesGroup):
    answering = State()


class CaseFlow(StatesGroup):
    waiting_case = State()


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

async def require_registered(message: Message) -> bool:
    if not is_registered(message.from_user.id):
        await message.answer(
            "Для участия в рабочей неделе нужно зарегистрироваться и подтвердить партнёрский доступ.",
            reply_markup=pre_registration_keyboard(),
        )
        return False
    return True


def report_question_keyboard(options: List[str]) -> Optional[ReplyKeyboardMarkup]:
    if not options:
        return None
    rows = [[KeyboardButton(text=o)] for o in options]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, one_time_keyboard=True)


async def ask_report_question(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    day = data["day"]
    idx = data["idx"]
    questions = REPORT_QUESTIONS[day]
    if idx >= len(questions):
        answers = data.get("answers", {})
        add_report(message.from_user.id, day, answers)
        await state.clear()
        await message.answer(
            "Отчёт принят ✅\n\nЕсли есть кейс на вечерний разбор — нажми «Отправить кейс на разбор».",
            reply_markup=main_keyboard(),
        )
        return
    question, options = questions[idx]
    kb = report_question_keyboard(options)
    await message.answer(f"<b>Вопрос {idx + 1}/{len(questions)}</b>\n{question}", reply_markup=kb)


async def notify_admins(bot: Bot, text: str) -> None:
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Пользовательские команды и кнопки
# ─────────────────────────────────────────────────────────────────────────────

@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    save_user_start(message)
    if is_registered(message.from_user.id):
        await message.answer(
            "Вы уже зарегистрированы ✅\n\nВыберите действие:",
            reply_markup=main_keyboard(),
        )
        return

    await message.answer(
        "Привет!\n\n"
        "Это бот закрытой рабочей недели Greenleaf Coach.\n\n"
        "Все задания выполняются в приложении.\n"
        "Бот нужен для регистрации, миссий, отчётов и кейсов на вечерний разбор.",
        reply_markup=pre_registration_keyboard(),
    )


@router.message(F.text == "Зарегистрироваться")
async def register_start(message: Message, state: FSMContext):
    save_user_start(message)
    if is_registered(message.from_user.id):
        await message.answer("Вы уже зарегистрированы ✅", reply_markup=main_keyboard())
        return
    await state.set_state(Registration.name)
    await message.answer("Введите ваше имя:", reply_markup=ReplyKeyboardRemove())


@router.message(Registration.name)
async def reg_name(message: Message, state: FSMContext):
    await state.update_data(name=message.text.strip())
    await state.set_state(Registration.city)
    await message.answer("Ваш город:")


@router.message(Registration.city)
async def reg_city(message: Message, state: FSMContext):
    await state.update_data(city=message.text.strip())
    await state.set_state(Registration.mentor)
    await message.answer("Кто ваш наставник?")


@router.message(Registration.mentor)
async def reg_mentor(message: Message, state: FSMContext):
    await state.update_data(mentor=message.text.strip())
    await state.set_state(Registration.access)
    await message.answer(
        "У вас открыт партнёрский доступ Greenleaf Coach?",
        reply_markup=inline_buttons([
            ("Да, доступ есть", "access_yes"),
            ("Нет доступа", "access_no"),
        ]),
    )


@router.callback_query(Registration.access, F.data == "access_no")
async def access_no(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        "Для участия в рабочей неделе нужен партнёрский доступ Greenleaf Coach.\n\n"
        "Все задания выполняются внутри приложения, поэтому без доступа пройти неделю полноценно не получится.\n\n"
        f"Для получения партнёрского доступа напишите Артёму: {MENTOR_CONTACT}",
        reply_markup=pre_registration_keyboard(),
    )
    await callback.answer()


@router.callback_query(Registration.access, F.data == "access_yes")
async def access_yes(callback: CallbackQuery, state: FSMContext):
    await state.set_state(Registration.code)
    await callback.message.answer(
        "Отлично.\n\n"
        "Чтобы подтвердить доступ, откройте приложение Greenleaf Coach и перейдите на главную страницу партнёрской части.\n\n"
        "Там указан <b>код участника</b>.\n\n"
        "Скопируйте код и отправьте его сюда."
    )
    await callback.answer()


@router.message(Registration.code)
async def reg_code(message: Message, state: FSMContext):
    entered = normalize_code(message.text or "")
    valid = normalize_code(ACCESS_CODE)
    if entered != valid:
        await message.answer(
            "Код неверный.\n\n"
            "Откройте главную страницу партнёрской части Greenleaf Coach и скопируйте код именно оттуда.\n\n"
            "Попробуйте ещё раз."
        )
        return

    data = await state.get_data()
    complete_registration(message.from_user.id, data)
    await state.clear()
    await message.answer(
        "Доступ подтверждён ✅\n"
        "Вы зарегистрированы на рабочую неделю Greenleaf Coach.\n\n"
        "Все задания выполняются в приложении. Здесь вы будете получать миссии, сдавать отчёты и отправлять кейсы на вечерний разбор.",
        reply_markup=main_keyboard(),
    )
    await notify_admins(
        message.bot,
        "Новая регистрация ✅\n"
        f"Имя: {data.get('name')}\n"
        f"Город: {data.get('city')}\n"
        f"Наставник: {data.get('mentor')}\n"
        f"Telegram: @{message.from_user.username or 'без username'}\n"
        f"ID: {message.from_user.id}",
    )


@router.message(F.text == "Миссия дня")
async def mission_day(message: Message):
    if not await require_registered(message):
        return
    day = get_current_day()
    await message.answer(
        MISSIONS[day] + f"\n\n<b>Вечерний разбор:</b> {EVENING_TOPICS[day]}\n<b>Время:</b> {EVENING_TIME}",
        reply_markup=main_keyboard(),
    )


@router.message(F.text == "Сдать отчёт")
async def report_start(message: Message, state: FSMContext):
    if not await require_registered(message):
        return
    day = get_current_day()
    await state.set_state(ReportFlow.answering)
    await state.update_data(day=day, idx=0, answers={})
    await message.answer(f"Начинаем отчёт за <b>День {day}</b>.")
    await ask_report_question(message, state)


@router.message(ReportFlow.answering)
async def report_answer(message: Message, state: FSMContext):
    data = await state.get_data()
    day = data["day"]
    idx = data["idx"]
    questions = REPORT_QUESTIONS[day]
    if idx >= len(questions):
        await ask_report_question(message, state)
        return

    question, _ = questions[idx]
    answers = data.get("answers", {})
    answers[question] = message.text or ""
    await state.update_data(answers=answers, idx=idx + 1)
    await ask_report_question(message, state)


@router.message(F.text == "Отправить кейс на разбор")
async def case_start(message: Message, state: FSMContext):
    if not await require_registered(message):
        return
    await state.set_state(CaseFlow.waiting_case)
    await state.update_data(day=get_current_day())
    await message.answer(
        "Отправьте текст кейса или скрин переписки.\n\n"
        "Перед скрином замажьте имя, фото, номер телефона и личные данные человека.\n"
        "Кейсы разбираются анонимно.",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(CaseFlow.waiting_case)
async def case_receive(message: Message, state: FSMContext):
    data = await state.get_data()
    day = data.get("day", get_current_day())
    user = get_user(message.from_user.id)
    display_name = user["name"] if user else message.from_user.full_name

    if message.photo:
        file_id = message.photo[-1].file_id
        text = message.caption or ""
        add_case(message.from_user.id, day, "photo", text, file_id)
        for admin_id in ADMIN_IDS:
            try:
                await message.bot.send_photo(
                    admin_id,
                    file_id,
                    caption=f"Кейс на разбор 📸\nДень {day}\nОт: {display_name}\n@{message.from_user.username or 'без username'}\n\n{text}",
                )
            except Exception:
                pass
    else:
        text = message.text or ""
        add_case(message.from_user.id, day, "text", text, "")
        await notify_admins(
            message.bot,
            f"Кейс на разбор 📝\nДень {day}\nОт: {display_name}\n@{message.from_user.username or 'без username'}\n\n{text}",
        )

    await state.clear()
    await message.answer("Кейс принят ✅", reply_markup=main_keyboard())


@router.message(F.text == "Расписание разборов")
async def schedule(message: Message):
    if not await require_registered(message):
        return
    lines = ["<b>Расписание вечерних разборов</b>", f"Время: {EVENING_TIME}", ""]
    for day in range(1, 8):
        lines.append(f"День {day}: {EVENING_TOPICS[day]}")
    await message.answer("\n".join(lines), reply_markup=main_keyboard())


@router.message(F.text == "Помощь")
async def help_user(message: Message):
    await message.answer(
        "<b>Как работает неделя</b>\n\n"
        "1. Задания выполняются в Greenleaf Coach.\n"
        "2. Бот выдаёт миссию дня.\n"
        "3. После задания вы сдаёте отчёт.\n"
        "4. Сложные переписки и ситуации отправляете через «Отправить кейс на разбор».\n"
        "5. Вечером проходит разбор реальных кейсов.\n\n"
        "Главный маршрут: Люди → карточка → Что делать? → инструмент → касание → история → следующий шаг.",
        reply_markup=main_keyboard() if is_registered(message.from_user.id) else pre_registration_keyboard(),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Админ-команды
# ─────────────────────────────────────────────────────────────────────────────

@router.message(Command("admin"))
async def admin_help(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "<b>Админ-команды</b>\n\n"
        "/setday 1 — поставить текущий день\n"
        "/stats — статистика\n"
        "/participants — участники\n"
        "/export_reports — выгрузить отчёты CSV\n"
        "/export_cases — выгрузить кейсы CSV\n"
        "/broadcast текст — сообщение всем зарегистрированным"
    )


@router.message(Command("setday"))
async def cmd_setday(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Напиши так: /setday 3")
        return
    day = int(parts[1])
    if day < 1 or day > 7:
        await message.answer("День должен быть от 1 до 7.")
        return
    set_current_day(day)
    await message.answer(f"Текущий день установлен: {day} ✅")


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_admin(message.from_user.id):
        return
    with db() as conn:
        users_count = conn.execute("SELECT COUNT(*) c FROM users WHERE code_confirmed=1").fetchone()["c"]
        reports_count = conn.execute("SELECT COUNT(*) c FROM reports").fetchone()["c"]
        cases_count = conn.execute("SELECT COUNT(*) c FROM cases").fetchone()["c"]
        report_by_day = conn.execute("SELECT day, COUNT(*) c FROM reports GROUP BY day ORDER BY day").fetchall()
    lines = [
        "<b>Статистика</b>",
        f"Текущий день: {get_current_day()}",
        f"Участников: {users_count}",
        f"Отчётов: {reports_count}",
        f"Кейсов: {cases_count}",
        "",
        "Отчёты по дням:",
    ]
    if report_by_day:
        lines.extend([f"День {r['day']}: {r['c']}" for r in report_by_day])
    else:
        lines.append("Пока нет отчётов")
    await message.answer("\n".join(lines))


@router.message(Command("participants"))
async def cmd_participants(message: Message):
    if not is_admin(message.from_user.id):
        return
    users = get_all_registered_users()
    if not users:
        await message.answer("Пока нет зарегистрированных участников.")
        return
    lines = ["<b>Участники</b>"]
    for i, u in enumerate(users[:80], 1):
        username = f"@{u['username']}" if u["username"] else "без username"
        lines.append(f"{i}. {u['name']} — {u['city']} — наставник: {u['mentor']} — {username}")
    await message.answer("\n".join(lines))


def export_table_to_csv(table: str, filename_prefix: str) -> str:
    with db() as conn:
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY id DESC" if table != "users" else "SELECT * FROM users ORDER BY registered_at DESC").fetchall()
    path = os.path.join(tempfile.gettempdir(), f"{filename_prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        if not rows:
            f.write("empty\n")
            return path
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        for row in rows:
            writer.writerow(dict(row))
    return path


@router.message(Command("export_reports"))
async def cmd_export_reports(message: Message):
    if not is_admin(message.from_user.id):
        return
    path = export_table_to_csv("reports", "greenleaf_reports")
    await message.answer_document(FSInputFile(path), caption="Отчёты CSV")


@router.message(Command("export_cases"))
async def cmd_export_cases(message: Message):
    if not is_admin(message.from_user.id):
        return
    path = export_table_to_csv("cases", "greenleaf_cases")
    await message.answer_document(FSInputFile(path), caption="Кейсы CSV")


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message):
    if not is_admin(message.from_user.id):
        return
    text = (message.text or "").replace("/broadcast", "", 1).strip()
    if not text:
        await message.answer("Напиши так: /broadcast текст сообщения")
        return
    users = get_all_registered_users()
    ok = 0
    for u in users:
        try:
            await message.bot.send_message(u["telegram_id"], text)
            ok += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await message.answer(f"Рассылка отправлена: {ok}/{len(users)}")


# ─────────────────────────────────────────────────────────────────────────────
# Fallback
# ─────────────────────────────────────────────────────────────────────────────

@router.message()
async def fallback(message: Message):
    if is_registered(message.from_user.id):
        await message.answer("Выберите действие в меню 👇", reply_markup=main_keyboard())
    else:
        await message.answer("Нажмите «Зарегистрироваться», чтобы начать.", reply_markup=pre_registration_keyboard())


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Добавьте его в Replit Secrets.")
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    print("Greenleaf Week Bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
