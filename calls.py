"""Обзвон: список «кому звонить», сценарий разговора, итоги звонков и перезвоны."""
from __future__ import annotations

import threading
import time

import ai
import db

NO_ANSWER_MAX = 3
LOCK = 30 * 60  # карточку, выданную сотруднику, другим не показываем 30 минут  # после стольких «не дозвонился» лид уходит в «Пропущен»

RESULTS = {
    "interested": "Интересно",
    "noanswer": "Не дозвонился",
    "refuse": "Не надо",
    "wrong": "Не тот номер / закрыто",
    "skip": "Пропустил",
}
LATER = {"2h": "через 2 часа", "tomorrow": "завтра", "3d": "через 3 дня", "week": "через неделю"}

# кому можно звонить: есть телефон, ещё не закрыт и не в переписке
CALLABLE = ("phone<>'' and status in ('new','queued','no_tg','skip_call','callback') "
            "and coalesce(calls_skip, 0)=0")


def _at(hour: int, days: int) -> float:
    t = time.localtime(time.time() + days * 86400)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, 0, 0, 0, 0, -1))


def when(code: str) -> float:
    s = db.settings()
    start = max(9, int(s.get("hour_from") or 10)) + 1  # не с самого утра
    if code == "2h":
        return time.time() + 2 * 3600
    days = {"tomorrow": 1, "3d": 3, "week": 7}.get(code, 1)
    return _at(start, days)


def _mine(user: int) -> tuple[str, tuple]:
    """Лиды, которые можно дать этому сотруднику: ничьи, его, или «взятые» больше 30 минут назад (кроме перезвонов)."""
    return ("(coalesce(assigned_to, 0) in (0, ?) or (status<>'callback' and coalesce(assigned_at, 0)<?))",
            (user, time.time() - LOCK))


def next_lead(user: int = 0, take_it: bool = True) -> dict | None:
    """Сначала — кому пора перезвонить, потом новые: без своего сайта и с большим числом отзывов.
    Выданная карточка закрепляется за сотрудником, чтобы двое не звонили одной компании."""
    now = time.time()
    w, a = _mine(user)
    with db._lock:
        lead = db.one(f"select * from leads where status='callback' and call_at<=? and {CALLABLE} and {w} "
                      "order by call_at limit 1", (now, *a))
        if not lead:
            lead = db.one(f"select * from leads where status<>'callback' and coalesce(call_at, 0)<=? and {CALLABLE} "
                          f"and {w} order by case when site_type in ('нет','визитка') then 0 else 1 end, "
                          "coalesce(calls, 0), rating_count desc nulls last, id limit 1", (now, *a))
        if lead and take_it:
            take(lead["id"], user)
    return lead


def take(lead_id: int, user: int) -> None:
    db.update_lead(lead_id, assigned_to=user, assigned_at=time.time())


def counts(user: int | None = None) -> dict:
    """Итоги дня. user=None — по всей команде, иначе — по одному сотруднику."""
    day = db.day_start()
    uw, ua = ("", ()) if user is None else (" and coalesce(user_id, 0)=?", (user,))
    lw, la = ("", ()) if user is None else (" and coalesce(assigned_to, 0)=?", (user,))
    return {
        "today": db.one(f"select count(*) n from calls where at>=?{uw}", (day, *ua))["n"],
        "interested_today": db.one(f"select count(*) n from calls where at>=? and result='interested'{uw}",
                                   (day, *ua))["n"],
        "due": db.one(f"select count(*) n from leads where status='callback' and call_at<=? and {CALLABLE}{lw}",
                      (time.time(), *la))["n"],
        "left": db.one(f"select count(*) n from leads where {CALLABLE}")["n"],
        "later": db.q(f"select id, title, call_at from leads where status='callback'{lw} order by call_at limit 15", la),
    }


