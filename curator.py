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

WAIT_SECONDS = int(os.environ.get("WAIT_SECONDS", "600"))  # сколько ждать ответа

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

TG_TAGS = {"a", "b", "i", "u", "s", "code", "pre", "blockquote"}
RENAME_TAGS = {"strong": "b", "em": "i", "ins": "u", "strike": "s", "del": "s"}
DROP_TAGS = ("script", "style", "noscript")

def tg_html(node) -> str:
    """HTML поста в разметке, которую понимает Telegram (parse_mode='HTML')."""
    for t in node(DROP_TAGS):
        t.decompose()
    for br in node.find_all("br"):
        br.replace_with("\n")               # Telegram понимает \n, но не <br>
    for tag in node.find_all(True):
        if not isinstance(tag, Tag):
            continue
        # эмодзи-картинка <i class="emoji"> -> просто символ эмодзи
        if tag.name == "i" and "emoji" in (tag.get("class") or []):
            tag.replace_with(tag.get_text())
            continue
        if tag.name in TG_TAGS:
            if tag.name == "a":
                href = tag.get("href", "")
                if not href or href.startswith("?"):
                    tag.unwrap()            # ссылка на хештег внутри t.me — не нужна
                    continue
                tag.attrs = {"href": href}  # оставляем только href
            else:
                tag.attrs = {}              # срезаем class/style/onclick/…
            continue
        if tag.name in RENAME_TAGS:
            tag.name = RENAME_TAGS[tag.name]
            tag.attrs = {}
        else:
            tag.unwrap()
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

        text_div = msg.find("div", class_="tgme_widget_message_text")
        if not text_div:
            continue
        text = text_div.get_text(" ", strip=True)   # для фильтра и превью
        if not text:
            continue
        try:
            text_html = tg_html(text_div)           # размеченная версия для публикации
        except Exception as e:
            print(f"⚠ @{name}: не смог разметить пост — {e}")
            text_html = ""

        footer = msg.find("div", class_="tgme_widget_message_footer")
        ftext = footer.get_text(" ", strip=True) if footer else ""

        views = 0
        mv = re.search(r"([\d.,]+\s*[KkMmкм]?)\s*views", ftext, re.I)
        if mv:
            views = parse_count(mv.group(1))
        reactions = parse_reactions(ftext)

        link = ""
        a = msg.find("a", class_="tgme_widget_message_date")
        if a:
            link = a.get("href", "")

        photo = ""
        pw = msg.find("div", class_="tgme_widget_message_photo_wrap")
        if pw and pw.get("style"):
            murl = re.search(r"url\('([^']+)'\)", pw["style"])
            if murl:
                photo = murl.group(1)

        posts.append({
            "source": name, "text": text, "text_html": text_html,
            "views": views, "reactions": reactions,
            "link": link, "photo": photo,
        })

    return {"name": name, "subs": subs, "posts": posts}

LOOSE_CACHE: list = []          # мягкие кандидаты текущего прогона
LOOSE_VIRALITY_FACTOR = 0.6     # мягкий порог виральности

def collect_candidates() -> list:
    global LOOSE_CACHE
    LOOSE_CACHE = []
    candidates = []
    for name in CHANNELS:
        try:
            ch = fetch_channel(name)
        except Exception as e:
            print(f"⚠ {name}: ошибка — {e}")
            continue
        subs = ch["subs"]
        scored = []
        for p in ch["posts"]:
            virality = (p["views"] / subs * 100) if subs else 0
            react_rate = (p["reactions"] / p["views"] * 100) if p["views"] else 0
            p["virality"] = round(virality, 1)
            p["score"] = round(virality + react_rate * 2, 1)
            strict = virality >= MIN_VIRALITY and is_poker_post(p["text"])
            if strict:
                scored.append(p)
            elif virality >= MIN_VIRALITY * LOOSE_VIRALITY_FACTOR:
                # почти-подошёл: не дотягивает по теме либо по виральности
                LOOSE_CACHE.append(p)
        scored.sort(key=lambda x: -x["score"])
        candidates.extend(scored[:MAX_PER_CHANNEL])
    candidates.sort(key=lambda x: -x["score"])
    return candidates[:MAX_CANDIDATES]


