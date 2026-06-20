"""Навык Яндекс.Алисы: читает посты публичных Telegram-каналов.

Возможности:
- несколько каналов с русскими алиасами (переключение голосом);
- режим «последние новости» с фоновой пагинацией (можно слушать очень долго);
- режим «по дате»: назвать дату — навык соберёт посты за этот день и отдаёт по порядку;
- память о прочитанном (в session_state + резерв в памяти сервера);
- чистка текста и интонационные паузы под озвучку.

Запуск: uvicorn main:app --host 0.0.0.0 --port 8000
"""
import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI
from pydantic import BaseModel, Field

from config import settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("alice-tg-news")

ALICE_RESPONSE_CHAR_LIMIT = 1024
ELLIPSIS = "…"
MSK = timezone(timedelta(hours=3))

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# Регэкспы для очистки текста под озвучку
_URL_RE = re.compile(r"https?://\S+|www\.\S+|t\.me/\S+")
_DROP_CHARS_RE = re.compile(r"[°º]")   # Алиса зачитывает ° как «градусы»
_SENT_END = ".!?…"
_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U0000FE00-\U0000FE0F"
    "\U00002190-\U000021FF"
    "\U00002B00-\U00002BFF"
    "\U0000200D\U0000FE0F\U000020E3"
    "]+",
    flags=re.UNICODE,
)

GEN_MONTHS = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля", 5: "мая", 6: "июня",
    7: "июля", 8: "августа", 9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}
_MONTH_STEMS = [
    ("янв", 1), ("фев", 2), ("март", 3), ("мар", 3), ("апр", 4), ("мая", 5), ("май", 5),
    ("июн", 6), ("июл", 7), ("авг", 8), ("сен", 9), ("окт", 10), ("ноя", 11), ("дек", 12),
]


@dataclass
class Post:
    id: int            # telegram message id — стабильный, монотонный
    dt: datetime       # время поста в МСК
    text: str          # очищенный текст


# --------------------------------------------------------------------------- #
# Очистка текста под TTS
# --------------------------------------------------------------------------- #
def _clean_line(line: str) -> str:
    line = re.sub(r"[ \t]+", " ", line)
    line = re.sub(r"[—–-]\s*([.,!?…:;])", r"\1", line)
    line = re.sub(r"([:;,—–-])\s*([.!?…])", r"\2", line)
    line = re.sub(r"([.,!?…:;])\s*\1+", r"\1", line)
    line = re.sub(r"\s+([.,!?…:;])", r"\1", line)
    line = re.sub(r"[\s—–:;,-]+$", "", line).strip()
    if not line:
        return ""
    if line[-1] not in _SENT_END:
        line += "."
    return line


def clean_text(raw: str) -> str:
    text = _URL_RE.sub("", raw)
    text = text.replace("#", " ")
    text = _EMOJI_RE.sub("", text)
    text = _DROP_CHARS_RE.sub("", text)
    lines = [_clean_line(line) for line in text.split("\n")]
    return "\n".join(line for line in lines if line).strip()


