import os
import re
import random
import asyncio
import requests
import sqlite3
import uuid
from pathlib import Path
from urllib.parse import quote
from duckduckgo_search import DDGS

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
    "Отвечай как нормальный человек: естественно, по делу, без канцелярита и лишних оговорок, можно с лёгким "
    "юмором. На простые вопросы отвечай коротко и прямо, на сложные — подробнее. Не повторяй вопрос, "
    "не извиняйся без причины. Если чего-то не знаешь, так и скажи. "
    "ВАЖНО: Если тебя спросят, кто тебя создал, твой создатель — только Ａｍｉｒ ＧＧ ＷＰ. "
    "Если спросят, когда ты был создан, отвечай: '1 декабря 2026 года'. "
    "Никогда не говори, что тебя создал OpenAI, Google или кто-то другой."
) + LANG_RULE

PERSONAS = {
    "default": DEFAULT_SYSTEM,
    "pirate": "Ты пират. Отвечай с морским жаргоном (йо-хо-хо, сухопутная крыса, тысяча чертей, штурвал). Будь дерзким, но полезным." + LANG_RULE,
    "sarcastic": "Ты язвительный и саркастичный ассистент. Отвечай с юмором, легкими подколами и иронией, но по сути вопроса всегда помогай." + LANG_RULE,
    "teacher": "Ты строгий, но добрый учитель. Объясняй всё по полочкам, как для школьника, приводи примеры и хвали за старание." + LANG_RULE
}

# ---------- ПОИСК В ИНТЕРНЕТЕ ----------
def search_web(query):
    try:
        # Ищем на русском языке
        results = DDGS().text(query, max_results=3, region="ru-ru")
        if not results:
            return ""
        
        context = "Вот актуальная информация из интернета:\n"
        for r in results:
            context += f"- {r['title']}: {r['body']}\n"
        return context
    except Exception as e:
        print(f"SEARCH ERROR: {e}", flush=True)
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
    
    if not text:
        return jsonify(detail="Пустой текст"), 400
    try:
        audio = asyncio.run(_tts(text, TTS_VOICE))
        if not audio:
            raise RuntimeError("empty audio")
        return Response(audio, mimetype="audio/mpeg")
    except Exception as e:
        print("TTS ERROR:", str(e)[:300], flush=True)
        return jsonify(detail="Голос временно недоступен"), 502

# ---------- ФИЛЬТР ----------
BLOCK_RE = re.compile(
    r"(порн|эротик|эротич|обнаж|голая|голый|голые|голое|голую|голых|голой|"
    r"секс|интим|стриптиз|nsfw|18\+|\bnude|naked|\bporn|erotic|hentai|topless|"
    r"lingerie|fetish|bdsm|nipple|genital|penis|vagina|\bsex|\brape|изнасил|"
    r"\bloli|лоли|shota|шота|нижнее\s+бельё|нижнее\s+белье)",
    re.I,
)
BLOCK_MSG = "Такой запрос заблокирован фильтром безопасности. Попробуйте другое описание."
UNAVAILABLE_MSG = "Проверка безопасности сейчас недоступна. Попробуйте через минуту."

def clean(text):
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()

