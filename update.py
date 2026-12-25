"""
Следит за расписанием всего ГУУ на guu.ru и пересобирает данные сайта (public/data/).

Запуск:
  python update.py           → скачать все файлы; если хоть один изменился (SHA-256) — пересобрать
  python update.py --force   → пересобрать, даже если файлы те же
  python update.py --local DIR → не ходить на guu.ru, взять файлы из папки (для проверки)

Откуда: https://guu.ru/student/schedule/ (бакалавриат ОФО 1–4, ОЗФО 1–5, магистратура, аспирантура,
.doc УМБ) и https://guu.ru/student/session/ (сессия). Разбор — guu_parser.py, логика ячеек — parser.py.
.doc переводим в .docx через LibreOffice headless (soffice); результат кэшируется в data/doc-cache/
по SHA-256 исходника, так что LibreOffice нужен, только когда сам .doc поменялся.

Что пишет (всё, что в public/, Vite кладёт на сайт как есть):
  public/data/groups.json               — все группы: id, имя, уровень, форма, курс, институт, программа
  public/data/schedule/<id>.json        — пары группы + сетка времени по дням
  public/data/teachers.json             — преподаватели: дисциплины, группы
  public/data/teachers/<id>.json        — пары преподавателя (с группами)
  public/data/rooms.json                — аудитория → когда занята
  public/data/session/<id>.json         — сессия группы (только текущего учебного года)
  public/data/session_status.json        — что на странице сессии guu.ru, у каких групп сессия (рассылка ботом)
  public/data/calendar.json              — первая и последняя пара курса (учебный график, shared/calendar-core.ts)
  public/data/parse_report.json         — что разобрано по каждому файлу и листу, где парсер не уверен
  public/data/alerts.json               — тревоги для владельца (бот присылает их в личку)
  public/data/subjects.json             — все предметы и какие без английского перевода (data/i18n/subjects.en.json)
  public/data/kug.json                  — календарные учебные графики программ (PDF) со страницы
                                          «Сведения → Образование»; раз в сутки (в 4 ч МСК) или с --force
  public/data/status.json               — последняя УСПЕШНАЯ проверка guu.ru (время, напрямую или через воркер, файлы):
                                          «Обновлено …» в приложении, тревоги воркера (bot/src/updates.ts)
  public/data/changes.json              — у каких групп поменялись пары в последней публикации («🔄 Расписание
                                          обновилось» — рассылка воркера, bot/src/updates.ts)
  public/data/events.json               — мероприятия проектного обучения с make.events (каждый час; прошедшие —
                                          7 дней); data/events_state.json — с какого времени make.events не отвечает
  schedule.json                         — как раньше: только МБ(МП) 1-1 и 1-2 (для старых версий приложения)
  data/state.json, data/group_ids.json  — SHA файлов, число групп; реестр id групп (id не меняются)
  data/teacher_history.json             — у каких групп вёл пары преподаватель: текущий и прошлый семестр
                                          (отзыв о преподавателе — только если он ведёт / вёл у твоей группы)

Защита: если в файле групп стало на 10% меньше, чем в прошлый раз, или у МБ(МП) 1-1/1-2 меньше
MIN_LESSONS пар — файл не публикуем (остаются прошлые данные его групп), владельцу — тревога.

Ручные правки сюда не попадают: overrides.json и замены дней (overrides/thursday*.json) накладываются
поверх при показе (shared/schedule-core.ts), автообновление их не стирает.

guu.ru не отвечает напрямую (так бывает с раннерами GitHub) — качаем через воркер Cloudflare (GUU_RELAY).

Код выхода: 0 — всё в порядке (обновилось или нет; guu.ru не ответил ни напрямую, ни через воркер — тоже 0,
с предупреждением: ничего не публикуем, воркер пришлёт тревогу через 3 часа без успешной проверки), 1 — ссылок нет вовсе,
ответ не тот (HTTP 4xx, не файл) или ошибка разбора.
В GitHub Actions пишет changed=true|false, message=..., need_soffice=true|false в $GITHUB_OUTPUT.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin
from urllib.request import Request, urlopen

import guu_parser as gp
from parser import SEMESTER_START, WEEKDAYS, parse_weeks

ROOT = Path(__file__).resolve().parent
PAGES = {"schedule": "https://guu.ru/student/schedule/", "session": "https://guu.ru/student/session/"}
FILE_TYPES = (".xlsx", ".doc", ".docx")

OUT = ROOT / "public" / "data"
STATE_FILE = ROOT / "data" / "state.json"
IDS_FILE = ROOT / "data" / "group_ids.json"
HISTORY_FILE = ROOT / "data" / "teacher_history.json"
I18N_SUBJECTS = ROOT / "data" / "i18n" / "subjects.en.json"  # английские названия предметов (этап 11)


def override_subjects() -> set:
    """Предметы из ручных правок (overrides.json, overrides/*.json) — их пары тоже показываются (этап 11)."""
    found = set()

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if k == "subject" and isinstance(v, str) and v.strip():
                    found.add(v)
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    for path in [ROOT / "overrides.json", *sorted((ROOT / "overrides").glob("*.json"))]:
        walk(load_json(path, {}))
    return found
DOC_CACHE = ROOT / "data" / "doc-cache"
LEGACY_FILE = ROOT / "schedule.json"
OVERRIDES_FILE = ROOT / "overrides.json"

# МБ(МП) 1-1 и 1-2 — с них всё начиналось: их id и имена не меняем, в schedule.json — только они
LEGACY_GROUPS = {"МБ(МП) 1-1": "b1-mb-mp-1", "МБ(МП) 1-2": "b1-mb-mp-2"}
MIN_LESSONS = 30  # у каждой из них меньше — структура файла поменялась, его не публикуем
MAX_DROP = 0.10  # групп в файле стало меньше больше чем на 10% — не публикуем

# без слова «bot»: guu.ru отвечает 403 на такие User-Agent
USER_AGENT = "guu-schedule-updater/2.0 (+https://github.com)"
MSK = timezone(timedelta(hours=3))


class UpdateError(Exception):
    pass


class SiteUnavailable(UpdateError):
    """guu.ru не ответил (таймаут, обрыв, HTTP 5xx) даже после повторов — временно, не ошибка данных."""


def annotate(level: str, message: str) -> None:
    """В GitHub Actions — ещё и аннотация: видна в сводке запуска, а не только в логе."""
    if os.environ.get("GITHUB_ACTIONS"):
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::{level} title=update.py::{escaped}")


def warn(message: str) -> None:
    print(f"⚠ {message}")
    annotate("warning", message)


# ---------- сеть ----------

def ssl_context() -> ssl.SSLContext:
    # Python с python.org на macOS не видит системные сертификаты — берём certifi, если он есть
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


SSL_CONTEXT = ssl_context()


def to_ascii_url(url: str) -> str:
    """Ссылки на guu.ru бывают с кириллицей — urllib нужен percent-encoding."""
    return quote(url, safe=":/?#[]@!$&'()*+,;=%")


# Пределы для файлов с guu.ru: расписание — десятки-сотни КБ, графики — единицы МБ. Больше — что-то не то
# (подменённый файл, «бомба»), не тратим на него память раннера.
MAX_DOWNLOAD = 50 * 1024 * 1024  # байт по сети
MAX_UNPACKED = 200 * 1024 * 1024  # после gzip / внутри xlsx-docx (zip)
MAX_ZIP_RATIO = 200  # сжатие одного файла внутри zip сильнее — похоже на «zip-бомбу»
ALLOWED_HOSTS = ("guu.ru",)  # файлы скачиваем только с guu.ru и его поддоменов


def decompress(body: bytes, encoding: str | None) -> bytes:
    # guu.ru присылает gzip, даже если клиент об этом не просил, а urllib сам не распаковывает
    if encoding not in ("gzip", "deflate"):
        return body
    unpacker = zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS)
    data = unpacker.decompress(body, MAX_UNPACKED + 1)
    if len(data) > MAX_UNPACKED or unpacker.unconsumed_tail:
        raise UpdateError(f"распакованный ответ больше {MAX_UNPACKED // 1048576} МБ")
    return data


def read_limited(resp) -> bytes:
    declared = int(resp.headers.get("Content-Length") or 0)
    if declared > MAX_DOWNLOAD:
        raise UpdateError(f"файл {declared // 1048576} МБ — больше лимита {MAX_DOWNLOAD // 1048576} МБ")
    body = resp.read(MAX_DOWNLOAD + 1)
    if len(body) > MAX_DOWNLOAD:
        raise UpdateError(f"файл больше {MAX_DOWNLOAD // 1048576} МБ")
    return body


def check_zip(path: Path) -> None:
    """xlsx и docx — это zip: до разбора проверяем, что он не раздувается в гигабайты."""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
    except zipfile.BadZipFile as e:
        raise UpdateError(f"повреждённый файл: {e}") from e
    if len(infos) > 5000:
        raise UpdateError("в файле слишком много частей")
    if sum(i.file_size for i in infos) > MAX_UNPACKED:
        raise UpdateError(f"файл распаковывается больше чем в {MAX_UNPACKED // 1048576} МБ")
    for i in infos:
        if i.compress_size and i.file_size / i.compress_size > MAX_ZIP_RATIO and i.file_size > 10 * 1024 * 1024:
            raise UpdateError(f"подозрительно сильное сжатие внутри файла ({i.filename})")


def allowed_host(url: str) -> bool:
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


# Запасной путь: guu.ru временами не отвечает раннерам GitHub (таймауты с 21.10), а из сети Cloudflare отвечает.
# Если напрямую не вышло — весь остаток запуска качаем через наш воркер: GET /guu?url=… (только guu.ru, только
# страницы расписания/сессии/«Сведений» и файлы из /wp-content/uploads/; bot/src/guu-relay.ts). GUU_RELAY="" — выключить.
GUU_RELAY = os.environ.get("GUU_RELAY", "https://guu-schedule-bot.guu-schedule-bot.workers.dev/guu")
VIA = {"mode": "direct"}  # direct → relay после первой неудачи напрямую


def fetch(url: str, method: str = "GET", attempts: int = 2) -> tuple[dict[str, str], bytes]:
    if VIA["mode"] == "direct" or not GUU_RELAY or not allowed_host(url):
        try:
            return fetch_once(url, method, attempts, timeout=30)
        except SiteUnavailable as e:
            if not GUU_RELAY or not allowed_host(url):
                raise
            warn(f"guu.ru напрямую не отвечает ({e}) — дальше через запасной путь (воркер Cloudflare)")
            VIA["mode"] = "relay"
    return fetch_once(f"{GUU_RELAY}?url={quote(to_ascii_url(url), safe='')}", method, 3, timeout=60, label=url)


def fetch_once(url: str, method: str, attempts: int, timeout: int, label: str | None = None) -> tuple[dict[str, str], bytes]:
    label = label or url
    for attempt in range(1, attempts + 1):
        try:
            req = Request(to_ascii_url(url), method=method,
                          headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"})
            with urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
                headers = {k.lower(): v for k, v in resp.headers.items()}
                if method != "GET":
                    return headers, b""
                return headers, decompress(read_limited(resp), headers.get("content-encoding"))
        except HTTPError as e:
            if e.code < 500:
                raise UpdateError(f"{method} {unquote(label)}: HTTP {e.code}") from e
            if attempt == attempts:
                raise SiteUnavailable(f"{method} {unquote(label)}: HTTP {e.code}") from e
        except (URLError, TimeoutError, ConnectionError) as e:
            if attempt == attempts:
                raise SiteUnavailable(f"{method} {unquote(label)}: {e}") from e
        time.sleep(5 * attempt)
    raise AssertionError("unreachable")


# ---------- ссылки на странице ----------

def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


SECTIONS = ("бакалавриат", "магистратура", "аспирантура")


class LinkCollector(HTMLParser):
    """Ссылки на файлы вместе с разделом страницы («Бакалавриат», «Магистратура», «Аспирантура»)."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str, str | None]] = []  # (текст, href, раздел)
        self._href: str | None = None
        self._text: list[str] = []
        self._section: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)
        elif normalize(data) in SECTIONS:
            self._section = normalize(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((normalize("".join(self._text)), self._href, self._section))
            self._href = None


# ---------- календарные учебные графики (guu.ru/sveden/education/) ----------

KUG_PAGE = "https://guu.ru/sveden/education/"
KUG_SECTIONS = {"бакалавриат": "bachelor", "магистратура": "master", "аспирантура": "postgrad", "специалитет": "specialist"}


class KugCollector(HTMLParser):
    """Программы: <h4>«38.03.02 Менеджмент»</h4>, дальше таблица со строками «Форма обучения» и
    «Календарный учебный график» (ссылка на PDF). Разделы — «БАКАЛАВРИАТ» / «МАГИСТРАТУРА» / …."""

    def __init__(self) -> None:
        super().__init__()
        self.programs: list[dict] = []
        self._section: str | None = None
        self._title: str | None = None
        self._in_h4 = False
        self._h4: list[str] = []
        self._cells: list[tuple[list[str], list[str]]] | None = None  # строка: (текст, ссылки) ячеек
        self._form: str | None = None
        self._kug: str | None = None
        self._tables = 0  # глубина таблиц: заголовки <h4> внутри таблиц — не программы

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._tables += 1
        elif tag == "h4" and not self._tables:
            self._in_h4, self._h4 = True, []
        elif tag == "tr":
            self._cells = []
        elif tag in ("td", "th") and self._cells is not None:
            self._cells.append(([], []))
        elif tag == "a" and self._cells:
            href = dict(attrs).get("href")
            if href:
                self._cells[-1][1].append(href)

    def handle_data(self, data):
        if self._in_h4:
            self._h4.append(data)
        elif self._cells:
            self._cells[-1][0].append(data)
        elif normalize(data) in KUG_SECTIONS:
            self._section = KUG_SECTIONS[normalize(data)]

    def handle_endtag(self, tag):
        if tag == "h4" and self._in_h4:
            self._in_h4 = False
            self._title, self._form, self._kug = re.sub(r"\s+", " ", "".join(self._h4)).strip(), None, None
        elif tag == "tr" and self._cells:
            label = normalize("".join(self._cells[0][0]))
            if label.startswith("форма обучения"):
                self._form = re.sub(r"\s+", " ", "".join(self._cells[-1][0])).strip() or None
            elif "календарн" in label and "график" in label:
                links = [h for _, hs in self._cells for h in hs if h.lower().endswith(".pdf")]
                self._kug = links[0] if links else None
            self._cells = None
        elif tag == "table":
            self._tables = max(0, self._tables - 1)
            if self._tables or not (self._title and self._kug):
                return
            m = re.match(r"^([\d.\s]+?)\s+(\D.*)$", self._title)
            code, title = (m.group(1).strip(), m.group(2).strip()) if m else (None, self._title)
            self.programs.append({"level": self._section, "code": code, "title": title, "form": self._form, "url": unquote(self._kug)})
            self._title = None


def update_kug(force: bool) -> bool:
    """Раз в сутки (или с --force) обновляет public/data/kug.json. Не получилось — оставляем прошлый."""
    path = OUT / "kug.json"
    if path.exists() and not force and datetime.now(MSK).hour != 4:
        return False
    try:
        _, page = fetch(KUG_PAGE)
    except UpdateError as e:
        warn(f"календарные учебные графики: {e}")
        return False
    collector = KugCollector()
    collector.feed(page.decode("utf-8", errors="replace"))
    programs = sorted({json.dumps(p, ensure_ascii=False, sort_keys=True) for p in collector.programs})
    if len(programs) < 10:
        warn(f"календарные учебные графики: нашлось только {len(programs)} — страница изменилась?")
        return False
    body = {"source": KUG_PAGE, "programs": [json.loads(p) for p in programs]}
    old = load_json(path, {})
    if old.get("programs") == body["programs"]:
        return False
    body["updated_at"] = datetime.now(MSK).isoformat(timespec="seconds")
    Writer().write(path, dump(body))
    print(f"Календарные учебные графики: {len(programs)}")
    return True


# ---------- мероприятия проектного обучения (Make.Events, этап 13) ----------
# Публичный API сообщества ГУУ на make.events — тот же, что у страницы сообщества (без входа). Каждый час:
# предстоящие + сегодняшние; прошедшие держим у себя 7 дней. Данные чужие — чистим: HTML → текст, лимиты длины,
# ссылку собираем сами из id. Не ответил — остаётся прошлая копия; 6 часов подряд без ответа — тревога владельцу.

EVENTS_API = "https://make.events/api/v1/events/search"
EVENTS_COMMUNITY = "cPsmzW"
EVENTS_PAGE = f"https://make.events/community/{EVENTS_COMMUNITY}/public/events"
EVENTS_FILE = OUT / "events.json"
EVENTS_STATE = ROOT / "data" / "events_state.json"  # с какого времени источник не отвечает (пишется только при смене)
EVENTS_ARCHIVE_DAYS = 7
EVENTS_STALE_HOURS = 6
EVENTS_MAX_BYTES = 8 * 1024 * 1024
EVENTS_MAX_PAGES = 10  # по 100 — до 1000 предстоящих; больше — что-то не то
EVENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
EVENT_SUBDOMAIN = re.compile(r"^[a-z0-9-]{1,40}$")
# управляющие символы и «невидимые» (направление текста, нулевой ширины) — из чужого текста убираем
UNSAFE_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏‪-‮⁠-⁩﻿]")


def post_json(url: str, body: dict, attempts: int = 2):
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "make.events":
        raise UpdateError(f"неожиданный адрес {url}")
    data = json.dumps(body).encode()
    for attempt in range(1, attempts + 1):
        try:
            req = Request(url, data=data, method="POST", headers={
                "User-Agent": USER_AGENT, "Content-Type": "application/json", "Accept": "application/json",
                "Accept-Encoding": "gzip, deflate"})
            with urlopen(req, timeout=30, context=SSL_CONTEXT) as resp:
                declared = int(resp.headers.get("Content-Length") or 0)
                if declared > EVENTS_MAX_BYTES:
                    raise UpdateError(f"ответ {declared // 1048576} МБ — больше лимита")
                raw = resp.read(EVENTS_MAX_BYTES + 1)
                if len(raw) > EVENTS_MAX_BYTES:
                    raise UpdateError("ответ больше лимита")
                return json.loads(decompress(raw, resp.headers.get("Content-Encoding")))
        except HTTPError as e:
            if e.code < 500 or attempt == attempts:
                raise SiteUnavailable(f"make.events: HTTP {e.code}") from e
        except (URLError, TimeoutError, ConnectionError) as e:
            if attempt == attempts:
                raise SiteUnavailable(f"make.events: {e}") from e
        except ValueError as e:  # не JSON
            raise UpdateError(f"make.events: ответ не JSON ({e})") from e
        time.sleep(5 * attempt)
    raise AssertionError("unreachable")


class HtmlText(HTMLParser):
    """Описание мероприятия (HTML редактора make.events) → обычный текст с абзацами."""
    BLOCK = {"p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "ul", "ol", "figure", "blockquote"}
    SKIP = {"script", "style", "button", "noscript", "template", "svg"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "li":
            self.parts.append("\n• ")
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag == "td":
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK or tag == "li":
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(re.sub(r"\s+", " ", data))  # как браузер: переводы строк в исходнике — пробелы


# Личные e-mail и телефоны организаторов в мероприятиях не храним и не показываем — они есть на странице события
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<![\w/])(?:\+\s?7|8)[\s\-(]*\d{3}[\s\-)]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)")
CONTACTS = "контакты — на странице события"


def hide_contacts(text: str) -> str:
    text = PHONE.sub(CONTACTS, EMAIL.sub(CONTACTS, text))
    # «пишите: контакты — …, контакты — …» → один раз
    return re.sub(rf"{CONTACTS}(?:(?:[\s,;/]+|\s+(?:или|и)\s+){CONTACTS})+", CONTACTS, text)


def clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit * 0.8 else cut).rstrip(" ,.;:—-\n") + "…"


def plain_line(value, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = hide_contacts(re.sub(r"\s+", " ", UNSAFE_CHARS.sub("", value)).strip())
    return clip(text, limit) if text else None


def html_to_text(value, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    parser = HtmlText()
    try:
        parser.feed(value[:200_000])
        parser.close()
    except Exception:  # битый HTML — хотя бы без тегов
        parser.parts = [re.sub(r"<[^>]*>", " ", value)]
    text = UNSAFE_CHARS.sub("", "".join(parser.parts).replace("\xa0", " "))
    # абзац — строка (приложение показывает их с отступом), пустые строки-распорки редактора не нужны
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    return clip(hide_contacts("\n".join(line for line in lines if line)), limit)


def event_from_api(e: dict) -> dict | None:
    """Одно мероприятие из ответа API → наш формат; что-то не так — None (такое не показываем)."""
    from zoneinfo import ZoneInfo
    if not isinstance(e, dict) or not EVENT_ID.match(str(e.get("eventId") or "")):
        return None
    title = plain_line(e.get("title"), 300)
    try:
        start = datetime.fromisoformat(e["dateStart"])
        end = datetime.fromisoformat(e["dateEnd"]) if e.get("dateEnd") else None
    except (KeyError, TypeError, ValueError):
        return None
    if not title or start.tzinfo is None:
        return None
    # время показываем в поясе мероприятия, как сама make.events: организаторы вводят «10:40» и ставят пояс наугад
    # (Сантьяго, Каир…), московское время такого мероприятия — не то, что они имели в виду
    try:
        tz = ZoneInfo(str(e.get("timezone") or "Europe/Moscow"))
    except Exception:
        tz = ZoneInfo("Europe/Moscow")
    start = start.astimezone(tz)
    end = end.astimezone(tz) if end and end.tzinfo else None
    # конец «23:59» — make.events ставит его, когда организатор конец не указал; многодневные — без конца
    if end and (end.date() != start.date() or end <= start or end.strftime("%H:%M") >= "23:58"):
        end = None
    sub = str((e.get("company") or {}).get("subdomain") or "guu")
    if not EVENT_SUBDOMAIN.match(sub):
        sub = "guu"
    place = plain_line(e.get("place"), 200)
    return {
        "id": e["eventId"],
        "title": title,
        "start": start.strftime("%Y-%m-%dT%H:%M"),
        "end": end.strftime("%Y-%m-%dT%H:%M") if end else None,
        "place": place or ("Онлайн" if e.get("isOnline") is True else None),
        "description": html_to_text(e.get("description"), 4000) or (plain_line(e.get("shortDescription"), 400) or ""),
        "url": f"https://{sub}.make.events/eventsNew/{e['eventId']}",
    }


def fetch_events() -> list[dict]:
    found: dict[str, dict] = {}
    for kind in ("actual", "today"):
        offset = 0
        for _ in range(EVENTS_MAX_PAGES):
            page = post_json(f"{EVENTS_API}?t={kind}", {
                "filters": {"&communityId": {"eq": EVENTS_COMMUNITY}}, "limit": 100, "offset": offset})
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list):
                raise UpdateError("make.events: в ответе нет списка мероприятий — формат изменился?")
            for raw in items:
                event = event_from_api(raw)
                if event:
                    found[event["id"]] = event
            total = page.get(f"{kind}Count")
            offset += len(items)
            if not items or len(items) < 100 or (isinstance(total, int) and offset >= total):
                break
    return list(found.values())


def write_alerts(prefix: str, alerts: list[dict]) -> None:
    """Тревоги одного источника (id с prefix) в alerts.json; чужие не трогаем, та же тревога — то же время."""
    path = OUT / "alerts.json"
    old = (load_json(path, {}) or {}).get("alerts", [])
    keep = {a["id"]: a for a in old}
    rest = [a for a in old if not a["id"].startswith(prefix)]
    Writer().write(path, dump({"alerts": rest + [keep.get(a["id"], a) for a in alerts]}))


def update_events(now: datetime | None = None) -> bool:
    """Обновляет public/data/events.json. Возвращает, поменялось ли что-то для сайта."""
    now = now or datetime.now(MSK)
    state = load_json(EVENTS_STATE, {}) or {}
    old = load_json(EVENTS_FILE, {}) or {}
    old_events = old.get("events", [])
    today = now.date().isoformat()
    keep_from = (now.date() - timedelta(days=EVENTS_ARCHIVE_DAYS)).isoformat()
    try:
        fetched = fetch_events()
        upcoming_before = sum(1 for e in old_events if e["start"][:10] >= today)
        if not fetched and upcoming_before >= 5:
            raise UpdateError(f"make.events вернул 0 мероприятий (было {upcoming_before} предстоящих)")
    except UpdateError as e:
        since = state.get("failing_since") or now.isoformat(timespec="seconds")
        if state.get("failing_since") != since:
            Writer().write(EVENTS_STATE, dump_pretty({"failing_since": since}))
        warn(f"мероприятия Make.Events: {e}")
        hours = (now - datetime.fromisoformat(since)).total_seconds() / 3600
        if hours >= EVENTS_STALE_HOURS:
            copy = old.get("updated_at", "—")[:16].replace("T", " ")
            aid = "events-stale-" + hashlib.sha1(since.encode()).hexdigest()[:8]
            write_alerts("events-", [{"id": aid, "at": now.isoformat(timespec="seconds"), "text":
                f"Мероприятия Make.Events не обновляются {int(hours)} ч ({e}). В приложении — копия от {copy}."}])
        return False
    if state.get("failing_since"):
        Writer().write(EVENTS_STATE, dump_pretty({"failing_since": None}))
    write_alerts("events-", [])
    ids = {e["id"] for e in fetched}
    # прошедшие за 7 дней — из прошлой копии (API отдаёт архив только целиком, с 2024 года);
    # предстоящее, которого больше нет в API, — отменено или скрыто: не показываем
    archive = [e for e in old_events if e["id"] not in ids and keep_from <= e["start"][:10] < today]
    for e in archive:  # прошлые копии — тоже без личных контактов
        e.update({k: hide_contacts(e[k]) for k in ("title", "place", "description") if isinstance(e.get(k), str)})
    events = sorted([e for e in fetched if e["start"][:10] >= keep_from] + archive, key=lambda e: (e["start"], e["id"]))
    body = stable(EVENTS_FILE, {"source": EVENTS_PAGE, "updated_at": now.isoformat(timespec="seconds"), "events": events})
    writer = Writer()
    writer.write(EVENTS_FILE, dump(body))
    if writer.changed:
        print(f"Мероприятия Make.Events: {len(events)} (предстоящих {sum(1 for e in events if e['start'][:10] >= today)})")
    return bool(writer.changed)


@dataclass
class Source:
    kind: str  # schedule / session
    url: str
    name: str  # имя файла ГУУ
    text: str  # текст ссылки (бывает пустым)
    section: str | None

    @property
    def key(self) -> str:
        """Ключ источника между версиями: имя файла меняется («…-141.xlsx» → «…-142.xlsx»), текст ссылки — нет."""
        base = self.text or re.sub(r"(-\d+)?\.(xlsx|docx?|pdf)$", "", self.name.lower())
        return f"{self.kind}:{normalize(base)}"

    @property
    def meta(self) -> gp.FileMeta:
        return gp.FileMeta(name=self.name, text=self.text, section=self.section)


def find_sources() -> list[Source]:
    sources, seen = [], set()
    for kind, page in PAGES.items():
        _, html = fetch(page)
        collector = LinkCollector()
        collector.feed(html.decode("utf-8", errors="replace"))
        for text, href, section in collector.links:
            if not href or not href.lower().endswith(FILE_TYPES):
                continue
            url = urljoin(page, href)
            if not allowed_host(url):
                warn(f"ссылка не на guu.ru — пропускаю: {url}")
                continue
            if url in seen:
                continue  # одна ссылка дважды (картинка + текст)
            seen.add(url)
            # у дубля ссылки текст бывает пустым — берём непустой
            text = text or next((t for t, h, _ in collector.links if urljoin(page, h or "") == url and t), "")
            sources.append(Source(kind, url, unquote(url.rsplit("/", 1)[-1]), text, section))
    if not any(s.kind == "schedule" for s in sources):
        raise UpdateError(f"на {PAGES['schedule']} нет ни одной ссылки на файл расписания")
    return sources


def local_sources(folder: Path) -> list[Source]:
    """--local: файлы из папки, текст ссылки и раздел — по имени файла."""
    out = []
    for p in sorted(folder.iterdir()):
        if p.suffix.lower() not in FILE_TYPES:
            continue
        low = p.name.lower()
        kind = "session" if ("сесси" in low) else "schedule"
        section = "аспирантура" if low.startswith("расписание") else ("магистратура" if "магистр" in low else "бакалавриат")
        text = re.sub(r"[-_]", " ", re.sub(r"(-\d+)?\.(xlsx|docx?)$", "", p.name, flags=re.I))
        out.append(Source(kind, p.as_uri(), p.name, normalize(text), section))
    return out


# ---------- файлы ----------

def load_json(path: Path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def dump(data) -> bytes:
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def dump_pretty(data) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=1) + "\n").encode("utf-8")


class Writer:
    """Пишет файл, только если содержимое поменялось (меньше шума в git); считает изменения."""

    def __init__(self) -> None:
        self.changed: list[Path] = []
        self.kept: set[Path] = set()

    def write(self, path: Path, content: bytes) -> None:
        self.kept.add(path)
        if path.exists() and path.read_bytes() == content:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(content)
        os.replace(tmp, path)  # оборванная запись не оставит битый файл
        self.changed.append(path)

    def prune(self, folder: Path) -> None:
        """Удаляет из папки файлы, которые в этот раз не записывались (группы больше нет)."""
        if not folder.exists():
            return
        for p in folder.glob("*.json"):
            if p not in self.kept:
                p.unlink()
                self.changed.append(p)


def stable(path: Path, data: dict) -> dict:
    """updated_at меняем, только если остальное содержимое поменялось — иначе коммит на каждую пересборку."""
    old = load_json(path)
    if old and {**old, "updated_at": None} == {**data, "updated_at": None}:
        return {**data, "updated_at": old["updated_at"]}
    return data


def github_output(**values: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for key, value in values.items():
                # значение приходит в том числе из имени файла на guu.ru: перевод строки
                # позволил бы дописать в $GITHUB_OUTPUT свои ключи
                safe = re.sub(r"[\r\n]+", " ", value)[:200]
                f.write(f"{key}={safe}\n")


# ---------- .doc → .docx ----------

def find_soffice() -> str | None:
    for candidate in (os.environ.get("SOFFICE"), shutil.which("soffice"), shutil.which("libreoffice"),
                      "/Applications/LibreOffice.app/Contents/MacOS/soffice"):
        if candidate and Path(candidate).exists():
            return candidate
    return None


def doc_to_docx(content: bytes, sha: str) -> Path | None:
    """Кэш по SHA-256: LibreOffice нужен, только если этот .doc ещё не переводили."""
    cached = DOC_CACHE / f"{sha}.docx"
    if cached.exists():
        return cached
    soffice = find_soffice()
    if not soffice:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "source.doc"
        src.write_bytes(content)
        proc = subprocess.run(
            [soffice, "--headless", "--norestore", f"-env:UserInstallation=file://{tmp}/profile",
             "--convert-to", "docx", "--outdir", tmp, str(src)],
            capture_output=True, text=True, timeout=180,
        )
        out = Path(tmp) / "source.docx"
        if proc.returncode != 0 or not out.exists():
            raise UpdateError(f"LibreOffice не перевёл .doc в .docx: {proc.stderr.strip()[:300]}")
        DOC_CACHE.mkdir(parents=True, exist_ok=True)
        shutil.copy(out, cached)
    return cached


# ---------- id и имена групп ----------

TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s",
                     "t", "u", "f", "h", "c", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


def slug(text: str) -> str:
    out = "".join(TRANSLIT.get(ch, ch) for ch in text.lower())
    return re.sub(r"[^a-z0-9]+", "-", out).strip("-")


STOP = {"и", "в", "во", "с", "со", "на", "по", "для", "к", "о", "об", "от", "из", "при", "а", "или"}
QUALIFIERS = {"международная программа": "МП", "с применением дот": "ДОТ", "с дот": "ДОТ",
              "на английском языке": "англ.", "г. иваново": "Иваново", "сетевая программа": "СП"}


def acronym(program: str, long: bool = False) -> str:
    """«Международный бизнес (международная программа)» → «МБ(МП)», «Экономика» → «Экономика».
    long — с союзами и предлогами строчными, как в «ИУПСиБК»: чтобы различить «СиПУ» и «СПвУ»."""
    text = program.replace("ё", "е").replace("Ё", "Е")
    quals = re.findall(r"\(([^)]*)\)", text)
    main = re.sub(r"\([^)]*\)", " ", text)
    parts = re.split(r"\s+[-–—]\s+", main)
    main, quals = parts[0], [p for p in parts[1:]] + quals
    all_words = re.findall(r"[A-Za-zА-Яа-я]+(?:-[A-Za-zА-Яа-я]+)*\.?", main)
    words = [w for w in all_words if w.lower() not in STOP]
    if len(words) == 1 and "-" not in words[0]:
        acr = words[0][:1].upper() + words[0][1:]
    else:
        letters = []
        for w in (all_words if long else words):
            if w.lower() in STOP:
                letters.append(w[0].lower())
                continue
            for piece in w.rstrip(".").split("-"):
                letters.append(piece if piece.isupper() and len(piece) <= 3 else piece[:1].upper())
        acr = "".join(letters)[: 8 if long else 6]
    for q in quals:
        qn = normalize(q)
        short = QUALIFIERS.get(qn)
        if not short:
            qw = [w for w in re.findall(r"[А-Яа-яA-Za-z]+", q) if w.lower() not in STOP]
            short = "".join(w[0].upper() for w in qw)[:4] if len(qw) > 1 else (qw[0] if qw else "")
        if short:
            acr += f"({short})"
    return acr


def program_key(program: str) -> str:
    return re.sub(r"[^a-zа-я0-9]", "", program.lower().replace("ё", "е"))


def group_key(info: gp.GroupInfo) -> str:
    return "|".join([info.level, info.form, str(info.course), info.institute, program_key(info.program), info.number])


def base_name(info: gp.GroupInfo, long: bool = False) -> str:
    if info.level == "postgrad":
        code = info.direction.split()[0]
        sub = f" {acronym(info.program, long)}" if info.program != info.direction else ""
        return f"{code}{sub} · асп. {info.course} к."
    name = f"{acronym(info.program, long)} {info.course}-{info.number}"
    if info.level == "master":
        name += " маг."
    elif info.form == "ozfo":
        name += " ОЗФО"
    return name


def assign_ids(infos: list[gp.GroupInfo], registry: dict[str, str]) -> dict[str, str]:
    """key → id. Однажды выданный id не меняется (реестр data/group_ids.json)."""
    taken = set(registry.values())
    for info in infos:
        key = group_key(info)
        if key in registry:
            continue
        name = base_name(info)
        legacy = LEGACY_GROUPS.get(name) if info.level == "bachelor" and info.form == "ofo" else None
        prefix = {"bachelor": "z" if info.form == "ozfo" else "b", "master": "m", "postgrad": "a"}[info.level]
        if info.level == "postgrad":
            base = f"a{info.course}-{slug(info.direction.split()[0])}"
            if info.program != info.direction:
                base += f"-{slug(acronym(info.program))}"
        else:
            base = f"{prefix}{info.course}-{slug(acronym(info.program))}-{info.number}"
        candidate = legacy or base
        if candidate in taken and info.level != "postgrad":
            candidate = f"{prefix}{info.course}-{slug(acronym(info.program, long=True))}-{info.number}"
        if candidate in taken:
            candidate = f"{base}-{slug(info.institute)}"
        if candidate in taken:
            candidate = f"{base}-{hashlib.sha1(key.encode()).hexdigest()[:4]}"
        registry[key] = candidate
        taken.add(candidate)
    return registry


def entry_info(e: dict) -> gp.GroupInfo:
    return gp.GroupInfo(e["level"], e["form"], e["course"], e["institute"], "", e["direction"], e["program"],
                        e["number"], "")


def unique_names(entries: list[dict]) -> None:
    """Одинаковые имена (у разных программ одна аббревиатура): сначала аббревиатура с союзами
    («СиПУ» / «СПвУ»), потом — с институтом, а дальше — с номером."""
    by_name = defaultdict(list)
    for e in entries:
        by_name[e["name"]].append(e)
    for name, same in by_name.items():
        if len(same) < 2:
            continue
        longer = [base_name(entry_info(e), long=True) for e in same]
        if len(set(longer)) == len(same):
            for e, n in zip(same, longer):
                e["name"] = n
        elif len({e["institute"] for e in same}) == len(same):
            for e in same:
                e["name"] = f"{name} · {e['institute']}"
        else:
            for i, e in enumerate(sorted(same, key=lambda e: e["program"]), 1):
                e["name"] = f"{name} ({i})"


# ---------- преподаватели и аудитории ----------

def teacher_id(name: str) -> str:
    return slug(name)


def weeks_mask(weeks: list[int]) -> int:
    mask = 0
    for w in weeks:
        if 1 <= w <= 52:
            mask |= 1 << w
    return mask


ROOM_PREFIX = re.compile(r"^([А-ЯЁ]{1,3})-")
FLOOR_ROOM = re.compile(r"^[А-ЯЁ]{1,3}, \d{1,2} этаж$")  # «ЛК, 6 этаж» — этаж корпуса, не аудитория


def is_lang_block(lesson: dict) -> bool:
    """Пара языкового блока потока (кандидат): иностранный язык без преподавателя или «на этаже»."""
    return (lesson["subject"].lower().startswith("иностранный язык")
            and (not lesson.get("teacher") or bool(FLOOR_ROOM.match(lesson.get("room") or ""))))


# ---------- главное ----------

def session_season(dates: list[str]) -> str | None:
    """«зимняя» — декабрь–февраль, иначе «весенняя» (ГУУ пишет и «весенне-летняя», и «летняя»)."""
    if not dates:
        return None
    return "зимняя" if {int(d[5:7]) for d in dates} & {12, 1, 2} else "весенняя"


def session_page_label(files: list[dict], current_year: str) -> str | None:
    """Что сейчас на странице сессии: «весенняя сессия прошлого года» / «зимняя сессия 2026/27»."""
    fresh = [f for f in files if not f["archive"]]
    if fresh:
        seasons = sorted({f["season"] for f in fresh if f["season"]})
        y1, y2 = current_year.split("/")
        return f"{' и '.join(seasons) or 'текущая'} сессия {y1}/{y2[-2:]}"
    old = [f for f in files if f["year"]]
    if not old:
        return None
    year = Counter(f["year"] for f in old).most_common(1)[0][0]
    seasons = sorted({f["season"] for f in old if f["year"] == year and f["season"]})
    prev = f"{int(current_year[:4]) - 1}/{current_year[:4]}"
    when = "прошлого года" if year == prev else year
    return f"{' и '.join(seasons) or ''} сессия {when}".strip()


def academic_year_now() -> str:
    y = SEMESTER_START.year if SEMESTER_START.month >= 8 else SEMESTER_START.year - 1
    return f"{y}/{y + 1}"


def active_session_status(status: dict | None, today: str) -> bool:
    """True, если в session_status.json сохранена ещё не прошедшая (активная) сессия."""
    if not isinstance(status, dict) or not status.get("groups"):
        return False
    for f in status.get("files") or []:
        if (
            isinstance(f, dict)
            and not f.get("archive")
            and isinstance(f.get("dates"), list)
            and len(f["dates"]) >= 2
            and str(f["dates"][-1]) >= today
        ):
            return True
    return False


def build(sources: list[Source], contents: dict[str, bytes], state: dict, force: bool) -> tuple[bool, str, bool, list[str]]:
    """Возвращает (что-то поменялось, сообщение для коммита, нужен LibreOffice, группы с изменившимися парами)."""
    now = datetime.now(MSK).isoformat(timespec="seconds")
    registry = load_json(IDS_FILE, {})
    prev_groups = {g["id"]: g for g in (load_json(OUT / "groups.json", {}) or {}).get("groups", [])}
    report = {"generated_at": now, "files": [], "sheets": [], "unrecognized": [], "warnings": [], "duplicates": []}
    alerts: list[dict] = []
    need_soffice = False

    def alert(text: str, source: Source | None = None) -> None:
        aid = hashlib.sha1(f"{source.key if source else ''}|{text}".encode()).hexdigest()[:12]
        alerts.append({"id": aid, "at": now, "text": text})
        warn(text)

    # 1. разбор каждого файла
    parsed: dict[str, list[gp.ParsedGroup]] = {}
    sessions: dict[str, list[gp.SessionGroup]] = {}
    file_modified: dict[str, str] = {}
    new_state = {"files": {}}
    for src in sources:
        content = contents.get(src.url)
        prev = state.get("files", {}).get(src.key, {})
        entry = {"key": src.key, "kind": src.kind, "name": src.name, "text": src.text, "section": src.section,
                 "url": src.url, "sha256": None, "status": "ok", "groups": 0, "lessons": 0,
                 "prev_groups": prev.get("groups")}
        report["files"].append(entry)
        if content is None:
            entry["status"] = "error"
            entry["note"] = "не скачался"  # тревога — в track_downloads, с 3-й неудачи подряд
            new_state["files"][src.key] = prev
            continue
        sha = hashlib.sha256(content).hexdigest()
        entry["sha256"] = sha
        rep = gp.Report()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                suffix = Path(src.name).suffix.lower()
                path = Path(tmp) / f"source{suffix}"
                path.write_bytes(content)
                if suffix == ".doc":
                    if not content.startswith(b"\xd0\xcf\x11\xe0"):
                        raise UpdateError("по ссылке не .doc")
                    converted = doc_to_docx(content, sha)
                    if not converted:
                        need_soffice = True
                        entry["status"] = "kept"
                        entry["note"] = "нужен LibreOffice для .doc — оставлены прошлые данные"
                        warn(f"{src.name}: {entry['note']}")
                        new_state["files"][src.key] = prev
                        continue
                    path = converted
                elif not content.startswith(b"PK"):
                    raise UpdateError(f"по ссылке не {suffix} ({len(content)} байт)")
                else:
                    check_zip(path)
                    try:
                        import openpyxl
                        if suffix == ".xlsx":
                            props = openpyxl.load_workbook(path, read_only=True).properties
                            if props.modified:
                                file_modified[src.key] = props.modified.isoformat()
                    except Exception:  # noqa: BLE001 — дата изменения только для выбора из дублей
                        pass
                if src.kind == "schedule":
                    groups = gp.parse_schedule_file(path, src.meta, rep)
                    parsed[src.key] = groups
                    entry["groups"] = len(groups)
                    entry["lessons"] = sum(len(g.lessons) for g in groups)
                else:
                    sgs = gp.parse_session_file(path, src.meta, rep)
                    sessions[src.key] = sgs
                    entry["groups"] = len(sgs)
                    entry["lessons"] = sum(len(g.items) for g in sgs)
        except Exception as e:  # noqa: BLE001 — один битый файл не должен ронять остальные
            entry["status"] = "error"
            entry["note"] = f"{type(e).__name__}: {e}"
            alert(f"Не разобрал файл ГУУ {src.name}: {e}", src)
            new_state["files"][src.key] = prev
            continue
        report["sheets"] += rep.sheets
        report["unrecognized"] += rep.unrecognized
        report["warnings"] += rep.warnings
        new_state["files"][src.key] = {"name": src.name, "sha256": sha, "groups": entry["groups"],
                                       "lessons": entry["lessons"],
                                       "parsed_at": prev.get("parsed_at", now) if prev.get("sha256") == sha else now}

        # 2. защита от поломки: групп стало заметно меньше
        prev_count = prev.get("groups")
        if src.kind == "schedule" and prev_count and entry["groups"] < prev_count * (1 - MAX_DROP):
            entry["status"] = "rejected"
            entry["note"] = f"групп {entry['groups']} вместо {prev_count} — файл не опубликован"
            alert(f"⚠️ {src.name}: групп стало {entry['groups']} вместо {prev_count} (−"
                  f"{round(100 - 100 * entry['groups'] / prev_count)}%). Файл не опубликован, "
                  f"показываем прошлое расписание этих групп. Проверьте файл на guu.ru.", src)
            parsed.pop(src.key, None)
            new_state["files"][src.key] = prev

    # 3. группы: ключ, дубли (одна группа в двух файлах — берём более свежий файл)
    def source_rank(key: str) -> tuple:
        src = next(s for s in sources if s.key == key)
        return (bool(src.text), file_modified.get(key, ""))

    chosen: dict[str, tuple[str, gp.ParsedGroup]] = {}
    for key in sorted(parsed, key=source_rank, reverse=True):
        for g in parsed[key]:
            k = group_key(g.info)
            if k in chosen:
                report["duplicates"].append({"group": k, "kept": chosen[k][1].info.where, "dropped": g.info.where})
                continue
            chosen[k] = (key, g)

    # МБ(МП) 1-1/1-2 — без пар не публикуем их файл
    for name, legacy_id in LEGACY_GROUPS.items():
        found = [(k, sk, g) for k, (sk, g) in chosen.items() if base_name(g.info) == name and g.info.institute == "ИУПСиБК"]
        if not found or len(found[0][2].lessons) < MIN_LESSONS:
            src_key = found[0][1] if found else next((s.key for s in sources if s.kind == "schedule" and s.meta.course == 1
                                                       and s.meta.level == "bachelor" and s.meta.form == "ofo"), None)
            count = len(found[0][2].lessons) if found else 0
            alert(f"⚠️ У {name} в новом файле {count} пар (нужно ≥ {MIN_LESSONS}) — похоже, поменялась структура "
                  f"таблицы. Файл 1 курса не опубликован, показываем прошлое расписание.")
            if src_key in parsed:
                for k in [k for k, (sk, _) in chosen.items() if sk == src_key]:
                    chosen.pop(k)
                parsed.pop(src_key)
                for f in report["files"]:
                    if f["key"] == src_key:
                        f["status"] = "rejected"
                        f["note"] = f"у {name} {count} пар — файл не опубликован"
                new_state["files"][src_key] = state.get("files", {}).get(src_key, {})

    assign_ids([g.info for _, g in chosen.values()], registry)

    # 4. записи групп; у отклонённых файлов — прошлые группы как были
    writer = Writer()
    entries: list[dict] = []
    group_lessons: dict[str, list[dict]] = {}
    group_grid: dict[str, dict] = {}
    rejected_keys = {f["key"] for f in report["files"] if f["status"] in ("rejected", "error", "kept") and f["kind"] == "schedule"}
    for k, (src_key, g) in chosen.items():
        gid = registry[k]
        src = next(s for s in sources if s.key == src_key)
        info = g.info
        entries.append({"id": gid, "name": base_name(info), "level": info.level, "form": info.form,
                        "course": info.course, "institute": info.institute, "direction": info.direction,
                        "program": info.program, "number": info.number, "source": src_key,
                        "source_file": src.name, "lessons": len(g.lessons)})
        group_lessons[gid] = sorted(g.lessons, key=lambda l: (l["weekday"], l["start"], l["subject"]))
        group_grid[gid] = {str(wd): slots for wd, slots in sorted(g.grid.items())}
    for gid, prev in prev_groups.items():
        if prev.get("source") in rejected_keys and gid not in group_lessons:
            old = load_json(OUT / "schedule" / f"{gid}.json")
            if old:
                entries.append({k: v for k, v in prev.items() if k not in ("name", "session")})
                group_lessons[gid] = old["lessons"]
                group_grid[gid] = old.get("grid", {})
    for e in entries:
        e["name"] = base_name(entry_info(e))
    unique_names(entries)
    # имена МБ(МП) 1-1/1-2 закреплены — у них всё как раньше
    for e in entries:
        for name, legacy_id in LEGACY_GROUPS.items():
            if e["id"] == legacy_id:
                e["name"] = name
    entries.sort(key=lambda e: (e["level"] != "bachelor", e["level"], e["form"], e["course"], e["institute"], e["name"]))
    names = {e["id"]: e["name"] for e in entries}

    # 5. сессия — только текущего учебного года: все даты экзаменов и зачётов не раньше начала семестра.
    #    Прошлогодние файлы ГУУ держит на странице до новых — это архив: их группы уже на следующем курсе,
    #    а по совпадению имени («МБ(МП) 1-1») новая группа получила бы сессию чужого потока.
    current_year = academic_year_now()
    semester_start = SEMESTER_START.isoformat()
    prev_session_status = load_json(OUT / "session_status.json", {}) or {}
    today_iso = datetime.now(MSK).date().isoformat()
    keep_prev_session = not any(s.kind == "session" for s in sources) and active_session_status(prev_session_status, today_iso)
    by_key = {group_key(entry_info(e)): e["id"] for e in entries}
    session_out: dict[str, dict] = {}
    existing_sessions: set[str] = set()
    session_skipped = Counter()
    file_info: dict[str, dict] = {}
    if keep_prev_session:
        existing_session_paths = sorted((OUT / "session").glob("*.json")) if (OUT / "session").exists() else []
        existing_sessions = {p.stem for p in existing_session_paths}
        for p in existing_session_paths:
            writer.kept.add(p)
        for e in entries:
            e["session"] = e["id"] in existing_sessions
        note_text = "На guu.ru/student/session/ нет файлов сессии — оставлена последняя сохранённая копия."
        report["warnings"].append(note_text)
        alert(note_text)
    else:
        for src_key, sgs in sessions.items():
            dates = sorted(i["date"] for sg in sgs for i in sg.items)
            years = Counter(sg.academic_year for sg in sgs)
            info = file_info[src_key] = {"year": years.most_common(1)[0][0] if years else None,
                                         "dates": [dates[0], dates[-1]] if dates else None,
                                         "season": session_season(dates), "published": 0}
            for sg in sgs:
                first = min((i["date"] for i in sg.items), default=None)
                if sg.academic_year != current_year or not first or first < semester_start:
                    session_skipped[sg.academic_year] += 1
                    continue
                gid = by_key.get(group_key(sg.info))
                if not gid:
                    report["warnings"].append(f"сессия: нет такой группы в расписании — {sg.info.where}")
                    continue
                current = session_out.setdefault(gid, {"id": gid, "name": names[gid], "title": sg.title, "items": []})
                current["items"] += sg.items
                info["published"] += 1
        if session_skipped:
            report["warnings"].append(
                "сессия прошлого учебного года — архив, группам не показывается (её группы уже на следующем курсе): "
                + ", ".join(f"{y} — {n} групп" for y, n in sorted(session_skipped.items())))
        for e in entries:
            e["session"] = e["id"] in session_out
        for entry in report["files"]:
            if entry["key"] in file_info:
                info = file_info[entry["key"]]
                entry.update({"year": info["year"], "dates": info["dates"], "season": info["season"],
                              "archive": info["published"] == 0})
                if new_state["files"].get(entry["key"]):  # архив сессии — без тревог, даже если не скачается
                    new_state["files"][entry["key"]]["archive"] = entry["archive"]

    # 5б. языковой блок потока: «Иностранный язык…» без преподавателя или с местом «ЛК, 6 этаж» стоит одинаково
    #     у многих групп в нескольких окнах, а студент ходит только в одно (подгруппа по уровню). Такие пары
    #     помечаем stream — приложение подписывает «у тебя может быть другое время» (скрыть — «Это не моя пара»)
    lang_slots: dict[tuple, set] = defaultdict(set)
    for gid, lessons in group_lessons.items():
        for l in lessons:
            if is_lang_block(l):
                lang_slots[(l["weekday"], l["start"], l["subject"].lower())].add(gid)
    for gid, lessons in group_lessons.items():
        for l in lessons:
            l.pop("stream", None)
            if is_lang_block(l) and len(lang_slots[(l["weekday"], l["start"], l["subject"].lower())]) >= 2:
                l["stream"] = True
    report["lang_blocks"] = {"lessons": sum(1 for ls in group_lessons.values() for l in ls if l.get("stream")),
                             "groups": sum(1 for ls in group_lessons.values() if any(l.get("stream") for l in ls))}

    # 6. файлы групп: updated_at меняется, только если пары группы поменялись
    changed_groups = []
    for e in entries:
        gid = e["id"]
        path = OUT / "schedule" / f"{gid}.json"
        old = load_json(path)
        lessons = group_lessons[gid]
        same = old and old.get("lessons") == lessons and old.get("grid") == group_grid[gid]
        if not same:
            changed_groups.append(gid)
        body = {"id": gid, "name": e["name"], "updated_at": old["updated_at"] if same else now,
                "semester_start": SEMESTER_START.isoformat(), "source_file": e.get("source_file"),
                "grid": group_grid[gid], "lessons": lessons}
        e["updated_at"] = body["updated_at"]
        writer.write(path, dump(body))
    writer.prune(OUT / "schedule")

    # 6б. учебный график (shared/calendar-core.ts): первая и последняя пара курса по файлам расписания —
    #     «учёба до …» в «Другое → Учебный график» и у бота; последняя — у 90% групп (одна поздняя пара
    #     не растягивает семестр всем). Остальные периоды — шаблон и правки владельца в админке.
    spans: dict[str, list[tuple[date, date]]] = defaultdict(list)
    for e in entries:
        days = [SEMESTER_START + timedelta(days=(w - 1) * 7 + l["weekday"]) for l in group_lessons[e["id"]] for w in l["weeks"]]
        if days:
            spans[f"{e['level']}|{e['form']}|{e['course']}"].append((min(days), max(days)))
    study = {}
    for key, items in sorted(spans.items()):
        lasts = sorted(last for _, last in items)
        study[key] = {"first": min(first for first, _ in items).isoformat(),
                      "last": lasts[int(0.9 * (len(lasts) - 1))].isoformat(), "groups": len(items)}
    calendar = {"updated_at": now, "year": current_year, "semester_start": semester_start, "study": study}
    writer.write(OUT / "calendar.json", dump(stable(OUT / "calendar.json", calendar)))

    if not keep_prev_session:
        for gid, body in session_out.items():
            body["items"].sort(key=lambda i: (i["date"], i["start"] or ""))
            writer.write(OUT / "session" / f"{gid}.json", dump(body))
        writer.prune(OUT / "session")

    # 7. преподаватели и аудитории
    teachers: dict[str, dict] = {}
    rooms: dict[str, list] = defaultdict(list)
    for e in entries:
        gid = e["id"]
        for l in group_lessons[gid]:
            for t in l.get("teachers") or ([l["teacher"]] if l.get("teacher") else []):
                tid = teacher_id(t)
                rec = teachers.setdefault(tid, {"id": tid, "name": t, "subjects": set(), "groups": set(), "lessons": []})
                rec["subjects"].add(l["subject"])
                rec["groups"].add(gid)
                slots = group_grid[gid].get(str(l["weekday"]), [])
                pair = next((i + 1 for i, slot in enumerate(slots) if slot.startswith(l["start"])), None)
                rec["lessons"].append({**{k: v for k, v in l.items() if k != "teachers"}, "group": gid,
                                       "group_name": e["name"], "pair": pair})
            # «ЛК, 6 этаж» — не аудитория: в «Свободных аудиториях» ей не место
            if l.get("room") and not FLOOR_ROOM.match(l["room"]):
                rooms[l["room"]].append((l["weekday"], l["start"], l["end"], weeks_mask(l["weeks"])))
    # история по семестрам (ключ — начало семестра): кто у каких групп вёл пары. Хранятся текущий и прошлый;
    # преподаватель только прошлого семестра остаётся в списке (без пар) — о нём тоже можно оставить отзыв
    history = load_json(HISTORY_FILE, {})
    current_key = SEMESTER_START.isoformat()
    history[current_key] = {tid: {"name": rec["name"], "subjects": sorted(rec["subjects"]), "groups": sorted(rec["groups"])}
                            for tid, rec in sorted(teachers.items())}
    history = {k: history[k] for k in sorted(history)[-2:]}
    past = next((history[k] for k in sorted(history, reverse=True) if k < current_key), {})
    for tid, old in past.items():
        teachers.setdefault(tid, {"id": tid, "name": old["name"], "subjects": set(old["subjects"]), "groups": set(), "lessons": []})
    index = []
    for tid, rec in sorted(teachers.items(), key=lambda kv: kv[1]["name"]):
        # одна и та же пара у потока из нескольких групп — одной строкой со списком групп
        merged: dict[tuple, dict] = {}
        for l in rec["lessons"]:
            key = (l["weekday"], l["start"], l["end"], l["subject"], l["kind"], tuple(l["weeks"]), l.get("room"), l["pair"])
            if key in merged:
                merged[key]["groups"].append(l["group"])
                merged[key]["group_names"].append(l["group_name"])
            else:
                merged[key] = {k: v for k, v in l.items() if k not in ("group", "group_name", "teacher")}
                merged[key]["groups"] = [l["group"]]
                merged[key]["group_names"] = [l["group_name"]]
        lessons = sorted(merged.values(), key=lambda l: (l["weekday"], l["start"]))
        body = {"id": tid, "name": rec["name"], "semester_start": SEMESTER_START.isoformat(), "lessons": lessons}
        item = {"id": tid, "name": rec["name"], "subjects": sorted(rec["subjects"]),
                "groups": sorted(rec["groups"]), "lessons": len(lessons)}
        past_groups = past.get(tid, {}).get("groups")
        if past_groups:
            body["past_groups"] = item["past_groups"] = past_groups
        writer.write(OUT / "teachers" / f"{tid}.json", dump(body))
        index.append(item)
    writer.prune(OUT / "teachers")
    writer.write(OUT / "teachers.json", dump(stable(OUT / "teachers.json", {"updated_at": now, "teachers": index})))

    room_out = {}
    for room, busy in sorted(rooms.items()):
        slots: dict[tuple, int] = defaultdict(int)
        for wd, s, e2, mask in busy:
            slots[(wd, s, e2)] |= mask
        prefix = ROOM_PREFIX.match(room)
        room_out[room] = {"building": prefix.group(1) if prefix else room,
                          "busy": [[wd, s, e2, mask] for (wd, s, e2), mask in sorted(slots.items())]}
    writer.write(OUT / "rooms.json", dump(stable(OUT / "rooms.json", {
        "updated_at": now, "semester_start": SEMESTER_START.isoformat(),
        "note": "weeks — битовая маска: бит N = N-я неделя", "rooms": room_out})))

    # 8. groups.json, отчёт, тревоги
    institutes = {short: full for short, full, _ in gp.INSTITUTES}
    institutes["Аспирантура"] = "Аспирантура"
    groups_json = {"updated_at": now, "semester_start": SEMESTER_START.isoformat(),
                   "institutes": institutes,
                   "groups": entries}
    # updated_at в groups.json меняется только вместе с данными — иначе коммит каждый час
    writer.write(OUT / "groups.json", dump(stable(OUT / "groups.json", groups_json)))

    # что сейчас на странице сессии guu.ru — подпись в «Документах» и рассылка ботом (session.ts)
    if keep_prev_session:
        session_status = {**prev_session_status, "groups": sorted(existing_sessions), "removed_from_site": True}
        writer.write(OUT / "session_status.json", dump(session_status))
    else:
        session_files = [{"name": e["name"], "url": e["url"], "year": e.get("year"), "season": e.get("season"),
                          "dates": e.get("dates"), "archive": e.get("archive", True)}
                         for e in report["files"] if e["kind"] == "session" and e["status"] == "ok"]
        session_status = {"updated_at": now, "current_year": current_year, "semester_start": semester_start,
                          "groups": sorted(session_out), "files": session_files,
                          "page": session_page_label(session_files, current_year)}
        writer.write(OUT / "session_status.json", dump(stable(OUT / "session_status.json", session_status)))

    summary = Counter((e["level"], e["form"], e["course"]) for e in entries)
    level_names = {"bachelor": "бакалавриат", "master": "магистратура", "postgrad": "аспирантура"}
    report["summary"] = {
        "groups": len(entries),
        "teachers": len(index),
        "rooms": len(room_out),
        "sessions": len(existing_sessions) if keep_prev_session else len(session_out),
        "by_level": [{"level": level_names[l], "form": "ОЗФО" if f == "ozfo" else "ОФО", "course": c, "groups": n}
                     for (l, f, c), n in sorted(summary.items())],
    }
    data_changed = bool(writer.changed)
    if data_changed or not (OUT / "parse_report.json").exists():
        writer.write(OUT / "parse_report.json", dump_pretty(report))
    # 8б. английская версия (этап 11): все предметы — public/data/subjects.json (админ-панель → «Переводы»);
    #     предметов нет в data/i18n/subjects.en.json — тревога владельцу (тот же набор — та же тревога, бот не повторит)
    all_subjects = {l["subject"] for ls in group_lessons.values() for l in ls if l["subject"].strip()}
    all_subjects |= override_subjects()  # пары из ручных правок (overrides.json, замены четвергов) — тоже на экране
    all_subjects = sorted(all_subjects, key=str.lower)
    dictionary = load_json(I18N_SUBJECTS, {}) or {}
    untranslated = [x for x in all_subjects if x not in dictionary]
    writer.write(OUT / "subjects.json", dump(stable(OUT / "subjects.json", {
        "updated_at": now, "subjects": all_subjects, "untranslated": untranslated})))
    if untranslated:
        alert(f"Предметы без английского перевода ({len(untranslated)}): " + "; ".join(untranslated[:15])
              + ("…" if len(untranslated) > 15 else "") + ". Перевести — админ-панель → «Переводы».")

    old_alerts = (load_json(OUT / "alerts.json", {}) or {}).get("alerts", [])
    keep = {a["id"]: a for a in old_alerts}
    alerts_now = [keep.get(a["id"], a) for a in alerts]  # та же тревога — то же время, бот не повторит
    # тревоги Make.Events (update_events) и «не скачался» (track_downloads) — свои, их не трогаем
    alerts_now += [a for a in old_alerts if a["id"].startswith(("events-", "download-"))]
    writer.write(OUT / "alerts.json", dump({"alerts": alerts_now}))

    # 9. schedule.json для старых версий приложения: МБ(МП) 1-1 и 1-2 в прежнем формате
    legacy_lessons = []
    for name, gid in LEGACY_GROUPS.items():
        for l in group_lessons.get(gid, []):
            legacy_lessons.append({"group": name, "weekday": l["weekday"], "start": l["start"], "end": l["end"],
                                   "subject": l["subject"], "kind": l["kind"], "weeks": l["weeks"],
                                   "teacher": l["teacher"], "room": l["room"]})
    def legacy_order(l: dict) -> tuple:
        return (l["group"], l["weekday"], l["start"], l["subject"], l["kind"] or "", tuple(l["weeks"]),
                l["teacher"] or "", l["room"] or "")

    legacy_lessons.sort(key=legacy_order)
    current_legacy = load_json(LEGACY_FILE)
    if legacy_lessons and (not current_legacy or sorted(current_legacy["lessons"], key=legacy_order) != legacy_lessons):
        first_course = next((f for f in report["files"] if f["kind"] == "schedule" and f["status"] == "ok"
                             and any(e["id"] in LEGACY_GROUPS.values() and e.get("source") == f["key"] for e in entries)), None)
        writer.write(LEGACY_FILE, dump_pretty({
            "updated_at": now,
            "source_file": first_course["name"] if first_course else (current_legacy or {}).get("source_file"),
            "source_sha256": first_course["sha256"] if first_course else (current_legacy or {}).get("source_sha256"),
            "semester_start": SEMESTER_START.isoformat(),
            "groups": list(LEGACY_GROUPS),
            "lessons": legacy_lessons,
        }))
        check_overrides(legacy_lessons)

    # служебное: реестр id, SHA файлов, кэш .docx только для текущих .doc
    IDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    writer.write(IDS_FILE, dump_pretty(dict(sorted(registry.items()))))
    writer.write(HISTORY_FILE, dump_pretty(history))
    writer.write(STATE_FILE, dump_pretty(new_state))
    live = {f["sha256"] for f in report["files"] if f.get("sha256")}
    if DOC_CACHE.exists():
        for p in DOC_CACHE.glob("*.docx"):
            if p.stem not in live:
                p.unlink()
                writer.changed.append(p)

    print_summary(report, changed_groups)
    changed = any(p.parent != ROOT / "data" for p in writer.changed if p.name not in ("alerts.json",)) or bool(changed_groups)
    message = (f"Расписание ГУУ: изменились пары у {len(changed_groups)} групп" if changed_groups
               else "Расписание ГУУ: служебные данные")
    return bool(writer.changed), message, need_soffice, changed_groups


def print_summary(report: dict, changed_groups: list[str]) -> None:
    s = report["summary"]
    print(f"\nГрупп: {s['groups']}, преподавателей: {s['teachers']}, аудиторий: {s['rooms']}, сессий: {s['sessions']}")
    for row in s["by_level"]:
        print(f"  {row['level']} {row['form']} {row['course']} курс — {row['groups']}")
    print(f"Изменились пары у групп: {len(changed_groups)}")
    for f in report["files"]:
        mark = {"ok": "✓", "rejected": "✖", "error": "✖", "kept": "…"}[f["status"]]
        print(f"  {mark} {f['name']}: групп {f['groups']}{(' — ' + f['note']) if f.get('note') else ''}")
    if report["unrecognized"]:
        print(f"Нераспознанных ячеек: {len(report['unrecognized'])} (см. parse_report.json)")
    if report["warnings"]:
        print(f"Где парсер не уверен: {len(report['warnings'])} (см. parse_report.json)")


def override_weeks(spec) -> set[int]:
    return set(spec) if isinstance(spec, list) else set(parse_weeks(str(spec)))


def check_overrides(lessons: list[dict]) -> None:
    """Ручные правки МБ привязаны к файлу ГУУ: если файл поменялся, они могут устареть."""
    if not OVERRIDES_FILE.exists():
        return
    overrides = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))

    def hits(rule: dict, lesson: dict) -> bool:
        return (lesson["group"] == rule["group"] and lesson["weekday"] == rule["weekday"]
                and lesson["start"] == rule["start"]
                and (not rule.get("subject") or lesson["subject"] == rule["subject"]))

    for rule in overrides.get("remove", []):
        if not any(hits(rule, lesson) for lesson in lessons):
            warn(f"overrides.json: remove «{rule.get('subject', '')}» {rule['group']}, "
                 f"{WEEKDAYS[rule['weekday']].lower()} {rule['start']} — такой пары в файле ГУУ больше нет")
    for rule in overrides.get("add", []):
        weeks = override_weeks(rule["weeks"])
        for lesson in lessons:
            if hits({**rule, "subject": None}, lesson) and weeks & set(lesson["weeks"]):
                warn(f"overrides.json: add «{rule['subject']}» {rule['group']}, "
                     f"{WEEKDAYS[rule['weekday']].lower()} {rule['start']} пересекается с «{lesson['subject']}» "
                     f"из файла ГУУ — возможно, правка уже не нужна")
                break


STATUS_FILE = OUT / "status.json"
CHANGES_FILE = OUT / "changes.json"


def write_status(sources: list[Source]) -> bool:
    """Успешная проверка guu.ru (страницы и все файлы скачаны): время — для «Обновлено …» в приложении и для
    тревог воркера (3 часа без успешной проверки; новый файл на guu.ru, не опубликованный за 2 часа)."""
    now = datetime.now(MSK).isoformat(timespec="seconds")
    body = {"checked_at": now, "via": VIA["mode"], "files": sorted({s.name for s in sources})}
    writer = Writer()
    writer.write(STATUS_FILE, dump(body))
    return bool(writer.changed)


def write_changes(changed_groups: list[str], sources: list[Source]) -> None:
    """Каким группам обновились пары в этой публикации — воркер разошлёт им «🔄 Расписание обновилось» (changes.ts)."""
    now = datetime.now(MSK).isoformat(timespec="seconds")
    files = sorted({s.name for s in sources})
    pid = hashlib.sha1(f"{now}|{','.join(sorted(changed_groups))}".encode()).hexdigest()[:12]
    Writer().write(CHANGES_FILE, dump({"id": pid, "at": now, "groups": sorted(changed_groups), "files": files}))


DOWNLOAD_ALERT_AFTER = 3  # неудачных скачиваний подряд (~полтора часа) — тогда тревога владельцу


def track_downloads(sources: list[Source], contents: dict[str, bytes], state: dict) -> bool:
    """Счётчик неудачных скачиваний подряд у каждого файла (data/state.json, поле failures): скачался — обнуляем.
    Тревога «Файл ГУУ не скачался» — с 3-й неудачи подряд (guu.ru ночью бывает недоступен), раньше — только warn;
    сессия прошлого учебного года (архив) — только warn. Скачался снова — тревога уходит из alerts.json.
    Возвращает, поменялся ли state."""
    files = state.setdefault("files", {})
    archived = {f["name"] for f in (load_json(OUT / "session_status.json", {}) or {}).get("files", []) if f.get("archive")}
    alerts, changed = [], False
    for src in sources:
        entry = files.get(src.key) or {}
        if src.url in contents:
            if entry.pop("failures", None):
                changed = True
            continue
        n = entry.get("failures", 0) + 1
        files[src.key] = {**entry, "failures": n}
        changed = True
        archive = src.kind == "session" and entry.get("archive", src.name in archived)
        if archive:
            warn(f"Файл ГУУ не скачался: {src.name} — сессия прошлого года (архив), без тревоги")
        elif n < DOWNLOAD_ALERT_AFTER:
            warn(f"Файл ГУУ не скачался: {src.name} — {n}-я неудача подряд, тревога с {DOWNLOAD_ALERT_AFTER}-й")
        else:
            aid = "download-" + hashlib.sha1(src.key.encode()).hexdigest()[:10]
            alerts.append({"id": aid, "at": datetime.now(MSK).isoformat(timespec="seconds"),
                           "text": f"Файл ГУУ не скачался: {src.name} (неудачных проверок подряд: {n})"})
            warn(alerts[-1]["text"])
    # тревоги «не скачался» старого вида (до счётчика) — убираем, дальше их ведёт только этот счётчик
    data = load_json(OUT / "alerts.json", {}) or {}
    kept = [a for a in data.get("alerts", []) if a["id"].startswith("download-") or not a["text"].startswith("Файл ГУУ не скачался:")]
    if len(kept) != len(data.get("alerts", [])):
        Writer().write(OUT / "alerts.json", dump({"alerts": kept}))
    write_alerts("download-", alerts)
    return changed


def update(force: bool, local: Path | None) -> tuple[bool, str, bool]:
    events_changed = False
    if not local:
        update_kug(force)
        events_changed = update_events()
    state = load_json(STATE_FILE, {"files": {}})
    sources = local_sources(local) if local else find_sources()
    contents: dict[str, bytes] = {}
    for src in sources:
        try:
            contents[src.url] = Path(unquote(src.url[7:])).read_bytes() if local else fetch(src.url)[1]
        except UpdateError as e:
            warn(str(e))
    print(f"Файлов: {len(sources)} (скачано {len(contents)}{', через запасной путь' if VIA['mode'] == 'relay' else ''})")
    complete = not local and len(contents) == len(sources)
    shas = {s.key: hashlib.sha256(contents[s.url]).hexdigest() for s in sources if s.url in contents}
    # записи только со счётчиком неудач (файл ни разу не скачался) — не «старый файл»
    old = {k: v.get("sha256") for k, v in state.get("files", {}).items() if set(v) != {"failures"}}
    state_changed = False if local else track_downloads(sources, contents, state)
    if not force and shas == {k: old.get(k) for k in shas} and set(old) == set(shas) and (OUT / "groups.json").exists():
        print("Ни один файл не изменился — расписание то же.")
        if state_changed:  # обнулили или завели счётчики неудач — build() не запускался, пишем сами
            Writer().write(STATE_FILE, dump_pretty(state))
        if complete:
            write_status(sources)
        return True, "Проверка guu.ru: расписание то же" + (", мероприятия обновились" if events_changed else ""), False
    for key, sha in shas.items():
        if old.get(key) != sha:
            print(f"  изменился: {key}")
    changed, message, need_soffice, changed_groups = build(sources, contents, state, force)
    if changed_groups and not local:
        write_changes(changed_groups, sources)
    if complete and not need_soffice:
        write_status(sources)
    return True if complete else changed, message, need_soffice


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--force", action="store_true", help="пересобрать, даже если файлы не изменились")
    ap.add_argument("--local", type=Path, help="взять файлы из папки, а не с guu.ru")
    args = ap.parse_args()
    try:
        changed, message, need_soffice = update(args.force, args.local)
    except SiteUnavailable as e:
        # сайт ГУУ временами не отвечает раннерам GitHub — ничего не меняем, через час попробуем снова
        print(f"⚠ guu.ru недоступен, пропускаю: {e}", file=sys.stderr)
        annotate("warning", f"guu.ru недоступен, обновление пропущено: {e}")
        github_output(changed="false", need_soffice="false")
        return 0
    except UpdateError as e:
        print(f"✖ {e}", file=sys.stderr)
        annotate("error", str(e))
        github_output(changed="false", need_soffice="false")
        return 1
    github_output(changed=str(changed).lower(), message=message or "Расписание ГУУ",
                  need_soffice=str(need_soffice).lower())
    return 0


if __name__ == "__main__":
    sys.exit(main())
