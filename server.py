"""NEXORA LeadGen: программа целиком. Запуск: pythonw server.py

Сервер слушает только 127.0.0.1, принимает запросы с токеном и окно открывает в Chrome (режим приложения).
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import ai
import calls
import db
import leadgen
import outreach
import tg
import vk_outreach
import vk_parser

PORT = int(os.environ.get("LEADGEN_PORT") or 8765)  # у каждой компании на сервере свой порт
UI = Path(__file__).with_name("ui")
TOKEN = secrets.token_urlsafe(24)
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.css": ("app.css", "text/css; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"), "/icon.svg": ("icon.svg", "image/svg+xml")}

log = logging.getLogger("leadgen")


class DbLog(logging.Handler):
    def emit(self, record):
        try:
            db.log(record.getMessage(), {"WARNING": "warn", "ERROR": "error"}.get(record.levelname, "info"))
        except Exception:
            pass


# ---------------------------------------------------------------- сбор

class Parser:
    def __init__(self):
        self.thread: threading.Thread | None = None
        self.added = self.dup = 0
        self.started = 0.0
        self.on_done = None  # callback(added, dup, result) — бот сообщает, что сбор закончен

    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def info(self) -> dict:
        return {"running": self.running(), "added": self.added, "dup": self.dup,
                "seconds": int(time.time() - self.started) if self.running() else 0}

    def start(self, cities: list[str], queries: list[str], limit: int, grid: bool, no_site: bool, headless: bool,
              source: str = "yandex"):
        if self.running():
            raise ValueError("Сбор уже идёт.")
        if not cities or not queries:
            raise ValueError("Укажите хотя бы один город и одну рубрику.")
        if source == "vk" and not (db.settings().get("vk_token") or "").strip():
            raise ValueError("Сначала укажите сервисный ключ ВКонтакте в разделе «Настройки» → «ВКонтакте».")
        self.added = self.dup = 0
        self.started = time.time()
        label = ("ВК: " if source == "vk" else "") + ", ".join(queries)
        run_id = db.run_start(", ".join(cities), label)

        def sink(lead):
            r = db.add_lead(lead)
            if r == "added":
                self.added += 1
            else:
                self.dup += 1
            return r

        def job():
            result = "готово"
            try:
                if source == "vk":
                    vk_parser.run(cities, queries, limit, no_site, db.settings().get("vk_token") or "", sink=sink)
                else:
                    leadgen.run(cities, queries, limit, None, headless, 3 if grid else 0, no_site, sink=sink)
                if leadgen.STOP.is_set():
                    result = "остановлен"
                log.info("Сбор закончен: новых %d, уже были в базе %d.", self.added, self.dup)
            except Exception as e:
                result = f"ошибка: {e}"
                log.error("Сбор прерван: %s", e)
            db.run_finish(run_id, self.added + self.dup, self.added, self.dup, result)
            if self.on_done:
                try:
                    self.on_done(self.added, self.dup, result)
                except Exception:
                    pass

        self.thread = threading.Thread(target=job, daemon=True, name="parser")
        self.thread.start()

    def stop(self):
        leadgen.STOP.set()


# ---------------------------------------------------------------- импорт / экспорт Excel

XLSX_MAP = {"Город": "city", "Рубрика": "query", "Название": "title", "Категории": "categories", "Телефон": "phone",
            "Тип телефона": "phone_type", "Другие телефоны": "other_phones", "Telegram": "telegram",
            "WhatsApp": "whatsapp", "ВКонтакте": "vk", "Сайт": "site", "Тип сайта": "site_type", "Адрес": "address",
            "Рейтинг": "rating", "Оценок": "rating_count", "Ссылка Я.Карты": "url", "ID": "org_id"}


def import_xlsx(path: Path) -> tuple[int, int]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True)
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    head = [str(h or "").strip() for h in next(rows, [])]
    idx = {XLSX_MAP[h]: i for i, h in enumerate(head) if h in XLSX_MAP}
    added = dup = 0
    for r in rows:
        d = {f: (r[i] if i < len(r) else None) for f, i in idx.items()}
        d = {k: ("" if v is None and k not in ("rating", "rating_count") else v) for k, v in d.items()}
        d["org_id"] = str(d.get("org_id") or "")
        res = db.add_lead_dict(d)
        added += res == "added"
        dup += res == "dup"
    wb.close()
    return added, dup


def import_folder() -> tuple[int, int]:
    a = d = 0
    for p in sorted(leadgen.DEFAULT_OUT.glob("leads_*.xlsx")):
        try:
            x, y = import_xlsx(p)
            a, d = a + x, d + y
        except Exception as e:
            log.warning("Не прочитал %s: %s", p.name, e)
    return a, d


EXPORT_COLS = [("Название", "title", 34), ("Город", "city", 14), ("Рубрика", "query", 16), ("Этап", "status", 13),
               ("Телефон", "phone", 15), ("Telegram", "telegram", 24), ("WhatsApp", "whatsapp", 22),
               ("Сайт", "site", 28), ("Тип сайта", "site_type", 10), ("Адрес", "address", 36),
               ("Рейтинг", "rating", 8), ("Оценок", "rating_count", 8), ("Следующий шаг", "next_step", 28),
               ("Заметка", "note", 30), ("Ссылка Я.Карты", "url", 20)]


def export_xlsx(where: dict) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    items = db.list_leads(limit=100000, **where)["items"]
    wb = Workbook()
    ws = wb.active
    ws.title = "Лиды"
    ws.append([c[0] for c in EXPORT_COLS])
    for it in items:
        ws.append([db.STATUSES.get(it[k], it[k]) if k == "status" else it.get(k) for _, k, _ in EXPORT_COLS])
    for i, (_, _, w) in enumerate(EXPORT_COLS, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
        c = ws.cell(1, i)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="2B2B2B")
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions
    out = db.DATA / "export"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"leads_{time.strftime('%Y-%m-%d_%H-%M')}.xlsx"
    wb.save(path)
    return path


# ---------------------------------------------------------------- HTTP

MGR: tg.Manager
OUT: outreach.Outreach
PARSER = Parser()


def state() -> dict:
    s = db.settings()
    return {"accounts": MGR.info(), "vk": VK.info() if VK else {"state": "off"}, "outreach": OUT.info(),
            "parser": PARSER.info(), "facets": db.facets(),
            "statuses": db.STATUSES, "ai": ai.enabled(s), "api_ready": bool(s["tg_api_id"] and s["tg_api_hash"]),
            "need_you": db.one("select count(*) n from leads where status in ('handoff','replied')")["n"],
            "calls_due": db.one("select count(*) n from leads where status='callback' and call_at<=?", (time.time(),))["n"]}


class Api(BaseHTTPRequestHandler):
    server_version = "NEXORA"

    def log_message(self, *a):
        pass

    # --- защита: только наш адрес и только с токеном
    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                             "connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code=200):
        self._send(code, json.dumps(data, ensure_ascii=False, default=str).encode())

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 5_000_000:
            raise ValueError("Слишком большой запрос.")
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method: str):
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        u = urlparse(self.path)
        path = u.path
        if method == "GET" and path in STATIC:
            name, ctype = STATIC[path]
            data = (UI / name).read_bytes()
            if name == "index.html":
                data = data.replace(b"__TOKEN__", TOKEN.encode())
            return self._send(200, data, ctype)
        if path == "/health":
            return self._json({"ok": True})
        if not path.startswith("/api/"):
            return self._send(404, b"not found", "text/plain")
        if not secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            return self._json({"error": "Нет доступа. Перезапустите программу."}, 403)
        try:
            qs = {k: v[0] for k, v in parse_qs(u.query).items()}
            body = self._body() if method == "POST" else {}
            res = route(method, path[5:], qs, body)
            self._json(res if res is not None else {"ok": True})
        except ValueError as e:
            self._json({"error": str(e)}, 400)
        except Exception as e:
            traceback.print_exc()
            self._json({"error": f"Ошибка: {e}"}, 500)


def lead_or_404(lead_id) -> dict:
    lead = db.lead(int(lead_id))
    if not lead:
        raise ValueError("Карточка не найдена.")
    return lead


def route(method: str, p: str, qs: dict, b: dict):
    global LAST_PING
    LAST_PING = time.time()
    parts = p.strip("/").split("/")
    # --- общее
    if p == "state":
        return state()
    if p == "events":
        return db.events(int(qs.get("after") or 0))
    if p == "settings":
        if method == "POST":
            db.save_settings(b)
        return db.public_settings()
    if p == "runs":
        return db.runs()
    # --- лиды
    if p == "leads":
        return db.list_leads(status=qs.get("status", ""), search=qs.get("q", ""), site=qs.get("site", ""),
                             contact=qs.get("contact", ""), city=qs.get("city", ""), query=qs.get("query", ""),
                             hot=qs.get("hot", ""),
                             limit=min(1000, int(qs.get("limit") or 300)), offset=int(qs.get("offset") or 0))
    if parts[0] == "lead" and len(parts) >= 2:
        lead = lead_or_404(parts[1])
        act = parts[2] if len(parts) > 2 else ""
        if act == "" and method == "POST":
            db.update_lead(lead["id"], **{k: b[k] for k in ("status", "note", "draft", "next_step") if k in b})
            return db.lead(lead["id"])
        if act == "":
            acc = MGR.for_lead(lead) if lead.get("tg_user_id") else None
            if acc and not db.messages(lead["id"]):
                acc.sync_history(lead)
            return {"lead": db.lead(lead["id"]), "messages": db.messages(lead["id"]),
                    "problem": ai.site_problem(lead)}
        if act == "draft":
            s = db.settings()
            hist = db.messages(lead["id"])
            text = (ai.draft_reply(lead, hist, s) if any(m["direction"] == "in" for m in hist)
                    else ai.first_message(lead, s))
            db.update_lead(lead["id"], draft=text)
            return {"draft": text}
        if act == "send":
            text = (b.get("text") or "").strip()
            if not text:
                raise ValueError("Пустое сообщение.")
            acc = MGR.get(b["account_id"]) if b.get("account_id") else MGR.for_lead(lead)
            if not acc:
                raise ValueError("Нет подключённого аккаунта Telegram для этого диалога.")
            first = not lead.get("sent_at")
            r = acc.send(lead, text, force=bool(b.get("force")))
            if not r["ok"]:
                if r["reason"] == "no_tg":
                    db.update_lead(lead["id"], status="no_tg")
                raise ValueError(r.get("error") or "Не отправилось.")
            upd = {"draft": ""}
            if first:
                upd |= {"status": "sent", "sent_at": time.time()}
            elif lead["status"] in ("replied", "handoff"):
                upd["status"] = "talking"
            db.update_lead(lead["id"], **upd)
            return {"ok": True, "messages": db.messages(lead["id"])}
        if act == "check":
            acc = MGR.pick_checker() or MGR.any_ready()
            if not acc:
                raise ValueError("Подключите Telegram в настройках.")
            return acc.check(lead)
    if p == "bulk" and method == "POST":
        ids = [int(i) for i in b.get("ids") or []]
        action = b.get("action")
        if action == "queue":
            n = 0
            for i in ids:
                lead = db.lead(i)
                if lead and not lead.get("sent_at") and lead["status"] in ("new", "skip", "no_tg"):
                    db.update_lead(i, status="queued")
                    n += 1
            return {"ok": True, "n": n}
        if action == "status" and b.get("status") in db.STATUSES:
            for i in ids:
                db.update_lead(i, status=b["status"])
            return {"ok": True, "n": len(ids)}
        if action == "check":
            if not (MGR.pick_checker() or MGR.any_ready()):
                raise ValueError("Подключите аккаунт Telegram с ролью проверки номеров.")
            return {"ok": True, "n": OUT.check(ids)}
        raise ValueError("Неизвестное действие.")
    if p == "calls" and method == "GET":
        lead = db.lead(int(qs["id"][0])) if qs.get("id") else calls.next_lead(0)
        if lead and not (lead.get("call_script") or "").strip() and calls.make_script(lead):
            lead = db.lead(lead["id"])
        calls.prepare_next(0)
        c = calls.counts()
        return {"lead": lead, "card": calls.card(lead) if lead else "", "script": calls.script(lead) if lead else "",
                "counts": c}
    if p == "calls" and method == "POST":
        lead = calls.record(int(b["id"]), b["result"], b.get("later", ""), (b.get("note") or "").strip())
        return {"ok": True, "status": lead["status"]}
    if p == "dialogs":
        return db.dialogs()
    # --- сбор
    if p == "parse/start" and method == "POST":
        source = "vk" if b.get("source") == "vk" else "yandex"
        db.save_settings({"parse_cities": b.get("cities", ""), "parse_queries": b.get("queries", ""),
                          "parse_limit": b.get("limit", 0), "parse_grid": b.get("grid"),
                          "parse_no_site": b.get("no_site"), "parse_headless": b.get("headless"),
                          "parse_source": source})
        PARSER.start(leadgen.split_list(b.get("cities", "").replace(",", ";")),
                     leadgen.split_list(b.get("queries", "")), max(0, int(b.get("limit") or 0)),
                     bool(b.get("grid")), bool(b.get("no_site")), bool(b.get("headless")), source=source)
        return PARSER.info()
    if p == "parse/stop":
        PARSER.stop()
        return PARSER.info()
    # --- рассылка
    if p == "outreach" and method == "POST":
        db.save_settings(b)
        if b.get("outreach_on") and OUT.next_at < time.time():
            OUT.next_at = time.time() + 20
        return OUT.info()
    if p == "outreach/now" and method == "POST":
        return OUT.send_now() | {"info": OUT.info()}
    # --- аккаунты
    if p == "vk/login" and method == "POST":
        VK.login()
        return VK.info()
    if p == "vk/unblock" and method == "POST":
        VK.unblock()
        return VK.info()
    if p == "accounts/add_web" and method == "POST":
        acc = MGR.add_web()
        acc.login()
        return acc.info()
    if p == "accounts/add" and method == "POST":
        acc = MGR.add(b.get("phone", ""))
        try:
            acc.send_code(b.get("phone", ""))
        except Exception:
            MGR.remove(acc.id)
            raise
        return acc.info()
    if parts[0] == "account" and len(parts) == 3 and method == "POST":
        acc = MGR.get(parts[1])
        act = parts[2]
        if act == "code":
            acc.sign_in_code(b.get("code", ""))
        elif act == "password":
            acc.sign_in_password(b.get("password", ""))
        elif act == "qr":
            acc.login()
        elif act == "resend":
            acc.send_code(b.get("phone") or db.one("select phone from accounts where id=?", (acc.id,))["phone"])
        elif act == "update":
            db.update_account(acc.id, **{k: b[k] for k in ("daily_limit", "enabled", "role", "warmup") if k in b})
        elif act == "remove":
            MGR.remove(acc.id)
            return {"ok": True}
        elif act == "unblock":
            acc.unblock()
        return acc.info()
    # --- нейросеть
    if p == "ai/test" and method == "POST":
        return {"answer": ai.test(db.settings())}
    if p == "ai/preview" and method == "POST":
        lead = db.one("select * from leads where status='new' order by rating_count desc limit 1") or {
            "title": "Студия «ТЕСТ»", "city": "Ростов-на-Дону", "site_type": "нет", "rating": 4.9, "rating_count": 120}
        s = db.settings()
        return {"lead": lead.get("title"), "text": ai.first_message(lead, s), "template": ai.template(lead, s)}
    # --- файлы
    if p == "export" and method == "POST":
        path = export_xlsx({k: b.get(k, "") for k in ("status", "search", "site", "contact", "city", "query")})
        os.startfile(path.parent)
        return {"path": str(path)}
    if p == "import" and method == "POST":
        a, d = import_folder()
        log.info("Импорт Excel из %s: новых %d, уже были %d.", leadgen.DEFAULT_OUT, a, d)
        return {"added": a, "dup": d}
    if p == "open-data" and method == "POST":
        os.startfile(db.DATA)
        return {"ok": True}
    if p == "ping":
        return {"ok": True}
    raise ValueError("Неизвестный запрос.")


# ---------------------------------------------------------------- окно

def find_browser() -> str | None:
    cands = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
             r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
             os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
             r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
             r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]
    cands += sorted(glob.glob(os.path.expandvars(r"%LOCALAPPDATA%\ms-playwright\chromium-*\chrome-win*\chrome.exe")),
                    reverse=True)
    return next((c for c in cands if os.path.exists(c)), None)


def open_window():
    url = f"http://127.0.0.1:{PORT}/"
    exe = find_browser()
    if exe:
        prof = db.DATA / "window"
        subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={prof}", "--window-size=1380,900",
                          "--no-first-run", "--no-default-browser-check", "--disable-extensions"])
    else:
        webbrowser.open(url)


def already_running() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


LAST_PING = time.time()


def watchdog(httpd):
    """Окно закрыли больше 2 минут назад — программа завершается (вместе с рассылкой)."""
    while True:
        time.sleep(20)
        if time.time() - LAST_PING > 120:
            db.log("Окно закрыто — программа завершена.")
            httpd.shutdown()
            return


VK = None


def main():
    global MGR, OUT, VK
    if already_running():
        open_window()
        return
    lg = logging.getLogger("leadgen")
    lg.setLevel(logging.INFO)
    lg.addHandler(DbLog())
    db.conn()
    if not db.one("select value from settings where key='imported'"):
        a, d = import_folder()
        db.ex("insert or replace into settings(key, value) values('imported', '1')")
        if a:
            db.log(f"Перенёс в базу лиды из Excel: {a}.")
    MGR = tg.Manager()
    VK = vk_outreach.VkSender(MGR)
    OUT = outreach.Outreach(MGR, VK)
    server_mode = "--server" in sys.argv  # VPS: без окна, без автозакрытия, управление через бота
    token = os.environ.get("LEADGEN_BOT_TOKEN", "").strip()
    if token:
        import tgbot
        owners = [int(x) for x in os.environ.get("LEADGEN_BOT_OWNERS", "").replace(" ", "").split(",") if x]
        tgbot.Bot(token, owners, MGR, OUT, PARSER)
    if server_mode:
        MGR.remote = True
    threading.Thread(target=MGR.resume_all, daemon=True).start()
    threading.Thread(target=VK.resume, daemon=True).start()
    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Api)
    httpd.daemon_threads = True
    db.log("Программа запущена" + (" на сервере." if server_mode else "."))
    if "--no-window" not in sys.argv and not server_mode:
        open_window()
    if "--keep" not in sys.argv and not server_mode:
        threading.Thread(target=watchdog, args=(httpd,), daemon=True).start()
    httpd.serve_forever()


if __name__ == "__main__":
    main()
