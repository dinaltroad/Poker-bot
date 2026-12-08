#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Куратор: собирает посты из покерных каналов (веб-версии t.me/s/...),
шлёт подборку на подтверждение админу и публикует одобренные посты
по очереди из queue.json.

Режимы запуска:
    python curator.py collect   # собрать кандидатов -> спросить -> в очередь
    python curator.py publish   # выпустить один пост из очереди
    python curator.py whoami    # показать, кто писал боту (чтобы узнать свой chat_id)
"""

import os
import re
import json
import subprocess
import sys
import time
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup, Tag

# ------------------- Конфиг -------------------

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL_ID = os.environ.get("CHANNEL_ID", "")        # например @my_poker_channel
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "")  # числовой id админа

CHANNELS = [
    "pokerinside",
    "gipsyteamrussia",
    "pokerok_official",
    "pekarstas_live",
    "worldpokerdealsRU",
    "blefach",
    "Agamepoker",
    "pokeroffru",     # без двойной собаки!
    "shahovez",
    "tuz_korol",
    "pokerflow_news",
    "babyshark4",
]
OFFSET = 0
QUEUE_FILE = "queue.json"
MAX_PER_CHANNEL = 3      # квота на канал
MAX_CANDIDATES = 10       # сколько постов максимум показывать на подтверждение
MIN_VIRALITY = 5.0       # минимум % просмотров от подписчиков
MAX_POST_AGE_HOURS = 36  # посты старше этого — мимо

WAIT_SECONDS = int(os.environ.get("WAIT_SECONDS", "1800"))  # сколько ждать ответа

KEYWORDS = (
    "покер", "турнир", "серия", "фонд", "гарантия", "бай-ин", "байин",
    "финальный стол", "браслет", "wsop", "triton", "ept", "wpt", "rpt",
    "раздача", "рука", "кк", "аа", "префлоп", "постфлоп", "блайнд",
    "лимпер", "липер", "plo", "олимп", "хедз-ап", "чемпион", "рум", "gg",
    "регуляр", "колл", "рейз", "all-in", "олл-ин", "чип", "стек",
    "фриролл", "сателлит", "мэйн", "main event", "номинал",
)

STOP_PATTERNS = ("эфир", "трансляц", "амбассадор", "голос рума",
                 "промокод", "реклама", "хандра", "погода")

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36")
}

# ------------------- Парсинг чисел и реакций -------------------

def parse_count(s: str) -> int:
    """'2,36K' -> 2360; '1,000' -> 1000; '482' -> 482; '1.2M' -> 1200000."""
    s = s.strip().lower().replace("\u202f", "").replace(" ", "")
    m = re.match(r"^([\d.,]+)([kкmм]?)$", s)
    if not m:
        return 0
    numstr = m.group(1)
    mult = {"k": 1000, "к": 1000, "m": 1000000, "м": 1000000}.get(m.group(2), 1)
    # [,.] + ровно 3 цифры в конце — разделитель тысяч; иначе — десятичная запятая
    if re.search(r"[,.]\d{3}$", numstr):
        numstr = numstr.replace(",", "").replace(".", "")
    else:
        numstr = numstr.replace(",", ".")
    try:
        return int(round(float(numstr) * mult))
    except ValueError:
        return 0

# Эмодзи, за которым сразу идёт число, — счётчик реакции (🔥7⚡4❤2)
REACTION_RE = re.compile(r"([\U0001F000-\U0001FAFF\u2600-\u27BF]\uFE0F?)\s*(\d+)")

def parse_reactions(text: str) -> int:
    return sum(int(n) for _, n in REACTION_RE.findall(text))

def is_poker_post(text: str) -> bool:
    t = text.lower()
    if any(s in t for s in STOP_PATTERNS):
        return False
    return any(k in t for k in KEYWORDS)

# ------------------- Telegram API -------------------

def api(method: str, **params):
    r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                      json=params, timeout=40)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data}")
    return data["result"]

def flush_updates():
    """Подтверждает все старые обновления, чтобы прошлые ответы не срабатывали заново."""
    global OFFSET
    data = api("getUpdates", offset=-1, timeout=0)
    result = data if isinstance(data, list) else data.get("result", [])
    if result:
        OFFSET = result[-1]["update_id"] + 1

# ------------------- Разметка -------------------

TG_TAGS = {"br", "a", "b", "i", "u", "s", "code", "pre", "blockquote"}
RENAME_TAGS = {"strong": "b", "em": "i", "ins": "u", "strike": "s", "del": "s"}
DROP_TAGS = ("script", "style", "noscript")

def tg_html(node) -> str:
    """HTML поста в разметке, которую понимает Telegram (parse_mode='HTML')."""
    for t in node(DROP_TAGS):
        t.decompose()
    for tag in node.find_all(True):
        if not isinstance(tag, Tag):
            continue
        if tag.name in TG_TAGS:
            continue                        # Telegram их и так понимает
        if tag.name in RENAME_TAGS:
            tag.name = RENAME_TAGS[tag.name]
        elif tag.name == "tg-emoji":        # эмодзи Telegram — оставляем текст
            tag.replace_with(tag.get_text())
        else:
            tag.unwrap()                    # чужие теги разворачиваем, сохранив содержимое
    return node.decode_contents()

# ------------------- Сбор данных -------------------

def fetch_channel(name: str) -> dict:
    url = f"https://t.me/s/{name}"
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    html = r.text
    soup = BeautifulSoup(html, "html.parser")

    subs = 0
    m = re.search(r"([\d.,]+\s*[KkMmкм]?)\s*subscribers", html, re.I)
    if m:
        subs = parse_count(m.group(1))

    now = datetime.now(timezone.utc)
    posts = []
    for msg in soup.select("div.tgme_widget_message"):
        time_tag = msg.find("time")
        if not time_tag:
            continue
        try:
            posted = datetime.fromisoformat(time_tag.get("datetime", ""))
        except ValueError:
            continue
        if posted.tzinfo is None:
            posted = posted.replace(tzinfo=timezone.utc)
        age_h = (now - posted).total_seconds() / 3600
        if age_h > MAX_POST_AGE_HOURS:
            continue

        text_div = msg.find("div",
