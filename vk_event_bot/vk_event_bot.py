"""Бот-перекличка для беседы ВКонтакте.

Команды в беседе:
  /новое Название 22.11   - создать событие (дата необязательна)
  /события                - ближайшие события, у каждого свои кнопки
  /перекличка             - одним сообщением: кто на какое событие идёт (без кнопок)
  /ктона 3                - только событие №3
  /удалить 3              - удалить событие №3 (только админы из ADMIN_IDS)
  /id                     - показать ваш id ВК (нужен для списка админов)
  /хелп                   - список команд (без /id и /удалить)

Под карточкой кнопки: Иду / Не иду / Под вопросом.
Нажать можно повторно, предыдущий ответ человека заменится новым.

Запуск:
  pip install vk_api python-dotenv
  cp .env.example .env   # и впишите свои значения
  python vk_event_bot.py

Логи идут в консоль (stdout). Чтобы писать их в файл:
  python vk_event_bot.py >> bot.log 2>&1
Подробнее (каждое событие Long Poll): LOG_LEVEL=DEBUG в .env

Автозапуск через systemd (скрипт лежит в /srv/vk_event_bot/):

  1. Окружение и зависимости:
       cd /srv/vk_event_bot
       python3 -m venv venv
       venv/bin/pip install vk_api python-dotenv
       cp .env.example .env      # впишите значения
       chmod 600 .env

  2. Отдельный пользователь без входа в систему и права на папку:
       sudo useradd --system --home /srv/vk_event_bot --shell /usr/sbin/nologin vkbot
       sudo chown -R vkbot:vkbot /srv/vk_event_bot

  3. Файл /etc/systemd/system/vk_event_bot.service:
       [Unit]
       Description=VK event bot
       After=network-online.target
       Wants=network-online.target

       [Service]
       Type=simple
       User=vkbot
       WorkingDirectory=/srv/vk_event_bot
       ExecStart=/srv/vk_event_bot/venv/bin/python /srv/vk_event_bot/vk_event_bot.py
       Restart=always
       RestartSec=5
       StandardOutput=append:/srv/vk_event_bot/bot.log
       StandardError=inherit

       [Install]
       WantedBy=multi-user.target

     WorkingDirectory важен: рядом с ботом создаются events.db и читается .env.
     Строка append: требует systemd 240 или новее. На старых версиях уберите
     обе строки StandardOutput/StandardError и смотрите лог так:
       journalctl -u vk_event_bot -f

  4. Включить и запустить:
       sudo systemctl daemon-reload
       sudo systemctl enable --now vk_event_bot

  Управление:
       sudo systemctl status vk_event_bot     # состояние
       sudo systemctl restart vk_event_bot    # перезапуск после правок
       tail -f /srv/vk_event_bot/bot.log      # лог
"""
import json
import logging
import os
import re
import sqlite3
import sys
from datetime import date, datetime

from dotenv import load_dotenv
from vk_api import VkApi
from vk_api.bot_longpoll import VkBotEventType, VkBotLongPoll
from vk_api.keyboard import VkKeyboard, VkKeyboardColor

load_dotenv()  # читает .env из текущей папки; уже заданные переменные окружения не перезаписывает

logging.basicConfig(
    stream=sys.stdout,  # в stdout, чтобы работало `python vk_event_bot.py >> bot.log 2>&1`
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("vkbot")

TOKEN = os.environ["VK_TOKEN"]
GROUP_ID = int(os.environ["VK_GROUP_ID"])
# id админов через запятую; только они могут удалять события
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x
}

db = sqlite3.connect("events.db")
db.executescript(
    """
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL,
  event_date TEXT               -- ISO-дата или NULL
);
CREATE TABLE IF NOT EXISTS votes(
  event_id INTEGER,
  user_id INTEGER,
  status TEXT,                  -- yes / no / maybe
  PRIMARY KEY(event_id, user_id)
);
"""
)

vk_session = VkApi(token=TOKEN, api_version="5.199")
vk = vk_session.get_api()
longpoll = VkBotLongPoll(vk_session, GROUP_ID)

STATUSES = {"yes": "✅ Идут", "no": "❌ Не идут", "maybe": "🤔 Под вопросом"}
_names = {}


def name_of(uid):
    """Возвращает имя и фамилию пользователя ВК по его id.
    Результат запоминает в кэше, чтобы не обращаться к API повторно."""
    if uid not in _names:
        u = vk.users.get(user_ids=uid)[0]
        _names[uid] = f"{u['first_name']} {u['last_name']}"
    return _names[uid]


