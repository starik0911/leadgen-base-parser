"""Сбор частных мастеров из ВКонтакте (через официальный VK API, без браузера и капчи).

Ищет живые свежие посты через newsfeed.search (работает с обычным сервисным ключом VK),
вытаскивает личные страницы мастеров и небольшие сообщества до 5000 подписчиков,
достаёт прямые ссылки t.me/... и мобильные телефоны из постов, описаний и контактов.
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import leadgen

log = logging.getLogger("leadgen")

VK_API = "https://api.vk.com/method/"
VK_VER = "5.199"

STOP_WORDS = re.compile(
    r"сеть\s+салон|франшиз|академи[яюи]|школ[аыу]|обучени[еяю]|курсы\s|промпт|"
    r"магазин|оптом|материал[ыо]\s+для|оборудовани[ея]|ваканси|барахолк|подслушан|доска\s+объявлен|требуется\s+мастер",
    re.I,
)
TG_URL_RE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})", re.I)
TG_AT_RE = re.compile(r"(?:tg|тг|телеграм\w*|telegram)\s*[:\-—]?\s*@([A-Za-z][A-Za-z0-9_]{3,31})", re.I)
WA_RE = re.compile(r"(?:https?://)?(?:wa\.me/\d+|api\.whatsapp\.com/send\?[^\s]+)", re.I)
PHONE_RE = re.compile(r"(?:\+?7|8)[\s\-\(\)]*(9\d{2})[\s\-\(\)]*(\d{3})[\s\-]*(\d{2})[\s\-]*(\d{2})")
SKIP_TG = {"joinchat", "addstickers", "share", "proxy", "iv", "s", "c", "boost"}
VIZITKA_HOSTS = (
    r"taplink\.", r"mssg\.", r"dikidi\.", r"yclients\.", r"n\d+\.yclients\.", r"b\d+\.yclients\.",
    r"vk\.com", r"vk\.me", r"instagram\.com", r"t\.me", r"wa\.me", r"2gis\.", r"yandex\.", r"avito\.", r"profi\.",
)


def _vk(method: str, params: dict, token: str):
    q = dict(params)
    q["access_token"] = token
    q["v"] = VK_VER
    url = VK_API + method + "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"User-Agent": "NEXORA-LeadGen/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            data = json.loads(r.read())
    except urllib.error.URLError as e:
        raise RuntimeError(f"Нет связи с VK API: {e.reason}")
    if "error" in data:
        err = data["error"]
        code = err.get("error_code")
        msg = err.get("error_msg", str(err))
        if code in (5, 1116, 1117):
            raise RuntimeError(f"VK API не принял ключ (код {code}): проверьте сервисный ключ в настройках.")
        if code == 6:
            time.sleep(1.2)
            return _vk(method, params, token)
        raise RuntimeError(f"VK API ошибка {code}: {msg}")
    return data.get("response")


_tg_cache: dict[str, bool] = {}


def _is_personal_tg(username: str) -> bool:
    """Проверяет по публичной странице t.me/<username>, ведёт ли ссылка в ЛС (а не на ТГК/чат/бота)."""
    key = username.lower()
    if key.endswith("bot"):
        return False
    if key in _tg_cache:
        return _tg_cache[key]
    try:
        req = urllib.request.Request(f"https://t.me/{username}", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            html = r.read(32768).decode("utf-8", "replace")
        # У каналов и чатов есть subscribers / members или кнопка Preview channel
        low = html.lower()
        is_channel = ("subscribers" in low or "members" in low or "preview channel" in low
                      or "tgme_page_context_link" in low)
        is_user = "send message" in low and not is_channel
        _tg_cache[key] = is_user
        return is_user
    except Exception:
        return True  # если сеть недоступна — не отбрасываем


def _extract_contacts(texts: list[str]) -> tuple[str, list[str], str]:
    """Возвращает (telegram_url, [phones], whatsapp_url) из набора текстов."""
    blob = "\n".join(t for t in texts if t)

    tg_url = ""
    for m in TG_URL_RE.finditer(blob):
        name = m.group(1)
        if name.lower() not in SKIP_TG and _is_personal_tg(name):
            tg_url = f"https://t.me/{name}"
            break
    if not tg_url:
        m = TG_AT_RE.search(blob)
        if m and m.group(1).lower() not in SKIP_TG and _is_personal_tg(m.group(1)):
            tg_url = f"https://t.me/{m.group(1)}"

    phones: list[str] = []
    for m in PHONE_RE.finditer(blob):
        ph = "+7" + "".join(m.groups())
        if ph not in phones:
            phones.append(ph)

    wa_m = WA_RE.search(blob)
    wa = wa_m.group(0) if wa_m else ""
    if wa and not wa.startswith("http"):
        wa = "https://" + wa

    return tg_url, phones, wa


def _site_info(raw_site: str) -> tuple[str, str]:
    site = (raw_site or "").strip()
    if not site:
        return "", "нет"
    low = site.lower()
    if any(re.search(h, low) for h in VIZITKA_HOSTS):
        if any(x in low for x in ("t.me/", "wa.me/", "vk.com", "vk.me")):
            return "", "нет"
        return site, "визитка"
    return site, "свой"


def _city_match(city: str, obj_city: str, texts: list[str]) -> bool:
    """Если город указан, проверяем совпадение по полю city или упоминание основы города в тексте."""
    want = (city or "").strip().lower()
    if not want:
        return True
    stem = want.split("-")[0].split()[0][:5]  # «ростов-на-дону» -> «росто»
    oc = (obj_city or "").strip().lower()
    if oc:
        return stem in oc
    return any(stem in (t or "").lower() for t in texts)


def run(cities: list[str], queries: list[str], limit: int, no_site: bool, token: str, sink) -> None:
    token = (token or "").strip()
    if not token:
        raise ValueError("Укажите сервисный ключ ВКонтакте в разделе «Настройки» → «ВКонтакте».")
    leadgen.STOP.clear()
    max_posts = limit if limit > 0 else 200

    for ci, city in enumerate(cities, 1):
        if leadgen.STOP.is_set():
            return
        for qi, query in enumerate(queries, 1):
            if leadgen.STOP.is_set():
                return
            log.info("=== ВК [%d/%d] %s — [%d/%d] %s ===", ci, len(cities), city, qi, len(queries), query)

            # Собираем посты мастеров по запросу "<рубрика> <город>"
            owner_texts: dict[int, list[str]] = {}
            profiles: dict[int, dict] = {}
            start_from = ""
            fetched = 0
            while fetched < max_posts and not leadgen.STOP.is_set():
                params = {"q": f"{query} {city}", "count": min(200, max_posts - fetched), "extended": 1}
                if start_from:
                    params["start_from"] = start_from
                resp = _vk("newsfeed.search", params, token) or {}
                items = resp.get("items") or []
                for p in resp.get("profiles") or []:
                    profiles[int(p["id"])] = p
                for it in items:
                    oid = int(it.get("owner_id") or 0)
                    txt = (it.get("text") or "").strip()
                    if not oid or not txt or STOP_WORDS.search(txt[:400]):
                        continue
                    owner_texts.setdefault(oid, []).append(txt)
                fetched += len(items)
                start_from = resp.get("next_from") or ""
                if not items or not start_from:
                    break
                time.sleep(0.35)

            group_ids = [-oid for oid in owner_texts if oid < 0]
            user_ids = [oid for oid in owner_texts if oid > 0]
            log.info("ВК «%s»: найдено %d сообществ и %d личных страниц, проверяю контакты…",
                     query, len(group_ids), len(user_ids))

            # 1) Личные страницы мастеров (owner_id > 0)
            for i in range(0, len(user_ids), 100):
                if leadgen.STOP.is_set():
                    return
                chunk = user_ids[i:i + 100]
                users = _vk("users.get", {
                    "user_ids": ",".join(str(x) for x in chunk),
                    "fields": "screen_name,status,site,city,followers_count,about",
                }, token) or []
                for u in users:
                    if u.get("deactivated") or u.get("is_closed"):
                        continue
                    uid = int(u["id"])
                    name = f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()
                    if not name:
                        continue
                    texts = owner_texts.get(uid, []) + [u.get("status") or "", u.get("about") or "", u.get("site") or ""]
                    if not _city_match(city, (u.get("city") or {}).get("title") or "", [name] + texts):
                        continue
                    tg_url, phones, wa_url = _extract_contacts(texts)
                    if not tg_url and not phones:
                        continue
                    site, site_type = _site_info(u.get("site") or "")
                    if no_site and site_type == "свой":
                        continue
                    screen = u.get("screen_name") or f"id{uid}"
                    vk_url = f"https://vk.com/{screen}"
                    sink(leadgen.Lead(
                        org_id=f"vk_u_{uid}",
                        city=(u.get("city") or {}).get("title") or city,
                        query=query,
                        title=f"{name} ({query})",
                        categories="Частный мастер (ВК)",
                        phone=phones[0] if phones else "",
                        phone_type="Мобильный" if phones else "",
                        other_phones=", ".join(phones[1:3]) if len(phones) > 1 else "",
                        telegram=tg_url,
                        whatsapp=wa_url,
                        vk=vk_url,
                        site=site,
                        site_type=site_type,
                        address="",
                        rating=None,
                        rating_count=int(u.get("followers_count") or 0) or None,
                        url=vk_url,
                    ))
                time.sleep(0.35)

            # 2) Небольшие сообщества частных мастеров (owner_id < 0)
            for i in range(0, len(group_ids), 100):
                if leadgen.STOP.is_set():
                    return
                chunk = group_ids[i:i + 100]
                groups = _vk("groups.getById", {
                    "group_ids": ",".join(str(x) for x in chunk),
                    "fields": "description,site,contacts,members_count,status,city",
                }, token)
                if isinstance(groups, dict):
                    groups = groups.get("groups") or []
                for g in groups or []:
                    if g.get("is_closed") or g.get("deactivated"):
                        continue
                    members = int(g.get("members_count") or 0)
                    if members > 5000:
                        continue  # отсекаем крупные сети и паблики
                    title = (g.get("name") or "").strip()
                    desc = (g.get("description") or "").strip()
                    if not title or STOP_WORDS.search(title) or STOP_WORDS.search(desc[:400]):
                        continue
                    gid = int(g["id"])
                    texts = owner_texts.get(-gid, []) + [desc, g.get("status") or "", g.get("site") or ""]
                    if not _city_match(city, (g.get("city") or {}).get("title") or "", [title] + texts):
                        continue
                    for c in g.get("contacts") or []:
                        texts += [c.get("desc") or "", c.get("phone") or ""]
                    tg_url, phones, wa_url = _extract_contacts(texts)
                    if not tg_url and not phones:
                        continue
                    site, site_type = _site_info(g.get("site") or "")
                    if no_site and site_type == "свой":
                        continue
                    screen = g.get("screen_name") or f"club{gid}"
                    vk_url = f"https://vk.com/{screen}"
                    sink(leadgen.Lead(
                        org_id=f"vk_{gid}",
                        city=(g.get("city") or {}).get("title") or city,
                        query=query,
                        title=title,
                        categories="Частный мастер (ВК)",
                        phone=phones[0] if phones else "",
                        phone_type="Мобильный" if phones else "",
                        other_phones=", ".join(phones[1:3]) if len(phones) > 1 else "",
                        telegram=tg_url,
                        whatsapp=wa_url,
                        vk=vk_url,
                        site=site,
                        site_type=site_type,
                        address="",
                        rating=None,
                        rating_count=members if members else None,
                        url=vk_url,
                    ))
                time.sleep(0.35)