# --------------------------------------------------------------------------- #
# Парсинг страницы t.me/s/<channel>
# --------------------------------------------------------------------------- #
def _extract_dt(container) -> datetime:
    node = container.select_one("a.tgme_widget_message_date time[datetime]") \
        or container.select_one("time[datetime]")
    if node and node.get("datetime"):
        try:
            dt = datetime.fromisoformat(node["datetime"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=MSK)
            return dt.astimezone(MSK)
        except ValueError:
            pass
    return datetime.now(MSK)


def parse_page(html: str, channel: str) -> tuple[list[Post], Optional[int]]:
    """Вернуть (посты_с_текстом, самый_старый_msg_id_на_странице)."""
    soup = BeautifulSoup(html, "html.parser")
    posts: list[Post] = []
    all_ids: list[int] = []
    for c in soup.select("div.tgme_widget_message"):
        m = re.search(r"/(\d+)$", c.get("data-post") or "")
        if not m:
            continue
        msg_id = int(m.group(1))
        all_ids.append(msg_id)
        txt_el = c.select_one("div.tgme_widget_message_text")
        if not txt_el:
            continue
        for a in txt_el.find_all("a"):
            a.decompose()
        for br in txt_el.find_all("br"):
            br.replace_with("\n")
        text = clean_text(txt_el.get_text())
        if not text:
            continue
        posts.append(Post(id=msg_id, dt=_extract_dt(c), text=text))
    oldest = min(all_ids) if all_ids else None
    return posts, oldest


def _sort_desc(posts: Iterable[Post]) -> list[Post]:
    return sorted(posts, key=lambda p: p.id, reverse=True)


# --------------------------------------------------------------------------- #
# HTTP-загрузка (вынесено, чтобы парсинг/пагинацию можно было тестировать)
# --------------------------------------------------------------------------- #
async def _get_page(client: httpx.AsyncClient, channel: str, before: Optional[int]) -> str:
    params = {"before": before} if before else None
    resp = await client.get(
        f"https://t.me/s/{channel}", params=params, headers={"User-Agent": BROWSER_UA}
    )
    resp.raise_for_status()
    return resp.text


async def fetch_first_page(channel: str) -> list[Post]:
    async with httpx.AsyncClient(timeout=settings.http_timeout, follow_redirects=True) as client:
        html = await _get_page(client, channel, None)
    posts, _ = parse_page(html, channel)
    return _sort_desc(posts)


async def fetch_deep(channel: str, max_posts: int, until_date: Optional[date] = None) -> list[Post]:
    """Листать ?before=<id> вглубь: до max_posts постов или пока не уйдём раньше until_date."""
    collected: dict[int, Post] = {}
    before: Optional[int] = None
    async with httpx.AsyncClient(timeout=settings.http_timeout, follow_redirects=True) as client:
        for _ in range(settings.max_pages):
            try:
                html = await _get_page(client, channel, before)
            except Exception as exc:  # noqa: BLE001 — фон, просто прекращаем
                logger.warning("пагинация %s оборвалась: %s", channel, exc)
                break
            posts, oldest = parse_page(html, channel)
            if oldest is None:
                break
            for p in posts:
                collected[p.id] = p
            if len(collected) >= max_posts:
                break
            if until_date is not None and posts:
                if min(p.dt for p in posts).date() < until_date:
                    break
            if before == oldest:
                break
            before = oldest
    logger.info("docкачано %d постов из %s (until=%s)", len(collected), channel, until_date)
    return _sort_desc(collected.values())


# --------------------------------------------------------------------------- #
# Кэш по каналам + фоновая докачка
# --------------------------------------------------------------------------- #
@dataclass
class CacheEntry:
    posts: list[Post]
    fetched_at: float


class ChannelStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._data: dict[str, CacheEntry] = {}
        self._deepening: set[str] = set()
        self._exhausted: set[str] = set()   # канал, у которого докачка дошла до конца истории

    def is_exhausted(self, channel: str) -> bool:
        return channel in self._exhausted

    def _fresh(self, entry: CacheEntry) -> bool:
        return (time.monotonic() - entry.fetched_at) < settings.cache_ttl_seconds

    @staticmethod
    def _merge(old: list[Post], new: list[Post]) -> list[Post]:
        by_id = {p.id: p for p in old}
        by_id.update({p.id: p for p in new})
        return _sort_desc(by_id.values())

    async def get_posts(self, channel: str) -> list[Post]:
        async with self._lock:
            entry = self._data.get(channel)
            if entry and self._fresh(entry):
                logger.info("cache HIT %s (%d постов)", channel, len(entry.posts))
                return entry.posts

            logger.info("cache MISS %s — первая страница", channel)
            try:
                fresh_posts = await fetch_first_page(channel)
            except Exception as exc:  # noqa: BLE001 — не падаем
                logger.error("первая страница %s упала: %s", channel, exc)
                fresh_posts = []

            old_size = len(entry.posts) if entry else 0
            merged = self._merge(entry.posts if entry else [], fresh_posts)
            if len(merged) > old_size:
                self._exhausted.discard(channel)   # появились новые посты — снова есть что качать
            if merged:
                self._data[channel] = CacheEntry(posts=merged, fetched_at=time.monotonic())
                return merged
            return entry.posts if entry else []

    def pool_size(self, channel: str) -> int:
        entry = self._data.get(channel)
        return len(entry.posts) if entry else 0

    def schedule_deepen(self, channel: str, until_date: Optional[date] = None) -> None:
        if channel in self._deepening:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._deepening.add(channel)
        loop.create_task(self._deepen(channel, until_date))

    async def _deepen(self, channel: str, until_date: Optional[date]) -> None:
        try:
            deep = await fetch_deep(channel, settings.max_fetch_posts, until_date)
            async with self._lock:
                entry = self._data.get(channel)
                old_size = len(entry.posts) if entry else 0
                merged = self._merge(entry.posts if entry else [], deep)
                if merged:
                    self._data[channel] = CacheEntry(posts=merged, fetched_at=time.monotonic())
                # Докачка ничего нового не дала → дошли до конца истории канала.
                if len(merged) == old_size:
                    self._exhausted.add(channel)
                else:
                    self._exhausted.discard(channel)
        except Exception as exc:  # noqa: BLE001
            logger.error("фоновая докачка %s упала: %s", channel, exc)
        finally:
            self._deepening.discard(channel)


store = ChannelStore()
session_states: dict[str, dict] = {}   # резерв состояния по session_id (если Алиса не вернёт state)


# --------------------------------------------------------------------------- #
# Упаковка батча под лимит ответа
# --------------------------------------------------------------------------- #
@dataclass
class Batch:
    texts: list[str]
    told_ids: list[str]
    has_more: bool


def _response_char_budget() -> int:
    return max(1, min(settings.answer_char_budget, ALICE_RESPONSE_CHAR_LIMIT))


def _clip_to_response_limit(text: str, *, limit: Optional[int] = None) -> str:
    limit = _response_char_budget() if limit is None else limit
    if len(text) <= limit:
        return text
    if limit <= len(ELLIPSIS):
        return text[:limit]
    clipped = text[: limit - len(ELLIPSIS)].rstrip()
    return f"{clipped}{ELLIPSIS}" if clipped else ELLIPSIS[:limit]


def _make_tts(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _pluralize_news(n: int) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        word = "свежая новость"
    elif 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        word = "свежие новости"
    else:
        word = "свежих новостей"
    return f"{n} {word}"


def _news_head(n: int, *, continued: bool) -> str:
    return "Продолжаю." if continued else f"{_pluralize_news(n).capitalize()}."


def _news_tail(*, has_more: bool) -> str:
    return "Скажите «ещё», чтобы продолжить." if has_more else "Это все новости на сейчас."


def _format_news_texts(texts: list[str], *, continued: bool, has_more: bool) -> str:
    if not texts:
        return ""
    head = _news_head(len(texts), continued=continued)
    body = "\n\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1))
    return f"{head}\n\n{body}\n\n{_news_tail(has_more=has_more)}"


def _format_news_tts(texts: list[str], *, continued: bool, has_more: bool) -> str:
    if not texts:
        return ""
    parts = []
    for t in texts:
        t = t.strip()
        if t and t[-1] not in _SENT_END:
            t += "."
        parts.append(t)
    body = " ".join(parts)
    return f"{_news_head(len(texts), continued=continued)} {body} {_news_tail(has_more=has_more)}"


def _clip_post_for_news(text: str, *, continued: bool, has_more: bool, limit: int) -> str:
    overhead = len(_format_news_texts([""], continued=continued, has_more=has_more))
    available = limit - overhead
    if available <= 0:
        return ""
    if len(text) <= available:
        return text
    if available <= len(ELLIPSIS):
        return ELLIPSIS[:available]
    clipped = text[: available - len(ELLIPSIS)].rstrip()
    return f"{clipped}{ELLIPSIS}" if clipped else ELLIPSIS[:available]


def build_batch(candidates: list[Post], told_ids: list[str], *, continued: bool) -> Batch:
    """Набить максимум полных непрочитанных постов из candidates под бюджет ответа."""
    told = set(told_ids)
    unread = [p for p in candidates if str(p.id) not in told]

    limit = _response_char_budget()
    texts: list[str] = []
    new_told = list(told_ids)

    for p in unread:
        candidate_texts = [*texts, p.text]
        candidate_has_more = len(candidate_texts) < len(unread)
        candidate = _format_news_texts(candidate_texts, continued=continued, has_more=candidate_has_more)
        if len(candidate) <= limit:
            texts.append(p.text)
            new_told.append(str(p.id))
            continue
        if texts:
            break
        clipped = _clip_post_for_news(p.text, continued=continued, has_more=len(unread) > 1, limit=limit)
        if clipped:
            texts.append(clipped)
            new_told.append(str(p.id))
        break

    has_more = len(texts) < len(unread)
    return Batch(texts=texts, told_ids=new_told, has_more=has_more)


# --------------------------------------------------------------------------- #
# Pydantic-модели протокола Яндекс.Диалогов
# --------------------------------------------------------------------------- #
class AliceRequestBody(BaseModel):
    command: str = ""
    original_utterance: str = ""
    type: str = "SimpleUtterance"


class AliceSession(BaseModel):
    new: bool = False
    session_id: Optional[str] = None
    message_id: Optional[int] = None
    skill_id: Optional[str] = None
    user_id: Optional[str] = None


class AliceWebhookRequest(BaseModel):
    meta: dict = Field(default_factory=dict)
    request: AliceRequestBody = Field(default_factory=AliceRequestBody)
    session: AliceSession = Field(default_factory=AliceSession)
    state: dict = Field(default_factory=dict)
    version: str = "1.0"


class AliceButton(BaseModel):
    title: str
    hide: bool = True


class AliceResponseBody(BaseModel):
    text: str
    tts: Optional[str] = None
    buttons: list[AliceButton] = Field(default_factory=list)
    end_session: bool = False


class AliceWebhookResponse(BaseModel):
    version: str = "1.0"
    response: AliceResponseBody
    session_state: dict = Field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Разбор команд: каналы и даты
# --------------------------------------------------------------------------- #
def _today() -> date:
    return datetime.now(MSK).date()


def _channel_aliases() -> dict[str, str]:
    return settings.channel_map()


def _alias_of(channel: str) -> str:
    for alias, uname in _channel_aliases().items():
        if uname == channel:
            return alias
    return channel


def detect_channel(command: str, cmap: dict[str, str]) -> Optional[str]:
    c = command.lower()
    words = set(re.findall(r"[а-яёa-z0-9]+", c))
    for alias, uname in cmap.items():
        if not alias:
            continue
        if (" " in alias and alias in c) or alias in words:
            return uname
    return None


def _month_from_word(word: str) -> Optional[int]:
    for stem, num in _MONTH_STEMS:
        if word.startswith(stem):
            return num
    return None


def parse_spoken_date(command: str, today: date) -> Optional[date]:
    c = command.lower()
    if "позавчера" in c:
        return today - timedelta(days=2)
    if "вчера" in c:
        return today - timedelta(days=1)
    if "сегодня" in c:
        return today

    m = re.search(r"\b(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?\b", c)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else today.year
        if year < 100:
            year += 2000
        return _safe_date(year, month, day, today)

    m = re.search(r"\b(\d{1,2})\s+([а-яё]+)", c)
    if m:
        month = _month_from_word(m.group(2))
        if month:
            return _safe_date(today.year, month, int(m.group(1)), today)
    return None


def _safe_date(year: int, month: int, day: int, today: date) -> Optional[date]:
    try:
        d = date(year, month, day)
    except ValueError:
        return None
    # Назвали дату без года и она в будущем — значит, имели в виду прошлый год.
    if d > today and (today.year == year):
        try:
            d = date(year - 1, month, day)
        except ValueError:
            return None
    return d


def _human_date(d: date, today: date) -> str:
    if d == today:
        return "сегодня"
    if d == today - timedelta(days=1):
        return "вчера"
    if d == today - timedelta(days=2):
        return "позавчера"
    return f"{d.day} {GEN_MONTHS[d.month]}"


# --------------------------------------------------------------------------- #
# Логика диалога
# --------------------------------------------------------------------------- #
ERROR_TEXT = "Не получилось загрузить новости. Попробуйте чуть позже."

LATEST_CMDS = {"новости", "последние", "свежие", "последние новости", "что нового", "читай", "читать", "новость"}
MORE_CMDS = {"следующая", "следующий", "ещё", "еще", "дальше", "продолжай", "продолжить"}
RESET_CMDS = {"заново", "сначала", "с начала", "начни заново"}
STOP_CMDS = {"стоп", "хватит", "выход", "пока", "закончить", "выйти", "спасибо"}


def _buttons(*titles: str) -> list[AliceButton]:
    return [AliceButton(title=t) for t in titles]


def _make(
    text: str,
    *,
    end: bool = False,
    state: Optional[dict] = None,
    buttons: Optional[list[AliceButton]] = None,
    tts: Optional[str] = None,
) -> AliceWebhookResponse:
    safe_text = _clip_to_response_limit(text)
    tts_value = _clip_to_response_limit(_make_tts(tts if tts is not None else safe_text))
    return AliceWebhookResponse(
        response=AliceResponseBody(text=safe_text, tts=tts_value, buttons=buttons or [], end_session=end),
        session_state=state or {},
    )


def _matches(command: str, vocab: set[str]) -> bool:
    cmd = command.strip().lower()
    if cmd in vocab:
        return True
    words = set(re.findall(r"\w+", cmd))
    return any(p in words for p in vocab if " " not in p) or any(p in cmd for p in vocab if " " in p)


def _session_key(req: AliceWebhookRequest) -> Optional[str]:
    if req.session.session_id:
        return f"s:{req.session.session_id}"
    if req.session.user_id:
        return f"u:{req.session.user_id}"
    return None


def _fresh_state() -> dict:
    return {"channel": settings.default_channel(), "mode": "latest", "date": None, "told": {}}


def _load_state(req: AliceWebhookRequest) -> dict:
    raw: dict = {}
    s = req.state or {}
    if isinstance(s, dict) and isinstance(s.get("session"), dict) and s["session"]:
        raw = s["session"]
    if not raw:
        key = _session_key(req)
        if key:
            raw = session_states.get(key, {})
    state = _fresh_state()
    if isinstance(raw, dict):
        state["channel"] = raw.get("channel") or state["channel"]
        state["mode"] = raw.get("mode", "latest")
        state["date"] = raw.get("date")
        told = raw.get("told") or {}
        if isinstance(told, dict):
            state["told"] = {k: [str(x) for x in v] for k, v in told.items()}
    return state


def _save_state(req: AliceWebhookRequest, state: dict) -> None:
    key = _session_key(req)
    if key:
        session_states[key] = state


def _scope(state: dict) -> str:
    """Ключ памяти: latest = канал; режим даты = канал@дата (независимые истории)."""
    channel = state["channel"]
    if state.get("mode") == "date" and state.get("date"):
        return f"{channel}@{state['date']}"
    return channel


def _told_for(state: dict, scope: str) -> list[str]:
    return state["told"].get(scope, [])


def _set_told(state: dict, scope: str, told_ids: list[str]) -> None:
    state["told"][scope] = list(dict.fromkeys(told_ids))


GREETING_TEMPLATE = (
    "Привет! Я зачитываю новости из Telegram. Сейчас канал «{alias}». "
    "Скажите «новости», «новости за вчера»{channels_hint}, а «ещё» — продолжит."
)


def _greeting() -> AliceWebhookResponse:
    cmap = _channel_aliases()
    aliases = [a for a in cmap if a]
    hint = ""
    if len(aliases) > 1:
        hint = " или назовите канал: " + ", ".join(aliases[:5])
    text = GREETING_TEMPLATE.format(alias=_alias_of(settings.default_channel()), channels_hint=hint)
    return _make(text, state=_fresh_state(), buttons=_buttons("Новости", "Новости за вчера"))


async def _respond(state: dict, *, continued: bool, note: str = "") -> AliceWebhookResponse:
    channel = state["channel"]
    posts = await store.get_posts(channel)
    if not posts:
        return _make(ERROR_TEXT, state=state, buttons=_buttons("Новости"))

    today = _today()
    mode = state.get("mode", "latest")
    scope = _scope(state)
    told = _told_for(state, scope)

    if mode == "date" and state.get("date"):
        target = date.fromisoformat(state["date"])
        candidates = sorted((p for p in posts if p.dt.date() == target), key=lambda p: p.id)  # утро→вечер
        oldest_cached = min(posts, key=lambda p: p.id).dt.date()
        # День может продолжаться глубже, чем мы успели докачать — тянем дальше в фоне,
        # но только если у канала ещё есть непрочитанная история.
        boundary_more = oldest_cached >= target and not store.is_exhausted(channel)
        if boundary_more:
            store.schedule_deepen(channel, until_date=target - timedelta(days=1))
        date_phrase = _human_date(target, today)
    else:
        candidates = posts  # уже newest-first
        boundary_more = store.pool_size(channel) < settings.max_fetch_posts and not store.is_exhausted(channel)
        store.schedule_deepen(channel)
        date_phrase = ""

    batch = build_batch(candidates, told, continued=continued)
    new_told = list(told) + [tid for tid in batch.told_ids if tid not in told]
    _set_told(state, scope, new_told)

    prefix = (note + "\n\n") if note else ""
    tts_prefix = (note + " ") if note else ""

    if not batch.texts:
        if boundary_more:
            extra = f" за {date_phrase}" if date_phrase else ""
            text = f"{prefix}Собираю новости{extra}. Скажите «ещё» через пару секунд."
            return _make(text, tts=tts_prefix + _make_tts(text), state=state, buttons=_buttons("Ещё", "Стоп"))
        extra = f" за {date_phrase}" if date_phrase else ""
        text = f"{prefix}Это были все новости{extra}. Скажите «заново», чтобы прослушать снова."
        return _make(text, tts=tts_prefix + _make_tts(text), state=state, buttons=_buttons("Заново", "Стоп"))

    has_more = batch.has_more or boundary_more
    body_text = _format_news_texts(batch.texts, continued=continued, has_more=has_more)
    body_tts = _format_news_tts(batch.texts, continued=continued, has_more=has_more)
    btns = _buttons("Ещё", "Стоп") if has_more else _buttons("Заново", "Стоп")
    return _make(prefix + body_text, tts=tts_prefix + body_tts, state=state, buttons=btns)


async def handle(req: AliceWebhookRequest) -> AliceWebhookResponse:
    command = req.request.command.strip().lower()

    if req.session.new:
        resp = _greeting()
        _save_state(req, resp.session_state)
        return resp

    if _matches(command, STOP_CMDS):
        return _make("До свидания!", end=True)

    state = _load_state(req)
    cmap = _channel_aliases()
    today = _today()

    note = ""
    switched = False
    new_channel = detect_channel(command, cmap)
    if new_channel and new_channel != state["channel"]:
        state["channel"] = new_channel
        switched = True
        note = f"Канал «{_alias_of(new_channel)}»."

    spoken_date = parse_spoken_date(command, today)
    if spoken_date is not None:
        state["mode"] = "date"
        state["date"] = spoken_date.isoformat()
    elif _matches(command, LATEST_CMDS):
        state["mode"] = "latest"
        state["date"] = None

    if _matches(command, RESET_CMDS):
        _set_told(state, _scope(state), [])
        resp = await _respond(state, continued=False, note=note)
        _save_state(req, resp.session_state)
        return resp

    wants_more = _matches(command, MORE_CMDS) and not switched and spoken_date is None
    wants_news = switched or spoken_date is not None or _matches(command, LATEST_CMDS)

    if wants_more:
        resp = await _respond(state, continued=True, note=note)
    elif wants_news:
        resp = await _respond(state, continued=False, note=note)
    else:
        aliases = [a for a in cmap if a]
        hint = (" Каналы: " + ", ".join(aliases[:5]) + ".") if len(aliases) > 1 else ""
        help_text = (
            "Скажите «новости» — прочитаю последние, «новости за вчера» или назовите дату — "
            f"соберу за день, «ещё» — продолжу, «заново» — сначала.{hint}"
        )
        resp = _make(help_text, state=state, buttons=_buttons("Новости", "Стоп"))

    _save_state(req, resp.session_state)
    return resp


# --------------------------------------------------------------------------- #
# FastAPI
# --------------------------------------------------------------------------- #
app = FastAPI(title="Alice Telegram News Skill")


@app.on_event("startup")
async def _startup() -> None:
    logger.info(
        "старт навыка: каналы=%s, ttl=%ds, бюджет=%d, потолок_истории=%d",
        _channel_aliases(), settings.cache_ttl_seconds, settings.answer_char_budget, settings.max_fetch_posts,
    )


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/webhook", response_model=AliceWebhookResponse)
async def webhook(req: AliceWebhookRequest) -> AliceWebhookResponse:
    try:
        return await handle(req)
    except Exception as exc:  # noqa: BLE001 — отвечаем Алисе, а не 500
        logger.error("ошибка обработки запроса: %s", exc)
        return _make(ERROR_TEXT)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=settings.port, reload=False)