# ------------------- Очередь и публикация -------------------

def load_queue() -> dict:
    if os.path.exists(QUEUE_FILE):
        with open(QUEUE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"items": []}

PROCESSED_FILE = "processed.json"


def load_processed():
    try:
        with open(PROCESSED_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_processed(items):
    items = items[-1000:]   # храним только последние 1000 ключей
    with open(PROCESSED_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)

def save_queue(queue: dict):
    with open(QUEUE_FILE, "w", encoding="utf-8") as f:
        json.dump(queue, f, ensure_ascii=False, indent=2)

RESERVE_FILE = "reserve.json"
MAX_RESERVE_ITEMS = 10       # максимум записей в резерве
RESERVE_MAX_AGE_HOURS = 72   # сколько часов пост доживает в резерве

def prune_reserve(reserve: dict) -> dict:
    """Выбрасывает из резерва устаревшие посты и подрезает до лимита."""
    now = datetime.now(timezone.utc)
    fresh = []
    for p in reserve.get("items", []):
        ts = p.get("added_at", "")
        try:
            dt = datetime.fromisoformat(ts)
        except ValueError:
            continue        # записи без метки времени — это старый формат, выбрасываем
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if (now - dt).total_seconds() / 3600 <= RESERVE_MAX_AGE_HOURS:
            fresh.append(p)
    fresh.sort(key=lambda p: p.get("added_at", ""), reverse=True)
    reserve["items"] = fresh[:MAX_RESERVE_ITEMS]
    return reserve
    
def load_reserve() -> dict:
    if os.path.exists(RESERVE_FILE):
        with open(RESERVE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"items": []}

def save_reserve(reserve: dict):
    with open(RESERVE_FILE, "w", encoding="utf-8") as f:
        json.dump(reserve, f, ensure_ascii=False, indent=2)

def git_commit(message: str):
    if os.environ.get("GITHUB_ACTIONS") != "true":
        print("(локальный запуск — git-коммит пропущен)")
        return
    try:
        subprocess.run(["git", "config", "user.name", "curator-bot"], check=True)
        subprocess.run(["git", "config", "user.email", "actions@github.com"], check=True)
        subprocess.run(["git", "add", "--all"], check=True)
        subprocess.run(["git", "commit", "-m", message], check=False)
        subprocess.run(["git", "push"], check=True)
    except Exception as e:
        print(f"⚠ git не сработал: {e}")


TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)[^>]*>")

def truncate_html(html: str, limit: int) -> str:
    """Обрезает HTML до ~limit видимых символов и закрывает открытые теги."""
    if len(html) <= limit:
        return html
    out, stack, pos, visible = [], [], 0, 0
    for m in TAG_RE.finditer(html):
        chunk = html[pos:m.start()]          # текст между тегами
        if visible + len(chunk) >= limit:
            out.append(chunk[:limit - visible].rstrip())
            break
        out.append(chunk)
        visible += len(chunk)
        closing, name = bool(m.group(1)), m.group(2).lower()
        if not closing:
            out.append(m.group(0))
            stack.append(name)
        else:
            if stack and stack[-1] == name:
                stack.pop()
            out.append(m.group(0))
        pos = m.end()
    else:
        out.append(html[pos:limit - visible].rstrip())
    text = "".join(out)
    for name in reversed(stack):             # закрываем то, что осталось открытым
        text += f"</{name}>"
    return text.rstrip() + " …"


def build_item(p: dict) -> dict:
    plain = p["text"].strip()
    html_text = (p.get("text_html") or "").strip()
    link = p.get("link", "")
    if p.get("photo"):
        limit = 1024 - len(link) - 2 - 10        # подпись к фото: минус "\n\n" и запас
    else:
        limit = 4096 - len(link) - 2 - 10        # обычное сообщение
    if len(plain) <= limit:
        text = html_text or plain
    elif html_text:
        text = truncate_html(html_text, limit)   # длинный пост, но с разметкой
    else:
        text = plain[:limit - 1].rstrip() + "…"
    return {
        "text": text,
        "photo": p.get("photo", ""),
        "link": p.get("link", ""),
        "source": p["source"],
    }