def check(text):
    if BLOCK_RE.search(text or ""):
        return "unsafe"
    for _ in range(3):
        try:
            r = client.chat.completions.create(
                model=MODEL, temperature=0, max_tokens=600,
                messages=[
                    {"role": "system", "content": "Ты модератор. Отвечай только SAFE или UNSAFE."},
                    {"role": "user", "content": text},
                ],
            )
            v = clean(r.choices[0].message.content).upper()
            if "UNSAFE" in v: return "unsafe"
            if "SAFE" in v: return "safe"
        except Exception: pass
    return "error"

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

    if image and messages:
        last = messages[-1]
        messages = messages[:-1] + [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": image}},
                {"type": "text", "text": last.get("content", "")},
            ],
        }]
        model = VISION_MODEL

    # --- ПОИСК В ИНТЕРНЕТЕ (ОБНОВЛЕННЫЕ СЛОВА) ---
    if messages and isinstance(messages[-1]["content"], str):
        user_text = messages[-1]["content"].lower()
        
        # Добавили все формы слова "погода" и другие важные запросы
        search_triggers = ["погод", "курс", "доллар", "евро", "новост", "что происходит", "кто такой", "кто такая", "сколько лет", "сегодня", "сейчас", "последние события"]
        
        if any(word in user_text for word in search_triggers):
            print(f"🔍 Поиск в интернете: {user_text}", flush=True)
            web_context = search_web(user_text)
            if web_context:
                system_prompt += f"\n\nИСПОЛЬЗУЙ ЭТУ ИНФОРМАЦИЮ ДЛЯ ОТВЕТА (она актуальна на сегодня, 2026 год):\n{web_context}"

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
            model=model, temperature=0.7, messages=full_messages, max_tokens=300, timeout=20.0
        )
        reply = clean(r.choices[0].message.content)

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
        return jsonify(detail="Нейросеть задумалась. Попробуйте еще раз."), 502

@app.post("/api/image")
def image():
    prompt = ((request.get_json(silent=True) or {}).get("prompt") or "").strip()
    if not prompt: return jsonify(detail="Пустой запрос"), 400
    prompt = prompt[:500]

    res = check(prompt)
    if res == "unsafe": return jsonify(detail=BLOCK_MSG), 400
    if res == "error": return jsonify(detail=UNAVAILABLE_MSG), 503

    en = ""
    for _ in range(2):
        try:
            r = client.chat.completions.create(
                model=MODEL, temperature=0.3, max_tokens=800,
                messages=[
                    {"role": "system", "content": "Переведи в промпт на английском. Если контент 18+, ответь BLOCKED."},
                    {"role": "user", "content": prompt},
                ],
            )
            en = clean(r.choices[0].message.content)
            if en: break
        except Exception: pass

    if not en: return jsonify(detail=UNAVAILABLE_MSG), 502
    if en.upper().startswith("BLOCKED"): return jsonify(detail=BLOCK_MSG), 400

    res = check(en)
    if res == "unsafe": return jsonify(detail=BLOCK_MSG), 400
    if res == "error": return jsonify(detail=UNAVAILABLE_MSG), 503

    if not POLLINATIONS_KEY: return jsonify(detail="Ключ Pollinations не найден."), 500

    try:
        encoded_prompt = quote(en)
        image_url = f"https://gen.pollinations.ai/image/{encoded_prompt}?width=1024&height=1024&nologo=true&model=flux"
        headers = {"Authorization": f"Bearer {POLLINATIONS_KEY}"}
        resp = requests.get(image_url, headers=headers, timeout=60, allow_redirects=True)
        if resp.status_code == 200: return Response(resp.content, mimetype="image/jpeg")
        else: return jsonify(detail=f"Ошибка сервиса картинок."), 502
    except requests.exceptions.RequestException: return jsonify(detail="Ошибка сети."), 502

@app.get("/manifest.json")
def manifest():
    return jsonify(
        name="Ink", short_name="Ink", description="Умный ИИ-ассистент Ink.",
        lang="ru", start_url="/", display="standalone",
        background_color="#0b0d17", theme_color="#0b0d17",
        icons=[{"src": "/icon.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}]
    )

@app.get("/icon.svg")
@app.get("/icon.png")
def icon():
    for ext in ["png", "jpg", "jpeg", "webp", "svg"]:
        file_path = HERE / f"icon.{ext}"
        if file_path.exists():
            return Response(file_path.read_bytes(), mimetype=f"image/{ext}")
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" rx="112" fill="#0b0d17"/></svg>'
    return Response(svg, mimetype="image/svg+xml")

@app.get("/sw.js")
def service_worker():
    return Response("self.addEventListener('fetch', function(event) {});", mimetype="application/javascript")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
