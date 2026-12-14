"""Offline acceptance checks. No token, network or time-based waiting needed."""
import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo
from bot import APIError, Desk, JOIN, SLOTS, connect, consume, deliver, due_notice, put, send_queue, setting

TZ = ZoneInfo("Europe/Moscow")


class Checks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "bot.db"
        self.open_db()
        self.set_time("2026-12-07 09:00")
        self.sent = []
        self.i = 0

    def open_db(self):
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        self.app = Desk(self.db, TZ)
        self.app.now = lambda: self.clock

    def set_time(self, stamp):
        self.clock = datetime.fromisoformat(stamp).replace(tzinfo=TZ)

    def api(self, method, **kw):
        self.assertEqual(method, "sendMessage")
        self.sent.append(kw)

    def chat(self, uid, value, button=False, private=True):
        self.i += 1
        sender = {"id":uid,"username":{1:"manager",2:"Alice",3:"Boris",4:"Guest"}[uid],"first_name":"Имя"}
        msg = {"chat":{"id":uid,"type":"private" if private else "group"},"from":sender,"text":value}
        u = {"callback_query":{"from":sender,"message":msg,"data":value}} if button else {"message":msg}
        consume(self.app, {"update_id":self.i, **u})

    def team(self):
        with patch.dict(os.environ, {"CLAIM_HASH":hashlib.sha256(b"private-secret").hexdigest()}):
            self.chat(4,"/claim wrong")
            self.chat(1,"/claim private-secret")
            self.chat(4,"/claim private-secret")
        self.assertEqual(self.app.manager,1)
        for uid, name in [(2,"Alice"),(3,"Boris")]:
            self.chat(1,"/add")
            self.chat(1,"@"+name)
            self.chat(uid,"/start")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM staff").fetchone()[0],2)

    def make_task(self, deadline="10.12.2026 15:00", priority=2):
        self.chat(1,"/new")
        self.chat(1,"@Alice, @Boris")
        self.chat(1,"Подготовить отчёт по продажам.")
        key = self.app.draft(1)["key"]
        self.chat(1,f"p:{key}:{priority}",True)
        self.chat(1,deadline)
        self.chat(1,"ok:"+key,True)
        self.chat(1,"ok:"+key,True)
        self.assertEqual(self.db.execute("SELECT count(*) FROM tasks").fetchone()[0],1)

    def row(self):
        return self.db.execute(JOIN + " WHERE a.uid=2").fetchone()

    def test_manager_invitation_permissions_and_status(self):
        self.team()
        self.make_task()
        self.chat(4,"s:1:2",True)
        self.chat(2,"s:1:2",True,private=False)
        self.assertEqual(self.row()["status"],0)
        self.chat(2,"s:1:1",True)
        self.chat(2,"s:1:1",True)
        self.chat(2,"s:1:2",True)
        self.chat(3,"s:1:2",True)
        self.assertEqual(self.row()["status"],2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox WHERE body LIKE '% → %'").fetchone()[0],3)
        self.assertIn("Все исполнители", self.db.execute("SELECT body FROM outbox WHERE body LIKE '%Все исполнители%'").fetchone()[0])
        deliver(self.app,self.api)
        self.assertFalse(self.sent)

    def test_daily_schedule_all_priorities_and_restart(self):
        self.team()
        self.make_task()
        for priority, hours in enumerate(SLOTS):
            with self.subTest(priority=priority), self.db:
                self.db.execute("UPDATE tasks SET priority=?", (priority,))
                self.db.execute("UPDATE assignments SET announced=0,last_slot=0")
                self.set_time("2026-12-07 09:00")
                self.sent.clear()
                deliver(self.app,self.api)
                self.assertEqual(len(self.sent),2)
                for hour in range(10,18):
                    self.set_time(f"2026-12-07 {hour}:00")
                    before = len(self.sent)
                    deliver(self.app,self.api)
                    deliver(self.app,self.api)
                    self.assertEqual(len(self.sent)-before, 2 if hour in hours else 0)
        self.db.close()
        self.open_db()
        self.sent.clear()
        deliver(self.app,self.api)
        self.assertFalse(self.sent)
        self.set_time("2026-12-08 10:00")
        deliver(self.app,self.api)
        self.assertEqual(len(self.sent),2)

    def test_night_and_morning_due(self):
        self.team()
        self.set_time("2026-12-07 18:00")
        self.make_task("08.12.2026 09:30")
        deliver(self.app,self.api)
        self.assertEqual([x["chat_id"] for x in self.sent], [2,3])
        self.assertTrue(all(x["text"].startswith("Новая задача") for x in self.sent))
        self.assertTrue(self.row()["announced"])
        self.assertFalse(self.row()["final_sent"])
        self.set_time("2026-12-08 08:59")
        self.sent.clear()
        deliver(self.app,self.api)
        self.assertFalse(self.sent)
        self.set_time("2026-12-08 09:00")
        self.sent.clear()
        deliver(self.app,self.api)
        self.assertEqual(len(self.sent),2)
        self.assertIn("Последнее напоминание",self.sent[0]["text"])
        self.set_time("2026-12-08 09:30")
        deliver(self.app,self.api)
        self.assertIn("Срок прошёл", self.sent[-1]["text"])
        deliver(self.app,self.api)
        self.assertEqual(len(self.sent),4)

    def test_final_warning_previous_day(self):
        self.team()
        self.make_task("08.12.2026 09:45")
        self.set_time("2026-12-07 17:58")
        deliver(self.app,self.api)
        self.assertFalse(self.row()["final_sent"])
        self.set_time("2026-12-07 17:59")
        deliver(self.app,self.api)
        self.assertTrue(self.row()["final_sent"])

    def test_duplicate_slot_and_hour_warning(self):
        self.team()
        self.make_task("07.12.2026 14:00")
        deliver(self.app,self.api)
        self.set_time("2026-12-07 13:00")
        self.sent.clear()
        deliver(self.app,self.api)
        self.assertEqual(len(self.sent),2)
        self.assertIn("Последнее напоминание",self.sent[0]["text"])
        self.assertTrue(self.row()["last_slot"])
        self.assertIsNone(due_notice(self.row(),self.clock))

    def test_failure_does_not_confirm_delivery(self):
        self.team()
        self.make_task()
        def blocked(method, **params):
            raise APIError(403)
        deliver(self.app,blocked)
        self.assertFalse(self.row()["announced"])
        self.assertGreater(self.row()["retry"],0)
        self.chat(2,"/start")
        deliver(self.app,self.api)
        self.assertTrue(self.row()["announced"])
        self.assertEqual(len(self.sent),1)

    def test_manager_status_queued_overnight(self):
        self.team()
        self.make_task()
        self.db.execute("DELETE FROM outbox")
        self.db.commit()
        self.set_time("2026-12-07 21:00")
        self.chat(2,"s:1:1",True)
        send_queue(self.app,self.api)
        self.assertEqual([x["chat_id"] for x in self.sent], [2])
        self.set_time("2026-12-08 09:00")
        send_queue(self.app,self.api)
        manager_reply = next(m for m in self.sent if m["chat_id"]==1)
        self.assertIn("Не начато → В работе",manager_reply["text"])

    def test_remove_blocks_old_cards_and_preserves_task_history(self):
        self.team()
        self.make_task()
        self.chat(2,"s:1:1",True)
        self.chat(1,"/remove @Alice")
        key = self.app.draft(1)["key"]
        self.chat(3,"rm:"+key,True)
        self.assertIsNotNone(self.row())
        self.chat(1,"rm:"+key,True)
        self.assertIsNone(self.row())
        self.assertFalse(self.db.execute("SELECT 1 FROM outbox WHERE uid=2").fetchone())
        deliver(self.app,self.api)
        self.assertEqual([m["chat_id"] for m in self.sent],[3])
        self.chat(2,"s:1:2",True)
        self.chat(2,"/start")
        self.assertFalse(self.db.execute("SELECT 1 FROM staff WHERE uid=2").fetchone())
        self.chat(3,"s:1:2",True)
        self.chat(1,"/remove 3")
        self.chat(1,"rm:"+self.app.draft(1)["key"],True)
        self.chat(1,"/tasks")
        self.chat(1,"/task_1")
        lines = [r[0] for r in self.db.execute("SELECT body FROM outbox WHERE uid=1 ORDER BY id DESC LIMIT 2")]
        self.assertIn("@alice — В работе (сотрудник удалён)",lines[0])
        self.assertIn("@boris — Готово (сотрудник удалён)",lines[0])
        self.assertIn("без действующих исполнителей",lines[1])
        self.chat(1,"/add")
        self.chat(1,"@Alice")
        self.chat(2,"/start")
        self.chat(2,"/task_1")
        self.assertEqual(self.db.execute("SELECT body FROM outbox WHERE uid=2 ORDER BY id DESC LIMIT 1").fetchone()[0],
                         "Задача недоступна.")
        self.chat(1,"rm:"+key,True)
        self.assertTrue(self.db.execute("SELECT 1 FROM staff WHERE uid=2").fetchone())

    def test_remove_invite_and_cancel(self):
        self.team()
        self.chat(1,"remove",True)
        self.chat(1,"@Alice")
        self.chat(1,"no:"+self.app.draft(1)["key"],True)
        self.assertTrue(self.db.execute("SELECT 1 FROM staff WHERE uid=2").fetchone())
        self.chat(1,"/add")
        self.chat(1,"@guest")
        self.chat(1,"/remove @guest")
        self.chat(1,"rm:"+self.app.draft(1)["key"],True)
        self.chat(4,"/start")
        self.assertFalse(self.db.execute("SELECT 1 FROM staff WHERE uid=4").fetchone())

    def second_link(self, handle):
        self.chat(1, "/manager")
        self.chat(1, handle)
        text = self.db.execute("SELECT body FROM outbox WHERE uid=1 ORDER BY id DESC LIMIT 1").fetchone()[0]
        return "/start " + text.rsplit("?start=", 1)[1]

    def test_second_manager_create_view_and_notifications(self):
        self.team()
        link = self.second_link("@Guest")
        self.chat(3, link)
        self.assertEqual(self.app.managers, (1,))
        self.chat(4, link)
        self.db.close()
        self.open_db()
        self.assertEqual(self.app.managers, (1,4))
        self.chat(1, "/new")
        self.chat(4, "/new")
        self.chat(4, "@Alice")
        self.chat(4, "Задача второго руководителя")
        key = self.app.draft(4)["key"]
        self.chat(4, "p:"+key+":2", True)
        self.chat(4, "07.12.2026 15:00")
        self.chat(4, "ok:"+key, True)
        self.assertEqual(self.app.draft(1)["step"], "people")
        self.assertTrue(self.db.execute("SELECT 1 FROM outbox WHERE uid=1 AND body LIKE 'Новая задача №1%'").fetchone())
        for uid in (1,4):
            self.chat(uid, "/task_1")
            self.assertIn("@alice", self.db.execute("SELECT body FROM outbox WHERE uid=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()[0])
        self.chat(2, "s:1:1", True)
        self.set_time("2026-12-07 15:01")
        deliver(self.app, self.api)
        for pattern in ("% → %","Срок прошёл%"):
            ids = [r[0] for r in self.db.execute("SELECT uid FROM outbox WHERE body LIKE ? ORDER BY uid",(pattern,))]
            self.assertEqual(ids, [1,4])
        self.chat(4, "/manager")
        self.assertNotEqual(self.app.draft(4).get("step"),"revoke_manager")
        self.chat(1, "/manager")
        self.chat(1, "revoke:"+self.app.draft(1)["key"], True)
        self.chat(4, link)
        self.chat(4, "/task_1")
        self.assertEqual(self.app.managers, (1,))
        self.assertFalse(self.db.execute("SELECT 1 FROM outbox WHERE uid=4 AND body LIKE '%Задача второго%'").fetchone())

    def test_second_invite_expiry_replacement_and_concurrent_staff_removal(self):
        self.team()
        old = self.second_link("@Guest")
        latest = self.second_link("@Guest")
        self.chat(4, old)
        self.assertEqual(self.app.managers, (1,))
        self.set_time("2026-12-08 09:00")
        self.chat(4, latest)
        self.assertEqual(self.app.managers, (1,))
        self.chat(4, self.second_link("@Guest"))
        self.chat(4, "/new")
        self.chat(4, "@Alice")
        self.chat(4, "Проверить")
        key = self.app.draft(4)["key"]
        self.chat(4, "p:"+key+":0", True)
        self.chat(4, "10.12.2026 15:00")
        self.chat(1, "/remove @Alice")
        self.chat(1, "rm:"+self.app.draft(1)["key"], True)
        self.chat(4, "ok:"+key, True)
        self.assertFalse(self.db.execute("SELECT 1 FROM tasks").fetchone())
        self.assertFalse(self.app.draft(4))

    def test_night_wizard_and_comments_bypass_deferred_notifications(self):
        self.team()
        self.chat(4, self.second_link("@Guest"))
        self.db.execute("DELETE FROM outbox")
        self.set_time("2026-12-07 23:55")
        self.app.notify_managers("Дневное обновление")
        def step(value, expected, button=False):
            self.chat(1,value,button)
            self.sent.clear()
            send_queue(self.app,self.api)
            self.assertTrue(any(x["chat_id"]==1 and expected in x["text"] for x in self.sent))
            self.assertFalse(any(x["text"]=="Дневное обновление" for x in self.sent))
        step("/new","Кому")
        step("@Alice","Что нужно")
        step("Задача на ночь","приоритет")
        key = self.app.draft(1)["key"]
        step("p:"+key+":2","Когда срок",True)
        step("08.12.2026 01:00","Задача на ночь")
        step("ok:"+key,"поставлена",True)
        self.sent.clear()
        deliver(self.app,self.api)
        self.assertEqual(self.sent[0]["chat_id"],2)
        self.assertEqual(self.sent[0]["reply_markup"]["inline_keyboard"][1][0]["callback_data"],"comment:1")
        self.chat(2,"comment:1",True)
        self.sent.clear()
        send_queue(self.app,self.api)
        self.assertIn("Комментарий к задаче №1",self.sent[0]["text"])
        self.chat(2,"Это задача другого отдела")
        self.sent.clear()
        send_queue(self.app,self.api)
        comments=[m for m in self.sent if "Это задача другого отдела" in m["text"]]
        self.assertEqual({m["chat_id"] for m in comments},{1,4})
        self.assertTrue(all("@alice" in m["text"] and "release:1:2" in str(m["reply_markup"]) for m in comments))
        self.assertFalse(self.app.draft(2))
        self.set_time("2026-12-08 01:01")
        self.sent.clear()
        deliver(self.app,self.api)
        self.assertFalse(self.sent)
        self.assertFalse(self.row()["late_sent"])

    def test_release_one_assignment_permissions_and_history(self):
        self.team()
        self.make_task()
        self.chat(4, self.second_link("@Guest"))
        self.chat(1,"/new")
        self.chat(1,"@Alice")
        self.chat(1,"Вторая задача")
        key=self.app.draft(1)["key"]
        self.chat(1,"p:"+key+":0",True)
        self.chat(1,"10.12.2026 17:00")
        self.chat(1,"ok:"+key,True)
        self.chat(3,"release:1:2",True)
        self.assertFalse(self.app.draft(3))
        self.chat(2,"comment:1",True)
        self.chat(4,"release:1:2",True)
        key=self.app.draft(4)["key"]
        self.chat(4,"no:"+key,True)
        self.chat(4,"release_ok:"+key,True)
        self.assertIsNotNone(self.app.assignment(1,2))
        self.chat(4,"release:1:2",True)
        key=self.app.draft(4)["key"]
        self.chat(4,"release_ok:"+key,True)
        self.chat(4,"release_ok:"+key,True)
        self.chat(2,"запоздавший комментарий")
        self.chat(2,"s:1:2",True)
        self.assertFalse(self.db.execute("SELECT 1 FROM outbox WHERE body LIKE '%запоздавший%'").fetchone())
        self.db.close()
        self.open_db()
        self.assertIsNone(self.app.assignment(1,2))
        self.assertIsNotNone(self.app.assignment(2,2))
        self.assertIsNotNone(self.app.assignment(1,3))
        deliver(self.app,self.api)
        self.assertEqual([(m["chat_id"],m["text"].splitlines()[2]) for m in self.sent],
                         [(3,"Задача №1"),(2,"Задача №2")])
        self.chat(1,"/task_1")
        self.assertIn("@alice — Не начато (снят с задачи)",self.db.execute(
            "SELECT body FROM outbox WHERE uid=1 ORDER BY id DESC LIMIT 1").fetchone()[0])

    def test_comment_cancel_and_unassigned_worker(self):
        self.team()
        self.make_task()
        self.chat(2,"comment:1",True)
        self.chat(2,"/cancel")
        self.chat(2,"Отменённый текст")
        self.chat(3,"comment:999",True)
        self.chat(3,"Чужая задача")
        self.assertFalse(self.db.execute("SELECT 1 FROM outbox WHERE body LIKE 'Комментарий от %'").fetchone())

    def test_delete_requires_manager_and_live_confirmation(self):
        self.team()
        self.make_task()
        for uid in (1, 2):
            self.chat(uid, "/task_1")
            markup = self.db.execute("SELECT markup FROM outbox WHERE uid=? ORDER BY id DESC LIMIT 1",
                                     (uid,)).fetchone()[0]
            actions = [b["callback_data"] for row in json.loads(markup)["inline_keyboard"] for b in row]
            self.assertEqual("delete:1" in actions, uid == 1)
        self.chat(2, "delete:1", True)
        self.assertFalse(self.app.draft(2))
        self.chat(1, "delete:1", True)
        key = self.app.draft(1)["key"]
        self.chat(2, "delete_ok:" + key, True)
        self.chat(1, "no:" + key, True)
        self.chat(1, "delete_ok:" + key, True)
        self.assertIsNotNone(self.app.assignment(1, 2))
        self.chat(1, "delete:1", True)
        self.chat(1, "delete_ok:" + self.app.draft(1)["key"], True)
        self.assertFalse(self.db.execute("SELECT 1 FROM tasks").fetchone())
        self.db.close()
        self.open_db()
        self.make_task()
        self.chat(2, "s:1:2", True)
        self.chat(1, "delete:1", True)
        self.assertFalse(self.app.draft(1))
        self.assertEqual(self.app.assignment(2, 2)["status"], 0)

    def test_second_manager_deletes_once_and_cancels_pending_delivery(self):
        self.team()
        self.chat(4, self.second_link("@Guest"))
        self.make_task()
        deliver(self.app, self.api)
        self.sent.clear()
        self.db.execute("DELETE FROM outbox")
        self.set_time("2026-12-07 21:00")
        self.chat(2, "s:1:1", True)
        self.chat(3, "comment:1", True)
        self.chat(1, "/tasks")
        self.chat(1, "delete:1", True)
        first = self.app.draft(1)["key"]
        self.chat(4, "delete:1", True)
        second = self.app.draft(4)["key"]
        self.chat(4, "delete_ok:" + second, True)
        self.assertFalse(self.app.draft(3))
        self.assertFalse(self.db.execute("SELECT 1 FROM outbox WHERE task_id=1").fetchone())
        send_queue(self.app, self.api)
        self.assertEqual([m["chat_id"] for m in self.sent], [4])
        self.assertIn("удалена", self.sent[0]["text"])
        self.chat(1, "delete_ok:" + first, True)
        self.chat(4, "delete_ok:" + second, True)
        self.sent.clear()
        self.set_time("2026-12-11 12:00")
        deliver(self.app, self.api)
        self.assertFalse(self.sent)
        send_queue(self.app, self.api)
        notices = [m["chat_id"] for m in self.sent if "удалил задачу №1" in m["text"]]
        self.assertEqual(sorted(notices), [1, 2, 3])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM staff").fetchone()[0], 2)
        self.assertFalse(self.db.execute("SELECT 1 FROM outbox WHERE body LIKE '%отчёт по продажам%'").fetchone())

    def test_delete_archived_assignments_preserves_other_tasks(self):
        self.team()
        self.make_task()
        self.chat(1, "release:1:2", True)
        self.chat(1, "release_ok:" + self.app.draft(1)["key"], True)
        self.chat(1, "/remove @boris")
        self.chat(1, "rm:" + self.app.draft(1)["key"], True)
        self.chat(1, "/new")
        self.chat(1, "@alice")
        self.chat(1, "Второе поручение")
        key = self.app.draft(1)["key"]
        self.chat(1, "p:" + key + ":1", True)
        self.chat(1, "12.12.2026 15:00")
        self.chat(1, "ok:" + key, True)
        self.chat(1, "delete:1", True)
        self.chat(1, "delete_ok:" + self.app.draft(1)["key"], True)
        self.assertIsNotNone(self.app.assignment(2, 2))
        self.assertFalse(self.db.execute("SELECT 1 FROM former_assignments").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM task_releases").fetchone())
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())
        self.chat(1, "/tasks")
        listing = self.db.execute("SELECT body FROM outbox ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertIn("/task_2", listing)
        self.assertNotIn("/task_1", listing)

    def test_polling_entry_point_with_fake_telegram(self):
        from bot import run
        class EndOfTest(Exception):
            pass
        calls = []
        polls = [0]
        def api(method, **params):
            calls.append((method,params))
            if method == "getMe":
                return {"username":"test_bot"}
            if method == "getUpdates":
                polls[0] += 1
                if polls[0] == 2:
                    raise EndOfTest
                return [{"update_id":42,"message":{"chat":{"type":"private","id":9},
                        "from":{"id":9,"first_name":"Тест"},"text":"/start"}}]
            return {}
        with patch.dict(os.environ, {"BOT_TOKEN":"test", "STATE_DIRECTORY":str(self.path.parent)}), \
                patch("bot.Telegram",return_value=api), patch.object(Desk,"now",return_value=self.clock):
            with self.assertRaises(EndOfTest):
                run()
        self.assertEqual([m for m,p in calls],["getMe","getUpdates","sendMessage","getUpdates"])
        self.assertEqual(calls[-1][1]["offset"],43)
        self.assertEqual(calls[2][1]["chat_id"],9)

    def test_active_employee_cannot_read_other_assignment(self):
        self.team()
        self.make_task()
        self.db.execute("DELETE FROM assignments WHERE uid=3")
        self.chat(3,"/task_1")
        self.chat(3,"s:1:2",True)
        replies = [r[0] for r in self.db.execute("SELECT body FROM outbox WHERE uid=3 ORDER BY id DESC LIMIT 2")]
        self.assertEqual(replies,["Эта задача вам не назначена.","Задача недоступна."])
        self.assertEqual(self.row()["status"],0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
