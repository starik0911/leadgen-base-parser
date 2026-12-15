"""Telegram через Telegram Web: без api_id, вход по QR-коду.

Каждый аккаунт — свой профиль браузера (DATA/tgweb_<id>) и свой поток.
Запросы к Telegram идут через собственные функции Telegram Web
(rootScope.managers.apiManager.invokeApi), кнопки на странице не нажимаются.
Новые ответы клиентов программа забирает, раз в 20 секунд просматривая список чатов.
"""
from __future__ import annotations

import hashlib
import queue
import random
import re
import threading
import time
from concurrent.futures import Future

from playwright.sync_api import sync_playwright

import db
from tg import SKIP_NAMES, TG_LINK

URL = "https://web.telegram.org/k/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/{v} Safari/537.36")
POLL_EVERY = 20
LOGIN_WAIT = 300

INVOKE_JS = """async ([m, p]) => {
  try { return {ok: await rootScope.managers.apiManager.invokeApi(m, p)}; }
  catch (e) { return {err: String((e && (e.type || e.message)) || e), code: e && e.code}; }
}"""
ME_JS = """async () => {
  if (!window.rootScope || !rootScope.myId) return null;
  try { const u = await rootScope.managers.appUsersManager.getSelf();
        return {id: u.id, name: [u.first_name, u.last_name].filter(Boolean).join(' '), username: u.username || ''}; }
  catch (e) { return null; }
}"""

LOGGED_OUT = ("AUTH_KEY_UNREGISTERED", "SESSION_REVOKED", "USER_DEACTIVATED", "AUTH_KEY_INVALID",
              "SESSION_EXPIRED")
PRIVACY = ("USER_PRIVACY_RESTRICTED", "PRIVACY_PREMIUM_REQUIRED", "USER_IS_BLOCKED", "INPUT_USER_DEACTIVATED",
           "YOU_BLOCKED_USER", "USER_BANNED_IN_CHANNEL", "PREMIUM_ACCOUNT_REQUIRED")


class TgError(Exception):
    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def _name(u: dict) -> str:
    return " ".join(x for x in [u.get("first_name"), u.get("last_name")] if x)


def _rand() -> str:
    return str(random.randrange(1, 2**62))


