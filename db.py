"""База лидов, переписки и настроек (SQLite вне репозитория)."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

# На сервере папку данных задаёт переменная LEADGEN_DATA
DATA = Path(os.environ.get("LEADGEN_DATA") or r"C:\NEXORA\data\leadgen")
DB_PATH = DATA / "leadgen.db"

STATUSES = {
    "new": "Новый",
    "queued": "В очереди",
    "sent": "Написали",
    "replied": "Ответил",
    "handoff": "Нужны вы",
    "talking": "Переписка",
    "won": "Заказ",
    "lost": "Отказ",
    "no_tg": "Нет Telegram",
    "skip": "Пропущен",
    "callback": "Перезвонить",
    "interested": "Интересно (звонок)",
}

DEFAULTS = {
    # Telegram
    "tg_api_id": "", "tg_api_hash": "", "tg_phone": "",
    # AI
    "ai_base_url": "https://api.deepseek.com", "ai_key": "", "ai_model": "deepseek-chat",
    # О себе
    "me_name": "Родион", "me_company": "NEXORA",
    "me_offer": "Делаю сайты для малого бизнеса: лендинги и сайты-визитки с онлайн-записью.",
    "me_prices": "",
    "me_portfolio": "",
    "me_rules": "Не обещать сроки и цены, которых нет в прайсе. Не отправлять ссылки, кроме портфолио.",
    # Рассылка
    "daily_limit": 20, "hour_from": 10, "hour_to": 19, "pause_min": 15, "pause_max": 35,
    "autopilot": False, "autopilot_max": 6, "notify_me": True, "outreach_on": False,
    "followup_on": False, "followup_days": 3, "cooldown_hours": 24, "check_queue": "[]",
    "vk_outreach_on": False, "vk_daily_limit": 10,
    # Бот: чаты, владельцы по приглашению, код приглашения
    "bot_chats": "[]", "bot_owners": "[]", "bot_claim": "", "staff_invite": "",
    # Сбор
    "parse_cities": "Ростов-на-Дону", "parse_queries": "Салон красоты", "parse_limit": 0,
    "parse_grid": False, "parse_no_site": False, "parse_headless": True,
    "parse_source": "yandex", "vk_token": "",
}
SECRET_KEYS = {"tg_api_hash", "ai_key", "vk_token"}

LEAD_FIELDS = [
    "org_id", "city", "query", "title", "categories", "phone", "phone_type", "other_phones",
    "telegram", "whatsapp", "vk", "site", "site_type", "address", "rating", "rating_count", "url",
]

SCHEMA = """
create table if not exists leads(
  id integer primary key,
  org_id text unique, city text, query text, title text, categories text,
  phone text, phone_type text, other_phones text, telegram text, whatsapp text, vk text,
  site text, site_type text, address text, rating real, rating_count integer, url text,
  status text not null default 'new', note text default '', draft text default '',
  tg_user_id integer, tg_name text, ai_replies integer default 0,
  created_at real, updated_at real, sent_at real, last_msg_at real
);
create index if not exists leads_status on leads(status);
create index if not exists leads_phone on leads(phone);
create index if not exists leads_tg on leads(tg_user_id);
create table if not exists messages(
  id integer primary key, lead_id integer not null, direction text not null,
  text text not null, at real not null, author text, tg_msg_id integer,
  unique(lead_id, tg_msg_id)
);
create index if not exists messages_lead on messages(lead_id, at);
create table if not exists settings(key text primary key, value text);
create table if not exists events(id integer primary key, at real, level text, text text);
create table if not exists accounts(
  id integer primary key, title text, phone text, daily_limit integer default 15,
  enabled integer default 1, created_at real
);
create table if not exists calls(id integer primary key, lead_id integer, at real, result text, note text);
create table if not exists staff(user_id integer primary key, name text, added_at real);
create index if not exists calls_at on calls(at);
create table if not exists runs(
  id integer primary key, started_at real, finished_at real, cities text, queries text,
  found integer default 0, added integer default 0, dup integer default 0, result text
);
"""

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DATA.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("pragma journal_mode=wal")
        c.execute("pragma busy_timeout=5000")
        c.executescript(SCHEMA)
        cols = {r[1] for r in c.execute("pragma table_info(leads)")}
        for col, typ in [("account_id", "integer"), ("next_step", "text default ''"), ("tg_checked", "integer"),
                         ("tg_access_hash", "text"), ("calls", "integer default 0"), ("call_at", "real"),
                         ("call_reminded", "integer default 0"), ("calls_skip", "integer default 0"),
                         ("assigned_to", "integer"), ("assigned_at", "real"),
                         ("call_script", "text"), ("followup_at", "real"), ("vk_sent_at", "real")]:
            if col not in cols:
                c.execute(f"alter table leads add column {col} {typ}")
        acols = {r[1] for r in c.execute("pragma table_info(accounts)")}
        for col, typ in [("role", "text default 'both'"), ("warmup", "integer default 1"),
                         ("paused_until", "real default 0"), ("phones_until", "real default 0"),
                         ("blocked", "integer default 0")]:
            if col not in acols:
                c.execute(f"alter table accounts add column {col} {typ}")
        ccols = {r[1] for r in c.execute("pragma table_info(calls)")}
        if "user_id" not in ccols:
            c.execute("alter table calls add column user_id integer")
        mcols = {r[1] for r in c.execute("pragma table_info(messages)")}
        if "account_id" not in mcols:
            c.execute("alter table messages add column account_id integer")
        _conn = c
    return _conn


def q(sql: str, args=()) -> list[dict]:
    with _lock:
        return [dict(r) for r in conn().execute(sql, args).fetchall()]


def one(sql: str, args=()) -> dict | None:
    rows = q(sql, args)
    return rows[0] if rows else None


def ex(sql: str, args=()) -> int:
    with _lock:
        cur = conn().execute(sql, args)
        return cur.lastrowid or cur.rowcount


# ---------------------------------------------------------------- настройки

def settings() -> dict:
    s = dict(DEFAULTS)
    for r in q("select key, value from settings"):
        try:
            s[r["key"]] = json.loads(r["value"])
        except Exception:
            s[r["key"]] = r["value"]
    return s


def public_settings() -> dict:
    s = settings()
    for k in SECRET_KEYS:
        s[k] = "••••••" if s.get(k) else ""
    return s


def save_settings(data: dict) -> None:
    for k, v in data.items():
        if k not in DEFAULTS:
            continue
        if k in SECRET_KEYS and v == "••••••":
            continue  # не перезаписываем скрытое значение
        d = DEFAULTS[k]
        if isinstance(d, bool):
            v = bool(v)
        elif isinstance(d, int):
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
        else:
            v = str(v or "").strip()
        ex("insert into settings(key, value) values(?, ?) on conflict(key) do update set value=excluded.value",
           (k, json.dumps(v, ensure_ascii=False)))


# ---------------------------------------------------------------- лиды

def add_lead(lead) -> str:
    """lead — leadgen.Lead. Возвращает 'added' или 'dup'."""
    if one("select id from leads where org_id=?", (lead.org_id,)):
        return "dup"
    if lead.phone and one("select id from leads where phone=?", (lead.phone,)):
        return "dup"
    now = time.time()
    vals = [getattr(lead, f if f != "rating_count" else "rating_count") for f in LEAD_FIELDS]
    ex(f"insert into leads({','.join(LEAD_FIELDS)}, created_at, updated_at) "
       f"values({','.join('?' * len(LEAD_FIELDS))}, ?, ?)", (*vals, now, now))
    return "added"


def add_lead_dict(d: dict) -> str:
    if not d.get("org_id") or not d.get("title"):
        return "skip"
    if one("select id from leads where org_id=?", (d["org_id"],)):
        return "dup"
    if d.get("phone") and one("select id from leads where phone=?", (d["phone"],)):
        return "dup"
    now = time.time()
    ex(f"insert into leads({','.join(LEAD_FIELDS)}, created_at, updated_at) "
       f"values({','.join('?' * len(LEAD_FIELDS))}, ?, ?)",
       (*[d.get(f) for f in LEAD_FIELDS], now, now))
    return "added"


def lead(lead_id: int) -> dict | None:
    return one("select * from leads where id=?", (lead_id,))


def update_lead(lead_id: int, **fields) -> None:
    allowed = {"status", "note", "draft", "telegram", "tg_user_id", "tg_name", "sent_at", "last_msg_at", "ai_replies",
               "account_id", "next_step", "tg_checked", "tg_access_hash", "followup_at", "vk_sent_at",
               "calls", "call_at", "call_reminded", "calls_skip", "assigned_to", "assigned_at", "call_script"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return
    fields["updated_at"] = time.time()
    sets = ", ".join(f"{k}=?" for k in fields)
    ex(f"update leads set {sets} where id=?", (*fields.values(), lead_id))


HOT_SCORE_SQL = """(
    case site_type when 'нет' then 40 when 'визитка' then 25 else 0 end
    + case when coalesce(org_id, '') like 'vk_%' then 35
           when coalesce(rating_count, 0) between 1 and 30 then 35
           when coalesce(rating_count, 0) between 31 and 80 then 15
           when coalesce(rating_count, 0) = 0 then 10
           else 0 end
    + case when coalesce(rating, 0) >= 4.5 then 10 else 0 end
    + case when coalesce(telegram, '') like '%t.me/%' or coalesce(tg_user_id, 0)<>0 then 15
           when phone_type='Мобильный' then 5 else 0 end
)"""


def list_leads(status: str = "", search: str = "", site: str = "", contact: str = "",
               city: str = "", query: str = "", hot: str = "", limit: int = 500, offset: int = 0) -> dict:
    where, args = [], []
    if status:
        where.append("status=?"); args.append(status)
    if search:
        where.append("(title like ? or address like ? or categories like ? or phone like ? or telegram like ?)")
        args += [f"%{search}%"] * 5
    if site == "none":
        where.append("site_type in ('нет','визитка')")
    elif site == "own":
        where.append("site_type='свой'")
    if contact == "tg":
        where.append("(telegram<>'' or phone_type='Мобильный')")
    elif contact == "checked":
        where.append("tg_user_id is not null")
    elif contact == "unchecked":
        where.append("tg_checked is null and (telegram<>'' or phone_type='Мобильный')")
    if hot == "1":
        where.append(f"{HOT_SCORE_SQL}>=70")
    if city:
        where.append("city=?"); args.append(city)
    if query:
        where.append("query=?"); args.append(query)
    w = ("where " + " and ".join(where)) if where else ""
    total = one(f"select count(*) n from leads {w}", args)["n"]
    rows = q(f"select *, {HOT_SCORE_SQL} as hot_score from leads {w} "
             f"order by coalesce(last_msg_at, 0) desc, hot_score desc, rating_count asc nulls last, id "
             f"limit ? offset ?", (*args, limit, offset))
    return {"total": total, "items": rows}


def facets() -> dict:
    return {
        "cities": [r["city"] for r in q("select distinct city from leads order by city")],
        "queries": [r["query"] for r in q("select distinct query from leads order by query")],
        "counts": {r["status"]: r["n"] for r in q("select status, count(*) n from leads group by status")},
        "total": one("select count(*) n from leads")["n"],
    }


# ---------------------------------------------------------------- переписка

def add_message(lead_id: int, direction: str, text: str, author: str, tg_msg_id: int | None = None,
                at: float | None = None, account_id: int | None = None) -> bool:
    at = at or time.time()
    with _lock:
        cur = conn().execute(
            "insert or ignore into messages(lead_id, direction, text, at, author, tg_msg_id, account_id) "
            "values(?,?,?,?,?,?,?)", (lead_id, direction, text, at, author, tg_msg_id, account_id))
        if cur.rowcount:
            conn().execute("update leads set last_msg_at=?, updated_at=? where id=?", (at, time.time(), lead_id))
        return bool(cur.rowcount)


def messages(lead_id: int) -> list[dict]:
    return q("select * from messages where lead_id=? order by at, id", (lead_id,))


def dialogs() -> list[dict]:
    return q("""select l.*, (select text from messages m where m.lead_id=l.id order by at desc, id desc limit 1) last_text,
                       (select direction from messages m where m.lead_id=l.id order by at desc, id desc limit 1) last_dir
                from leads l where exists(select 1 from messages m where m.lead_id=l.id)
                order by case status when 'handoff' then 0 when 'replied' then 1 else 2 end, last_msg_at desc""")


def day_start() -> float:
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def sent_today(account_id: int | None = None) -> int:
    day = day_start()
    if account_id is None:
        return one("select count(*) n from leads where sent_at>=? or followup_at>=?", (day, day))["n"]
    return one("select count(*) n from leads where (sent_at>=? or followup_at>=?) and account_id=?",
               (day, day, account_id))["n"]


def vk_sent_today() -> int:
    return one("select count(*) n from leads where vk_sent_at>=?", (day_start(),))["n"]


def followup_candidates(days: int, limit: int = 20) -> list[dict]:
    """Лиды, которым написали >= days дней назад, они не ответили, и дожим ещё не отправлялся."""
    cutoff = time.time() - max(1, int(days or 3)) * 86400
    return q("""select * from leads l
                where l.status='sent' and l.sent_at is not null and l.sent_at<=?
                  and coalesce(l.followup_at, 0)=0
                  and not exists(select 1 from messages m where m.lead_id=l.id and m.direction='in')
                order by l.sent_at, l.id limit ?""", (cutoff, limit))


def followups_due_count(days: int) -> int:
    cutoff = time.time() - max(1, int(days or 3)) * 86400
    return one("""select count(*) n from leads l
                  where l.status='sent' and l.sent_at is not null and l.sent_at<=?
                    and coalesce(l.followup_at, 0)=0
                    and not exists(select 1 from messages m where m.lead_id=l.id and m.direction='in')""",
               (cutoff,))["n"]


def last_tg_msg(lead_id: int) -> int:
    return (one("select max(tg_msg_id) m from messages where lead_id=?", (lead_id,)) or {}).get("m") or 0


def lead_by_tg(user_id: int) -> dict | None:
    return one("select * from leads where tg_user_id=? order by coalesce(sent_at, 0) desc limit 1", (user_id,))


def contacted_tg(user_id: int, except_id: int) -> dict | None:
    """Антидубль: этому человеку уже писали из другой карточки?"""
    return one("select id, title from leads where tg_user_id=? and id<>? and sent_at is not null", (user_id, except_id))


# ---------------------------------------------------------------- аккаунты

WARMUP_STEPS = {1: 3, 2: 5, 3: 8, 4: 12}


def effective_limit(row: dict) -> int:
    """Лимит аккаунта на сегодня с учётом плавного прогрева (3 → 5 → 8 → 12 → полный лимит)."""
    lim = max(1, int(row.get("daily_limit") or 15))
    if not row.get("warmup"):
        return lim
    created = float(row.get("created_at") or time.time())
    day_num = max(1, int((time.time() - created) // 86400) + 1)
    step = WARMUP_STEPS.get(day_num)
    return min(lim, step) if step is not None else lim


def accounts() -> list[dict]:
    rows = q("select * from accounts order by id")
    for r in rows:
        r["role"] = r.get("role") or "both"
        r["warmup"] = 1 if r.get("warmup") is None else int(r["warmup"])
        r["sent_today"] = sent_today(r["id"])
        r["effective_limit"] = effective_limit(r)
    return rows


def account(acc_id: int) -> dict | None:
    return one("select * from accounts where id=?", (acc_id,))


def add_account(phone: str) -> int:
    return ex("insert into accounts(title, phone, created_at) values(?,?,?)", (phone, phone, time.time()))


def update_account(acc_id: int, **f) -> None:
    allowed = {"title", "phone", "daily_limit", "enabled", "role", "warmup", "paused_until", "phones_until", "blocked"}
    f = {k: v for k, v in f.items() if k in allowed}
    if "role" in f and f["role"] not in ("both", "send", "check"):
        f.pop("role")
    if f:
        ex(f"update accounts set {', '.join(k + '=?' for k in f)} where id=?", (*f.values(), acc_id))


def delete_account(acc_id: int) -> None:
    ex("delete from accounts where id=?", (acc_id,))


# ---------------------------------------------------------------- сборы

def run_start(cities: str, queries: str) -> int:
    return ex("insert into runs(started_at, cities, queries) values(?,?,?)", (time.time(), cities, queries))


def run_finish(run_id: int, found: int, added: int, dup: int, result: str) -> None:
    ex("update runs set finished_at=?, found=?, added=?, dup=?, result=? where id=?",
       (time.time(), found, added, dup, result, run_id))


def runs() -> list[dict]:
    return q("select * from runs order by id desc limit 50")


# ---------------------------------------------------------------- журнал

def log(text: str, level: str = "info") -> None:
    ex("insert into events(at, level, text) values(?,?,?)", (time.time(), level, text))
    ex("delete from events where id < (select max(id) - 2000 from events)")


def events(after: int = 0) -> list[dict]:
    if after:
        return q("select * from events where id>? order by id limit 300", (after,))
    return list(reversed(q("select * from events order by id desc limit 150")))