def keyboard(event_id):
    """Собирает inline-клавиатуру с кнопками «Иду», «Не иду», «Под вопросом».
    В payload каждой кнопки лежат номер события и выбранный ответ."""
    kb = VkKeyboard(inline=True)
    buttons = [
        ("yes", "Иду", VkKeyboardColor.POSITIVE),
        ("no", "Не иду", VkKeyboardColor.NEGATIVE),
        ("maybe", "Под вопросом", VkKeyboardColor.SECONDARY),
    ]
    for key, label, color in buttons:
        kb.add_callback_button(label, color=color, payload={"ev": event_id, "v": key})
    return kb.get_keyboard()


def render(event_id):
    """Формирует текст карточки события: номер, название, дату (если есть)
    и списки людей по трём вариантам ответа с количеством."""
    title, d = db.execute(
        "SELECT title, event_date FROM events WHERE id=?", (event_id,)
    ).fetchone()
    head = f"📅 #{event_id} {title}"
    if d:
        head += f" — {datetime.fromisoformat(d):%d.%m.%Y}"
    lines = [head]
    for key, label in STATUSES.items():
        uids = [
            r[0]
            for r in db.execute(
                "SELECT user_id FROM votes WHERE event_id=? AND status=? ORDER BY rowid",
                (event_id, key),
            )
        ]
        names = ", ".join(name_of(u) for u in uids) or "—"
        lines.append(f"{label} ({len(uids)}): {names}")
    return "\n".join(lines)


DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\b")


def parse(text):
    """Вытаскивает дату вида 22.11 / 22.11.26 / 22.11.2026 из текста.
    Возвращает пару: название без даты и дата в формате ISO (или None)."""
    m = DATE_RE.search(text)
    if not m:
        return text.strip(), None
    day, mon, yr = int(m[1]), int(m[2]), m[3]
    today = date.today()
    year = today.year if not yr else int(yr) + (2000 if len(yr) == 2 else 0)
    try:
        d = date(year, mon, day)
        if not yr and d < today:  # без года и дата уже прошла -> следующий год
            d = d.replace(year=year + 1)
    except ValueError:
        return text.strip(), None
    title = (text[: m.start()] + text[m.end():]).strip()
    return title, d.isoformat()


def send(peer_id, text, kb=None):
    """Отправляет сообщение в беседу (с клавиатурой или без) и пишет это в лог.
    Возвращает ответ VK API."""
    params = dict(peer_ids=peer_id, message=text, random_id=0)
    if kb:
        params["keyboard"] = kb
    res = vk.messages.send(**params)
    log.info(
        "Отправлено в чат %s%s: %s",
        peer_id,
        " (с кнопками)" if kb else "",
        text.replace("\n", " | ")[:150],
    )
    return res


def upcoming_ids():
    """Возвращает номера ближайших событий (не более 10): с датой не раньше
    сегодняшней или без даты, в порядке возрастания даты."""
    today = date.today().isoformat()
    rows = db.execute(
        "SELECT id FROM events WHERE event_date IS NULL OR event_date >= ? "
        "ORDER BY event_date IS NULL, event_date LIMIT 10",
        (today,),
    )
    return [r[0] for r in rows]


HELP_TEXT = (
    "Команды бота:\n"
    "/новое Название 22.11 — создать событие (дата необязательна)\n"
    "/события — ближайшие события с кнопками «Иду / Не иду / Под вопросом»\n"
    "/перекличка — одним сообщением: кто на какое событие идёт\n"
    "/ктона 3 — кто идёт на событие №3\n"
    "/хелп — эта справка\n"
    "\n"
    "Ответ можно менять: просто нажмите другую кнопку."
)