def format_caption(item: dict) -> str:
    return item["text"]

def publish_one():
    queue = load_queue()
    items = queue.get("items", [])
    if not items:
        print("Очередь пуста — публиковать нечего.")
        return
    item = items.pop(0)

    caption = format_caption(item)
    if item.get("link"):
        caption = f"{caption}\n\n{item['link']}"

    def send_html(method: str, **params):
        """Отправка с parse_mode=HTML; при отказе — повтор без разметки."""
        try:
            return api(method, parse_mode="HTML", **params)
        except Exception as e:
            print("С parse_mode=HTML не вышло, пробую текстом:", e)
            params.pop("parse_mode", None)
            return api(method, **params)

    ok = False
    if item.get("photo"):
        try:
            send_html("sendPhoto", chat_id=CHANNEL_ID, photo=item["photo"], caption=caption)
            ok = True
        except Exception as e:
            print("sendPhoto не сработал, пробую текстом:", e)
    if not ok:
        send_html("sendMessage", chat_id=CHANNEL_ID, text=caption)

    save_queue(queue)
    git_commit(f"curator: published post from @{item['source']}")
    print("Опубликовано:", item["link"])

# ------------------- Диалог с админом -------------------

def send_digest(candidates: list):
    lines = ["🃏 Подборка постов на подтверждение:", ""]
    for i, p in enumerate(candidates, 1):
        lines.append(f"{i}) @{p['source']} | вирал. {p['virality']}% | 👁 {p['views']} | 🔥 {p['reactions']}")
        preview = p["text"][:110] + ("…" if len(p["text"]) > 110 else "")
        lines.append("   " + preview)
        lines.append("   " + p["link"])
    lines.append("")
    lines.append("Пришли номера постов, которые публиковать (например: 1, 3).")
    lines.append("Можно написать «все» или «нет».")
    api("sendMessage", chat_id=ADMIN_CHAT_ID, text="\n".join(lines),
        disable_web_page_preview=True)

def wait_for_reply():
    """Ждёт ответ админа. Возвращает список номеров, [] при отказе, None при таймауте."""
    global OFFSET
    print(f"Жду ответ админа {WAIT_SECONDS} секунд...")
    deadline = time.time() + WAIT_SECONDS
    admin_id = int(ADMIN_CHAT_ID)
    flush_old_updates()
    while time.time() < deadline:
        try:
             r = requests.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
                             params={"offset": OFFSET, "timeout": 25}, timeout=40)
             data = r.json()
        except Exception as e:
            print("getUpdates ошибка:", e)
            time.sleep(5)
            continue
        if not data.get("ok"):
            print("getUpdates:", data)
            time.sleep(5)
            continue
        for upd in data.get("result", []):
            OFFSET = upd["update_id"] + 1
            msg = upd.get("message") or {}
            if (msg.get("chat") or {}).get("id") != admin_id:
                continue
            text = (msg.get("text") or "").strip().lower()
            print(f"Получил от админа: {text!r}")
            if text in ("нет", "стоп", "-", "х"):
                return []
            if text in ("все", "всё"):
                return None  # сигнал "одобрить всё"
            nums = re.findall(r"\d+", text)
            if nums:
                return [int(n) for n in nums]
            api("sendMessage", chat_id=admin_id,
                text="Не поняла ответа 🙂 Пришли номера постов (например: 1, 3), «все» или «нет».")
    return None

def flush_old_updates():
    """Пропускает все накопившиеся старые сообщения."""
    global OFFSET
    try:
        r = requests.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
                         params={"offset": -1, "timeout": 0}, timeout=40)
        res = r.json().get("result", [])
        if res:
            OFFSET = res[-1]["update_id"] + 1
            print(f"Пропустил старых обновлений: {OFFSET - 1}")
    except Exception as e:
        print("flush getUpdates:", e)