def team_today() -> list[dict]:
    """Кто сколько позвонил сегодня."""
    return db.q("select coalesce(user_id, 0) user_id, count(*) calls, sum(result='interested') interested, "
                "sum(result='callback') callbacks from calls where at>=? group by coalesce(user_id, 0) "
                "order by calls desc", (db.day_start(),))


def script(lead: dict) -> str:
    """Сценарий под эту компанию от нейросети (готовится заранее), иначе — общий шаблон."""
    if (lead.get("call_script") or "").strip():
        return lead["call_script"].strip()
    return template_script(lead)


_making: set[int] = set()
_mk_lock = threading.Lock()


def make_script(lead: dict) -> str:
    """Попросить нейросеть написать сценарий и сохранить его в карточке. Повторно для той же компании не просит."""
    lead_id = lead["id"]
    with _mk_lock:
        if lead_id in _making:
            return ""
        _making.add(lead_id)
    try:
        fresh = db.lead(lead_id) or lead
        if (fresh.get("call_script") or "").strip():
            return fresh["call_script"]
        text = ai.call_script(fresh, db.settings())
        if text:
            db.update_lead(lead_id, call_script=text)
        return text
    except Exception as e:
        db.log(f"Сценарий для «{lead.get('title')}» не готов: {e}", "warn")
        return ""
    finally:
        with _mk_lock:
            _making.discard(lead_id)


def prepare_next(user: int = 0, n: int = 2) -> None:
    """В фоне готовим сценарии для следующих компаний, чтобы карточка открывалась сразу."""
    def go():
        w, a = _mine(user)
        rows = db.q(f"select * from leads where status<>'callback' and coalesce(call_at, 0)<=? and {CALLABLE} and {w} "
                    "and coalesce(call_script, '')='' order by case when site_type in ('нет','визитка') then 0 else 1 end, "
                    "coalesce(calls, 0), rating_count desc nulls last, id limit ?", (time.time(), *a, n))
        for r in rows:
            make_script(r)
    threading.Thread(target=go, daemon=True).start()


def template_script(lead: dict) -> str:
    s = db.settings()
    name = s.get("me_name") or "…"
    company = s.get("me_company") or ""
    t = lead.get("site_type")
    if t == "нет":
        why = "увидел, что у вас нет своего сайта — клиенты видят только карточку на картах"
    elif t == "визитка":
        why = f"увидел, что {ai.site_problem(lead)}, а полноценного сайта с записью нет"
    else:
        why = "вижу, что сайт у вас есть — делаю обновлённые варианты с удобной онлайн-записью"
    me = f"{name}" + (f", компания {company}" if company else "")
    return (f"— Здравствуйте! Это «{lead.get('title')}»? Меня зовут {me}, делаю сайты для малого бизнеса.\n"
            f"— Нашёл вас на Яндекс Картах и {why}.\n"
            "— Могу бесплатно сделать набросок, как мог бы выглядеть ваш сайт, и прислать — без обязательств. "
            "Удобно в WhatsApp или Telegram?\n\n"
            "Если «дорого» — «Набросок бесплатный, посмотрите и решите».\n"
            "Если «некогда» — «Когда удобно перезвонить?» → кнопка «Перезвонить».\n"
            "Если «не надо» — поблагодарить и закончить.")


def card(lead: dict) -> str:
    phones = [lead.get("phone") or ""] + [p.strip() for p in (lead.get("other_phones") or "").replace(";", ",").split(",")]
    phones = [p for p in dict.fromkeys(phones) if p]
    rating = f"★ {lead['rating']} ({lead.get('rating_count') or 0} отзывов)" if lead.get("rating") else ""
    lines = [f"📞 {lead.get('title')}",
             " · ".join(x for x in [lead.get("categories") or lead.get("query"), rating] if x),
             lead.get("address") or "",
             f"Сайт: {ai.site_problem(lead)}",
             "",
             "Телефон: " + "  ".join(phones)]
    if lead.get("status") == "callback":
        lines.insert(1, "🔁 Перезвон — договаривались")
    if int(lead.get("calls") or 0):
        lines.append(f"Звонили уже: {lead['calls']} раз")
    if (lead.get("note") or "").strip():
        lines.append(f"Заметка: {lead['note'].strip()[:400]}")
    return "\n".join(x for x in lines if x is not None)


