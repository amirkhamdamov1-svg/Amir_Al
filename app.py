import os
import re
import asyncio
import requests
import sqlite3
import uuid
from pathlib import Path
from urllib.parse import quote

from flask import Flask, request, jsonify, Response
from openai import OpenAI

HERE = Path(__file__).parent
app = Flask(__name__)

# --- БАЗА ДАННЫХ ---
def init_db():
    conn = sqlite3.connect('memory.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS history
                 (session_id TEXT, role TEXT, content TEXT)''')
    conn.commit()
    conn.close()

init_db()

client = OpenAI(
    api_key=os.environ["GROQ_API_KEY"],
    base_url="https://api.groq.com/openai/v1",
)
MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
VISION_MODEL = os.environ.get("VISION_MODEL", "qwen/qwen3.8-27b")

POLLINATIONS_KEY = os.environ.get("POLLINATIONS_API_KEY") or os.environ.get("POLLINATIONS_KEY")
TTS_VOICE = os.environ.get("TTS_VOICE", "ru-RU-SvetlanaNeural")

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

PERSONAS = {
    "default": DEFAULT_SYSTEM,
    "pirate": "Ты пират. Отвечай с морским жаргоном. Будь дерзким, но полезным." + LANG_RULE,
    "sarcastic": "Ты язвительный ассистент. Отвечай с юмором и подколами, но помогай по сути." + LANG_RULE,
    "teacher": "Ты строгий, но добрый учитель. Объясняй всё по полочкам." + LANG_RULE
}

# ---------- ПОИСК В ИНТЕРНЕТЕ (ПОГОДА И ВИКИПЕДИЯ) ----------
def get_weather(text):
    try:
        words = text.split()
        city = "Ташкент"
        
        for i, w in enumerate(words):
            clean_w = re.sub(r'[^\w\s]', '', w)
            if clean_w.lower() in ["в", "во"] and i + 1 < len(words):
                city = re.sub(r'[^\w\s]', '', words[i+1])
                if city.lower().endswith("е"): city = city[:-1]
                if city.lower().endswith("и"): city = city[:-1]
                city = city.capitalize()
                break
        
        # 1. Геокодинг (получаем координаты)
        geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={quote(city)}&count=1&language=ru&format=json"
        geo_resp = requests.get(geo_url, timeout=10).json()
        
        if "results" not in geo_resp or not geo_resp["results"]:
            # Пробуем без последней буквы
            geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={quote(city[:-1])}&count=1&language=ru&format=json"
            geo_resp = requests.get(geo_url, timeout=10).json()
            
        if "results" not in geo_resp or not geo_resp["results"]:
            print(f"WEATHER ERROR: Город {city} не найден", flush=True)
            return ""
            
        lat = geo_resp["results"][0]["latitude"]
        lon = geo_resp["results"][0]["longitude"]
        city_name = geo_resp["results"][0]["name"]
        
        # 2. Запрос погоды (ПРОСТОЙ И НАДЕЖНЫЙ)
        weather_url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current_weather=true"
        print(f"DEBUG WEATHER URL: {weather_url}", flush=True)
        w_resp = requests.get(weather_url, timeout=10).json()
        print(f"DEBUG WEATHER RESPONSE: {w_resp}", flush=True) # <-- ЭТО ПОКАЖЕТ, ЧТО ПРИХОДИТ
        
        # 3. Парсим данные
        current = w_resp.get("current_weather", {})
        temp = current.get("temperature", "неизвестно")
        wind = current.get("windspeed", "неизвестно")
        code = current.get("weathercode", None)
        
        if code is None: weather_desc = "Без описания"
        elif code == 0: weather_desc = "Ясно"
        elif code in [1, 2, 3]: weather_desc = "Облачно"
        elif code in [51, 53, 55, 61, 63, 65]: weather_desc = "Дождь"
        elif code in [71, 73, 75]: weather_desc = "Снег"
        elif code >= 95: weather_desc = "Гроза"
        else: weather_desc = "Переменная облачность"
        
        return f"Погода в {city_name}: {weather_desc}, {temp}°C, ветер {wind} км/ч."
    except Exception as e:
        print(f"WEATHER ERROR: {e}", flush=True)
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
    except Exception as e:
        print(f"WIKI ERROR: {e}", flush=True)
        return ""

# ---------- ГОЛОС ----------
async def _tts(text, voice):
    try:
        import edge_tts
        comm = edge_tts.Communicate(text, voice, rate="-6%", pitch="+3Hz")
        buf = bytearray()
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                buf.extend(chunk["data"])
        return bytes(buf)
    except Exception as e:
        print("TTS ERROR:", str(e)[:300], flush=True)
        return None

@app.post("/api/tts")
def tts():
    text = ((request.get_json(silent=True) or {}).get("text") or "").strip()
    text = re.sub(r"[*`#_]", "", text)
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF]", "", text)
    text = text[:1000] 
    if not text: return jsonify(detail="Пустой текст"), 400
    try:
        audio = asyncio.run(_tts(text, TTS_VOICE))
        if not audio: raise RuntimeError("empty audio")
        return Response(audio, mimetype="audio/mpeg")
    except Exception as e:
        return jsonify(detail="Голос временно недоступен"), 502

# ---------- ФИЛЬТР ----------
BLOCK_RE = re.compile(r"(порн|эротик|секс|интим|nsfw|nude|porn|erotic|hentai|18\+)", re.I)
BLOCK_MSG = "Запрос заблокирован фильтром."

def clean(text): return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
def check(text):
    if BLOCK_RE.search(text or ""): return "unsafe"
    return "safe"

@app.get("/")
def index():
    html = (HERE / "index.html").read_text(encoding="utf-8")
    return Response(html, mimetype="text/html")

@app.post("/api/chat")
def chat():
    data = request.get_json(silent=True) or {}
    session_id = data.get("session_id") or str(uuid.uuid4())
    persona = data.get("persona", "default")
    is_incognito = session_id.startswith("incog-")
    
    messages = data.get("messages") or []
    image = data.get("image")
    model = MODEL
    system_prompt = PERSONAS.get(persona, DEFAULT_SYSTEM)
    fallback_reply = None

    if image and messages:
        last = messages[-1]
        messages = messages[:-1] + [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": image}}, {"type": "text", "text": last.get("content", "")}]}]
        model = VISION_MODEL

    # --- ЛОГИКА ПОИСКА ---
    if messages and isinstance(messages[-1]["content"], str):
        user_text = messages[-1]["content"]
        
        if any(word in user_text.lower() for word in ["погод", "температур", "дожд", "снег"]):
            print(f"🔍 Запрос погоды: {user_text}", flush=True)
            weather_info = get_weather(user_text)
            if weather_info:
                system_prompt += f"\n\nВНИМАНИЕ! ВОТ РЕАЛЬНЫЕ ДАННЫЕ О ПОГОДЕ: {weather_info}. Обязательно используй их в ответе!"
                fallback_reply = f"По данным метеосервиса, {weather_info}"
            else:
                system_prompt += "\n\n(Примечание: не удалось получить данные о погоде)."
        
        elif any(word in user_text.lower() for word in ["кто такой", "кто такая", "что такое", "расскажи о"]):
            print(f"🔍 Запрос Википедии: {user_text}", flush=True)
            wiki_info = search_wiki(user_text)
            if wiki_info:
                system_prompt += f"\n\nИспользуй эту информацию из Википедии для ответа:\n{wiki_info}"
                fallback_reply = f"Вот что я нашел: {wiki_info}"

    try:
        old_history = []
        if not is_incognito:
            conn = sqlite3.connect('memory.db')
            c = conn.cursor()
            c.execute("SELECT role, content FROM history WHERE session_id = ? ORDER BY rowid ASC LIMIT 20", (session_id,))
            old_history = [{"role": row[0], "content": row[1]} for row in c.fetchall()]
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
            c = conn.cursor()
            user_text = messages[-1]["content"] if isinstance(messages[-1]["content"], str) else "[Фото]"
            c.execute("INSERT INTO history (session_id, role, content) VALUES (?, ?, ?)", (session_id, "user", user_text))
            c.execute("INSERT INTO history (session_id, role, content) VALUES (?, ?, ?)", (session_id, "assistant", reply))
            conn.commit()
            conn.close()

        return jsonify(reply=reply, session_id=session_id)
        
    except Exception as e:
        print("CHAT ERROR:", str(e)[:300], flush=True)
        if fallback_reply: return jsonify(reply=fallback_reply, session_id=session_id)
        return jsonify(detail="Нейросеть задумалась."), 502

@app.post("/api/image")
def image():
    prompt = ((request.get_json(silent=True) or {}).get("prompt") or "").strip()
    if not prompt: return jsonify(detail="Пустой запрос"), 400
    if check(prompt) == "unsafe": return jsonify(detail=BLOCK_MSG), 400
    if not POLLINATIONS_KEY: return jsonify(detail="Ключ не найден"), 500
    try:
        encoded_prompt = quote(prompt)
        image_url = f"https://gen.pollinations.ai/image/{encoded_prompt}?width=1024&height=1024&nologo=true&model=flux"
        headers = {"Authorization": f"Bearer {POLLINATIONS_KEY}"}
        resp = requests.get(image_url, headers=headers, timeout=60)
        if resp.status_code == 200: return Response(resp.content, mimetype="image/jpeg")
        else: return jsonify(detail="Ошибка картинок"), 502
    except Exception: return jsonify(detail="Ошибка сети"), 502

@app.get("/manifest.json")
def manifest():
    return jsonify(name="Ink", short_name="Ink", start_url="/", display="standalone", background_color="#0b0d17", theme_color="#0b0d17")

@app.get("/icon.svg")
@app.get("/icon.png")
def icon():
    for ext in ["png", "jpg", "svg"]:
        file_path = HERE / f"icon.{ext}"
        if file_path.exists(): return Response(file_path.read_bytes(), mimetype=f"image/{ext}")
    return Response('<svg xmlns="http://www.w3.org/2000/svg"><rect width="100" height="100" fill="#000"/></svg>', mimetype="image/svg+xml")

@app.get("/sw.js")
def service_worker():
    return Response("self.addEventListener('fetch', function(event) {});", mimetype="application/javascript")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
