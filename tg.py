"""Telegram: несколько своих аккаунтов, вход, проверка номеров, отправка, входящие.

Все аккаунты работают в одном потоке со своим asyncio-циклом. Остальная программа
зовёт методы через call(), который ждёт результат.
"""
from __future__ import annotations

import asyncio
import random
import re
import threading
import time

from telethon import TelegramClient, events, errors
from telethon.tl import functions, types

import db

TG_LINK = re.compile(r"(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?:[/?#]|$)")
SKIP_NAMES = {"mapsyandex", "yandexmaps", "yandex", "joinchat", "share", "addstickers", "proxy", "iv"}


def _name(u) -> str:
    return " ".join(x for x in [getattr(u, "first_name", ""), getattr(u, "last_name", "")] if x)


class Account:
    """Один подключённый аккаунт Telegram."""

    def __init__(self, acc_id: int, loop: asyncio.AbstractEventLoop, mgr: "Manager"):
        self.id = acc_id
        self.loop = loop
        self.mgr = mgr
        self.session = db.DATA / f"telegram_{acc_id}"  # telethon добавит .session
        self.client: TelegramClient | None = None
        self.state = "off"  # off | need_code | need_password | ready | error
        self.error = ""
        self.me = ""
        self.my_id = 0
        row = db.account(acc_id) or {}
        self.paused_until = float(row.get("paused_until") or 0.0)  # FloodWait / автопауза
        self.blocked = bool(row.get("blocked"))  # PeerFlood: Telegram запретил писать незнакомым
        self.phones_until = float(row.get("phones_until") or 0.0)  # для совместимости с WebAccount
        self._err_streak = 0
        self._hash = ""
        self._phone = ""

    def call(self, coro, timeout=90):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def pause(self, hours: float, reason: str = "") -> None:
        until = max(self.paused_until, time.time() + max(0.1, float(hours)) * 3600)
        self.paused_until = until
        db.update_account(self.id, paused_until=until)
        msg = f"[{self.me or f'Аккаунт #{self.id}'}] Автопауза на {int(round(hours))} ч" + (f": {reason}" if reason else ".")
        db.log(msg, "warn")
        self.mgr.notify(msg)

    def unblock(self) -> None:
        self.blocked = False
        self.paused_until = 0.0
        self.phones_until = 0.0
        self._err_streak = 0
        db.update_account(self.id, blocked=0, paused_until=0.0, phones_until=0.0)

    def info(self) -> dict:
        now = time.time()
        return {"id": self.id, "state": self.state, "error": self.error, "me": self.me,
                "paused": max(0, int(self.paused_until - now)),
                "paused_until": self.paused_until if self.paused_until > now else 0,
                "phones_paused": max(0, int(self.phones_until - now)),
                "phones_until": self.phones_until if self.phones_until > now else 0,
                "blocked": self.blocked}

    # ------------------------------------------------------------ вход
    def _make_client(self) -> TelegramClient:
        if self.client:
            return self.client
        s = db.settings()
        api_id, api_hash = str(s.get("tg_api_id") or "").strip(), s.get("tg_api_hash") or ""
        if not api_id.isdigit() or not api_hash:
            raise ValueError("Сначала укажите api_id и api_hash (my.telegram.org → API development tools).")
        c = TelegramClient(str(self.session), int(api_id), api_hash, loop=self.loop,
                           device_model="NEXORA LeadGen", system_version="Windows 11", app_version="1.0")
        c.add_event_handler(self._incoming, events.NewMessage(incoming=True))
        c.add_event_handler(self._outgoing, events.NewMessage(outgoing=True))
        self.client = c
        return c

    async def _resume(self):
        c = self._make_client()
        await c.connect()
        if await c.is_user_authorized():
            await self._ready()
        else:
            self.state = "off"

    def resume(self) -> None:
        """При запуске: если вход уже был, подключиться без кода."""
        if not self.session.with_suffix(".session").exists():
            return
        try:
            self.call(self._resume(), 40)
        except Exception as e:
            self.state, self.error = "error", f"Не удалось подключиться: {e}"

    async def _ready(self):
        me = await self.client.get_me()
        self.my_id = me.id
        self.me = _name(me) + (f" (@{me.username})" if me.username else "")
        self.state, self.error = "ready", ""
        db.update_account(self.id, title=self.me)
        db.log(f"Telegram подключён: {self.me}")

    async def _send_code(self, phone: str):
        c = self._make_client()
        if not c.is_connected():
            await c.connect()
        r = await c.send_code_request(phone)
        self._hash, self._phone = r.phone_code_hash, phone
        self.state, self.error = "need_code", ""

    def send_code(self, phone: str) -> None:
        phone = re.sub(r"[^\d+]", "", phone or "")
        if not phone:
            raise ValueError("Укажите номер телефона.")
        db.update_account(self.id, phone=phone)
        try:
            self.call(self._send_code(phone))
        except errors.PhoneNumberInvalidError:
            raise ValueError("Telegram не узнал этот номер. Пишите в формате +7XXXXXXXXXX.")
        except errors.ApiIdInvalidError:
            raise ValueError("api_id или api_hash неверные. Проверьте на my.telegram.org.")

    async def _sign_in_code(self, code: str):
        try:
            await self.client.sign_in(self._phone, code, phone_code_hash=self._hash)
        except errors.SessionPasswordNeededError:
            self.state = "need_password"
            return
        await self._ready()

    def sign_in_code(self, code: str) -> None:
        code = re.sub(r"\D", "", code or "")
        try:
            self.call(self._sign_in_code(code))
        except errors.PhoneCodeInvalidError:
            raise ValueError("Код не подошёл. Проверьте и введите ещё раз.")
        except errors.PhoneCodeExpiredError:
            self.state = "off"
            raise ValueError("Код устарел. Запросите новый.")

    def sign_in_password(self, password: str) -> None:
        async def go():
            await self.client.sign_in(password=password)
            await self._ready()
        try:
            self.call(go())
        except errors.PasswordHashInvalidError:
            raise ValueError("Пароль не подошёл.")

    def logout(self) -> None:
        async def go():
            if self.client:
                try:
                    if await self.client.is_user_authorized():
                        await self.client.log_out()
                finally:
                    await self.client.disconnect()
        try:
            self.call(go(), 30)
        except Exception:
            pass
        self.client, self.state, self.me = None, "off", ""
        for suf in (".session", ".session-journal"):
            p = self.session.with_suffix(suf)
            if p.exists():
                p.unlink()

    # ------------------------------------------------------------ поиск человека
    async def _resolve(self, lead: dict):
        """Ищет живого человека по ссылке t.me или по мобильному (номер в контакты не сохраняется)."""
        c = self.client
        for m in TG_LINK.finditer(lead.get("telegram") or ""):
            name = m.group(1)
            if name.lower() in SKIP_NAMES:
                continue
            try:
                ent = await c.get_entity(name)
            except (ValueError, errors.UsernameInvalidError, errors.UsernameNotOccupiedError):
                continue
            if isinstance(ent, types.User) and not ent.bot:
                return ent
        phones = [lead.get("phone") or ""] + (lead.get("other_phones") or "").replace(";", ",").split(",")
        for ph in phones:
            ph = ph.strip()
            if not ph.startswith("+79"):
                continue
            r = await c(functions.contacts.ImportContactsRequest([types.InputPhoneContact(
                client_id=random.randrange(1, 2**62), phone=ph,
                first_name=(lead.get("title") or "Клиент")[:60], last_name="")]))
            if r.users:
                u = r.users[0]
                try:
                    await c(functions.contacts.DeleteContactsRequest(id=[u]))
                except Exception:
                    pass
                if not u.bot:
                    return u
        return None

    async def _check(self, lead: dict) -> bool:
        u = await self._resolve(lead)
        if u:
            db.update_lead(lead["id"], tg_user_id=u.id, tg_name=_name(u), tg_checked=1)
            return True
        db.update_lead(lead["id"], tg_checked=0)
        return False

    def check(self, lead: dict) -> dict:
        """TG-чекер: есть ли у карточки живой Telegram. Ничего не отправляет."""
        if self.state != "ready":
            return {"ok": False, "reason": "off", "error": "аккаунт не подключён"}
        try:
            return {"ok": True, "found": self.call(self._check(lead), 60)}
        except errors.FloodWaitError as e:
            self.paused_until = max(self.paused_until, time.time() + e.seconds + 30)
            db.update_account(self.id, paused_until=self.paused_until)
            return {"ok": False, "reason": "flood", "error": f"Telegram просит подождать {e.seconds // 60 + 1} мин"}
        except Exception as e:
            return {"ok": False, "reason": "error", "error": str(e)}

    # ------------------------------------------------------------ отправка
    async def _send(self, lead: dict, text: str, force: bool) -> dict:
        c = self.client
        peer = None
        if lead.get("tg_user_id"):
            try:
                peer = await c.get_entity(int(lead["tg_user_id"]))
            except ValueError:
                peer = None
        if peer is None:
            peer = await self._resolve(lead)
        if not peer:
            db.update_lead(lead["id"], tg_checked=0)
            return {"ok": False, "reason": "no_tg", "error": "У этого контакта нет Telegram"}
        db.update_lead(lead["id"], tg_user_id=peer.id, tg_name=_name(peer), tg_checked=1)
        dup = db.contacted_tg(peer.id, lead["id"])
        if dup and not force:
            return {"ok": False, "reason": "dup", "error": f"Этому человеку уже писали («{dup['title']}»)"}
        msg = await c.send_message(peer, text)
        db.add_message(lead["id"], "out", text, "программа", msg.id, account_id=self.id)
        db.update_lead(lead["id"], account_id=self.id)
        return {"ok": True}

    def send(self, lead: dict, text: str, force: bool = False) -> dict:
        """{'ok': True} | {'ok': False, 'reason': 'no_tg'|'dup'|'privacy'|'flood'|'blocked'|'off'|'error', 'error'}"""
        if self.state != "ready":
            return {"ok": False, "reason": "off", "error": "Telegram не подключён."}
        if self.blocked:
            return {"ok": False, "reason": "blocked", "error": "Telegram ограничил сообщения незнакомым."}
        if time.time() < self.paused_until:
            return {"ok": False, "reason": "flood", "error": "Telegram попросил подождать."}
        try:
            return self.call(self._send(lead, text, force), 120)
        except errors.FloodWaitError as e:
            self.paused_until = max(self.paused_until, time.time() + e.seconds + 30)
            db.update_account(self.id, paused_until=self.paused_until)
            db.log(f"[{self.me}] Telegram просит подождать {e.seconds // 60 + 1} мин. Аккаунт на паузе.", "warn")
            return {"ok": False, "reason": "flood", "error": str(e)}
        except errors.PeerFloodError:
            self.blocked = True
            db.update_account(self.id, blocked=1)
            msg = (f"[{self.me}] Telegram ограничил сообщения незнакомым (PeerFlood). Аккаунт выключен из рассылки. "
                   "Проверьте @SpamBot и дайте аккаунту отдохнуть 24–48 часов.")
            db.log(msg, "error")
            self.mgr.notify(msg)
            return {"ok": False, "reason": "blocked", "error": "PeerFlood"}
        except (errors.UserPrivacyRestrictedError, errors.PremiumAccountRequiredError,
                errors.UserIsBlockedError, errors.InputUserDeactivatedError, errors.YouBlockedUserError) as e:
            return {"ok": False, "reason": "privacy", "error": "человек закрыл сообщения от незнакомых"}
        except Exception as e:
            return {"ok": False, "reason": "error", "error": str(e)}

    def notify_me(self, text: str) -> None:
        """Сообщение себе в «Избранное» — чтобы увидеть на телефоне."""
        if self.state != "ready":
            return
        try:
            self.call(self.client.send_message("me", text), 30)
        except Exception:
            pass

    # ------------------------------------------------------------ события
    async def _incoming(self, ev):
        if not ev.is_private:
            return
        lead = db.lead_by_tg(ev.sender_id)
        if not lead:
            return
        text = ev.raw_text or "[вложение]"
        if db.add_message(lead["id"], "in", text, lead.get("tg_name") or "клиент", ev.message.id,
                          ev.message.date.timestamp(), account_id=self.id):
            if not lead.get("account_id"):
                db.update_lead(lead["id"], account_id=self.id)
            if lead["status"] in ("sent", "queued", "new", "talking", "no_tg"):
                db.update_lead(lead["id"], status="replied")
            db.log(f"Ответ от «{lead['title']}» на {self.me}: {text[:80]}")
            if self.mgr.on_incoming:
                threading.Thread(target=self.mgr.on_incoming, args=(lead["id"],), daemon=True).start()

    async def _outgoing(self, ev):
        """Вы написали клиенту сами с телефона — сохраняем в переписку.
        Сообщение себе в «Избранное», начинающееся с /, — команда программе."""
        if not ev.is_private:
            return
        if ev.chat_id == self.my_id:
            text = ev.raw_text or ""
            if text.startswith("/") and self.mgr.on_command:
                answer = await self.loop.run_in_executor(None, self.mgr.on_command, text)
                if answer:
                    await self.client.send_message("me", answer)
            return
        lead = db.lead_by_tg(ev.chat_id)
        if not lead:
            return
        await asyncio.sleep(2)  # сначала программа сохранит своё сообщение
        db.add_message(lead["id"], "out", ev.raw_text or "[вложение]", "вы", ev.message.id,
                       ev.message.date.timestamp(), account_id=self.id)

    async def _history(self, lead: dict, limit: int = 50):
        n = 0
        async for m in self.client.iter_messages(int(lead["tg_user_id"]), limit=limit):
            if db.add_message(lead["id"], "out" if m.out else "in", m.raw_text or "[вложение]",
                              "вы" if m.out else (lead.get("tg_name") or "клиент"), m.id, m.date.timestamp(),
                              account_id=self.id):
                n += 1
        return n

    def sync_history(self, lead: dict) -> int:
        if self.state != "ready" or not lead.get("tg_user_id"):
            return 0
        try:
            return self.call(self._history(lead), 60)
        except Exception:
            return 0


