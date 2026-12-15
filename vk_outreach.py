"""Отправка сообщений в ВКонтакте через Playwright (сохранённый профиль браузера).

Пишет мастерам и сообществам ВК, у которых не нашёлся Telegram.
При капче или ограничении не обходит защиту — сразу ставит паузу и уведомляет владельца.
"""
from __future__ import annotations

import queue
import re
import threading
import time
from concurrent.futures import Future

from playwright.sync_api import sync_playwright

import db

VK_URL = "https://vk.com/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
LOGIN_WAIT = 300


def _vk_peer_url(lead: dict) -> str:
    """Ссылка для прямого открытия диалога в ВК: write-<gid> для групп, write<uid> для людей."""
    oid = str(lead.get("org_id") or "")
    if oid.startswith("vk_u_"):
        return f"https://vk.com/write{oid[5:]}"
    if oid.startswith("vk_"):
        return f"https://vk.com/write-{oid[3:]}"
    vk = (lead.get("vk") or "").strip()
    if vk:
        return vk if vk.startswith("http") else "https://" + vk
    return ""


class VkSender:
    """Один подключённый аккаунт ВКонтакте для отправки сообщений."""

    def __init__(self, mgr=None):
        self.mgr = mgr
        self.profile = db.DATA / "vk_profile"
        self.state = "off"  # off | starting | need_login | ready | error
        self.error = ""
        self.me = ""
        self.paused_until = 0.0
        self._jobs: queue.Queue = queue.Queue()
        self._ctx = None
        self._page = None
        self._stop = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name="vk-outreach")
        self._thread.start()

    def info(self) -> dict:
        now = time.time()
        return {
            "state": self.state,
            "error": self.error,
            "me": self.me,
            "paused": max(0, int(self.paused_until - now)),
            "paused_until": self.paused_until if self.paused_until > now else 0,
            "sent_today": db.vk_sent_today(),
        }

    def _loop(self):
        with sync_playwright() as p:
            self._pw = p
            while not self._stop:
                try:
                    fn, fut = self._jobs.get(timeout=1)
                except queue.Empty:
                    continue
                try:
                    fut.set_result(fn())
                except BaseException as e:  # noqa: BLE001
                    fut.set_exception(e)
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
        if self._ctx:
            try:
                self._ctx.close()
            except Exception:
                pass
        self._ctx = self._page = None

    def _open(self, headless: bool = True):
        self._close()
        self.profile.mkdir(parents=True, exist_ok=True)
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            (self.profile / name).unlink(missing_ok=True)
        self._ctx = self._pw.chromium.launch_persistent_context(
            str(self.profile), headless=headless, user_agent=UA, locale="ru-RU",
            viewport={"width": 1280, "height": 860},
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()

    def _is_logged_in(self) -> bool:
        try:
            url = self._page.url or ""
            if "id.vk." in url or "login" in url:
                return False
            # Авторизованный ВК имеет верхнее меню профиля или левое меню с /im
            has_menu = self._page.evaluate(
                "() => !!(document.querySelector('#top_profile_link, a[href*=\"/im\"], [data-testid=\"left_nav_im\"]'))"
            )
            return bool(has_menu)
        except Exception:
            return False

    def _read_me(self) -> str:
        try:
            name = self._page.evaluate(
                "() => (document.querySelector('#top_profile_link')?.getAttribute('aria-label') "
                "|| document.querySelector('#top_profile_link img')?.getAttribute('alt') || '').trim()"
            )
            return name or "ВКонтакте"
        except Exception:
            return "ВКонтакте"

    def resume(self) -> None:
        if not self.profile.exists():
            return

        def go():
            self.state, self.error = "starting", ""
            try:
                self._open(headless=True)
                self._page.goto("https://vk.com/im", wait_until="domcontentloaded", timeout=45000)
                time.sleep(3)
                if self._is_logged_in():
                    self.me = self._read_me()
                    self.state = "ready"
                    db.log(f"ВКонтакте подключён: {self.me}")
                else:
                    self._close()
                    self.state, self.error = "off", "нужен вход в ВКонтакте"
            except Exception as e:
                self._close()
                self.state, self.error = "error", f"ВК не открылся: {e}"

        self._submit(go)

    def login(self) -> None:
        """Вход в ВК: на сервере шлёт QR-код в Telegram-бот, на ПК открывает окно браузера."""
        remote = bool(self.mgr and self.mgr.remote)

        def go():
            self.state, self.error = "need_login", ""
            try:
                self._open(headless=remote)
                self._page.goto("https://vk.com/", wait_until="domcontentloaded", timeout=45000)
                time.sleep(3)
                if self._is_logged_in():
                    self.me = self._read_me()
                    self.state = "ready"
                    db.log(f"ВКонтакте подключён: {self.me}")
                    return
                if remote and self.mgr and self.mgr.bot:
                    # Пытаемся переключиться на QR-код и отправить скриншот в бота
                    try:
                        qr_btn = self._page.locator("button:has-text('QR'), [data-testid*='qr']").first
                        if qr_btn.count():
                            qr_btn.click(timeout=3000)
                            time.sleep(2)
                    except Exception:
                        pass
                    png = self._page.screenshot()
                    self.mgr.bot.send_photo_owners(
                        png,
                        "Отсканируйте QR-код в приложении ВКонтакте (или войдите), чтобы подключить отправку в ВК. Жду 5 минут.",
                    )
                deadline = time.time() + LOGIN_WAIT
                while time.time() < deadline and not self._stop:
                    time.sleep(3)
                    if self._is_logged_in():
                        self.me = self._read_me()
                        self.state = "ready"
                        db.log(f"ВКонтакте подключён: {self.me}")
                        if not remote:
                            # Перезапускаем в скрытом режиме
                            self._open(headless=True)
                            self._page.goto("https://vk.com/im", wait_until="domcontentloaded", timeout=45000)
                        if self.mgr:
                            self.mgr.notify(f"✅ ВКонтакте подключён: {self.me}")
                        return
                self._close()
                self.state, self.error = "off", "время входа истекло — попробуйте снова"
            except Exception as e:
                self._close()
                self.state, self.error = "error", f"Ошибка входа в ВК: {e}"

        self._submit(go)

    def unblock(self) -> None:
        self.paused_until = 0.0

    def send(self, lead: dict, text: str) -> dict:
        """Отправка одного сообщения в ВК. Возвращает {'ok': True} или {'ok': False, 'reason', 'error'}."""
        if self.state != "ready" or not self._page:
            return {"ok": False, "reason": "off", "error": "ВКонтакте не подключён."}
        if time.time() < self.paused_until:
            return {"ok": False, "reason": "flood", "error": "ВКонтакте на паузе."}
        url = _vk_peer_url(lead)
        if not url:
            return {"ok": False, "reason": "no_vk", "error": "Нет ссылки на ВКонтакте."}

        def go():
            self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
            time.sleep(3)
            if not self._is_logged_in():
                self.state, self.error = "off", "сессия ВК сброшена — войдите заново"
                return {"ok": False, "reason": "off", "error": self.error}

            body_text = (self._page.inner_text("body") or "").lower()
            if "подтвердите, что вы не робот" in body_text or "captcha" in (self._page.url or "").lower():
                hours = max(1, int(db.settings().get("cooldown_hours") or 24))
                self.paused_until = time.time() + hours * 3600
                msg = f"[ВКонтакте] Появилась капча — ВК-рассылка поставлена на паузу на {hours} ч."
                db.log(msg, "warn")
                if self.mgr:
                    self.mgr.notify(msg)
                return {"ok": False, "reason": "flood", "error": "капча ВК"}

            if any(p in body_text for p in (
                "вы не можете отправить сообщение",
                "сообщество запретило",
                "пользователь ограничил",
                "нельзя отправить сообщение",
            )):
                return {"ok": False, "reason": "privacy", "error": "сообщения в ВК закрыты"}

            # Если открылась страница группы/профиля (а не /write), пробуем нажать «Написать сообщение»
            if "/write" not in (self._page.url or "") and "/im" not in (self._page.url or ""):
                btn = self._page.locator("a:has-text('Сообщение'), button:has-text('Сообщение'), a[href*='/write']").first
                if btn.count():
                    btn.click(timeout=5000)
                    time.sleep(2.5)

            # Поле ввода сообщения в ВК (и в новом, и в классическом интерфейсе)
            inp = self._page.locator(
                "div.im_editable, div[role='textbox'][contenteditable='true'], "
                "div.ConvoComposer__input [contenteditable='true'], [data-testid='composer-input']"
            ).first
            if not inp.count():
                return {"ok": False, "reason": "privacy", "error": "не найдено поле для сообщения в ВК (вероятно, закрыты)"}

            inp.click(timeout=5000)
            time.sleep(0.4)
            # Вставляем текст построчно (Shift+Enter для переносов)
            lines = text.split("\n")
            for idx, line in enumerate(lines):
                if line:
                    self._page.keyboard.insert_text(line)
                if idx < len(lines) - 1:
                    self._page.keyboard.press("Shift+Enter")
            time.sleep(0.5)
            self._page.keyboard.press("Enter")
            time.sleep(2)

            after = (self._page.inner_text("body") or "").lower()
            if "подтвердите, что вы не робот" in after or "введите код с картинки" in after:
                hours = max(1, int(db.settings().get("cooldown_hours") or 24))
                self.paused_until = time.time() + hours * 3600
                msg = f"[ВКонтакте] ВК запросил капчу при отправке — пауза на {hours} ч."
                db.log(msg, "warn")
                if self.mgr:
                    self.mgr.notify(msg)
                return {"ok": False, "reason": "flood", "error": "капча ВК"}

            if "превысили лимит" in after or "слишком много сообщений" in after:
                hours = max(1, int(db.settings().get("cooldown_hours") or 24))
                self.paused_until = time.time() + hours * 3600
                msg = f"[ВКонтакте] Достигнут дневной лимит ВК — пауза на {hours} ч."
                db.log(msg, "warn")
                if self.mgr:
                    self.mgr.notify(msg)
                return {"ok": False, "reason": "flood", "error": "лимит ВК"}

            db.add_message(lead["id"], "out", text, "программа (ВК)")
            return {"ok": True}

        try:
            return self.call(go, 90)
        except Exception as e:
            return {"ok": False, "reason": "error", "error": str(e)}