def handle_message(msg):
    """Разбирает сообщение из беседы и выполняет команду: /новое, /события,
    /перекличка, /ктона, /удалить, /id или /хелп. Обычные сообщения игнорируются."""
    text = (msg.get("text") or "").strip()
    peer = msg["peer_id"]
    cmd, _, rest = text.partition(" ")
    cmd = cmd.lower()
    if text.startswith("/"):  # в лог попадают только команды, а не вся переписка
        log.info("Команда от user %s в чате %s: %s", msg["from_id"], peer, text[:200])

    if cmd == "/новое":
        title, d = parse(rest)
        if not title:
            send(peer, "Формат: /новое Название 22.11")
            return
        eid = db.execute(
            "INSERT INTO events(title, event_date) VALUES(?, ?)", (title, d)
        ).lastrowid
        db.commit()
        log.info("Создано событие #%s «%s», дата: %s", eid, title, d or "не указана")
        send(peer, render(eid), keyboard(eid))

    elif cmd == "/события":
        ids = upcoming_ids()
        if not ids:
            send(peer, "Ближайших событий нет.")
        for i in ids:  # каждое событие отдельным сообщением со своими кнопками
            send(peer, render(i), keyboard(i))

    elif cmd == "/перекличка":
        ids = upcoming_ids()
        send(peer, "\n\n".join(render(i) for i in ids) or "Ближайших событий нет.")

    elif cmd == "/ктона" and rest.strip().isdigit():
        eid = int(rest.strip())
        exists = db.execute("SELECT 1 FROM events WHERE id=?", (eid,)).fetchone()
        send(peer, render(eid) if exists else f"События #{eid} нет.")

    elif cmd == "/удалить":
        if msg["from_id"] not in ADMIN_IDS:
            log.warning("Отказ в удалении: user %s не админ", msg["from_id"])
            send(peer, "Удалять события могут только админы.")
        elif not rest.strip().isdigit():
            send(peer, "Формат: /удалить 3")
        else:
            eid = int(rest.strip())
            row = db.execute("SELECT title FROM events WHERE id=?", (eid,)).fetchone()
            if not row:
                send(peer, f"События #{eid} нет.")
            else:
                db.execute("DELETE FROM votes WHERE event_id=?", (eid,))
                db.execute("DELETE FROM events WHERE id=?", (eid,))
                db.commit()
                log.info("Удалено событие #%s «%s» (user %s)", eid, row[0], msg["from_id"])
                send(peer, f"🗑 Событие #{eid} «{row[0]}» удалено.")

    elif cmd == "/id":
        send(peer, f"Ваш id: {msg['from_id']}")

    elif cmd == "/хелп":
        send(peer, HELP_TEXT)

    # Сюда позже можно добавить разбор обычного текста через LLM:
    # else: suggest_event_from_text(text, peer)


def snack(obj, text):
    """Показывает всплывающую подсказку, которую видит только нажавший кнопку."""
    vk.messages.sendMessageEventAnswer(
        event_id=obj["event_id"],
        user_id=obj["user_id"],
        peer_id=obj["peer_id"],
        event_data=json.dumps({"type": "show_snackbar", "text": text}),
    )


def handle_click(obj):
    """Обрабатывает нажатие кнопки: сохраняет или меняет ответ человека и обновляет
    карточку, на которой нажали. Если событие уже удалено, сообщает об этом."""
    p = obj["payload"]
    eid, status, uid = p["ev"], p["v"], obj["user_id"]

    # Карточка удалённого события: сообщаем и помечаем карточку
    if not db.execute("SELECT 1 FROM events WHERE id=?", (eid,)).fetchone():
        log.info("Нажатие на карточку удалённого события #%s (user %s)", eid, uid)
        snack(obj, "Это событие удалено")
        try:
            vk.messages.edit(
                peer_id=obj["peer_id"],
                conversation_message_id=obj["conversation_message_id"],
                message=f"🗑 Событие #{eid} удалено",
            )
        except Exception as e:
            log.warning("Не удалось отредактировать карточку: %s", e)
        return

    db.execute(
        "INSERT INTO votes(event_id, user_id, status) VALUES(?, ?, ?) "
        "ON CONFLICT(event_id, user_id) DO UPDATE SET status=excluded.status",
        (eid, uid, status),
    )
    db.commit()

    log.info("Голос: user %s -> событие #%s: %s", uid, eid, status)
    snack(obj, "Ответ записан")

    # Обновляем ту карточку, на которой нажали. Другие карточки этого события
    # (от прежних /события) не меняются, их можно перепоказать командой /события.
    # Если ВК откажет в редактировании (например, сообщение слишком старое),
    # голос всё равно сохранён.
    try:
        vk.messages.edit(
            peer_id=obj["peer_id"],
            conversation_message_id=obj["conversation_message_id"],
            message=render(eid),
            keyboard=keyboard(eid),
        )
    except Exception as e:
        log.warning("Не удалось отредактировать карточку: %s", e)


def main():
    """Запускает бота: слушает Long Poll ВК и передаёт сообщения и нажатия кнопок
    обработчикам. Ошибка в одном событии пишется в лог и не останавливает бота."""
    log.info("Бот запущен: сообщество %s, админов: %d", GROUP_ID, len(ADMIN_IDS))
    for event in longpoll.listen():
        log.debug("Событие Long Poll: %s", event.type)
        try:
            if event.type == VkBotEventType.MESSAGE_NEW and event.from_chat:
                handle_message(event.obj.message)
            elif event.type == VkBotEventType.MESSAGE_EVENT:
                handle_click(event.obj)
        except Exception:
            log.exception("Ошибка при обработке события %s", event.type)


if __name__ == "__main__":
    main()
