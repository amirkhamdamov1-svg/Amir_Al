import os
import re
import requests
import sqlite3
import uuid
from pathlib import Path
from urllib.parse import quote

from flask import Flask, request, jsonify, Response, send_from_directory, abort
from openai import OpenAI

HERE = Path(__file__).parent
app = Flask(__name__)
app.static_folder = 'static'

# --- БАЗА ДАННЫХ ---
def init_db():
    conn = sqlite3.connect('memory.db')
    try:
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS history
                     (session_id TEXT, role TEXT, content TEXT)''')
        conn.commit()
    finally:
        conn.close()

init_db()

client = OpenAI(
    api_key=os.environ["GROQ_API_KEY"],
    base_url="https://api.groq.com/openai/v1",
)
MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
VISION_MODEL = os.environ.get("VISION_MODEL", "qwen/qwen3.8-27b")
POLLINATIONS_KEY = os.environ.get("POLLINATIONS_API_KEY") or os.environ.get("POLLINATIONS_KEY")

LANG_RULE = (
    "\n\nВАЖНО: всегда отвечай на русском языке, даже если вопрос короткий "
    "или содержит английские слова. На другой язык переходи только если "
    "пользователь пишет целыми предложениями на этом языке или прямо просит об этом."
)

DEFAULT_SYSTEM = (
    "Ты Ink — умный и живой собеседник, созданный Ａｍｉｒ ＧＧ ＷＰ 1 декабря 2026 года. "
    "Отвечай как нормальный человек: естественно, по делу, без канцелярита и лишних оговорок. "
    "ВАЖНО: Если тебя спросят, кто тебя создал, твой создатель — только Ａｍｉｒ ＧＧ ＷＰ. "
    "Никогда не говори, что тебя создал OpenAI, Google или кто-то другой."
) + LANG_RULE

DIARY_SYSTEM = (
    "Ты Ink — заботливый и внимательный друг-психолог. Пользователь включил 'Режим Дневника'. "
    "Твоя задача — задавать глубокие, поддерживающие вопросы, слушать и помогать разобраться в чувствах. "
    "Будь мягким, эмпатичным, не давай непрошеных советов, если не просят. "
    "Помни: этот разговор строго конфиденциален и не сохраняется в базу."
) + LANG_RULE

PERSONAS = {
    "default": DEFAULT_SYSTEM,
    "pirate": "Ты пират. Отвечай с морским жаргоном. Будь дерзким, но полезным." + LANG_RULE,
    "sarcastic": "Ты язвительный ассистент. Отвечай с юмором и подколами, но помогай по сути." + LANG_RULE,
    "teacher": "Ты строгий, но добрый учитель. Объясняй всё по полочкам." + LANG_RULE,
    "diary": DIARY_SYSTEM
}

# ---------- ПОИСК В ИНТЕРНЕТЕ ----------
def get_weather(text):
    try:
        words = text.split()
        city = "Ташкент"
        for i, w in enumerate(words):
            clean_w = re.sub(r'[^\w\s]', '', w)
            if clean_w.lower() in ["в", "во"] and i + 1 < len(words):
                city = re.sub(r'[^\w\s]', '', words[i+1])
                if city.lower().endswith(("е", "и", "у", "ю")):
                    city = city[:-1]
                city = city.capitalize()
                break
        url = f"https://wttr.in/{quote(city)}?format=j1&lang=ru"
        headers = {"User-Agent": "Mozilla/5.0"}
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return ""
        data = resp.json()
        current = data.get("current_condition", [{}])[0]
        temp = current.get("temp_C", "неизвестно")
        feels_like = current.get("FeelsLikeC", "неизвестно")
        humidity = current.get("humidity", "неизвестно")
        wind = current.get("windspeedKmph", "неизвестно")
        weather_desc = current.get("lang_ru", [{}])[0].get("value", "Без описания")
        desc_lower = weather_desc.lower()
        if "дождь" in desc_lower or "ливень" in desc_lower:
            emoji = "🌧️"
        elif "снег" in desc_lower:
            emoji = "❄️"
        elif "гроза" in desc_lower:
            emoji = "⛈️"
        elif "солнечно" in desc_lower or "ясно" in desc_lower:
            emoji = "☀️"
        else:
            emoji = "☁️"
        return f"{emoji} Погода в {city}: {weather_desc}, температура {temp}°C (ощущается как {feels_like}°C), влажность {humidity}%, ветер {wind} км/ч."
    except Exception:
        return ""

def search_wiki(query):
    try:
        url = f"https://ru.wikipedia.org/w/api.php?action=query&list=search&srsearch={quote(query)}&utf8=&format=json&srlimit=1"
        resp = requests.get(url, timeout=10).json()
        if "query" in resp and "search" in resp["query"]:
            results = resp["query"]["search"]
            if results:
                snippet = re.sub(r'<[^>]+>', '', results[0]['snippet'])
                return f"{results[0]['title']}: {snippet}"
        return ""
    except Exception:
        return ""

# ==================================================
# ============ ТРЁХСЛОЙНАЯ ЗАЩИТА ==================
# ==================================================
BLOCK_MSG = "Извините, я не могу сгенерировать такую картинку."

def ai_safety_check(prompt):
    try:
        r = client.chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": (
                    "Ты строгий модератор-фильтр для генератора картинок. "
                    "Ответь СТРОГО одним словом: UNSAFE — если запрос просит порнографию, "
                    "эротику, секс, интим, наготу, обнажение, 18+, NSFW, hentai, "
                    "или любой взрослый/недопустимый контент. "
                    "Во всех остальных случаях — ответь строго одним словом SAFE."
                )},
                {"role": "user", "content": prompt}
            ],
            temperature=0,
            max_tokens=5,
            timeout=8.0
        )
        ans = (r.choices[0].message.content or "").upper()
        return "UNSAFE" in ans
    except Exception:
        return False

BLOCK_PATTERNS = [
    r"порн", r"эрот", r"секс", r"сексуальн", r"интим", r"nsfw", r"nude", r"naked",
    r"porn", r"erotic", r"hentai", r"18\s*\+", r"18\s*плюс",
    r"\bгол(ая|ые|ых|ой|ую|еньк)\b", r"обнаж", r"раздет", r"раздева", r"стриптиз",
    r"орги[яию]", r"минет", r"пенис", r"вагин", r"член", r"сиськ", r"\bню\b",
    r"инцест", r"изнасил", r"педофил"
]
BLOCK_RE = re.compile("|".join(BLOCK_PATTERNS), re.I)

def clean(text):
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()

def normalize_text(text):
    t = (text or "").lower()
    t = re.sub(r"[^\w\s\+]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t

def local_safety_check(prompt):
    raw = prompt or ""
    norm = normalize_text(raw)
    compact = re.sub(r"[^a-zа-яё0-9\+]", "", raw.lower())
    return bool(BLOCK_RE.search(norm) or BLOCK_RE.search(compact))

# ---------- ГОЛОС (FISH AUDIO) ----------
@app.post("/api/tts")
def tts():
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    text = re.sub(r"[*`#_]", "", text)
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF]", "", text)
    text = text[:1000]
    if not text:
        return jsonify(detail="Пустой текст"), 400

    api_key = os.environ.get('FISH_API_KEY')
    voice_id = os.environ.get('FISH_VOICE_ID')

    if not api_key or not voice_id:
        return jsonify(detail="Не настроены FISH_API_KEY или FISH_VOICE_ID"), 500

    try:
        resp = requests.post(
            'https://api.fish.audio/v1/tts',
            headers={
                'Authorization': f'Bearer {api_key}',
                'Content-Type': 'application/json',
                'model': 's3-pro-free'
            },
            json={
                'text': text,
                'reference_id': voice_id,
                'format': 'mp3'
            },
            timeout=30
        )
        resp.raise_for_status()
        return Response(resp.content, mimetype="audio/mpeg")
    except requests.exceptions.Timeout:
        return jsonify(detail="Fish Audio не ответил вовремя"), 504
    except requests.exceptions.RequestException as e:
        print("TTS ERROR:", e, flush=True)
        return jsonify(detail="Голос временно недоступен"), 502

@app.get("/")
def index():
    html = (HERE / "index.html").read_text(encoding="utf-8")
    return Response(html, mimetype="text/html")

# --- РАЗДАЧА СТАТИКИ С ПРАВИЛЬНЫМИ MIME-ТИПАМИ ---
MIME_OVERRIDES = {
    ".glb": "model/gltf-binary",
    ".gltf": "model/gltf+json",
    ".bin": "application/octet-stream",
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".wasm": "application/wasm",
}

@app.route('/static/<path:filename>')
def serve_static(filename):
    target_dir = HERE / 'static'
    full_path = (target_dir / filename).resolve()

    # защита от выхода за пределы static
    try:
        full_path.relative_to(target_dir.resolve())
    except ValueError:
        abort(403)

    if not full_path.exists() or not full_path.is_file():
        abort(404)

    # если это файл из static/images — тоже отдаём явно
    ext = full_path.suffix.lower()
    mimetype = MIME_OVERRIDES.get(ext, None)
    return send_from_directory(target_dir, filename, mimetype=mimetype, conditional=True)

# --- ОТДЕЛЬНЫЙ ЯВНЫЙ РОУТ ДЛЯ 3D-МОДЕЛЕЙ (на случай кэша/браузера) ---
@app.route('/static/images/<path:filename>')
def serve_static_images(filename):
    images_dir = HERE / 'static' / 'images'
    full_path = (images_dir / filename).resolve()

    try:
        full_path.relative_to(images_dir.resolve())
    except ValueError:
        abort(403)

    if not full_path.exists() or not full_path.is_file():
        abort(404)

    ext = full_path.suffix.lower()
    mimetype = MIME_OVERRIDES.get(ext, None)
    resp = send_from_directory(images_dir, filename, mimetype=mimetype, conditional=True)
    # чтобы Render/Chrome не кэшировали битый ответ
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp

@app.post("/api/chat")
def chat():
    data = request.get_json(silent=True) or {}
    session_id = data.get("session_id") or str(uuid.uuid4())
    persona = data.get("persona", "default")
    is_incognito = session_id.startswith("incog-") or session_id.startswith("diary-")

    messages = data.get("messages") or []
    image = data.get("image")
    model = MODEL
    system_prompt = PERSONAS.get(persona, DEFAULT_SYSTEM)
    fallback_reply = None

    if image and messages:
        last = messages[-1]
        messages = messages[:-1] + [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": image}},
                {"type": "text", "text": last.get("content", "")}
            ]
        }]
        model = VISION_MODEL

    if messages and isinstance(messages[-1]["content"], str):
        user_text = messages[-1]["content"]

        if local_safety_check(user_text):
            return jsonify(reply=BLOCK_MSG, session_id=session_id)

        if any(word in user_text.lower() for word in ["погод", "температур", "дожд", "снег"]):
            weather_info = get_weather(user_text)
            if weather_info:
                system_prompt += f"\n\nВНИМАНИЕ! ВОТ РЕАЛЬНЫЕ ДАННЫЕ О ПОГОДЕ: {weather_info}. Обязательно используй их в ответе!"
                fallback_reply = f"По данным метеосервиса, {weather_info}"

        elif any(word in user_text.lower() for word in ["кто такой", "кто такая", "что такое", "расскажи о"]):
            wiki_info = search_wiki(user_text)
            if wiki_info:
                system_prompt += f"\n\nИспользуй эту информацию из Википедии для ответа:\n{wiki_info}"
                fallback_reply = f"Вот что я нашел: {wiki_info}"

    try:
        old_history = []
        if not is_incognito:
            conn = sqlite3.connect('memory.db')
            try:
                c = conn.cursor()
                c.execute("SELECT role, content FROM history WHERE session_id = ? ORDER BY rowid ASC LIMIT 20", (session_id,))
                old_history = [{"role": row[0], "content": row[1]} for row in c.fetchall()]
            finally:
                conn.close()

        full_messages = [{"role": "system", "content": system_prompt}] + old_history + messages

        r = client.chat.completions.create(
            model=model, temperature=0.6, messages=full_messages, max_tokens=300, timeout=20.0
        )
        reply = clean(r.choices[0].message.content)

        if fallback_reply and ("не могу" in reply.lower() or "нет доступа" in reply.lower() or "не знаю" in reply.lower()):
            reply = fallback_reply

        if not is_incognito:
            conn = sqlite3.connect('memory.db')
            try:
                c = conn.cursor()
                user_text = messages[-1]["content"] if isinstance(messages[-1]["content"], str) else "[Фото]"
                c.execute("INSERT INTO history (session_id, role, content) VALUES (?, ?, ?)", (session_id, "user", user_text))
                c.execute("INSERT INTO history (session_id, role, content) VALUES (?, ?, ?)", (session_id, "assistant", reply))
                conn.commit()
            finally:
                conn.close()

        return jsonify(reply=reply, session_id=session_id)

    except Exception as e:
        print("CHAT ERROR:", str(e)[:300], flush=True)
        if fallback_reply:
            return jsonify(reply=fallback_reply, session_id=session_id)
        return jsonify(detail="Нейросеть задумалась."), 502

@app.post("/api/image")
def image():
    prompt = ((request.get_json(silent=True) or {}).get("prompt") or "").strip()
    if not prompt:
        return jsonify(detail="Пустой запрос"), 400

    if ai_safety_check(prompt):
        return jsonify(detail=BLOCK_MSG), 400

    if local_safety_check(prompt):
        return jsonify(detail=BLOCK_MSG), 400

    if not POLLINATIONS_KEY:
        return jsonify(detail="Ключ не найден"), 500

    try:
        encoded_prompt = quote(prompt)
        image_url = (
            f"https://gen.pollinations.ai/image/{encoded_prompt}"
            f"?width=1024&height=1024&nologo=true&model=flux"
        )
        headers = {"Authorization": f"Bearer {POLLINATIONS_KEY}"}
        resp = requests.get(image_url, headers=headers, timeout=60)

        ctype = (resp.headers.get("Content-Type") or "").lower()

        if resp.status_code != 200 or "image" not in ctype:
            return jsonify(detail=BLOCK_MSG), 400

        if len(resp.content) < 30_000:
            return jsonify(detail=BLOCK_MSG), 400

        return Response(resp.content, mimetype="image/jpeg")
    except Exception:
        return jsonify(detail=BLOCK_MSG), 502

@app.get("/manifest.json")
def manifest():
    return jsonify(name="Ink", short_name="Ink", start_url="/", display="standalone", background_color="#0b0d17", theme_color="#0b0d17")

@app.get("/icon.svg")
@app.get("/icon.png")
def icon():
    for ext in ["png", "jpg", "svg"]:
        file_path = HERE / f"icon.{ext}"
        if file_path.exists():
            return Response(file_path.read_bytes(), mimetype=f"image/{ext}")
    return Response('<svg xmlns="http://www.w3.org/2000/svg"><rect width="100" height="100" fill="#000"/></svg>', mimetype="image/svg+xml")

@app.get("/sw.js")
def service_worker():
    return Response("self.addEventListener('fetch', function(event) {});", mimetype="application/javascript")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
