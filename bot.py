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
SCHEDULE_FILE = "schedule.json"

START_HOUR = 6             # Начало работы: 06:00
END_HOUR = 21              # Конец работы: 21:00
REQUEST_DELAY = 5
MAX_RETRIES = 3
TIMEZONE = ZoneInfo("Europe/Belgrade")

client = genai.Client(api_key=GEMINI_API_KEY)


def load_schedule():
    with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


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

    prompt = f"""
Ты — диспетчер-информатор для сотрудников, пользующихся участком железной дороги «Белград Центр (Прокоп) — Вуков споменик» (и обратно).

У тебя есть СПРАВОЧНИК поездов, проходящих этот участок:
{schedule_str}

ЗАДАЧА:
1. Найди в тексте новости ВСЕ номера поездов (например: 8010, 8305, 6001 и т.д.).
2. Сверь найденные номера со СПРАВОЧНИКОМ:
   - Если в новости упоминаются ТОЛЬКО поезда, которых НЕТ в справочнике (например, поезда в Ниш, Суботицу, Валево, Лазаревац-Земун мимо Вука, или отмены только на участке Крняча — Овча без затрагивания Прокоп — Вуков споменик) -> верни строго одно слово: SKIP
   - Исключение: если новость про перекрытие/ремонт/сбой именно на перегоне или станциях «Beograd centar», «Vukov spomenik», «Karađorđev park», «Pančevački most» -> НЕ пропускай, переведи и начни с ⚠️ ИЗМЕНЕНИЕ:
3. Если в новости есть хотя бы один поезд из СПРАВОЧНИКА:
   - Выведи ТОЛЬКО те поезда из новости, которые есть в СПРАВОЧНИКЕ (остальные поезда из той же новости, которых нет в справочнике, не выводи).
   - Для каждого поезда обязательно укажи время прохождения станций «Белград Центр» и «Вуков споменик» строго из СПРАВОЧНИКА (в порядке следования поезда: если dir="bg_to_vuk", сначала Белград Центр, потом Вуков споменик; если dir="vuk_to_bg", сначала Вуков споменик, потом Белград Центр).

ФОРМАТ ОТВЕТА (СТРОГО):
Первая строка начинается с ключевого слова:
- ❌ ОТМЕНА: (если поезда отменены полностью или на участке Прокоп — Вук)
- ⏳ ОПОЗДАНИЕ: (если задержка)
- 🚌 ЗАМЕНА: (если автобус)
- ⚠️ ИЗМЕНЕНИЕ: (если прочие изменения на участке)

Пример вывода для одного или нескольких поездов:
❌ ОТМЕНА: по техническим причинам не пойдут поезда:
- № 8010 (Овча — Батайница) | Вуков споменик: 08:25 → Белград Центр: 08:31
- № 8005 (Батайница — Овча) | Белград Центр: 07:31 → Вуков споменик: 07:37

Текст новости:
{serbian_text}
"""
    res = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
    )
    return res.text.strip()


def send_to_telegram(text: str):
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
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
            print(f"Отправлено в {chat_id}")
        except Exception as e:
            print(f"Ошибка отправки в {chat_id}: {e}")


def main():
    now = datetime.now(TIMEZONE)
    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] Проверка для рабочего чата...")

    if not (START_HOUR <= now.hour < END_HOUR):
        print("Ночной режим. Выход.")
        return

    schedule_data = load_schedule()
    seen = load_seen()
    news_list = get_latest_news()
    new_items = [item for item in news_list if item["id"] not in seen]

    for item in new_items:
        result = filter_and_format(item["text"], schedule_data)
        if result == "SKIP" or result.startswith("SKIP"):
            print(f"Пропущено (ID {item['id']} — не касается участка Прокоп-Вук)")
        else:
            message = (
                f"🚆 <b>БГ:ВОЗ (Центр ↔ Вук)</b>\n"
                f"{result}\n\n"
                f"<a href='{item['link']}'>Подробнее</a>"
            )
            send_to_telegram(message)
            print(f"Отправлено (ID {item['id']}): {result}")

        seen.add(item["id"])
        save_seen(seen)
        time.sleep(2)


if __name__ == "__main__":
    main()
