"""Парсер Яндекс Карт → Excel. Своя реализация NEXORA.

Берёт данные из ответов поиска Яндекс Карт (телефоны, сайт, соцсети уже там),
поэтому карточки по одной не открывает.

Пример:
    python leadgen.py --city "Ростов-на-Дону" --query "Салон красоты" --max 100
    python leadgen.py --city "Ростов-на-Дону, Краснодар" --query "Барбершоп; Стоматология" --grid
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from playwright.sync_api import Page, sync_playwright

DEFAULT_OUT = Path(r"C:\NEXORA\data\leads")
BASE = "https://yandex.ru/maps/"
STOP = threading.Event()  # кнопка «Стоп» в программе


class Stopped(Exception):
    pass

# Сайты-визитки и конструкторы: такой компании тоже нужен нормальный сайт.
WEAK_SITE = re.compile(
    r"taplink|tilda\.ws|clients\.site|tb\.ru|wixsite|ucoz|narod\.ru|vk\.com|vk\.link|"
    r"instagram|t\.me|wa\.me|yclients|dikidi|linktr\.ee|ok\.ru|2gis|business\.site|"
    r"flamp|zoon\.ru|beauty\.dikidi|n\d+\.yclients",
    re.I,
)
IGNORE_TG = {"mapsyandex", "yandexmaps", "yandex"}

COLUMNS = [
    ("Город", 16), ("Рубрика", 18), ("Название", 30), ("Категории", 28),
    ("Телефон", 16), ("Тип телефона", 13), ("Другие телефоны", 22),
    ("Telegram", 20), ("WhatsApp", 15), ("ВКонтакте", 26),
    ("Сайт", 34), ("Тип сайта", 13), ("Адрес", 40),
    ("Рейтинг", 9), ("Оценок", 9), ("Статус", 12),
    ("Готов к связи", 13), ("Ссылка Я.Карты", 40), ("ID", 14),
]

log = logging.getLogger("leadgen")


# ---------------------------------------------------------------- данные

@dataclass
class Lead:
    org_id: str
    city: str
    query: str
    title: str
    categories: str = ""
    phone: str = ""
    phone_type: str = ""
    other_phones: str = ""
    telegram: str = ""
    whatsapp: str = ""
    vk: str = ""
    site: str = ""
    site_type: str = "нет"
    address: str = ""
    rating: float | None = None
    rating_count: int | None = None
    status: str = ""
    url: str = ""

    @property
    def ready(self) -> bool:
        return self.phone_type == "Мобильный" or bool(self.telegram or self.whatsapp)

    def row(self) -> list:
        return [
            self.city, self.query, self.title, self.categories,
            self.phone, self.phone_type, self.other_phones,
            self.telegram, self.whatsapp, self.vk,
            self.site, self.site_type, self.address,
            self.rating, self.rating_count, self.status,
            "Да" if self.ready else "Нет", self.url, self.org_id,
        ]


def norm_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    if len(digits) == 10:
        return "+7" + digits
    return ("+" + digits) if digits else ""


def phone_type(p: str) -> str:
    return "Мобильный" if p.startswith("+79") else ("Городской" if p else "")


def clean_url(u: str) -> str:
    """Убирает рекламные метки yclid/utm из ссылки."""
    u = re.sub(r"[?&](yclid|utm_[a-z]+|from)=[^&]*", "", u)
    return u.rstrip("?&/")


STATUS = {"open": "работает", "closed": "закрыто", "permanently-closed": "закрыта навсегда",
          "temporary-closed": "временно закрыта"}


def to_lead(item: dict, city: str, query: str) -> Lead | None:
    if item.get("type") not in (None, "business"):
        return None
    org_id = str(item.get("id") or "")
    title = (item.get("title") or "").strip()
    if not org_id or not title:
        return None
    if "permanent" in (item.get("status") or ""):
        return None  # закрыта навсегда — не клиент

    phones = []
    for ph in item.get("phones") or []:
        p = norm_phone(ph.get("value") or ph.get("number") or "")
        if p and p not in phones:
            phones.append(p)
    # мобильный — первым: по нему можно писать
    phones.sort(key=lambda p: 0 if p.startswith("+79") else 1)

    tg = wa = vk = ""
    for s in item.get("socialLinks") or []:
        t, href = s.get("type"), s.get("href") or ""
        if t == "telegram" and not tg:
            m = re.search(r"t\.me/(?:\+)?([A-Za-z0-9_]{3,})", href)
            if m and m.group(1).lower() not in IGNORE_TG:
                tg = "@" + m.group(1)
        elif t == "whatsapp" and not wa:
            wa = norm_phone(href.split("wa.me/")[-1].split("?")[0])
        elif t == "vkontakte" and not vk:
            vk = href

    urls = [clean_url(u) for u in item.get("urls") or [] if u]
    site = urls[0] if urls else ""
    if not site:
        site_type = "нет"
    elif all(WEAK_SITE.search(u) for u in urls):
        site_type = "визитка"
    else:
        site_type = "свой"
        site = next(u for u in urls if not WEAK_SITE.search(u))

    rd = item.get("ratingData") or {}
    rating = round(rd["ratingValue"], 1) if rd.get("ratingValue") else None
    seo = item.get("seoname") or "org"

    return Lead(
        org_id=org_id, city=city, query=query, title=title,
        categories=", ".join(c.get("name", "") for c in item.get("categories") or [])[:200],
        phone=phones[0] if phones else "",
        phone_type=phone_type(phones[0]) if phones else "",
        other_phones=", ".join(phones[1:]),
        telegram=tg, whatsapp=wa, vk=vk, site=site, site_type=site_type,
        address=item.get("fullAddress") or item.get("address") or "",
        rating=rating, rating_count=rd.get("ratingCount"),
        status=STATUS.get(item.get("status") or "", item.get("status") or ""),
        url=f"{BASE}org/{seo}/{org_id}/",
    )


# ---------------------------------------------------------------- Excel

class LeadBook:
    """Excel-файл на город+рубрику. Дописывает новые, пропускает дубли."""

    def __init__(self, path: Path):
        self.path = path
        self.seen_ids: set[str] = set()
        self.seen_phones: set[str] = set()
        if path.exists():
            self.wb = load_workbook(path)
            self.ws = self.wb["Лиды"] if "Лиды" in self.wb.sheetnames else self.wb.active
            id_col = [c[0] for c in COLUMNS].index("ID") + 1
            ph_col = [c[0] for c in COLUMNS].index("Телефон") + 1
            for r in self.ws.iter_rows(min_row=2, values_only=True):
                if r and len(r) >= id_col and r[id_col - 1]:
                    self.seen_ids.add(str(r[id_col - 1]))
                if r and len(r) >= ph_col and r[ph_col - 1]:
                    self.seen_phones.add(str(r[ph_col - 1]))
            log.info("Открыт файл %s (уже лидов: %d)", path.name, len(self.seen_ids))
        else:
            self.wb = Workbook()
            self.ws = self.wb.active
            self.ws.title = "Лиды"
            self.ws.append([c[0] for c in COLUMNS])
            log.info("Создан файл %s", path)

    def add(self, lead: Lead) -> str:
        if lead.org_id in self.seen_ids:
            return "dup"
        if lead.phone and lead.phone in self.seen_phones:
            return "dup"
        self.ws.append(lead.row())
        self.seen_ids.add(lead.org_id)
        if lead.phone:
            self.seen_phones.add(lead.phone)
        return "added"

    def save(self) -> None:
        ws = self.ws
        head_fill = PatternFill("solid", fgColor="2B2B2B")
        for i, (name, width) in enumerate(COLUMNS, 1):
            cell = ws.cell(row=1, column=i)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = head_fill
            cell.alignment = Alignment(vertical="center")
            ws.column_dimensions[get_column_letter(i)].width = width
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        green = PatternFill("solid", fgColor="E3F4E1")
        site_col = [c[0] for c in COLUMNS].index("Тип сайта") + 1
        link_col = [c[0] for c in COLUMNS].index("Ссылка Я.Карты") + 1
        for r in range(2, ws.max_row + 1):
            if ws.cell(r, site_col).value in ("нет", "визитка"):
                ws.cell(r, site_col).fill = green
            c = ws.cell(r, link_col)
            if c.value and not c.hyperlink:
                c.hyperlink = c.value
                c.font = Font(color="0563C1", underline="single")

        # Лист «Без сайта» — готовые клиенты на сайт
        if "Без сайта" in self.wb.sheetnames:
            del self.wb["Без сайта"]
        ns = self.wb.create_sheet("Без сайта")
        ns.append([c[0] for c in COLUMNS])
        for row in ws.iter_rows(min_row=2, values_only=True):
            if row[site_col - 1] in ("нет", "визитка") and row[[c[0] for c in COLUMNS].index("Готов к связи")] == "Да":
                ns.append(list(row))
        for i, (_, width) in enumerate(COLUMNS, 1):
            ns.cell(row=1, column=i).font = Font(bold=True, color="FFFFFF")
            ns.cell(row=1, column=i).fill = head_fill
            ns.column_dimensions[get_column_letter(i)].width = width
        ns.freeze_panes = "A2"
        ns.auto_filter.ref = ns.dimensions

        tmp = self.path.with_suffix(".tmp.xlsx")
        self.wb.save(tmp)
        tmp.replace(self.path)


# ---------------------------------------------------------------- браузер

class Collector:
    def __init__(self, page: Page):
        self.page = page
        self.items: dict[str, dict] = {}
        page.on("response", self._on_response)

    def _on_response(self, resp) -> None:
        if "/maps/api/search" not in resp.url:
            return
        try:
            data = resp.json()
        except Exception:
            return
        for it in (data.get("data") or {}).get("items") or []:
            if it.get("id"):
                self.items.setdefault(str(it["id"]), it)

    def read_state(self) -> None:
        """Первые ~25 результатов лежат прямо в HTML-странице."""
        try:
            raw = self.page.eval_on_selector("script.state-view", "e => e.textContent")
            st = json.loads(raw)
        except Exception:
            return
        for block in st.get("stack") or []:
            for it in ((block.get("results") or {}).get("items")) or []:
                if it.get("id"):
                    self.items.setdefault(str(it["id"]), it)


def wait_captcha(page: Page, headless: bool) -> None:
    try:
        body = page.inner_text("body", timeout=2000).strip()
    except Exception:
        body = ""
    if body == "limited":
        raise RuntimeError("Яндекс временно ограничил доступ (limited). Подождите 10–30 минут и запустите снова.")
    if "showcaptcha" not in page.url and not page.query_selector("form[action*='checkcaptcha'], .CheckboxCaptcha"):
        return
    if headless:
        raise RuntimeError("Яндекс показал капчу. Запустите без --headless и пройдите её в окне браузера.")
    log.warning("Яндекс показал капчу. Пройдите её в окне браузера — жду до 5 минут...")
    for _ in range(300):
        time.sleep(1)
        if STOP.is_set():
            raise Stopped()
        if "showcaptcha" not in page.url:
            log.info("Капча пройдена, продолжаю.")
            page.wait_for_timeout(3000)
            return
    raise RuntimeError("Капча не пройдена за 5 минут.")


def scroll_list(page: Page, col: Collector, limit: int, headless: bool, tag: str) -> None:
    try:
        page.wait_for_selector(".scroll__container, .search-list-view", timeout=20000)
    except Exception:
        wait_captcha(page, headless)
        page.wait_for_selector(".scroll__container, .search-list-view", timeout=20000)
    col.read_state()
    still, step = 0, 0
    while still < 4:
        if STOP.is_set():
            raise Stopped()
        before = len(col.items)
        if limit and before >= limit:
            break
        try:
            page.hover(".scroll__container", timeout=3000)
        except Exception:
            pass
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(1300)
        wait_captcha(page, headless)
        step += 1
        if len(col.items) == before:
            still += 1
            # «Показать ещё» иногда нужно нажать
            btn = page.query_selector(".add-business-view, .search-list-view__more button")
            if btn and "ещё" in (btn.inner_text() or "").lower():
                btn.click()
        else:
            still = 0
            log.info("%s шаг %d: найдено %d", tag, step, len(col.items))
        if page.query_selector(".search-list-view__list-end, .search-list-meta-view__end"):
            if len(col.items) == before:
                break


def search(page: Page, col: Collector, city: str, query: str, limit: int, headless: bool,
           ll: tuple[float, float] | None = None, z: int | None = None, tag: str = "") -> None:
    text = f"{city} {query}"
    url = f"{BASE}?text={quote(text)}"
    if ll:
        url += f"&ll={ll[0]:.6f}%2C{ll[1]:.6f}&z={z or 15}&sll={ll[0]:.6f}%2C{ll[1]:.6f}"
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3500)
    wait_captcha(page, headless)
    scroll_list(page, col, limit, headless, tag or f"'{text}'")


def grid_points(items: dict[str, dict], n: int) -> list[tuple[float, float]]:
    coords = [it["coordinates"] for it in items.values() if it.get("coordinates")]
    if len(coords) < 3:
        return []
    xs = sorted(c[0] for c in coords)
    ys = sorted(c[1] for c in coords)
    # 5–95 перцентиль, чтобы выбросы в области не растягивали сетку
    lo = lambda a: a[int(len(a) * 0.05)]
    hi = lambda a: a[int(len(a) * 0.95) - 1]
    x0, x1, y0, y1 = lo(xs), hi(xs), lo(ys), hi(ys)
    pts = []
    for i in range(n):
        for j in range(n):
            pts.append((x0 + (x1 - x0) * (i + 0.5) / n, y0 + (y1 - y0) * (j + 0.5) / n))
    return pts


# ---------------------------------------------------------------- запуск

def slug(s: str) -> str:
    return re.sub(r"[^\w\-]+", "_", s.strip().lower()).strip("_")


def split_list(s: str) -> list[str]:
    return [x.strip() for x in re.split(r"[;,\n]", s or "") if x.strip()]


def run(cities: list[str], queries: list[str], limit: int, out: Path | None, headless: bool,
        grid: int, only_no_site: bool, sink=None) -> list[Path]:
    """sink(lead) -> 'added'|'dup' — писать в базу программы вместо Excel."""
    STOP.clear()
    if sink is None:
        out.mkdir(parents=True, exist_ok=True)
    files = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, args=["--disable-blink-features=AutomationControlled"])
        # В фоновом режиме Chromium пишет «HeadlessChrome» — Яндекс такой не пускает.
        ua = (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              f"(KHTML, like Gecko) Chrome/{browser.version} Safari/537.36")
        ctx = browser.new_context(locale="ru-RU", viewport={"width": 1400, "height": 900},
                                  user_agent=ua)
        page = ctx.new_page()
        for ci, city in enumerate(cities, 1):
            for qi, query in enumerate(queries, 1):
                if STOP.is_set():
                    break
                log.info("=== [%d/%d] %s — [%d/%d] %s ===", ci, len(cities), city, qi, len(queries), query)
                col = Collector(page)
                try:
                    search(page, col, city, query, limit, headless)
                    if grid > 1 and (not limit or len(col.items) < limit):
                        pts = grid_points(col.items, grid)
                        log.info("Поиск по районам: %d точек", len(pts))
                        for k, pt in enumerate(pts, 1):
                            if STOP.is_set():
                                raise Stopped()
                            if limit and len(col.items) >= limit:
                                break
                            search(page, col, city, query, limit, headless, ll=pt, z=15,
                                   tag=f"район {k}/{len(pts)}")
                except Stopped:
                    log.warning("Сбор остановлен. Сохраняю то, что уже нашёл.")
                except RuntimeError as e:
                    log.error("%s", e)
                except Exception as e:
                    log.error("Ошибка сбора: %s", e)
                page.remove_listener("response", col._on_response)

                if sink is None:
                    path = out / f"leads_{slug(city)}_{slug(query)}.xlsx"
                    book = LeadBook(path)
                added = dup = skipped = 0
                for it in list(col.items.values())[: limit or None]:
                    lead = to_lead(it, city, query)
                    if not lead:
                        continue
                    if only_no_site and lead.site_type == "свой":
                        skipped += 1
                        continue
                    if (sink(lead) if sink else book.add(lead)) == "added":
                        added += 1
                    else:
                        dup += 1
                if sink is None:
                    book.save()
                    files.append(path)
                log.info("Итог «%s» (%s): найдено %d, добавлено %d, дублей %d, со своим сайтом пропущено %d",
                         query, city, len(col.items), added, dup, skipped)
                if sink is None:
                    log.info("Файл: %s", path)
        browser.close()
    return files


def main() -> int:
    ap = argparse.ArgumentParser(description="Парсер Яндекс Карт → Excel")
    ap.add_argument("--city", required=True, help="Город или несколько через запятую/точку с запятой")
    ap.add_argument("--query", required=True, help="Рубрика или несколько через ; или ,")
    ap.add_argument("--max", type=int, default=0, help="Лимит организаций на рубрику (0 — все)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"Папка для Excel (по умолчанию {DEFAULT_OUT})")
    ap.add_argument("--headless", action="store_true", help="Без окна браузера (капчу пройти нельзя)")
    ap.add_argument("--grid", type=int, default=0, help="Поиск по районам: сетка N×N (например 3)")
    ap.add_argument("--no-site", action="store_true", help="Сохранять только компании без своего сайта")
    a = ap.parse_args()

    a.out.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(message)s", datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.FileHandler(a.out / "leadgen_log.txt", encoding="utf-8")],
    )
    files = run(split_list(a.city), split_list(a.query), a.max, a.out, a.headless, a.grid, a.no_site)
    log.info("Готово. Файлов: %d", len(files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