def record(lead_id: int, result: str, later: str = "", note: str = "", user: int = 0) -> dict:
    """Записать итог звонка. Возвращает обновлённый лид."""
    lead = db.lead(lead_id)
    if not lead:
        raise ValueError("Лид не найден.")
    calls = int(lead.get("calls") or 0) + (0 if result == "skip" else 1)
    upd: dict = {"calls": calls, "assigned_to": user, "assigned_at": time.time()}
    text = RESULTS.get(result, result)
    if result == "interested":
        upd |= {"status": "interested", "call_at": None,
                "next_step": "договорились по звонку — прислать набросок сайта"}
    elif result == "callback":
        at = when(later)
        upd |= {"status": "callback", "call_at": at, "call_reminded": 0,
                "next_step": "перезвонить " + time.strftime("%d.%m в %H:%M", time.localtime(at))}
        text = f"Перезвонить {LATER.get(later, '')}"
    elif result == "noanswer":
        if calls >= NO_ANSWER_MAX:
            upd |= {"status": "skip", "calls_skip": 1, "call_at": None, "next_step": "не дозвонился 3 раза"}
        else:  # попробовать в другое время
            upd |= {"call_at": time.time() + (3 if calls == 1 else 24) * 3600}
    elif result == "refuse":
        upd |= {"status": "lost", "calls_skip": 1, "call_at": None, "next_step": ""}
    elif result == "wrong":
        upd |= {"status": "skip", "calls_skip": 1, "call_at": None, "next_step": "номер не тот / закрыто"}
    elif result == "skip":
        upd |= {"call_at": time.time() + 86400, "assigned_to": None}
    if note:
        upd["note"] = ((lead.get("note") or "") + f"\n{time.strftime('%d.%m')}: {note}").strip()
    db.update_lead(lead_id, **upd)
    if result != "skip":
        db.ex("insert into calls(lead_id, at, result, note, user_id) values(?,?,?,?,?)",
              (lead_id, time.time(), result, note, user))
    who = staff_name(user)
    db.log(f"Звонок «{lead['title']}»: {text}" + (f" — {note}" if note else "") + (f" ({who})" if who else ""))
    return db.lead(lead_id)


def add_note(lead_id: int, note: str) -> None:
    lead = db.lead(lead_id)
    db.update_lead(lead_id, note=((lead.get("note") or "") + f"\n{time.strftime('%d.%m')}: {note}").strip())


class Reminders:
    """Раз в минуту: кому пора перезвонить — напомнить в боте."""

    def __init__(self, notify):
        self.notify = notify
        threading.Thread(target=self._loop, daemon=True, name="calls").start()

    def _loop(self):
        while True:
            try:
                for lead in db.q("select * from leads where status='callback' and call_at<=? "
                                 "and coalesce(call_reminded, 0)=0", (time.time(),)):
                    db.update_lead(lead["id"], call_reminded=1)
                    self.notify(lead)
            except Exception as e:
                db.log(f"Напоминания о звонках: {e}", "warn")
            time.sleep(60)


# ---------------------------------------------------------------- сотрудники

def staff() -> dict[int, str]:
    return {r["user_id"]: r["name"] for r in db.q("select user_id, name from staff order by added_at")}


def staff_name(user: int) -> str:
    r = db.one("select name from staff where user_id=?", (user,)) if user else None
    return r["name"] if r else ""


def add_staff(user: int, name: str) -> None:
    db.ex("insert or replace into staff(user_id, name, added_at) values(?,?,?)", (user, name[:60], time.time()))


def remove_staff(user: int) -> None:
    db.ex("delete from staff where user_id=?", (user,))
    # его перезвоны — снова общие
    db.ex("update leads set assigned_to=null where assigned_to=?", (user,))