class WebAccount:
    """Один аккаунт Telegram через Telegram Web. Тот же набор методов, что у tg.Account."""

    kind = "web"

    def __init__(self, acc_id: int, mgr):
        self.id = acc_id
        self.mgr = mgr
        self.profile = db.DATA / f"tgweb_{acc_id}"
        self.state = "off"  # off | starting | need_qr | ready | error
        self.error = ""
        self.me = ""
        self.my_id = 0
        row = db.account(acc_id) or {}
        self.paused_until = float(row.get("paused_until") or 0.0)
        self.blocked = bool(row.get("blocked"))
        self.phones_until = float(row.get("phones_until") or 0.0)  # Telegram не даёт искать людей по номеру — до этого времени
        self._err_streak = 0
        self._jobs: queue.Queue = queue.Queue()
        self._ctx = None
        self._page = None
        self._next_poll = 0.0
        self._cmd_min = None  # последний просмотренный id в «Избранном»
        self._stop = False
        self._since = time.time()
        self._pwd = None
        self.polled = 0.0
        self._thread = threading.Thread(target=self._loop, daemon=True, name=f"tgweb-{acc_id}")
        self._thread.start()

    # ------------------------------------------------------------ поток браузера
    def _loop(self):
        with sync_playwright() as p:
            self._pw = p
            while not self._stop:
                try:
                    fn, fut = self._jobs.get(timeout=1)
                except queue.Empty:
                    fn = None
                if fn:
                    try:
                        fut.set_result(fn())
                    except BaseException as e:  # noqa: BLE001 — отдаём вызывающему
                        fut.set_exception(e)
                    continue
                if self.state == "ready" and time.time() >= self._next_poll:
                    self._next_poll = time.time() + POLL_EVERY
                    try:
                        self._poll()
                        self.polled = time.time()
                    except TgError as e:
                        self._on_error(e.kind)
                    except Exception as e:  # сеть, перезагрузка страницы
                        db.log(f"[{self.me}] Telegram Web: не удалось проверить новые сообщения ({e}).", "warn")
            self._close()

    def _submit(self, fn) -> Future:
        fut: Future = Future()
        self._jobs.put((fn, fut))
        return fut

    def call(self, fn, timeout=120):
        if threading.current_thread() is self._thread:
            return fn()
        return self._submit(fn).result(timeout)

    def _close(self):
        try:
            if self._ctx:
                self._ctx.close()
        except Exception:
            pass
        self._ctx = self._page = None

    def _open(self, headless: bool):
        self._close()
        self.profile.mkdir(parents=True, exist_ok=True)
        opts = dict(locale="ru-RU", args=["--disable-blink-features=AutomationControlled"])
        if headless:
            ver = self._pw.chromium.launch(headless=True)
            v = ver.version
            ver.close()
            opts |= dict(headless=True, user_agent=UA.format(v=v), viewport={"width": 1200, "height": 850})
        else:
            opts |= dict(headless=False, no_viewport=True)
            opts["args"] = opts["args"] + ["--window-size=1000,820"]
        self._ctx = self._pw.chromium.launch_persistent_context(str(self.profile), **opts)
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._page.goto(URL, timeout=60000)

    def _wait_me(self, seconds: float) -> dict | None:
        end = time.time() + seconds
        while time.time() < end:
            try:
                me = self._page.evaluate(ME_JS)
            except Exception:
                me = None
                if self._page.is_closed():
                    return None
            if me:
                return me
            time.sleep(1.5)
        return None

    def _alive(self, tries: int = 6) -> bool:
        """Вход рабочий, если Telegram отвечает на запрос (а не только страница помнит пользователя)."""
        for _ in range(tries):
            r = self._page.evaluate(INVOKE_JS, ["updates.getState", {}])
            if "ok" in r:
                return True
            if r.get("err") in LOGGED_OUT:
                return False
            time.sleep(2)
        return False

    def _set_me(self, me: dict):
        self.my_id = int(me["id"])
        self.me = me["name"] + (f" (@{me['username']})" if me.get("username") else "")
        self.state, self.error = "ready", ""
        self._cmd_min = None
        self._since = time.time()
        self._next_poll = time.time() + 3
        db.update_account(self.id, title=self.me)

    # ------------------------------------------------------------ вход
    def _start_headless(self) -> bool:
        self.state = "starting"
        self._open(headless=True)
        me = self._wait_me(45)
        if me and self._alive():
            self._set_me(me)
            db.log(f"Telegram подключён: {self.me}")
            return True
        self._close()
        self.state, self.error = "off", "вход сброшен — подключите заново по QR-коду"
        return False

    def resume(self) -> None:
        """При запуске: если вход уже был, подключиться без QR."""
        if not self.profile.exists():
            return
        try:
            self.call(self._start_headless, 90)
        except Exception as e:
            self.state, self.error = "error", f"Не удалось открыть Telegram Web: {e}"

    def give_password(self, password: str) -> None:
        """Облачный пароль для входа через бота."""
        self._pwd = password

    def _login_remote(self):
        """Вход на сервере без экрана: QR-код уходит картинкой в бота, пароль приходит из бота."""
        m = self.mgr
        self.state, self.error, self._pwd = "need_qr", "", None
        self._open(headless=True)
        page, end, sent, asked = self._page, time.time() + LOGIN_WAIT, "", False
        me = None
        while time.time() < end:
            try:
                me = page.evaluate(ME_JS)
            except Exception:
                me = None
            if me:
                break
            pw = page.query_selector("input[type=password]")
            if pw and pw.is_visible():
                if not asked:
                    self.state, asked = "need_password", True
                    end = time.time() + LOGIN_WAIT
                    m.on_login and m.on_login(self, "password", None)
                if self._pwd:
                    pw.fill(self._pwd)
                    self._pwd = None
                    page.keyboard.press("Enter")
                    time.sleep(5)
                    if pw.is_visible() and not page.evaluate(ME_JS):
                        m.on_login and m.on_login(self, "bad_password", None)
                time.sleep(1.5)
                continue
            qr = page.query_selector('[class*="qrContainer"]')
            if qr and qr.is_visible():  # код в Telegram Web меняется раз в ~28 с — шлём новый сразу
                try:
                    png = qr.screenshot()
                    h = hashlib.md5(png).hexdigest()
                    if h != sent:
                        time.sleep(0.4)  # дать картинке дорисоваться
                        png = qr.screenshot()
                        sent = hashlib.md5(png).hexdigest()
                        m.on_login and m.on_login(self, "qr", png)
                except Exception:
                    pass
            time.sleep(0.7)
        ok = bool(me) and self._alive(tries=15)
        if ok:
            time.sleep(8)  # дать Telegram Web дозаписать ключи входа
            self._set_me(me)
            db.log(f"Telegram подключён: {self.me}")
        else:
            self._close()
            self.state, self.error = "off", "вход не завершён — попробуйте ещё раз"
        m.on_login and m.on_login(self, "done" if ok else "fail", None)

    def login(self) -> None:
        """Открыть окно Telegram Web с QR-кодом. Не ждёт: вход идёт в фоне до 5 минут."""
        if getattr(self.mgr, "remote", False):
            self._submit(self._login_remote)
            return

        def go():
            self.state, self.error = "need_qr", ""
            self._open(headless=False)
            me = self._wait_me(LOGIN_WAIT)
            if me:  # дождаться, пока Telegram Web дозапишет ключи входа, иначе вход «сбросится»
                ok = self._alive(tries=15)
                time.sleep(8)
                if not ok:
                    me = None
            self._close()  # профиль один — окно закрываем, дальше работаем скрыто
            if not me:
                self.state, self.error = "off", "вход не завершён — нажмите «Подключить по QR-коду» ещё раз"
                return
            self._start_headless()
        self._submit(go)

    def logout(self) -> None:
        def go():
            if self.state == "ready":
                try:
                    self._invoke("auth.logOut", {})
                except Exception:
                    pass
            self._close()
        try:
            self.call(go, 30)
        except Exception:
            pass
        self._stop = True
        self.state, self.me = "off", ""

    # для совместимости с tg.Account
    def send_code(self, phone: str) -> None:
        raise ValueError("Этот аккаунт подключается по QR-коду.")

    sign_in_code = sign_in_password = send_code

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
        return {"id": self.id, "state": self.state, "error": self.error, "me": self.me, "kind": self.kind,
                "polled": int(now - self.polled) if self.polled else None,
                "paused": max(0, int(self.paused_until - now)),
                "paused_until": self.paused_until if self.paused_until > now else 0,
                "phones_paused": max(0, int(self.phones_until - now)),
                "phones_until": self.phones_until if self.phones_until > now else 0,
                "blocked": self.blocked}

    # ------------------------------------------------------------ запросы к Telegram
    def _invoke(self, method: str, params: dict):
        r = self._page.evaluate(INVOKE_JS, [method, params])
        if "err" in r:
            raise TgError(r["err"] or "ERROR")
        return r["ok"]

    def _on_error(self, kind: str) -> dict:
        m = re.match(r"FLOOD_WAIT_?(\d*)", kind)
        if m:
            sec = int(m.group(1) or 300)
            self.paused_until = max(self.paused_until, time.time() + sec + 30)
            db.update_account(self.id, paused_until=self.paused_until)
            db.log(f"[{self.me}] Telegram просит подождать {sec // 60 + 1} мин. Аккаунт на паузе.", "warn")
            return {"ok": False, "reason": "flood", "error": f"Telegram просит подождать {sec // 60 + 1} мин"}
        if kind == "PHONE_LIMIT":
            return {"ok": False, "reason": "phone_limit", "error": "поиск по номеру — завтра"}
        if kind == "PEER_FLOOD":
            self.blocked = True
            db.update_account(self.id, blocked=1)
            msg = (f"[{self.me}] Telegram ограничил сообщения незнакомым (PeerFlood). Аккаунт выключен из рассылки. "
                   "Проверьте @SpamBot и дайте аккаунту отдохнуть 24–48 часов.")
            db.log(msg, "error")
            self.mgr.notify(msg)
            return {"ok": False, "reason": "blocked", "error": "PeerFlood"}
        if kind in PRIVACY:
            return {"ok": False, "reason": "privacy", "error": "человек закрыл сообщения от незнакомых"}
        if kind in LOGGED_OUT:
            self._close()
            self.state, self.error = "off", "вход сброшен — подключите заново по QR-коду"
            db.log(f"[{self.me}] Telegram сбросил вход. Подключите аккаунт заново.", "error")
            return {"ok": False, "reason": "off", "error": self.error}
        return {"ok": False, "reason": "error", "error": kind}

    @staticmethod
    def _peer(lead: dict) -> dict:
        return {"_": "inputPeerUser", "user_id": int(lead["tg_user_id"]), "access_hash": lead["tg_access_hash"]}

    def _phone_limit(self) -> None:
        """Telegram не даёт искать по номерам: не просим до завтрашнего утра, иначе ограничение держится дольше."""
        s = db.settings()
        until = db.day_start() + 86400 + int(s.get("hour_from") or 10) * 3600
        if self.phones_until < until:
            self.phones_until = until
            db.update_account(self.id, phones_until=until)
            db.log(f"[{self.me}] Telegram на сегодня не даёт искать людей по номеру. По номерам — завтра, "
                   "сегодня пишу только тем, у кого есть ссылка на Telegram.", "warn")
        raise TgError("PHONE_LIMIT")

    def _resolve(self, lead: dict) -> dict | None:
        """Живой человек по ссылке t.me или по мобильному (из контактов сразу удаляется)."""
        for m in TG_LINK.finditer(lead.get("telegram") or ""):
            name = m.group(1)
            if name.lower() in SKIP_NAMES:
                continue
            try:
                r = self._invoke("contacts.resolveUsername", {"username": name})
            except TgError as e:
                if e.kind.startswith("FLOOD") or e.kind in LOGGED_OUT:
                    raise
                continue
            uid = (r.get("peer") or {}).get("user_id")
            for u in r.get("users") or []:
                if u.get("id") == uid and not (u.get("pFlags") or {}).get("bot"):
                    return u
        phones = [lead.get("phone") or ""] + (lead.get("other_phones") or "").replace(";", ",").split(",")
        for ph in phones:
            ph = ph.strip()
            if not ph.startswith("+79"):
                continue
            if time.time() < self.phones_until:
                raise TgError("PHONE_LIMIT")
            try:
                r = self._invoke("contacts.importContacts", {"contacts": [{
                    "_": "inputPhoneContact", "client_id": _rand(), "phone": ph[1:],
                    "first_name": (lead.get("title") or "Клиент")[:60], "last_name": ""}]})
            except TgError as e:
                if e.kind.startswith("FLOOD"):
                    self._phone_limit()
                raise
            users = r.get("users") or []
            if not users:
                try:  # второй способ: поиск по номеру без добавления в контакты
                    rp = self._invoke("contacts.resolvePhone", {"phone": ph[1:]})
                    uid = (rp.get("peer") or {}).get("user_id")
                    users = [u for u in rp.get("users") or [] if u.get("id") == uid]
                except TgError as e:
                    if e.kind.startswith("FLOOD"):
                        self._phone_limit()
                    if e.kind in LOGGED_OUT:
                        raise
                if not users and r.get("retry_contacts"):
                    self._phone_limit()  # Telegram на сегодня не даёт искать по номерам
            if users:
                u = users[0]
                try:
                    self._invoke("contacts.deleteContacts", {"id": [
                        {"_": "inputUser", "user_id": u["id"], "access_hash": u.get("access_hash")}]})
                except TgError:
                    pass
                if not (u.get("pFlags") or {}).get("bot"):
                    return u
        return None

    def _remember(self, lead: dict, u: dict) -> dict:
        upd = {"tg_user_id": u["id"], "tg_name": _name(u), "tg_access_hash": u.get("access_hash"), "tg_checked": 1}
        uname = (u.get("username") or "").strip()
        if uname and "t.me/" not in (lead.get("telegram") or "").lower():
            upd["telegram"] = f"https://t.me/{uname}"
        db.update_lead(lead["id"], **upd)
        return db.lead(lead["id"])

    def check(self, lead: dict) -> dict:
        """TG-чекер: есть ли у карточки живой Telegram. Ничего не отправляет."""
        if self.state != "ready":
            return {"ok": False, "reason": "off", "error": "аккаунт не подключён"}

        def go():
            u = self._resolve(lead)
            if u:
                self._remember(lead, u)
                return {"ok": True, "found": True}
            db.update_lead(lead["id"], tg_checked=0)
            return {"ok": True, "found": False}
        try:
            return self.call(go, 60)
        except TgError as e:
            return self._on_error(e.kind)
        except Exception as e:
            return {"ok": False, "reason": "error", "error": str(e)}

    # ------------------------------------------------------------ отправка
    @staticmethod
    def _sent_id(r: dict) -> int | None:
        if r.get("_") == "updateShortSentMessage":
            return r.get("id")
        for up in r.get("updates") or []:
            if up.get("_") == "updateMessageID":
                return up.get("id")
            if up.get("_") == "updateNewMessage":
                return (up.get("message") or {}).get("id")
        return None

    def send(self, lead: dict, text: str, force: bool = False) -> dict:
        """{'ok': True} | {'ok': False, 'reason': 'no_tg'|'dup'|'privacy'|'flood'|'blocked'|'off'|'error', 'error'}"""
        if self.state != "ready":
            return {"ok": False, "reason": "off", "error": "Telegram не подключён."}
        if self.blocked:
            return {"ok": False, "reason": "blocked", "error": "Telegram ограничил сообщения незнакомым."}
        if time.time() < self.paused_until:
            return {"ok": False, "reason": "flood", "error": "Telegram попросил подождать."}

        def go():
            cur = db.lead(lead["id"]) or lead
            if not (cur.get("tg_user_id") and cur.get("tg_access_hash")):
                u = self._resolve(cur)
                if not u:
                    db.update_lead(cur["id"], tg_checked=0)
                    return {"ok": False, "reason": "no_tg", "error": "У этого контакта нет Telegram"}
                cur = self._remember(cur, u)
            dup = db.contacted_tg(int(cur["tg_user_id"]), cur["id"])
            if dup and not force:
                return {"ok": False, "reason": "dup", "error": f"Этому человеку уже писали («{dup['title']}»)"}
            try:
                r = self._invoke("messages.sendMessage", {"peer": self._peer(cur), "message": text,
                                                          "random_id": _rand()})
            except TgError as e:
                if e.kind != "PEER_ID_INVALID":
                    raise
                # tg_access_hash уникален для каждого аккаунта — перенаходим контакт с текущего аккаунта
                u = self._resolve(cur)
                if not u:
                    db.update_lead(cur["id"], tg_checked=0)
                    return {"ok": False, "reason": "no_tg", "error": "У этого контакта нет Telegram"}
                cur = self._remember(cur, u)
                r = self._invoke("messages.sendMessage", {"peer": self._peer(cur), "message": text,
                                                          "random_id": _rand()})
            db.add_message(cur["id"], "out", text, "программа", self._sent_id(r), account_id=self.id)
            db.update_lead(cur["id"], account_id=self.id)
            return {"ok": True}
        try:
            return self.call(go, 120)
        except TgError as e:
            return self._on_error(e.kind)
        except Exception as e:
            return {"ok": False, "reason": "error", "error": str(e)}

    def notify_me(self, text: str) -> None:
        """Сообщение себе в «Избранное» — чтобы увидеть на телефоне."""
        if self.state != "ready":
            return
        try:
            self.call(lambda: self._invoke("messages.sendMessage", {
                "peer": {"_": "inputPeerSelf"}, "message": text, "random_id": _rand()}), 30)
        except Exception:
            pass

    # ------------------------------------------------------------ входящие
    def _history(self, peer: dict, min_id: int = 0, limit: int = 30) -> list[dict]:
        r = self._invoke("messages.getHistory", {"peer": peer, "offset_id": 0, "offset_date": 0, "add_offset": 0,
                                                 "limit": limit, "max_id": 0, "min_id": min_id, "hash": 0})
        return sorted((m for m in r.get("messages") or [] if m.get("_") == "message"), key=lambda m: m["id"])

    def _save(self, lead: dict, msgs: list[dict]) -> int:
        """Сохраняет сообщения в переписку. Возвращает число новых входящих."""
        new_in = 0
        for m in msgs:
            out = bool((m.get("pFlags") or {}).get("out"))
            text = m.get("message") or "[вложение]"
            if db.add_message(lead["id"], "out" if out else "in", text,
                              "вы" if out else (lead.get("tg_name") or "клиент"), m["id"], float(m["date"]),
                              account_id=self.id) and not out:
                new_in += 1
        return new_in

    def _poll(self):
        r = self._invoke("messages.getDialogs", {"offset_peer": {"_": "inputPeerEmpty"}, "limit": 40,
                                                 "offset_date": 0, "offset_id": 0, "hash": 0})
        users = {u["id"]: u for u in r.get("users") or []}
        for d in r.get("dialogs") or []:
            peer = d.get("peer") or {}
            if peer.get("_") != "peerUser":
                continue
            uid, top = peer["user_id"], d.get("top_message") or 0
            if uid == self.my_id:
                self._commands(top)
                continue
            lead = db.lead_by_tg(uid)
            if not lead or not (lead.get("sent_at") or db.messages(lead["id"])):
                continue
            last = db.last_tg_msg(lead["id"])
            if top <= last:
                continue
            u = users.get(uid) or {}
            if u.get("access_hash") and not lead.get("tg_access_hash"):
                db.update_lead(lead["id"], tg_access_hash=u["access_hash"])
            new_in = self._save(lead, self._history(
                {"_": "inputPeerUser", "user_id": uid, "access_hash": u.get("access_hash") or lead.get("tg_access_hash")},
                min_id=last))
            if new_in:
                if not lead.get("account_id"):
                    db.update_lead(lead["id"], account_id=self.id)
                if lead["status"] in ("sent", "queued", "new", "talking", "no_tg"):
                    db.update_lead(lead["id"], status="replied")
                db.log(f"Ответ от «{lead['title']}» на {self.me}.")
                if self.mgr.on_incoming:
                    threading.Thread(target=self.mgr.on_incoming, args=(lead["id"],), daemon=True).start()

    def _commands(self, top: int):
        """Команды из «Избранного»: сообщения себе, начинающиеся с /."""
        if self._cmd_min is not None and top <= self._cmd_min:
            return
        msgs = self._history({"_": "inputPeerSelf"}, min_id=self._cmd_min or 0, limit=20)
        self._cmd_min = max([top] + [m["id"] for m in msgs])
        for m in msgs:
            if float(m.get("date") or 0) < self._since - 5:  # старые команды не повторяем
                continue
            text = (m.get("message") or "").strip().replace("／", "/").replace("⁄", "/")
            if text.startswith("/") and self.mgr.on_command:
                db.log(f"[{self.me}] Команда с телефона: {text[:40]}")
                def answer(t=text):
                    a = self.mgr.on_command(t)
                    if a:
                        self.notify_me(a)
                threading.Thread(target=answer, daemon=True).start()

    def sync_history(self, lead: dict) -> int:
        if self.state != "ready" or not lead.get("tg_user_id"):
            return 0

        def go():
            cur = db.lead(lead["id"]) or lead
            if not cur.get("tg_access_hash"):
                return 0
            return self._save(cur, self._history(self._peer(cur), limit=50))
        try:
            return self.call(go, 60)
        except Exception:
            return 0
