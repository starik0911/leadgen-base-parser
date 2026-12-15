"""Рассылка по очереди, проверка номеров, автопилот ответов и команды с телефона."""
from __future__ import annotations

import json
import random
import threading
import time

import ai
import db
import tg

# у лида есть ссылка на Telegram или человек уже найден — писать можно без поиска по номеру
HAS_TG = ("(coalesce(telegram, '') like '%t.me/%' or "
          "(coalesce(tg_user_id, 0)<>0 and coalesce(tg_access_hash, '')<>''))")
LIMIT_HINTS = ("flood", "limit", "spam", "too many", "wait", "420", "peer")


class Outreach:
    def __init__(self, mgr: tg.Manager, vk=None):
        self.mgr = mgr
        self.vk = vk
        self.next_at = time.time() + 60
        self.vk_next_at = time.time() + 90
        self.replies: dict[int, float] = {}  # lead_id -> когда отвечать
        self.check_queue: list[int] = self._load_check_queue()
        self.check_next = 0.0
        self.last_error = ""
        self._ai_notified_at = 0.0
        self._lock = threading.Lock()
        mgr.on_incoming = self.on_incoming
        mgr.on_command = self.on_command
        threading.Thread(target=self._loop, daemon=True, name="outreach").start()

    @staticmethod
    def _load_check_queue() -> list[int]:
        raw = db.settings().get("check_queue") or "[]"
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            return [int(x) for x in data if str(x).isdigit()]
        except Exception:
            return []

    def _save_check_queue(self) -> None:
        db.save_settings({"check_queue": json.dumps(self.check_queue)})

    # ------------------------------------------------------------ состояние
    def info(self) -> dict:
        s = db.settings()
        limit = self.total_limit(s)
        return {
            "on": bool(s["outreach_on"]), "autopilot": bool(s["autopilot"]),
            "followup_on": bool(s.get("followup_on")),
            "followups_due": db.followups_due_count(int(s.get("followup_days") or 3)),
            "vk_on": bool(s.get("vk_outreach_on")),
            "vk_sent_today": db.vk_sent_today(),
            "vk_limit": int(s.get("vk_daily_limit") or 10),
            "sent_today": db.sent_today(), "limit": limit,
            "queued": db.one("select count(*) n from leads where status='queued'")["n"],
            "next_in": max(0, int(self.next_at - time.time())) if s["outreach_on"] else None,
            "in_hours": self.in_hours(s), "hours": f"{s['hour_from']}:00–{s['hour_to']}:00",
            "replies_pending": len(self.replies), "checking": len(self.check_queue),
            "last_error": self.last_error,
        }

    def total_limit(self, s: dict) -> int:
        per_acc = sum(int(a.get("effective_limit") or a["daily_limit"] or 0)
                      for a in db.accounts() if a["enabled"] and a.get("role") != "check")
        return min(int(s["daily_limit"]), per_acc) if per_acc else int(s["daily_limit"])

    @staticmethod
    def in_hours(s: dict) -> bool:
        h = time.localtime().tm_hour
        return int(s["hour_from"]) <= h < int(s["hour_to"])

    # ------------------------------------------------------------ цикл
    def _loop(self):
        while True:
            try:
                self._tick()
            except Exception as e:
                self.last_error = str(e)
                db.log(f"Ошибка рассылки: {e}", "error")
            time.sleep(15)

    def _tick(self):
        s = db.settings()
        now = time.time()
        # 1) проверка номеров — медленно, чтобы Telegram не ограничил
        # Если очередь проверки пуста, но есть выделенный аккаунт с ролью 'check' — сам пробивает очередь рассылки,
        # вытаскивая @username, чтобы рассылочные аккаунты могли писать без поиска по номеру!
        if not self.check_queue and now >= self.check_next and s.get("outreach_on"):
            chk = self.mgr.pick_checker()
            if chk and (db.account(chk.id) or {}).get("role") == "check":
                cand = db.one(
                    "select id from leads where status='queued' and tg_checked is null "
                    "and coalesce(telegram,'') not like '%t.me/%' and phone like '+79%' "
                    f"order by {db.HOT_SCORE_SQL} desc, id limit 1"
                )
                if cand:
                    self.check([cand["id"]])
        if self.check_queue and now >= self.check_next:
            self._check_one()
        # 2) ответы клиентам
        for lead_id, due in list(self.replies.items()):
            if now >= due:
                self.replies.pop(lead_id, None)
                self._answer(lead_id, s)
        # 2.5) рассылка в ВКонтакте (тем, у кого нет Telegram или есть страница ВК)
        if (self.vk and s.get("vk_outreach_on") and self.in_hours(s) and now >= self.vk_next_at
                and self.vk.state == "ready" and now >= self.vk.paused_until
                and db.vk_sent_today() < int(s.get("vk_daily_limit") or 10)):
            vk_lead = db.one(
                f"select * from leads where (coalesce(org_id,'') like 'vk_%' or coalesce(vk,'')<>'') "
                f"and status in ('no_tg','queued','new') and sent_at is null and coalesce(vk_sent_at, 0)=0 "
                f"order by case status when 'no_tg' then 0 when 'queued' then 1 else 2 end, "
                f"{db.HOT_SCORE_SQL} desc, id limit 1"
            )
            if vk_lead:
                self.send_vk(vk_lead, s)
        # 3) первые сообщения и авто-дожим
        if not s["outreach_on"] or not self.in_hours(s) or now < self.next_at:
            return
        if db.sent_today() >= self.total_limit(s):
            return
        if s.get("followup_on"):
            f_acc, f_lead = self._pick_followup(s)
            if f_lead and f_acc:
                self.send_followup(f_lead, f_acc, s)
                return
        acc, lead = self._pick()
        if not lead:
            return
        self.send_first(lead, acc, s)

    def _pick_followup(self, s: dict):
        """Лид для мягкого дожима + его исходный аккаунт (если он готов и не на паузе)."""
        ready_senders = {a.id: a for a in self.mgr.senders()}
        if not ready_senders:
            return None, None
        for lead in db.followup_candidates(int(s.get("followup_days") or 3)):
            acc_id = lead.get("account_id")
            acc = ready_senders.get(int(acc_id)) if acc_id else next(iter(ready_senders.values()))
            if acc:
                return acc, lead
        return None, None

    @staticmethod
    def next_for(acc) -> dict | None:
        """Следующий из очереди для аккаунта. Сначала те, у кого есть ссылка на Telegram
        (без поиска по номеру), а среди них — самые «горячие» (без сайта, недавно открылись)."""
        if time.time() < getattr(acc, "phones_until", 0):
            return db.one(f"select * from leads where status='queued' "
                          f"and (coalesce(telegram, '') like '%t.me/%' "
                          f"or (account_id=? and coalesce(tg_user_id, 0)<>0 and coalesce(tg_access_hash, '')<>'')) "
                          f"order by {db.HOT_SCORE_SQL} desc, updated_at, id limit 1", (acc.id,))
        return db.one(f"select * from leads where status='queued' "
                      f"order by case when {HAS_TG} then 0 else 1 end, {db.HOT_SCORE_SQL} desc, updated_at, id limit 1")

    def _pick(self):
        """Аккаунты по очереди; кому Telegram на сегодня закрыл поиск по номерам — только лиды со ссылкой."""
        for acc in self.mgr.senders():
            lead = self.next_for(acc)
            if lead:
                return acc, lead
        return None, None

    def send_now(self) -> dict:
        """Кнопка «Отправить следующее сейчас»: сразу, без учёта часов и переключателя."""
        s = db.settings()
        if not self.mgr.ready():
            raise ValueError("Нет подключённого аккаунта Telegram.")
        if not self.mgr.pick_sender():
            raise ValueError("На сегодня лимит аккаунтов исчерпан, или аккаунт на паузе от Telegram.")
        if not db.one("select id from leads where status='queued' limit 1"):
            raise ValueError("Очередь пуста. В «Лидах» отметьте компании → «В очередь на рассылку».")
        acc, lead = self._pick()
        if not lead:
            raise ValueError("Telegram на сегодня не даёт искать людей по номеру, а лидов со ссылкой на Telegram "
                             "в очереди нет. Продолжу завтра.")
        with self._lock:
            r = self.send_first(lead, acc, s)
        return {"ok": r["ok"], "title": lead["title"], "error": r.get("error", ""), "reason": r.get("reason", "")}

    def _pause(self, s: dict) -> None:
        lo, hi = int(s["pause_min"]), max(int(s["pause_min"]), int(s["pause_max"]))
        self.next_at = time.time() + random.uniform(lo, hi) * 60

    def _handle_send_error(self, lead: dict, acc: tg.Account, r: dict, s: dict) -> None:
        reason = r.get("reason") or "error"
        err = str(r.get("error") or "")
        if reason in ("blocked", "flood"):
            self.next_at = time.time() + 60  # пробуем другой свободный аккаунт через минуту
            return
        acc._err_streak = getattr(acc, "_err_streak", 0) + 1
        looks_like_limit = any(h in err.lower() for h in LIMIT_HINTS)
        if looks_like_limit or acc._err_streak >= 2:
            hours = max(1, int(s.get("cooldown_hours") or 24))
            acc.pause(hours, err or "повторяющаяся ошибка отправки")
            acc._err_streak = 0
            self.next_at = time.time() + 60
        else:
            db.log(f"«{lead['title']}»: не отправилось — {err}", "warn")
            self.next_at = time.time() + 5 * 60

    def _pause_on_ai_error(self, err: Exception) -> dict:
        text_err = str(err)
        low = text_err.lower()
        temporary = any(x in low for x in ("502", "503", "504", "temporarily", "unavailable", "timeout", "нет связи"))
        self.last_error = text_err
        if temporary:
            self.next_at = time.time() + 15 * 60
            self.vk_next_at = time.time() + 15 * 60
            msg = f"⚠️ Нейросеть временно недоступна ({text_err[:120]}). Повторю автоматически через 15 мин (шаблон не шлю)."
            db.log(msg, "warn")
            if time.time() - self._ai_notified_at > 3600:
                self._ai_notified_at = time.time()
                self.mgr.notify(msg)
        else:
            db.save_settings({"outreach_on": False})
            msg = (f"⚠️ Ошибка нейросети ({text_err[:150]}). Рассылка поставлена на паузу, "
                   "чтобы не слать одинаковый шаблон. Проверьте ключ/баланс в настройках.")
            db.log(msg, "error")
            self.mgr.notify(msg)
        return {"ok": False, "reason": "ai_error", "error": text_err}

    def send_followup(self, lead: dict, acc: tg.Account, s: dict) -> dict:
        hist = db.messages(lead["id"])
        try:
            text = ai.followup_message(lead, hist, s)
        except Exception as e:
            if ai.enabled(s):
                return self._pause_on_ai_error(e)
            text = ai.followup_template(lead, s)
        r = acc.send(lead, text, force=True)
        if r["ok"]:
            acc._err_streak = 0
            db.update_lead(lead["id"], followup_at=time.time())
            db.log(f"Дожим «{lead['title']}» с {acc.me}. Сегодня: {db.sent_today()}")
            self._pause(s)
        elif r["reason"] in ("privacy", "no_tg"):
            db.update_lead(lead["id"], followup_at=time.time())
            db.log(f"Дожим «{lead['title']}» пропущен: {r.get('error')}")
            self.next_at = time.time() + random.uniform(40, 90)
        else:
            self._handle_send_error(lead, acc, r, s)
        return r

    def send_vk(self, lead: dict, s: dict) -> dict:
        try:
            text = (lead.get("draft") or "").strip() or ai.first_message(lead, s)
        except Exception as e:
            if ai.enabled(s):
                return self._pause_on_ai_error(e)
            text = ai.template(lead, s)
        r = self.vk.send(lead, text)
        lo, hi = int(s["pause_min"]), max(int(s["pause_min"]), int(s["pause_max"]))
        if r["ok"]:
            db.update_lead(lead["id"], status="sent", vk_sent_at=time.time(), draft="")
            db.log(f"Написали в ВК «{lead['title']}». Сегодня в ВК: {db.vk_sent_today()}")
            self.vk_next_at = time.time() + random.uniform(lo, hi) * 60
        elif r["reason"] in ("privacy", "no_vk"):
            db.update_lead(lead["id"], vk_sent_at=time.time(),
                           note=((lead.get("note") or "") + f"\nВК: {r.get('error')}").strip())
            db.log(f"ВК «{lead['title']}»: {r.get('error')}, пропускаю.")
            self.vk_next_at = time.time() + random.uniform(45, 90)
        elif r["reason"] == "flood":
            self.vk_next_at = max(self.vk.paused_until, time.time() + 300)
        else:
            db.log(f"ВК «{lead['title']}»: не отправилось — {r.get('error')}", "warn")
            self.vk_next_at = time.time() + 10 * 60
        return r

    def send_first(self, lead: dict, acc: tg.Account, s: dict) -> dict:
        try:
            text = (lead.get("draft") or "").strip() or ai.first_message(lead, s)
        except Exception as e:
            if ai.enabled(s):
                return self._pause_on_ai_error(e)
            text = ai.template(lead, s)
        r = acc.send(lead, text)
        if r["ok"]:
            acc._err_streak = 0
            db.update_lead(lead["id"], status="sent", sent_at=time.time(), draft="")
            db.log(f"Написали «{lead['title']}» с {acc.me}. Сегодня: {db.sent_today()}")
            if self.mgr.bot:
                self.mgr.bot.sent(lead, text, acc.me)
            self._pause(s)
        elif r["reason"] == "no_tg":
            db.update_lead(lead["id"], status="no_tg")
            db.log(f"«{lead['title']}»: нет Telegram, пропускаю.")
            self.next_at = time.time() + random.uniform(40, 90)
        elif r["reason"] == "phone_limit":
            # Если у лида была ссылка t.me/..., значит она ведёт на канал/бота (не личка) — сдвигаем его, чтобы не крутиться на нём
            if "t.me/" in (lead.get("telegram") or "").lower():
                db.ex("update leads set telegram='', updated_at=? where id=?", (time.time(), lead["id"]))
                db.log(f"«{lead['title']}»: ссылка Telegram ведёт на канал/бота, попробую по номеру завтра.")
            self.next_at = time.time() + random.uniform(40, 90)
        elif r["reason"] in ("dup", "privacy"):
            db.update_lead(lead["id"], status="skip", note=(lead.get("note") or "") + f"\n{r['error']}".strip())
            db.log(f"«{lead['title']}»: {r['error']}, пропускаю.")
            self.next_at = time.time() + random.uniform(40, 90)
        else:
            self._handle_send_error(lead, acc, r, s)
        return r

    # ------------------------------------------------------------ проверка номеров
    def check(self, ids: list[int]) -> int:
        with self._lock:
            new = [i for i in ids if i not in self.check_queue]
            self.check_queue += new
            self._save_check_queue()
        return len(new)

    def _check_one(self):
        acc = self.mgr.pick_checker()
        if not acc:
            return
        with self._lock:
            if not self.check_queue:
                return
            lead_id = self.check_queue.pop(0)
            self._save_check_queue()
        lead = db.lead(lead_id)
        if not lead:
            return
        r = acc.check(lead)
        if r["ok"]:
            if not r["found"] and lead["status"] in ("new", "queued"):
                db.update_lead(lead_id, status="no_tg")
            self.check_next = time.time() + random.uniform(8, 20)
        elif r["reason"] in ("flood", "phone_limit", "blocked"):
            with self._lock:
                self.check_queue.insert(0, lead_id)
                self._save_check_queue()
            self.check_next = max(acc.paused_until, getattr(acc, "phones_until", 0), time.time() + 60)
            db.log(f"Проверка номеров на паузе: {r['error']}", "warn")
        else:
            self.check_next = time.time() + 10
        if not self.check_queue:
            db.log("Проверка номеров закончена.")

    # ------------------------------------------------------------ ответы
    def on_incoming(self, lead_id: int):
        s = db.settings()
        lead = db.lead(lead_id)
        if not lead or lead["status"] in ("won", "lost", "skip"):
            return
        if s["autopilot"] and ai.enabled(s) and lead["status"] != "handoff" \
                and int(lead.get("ai_replies") or 0) < int(s["autopilot_max"]):
            # Ждём 1–4 минуты: клиент мог написать несколько сообщений подряд
            self.replies[lead_id] = time.time() + random.uniform(60, 240)
            return
        if ai.enabled(s):
            try:
                draft = ai.draft_reply(lead, db.messages(lead_id), s)
                db.update_lead(lead_id, draft=draft)
            except Exception as e:
                db.log(f"Черновик ответа не готов: {e}", "warn")
        if s["notify_me"]:
            last = db.messages(lead_id)[-1]["text"]
            self.mgr.notify(f"Ответил «{lead['title']}»:\n{last[:300]}\n\nОткройте «Диалоги» в программе.", lead)

    def _answer(self, lead_id: int, s: dict):
        lead = db.lead(lead_id)
        if not lead or lead["status"] in ("handoff", "won", "lost", "skip"):
            return
        hist = db.messages(lead_id)
        if not hist or hist[-1]["direction"] != "in":
            return  # вы уже ответили сами
        acc = self.mgr.for_lead(lead)
        if not acc:
            db.log(f"«{lead['title']}»: аккаунт этой переписки не подключён, ответ не отправлен.", "warn")
            return
        try:
            d = ai.reply(lead, hist, s)
        except Exception as e:
            d = {"action": "handoff", "text": "", "reason": f"ошибка нейросети: {e}", "stop": False}
        if d["action"] == "handoff":
            db.update_lead(lead_id, status="handoff", next_step=d["reason"])
            db.log(f"«{lead['title']}» — нужны вы: {d['reason']}", "warn")
            try:
                db.update_lead(lead_id, draft=ai.draft_reply(lead, hist, s))
            except Exception:
                pass
            if s["notify_me"]:
                self.mgr.notify(f"Нужны вы: «{lead['title']}» — {d['reason']}.\n\nКлиент: {hist[-1]['text'][:300]}", lead)
            return
        r = acc.send(lead, d["text"], force=True)
        if r["ok"]:
            db.update_lead(lead_id, status="lost" if d["stop"] else "talking",
                           ai_replies=int(lead.get("ai_replies") or 0) + 1)
            db.log(f"Автопилот ответил «{lead['title']}»: {d['text'][:80]}")
        else:
            db.update_lead(lead_id, status="handoff", next_step=f"ответ не ушёл: {r.get('error')}")

    # ------------------------------------------------------------ команды из «Избранного»
    def on_command(self, text: str) -> str:
        cmd = text.strip().lower().split()[0]
        s = db.settings()
        if cmd in ("/статус", "/status", "/s"):
            i = self.info()
            need = db.one("select count(*) n from leads where status in ('handoff','replied')")["n"]
            return (f"Рассылка: {'включена' if i['on'] else 'выключена'}, автопилот: {'да' if i['autopilot'] else 'нет'}\n"
                    f"Сегодня отправлено {i['sent_today']} из {i['limit']}, в очереди {i['queued']}\n"
                    f"Ждут вашего ответа: {need}")
        if cmd in ("/стоп", "/stop"):
            db.save_settings({"outreach_on": False, "autopilot": False})
            db.log("Рассылка и автопилот выключены командой с телефона.", "warn")
            return "Рассылка и автопилот выключены."
        if cmd in ("/старт", "/start"):
            db.save_settings({"outreach_on": True})
            db.log("Рассылка включена командой с телефона.")
            return "Рассылка включена."
        if cmd in ("/ждут", "/wait"):
            rows = db.q("select title, next_step from leads where status in ('handoff','replied') "
                        "order by last_msg_at desc limit 10")
            return "\n".join(f"• {r['title']}" + (f" — {r['next_step']}" if r["next_step"] else "") for r in rows) \
                or "Никто не ждёт ответа."
        if cmd in ("/помощь", "/help"):
            return "/статус — как идёт рассылка\n/ждут — кто ждёт ответа\n/старт — включить рассылку\n/стоп — выключить всё"
        return ""
