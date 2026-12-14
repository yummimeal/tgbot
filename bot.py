"""Private Telegram task bot. Python 3.10+ and the system time zone database."""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

PRIORITIES = ("Обычная", "Важная", "Очень важная")
SLOTS = ((12,), (10, 16), (10, 13, 16))
STATUS = ("Не начато", "В работе", "Готово")
HANDLE = re.compile(r"@[a-zA-Z0-9_]{1,32}\Z")
PAGE = 8


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS invites(handle TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS staff(uid INTEGER PRIMARY KEY, handle TEXT, name TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS drafts(uid INTEGER PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, body TEXT NOT NULL, priority INTEGER NOT NULL,
            deadline INTEGER NOT NULL, created INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS assignments(task INTEGER REFERENCES tasks(id), uid INTEGER REFERENCES staff(uid),
            status INTEGER DEFAULT 0, announced INTEGER DEFAULT 0, last_slot INTEGER DEFAULT 0,
            final_sent INTEGER DEFAULT 0, late_sent INTEGER DEFAULT 0, retry INTEGER DEFAULT 0,
            PRIMARY KEY(task,uid));
        CREATE TABLE IF NOT EXISTS former_assignments(task INTEGER REFERENCES tasks(id), uid INTEGER NOT NULL,
            label TEXT NOT NULL, status INTEGER NOT NULL, PRIMARY KEY(task,uid));
        CREATE TABLE IF NOT EXISTS task_releases(task INTEGER REFERENCES tasks(id), uid INTEGER NOT NULL,
            label TEXT NOT NULL, status INTEGER NOT NULL, PRIMARY KEY(task,uid));
        CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, uid INTEGER NOT NULL, body TEXT NOT NULL,
            markup TEXT, auto INTEGER NOT NULL, retry INTEGER DEFAULT 0, task_id INTEGER);
        CREATE INDEX IF NOT EXISTS outbox_by_user ON outbox(uid,id);
    """)
    if "task_id" not in {row["name"] for row in db.execute("PRAGMA table_info(outbox)")}:
        # Older releases queued notifications without a separate task identifier.
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE outbox ADD COLUMN task_id INTEGER")
            for row in db.execute("SELECT id,body FROM outbox").fetchall():
                match = re.search(
                    r"^(?:Новая задача|Задача|Карточка|Комментарий к задаче|Руководитель снял вас с задачи) №([0-9]{1,15})\b"
                    r"|^[^\n]* · /task_([0-9]{1,15})\b|^[^\n]*\nЗадача №([0-9]{1,15})\n"
                    r"|^Снять [^\n]* с задачи №([0-9]{1,15})\?",
                    row["body"])
                if match:
                    db.execute("UPDATE outbox SET task_id=? WHERE id=?", (match[match.lastindex], row["id"]))
    return db


def setting(db, key, default=""):
    row = db.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
    return row[0] if row else default


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, str(value)))


def keyboard(rows):
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows]}


def queue(db, uid, body, markup=None, auto=False, *, task_id=None):
    db.execute("INSERT INTO outbox(uid,body,markup,auto,task_id) VALUES(?,?,?,?,?)",
               (uid, body, json.dumps(markup) if markup else None, auto, task_id))


def at(dt, hour, minute=0):
    return dt.replace(hour=hour, minute=minute, second=0, microsecond=0)


def working(dt):
    return 9 <= dt.hour < 18


def last_warning(deadline):
    target = datetime.fromtimestamp(deadline.timestamp() - 3600, deadline.tzinfo)
    if working(target):
        return target
    day = target if target.hour >= 18 else target - timedelta(days=1)
    return at(day, 17, 59)


def due_notice(row, now):
    """Return one combined card and the delivery markers to commit after success."""
    if row["status"] == 2:
        return None
    clock = int(now.timestamp())
    deadline = datetime.fromtimestamp(row["deadline"], now.tzinfo)
    changes, labels = {}, []
    if not row["announced"]:
        changes["announced"] = 1
        labels.append("Новая задача")
    if not working(now):
        return ("Новая задача", changes) if changes else None
    if clock >= row["deadline"]:
        if not row["late_sent"]:
            changes["late_sent"] = 1
            labels.append("Срок прошёл")
    else:
        slots = [int(at(now, hour).timestamp()) for hour in SLOTS[row["priority"]]]
        eligible = [slot for slot in slots if row["created"] < slot <= clock and slot > row["last_slot"]]
        if eligible:
            changes["last_slot"] = max(eligible)
            if not labels:
                labels.append("Напоминание")
        if not row["final_sent"] and now >= last_warning(deadline):
            changes["final_sent"] = 1
            labels.append("Последнее напоминание перед сроком")
    return (" · ".join(labels), changes) if changes else None


def person(row):
    return f'@{row["handle"]}' if row["handle"] else row["name"]


JOIN = """SELECT a.*, t.body,t.priority,t.deadline,t.created,s.handle,s.name
          FROM assignments a JOIN tasks t ON t.id=a.task JOIN staff s ON s.uid=a.uid"""


class Desk:
    def __init__(self, db, tz):
        self.db = db
        self.tz = tz

    def now(self):
        return datetime.now(self.tz)

    def date(self, seconds):
        return datetime.fromtimestamp(seconds, self.tz).strftime("%d.%m.%Y %H:%M")

    @property
    def manager(self):
        return int(setting(self.db, "manager", "0"))

    @property
    def managers(self):
        deputy = int(setting(self.db, "second_manager", "0"))
        return tuple(i for i in (self.manager, deputy) if i)

    def notify_managers(self, message, skip=None, *, markup=None, work_hours_only=True, task_id=None):
        for manager in self.managers:
            if manager != skip:
                queue(self.db, manager, message, markup, auto=work_hours_only, task_id=task_id)

    def manage_second(self, uid):
        deputy = int(setting(self.db, "second_manager", "0"))
        if deputy:
            key = secrets.token_hex(8)
            self.draft(uid, {"step":"revoke_manager", "key":key, "target":deputy})
            return queue(self.db, uid, f"Второй руководитель: ID {deputy}. Снять права руководителя?",
                         keyboard([[("Снять права", "revoke:"+key), ("Отмена", "no:"+key)]]))
        self.draft(uid, {"step":"invite_manager"})
        queue(self.db, uid, "Введите @логин второго руководителя. Вы получите личную ссылку для него. "
              "Новая ссылка заменит предыдущее приглашение.")

    def invite_second(self, uid, msg):
        if not HANDLE.fullmatch(msg):
            return queue(self.db, uid, "Введите один Telegram-логин в формате @username.")
        secret = secrets.token_urlsafe(24)
        put(self.db, "manager_invite", json.dumps({
            "handle":msg[1:].lower(), "digest":hashlib.sha256(secret.encode()).hexdigest(),
            "until":int(self.now().timestamp()) + 86400}))
        self.reset(uid)
        queue(self.db, uid, f"Перешлите {msg} ссылку и попросите нажать «Старт». Ссылка действует 24 часа."
              f"\nhttps://t.me/{setting(self.db, 'bot_name')}?start=m_{secret}")

    def accept_second(self, uid, handle, secret):
        invite = json.loads(setting(self.db, "manager_invite") or "{}")
        digest = hashlib.sha256(secret.encode()).hexdigest()
        if (not self.manager or uid == self.manager or len(self.managers) == 2 or
                invite.get("handle") != handle or self.now().timestamp() >= invite.get("until", 0) or
                not hmac.compare_digest(digest, invite.get("digest", ""))):
            return queue(self.db, uid, "Приглашение недействительно для этого аккаунта. Обратитесь к первому руководителю.")
        put(self.db, "second_manager", uid)
        put(self.db, "manager_invite", "")
        self.reset(uid)
        queue(self.db, self.manager, f"@{handle} подключён как второй руководитель.", auto=True)
        self.menu(uid)

    def draft(self, uid, value=None):
        if value is not None:
            self.db.execute("INSERT OR REPLACE INTO drafts VALUES(?,?)", (uid, json.dumps(value)))
        else:
            row = self.db.execute("SELECT body FROM drafts WHERE uid=?", (uid,)).fetchone()
            return json.loads(row[0]) if row else {}

    def reset(self, uid):
        self.db.execute("DELETE FROM drafts WHERE uid=?", (uid,))

    def menu(self, uid):
        rows = [[("Мои задачи", "list:0")]]
        if uid in self.managers:
            rows = [[("Поставить задачу", "new"), ("Все задачи", "list:0")],
                    [("Добавить сотрудника", "add"), ("Сотрудники", "team:0")],
                    [("Удалить сотрудника", "remove")]]
        if uid == self.manager:
            rows.append([("Второй руководитель", "manager2")])
        queue(self.db, uid, "Выберите действие.", keyboard(rows))

    def team(self, uid, page):
        entries = [f'{person(r)} · ID {r["uid"]} · подключён'  for r in self.db.execute("SELECT * FROM staff ORDER BY name")]
        entries += ["@" + r[0] + " · ожидает /start" for r in self.db.execute("SELECT handle FROM invites ORDER BY handle")]
        self.paged(uid, page, entries, "Сотрудники", "team")

    def paged(self, uid, page, items, title, action):
        page = min(page, max(0, (len(items)-1)//PAGE))
        nav = []
        if page:
            nav.append(("← Назад", f"{action}:{page-1}"))
        if (page+1)*PAGE < len(items):
            nav.append(("Далее →", f"{action}:{page+1}"))
        lines = items[page*PAGE:(page+1)*PAGE] or ["Пока пусто."]
        queue(self.db, uid, title + "\n\n" + "\n".join(lines), keyboard([nav]) if nav else None)

    def tasks(self, uid, page):
        manager = uid in self.managers
        rows = self.db.execute("""SELECT t.*, COUNT(a.uid) AS n, COUNT(CASE WHEN a.status=2 THEN 1 END) AS done,
            MIN(a.status) AS mine FROM tasks t LEFT JOIN assignments a ON a.task=t.id
            WHERE ? OR a.uid=? GROUP BY t.id ORDER BY (COUNT(CASE WHEN a.status=2 THEN 1 END)=COUNT(a.uid)),
            t.deadline,t.id""", (manager, uid)).fetchall()
        entries = []
        for r in rows:
            summary = " ".join(r["body"].split())
            status = f'готово {r["done"]}/{r["n"]}' if manager else STATUS[r["mine"]]
            if manager and not r["n"]:
                status = "без действующих исполнителей"
            entries.append(f'/task_{r["id"]} · {summary[:55]}\n{self.date(r["deadline"])} · {status}\n')
        self.paged(uid, page, entries, "Задачи · нажмите номер для подробностей", "list")

    def card(self, r):
        return (f'Задача №{r["task"]}\n{r["body"]}\n\nПриоритет: {PRIORITIES[r["priority"]]}'
                f'\nСрок: {self.date(r["deadline"])} ({self.tz.key})')

    def buttons(self, task):
        return keyboard([[(label, f"s:{task}:{i}") for i, label in enumerate(STATUS)],
                         [("Отправить комментарий", f"comment:{task}")]])

    def assignment(self, task, uid):
        return self.db.execute(JOIN + " WHERE a.task=? AND a.uid=?", (task, uid)).fetchone()

    def comment(self, uid, task, text=None):
        row = self.assignment(task, uid)
        if not row:
            self.reset(uid)
            return queue(self.db, uid, "Эта задача вам не назначена.")
        if text is None:
            self.draft(uid, {"step":"comment", "task":task})
            return queue(self.db, uid, f"Комментарий к задаче №{task}. Напишите руководителю одним сообщением "
                         "(до 1500 символов). Для отмены отправьте /cancel.", task_id=task)
        if not 1 <= len(text) <= 1500:
            return queue(self.db, uid, "Введите текст комментария длиной от 1 до 1500 символов или отправьте /cancel.", task_id=task)
        self.reset(uid)
        self.notify_managers(f"Комментарий от {person(row)} · /task_{task}\n{self.card(row)}\n\n{text}",
                             markup=keyboard([[("Снять с задачи", f"release:{task}:{uid}")]]),
                             work_hours_only=False, task_id=task)
        queue(self.db, uid, f"Комментарий к задаче №{task} принят для отправки руководителям.", task_id=task)

    def prepare_release(self, manager, task, employee):
        row = self.assignment(task, employee)
        if not row:
            return queue(self.db, manager, "Этот сотрудник уже не назначен на задачу.")
        key = secrets.token_hex(8)
        self.draft(manager, {"step":"release_confirm", "key":key, "task":task, "employee":employee})
        queue(self.db, manager, f"Снять {person(row)} с задачи №{task}?\n{row['body']}",
              keyboard([[("Да, снять", "release_ok:"+key), ("Отмена", "no:"+key)]]), task_id=task)

    def release(self, manager, d):
        task, employee = d["task"], d["employee"]
        self.reset(manager)
        row = self.assignment(task, employee)
        if not row:
            return queue(self.db, manager, "Этот сотрудник уже не назначен на задачу.")
        self.db.execute("INSERT INTO task_releases(task,uid,label,status) VALUES(?,?,?,?)",
                        (task, employee, person(row), row["status"]))
        self.db.execute("DELETE FROM assignments WHERE task=? AND uid=?", (task, employee))
        # Existing cards can still be opened from chat history. Actions recheck the assignment.
        queue(self.db, employee, f"Руководитель снял вас с задачи №{task}.", task_id=task)
        message = f"{person(row)} снят с задачи №{task} · /task_{task}."
        if not self.db.execute("SELECT 1 FROM assignments WHERE task=?", (task,)).fetchone():
            message += " У задачи больше нет действующих исполнителей."
        queue(self.db, manager, message, task_id=task)
        self.notify_managers(message, skip=manager, task_id=task)

    def prepare_delete(self, uid, task):
        row = self.db.execute("SELECT id AS task,* FROM tasks WHERE id=?", (task,)).fetchone()
        if not row:
            return queue(self.db, uid, "Задача уже удалена или недоступна.")
        key = secrets.token_hex(8)
        self.draft(uid, {"step": "delete_confirm", "key": key, "task": task})
        prompt = (f"{self.card(row)}\n\nУдалить задачу у всех участников? "
                  "Напоминания прекратятся. Отменить удаление будет нельзя.")
        buttons = keyboard([[("Да, удалить", "delete_ok:" + key), ("Отмена", "no:" + key)]])
        queue(self.db, uid, prompt, buttons, task_id=task)

    def delete_task(self, uid, task):
        db = self.db
        self.reset(uid)
        if not db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone():
            return queue(db, uid, "Задача уже удалена.")
        recipients = {row[0] for row in db.execute(
            "SELECT uid FROM assignments WHERE task=? AND announced=1", (task,))}
        recipients.update(self.managers)
        recipients.discard(uid)

        # SQLite can reuse a deleted rowid. Old Telegram buttons must never affect a new task.
        if task > int(setting(db, "last_deleted_task", 0)):
            put(db, "last_deleted_task", task)
        db.execute("DELETE FROM outbox WHERE task_id=?", (task,))
        db.execute("""DELETE FROM outbox WHERE body LIKE 'Задачи · нажмите номер для подробностей%'
                      AND instr(body, ?) > 0""", (f"\n/task_{task} · ",))
        db.execute("DELETE FROM assignments WHERE task=?", (task,))
        db.execute("DELETE FROM former_assignments WHERE task=?", (task,))
        db.execute("DELETE FROM task_releases WHERE task=?", (task,))
        db.execute("DELETE FROM settings WHERE k GLOB ?", (f"late:{task}:*",))
        db.execute("DELETE FROM tasks WHERE id=?", (task,))
        for draft in db.execute("SELECT uid,body FROM drafts").fetchall():
            if json.loads(draft["body"]).get("task") == task:
                self.reset(draft["uid"])

        queue(db, uid, f"Задача №{task} удалена. Остальные задачи — /tasks.")
        for recipient in recipients:
            queue(db, recipient, f"Руководитель удалил задачу №{task}.", auto=True)

    def detail(self, uid, task):
        rows = self.db.execute(JOIN + " WHERE a.task=? AND (? OR a.uid=?) ORDER BY s.name",
                               (task, uid in self.managers, uid)).fetchall()
        if uid in self.managers:
            task_row = self.db.execute("SELECT id AS task,* FROM tasks WHERE id=?", (task,)).fetchone()
            if not task_row:
                return queue(self.db, uid, "Задача недоступна.")
            lines = [person(r) + " — " + STATUS[r["status"]] for r in rows] or ["Без действующих исполнителей."]
            former = self.db.execute("SELECT label,status FROM former_assignments WHERE task=? ORDER BY label", (task,))
            lines.extend(f'{r["label"]} — {STATUS[r["status"]]} (сотрудник удалён)' for r in former)
            released = self.db.execute("SELECT label,status FROM task_releases WHERE task=? ORDER BY label", (task,))
            lines.extend(f'{r["label"]} — {STATUS[r["status"]]} (снят с задачи)' for r in released)
            actions = [[(f"Снять с задачи: {person(r)}", f'release:{task}:{r["uid"]}')] for r in rows]
            if any(r["uid"] == uid for r in rows):
                actions.append([("Отправить комментарий", f"comment:{task}")])
            actions.append([("Удалить задачу", f"delete:{task}")])
            queue(self.db, uid, self.card(task_row) + "\n\n" + "\n".join(lines), keyboard(actions), task_id=task)
        else:
            if not rows:
                return queue(self.db, uid, "Задача недоступна.")
            r = rows[0]
            queue(self.db, uid, self.card(r) + "\n\nВаш статус: " + STATUS[r["status"]], self.buttons(task), task_id=task)

    def status(self, uid, task, value):
        r = self.db.execute(JOIN + " WHERE a.task=? AND a.uid=?", (task, uid)).fetchone()
        if not r:
            return queue(self.db, uid, "Эта задача вам не назначена.")
        if r["status"] != value:
            self.db.execute("UPDATE assignments SET status=? WHERE task=? AND uid=?", (value, task, uid))
            left = self.db.execute("SELECT count(*) FROM assignments WHERE task=? AND status<>2", (task,)).fetchone()[0]
            note = "\nВсе исполнители завершили задачу." if left == 0 else ""
            self.notify_managers(f'{self.date(self.now().timestamp())} · {person(r)}\n'
                  f'{self.card(r)}\n\n{STATUS[r["status"]]} → {STATUS[value]}' + note, task_id=task)
        queue(self.db, uid, f"Задача №{task} · ваш статус: {STATUS[value]}.", self.buttons(task), task_id=task)

    def new(self, uid):
        if not self.db.execute("SELECT 1 FROM staff LIMIT 1").fetchone():
            return queue(self.db, uid, "Сначала добавьте сотрудника через /add и дождитесь его /start.")
        self.draft(uid, {"step": "people", "key": secrets.token_hex(4)})
        queue(self.db, uid, "Кому поручить задачу? Отправьте один или несколько @логинов через пробел. "
              "Список — /team. Отменить — /cancel.")

    def choose_removal(self, uid, target):
        db = self.db
        if HANDLE.fullmatch(target):
            handle = target[1:].lower()
            row = db.execute("SELECT * FROM staff WHERE handle=?", (handle,)).fetchone()
            pending = db.execute("SELECT 1 FROM invites WHERE handle=?", (handle,)).fetchone()
        elif re.fullmatch(r"[0-9]{1,18}", target):
            row = db.execute("SELECT * FROM staff WHERE uid=?", (int(target),)).fetchone()
            pending = None
        else:
            row = pending = None
        if not row and not pending:
            return queue(db, uid, "Сотрудник или приглашение не найдены. Проверьте /team и повторите ввод.")
        key = secrets.token_hex(8)
        d = {"step":"remove_confirm", "key":key}
        if row:
            d["employee"] = row["uid"]
            prompt = (f'Удалить {person(row)} (ID {row["uid"]})? Доступ к задачам и напоминания прекратятся. '
                      'История задач сохранится у руководителя.')
        else:
            d["invite"] = handle
            prompt = f"Отозвать приглашение для @{handle}?"
        self.draft(uid, d)
        queue(db, uid, prompt, keyboard([[("Да, удалить", "rm:"+key), ("Отмена", "no:"+key)]]))

    def remove(self, uid, d):
        db = self.db
        self.reset(uid)
        if "invite" in d:
            handle = d["invite"]
            changed = db.execute("DELETE FROM invites WHERE handle=?", (handle,)).rowcount
            return queue(db, uid, f"Приглашение для @{handle} отозвано." if changed else
                         "Приглашение уже изменилось. Проверьте /team и при необходимости повторите /remove.")
        employee = d["employee"]
        row = db.execute("SELECT * FROM staff WHERE uid=?", (employee,)).fetchone()
        if not row or employee in self.managers:
            return queue(db, uid, "Сотрудник недоступен для удаления.")
        label = person(row)
        db.execute("""INSERT INTO former_assignments(task,uid,label,status)
                      SELECT task,uid,?,status FROM assignments WHERE uid=?""", (label, employee))
        db.execute("DELETE FROM assignments WHERE uid=?", (employee,))
        db.execute("DELETE FROM invites WHERE handle=?", (row["handle"],))
        db.execute("DELETE FROM outbox WHERE uid=?", (employee,))
        db.execute("DELETE FROM staff WHERE uid=?", (employee,))
        queue(db, uid, f"{label} удалён из команды. Список сотрудников — /team.")

    def advance(self, uid, msg, d):
        step = d.get("step")
        if step == "invite_manager" and uid == self.manager:
            return self.invite_second(uid, msg)
        if step == "remove_target":
            return self.choose_removal(uid, msg)
        if step == "add":
            if not HANDLE.fullmatch(msg):
                return queue(self.db, uid, "Пришлите один Telegram-логин в формате @username.")
            handle = msg[1:].lower()
            self.db.execute("INSERT OR IGNORE INTO invites VALUES(?)", (handle,))
            self.reset(uid)
            queue(self.db, uid, f"Отправьте @{handle} ссылку https://t.me/{setting(self.db, 'bot_name')}. "
                  "Попросите нажать «Старт» или отправить /start, даже если чат уже открыт.")
        elif step == "people":
            handles = list(dict.fromkeys(msg.lower().replace(",", " ").split()))
            if not 1 <= len(handles) <= 25:
                return queue(self.db, uid, "Укажите от 1 до 25 логинов.")
            people = []
            for h in handles:
                r = self.db.execute("SELECT uid FROM staff WHERE handle=?", (h[1:],)).fetchone()
                if not HANDLE.fullmatch(h) or not r:
                    return queue(self.db, uid, f"Не нашёл подключённого сотрудника {h[:40]}. Проверьте /team и повторите весь список.")
                people.append(r[0])
            d.update(people=people, step="body")
            self.draft(uid, d)
            queue(self.db, uid, "Что нужно сделать? Отправьте текст задачи одним сообщением (до 1500 символов).")
        elif step == "body":
            if not 1 <= len(msg) <= 1500:
                return queue(self.db, uid, "Текст задачи должен содержать от 1 до 1500 символов.")
            d.update(body=msg, step="priority")
            self.draft(uid, d)
            queue(self.db, uid, "Выберите приоритет.", keyboard([[(p, f'p:{d["key"]}:{i}')] for i,p in enumerate(PRIORITIES)]))
        elif step == "deadline":
            try:
                local = datetime.strptime(msg, "%d.%m.%Y %H:%M").replace(tzinfo=self.tz)
                stamp = int(local.timestamp())
                if stamp <= self.now().timestamp() or self.date(stamp) != msg:
                    raise ValueError
            except (ValueError, OverflowError, OSError):
                return queue(self.db, uid, "Нужны будущие дата и время в формате ДД.ММ.ГГГГ ЧЧ:ММ.")
            names = self.assignees(uid, d)
            if not names:
                return
            d.update(deadline=stamp, step="confirm")
            self.draft(uid, d)
            queue(self.db, uid, f'{d["body"]}\n\nКому: {", ".join(names)}\nПриоритет: {PRIORITIES[d["priority"]]}'
                  f'\nСрок: {self.date(stamp)} ({self.tz.key})',
                  keyboard([[("Поставить задачу", "ok:"+d["key"]), ("Отменить", "no:"+d["key"])]]))
        elif step:
            queue(self.db, uid, "Нажмите кнопку под предыдущим сообщением или введите /cancel.")
        else:
            self.menu(uid)

    def assignees(self, uid, d):
        names = []
        for employee in d["people"]:
            row = self.db.execute("SELECT * FROM staff WHERE uid=?", (employee,)).fetchone()
            if not row:
                self.reset(uid)
                queue(self.db, uid, "Состав команды изменился. Начните заново через /new и выберите действующих сотрудников.")
                return None
            names.append(person(row))
        return names

    def confirm(self, uid, d):
        names = self.assignees(uid, d)
        if not names:
            return
        now = int(self.now().timestamp())
        if d["deadline"] <= now:
            d["step"] = "deadline"
            self.draft(uid, d)
            return queue(self.db, uid, "Срок уже наступил. Введите новый срок.")
        last_deleted = int(setting(self.db, "last_deleted_task", 0))
        task = self.db.execute("""INSERT INTO tasks(id,body,priority,deadline,created)
                                  SELECT MAX(COALESCE(MAX(id),0),?) + 1, ?,?,?,? FROM tasks""",
                               (last_deleted, d["body"], d["priority"], d["deadline"], now)).lastrowid
        self.db.executemany("INSERT INTO assignments(task,uid) VALUES(?,?)", [(task,i) for i in d["people"]])
        self.reset(uid)
        self.notify_managers(f'Новая задача №{task} · /task_{task}\n{d["body"]}\nКому: {", ".join(names)}'
                             f'\nПриоритет: {PRIORITIES[d["priority"]]}\nСрок: {self.date(d["deadline"])}', skip=uid, work_hours_only=False, task_id=task)
        queue(self.db, uid, f'Задача №{task} поставлена. Исполнителей: {len(d["people"])}. '
              f'Статусы: /task_{task}', task_id=task)

    def handle(self, update):
        cb = update.get("callback_query", {})
        msg = cb.get("message", {}) if cb else update.get("message", {})
        if msg.get("chat", {}).get("type") != "private":
            return
        user = cb.get("from", {}) if cb else msg.get("from", {})
        uid = user.get("id")
        if not uid or uid != msg["chat"]["id"]:
            return
        data = cb.get("data", "")
        raw = msg.get("text", "").strip() if not cb else ""
        cmd = raw.split(maxsplit=1)[0].split("@")[0].lower() if raw.startswith("/") else ""
        handle = user.get("username", "").lower()
        name = user.get("first_name", "Сотрудник")[:64]
        db = self.db
        if handle:
            # A recycled username must never select the previous owner.
            db.execute("UPDATE staff SET handle=NULL WHERE handle=? AND uid<>?", (handle, uid))
        db.execute("UPDATE staff SET handle=?,name=? WHERE uid=?", (handle or None, name, uid))
        if cmd == "/claim":
            token = raw.partition(" ")[2]
            digest = hashlib.sha256(token.encode()).hexdigest()
            if not self.manager and token and hmac.compare_digest(digest, os.getenv("CLAIM_HASH", "")):
                put(db, "manager", uid)
                return self.menu(uid)
            return queue(db, uid, "Код недействителен или руководитель уже подключён.")
        start_args = raw.split(maxsplit=1)
        if cmd == "/start" and len(start_args) == 2 and start_args[1].startswith("m_"):
            return self.accept_second(uid, handle, start_args[1][2:])
        if cmd == "/start":
            db.execute("UPDATE assignments SET retry=0 WHERE uid=?", (uid,))
            db.execute("UPDATE outbox SET retry=0 WHERE uid=?", (uid,))
        is_manager = uid in self.managers
        if cmd == "/start" and handle and not is_manager:
            invited = db.execute("DELETE FROM invites WHERE handle=?", (handle,)).rowcount
            if invited:
                db.execute("""INSERT INTO staff(uid,handle,name) VALUES(?,?,?)
                              ON CONFLICT(uid) DO UPDATE SET handle=excluded.handle,name=excluded.name""",
                           (uid,handle,name))
                self.notify_managers(f"@{handle} подключён и может получать задачи.")
        if not is_manager and not db.execute("SELECT 1 FROM staff WHERE uid=?", (uid,)).fetchone():
            return queue(db, uid, "Попросите руководителя добавить ваш текущий @логин, затем отправьте /start.")
        d = self.draft(uid)
        if re.fullmatch(r"comment:\d{1,15}", data):
            return self.comment(uid, int(data.split(":")[1]))
        if d.get("step") == "comment":
            if cmd == "/cancel":
                self.reset(uid)
                return queue(db, uid, "Комментарий отменён.")
            if not cmd and not cb:
                return self.comment(uid, d["task"], raw)
            self.reset(uid)
        if cmd in ("/start", "/help", "/menu"):
            return self.menu(uid)
        if cmd == "/tasks" or re.fullmatch(r"list:\d{1,8}", data):
            return self.tasks(uid, int(data.split(":")[1]) if data else 0)
        if re.fullmatch(r"/task_\d{1,15}", cmd):
            return self.detail(uid, int(cmd[6:]))
        if re.fullmatch(r"s:\d{1,15}:[012]", data):
            _, task, value = data.split(":")
            return self.status(uid, int(task), int(value))
        if not is_manager:
            return self.menu(uid)
        if re.fullmatch(r"delete:\d{1,15}", data):
            return self.prepare_delete(uid, int(data.split(":")[1]))
        if re.fullmatch(r"release:\d{1,15}:\d{1,18}", data):
            _, task, employee = data.split(":")
            return self.prepare_release(uid, int(task), int(employee))
        if uid == self.manager and (cmd == "/manager" or data == "manager2"):
            return self.manage_second(uid)
        if cmd == "/team" or re.fullmatch(r"team:\d{1,8}", data):
            return self.team(uid, int(data.split(":")[1]) if data else 0)
        if cmd == "/new" or data == "new":
            return self.new(uid)
        if cmd == "/remove" or data == "remove":
            self.draft(uid, {"step":"remove_target"})
            arg = raw.split(maxsplit=1)
            if cmd == "/remove" and len(arg) == 2:
                return self.choose_removal(uid, arg[1].strip())
            return queue(db, uid, "Кого удалить? Отправьте @логин или числовой ID из /team. Отмена — /cancel.")
        if cmd == "/add" or data == "add":
            self.draft(uid, {"step":"add"})
            return queue(db, uid, "Отправьте Telegram-логин сотрудника, например @ivan_petrov.")
        if cmd == "/cancel":
            self.reset(uid)
            return queue(db, uid, "Ввод отменён. Главное меню — /menu.")
        d = self.draft(uid)
        if data:
            bits = data.split(":")
            if len(bits) >= 2 and bits[1] == d.get("key"):
                if bits[0] == "p" and len(bits)==3 and bits[2] in ("0","1","2") and d.get("step")=="priority":
                    d.update(priority=int(bits[2]), step="deadline")
                    self.draft(uid, d)
                    example = (self.now()+timedelta(days=1)).replace(hour=17,minute=0)
                    return queue(db, uid, f'Когда срок? Формат ДД.ММ.ГГГГ ЧЧ:ММ ({self.tz.key}). '
                                 f'Например, {example:%d.%m.%Y %H:%M}.')
                if (d.get("step") == "revoke_manager" and bits[0] == "revoke" and uid == self.manager
                        and str(d["target"]) == setting(db, "second_manager")):
                    former = d["target"]
                    put(db, "second_manager", 0)
                    db.execute("DELETE FROM outbox WHERE uid=?", (former,))
                    self.reset(former)
                    self.reset(uid)
                    queue(db, former, "Ваши права второго руководителя сняты.")
                    return queue(db, uid, "Права второго руководителя сняты.")
                if d.get("step") == "confirm" and bits[0] == "ok":
                    return self.confirm(uid, d)
                if d.get("step") == "delete_confirm" and bits[0] == "delete_ok":
                    return self.delete_task(uid, d["task"])
                if d.get("step") == "delete_confirm" and bits[0] == "no":
                    self.reset(uid)
                    return queue(db, uid, "Удаление отменено.")
                if d.get("step") == "release_confirm" and bits[0] == "release_ok":
                    return self.release(uid, d)
                if d.get("step") == "remove_confirm" and bits[0] == "rm":
                    return self.remove(uid, d)
                if d.get("step") in ("confirm", "remove_confirm", "revoke_manager", "release_confirm") and bits[0] == "no":
                    self.reset(uid)
                    return queue(db, uid, "Черновик отменён.")
            return queue(db, uid, "Эта кнопка уже неактуальна. Главное меню — /menu.")
        if cmd:
            return self.menu(uid)
        if not raw:
            return queue(db, uid, "Пришлите текстовое сообщение.")
        self.advance(uid, raw, d)


class APIError(Exception):
    def __init__(self, code, retry=0):
        self.code, self.retry = code, retry
        super().__init__(f"Telegram API: {code}")


class Telegram:
    def __init__(self, token):
        self.base = "https://api.telegram.org/bot" + token + "/"

    def __call__(self, method, **params):
        request = urllib.request.Request(self.base+method, data=json.dumps(params).encode(),
                                         headers={"Content-Type":"application/json"})
        try:
            with urllib.request.urlopen(request, timeout=16) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                result = json.load(error)
            except (ValueError, OSError):
                raise APIError(error.code) from None
        except (OSError, ValueError):
            raise APIError(503) from None
        if not result.get("ok"):
            raise APIError(result.get("error_code", 503), result.get("parameters", {}).get("retry_after", 0))
        return result["result"]


def delay(error):
    return max(1, error.retry or (3600 if error.code == 403 else 30))


def send_queue(app, api):
    db = app.db
    now = app.now()
    day = working(now)
    rows = db.execute("""SELECT o.* FROM outbox o WHERE o.retry<=? AND (? OR o.auto=0)
                         AND NOT EXISTS (SELECT 1 FROM outbox prev WHERE prev.uid=o.uid AND prev.id<o.id
                                         AND (? OR prev.auto=0)) ORDER BY o.id LIMIT 40""",
                      (int(now.timestamp()), day, day)).fetchall()
    for r in rows:
        now = app.now()
        if r["auto"] and not working(now):
            continue
        try:
            params = {"chat_id":r["uid"], "text":r["body"]}
            if r["markup"]:
                params["reply_markup"] = json.loads(r["markup"])
            api("sendMessage", **params)
        except APIError as error:
            with db:
                db.execute("UPDATE outbox SET retry=? WHERE id=?", (int(now.timestamp())+delay(error), r["id"]))
            if error.code == 429:
                raise
            continue
        with db:
            db.execute("DELETE FROM outbox WHERE id=?", (r["id"],))


def deliver(app, api):
    db = app.db
    now = app.now()
    rows = db.execute(JOIN + """ WHERE a.status<>2 AND (a.announced=0 OR (? AND a.late_sent=0))
                                ORDER BY a.retry,t.deadline,a.task,a.uid""", (working(now),)).fetchall()
    sent = 0
    for r in rows:
        now = app.now()
        if sent >= 30:
            return
        clock = int(now.timestamp())
        if working(now) and clock >= r["deadline"] and not r["late_sent"]:
            key = f'late:{r["task"]}:{r["uid"]}'
            with db:
                if not setting(db,key):
                    app.notify_managers(f'Срок прошёл · {person(r)}\n{app.card(r)}\nСтатус: {STATUS[r["status"]]}', task_id=r["task"])
                    put(db,key,"1")
        if r["retry"] > clock:
            continue
        notice = due_notice(r, now)
        if not notice:
            continue
        title, changes = notice
        try:
            api("sendMessage", chat_id=r["uid"], text=title+"\n\n"+app.card(r)+"\nВаш статус: "+STATUS[r["status"]],
                reply_markup=app.buttons(r["task"]))
        except APIError as error:
            with db:
                db.execute("UPDATE assignments SET retry=? WHERE task=? AND uid=?",
                           (clock + delay(error), r["task"], r["uid"]))
                if error.code in (400,403) and not r["retry"]:
                    app.notify_managers(f'Карточка №{r["task"]} не доставлена сотруднику {person(r)}. '
                          'Попросите открыть чат, разблокировать бота и нажать /start. Бот повторит отправку.', task_id=r["task"])
            if error.code == 429:
                raise
            continue
        sent += 1
        changes["retry"] = 0
        fields = ", ".join(column+"=?" for column in changes)
        with db:
            db.execute("UPDATE assignments SET "+fields+" WHERE task=? AND uid=?",
                       (*changes.values(), r["task"], r["uid"]))


def consume(app, update):
    db = app.db
    with db:
        app.handle(update)
        put(db, "last_poll_update", time.time())
        put(db, "offset", update["update_id"]+1)


def run():
    token = os.environ["BOT_TOKEN"]
    api = Telegram(token)
    db = connect(Path(os.environ.get("STATE_DIRECTORY", ".")) / "tasks.sqlite3")
    app = Desk(db, ZoneInfo(os.getenv("BOT_TIMEZONE", "Europe/Moscow")))
    with db:
        put(db, "bot_name", api("getMe")["username"])
    logging.info("Бот запущен. Часовой пояс %s", app.tz.key)
    while True:
        try:
            # Telegram may choose a new random update id after a week of inactivity.
            offset = int(setting(db,"offset","0")) if time.time()-float(setting(db,"last_poll_update","0")) < 6*86400 else 0
            updates = api("getUpdates", offset=offset, timeout=3, limit=30, allowed_updates=["message","callback_query"])
            for update in updates:
                consume(app, update)
                if update.get("callback_query"):
                    try:
                        api("answerCallbackQuery", callback_query_id=update["callback_query"]["id"])
                    except APIError:
                        pass
            send_queue(app, api)
            deliver(app, api)
        except APIError as error:
            logging.warning("Ошибка Telegram %d. Повтор через %d с.", error.code, delay(error))
            time.sleep(delay(error))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    run()