def whoami():
    r = requests.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates?timeout=0", timeout=30)
    data = r.json()
    if not data.get("ok"):
        print(data)
        return
    chats = {}
    for upd in data.get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        chat = msg.get("chat") or {}
        if chat.get("id"):
            chats[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("first_name")
    if not chats:
        print("Пока никто не писал боту. Напиши ему что-нибудь в личку и повтори.")
    for cid, name in chats.items():
        print(f"chat_id={cid}  ({name})")

# ------------------- Режим collect -------------------

MIN_BATCH = 10  # сколько постов набираем на день

def post_key(p: dict) -> str:
    return p.get("url") or p.get("link") or (p.get("text") or "")[:100]

def collect_loose_candidates() -> list:
    return LOOSE_CACHE

def collect():
    candidates = collect_candidates()

    # не предлагаем то, что уже показывали
    processed = load_processed()
    candidates = [p for p in candidates if post_key(p) not in processed]

    reserve = load_reserve()
    reserve = prune_reserve(reserve)        # <<< добавляем эту строку сюда

    # добираем из резерва, если строгих не хватает до десятки
    if len(candidates) < MIN_BATCH and reserve["items"]:
        need = MIN_BATCH - len(candidates)
        taken, left = [], []
        for p in reserve["items"]:
            if post_key(p) in processed:   # страховка от повторов
                continue
            (taken if len(taken) < need else left).append(p)
        if taken:
            print(f"Строгих кандидатов {len(candidates)}, добираю {len(taken)} из резерва.")
            candidates.extend(taken)
        reserve["items"] = left

        # мягкие посты складываем в резерв
    loose = collect_loose_candidates()
    known = {post_key(p) for p in reserve["items"]} | {post_key(p) for p in candidates}
    loose = [p for p in loose
             if post_key(p) not in processed and post_key(p) not in known]
    if loose:
        print(f"В резерв отправляю {len(loose)} мягких постов.")
        now_iso = datetime.now(timezone.utc).isoformat()   # <<< добавляем
        for p in loose:                                    # <<< добавляем
            p["added_at"] = now_iso                        # <<< добавляем
        reserve["items"].extend(loose)
        save_reserve(prune_reserve(reserve))    # <<< подрезка и перед сохранением

    if not candidates:
        print("Кандидатов нет — подтверждение не отправляю.")
        api("sendMessage", chat_id=ADMIN_CHAT_ID, text="Новинок нет 🙂")
        return
    if not BOT_TOKEN:
        print("(BOT_TOKEN не задан — просто печатаю подборку)")
        for i, p in enumerate(candidates, 1):
            print(f"{i}. @{p['source']} | score={p['score']} | {p['text'][:100]}")
        return

    send_digest(candidates)
    # все показанные посты больше не показываем — независимо от решения админа
    for p in candidates:
        key = post_key(p)
        if key not in processed:
            processed.append(key)
    save_processed(processed)

    reply = wait_for_reply()

    if reply is None and candidates:
        approved = list(candidates)          # «все»
    elif reply is None:
        approved = []                        # таймаут
    else:
        approved = [candidates[n - 1] for n in reply if 1 <= n <= len(candidates)]

    if not approved:
        api("sendMessage", chat_id=ADMIN_CHAT_ID, text="Ок, сегодня без публикаций 🙂")
        print("Админ ничего не одобрил.")
        return

    queue = load_queue()
    queue.setdefault("items", []).extend(build_item(p) for p in approved)
    save_queue(queue)

    git_commit(f"curator: +{len(approved)} постов в очередь")

    nums = ", ".join(str(candidates.index(p) + 1) for p in approved)
    api("sendMessage", chat_id=ADMIN_CHAT_ID,
        text=f"✅ Запланировал {len(approved)} пост(а/ов) (№{nums}). "
             f"Выходить будут по одному каждые 3 часа.\n"
             f"Подправить можно в файле queue.json до выхода.")


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "collect":
        flush_updates()
        collect()
    elif mode == "publish":
        publish_one()
    elif mode == "whoami":
        whoami()
    else:
        print("Использование: python curator.py collect|publish|whoami")

if __name__ == "__main__":
    main()
