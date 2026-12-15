"""Telegram-бот — пульт программы на сервере.

Кнопки: статус, кто ждёт ответа, включить/выключить рассылку, аккаунты, вход по QR.
Уведомления об ответах клиентов. Ответ клиенту — ответом (reply) на сообщение бота.
Слушается только владельцев из LEADGEN_BOT_OWNERS (id в Telegram через запятую).
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
import uuid

NL = chr(10)

import ai
import calls
import db

B_STATUS, B_WAIT = "📊 Статус", "💬 Ждут ответа"
B_ON, B_OFF = "▶️ Включить рассылку", "⏸ Выключить"
B_ACCS, B_ADD = "👤 Аккаунты", "➕ Подключить Telegram"
B_HOURS = "⏰ Часы работы"
B_LOG = "📋 Журнал"
B_CALL = "📞 Обзвон"
B_PARSE = "🔎 Сбор лидов"
B_ABOUT = "⚙️ О компании"
B_TEAM = "👥 Сотрудники"
B_MINE = "📈 Мои итоги"
B_MENU = "☰ Меню"
B_CLIENTS = "💬 Клиенты"
KEYBOARD = {"keyboard": [[B_CALL, B_CLIENTS], [B_STATUS, B_MENU]], "resize_keyboard": True,
            "is_persistent": True}
STAFF_KB = {"keyboard": [[B_CALL], [B_MINE]], "resize_keyboard": True, "is_persistent": True}
ACC_STATE = {"ready": "подключён", "starting": "подключается", "need_qr": "ждёт QR-код",
             "need_password": "ждёт облачный пароль", "off": "не подключён", "error": "ошибка"}


class Bot:
    def __init__(self, token: str, owners: list[int], mgr, out, parser=None):
        self.url = f"https://api.telegram.org/bot{token}/"
        ENV_OWNERS[:] = owners
        self.owners = set(owners) | {int(x) for x in json.loads(db.settings().get("bot_owners") or "[]")}
        self.parser = parser
        self.ask: dict[int, str] = {}  # чат -> чего ждём (поле настроек, город, рубрики…)
        self.parse_draft: dict[int, dict] = {}
        if parser:
            parser.on_done = self.parse_done
        self.mgr, self.out = mgr, out
        self.offset = 0
        self._queues: dict = {}
        self.lead_of: dict[int, int] = {}  # id сообщения бота -> id лида (для ответа клиенту)
        self.qr_msg: dict[tuple, int] = {}  # (id аккаунта, чат) -> id сообщения с QR
        try:
            self.chats = {int(x) for x in json.loads(db.settings().get("bot_chats") or "[]")} & self.owners
        except Exception:
            self.chats = set()
        self.pwd_for = None  # аккаунт, который ждёт облачный пароль
        self.wait_hours = False  # ждём часы вида «9-20»
        self.note_of: dict[int, int] = {}  # id карточки звонка -> id лида (ответ = заметка)
        calls.Reminders(self.remind_call)
        mgr.bot = self
        mgr.remote = True
        mgr.on_login = self.on_login
        threading.Thread(target=self._loop, daemon=True, name="bot").start()
        threading.Thread(target=self._hello, daemon=True).start()

    def _hello(self):
        time.sleep(40)  # дать аккаунтам подключиться
        off = [a for a in self.mgr.info() if a["state"] != "ready"]
        text = "Программа запущена на сервере."
        if off:
            text += f"\n\nНе подключено аккаунтов: {len(off)}. «{B_MENU}» → «Аккаунты Telegram»."
        for o in self.chats:
            self.send(o, text, keyboard=True)

    # ------------------------------------------------------------ Bot API
    def api(self, method: str, data: dict | None = None, files: dict | None = None, timeout: int = 60):
        if files:
            boundary = uuid.uuid4().hex
            body = b""
            for k, v in (data or {}).items():
                v = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
                body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
            for k, (name, blob) in files.items():
                body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{name}\"\r\n"
                         f"Content-Type: image/png\r\n\r\n").encode() + blob + b"\r\n"
            body += f"--{boundary}--\r\n".encode()
            req = urllib.request.Request(self.url + method, body,
                                         {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        else:
            req = urllib.request.Request(self.url + method, json.dumps(data or {}).encode(),
                                         {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read()).get("result")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:200]
            if "message is not modified" not in detail:
                db.log(f"Бот: ошибка {method}: {detail}", "warn")
            return None

    def send(self, chat: int, text: str, buttons: list | None = None, keyboard: bool = False) -> dict | None:
        d = {"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True}
        if buttons:
            d["reply_markup"] = {"inline_keyboard": buttons}
        elif keyboard:
            d["reply_markup"] = KEYBOARD if chat in self.owners else STAFF_KB
        return self.api("sendMessage", d)

    def to_owners(self, text: str, buttons: list | None = None) -> list[dict]:
        return [m for m in (self.send(o, text, buttons) for o in self.chats if o in self.owners) if m]

    def _seen(self, chat: int):
        if chat not in self.chats:
            self.chats.add(chat)
            db.save_settings({"bot_chats": json.dumps(sorted(self.chats))})

    # ------------------------------------------------------------ цикл
    def _loop(self):
        while True:
            try:
                ups = self.api("getUpdates", {"offset": self.offset, "timeout": 50,
                                              "allowed_updates": ["message", "callback_query"]}, timeout=70)
            except Exception:
                ups = None
                time.sleep(5)
            for u in ups or []:
                self.offset = u["update_id"] + 1
                # каждый человек — в своём потоке: долгое действие одного (нейросеть, отправка) не тормозит других
                uid = (u.get("message") or u.get("callback_query") or {}).get("from", {}).get("id", 0)
                self._queue_for(uid).put(u)

    def _queue_for(self, uid: int):
        import queue
        q = self._queues.get(uid)
        if q is None:
            q = self._queues[uid] = queue.Queue()
            threading.Thread(target=self._worker, args=(q,), daemon=True, name=f"bot-{uid}").start()
        return q

    def _worker(self, q):
        while True:
            u = q.get()
            try:
                if "message" in u:
                    self.on_message(u["message"])
                elif "callback_query" in u:
                    self.on_button(u["callback_query"])
            except Exception as e:
                import traceback
                db.log(f"Бот: ошибка — {e}", "error")
                print(traceback.format_exc(), flush=True)

    # ------------------------------------------------------------ сообщения
    def on_message(self, m: dict):
        chat, uid = m["chat"]["id"], m.get("from", {}).get("id")
        if uid not in self.owners and uid in calls.staff():
            self.staff_message(m)
            return
        if uid not in self.owners:
            text0 = (m.get("text") or "").strip()
            inv = (db.settings().get("staff_invite") or "").strip()
            if inv and text0 == f"/start staff_{inv}":
                u = m.get("from", {})
                name = " ".join(x for x in [u.get("first_name"), u.get("last_name")] if x) or str(uid)
                calls.add_staff(uid, name)
                db.save_settings({"staff_invite": ""})
                db.log(f"Новый сотрудник: {name}.")
                self.send(chat, f"Здравствуйте, {name}! Вы в команде.\n\nНажмите «{B_CALL}» — я пришлю компанию, "
                                "телефон и что сказать. После звонка отметьте итог кнопкой — сразу придёт следующая. "
                                "Карточки у каждого свои, звонков дважды не будет.", keyboard=True)
                self.to_owners(f"👥 В команду вошёл сотрудник: {name}.")
                return
            code = (db.settings().get("bot_claim") or "").strip()
            if code and text0 == f"/start {code}":
                self.owners.add(uid)
                db.save_settings({"bot_owners": json.dumps(sorted(self.owners - set(ENV_OWNERS))),
                                  "bot_claim": ""})
                db.log(f"Бот: новый владелец {uid}.")
                self.send(chat, "Готово, бот ваш. Сначала заполните «⚙️ О компании», потом подключите Telegram "
                                "и запустите «🔎 Сбор лидов».", keyboard=True)
                self._seen(chat)
                return
            self.send(chat, f"Это личный бот. Ваш id: {uid}")
            return
        self._seen(chat)
        text = (m.get("text") or "").strip()
        if self.pwd_for and text and not text.startswith("/") and text not in KEYBOARD_TEXTS:
            acc, self.pwd_for = self.pwd_for, None
            self.api("deleteMessage", {"chat_id": chat, "message_id": m["message_id"]})
            acc.give_password(text)
            self.send(chat, "Пароль принят, вхожу… Сообщение с паролем удалил.")
            return
        if chat in self.ask and text and text not in KEYBOARD_TEXTS and not text.startswith("/"):
            self.answer(chat, self.ask.pop(chat), text)
            return
        if self.wait_hours and text and text not in KEYBOARD_TEXTS:
            self.wait_hours = False
            mm = re.match(r"^\s*(\d{1,2})\D+(\d{1,2})\s*$", text)
            if not mm:
                self.send(chat, "Не понял. Напишите так: 9-20", keyboard=True)
                return
            self.set_hours(chat, int(mm.group(1)), int(mm.group(2)))
            return
        reply_to = (m.get("reply_to_message") or {}).get("message_id")
        if reply_to in self.note_of and text:
            calls.add_note(self.note_of[reply_to], text)
            self.send(chat, "Заметку сохранил.")
            return
        if reply_to in self.lead_of and text:
            self.reply_client(chat, self.lead_of[reply_to], text)
            return
        if text in ("/start", "/help", "/помощь", "/menu", "/меню") or text == B_MENU:
            if text.startswith("/start") or text.startswith("/help") or text == "/помощь":
                self.send(chat, "Кнопки внизу:\n📞 Обзвон — кому звонить\n💬 Клиенты — кто ответил или заинтересовался\n"
                                "📊 Статус — что сейчас происходит\n☰ Меню — рассылка, сбор, сотрудники, аккаунты, настройки",
                          keyboard=True)
            self.menu(chat)
        elif text == B_CLIENTS:
            self.clients(chat)
        elif text == B_STATUS or text.startswith("/статус"):
            self.send(chat, self.status(), keyboard=True)
        elif text == B_WAIT or text.startswith("/ждут"):
            self.waiting(chat)
        elif text == B_ON or text.startswith("/старт"):
            self.send(chat, self.out.on_command("/старт"), keyboard=True)
        elif text == B_OFF:
            self.out_screen(chat, 0, confirm_off=True)
        elif text.startswith("/стоп"):
            self.send(chat, self.out.on_command("/стоп"), keyboard=True)
        elif text == B_ACCS:
            self.accounts(chat, 0)
        elif text == B_HOURS:
            self.hours(chat)
        elif text == B_CALL or text.startswith("/звон"):
            self.call_card(chat)
        elif text == B_PARSE:
            self.parse_start(chat)
        elif text == B_ABOUT:
            self.about(chat)
        elif text == B_TEAM:
            self.team(chat, 0)
        elif text == B_LOG:
            self.journal(chat)
        elif text == B_ADD:
            self.add_account(chat)
        else:
            self.send(chat, "Не понял. Нажмите кнопку внизу.", keyboard=True)

    def status(self) -> str:
        o, s = self.out.info(), db.settings()
        ready = [a for a in self.mgr.info() if a["state"] == "ready" and a.get("enabled", 1)]
        if not o["on"]:
            now = "⏸ Рассылка выключена"
        elif not ready:
            now = "⚠️ Не пишет: нет подключённого аккаунта"
        elif not o["queued"]:
            now = "⚠️ Не пишет: очередь пуста"
        elif o["sent_today"] >= o["limit"]:
            now = "✅ Лимит на сегодня выполнен — продолжит завтра"
        elif not o["in_hours"]:
            now = f"🌙 Ждёт рабочего времени ({o['hours']})"
        else:
            n = o["next_in"] or 0
            now = "▶️ Пишет. Следующее сообщение " + (f"через {n // 60 + 1} мин" if n > 60 else "сейчас")
        bar = "▰" * min(10, round(10 * o["sent_today"] / max(1, o["limit"]))) 
        bar = bar + "▱" * (10 - len(bar))
        need = db.one("select count(*) n from leads where status in ('handoff','replied')")["n"]
        sent = db.q("select title, sent_at from leads where sent_at>=? order by sent_at desc limit 5", (db.day_start(),))
        lines = [now, "",
                 f"Сегодня: {o['sent_today']} из {o['limit']}  {bar}",
                 f"В очереди: {o['queued']}" + (f" (+{o['followups_due']} дожим)" if o.get("followups_due") else "") + f"   Ждут вашего ответа: {need}",
                 f"Часы: {o['hours']}   Автопилот: {'вкл' if o['autopilot'] else 'выкл'}   Дожим: {'вкл' if o.get('followup_on') else 'выкл'}"]
        if sent:
            lines += ["", "Последние отправки:"] + [f"• {time.strftime('%H:%M', time.localtime(r['sent_at']))} {r['title']}"
                                                    for r in sent]
        role_lbl = {"both": "", "send": " [рассылка]", "check": " [проверка]"}
        accs = []
        for a in self.mgr.info():
            st = ACC_STATE.get(a["state"], a["state"])
            if a.get("blocked"):
                st += ", Telegram ограничил"
            elif a.get("paused_until"):
                st += f", пауза до {time.strftime('%d.%m %H:%M', time.localtime(a['paused_until']))}"
            elif a.get("phones_until"):
                st += f", номера до {time.strftime('%d.%m %H:%M', time.localtime(a['phones_until']))}"
            accs.append(f"• {a.get('me') or a.get('title') or 'аккаунт ' + str(a['id'])}{role_lbl.get(a.get('role') or 'both', '')}: {st}")
        c = calls.counts()
        names = calls.staff()
        team = [f"• {names.get(r['user_id']) or 'вы'}: {r['calls']} звонков, интересно {r['interested'] or 0}"
                for r in calls.team_today()]
        lines += ["", f"Обзвон сегодня: {c['today']} звонков, интересно: {c['interested_today']}. "
                      f"Пора перезвонить: {c['due']}. Осталось номеров: {c['left']}"]
        if team:
            lines += team
        lines += ["", "Аккаунты:"] + (accs or ["• нет"])
        return "\n".join(lines)

    def journal(self, chat: int):
        icon = {"info": "·", "warn": "⚠️", "error": "❌"}
        rows = [e for e in db.events() if not e["text"].startswith("Бот:")][-20:]
        text = "\n".join(f"{time.strftime('%H:%M', time.localtime(e['at']))} {icon.get(e['level'], '·')} {e['text'][:150]}"
                         for e in rows)
        self.send(chat, "Журнал (последние события):\n\n" + (text or "пусто"), keyboard=True)

    def sent(self, lead: dict, text: str, acc: str):
        o = self.out.info()
        msg = (f"✉️ Написал «{lead['title']}» ({o['sent_today']}/{o['limit']} за сегодня)\n"
               f"С аккаунта: {acc}\n\n{text[:700]}")
        for m in self.to_owners(msg, [[{"text": "Открыть", "callback_data": f"lead:{lead['id']}"}]]):
            self._remember(m["message_id"], lead["id"])

    def waiting(self, chat: int):
        rows = db.q("select id, title, status, next_step from leads where status in ('handoff','replied') "
                    "order by last_msg_at desc limit 15")
        if not rows:
            self.send(chat, "Никто не ждёт ответа.", keyboard=True)
            return
        self.send(chat, "Ждут ответа:", [[{"text": f"{r['title']}"[:60], "callback_data": f"lead:{r['id']}"}]
                                         for r in rows])

    def hours(self, chat: int):
        s = db.settings()
        presets = [(9, 18), (10, 19), (10, 21), (9, 22)]
        btns = [[{"text": f"{a}:00–{b}:00", "callback_data": f"hours:{a}-{b}"} for a, b in presets[:2]],
                [{"text": f"{a}:00–{b}:00", "callback_data": f"hours:{a}-{b}"} for a, b in presets[2:]],
                [{"text": "Своё время", "callback_data": "hours:custom"}]]
        self.send(chat, f"Сейчас рассылка пишет с {s['hour_from']}:00 до {s['hour_to']}:00 (по Москве).\n"
                        "Ответы клиентам автопилот отправляет в любое время.\n\nВыберите новое:", btns)

    def set_hours(self, chat: int, a: int, b: int, mid: int = 0):
        if not (0 <= a < b <= 24):
            self.send(chat, "Так не получится: «с» должно быть меньше «до», от 0 до 24. Например: 9-20", keyboard=True)
            return
        db.save_settings({"hour_from": a, "hour_to": b})
        db.log(f"Часы рассылки изменены из бота: {a}:00–{b}:00.")
        self.out_screen(chat, mid, note=f"✅ Часы изменены: с {a}:00 до {b}:00.")

    def accounts(self, chat: int, mid: int = 0, note: str = ""):
        lines, btns = ["👤 Аккаунты Telegram — с них идёт рассылка", ""], []
        role_lbl = {"both": "", "send": " [только рассылка]", "check": " [только проверка]"}
        for a in self.mgr.info():
            name = a.get("me") or a.get("title") or f"аккаунт {a['id']}"
            st = ACC_STATE.get(a["state"], a["state"])
            if a.get("blocked"):
                st += ", Telegram ограничил"
            elif a.get("paused_until"):
                st += f", пауза до {time.strftime('%d.%m %H:%M', time.localtime(a['paused_until']))}"
            elif a.get("phones_until"):
                st += f", поиск по номерам на паузе до {time.strftime('%d.%m %H:%M', time.localtime(a['phones_until']))}"
            lim = a.get("effective_limit") or a.get("daily_limit") or 15
            lines.append(f"• {name}{role_lbl.get(a.get('role') or 'both', '')}: {st} ({a.get('sent_today', 0)}/{lim})"
                         + (f" — {a['error']}" if a.get("error") else ""))
            short = name.split(" (")[0][:25]
            row = []
            if a["state"] in ("off", "error"):
                row.append({"text": f"Подключить: {short}", "callback_data": f"qr:{a['id']}"})
            row.append({"text": f"Удалить: {short}", "callback_data": f"acc:ask:{a['id']}"})
            btns.append(row)
        if len(lines) == 2:
            lines.append("Пока нет. Нажмите «Подключить Telegram» и отсканируйте QR-код телефоном.")
        if getattr(self.out, "vk", None):
            vk = self.out.vk.info()
            vst = "подключён" if vk["state"] == "ready" else "ждёт вход" if vk["state"] == "need_login" else "не подключён"
            if vk.get("paused_until"):
                vst += f", пауза до {time.strftime('%d.%m %H:%M', time.localtime(vk['paused_until']))}"
            lines += ["", f"🌐 ВКонтакте: {vst} ({vk.get('sent_today', 0)} сегодня)"]
        btns.append([{"text": "➕ Подключить Telegram", "callback_data": "acc:add"}])
        if getattr(self.out, "vk", None):
            btns.append([{"text": "🌐 Подключить ВКонтакте", "callback_data": "acc:vk_login"}])
        btns.append(BACK)
        self.screen(chat, mid, (note + "\n\n" if note else "") + NL.join(lines), btns)

    def add_account(self, chat: int):
        busy = [a for a in self.mgr.accounts.values() if a.state in ("need_qr", "need_password", "starting")]
        if busy:
            self.send(chat, "Вход уже идёт — отсканируйте присланный QR-код (или подождите 5 минут).")
            return
        free = [a for a in self.mgr.accounts.values() if getattr(a, "kind", "") == "web" and a.state in ("off", "error")]
        acc = free[0] if free else self.mgr.add_web()
        self.send(chat, "Готовлю QR-код… (10–20 секунд)")
        acc.login()

    def acc_button(self, chat: int, mid: int, arg: str):
        kind, _, val = arg.partition(":")
        if kind == "add":
            self.add_account(chat)
        elif kind == "vk_login":
            if getattr(self.out, "vk", None):
                self.send(chat, "Готовлю QR-код ВКонтакте… (10–20 секунд)")
                self.out.vk.login()
            else:
                self.send(chat, "Модуль ВКонтакте недоступен.")
        elif kind == "ask":
            a = next((x for x in self.mgr.info() if x["id"] == int(val)), None)
            if not a:
                self.accounts(chat, mid)
                return
            name = a.get("me") or a.get("title") or f"аккаунт {a['id']}"
            self.screen(chat, mid, f"Удалить «{name}» из программы?\n\nПрограмма выйдет из этого Telegram и перестанет "
                                   "с него писать. Переписки в самом Telegram останутся. Подключить снова — по QR-коду.",
                        [[{"text": "Да, удалить", "callback_data": f"acc:del:{val}"},
                          {"text": "Нет", "callback_data": "nav:accs"}]])
        elif kind == "del":
            self.mgr.remove(int(val))
            self.accounts(chat, mid, note="✅ Аккаунт удалён.")

    # ------------------------------------------------------------ кнопки под сообщениями
    def on_button(self, q: dict):
        uid, data = q["from"]["id"], q.get("data", "")
        self.api("answerCallbackQuery", {"callback_query_id": q["id"]})
        chat = q["message"]["chat"]["id"]
        kind, _, arg = data.partition(":")
        if uid not in self.owners:
            if uid in calls.staff() and kind in ("call", "callat", "callcard", "callback"):
                self.on_call_button(chat, q["message"]["message_id"], kind, arg)
            return
        mid = q["message"]["message_id"]
        if kind == "nav":
            self.nav(chat, mid, arg)
            return
        if kind == "out":
            self.out_button(chat, mid, arg)
            return
        if kind == "acc":
            self.acc_button(chat, mid, arg)
            return
        if kind == "team":
            self.team_button(chat, arg, mid)
            return
        if kind == "lead":
            self.show_lead(chat, int(arg))
        elif kind == "send":
            lead = db.lead(int(arg))
            if lead and (lead.get("draft") or "").strip():
                self.reply_client(chat, lead["id"], lead["draft"].strip())
            else:
                self.send(chat, "Черновика нет.")
        elif kind == "draft":
            lead = db.lead(int(arg))
            self.send(chat, "Пишу черновик…")
            try:
                text = ai.draft_reply(lead, db.messages(lead["id"]), db.settings())
            except Exception as e:
                self.send(chat, f"Нейросеть не ответила: {e}")
                return
            db.update_lead(lead["id"], draft=text)
            self.show_lead(chat, lead["id"])
        elif kind in ("call", "callat", "callcard", "callback"):
            self.on_call_button(chat, q["message"]["message_id"], kind, arg)
        elif kind == "about":
            self.ask[chat] = arg
            label, hint = ABOUT[arg]
            cur = db.settings().get(arg) or ""
            self.send(chat, f"{label}: напишите новое значение.\n{hint}" + (f"\n\nСейчас: {cur}" if cur else ""))
        elif kind == "parse":
            self.parse_button(chat, arg)
        elif kind == "hours":
            if arg == "custom":
                self.wait_hours = True
                self.send(chat, "Напишите часы через дефис, например: 9-20\n(по московскому времени)")
            else:
                a, b = arg.split("-")
                self.set_hours(chat, int(a), int(b), mid)
        elif kind == "qr":
            acc = self.mgr.get(int(arg))
            self.send(chat, "Готовлю QR-код… (10–20 секунд)")
            acc.login()
        elif kind == "del":  # старые кнопки «Удалить» — теперь через подтверждение
            self.acc_button(chat, mid, f"ask:{arg}")

    def show_lead(self, chat: int, lead_id: int):
        lead = db.lead(lead_id)
        if not lead:
            return
        hist = db.messages(lead_id)[-8:]
        lines = [f"«{lead['title']}» — {db.STATUSES.get(lead['status'], lead['status'])}"]
        if lead.get("next_step"):
            lines.append(f"Нужно: {lead['next_step']}")
        if lead.get("phone"):
            lines.append(f"Телефон: {lead['phone']}")
        if (lead.get("note") or "").strip():
            lines.append(f"Заметки: {lead['note'].strip()[-600:]}")
        lines.append("")
        for m in hist:
            who = "Клиент" if m["direction"] == "in" else ("Вы" if m["author"] == "вы" else "Программа")
            lines.append(f"{who}: {m['text'][:500]}")
        if (lead.get("draft") or "").strip():
            lines += ["", f"Черновик: {lead['draft'].strip()[:800]}"]
        if lead.get("tg_user_id"):
            lines += ["", "Ответьте на это сообщение, чтобы написать клиенту в Telegram."]
        btns = [[{"text": "✅ Отправить черновик", "callback_data": f"send:{lead_id}"}]] if lead.get("draft") else []
        btns.append([{"text": "✨ Черновик от нейросети", "callback_data": f"draft:{lead_id}"},
                     {"text": "🔁 Обновить", "callback_data": f"lead:{lead_id}"}])
        msg = self.send(chat, "\n".join(lines), btns)
        if msg:
            self._remember(msg["message_id"], lead_id)

    def _remember(self, msg_id: int, lead_id: int):
        self.lead_of[msg_id] = lead_id
        if len(self.lead_of) > 500:
            for k in list(self.lead_of)[:100]:
                self.lead_of.pop(k, None)

    def reply_client(self, chat: int, lead_id: int, text: str):
        lead = db.lead(lead_id)
        acc = self.mgr.for_lead(lead) if lead else None
        if not acc:
            self.send(chat, "Аккаунт этой переписки не подключён — не отправил.")
            return
        r = acc.send(lead, text, force=True)
        if not r["ok"]:
            self.send(chat, f"Не отправилось: {r.get('error')}")
            return
        upd = {"draft": ""}
        if lead["status"] in ("replied", "handoff"):
            upd["status"] = "talking"
        db.update_lead(lead_id, **upd)
        self.send(chat, f"Отправил «{lead['title']}».")




    # ------------------------------------------------------------ меню
    def screen(self, chat: int, mid: int, text: str, btns: list):
        """Показать экран меню: поменять сообщение на месте, а если не вышло — прислать новое."""
        if mid and self.api("editMessageText", {"chat_id": chat, "message_id": mid, "text": text[:4000],
                                                "disable_web_page_preview": True,
                                                "reply_markup": {"inline_keyboard": btns}}) is not None:
            return
        self.send(chat, text, btns)

    def menu(self, chat: int, mid: int = 0):
        o = self.out.info()
        ready = sum(1 for a in self.mgr.info() if a["state"] == "ready")
        btns = [[{"text": f"▶️ Рассылка — {'идёт' if o['on'] else 'выключена'}", "callback_data": "nav:out"}],
                [{"text": "🔎 Сбор лидов", "callback_data": "nav:parse"}],
                [{"text": f"👥 Сотрудники ({len(calls.staff())})", "callback_data": "nav:team"}],
                [{"text": f"👤 Аккаунты Telegram ({ready} подключено)", "callback_data": "nav:accs"}],
                [{"text": "⚙️ О компании", "callback_data": "nav:about"}]]
        self.screen(chat, mid, "☰ Меню — выберите раздел:", btns)

    def nav(self, chat: int, mid: int, where: str):
        {"home": lambda: self.menu(chat, mid),
         "out": lambda: self.out_screen(chat, mid),
         "parse": lambda: self.parse_screen(chat, mid),
         "team": lambda: self.team(chat, mid),
         "accs": lambda: self.accounts(chat, mid),
         "about": lambda: self.about(chat, mid),
         "hours": lambda: self.hours_screen(chat, mid),
         "log": lambda: self.screen(chat, mid, self.journal_text(), [[{"text": "← Назад", "callback_data": "nav:out"}]]),
         }.get(where, lambda: self.menu(chat, mid))()

    def out_screen(self, chat: int, mid: int = 0, confirm_off: bool = False, note: str = ""):
        o = self.out.info()
        if confirm_off:
            self.screen(chat, mid, "Выключить рассылку и автопилот?\n\nНовые сообщения уходить перестанут, "
                                   "автопилот перестанет отвечать клиентам. Включить обратно — одной кнопкой.",
                        [[{"text": "Да, выключить", "callback_data": "out:off_yes"},
                          {"text": "Нет", "callback_data": "nav:out"}]])
            return
        first = self.status().split(NL)[0]
        f_on = bool(o.get("followup_on"))
        text = (f"{note + NL + NL if note else ''}▶️ Рассылка\n\n{first}\n"
                f"Сегодня: {o['sent_today']} из {o['limit']}, в очереди {o['queued']}"
                + (f" (+{o['followups_due']} дожим)" if o.get("followups_due") else "") + "\n"
                f"Часы: {o['hours']} (по Москве), автопилот: {'вкл' if o['autopilot'] else 'выкл'}, "
                f"дожим: {'вкл' if f_on else 'выкл'}")
        onoff = ({"text": "⏸ Выключить", "callback_data": "out:off"} if o["on"]
                 else {"text": "▶️ Включить", "callback_data": "out:on"})
        fbtn = {"text": f"🔁 Авто-дожим: {'вкл' if f_on else 'выкл'}", "callback_data": "out:followup"}
        btns = [[onoff, fbtn], [{"text": "⏰ Часы работы", "callback_data": "nav:hours"},
                                {"text": "📋 Журнал", "callback_data": "nav:log"}], BACK]
        self.screen(chat, mid, text, btns)

    def out_button(self, chat: int, mid: int, arg: str):
        if arg == "on":
            self.out.on_command("/старт")
            self.out_screen(chat, mid, note="✅ Рассылка включена.")
        elif arg == "off":
            self.out_screen(chat, mid, confirm_off=True)
        elif arg == "off_yes":
            self.out.on_command("/стоп")
            self.out_screen(chat, mid, note="⏸ Рассылка и автопилот выключены.")
        elif arg == "followup":
            cur = bool(db.settings().get("followup_on"))
            db.save_settings({"followup_on": not cur})
            db.log(f"Авто-дожим {'включён' if not cur else 'выключен'} из бота.")
            self.out_screen(chat, mid, note=f"🔁 Авто-дожим {'включён' if not cur else 'выключен'}.")

    def hours_screen(self, chat: int, mid: int):
        s = db.settings()
        presets = [(9, 18), (10, 19), (10, 21), (9, 22)]
        btns = [[{"text": f"{a}:00–{b}:00", "callback_data": f"hours:{a}-{b}"} for a, b in presets[:2]],
                [{"text": f"{a}:00–{b}:00", "callback_data": f"hours:{a}-{b}"} for a, b in presets[2:]],
                [{"text": "Своё время", "callback_data": "hours:custom"}],
                [{"text": "← Назад", "callback_data": "nav:out"}]]
        self.screen(chat, mid, f"⏰ Сейчас рассылка пишет с {s['hour_from']}:00 до {s['hour_to']}:00 (по Москве).\n"
                               "Ответы клиентам автопилот отправляет в любое время.\n\nВыберите новое:", btns)

    def journal_text(self) -> str:
        icon = {"info": "·", "warn": "⚠️", "error": "❌"}
        rows = [e for e in db.events() if not e["text"].startswith("Бот:")][-20:]
        return "📋 Журнал — последние события:\n\n" + (NL.join(
            f"{time.strftime('%H:%M', time.localtime(e['at']))} {icon.get(e['level'], '·')} {e['text'][:150]}"
            for e in rows) or "пусто")

    def parse_screen(self, chat: int, mid: int):
        if self.parser and self.parser.running():
            i = self.parser.info()
            self.screen(chat, mid, f"🔎 Сбор идёт {i['seconds'] // 60} мин: новых {i['added']}, повторов {i['dup']}.",
                        [[{"text": "Остановить", "callback_data": "parse:stop:0"}],
                         [{"text": "🔁 Обновить", "callback_data": "nav:parse"}], BACK])
            return
        s = db.settings()
        last = db.q("select cities, queries, added, result from runs order by id desc limit 1")
        txt = "🔎 Сбор лидов с Яндекс Карт\n\nБот спросит город, рубрики и сколько брать — и соберёт сам."
        if last:
            r = last[0]
            txt += f"\n\nПрошлый сбор: {r['cities']} — {r['queries']}: новых {r['added']} ({r['result']})."
        self.screen(chat, mid, txt, [[{"text": "Начать сбор", "callback_data": "parse:new:0"}], BACK])

    # ------------------------------------------------------------ клиенты
    def clients(self, chat: int):
        groups = [("💬 Ответили в Telegram — ждут вас", "status in ('replied','handoff')"),
                  ("✅ Интересно по звонку", "status='interested'"),
                  ("🗨 Идёт переписка", "status='talking'"),
                  ("🔁 Перезвонить", "status='callback'")]
        lines, btns = [], []
        for title, where in groups:
            rows = db.q(f"select id, title, next_step, call_at from leads where {where} "
                        "order by coalesce(last_msg_at, call_at, updated_at) desc limit 8")
            if not rows:
                continue
            lines.append(f"{title}: {len(rows)}")
            for r in rows:
                extra = (" · " + time.strftime("%d.%m %H:%M", time.localtime(r["call_at"]))) if where.endswith("'callback'") and r["call_at"] else ""
                btns.append([{"text": f"{title.split()[0]} {r['title']}{extra}"[:60], "callback_data": f"lead:{r['id']}"}])
        if not btns:
            self.send(chat, "Пока никто не ответил и не заинтересовался. Звоните («📞 Обзвон») "
                            "или включите рассылку («☰ Меню» → «Рассылка»).", keyboard=True)
            return
        self.send(chat, "💬 Клиенты\n\n" + NL.join(lines) + "\n\nНажмите на клиента — откроется карточка.", btns)

    # ------------------------------------------------------------ о компании
    def about(self, chat: int, mid: int = 0):
        st = db.settings()
        lines = ["Это знает нейросеть, когда пишет клиентам:", ""]
        for k, (label, _) in ABOUT.items():
            v = (st.get(k) or "").strip()
            lines.append(f"{label}: {v[:200] if v else '— не заполнено'}")
        btns = [[{"text": f"✏️ {label}", "callback_data": f"about:{k}"}] for k, (label, _) in ABOUT.items()]
        btns.append(BACK)
        lines[0] = "⚙️ О компании — " + lines[0][0].lower() + lines[0][1:]
        self.screen(chat, mid, NL.join(lines), btns)

    def answer(self, chat: int, what: str, text: str):
        if what in ABOUT:
            db.save_settings({what: text.strip()})
            self.send(chat, f"Сохранил: {ABOUT[what][0]}.", keyboard=True)
            self.about(chat)
        elif what == "parse_city":
            self.parse_draft[chat] = {"cities": text}
            self.ask[chat] = "parse_query"
            self.send(chat, "Какие рубрики? Как в поиске Яндекс Карт, через запятую.\nНапример: барбершоп, стоматология")
        elif what == "parse_query":
            d = self.parse_draft.setdefault(chat, {})
            d["queries"] = text
            btns = [[{"text": f"{n} на рубрику", "callback_data": f"parse:limit:{n}"} for n in (30, 100)],
                     [{"text": "Все", "callback_data": "parse:limit:0"}]]
            self.send(chat, "Сколько брать на каждую рубрику?", btns)

    # ------------------------------------------------------------ сбор
    def parse_start(self, chat: int):
        if not self.parser:
            self.send(chat, "Сбор здесь недоступен.")
            return
        if self.parser.running():
            i = self.parser.info()
            self.send(chat, f"Сбор уже идёт {i['seconds'] // 60} мин: новых {i['added']}, повторов {i['dup']}.",
                      [[{"text": "Остановить", "callback_data": "parse:stop:0"}]])
            return
        self.ask[chat] = "parse_city"
        last = db.settings().get("parse_cities") or ""
        self.send(chat, "Сбор компаний с Яндекс Карт.\n\nВ каком городе? Можно несколько через запятую."
                        + (f"\nВ прошлый раз: {last}" if last else ""))

    def parse_button(self, chat: int, arg: str):
        kind, _, val = arg.partition(":")
        if kind == "new":
            self.parse_start(chat)
        elif kind == "stop":
            self.parser.stop()
            self.send(chat, "Останавливаю сбор…")
        elif kind == "limit":
            d = self.parse_draft.pop(chat, None)
            if not d or not d.get("queries"):
                self.send(chat, f"Начните заново: «{B_MENU}» → «Сбор лидов».", keyboard=True)
                return
            import leadgen
            cities = leadgen.split_list(d["cities"].replace(",", ";"))
            queries = leadgen.split_list(d["queries"].replace(",", ";"))
            db.save_settings({"parse_cities": d["cities"], "parse_queries": d["queries"], "parse_limit": int(val)})
            try:
                self.parser.start(cities, queries, int(val), False, False, True)
            except Exception as e:
                self.send(chat, f"Не запустился: {e}", keyboard=True)
                return
            self.send(chat, f"Собираю: {', '.join(cities)} — {', '.join(queries)}.\n"
                            "Это займёт от пары минут до получаса. Напишу, когда закончу.", keyboard=True)
        elif kind == "queue":
            n = db.ex("update leads set status='queued', updated_at=? where status='new' and sent_at is null "
                      "and site_type in ('нет','визитка') and (coalesce(telegram,'')<>'' or phone_type='Мобильный')",
                      (time.time(),))
            self.send(chat, f"Поставил в очередь рассылки: {n}. Включите: «{B_MENU}» → «Рассылка» → «Включить».", keyboard=True)

    def parse_done(self, added: int, dup: int, result: str):
        ready = db.one("select count(*) n from leads where status='new' and sent_at is null "
                       "and site_type in ('нет','визитка') and (coalesce(telegram,'')<>'' or phone_type='Мобильный')")["n"]
        text = (f"🔎 Сбор: {result}. Новых компаний {added}, уже были в базе {dup}.\n\n"
                f"Без своего сайта и с Telegram или мобильным: {ready}.\n"
                f"Им можно написать (кнопка ниже) или позвонить («{B_CALL}»).")
        btns = [[{"text": f"Поставить в очередь рассылки ({ready})", "callback_data": "parse:queue:0"}]] if ready else None
        self.to_owners(text, btns)


    # ------------------------------------------------------------ сотрудники
    def staff_message(self, m: dict):
        chat = m["chat"]["id"]
        text = (m.get("text") or "").strip()
        db.log(f"Сотрудник {calls.staff_name(chat) or chat}: «{text[:30]}».")
        reply_to = (m.get("reply_to_message") or {}).get("message_id")
        if reply_to in self.note_of and text:
            calls.add_note(self.note_of[reply_to], text)
            self.send(chat, "Заметку сохранил.")
        elif text == B_CALL or text.startswith("/звон"):
            self.call_card(chat)
        elif text == B_MINE:
            c = calls.counts(chat)
            later = [f"• {time.strftime('%d.%m %H:%M', time.localtime(r['call_at']))} {r['title']}" for r in c["later"]]
            self.send(chat, f"Сегодня: {c['today']} звонков, интересно: {c['interested_today']}.\n"
                            f"Пора перезвонить сейчас: {c['due']}.\n\n"
                            + ("Ваши перезвоны:\n" + NL.join(later) if later else "Перезвонов нет."), keyboard=True)
        else:
            self.send(chat, f"Нажмите «{B_CALL}» — пришлю, кому звонить.", keyboard=True)

    def _bot_name(self) -> str:
        if not getattr(self, "_username", ""):
            me = self.api("getMe") or {}
            self._username = me.get("username", "")
        return self._username

    def team(self, chat: int, mid: int = 0):
        names = calls.staff()
        stats = {r["user_id"]: r for r in calls.team_today()}
        if not names:
            self.screen(chat, mid, "👥 Сотрудники\n\nПока никого. Нажмите «Пригласить» и перешлите ссылку человеку. "
                                   "Сотрудник видит только обзвон: свои карточки, сценарий и итоги. Рассылку, аккаунты "
                                   "и переписку с клиентами видите только вы.",
                        [[{"text": "➕ Пригласить сотрудника", "callback_data": "team:invite"}], BACK])
            return
        lines = ["👥 Сотрудники — сегодня:"]
        btns = []
        for uid, name in names.items():
            r = stats.get(uid) or {}
            lines.append(f"• {name}: {r.get('calls', 0)} звонков, интересно {r.get('interested') or 0}, "
                         f"перезвонов {calls.counts(uid)['due']} на сейчас")
            btns.append([{"text": f"Убрать: {name}"[:60], "callback_data": f"team:ask:{uid}"}])
        btns.insert(0, [{"text": "➕ Пригласить сотрудника", "callback_data": "team:invite"}])
        btns.append(BACK)
        self.screen(chat, mid, NL.join(lines), btns)

    def team_button(self, chat: int, arg: str, mid: int = 0):
        kind, _, val = arg.partition(":")
        if kind == "ask":
            name = calls.staff_name(int(val))
            self.screen(chat, mid, f"Убрать «{name}» из команды?\n\nОн больше не сможет звонить через бота. "
                                   "Его перезвоны станут общими. Позвать обратно можно новой ссылкой.",
                        [[{"text": "Да, убрать", "callback_data": f"team:del:{val}"},
                          {"text": "Нет", "callback_data": "nav:team"}]])
            return
        if kind == "invite":
            import secrets
            code = secrets.token_urlsafe(8).replace("-", "x").replace("_", "y")
            db.save_settings({"staff_invite": code})
            name = self._bot_name()
            self.send(chat, "Перешлите сотруднику эту ссылку (одноразовая, работает для одного человека):\n\n"
                            f"https://t.me/{name}?start=staff_{code}\n\n"
                            "Он откроет её, нажмёт «Старт» — и сможет звонить.")
        elif kind == "del":
            uid = int(val)
            name = calls.staff_name(uid)
            calls.remove_staff(uid)
            db.log(f"Сотрудник убран: {name}.")
            self.send(uid, "Доступ к боту закрыт.")
            self.team(chat, mid)

    # ------------------------------------------------------------ обзвон
    CALL_BTNS = [("✅ Интересно", "interested"), ("🔁 Перезвонить", "later"),
                 ("📵 Не дозвонился", "noanswer"), ("❌ Не надо", "refuse"),
                 ("🚫 Не тот номер", "wrong"), ("⏭ Пропустить", "skip")]

    def _call_kb(self, lead_id: int) -> list:
        b = [{"text": t, "callback_data": f"call:{code}:{lead_id}"} for t, code in self.CALL_BTNS]
        return [b[0:2], b[2:4], b[4:6]]

    def call_card(self, chat: int, lead_id: int | None = None):
        lead = db.lead(lead_id) if lead_id else calls.next_lead(chat)
        if lead and lead_id:
            calls.take(lead["id"], chat)
        if not lead:
            self.send(chat, "Звонить некому: все номера обработаны. Соберите новых в «Сборе».", keyboard=True)
            return
        if not (lead.get("call_script") or "").strip() and ai.enabled(db.settings()):
            self.api("sendChatAction", {"chat_id": chat, "action": "typing"})
            if calls.make_script(lead):
                lead = db.lead(lead["id"])
        calls.prepare_next(chat)
        c = calls.counts(chat)
        head = f"Сегодня у вас: {c['today']} звонков, интересно: {c['interested_today']}. Осталось: {c['left']}"
        what = "Что сказать (под эту компанию):" if (lead.get("call_script") or "").strip() else "Что сказать:"
        text = (f"{calls.card(lead)}{NL}{NL}{what}{NL}{calls.script(lead)}{NL}{NL}{head}{NL}"
                "Ответьте на это сообщение — сохраню как заметку.")
        msg = self.send(chat, text, self._call_kb(lead["id"]))
        if msg:
            self.note_of[msg["message_id"]] = lead["id"]
            if len(self.note_of) > 500:
                for k in list(self.note_of)[:100]:
                    self.note_of.pop(k, None)

    def on_call_button(self, chat: int, mid: int, kind: str, arg: str):
        if kind == "callcard":
            self.call_card(chat, int(arg))
            return
        code, _, lead_id = arg.partition(":")
        lead_id = int(lead_id)
        if kind == "call" and code == "later":
            btns = [[{"text": v.capitalize(), "callback_data": f"callat:{k}:{lead_id}"}] for k, v in calls.LATER.items()]
            btns.append([{"text": "← Назад", "callback_data": f"callback:back:{lead_id}"}])
            self.api("editMessageReplyMarkup", {"chat_id": chat, "message_id": mid, "reply_markup": {"inline_keyboard": btns}})
            return
        if kind == "callback":  # «назад»
            self.api("editMessageReplyMarkup", {"chat_id": chat, "message_id": mid,
                                                "reply_markup": {"inline_keyboard": self._call_kb(lead_id)}})
            return
        lead = (calls.record(lead_id, "callback", code, user=chat) if kind == "callat"
                else calls.record(lead_id, code, user=chat))
        label = (f"🔁 {lead['next_step']}" if kind == "callat" else
                 {"interested": "✅ Интересно", "noanswer": "📵 Не дозвонился", "refuse": "❌ Не надо",
                  "wrong": "🚫 Не тот номер", "skip": "⏭ Пропущен до завтра"}.get(code, code))
        self.api("editMessageReplyMarkup", {"chat_id": chat, "message_id": mid, "reply_markup": {"inline_keyboard": [
            [{"text": f"Итог: {label}", "callback_data": f"callcard:{lead_id}"}]]}})
        if code == "interested":
            self.send(chat, f"Отлично! «{lead['title']}» — в этапе «Интересно (звонок)».{NL}"
                            "Ответьте на карточку выше, что договорились (куда прислать набросок) — сохраню заметку.")
        self.call_card(chat)

    def remind_call(self, lead: dict):
        who = lead.get("assigned_to")
        if who and who in calls.staff():  # напоминание тому, кто договаривался
            self.send(who, f"🔁 Пора перезвонить: «{lead['title']}»{NL}Телефон: {lead.get('phone')}",
                      [[{"text": "Открыть карточку звонка", "callback_data": f"callcard:{lead['id']}"}]])
            return
        self.to_owners(f"🔁 Пора перезвонить: «{lead['title']}»{NL}Телефон: {lead.get('phone')}",
                       [[{"text": "Открыть карточку звонка", "callback_data": f"callcard:{lead['id']}"}]])

    # ------------------------------------------------------------ из программы
    def notify(self, text: str, lead: dict | None = None):
        text = text.replace("\n\nОткройте «Диалоги» в программе.", "")
        if lead:
            text += "\n\nОтветьте на это сообщение, чтобы написать клиенту."
            btns = [[{"text": "Открыть переписку", "callback_data": f"lead:{lead['id']}"}]]
            for m in self.to_owners(text, btns):
                self._remember(m["message_id"], lead["id"])
        else:
            self.to_owners(text)

    def send_photo_owners(self, png: bytes, caption: str):
        for o in self.chats:
            self.api("sendPhoto", {"chat_id": o, "caption": caption}, files={"photo": ("vk_qr.png", png)})

    def on_login(self, acc, event: str, png: bytes | None):
        if event == "qr":
            cap = ("Отсканируйте телефоном: Telegram → Настройки → Устройства → Подключить устройство.\n"
                   "Код меняется каждые ~30 секунд, картинка здесь обновляется сама "
                   f"(обновлено {time.strftime('%H:%M:%S')}). Если пишет «неверный QR-код» — "
                   "дождитесь новой картинки и сканируйте сразу.")
            for o in self.chats:
                mid = self.qr_msg.get((acc.id, o))
                if mid and self.api("editMessageMedia", {"chat_id": o, "message_id": mid, "media": {
                        "type": "photo", "media": "attach://qr", "caption": cap}}, files={"qr": ("qr.png", png)}):
                    continue
                r = self.api("sendPhoto", {"chat_id": o, "caption": cap}, files={"photo": ("qr.png", png)})
                if r:
                    self.qr_msg[(acc.id, o)] = r["message_id"]
        elif event == "password":
            self.pwd_for = acc
            self.to_owners("У аккаунта облачный пароль. Пришлите его следующим сообщением — я сразу удалю его из чата.")
        elif event == "bad_password":
            self.pwd_for = acc
            self.to_owners("Пароль не подошёл. Пришлите ещё раз.")
        elif event in ("done", "fail"):
            for o in self.chats:
                mid = self.qr_msg.pop((acc.id, o), None)
                if mid:
                    self.api("deleteMessage", {"chat_id": o, "message_id": mid})
                self.send(o, f"Telegram подключён: {acc.me}" if event == "done"
                          else f"Вход не завершён: {acc.error}. «{B_MENU}» → «Аккаунты Telegram» → «Подключить».",
                          keyboard=True)


ABOUT = {
    "me_name": ("Имя", "Как представляться клиентам, например: Анна"),
    "me_company": ("Компания", "Название, например: Студия Пиксель"),
    "me_offer": ("Что предлагаете", "Одной-двумя фразами: что делаете и для кого"),
    "me_prices": ("Цены и сроки", "Если пусто — нейросеть цены не называет и передаёт вопрос вам"),
    "me_portfolio": ("Портфолио", "Ссылка на работы или сайт"),
    "me_rules": ("Особые правила", "Например: не писать по выходным, не предлагать скидки"),
}
ENV_OWNERS: list[int] = []
BACK = [{"text": "← Меню", "callback_data": "nav:home"}]
KEYBOARD_TEXTS = {t for row in KEYBOARD["keyboard"] for t in row} | {B_WAIT, B_ON, B_OFF, B_HOURS, B_LOG, B_ACCS,
                                                                   B_ADD, B_PARSE, B_ABOUT, B_TEAM, B_MINE}
