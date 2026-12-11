import html
import os
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup
from google import genai

TG_BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
TG_CHAT_IDS = [chat.strip() for chat in os.environ["TG_CHAT_ID"].split(",") if chat.strip()]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

API_URL = "https://www.srbvoz.rs/wp-json/wp/v2/info_post?per_page=10"
SITE_URL = "https://w3.srbvoz.rs/redvoznje"
STATE_FILE = "seen_news.json"
SCHEDULE_URL = "https://raw.githubusercontent.com/redvoz-info/rs/main/data/schedule/bg_voz.json"
SCHEDULE_FILE = "schedule.json"
STATION_BG_CENTAR = "Београд Центар"
STATION_VUK = "Вуков споменик"

START_HOUR = 7             # Начало работы: 07:00
END_HOUR = 19              # Конец работы: 19:00
REQUEST_DELAY = 5
MAX_RETRIES = 3
SCHEDULE_RETRIES = 3       # 1 основная + 2 повторные попытки загрузки расписания
GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-2.5-flash-lite")  # Основная и резервная модели
GEMINI_RETRY_DELAYS = (10, 15)  # Паузы между повторными попытками при 503/сбое API
TIMEZONE = ZoneInfo("Europe/Belgrade")

client = genai.Client(api_key=GEMINI_API_KEY)