class Manager:
    """Все аккаунты в одном потоке asyncio."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.accounts: dict[int, Account] = {}
        self.on_incoming = None  # callback(lead_id)
        self.on_command = None  # callback(text) -> ответ
        self.remote = False  # сервер без экрана: вход по QR через бота
        self.on_login = None  # callback(acc, event: qr|password|bad_password|done|fail, png)
        self.bot = None  # Telegram-бот для уведомлений, если настроен
        threading.Thread(target=self._run, daemon=True, name="telegram").start()
        for a in db.accounts():
            self.accounts[a["id"]] = self._make(a["id"])

    def _make(self, acc_id: int):
        """Аккаунт со старым входом по коду (api_id) — через Telethon, иначе через Telegram Web."""
        if (db.DATA / f"telegram_{acc_id}.session").exists():
            return Account(acc_id, self.loop, self)
        import tgweb
        return tgweb.WebAccount(acc_id, self)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def resume_all(self) -> None:
        for acc in list(self.accounts.values()):
            threading.Thread(target=acc.resume, daemon=True).start()

    def get(self, acc_id) -> Account:
        acc = self.accounts.get(int(acc_id or 0))
        if not acc:
            raise ValueError("Аккаунт не найден.")
        return acc

    def add(self, phone: str) -> Account:
        acc_id = db.add_account(re.sub(r"[^\d+]", "", phone or ""))
        acc = Account(acc_id, self.loop, self)
        self.accounts[acc_id] = acc
        return acc

    def add_web(self):
        import tgweb
        acc_id = db.add_account("")
        acc = tgweb.WebAccount(acc_id, self)
        self.accounts[acc_id] = acc
        return acc

    def remove(self, acc_id: int) -> None:
        acc = self.get(acc_id)
        acc.logout()
        self.accounts.pop(acc.id, None)
        db.delete_account(acc.id)
        db.log("Аккаунт удалён из программы.")

    def ready(self) -> list[Account]:
        return [a for a in self.accounts.values() if a.state == "ready"]

    def any_ready(self) -> Account | None:
        r = self.ready()
        return r[0] if r else None

    def info(self) -> list[dict]:
        rows = {a["id"]: a for a in db.accounts()}
        return [rows.get(i, {}) | acc.info() for i, acc in self.accounts.items()]

    def senders(self) -> list[Account]:
        """Аккаунты, которым сегодня ещё можно писать, по очереди: сначала наименее загруженные."""
        out = []
        rows = {a["id"]: a for a in db.accounts()}
        now = time.time()
        for acc in self.ready():
            r = rows.get(acc.id)
            if not r or not r["enabled"] or acc.blocked or now < acc.paused_until:
                continue
            if r.get("role") == "check":
                continue
            lim = max(1, int(r.get("effective_limit") or r.get("daily_limit") or 1))
            if r["sent_today"] >= lim:
                continue
            out.append((r["sent_today"] / lim, now < getattr(acc, "phones_until", 0), acc.id, acc))
        return [x[3] for x in sorted(out, key=lambda x: x[:3])]

    def pick_sender(self) -> Account | None:
        s = self.senders()
        return s[0] if s else None

    def checkers(self) -> list[Account]:
        """Аккаунты для проверки номеров: сначала с ролью 'check', потом 'both'."""
        out = []
        rows = {a["id"]: a for a in db.accounts()}
        now = time.time()
        for acc in self.ready():
            r = rows.get(acc.id)
            if not r or not r["enabled"] or acc.blocked or now < acc.paused_until or now < getattr(acc, "phones_until", 0):
                continue
            role = r.get("role") or "both"
            if role == "send":
                continue
            out.append((0 if role == "check" else 1, acc.id, acc))
        return [x[2] for x in sorted(out, key=lambda x: x[:2])]

    def pick_checker(self) -> Account | None:
        c = self.checkers()
        return c[0] if c else None

    def for_lead(self, lead: dict) -> Account | None:
        """Ответ клиенту идёт с того же аккаунта, с которого с ним говорили."""
        if lead.get("account_id"):
            acc = self.accounts.get(int(lead["account_id"]))
            return acc if acc and acc.state == "ready" else None
        return self.pick_sender() or self.any_ready()

    def notify(self, text: str, lead: dict | None = None) -> None:
        if self.bot:
            self.bot.notify(text, lead)
            return
        acc =(self.for_lead(lead) if lead else None) or self.any_ready()
        if acc:
            acc.notify_me(text)
