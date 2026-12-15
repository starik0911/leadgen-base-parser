"""Тексты сообщений: шаблон или нейросеть (DeepSeek или любой OpenAI-совместимый сервис)."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlparse

HANDOFF_WORDS = re.compile(r"цен|стоим|сколько|прайс|оплат|договор|созвон|позвон|телефон|встрет|счёт|счет|предоплат",
                           re.I)


def enabled(s: dict) -> bool:
    return bool(s.get("ai_key") and s.get("ai_base_url") and s.get("ai_model"))


def chat(messages: list[dict], s: dict, json_mode: bool = False, temperature: float = 0.7, _retry: bool = False) -> str:
    url = s["ai_base_url"].rstrip("/") + "/chat/completions"
    body = {"model": s["ai_model"], "messages": messages, "temperature": temperature,
            "max_tokens": 3000}  # модели с «размышлением» тратят часть лимита до ответа
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    req = urllib.request.Request(url, json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "Authorization": f"Bearer {s['ai_key']}",
        # Cloudflare у посредников режет «Python-urllib» (ошибка 1010)
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        if e.code in (502, 503, 504) and not _retry:
            import time
            time.sleep(5)
            return chat(messages, s, json_mode, temperature, _retry=True)
        if e.code == 401:
            raise RuntimeError("Нейросеть не приняла ключ (401). Проверьте ключ в настройках.")
        if e.code == 402:
            raise RuntimeError("На счёте нейросети закончились деньги (402).")
        raise RuntimeError(f"Нейросеть ответила ошибкой {e.code}: {detail}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Нет связи с нейросетью: {e.reason}")
    text = (data["choices"][0]["message"]["content"] or "").strip()
    if not text and not _retry:
        return chat(messages, s, json_mode, temperature, _retry=True)
    return text


# ---------------------------------------------------------------- о компании

def site_problem(lead: dict) -> str:
    t, site = lead.get("site_type"), lead.get("site") or ""
    if t == "нет":
        return "своего сайта нет — клиенты видят только карточку на картах"
    if t == "визитка":
        host = urlparse(site if "//" in site else "//" + site).netloc.replace("www.", "") or site
        return f"вместо сайта ссылка на {host}"
    return f"свой сайт есть ({site}); что на нём, мы не знаем — сайт не открывали"


def profile(s: dict) -> str:
    who = ((f"Меня зовут {s['me_name']}" if s.get("me_name") else "Имя не указано — не представляйся по имени")
           + (f", компания {s['me_company']}" if s.get("me_company") else "") + ".")
    lines = [who,
             f"Что я делаю: {s.get('me_offer') or 'делаю сайты для малого бизнеса'}"]
    if s.get("me_prices"):
        lines.append(f"Цены и сроки (только эти, другие не называть): {s['me_prices']}")
    else:
        lines.append("Цены не указаны — цену и сроки не называть, предложить обсудить лично.")
    if s.get("me_portfolio"):
        lines.append(f"Портфолио: {s['me_portfolio']}")
    if s.get("me_rules"):
        lines.append(f"Правила: {s['me_rules']}")
    return "\n".join(lines)


def lead_card(lead: dict) -> str:
    is_vk = str(lead.get("org_id") or "").startswith("vk_")
    src = "ВКонтакте (частный мастер)" if is_vk else "Яндекс Карты"
    rating_line = (f"Подписчиков ВК: {lead.get('rating_count') or 0}" if is_vk
                   else f"Рейтинг: {lead.get('rating') or '—'} ({lead.get('rating_count') or 0} оценок)")
    return (f"Где нашли: {src}\n"
            f"Компания / мастер: {lead.get('title')}\nСфера: {lead.get('categories') or lead.get('query')}\n"
            f"Город: {lead.get('city')}\nАдрес: {lead.get('address') or '—'}\n"
            f"{rating_line}\n"
            f"Сайт: {site_problem(lead)}")


# ---------------------------------------------------------------- первое сообщение

def template(lead: dict, s: dict) -> str:
    name = s.get("me_name") or ""
    title = lead.get("title") or "вашу страницу"
    is_vk = str(lead.get("org_id") or "").startswith("vk_")
    rating = lead.get("rating")
    where = "ВКонтакте" if is_vk else "на Яндекс Картах"
    praise = f" — рейтинг {str(rating).replace('.', ',')}, хорошие отзывы." if (not is_vk and rating and float(rating) >= 4.5) else "."
    t = lead.get("site_type")
    if t == "нет":
        issue = ("Увидел, что своего сайта у вас нет — клиентам из поиска сложно вас найти, и записаться можно только через соцсети."
                 if is_vk else "Увидел, что своего сайта у вас нет: клиенты видят только карточку на картах.")
    elif t == "визитка":
        issue = f"Увидел, что {site_problem(lead)} — такую страницу сложно найти в поиске, и записаться с неё неудобно."
    else:
        issue = "Вижу, что сайт у вас уже есть. Делаю сайты с удобной онлайн-записью — могу показать, как мог бы выглядеть обновлённый вариант."
    text = (f"Здравствуйте! Нашёл «{title}» {where}{praise}\n\n{issue}\n\n"
            f"{('Я ' + name + ', ') if name else 'Я '}делаю сайты для мастеров и малого бизнеса. Могу бесплатно набросать, как мог бы выглядеть "
            f"ваш сайт, — без обязательств. Интересно?")
    if s.get("me_portfolio"):
        text += f"\n\nМои работы: {s['me_portfolio']}"
    return text


FIRST_SYSTEM = """Ты пишешь первое личное сообщение в Telegram частному мастеру или владельцу небольшого бизнеса от имени человека, который делает сайты.
Пиши по-русски, на «вы», живо и коротко: 3–5 предложений, до 450 знаков. Без смайликов, без «уважаемый», без восклицаний подряд.
Обязательно: поздоровайся, назови компанию/страницу, скажи, где её нашёл (строго по строке «Где нашли» — Яндекс Карты или ВКонтакте), одним предложением — что с сайтом (строго по данным ниже),
предложи бесплатно показать, как мог бы выглядеть их сайт, и задай один простой вопрос в конце.
Оформление: 3–4 коротких абзаца, между абзацами пустая строка. 1) приветствие и где нашёл; 2) проблема с сайтом;
3) кто ты и что предлагаешь; 4) вопрос отдельной строкой.
Про сайт пиши только то, что указано в строке «Сайт». Сайт ты не открывал: нельзя писать, что на нём неудобно, непонятно,
кнопка не видна, медленно грузится, плохо на телефоне и т. п. Если свой сайт есть — не критикуй его, просто предложи показать
обновлённый вариант с удобной онлайн-записью.
Нельзя: выдумывать факты о компании, называть цены и сроки, обещать рост продаж в цифрах, давить, писать как реклама.
Верни только текст сообщения."""


def first_message(lead: dict, s: dict) -> str:
    if not enabled(s):
        return template(lead, s)
    text = chat([{"role": "system", "content": FIRST_SYSTEM},
                 {"role": "user", "content": f"О себе:\n{profile(s)}\n\nКому пишем:\n{lead_card(lead)}"}], s)
    text = paragraphs(text.strip().strip('"«»'))
    if not text:
        return template(lead, s)
    return with_portfolio(text, s)


def with_portfolio(text: str, s: dict) -> str:
    """Ссылка на работы — всегда, отдельным абзацем перед последним вопросом."""
    link = (s.get("me_portfolio") or "").strip()
    if not link or link in text:
        return text
    parts = text.split("\n\n")
    line = f"Мои работы: {link}"
    if len(parts) > 1:
        return "\n\n".join(parts[:-1] + [line, parts[-1]])
    return f"{text}\n\n{line}"


SENT = re.compile(r"(?<=[.!?…])\s+(?=[А-ЯЁA-Z«])")


def paragraphs(text: str) -> str:
    """Если нейросеть написала одним куском — разбить на абзацы: приветствие, суть, вопрос отдельно."""
    if "\n\n" in text or len(text) < 160:
        return text
    parts = [x.strip() for x in SENT.split(text) if x.strip()]
    if len(parts) < 3:
        return text
    first = [parts.pop(0)]
    if len(first[0]) < 25 and parts:  # «Здравствуйте!» — вместе со следующим предложением
        first.append(parts.pop(0))
    last = parts.pop() if parts and parts[-1].endswith("?") else None
    middle = [" ".join(parts[i:i + 2]) for i in range(0, len(parts), 2)]
    return "\n\n".join([" ".join(first)] + middle + ([last] if last else []))


# ---------------------------------------------------------------- ответы

REPLY_SYSTEM = """Ты помогаешь человеку, который делает сайты, вести переписку в Telegram с владельцем бизнеса. Пишешь от его имени.
Цель — договориться, что он бесплатно покажет набросок сайта, и узнать, что важно клиенту (услуги, запись, фото, сроки).
Пиши по-русски, на «вы», коротко (1–3 предложения), по делу, как живой человек. Без смайликов.
Передай разговор человеку (action = "handoff"), если клиент:
- спрашивает цену, сроки, договор, оплату, хочет созвониться или встретиться;
- согласился посмотреть набросок или прислал материалы;
- злится, жалуется, просит больше не писать;
- спрашивает то, чего нет в данных о себе.
Если клиент спросил «вы бот?» — честно ответь, что сообщения помогает готовить ассистент, а всё читает и решает сам человек.
Если клиент отказался — вежливо попрощайся (action = "reply") и поставь "stop": true.
Никогда не выдумывай цены, сроки, кейсы, отзывы и факты о клиенте. Сайт клиента ты не открывал — не утверждай, что с ним что-то не так.
Ответь JSON: {"action": "reply" | "handoff", "text": "текст ответа или пусто", "reason": "коротко почему", "stop": false}"""


def reply(lead: dict, history: list[dict], s: dict) -> dict:
    """Возвращает {'action': 'reply'|'handoff', 'text', 'reason', 'stop'}."""
    last_in = next((m["text"] for m in reversed(history) if m["direction"] == "in"), "")
    if not enabled(s):
        return {"action": "handoff", "text": "", "reason": "нейросеть не подключена", "stop": False}
    convo = "\n".join(("Клиент: " if m["direction"] == "in" else "Я: ") + m["text"] for m in history[-20:])
    raw = chat([{"role": "system", "content": REPLY_SYSTEM},
                {"role": "user", "content": f"О себе:\n{profile(s)}\n\nКлиент:\n{lead_card(lead)}\n\n"
                                            f"Переписка:\n{convo}\n\nЧто ответить на последнее сообщение клиента?"}],
               s, json_mode=True, temperature=0.5)
    try:
        d = json.loads(re.search(r"\{.*\}", raw, re.S).group(0))
    except Exception:
        return {"action": "handoff", "text": "", "reason": "нейросеть ответила непонятно", "stop": False}
    d = {"action": "handoff" if d.get("action") == "handoff" else "reply", "text": str(d.get("text") or "").strip(),
         "reason": str(d.get("reason") or ""), "stop": bool(d.get("stop"))}
    # Страховка: о деньгах и встречах всегда решает человек
    if HANDOFF_WORDS.search(last_in) and d["action"] == "reply" and not d["stop"]:
        d["action"], d["reason"] = "handoff", "клиент спрашивает о цене, сроках или связи"
    if d["action"] == "reply" and not d["text"]:
        d["action"] = "handoff"
    return d


def draft_reply(lead: dict, history: list[dict], s: dict) -> str:
    """Черновик ответа для ручной отправки (без правил передачи)."""
    if not enabled(s):
        return ""
    convo = "\n".join(("Клиент: " if m["direction"] == "in" else "Я: ") + m["text"] for m in history[-20:])
    return chat([{"role": "system", "content": REPLY_SYSTEM.split("Передай разговор")[0]
                  + "Никогда не выдумывай цены, сроки и факты. Верни только текст ответа."},
                 {"role": "user", "content": f"О себе:\n{profile(s)}\n\nКлиент:\n{lead_card(lead)}\n\n"
                                             f"Переписка:\n{convo}\n\nНапиши ответ на последнее сообщение клиента."}],
                s, temperature=0.6)


def test(s: dict) -> str:
    return chat([{"role": "user", "content": "Ответь одним словом: работает"}], s, temperature=0)


# ---------------------------------------------------------------- дожим (второе касание)

FOLLOWUP_SYSTEM = """Ты пишешь короткое второе сообщение (мягкий дожим) в Telegram владельцу небольшого бизнеса, который не ответил на первое сообщение несколько дней назад.
Пиши по-русски, на «вы», максимально вежливо, без давления и упрёков: 1–2 коротких предложения, до 180 знаков. Без смайликов, без «уважаемый», без восклицаний подряд.
Цель — просто мягко напомнить о себе и узнать, актуальна ли тема сайта сейчас, или пока не до этого.
Не повторяй длинное описание услуг. Верни только текст сообщения."""


def followup_template(lead: dict, s: dict) -> str:
    title = lead.get("title") or "вашей компании"
    return (f"Добрый день! Несколько дней назад писал вам по поводу сайта для «{title}». "
            "Подскажите, актуально сейчас или пока не до этого?")


def followup_message(lead: dict, history: list[dict], s: dict) -> str:
    if not enabled(s):
        return followup_template(lead, s)
    prev = history[-1]["text"][:400] if history else ""
    text = chat([{"role": "system", "content": FOLLOWUP_SYSTEM},
                 {"role": "user", "content": f"О себе:\n{profile(s)}\n\nКомпания:\n{lead_card(lead)}\n\n"
                                             f"Первое сообщение было:\n{prev}"}], s, temperature=0.7)
    text = text.strip().strip('"«»')
    return text if text and len(text) < 400 else followup_template(lead, s)


# ---------------------------------------------------------------- сценарий звонка

CALL_SYSTEM = """Ты готовишь короткую шпаргалку для телефонного звонка владельцу или администратору небольшого бизнеса.
Звонит человек, который делает сайты. Цель звонка — получить согласие бесплатно посмотреть набросок сайта и узнать, куда его прислать.
Подстрой текст под конкретную компанию и её сферу: о чём в этой сфере думают клиенты перед тем, как прийти
(например: салон — запись к конкретному мастеру и работы; стоматология — доверие, врачи, лицензии; автосервис — запись по марке машины
и цены на работы; кафе — меню и доставка; магазин — каталог и наличие). Используй название, район или улицу, рейтинг и отзывы, если они есть.
Пиши разговорно, как говорят по телефону, на «вы», без канцелярита и восклицаний подряд. Каждая реплика — 1–2 коротких предложения.
Нельзя: выдумывать опыт и кейсы (не говори «мы делаем сайты для тату-салонов», «у нас много клиентов-стоматологов»),
выдумывать факты о компании, утверждать что-то про их сайт, кроме данных в строке «Сайт», называть цены и сроки, если их нет в данных о себе.
Формат строго такой (без заголовков и markdown):
— <приветствие: уточнить, что это нужная компания, и представиться>
— <зачем звоню: что увидел на картах, привязка к их сфере>
— <предложение: бесплатно набросать сайт под их сферу, одна конкретная деталь, что в нём будет>
— <вопрос: удобно ли прислать, в WhatsApp или Telegram>

Если «дорого» — <ответ одной фразой>
Если «некогда» — <ответ одной фразой, предложить перезвонить>
Если «уже есть сайт / не нужно» — <ответ одной фразой>"""


def call_script(lead: dict, s: dict) -> str:
    """Сценарий звонка под эту компанию. Пусто — если нейросеть не подключена или ответила странно."""
    if not enabled(s):
        return ""
    text = chat([{"role": "system", "content": CALL_SYSTEM},
                 {"role": "user", "content": f"О себе:\n{profile(s)}\n\nКуда звоним:\n{lead_card(lead)}"}],
                s, temperature=0.8)
    text = text.replace("**", "").strip()
    return text if text.count("—") >= 3 and len(text) < 2000 else ""