def load_schedule():
    # Загружаем единый справочник БГ:ВОЗ из репозитория redvoz-info/rs с повторами при сетевом сбое
    headers = {"User-Agent": "Mozilla/5.0"}
    raw_data = None
    last_error = None

    for attempt in range(1, SCHEDULE_RETRIES + 1):
        try:
            response = requests.get(SCHEDULE_URL, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()
            if isinstance(data, dict) and data:
                raw_data = data
                break
            raise ValueError("Пустой или некорректный JSON расписания")
        except Exception as exc:
            last_error = exc
            print(
                f"Ошибка загрузки расписания (попытка {attempt}/{SCHEDULE_RETRIES}): {exc}"
            )
            if attempt < SCHEDULE_RETRIES:
                time.sleep(REQUEST_DELAY)

    if raw_data is None:
        if os.path.exists(SCHEDULE_FILE):
            print(f"Используем резервный локальный файл {SCHEDULE_FILE}")
            with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        raise RuntimeError(
            f"Не удалось загрузить расписание по {SCHEDULE_URL}: {last_error}"
        ) from last_error

    schedule = {}
    for train_num, train_info in raw_data.items():
        if not isinstance(train_info, dict):
            continue
        stops = train_info.get("stops")
        if not isinstance(stops, list):
            continue

        bg_idx = None
        bg_time = None
        vuk_idx = None
        vuk_time = None

        for idx, stop in enumerate(stops):
            if not isinstance(stop, dict):
                continue
            station = stop.get("station", "").strip()
            if station == STATION_BG_CENTAR and bg_idx is None:
                bg_idx = idx
                bg_time = stop.get("time", "").strip()
            elif station == STATION_VUK and vuk_idx is None:
                vuk_idx = idx
                vuk_time = stop.get("time", "").strip()

        if bg_idx is not None and vuk_idx is not None:
            schedule[str(train_num)] = {
                "route": train_info.get("line", ""),
                "bg_centar": bg_time,
                "vuk": vuk_time,
                "dir": "bg_to_vuk" if bg_idx < vuk_idx else "vuk_to_bg",
            }

    return schedule


def load_seen():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen(seen_set):
    recent_ids = sorted(list(seen_set))[-200:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(recent_ids, f, ensure_ascii=False, indent=2)


def clean_html(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    return soup.get_text(" ", strip=True)


def get_latest_news():
    headers = {"User-Agent": "Mozilla/5.0"}
    posts = []

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = requests.get(API_URL, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()

            if isinstance(data, list) and len(data) > 0:
                posts = data
                break
        except Exception as e:
            print(f"Попытка {attempt}: ошибка ({e}), ждём {REQUEST_DELAY} сек...")

        if attempt < MAX_RETRIES:
            time.sleep(REQUEST_DELAY)

    items = []
    for post in posts:
        title = clean_html(post["title"]["rendered"])
        content = clean_html(post["content"]["rendered"])
        link = post.get("link", SITE_URL)
        items.append({
            "id": post["id"],
            "text": f"{title}. {content}",
            "link": link
        })

    return list(reversed(items))


def filter_and_format(serbian_text: str, schedule_data: dict) -> str:
    schedule_str = json.dumps(schedule_data, ensure_ascii=False)

    prompt = f"""You inform passengers using the Beograd centar (Prokop) — Vukov spomenik rail section (both directions). Reply in Russian (or strictly SKIP). No HTML/Markdown.

SCHEDULE:
{schedule_str}

TASK:
1. Find ALL train numbers in the news (e.g. 8010, 8305, 6001).
2. Match them against SCHEDULE:
   - If the news mentions ONLY trains NOT in SCHEDULE (e.g. Niš, Subotica, Valjevo, Lazarevac–Zemun bypassing Vuk, or cancellations only on Krnjača–Ovča without affecting Prokop–Vukov spomenik) -> return strictly one word: SKIP
   - Exception (only when no trains match SCHEDULE): if the news reports a closure, repair, or disruption on the track or stations "Beograd centar", "Vukov spomenik", "Karađorđev park", or "Pančevački most" -> DO NOT skip; output ❌ ОТМЕНА: (if traffic is suspended) or ⚠️ ИЗМЕНЕНИЕ: and 1 short phrase naming the affected station/section (do not retell the news).
3. If at least one train is in SCHEDULE:
   - List ONLY trains from the news that are in SCHEDULE (omit all unlisted trains).
   - For each train, include «Белград Центр» and «Вуков споменик» times strictly from SCHEDULE in travel order: if dir="bg_to_vuk", Белград Центр first, then Вуков споменик; if dir="vuk_to_bg", Вуков споменик first, then Белград Центр.
   - Do NOT summarize, explain, or duplicate the news text (no reasons, commentary, or extra sentences before or after the train list — a link to the official news is added separately).

STRICT OUTPUT FORMAT:
Determine status from the news BODY context, NOT the headline: if the title says "Izmena saobraćaja" (traffic change) but the body states trains will not run / are cancelled / omitted ("neće saobraćati", "otkazani", "izostaju") or skip Prokop — Vukov spomenik, ALWAYS use ❌ ОТМЕНА:.
Line 1 must contain ONLY one status label (no extra text on Line 1):
- ❌ ОТМЕНА: (cancelled, will not run, or skips Prokop — Vuk, regardless of headline)
- ⏳ ОПОЗДАНИЕ: (delayed)
- 🚌 ЗАМЕНА: (bus replacement)
- ⚠️ ИЗМЕНЕНИЕ: (other section changes only when NOT cancelled, delayed, or bus-replaced)

Example (output ONLY the status line and matching trains, nothing else):
❌ ОТМЕНА:
- № 8010 (Овча — Батайница) | Вуков споменик: 08:29 → Белград Центр: 08:36
- № 8005 (Батайница — Овча) | Белград Центр: 07:33 → Вуков споменик: 07:41

News:
{serbian_text}"""

    last_error = None
    for model_name in GEMINI_MODELS:
        total_attempts = len(GEMINI_RETRY_DELAYS) + 1
        for attempt in range(1, total_attempts + 1):
            try:
                res = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                text = (res.text or "").strip()
                if text:
                    return text
                raise ValueError(f"Пустой ответ модели {model_name}")
            except Exception as exc:
                last_error = exc
                print(
                    f"Gemini ошибка ({model_name}, попытка {attempt}/{total_attempts}): {exc}"
                )
                if attempt <= len(GEMINI_RETRY_DELAYS):
                    delay = GEMINI_RETRY_DELAYS[attempt - 1]
                    print(f"Ждём {delay} сек перед повтором...")
                    time.sleep(delay)
        if model_name != GEMINI_MODELS[-1]:
            print(f"Переключение с модели {model_name} на резервную...")

    raise last_error


def send_to_telegram(text: str) -> bool:
    if not TG_CHAT_IDS:
        print("Telegram: список TG_CHAT_ID пуст, пропуск.")
        return True
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    any_sent = False
    for chat_id in TG_CHAT_IDS:
        try:
            data = {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            }
            resp = requests.post(url, json=data, timeout=15)
            resp.raise_for_status()
            any_sent = True
            print(f"Отправлено в {chat_id}")
        except Exception as e:
            print(f"Ошибка отправки в {chat_id}: {e}")
    return any_sent


def main():
    now = datetime.now(TIMEZONE)
    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] Проверка для участка Beograd centar — Vukov spomenik...")

    if not (START_HOUR <= now.hour < END_HOUR):
        print("Ночной режим. Выход.")
        return

    schedule_data = load_schedule()
    seen = load_seen()
    news_list = get_latest_news()
    new_items = [item for item in news_list if item["id"] not in seen]

    for item in new_items:
        try:
            result = filter_and_format(item["text"], schedule_data)
        except Exception as exc:
            # Не добавляем ID в seen_news.json, чтобы новость обработалась при следующем запуске
            print(f"Пропуск новости ID {item['id']} из-за сбоя Gemini API: {exc}")
            continue

        if result.upper().startswith("SKIP"):
            print(f"Пропущено (ID {item['id']} — не касается участка Прокоп-Вук)")
            seen.add(item["id"])
            save_seen(seen)
        else:
            safe_result = html.escape(result)
            safe_link = html.escape(str(item["link"]), quote=True)
            message = (
                f"🚆 <b>БГ:ВОЗ (Центр ↔ Вук)</b>\n"
                f"{safe_result}\n\n"
                f"<a href='{safe_link}'>Подробнее</a> | <a href='{SITE_URL}'>Расписание</a>"
            )
            if send_to_telegram(message):
                print(f"Отправлено (ID {item['id']}): {result}")
                seen.add(item["id"])
                save_seen(seen)
            else:
                print(
                    f"Новость ID {item['id']} не отмечена как обработанная из-за сбоя отправки в Telegram"
                )
        time.sleep(2)


if __name__ == "__main__":
    main()
