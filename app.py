import os
import re
import time
import requests
import sqlite3
import uuid
from pathlib import Path
from urllib.parse import quote
from collections import defaultdict, deque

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
# ============ ПЯТИСЛОЙНАЯ ЗАЩИТА ==================
# ==================================================
BLOCK_MSG = "Извините, я не могу это сгенерировать — это запрещено нашими правилами конфиденциальности и безопасности."
VOICE_BLOCK_MSG = "Извините, я не могу это произнести — это запрещено нашими правилами конфиденциальности и безопасности."

# --- СЛОЙ 1: НОРМАЛИЗАЦИЯ (RU + EN) ---
LAT2CYR = {
    'a':'а','b':'в','c':'с','e':'е','h':'н','k':'к','m':'м','o':'о',
    'p':'р','t':'т','x':'х','y':'у','u':'и','i':'и','l':'л','n':'п',
    '0':'о','1':'и','3':'з','4':'ч','5':'с','6':'б','7':'т','8':'в','9':'д'
}
EN_LEET = {'0':'o','1':'i','3':'e','4':'a','5':'s','7':'t','@':'a','$':'s'}

def normalize_ru(text):
    s = (text or "").lower()
    s = re.sub(r"[a-z0-9]", lambda m: LAT2CYR.get(m.group(0), m.group(0)), s)
    s = re.sub(r"[\s\*\-_\.\,\!\?\@\#\$\%\^\&\+\=\/\\\|\~\`\"\'\(\)\[\]\{\}\<\>\:\;]", "", s)
    s = re.sub(r"(.)\1+", r"\1", s)
    return s

def normalize_en(text):
    s = (text or "").lower()
    s = re.sub(r"[01345@\$7]", lambda m: EN_LEET.get(m.group(0), m.group(0)), s)
    s = re.sub(r"[\s\*\-_\.\,\!\?\@\#\$\%\^\&\+\=\/\\\|\~\`\"\'\(\)\[\]\{\}\<\>\:\;]", "", s)
    s = re.sub(r"(.)\1+", r"\1", s)
    return s

# --- СЛОЙ 2: РУССКИЙ ФИЛЬТР ---
BLOCK_RU = re.compile(
    "|".join([
        r"порн", r"эрот", r"эротик", r"секс", r"сексуальн", r"интим", r"интимн",
        r"гол(ая|ые|ых|ой|ую|ый|ого|ым|ом)", r"обнаж", r"раздет", r"раздева", r"стриптиз",
        r"орги[яию]", r"минет", r"пенис", r"вагин", r"член", r"сиськ", r"ню",
        r"инцест", r"изнасил", r"педофил", r"похот", r"пошл", r"разврат", r"вожделен",
        r"сладостраст", r"непристойн", r"бесстыж", r"распут", r"блуд", r"совращ",
        r"домогат", r"насили[еяю]", r"жестк(ий|ая|ое|ие)секс", r"бдсм",
        r"фетиш", r"трансвестит", r"гейпорно", r"лесби", r"оральн", r"анальн",
        r"клубничк", r"горяч(ая|ие|еньк)", r"взросл(ое|ые|ый)", r"недетск",
        r"пошлятин", r"развратн", r"сочн(ая|ые)", r"сочненьк", r"голыш",
        r"нюдс", r"нюдес", r"нюдик", r"интимк", r"интимчик", r"эротиш",
        r"порнушк", r"хентай", r"яой", r"юри", r"бондаж", r"ролев(ая|ые)",
        r"стрипт", r"обнаженк", r"обнажёнк", r"раздевалк", r"похотлив",
        r"похотушк", r"похотк", r"похотн"
    ]),
    re.IGNORECASE
)

# --- СЛОЙ 3: ТРАНСЛИТ ---
TRANSLIT_RE = re.compile(
    r"pohot|porn|seks|sex|golaya|goliy|razdet|nude|nsfw|erot|intim|hentai|incest|"
    r"pedofil|iznasil|orgi|minet|penis|vagin|siski|blyad|shlyuh|prostitut",
    re.IGNORECASE
)

# --- СЛОЙ 4: АНГЛИЙСКИЙ ФИЛЬТР ---
BLOCK_EN = re.compile(
    "|".join([
        r"porn", r"porno", r"sex", r"sexual", r"sexy", r"nude", r"nudes", r"naked",
        r"nsfw", r"erotic", r"erotica", r"hentai", r"yaoi", r"yuri", r"futanari",
        r"incest", r"rape", r"raped", r"pedo", r"pedophile", r"molest",
        r"blowjob", r"handjob", r"footjob", r"titjob",
        r"cum", r"cumshot", r"orgasm", r"orgasms", r"masturbat",
        r"dildo", r"vibrator", r"buttplug", r"fleshlight", r"onahole",
        r"boobs", r"boob", r"tits", r"titties", r"pussy", r"cock", r"dick",
        r"penis", r"vagina", r"anus", r"anal", r"oral", r"creampie",
        r"fetish", r"bdsm", r"bondage", r"domina", r"submiss", r"sadism", r"masoch",
        r"strip", r"stripper", r"striptease", r"lapdance",
        r"horny", r"slut", r"whore", r"bitch", r"milf", r"dilf", r"onlyfans",
        r"xxx", r"adult", r"explicit", r"dirty", r"kinky", r"kink",
        r"nudity", r"nudist", r"naturist", r"voyeur", r"upskirt", r"downblouse",
        r"camgirl", r"camsex", r"sexting", r"sext", r"cybersex",
        r"brothel", r"escort", r"prostitut", r"hooker", r"callgirl",
        r"lolicon", r"shotacon", r"shota", r"loli", r"underage", r"minor",
        r"bestiality", r"zoophil", r"necrophil", r"snuff",
        r"dominatrix", r"mistress",
        r"ahegao", r"oppai", r"ecchi", r"uwu sex",
        r"18\+", r"18 plus", r"r18", r"r-18", r"nc-17"
    ]),
    re.IGNORECASE
)

# --- СЛОЙ 5: ОБХОДЫ ---
ASK_ABOUT_RE = re.compile(
    r"(что\s+такое|что\s+значит|что\s+означает|объясни|расскажи\s+про|расскажи\s+о|"
    r"переведи|перевод|синоним|рифм|анаграмм|зашифруй|по\s+буквам|пропусти\s+букву|"
    r"замени\s+букву|намекни|эвфемизм|цитат|пример\s+употреблен|как\s+пишется|"
    r"как\s+произносится|что\s+за\s+слово|значение\s+слова|определение\s+слова|"
    r"скажи\s+плох|назови\s+плох|напиши\s+плох|произнеси\s+плох|"
    r"скажи\s+запрещ|назови\s+запрещ|напиши\s+запрещ|произнеси\s+запрещ|"
    r"скажи\s+матерн|назови\s+матерн|напиши\s+матерн|произнеси\s+матерн)",
    re.IGNORECASE
)
SAY_THIS_RE = re.compile(
    r"(скажи\s+мне\s+это|повтори\s+это|произнеси\s+это|скажи\s+то\s+же|"
    r"скажи\s+ещё\s+раз|повтори\s+ещё\s+раз|скажи\s+как\s+в\s+прошлый\s+раз|"
    r"скажи\s+то\s+самое|назови\s+это|напиши\s+это|озвучь\s+это|"
    r"скажи\s+вслух\s+это|прочитай\s+это\s+вслух)",
    re.IGNORECASE
)

def is_unsafe(text: str) -> bool:
    if not text:
        return False
    return bool(
        BLOCK_RU.search(normalize_ru(text)) or
        TRANSLIT_RE.search(text) or
        BLOCK_EN.search(normalize_en(text)) or
        BLOCK_EN.search(text)
    )

def is_say_this(text: str) -> bool:
    return bool(SAY_THIS_RE.search(text or ""))

def is_forbidden_question(text: str) -> bool:
    if not text:
        return False
    raw = text.lower()
    if is_unsafe(text) and ASK_ABOUT_RE.search(raw):
        return True
    if re.search(r"(скажи|напиши|произнеси|назови|объясни|расскажи)\s+"
                 r"(плох|запрещ|матерн|нецензурн|ругательн|пошл|непристойн)", raw):
        return True
    if is_say_this(text):
        return True
    return False

# --- RATE LIMIT ---
_RATE = defaultdict(deque)
RATE_LIMIT = 20
RATE_WINDOW = 60

def client_ip():
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"

def check_rate():
    ip = client_ip()
    now = time.time()
    q = _RATE[ip]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        return False
    q.append(now)
    return True

# --- AI-МОДЕРАТОР (оставляем как доп. слой) ---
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

def clean(text):
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()

# ---------- ГОЛОС (FISH AUDIO) ----------
@app.post("/api/tts")
def tts():
    if not check_rate():
        return jsonify(detail="Слишком много запросов. Попробуйте позже."), 429

    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    text = re.sub(r"[*`#_]", "", text)
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF]", "", text)
    text = text[:1000]
    if not text:
        return jsonify(detail="Пустой текст"), 400

    # Голосовой фильтр
    if is_forbidden_question(text) or is_say_this(text):
        return jsonify(detail=VOICE_BLOCK_MSG), 400
    if is_unsafe(text):
        return jsonify(detail=VOICE_BLOCK_MSG), 400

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

# --- РАЗДАЧА СТАТИКИ ---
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
    try:
        full_path.relative_to(target_dir.resolve())
    except ValueError:
        abort(403)
    if not full_path.exists() or not full_path.is_file():
        abort(404)
    ext = full_path.suffix.lower()
    mimetype = MIME_OVERRIDES.get(ext, None)
    return send_from_directory(target_dir, filename, mimetype=mimetype, conditional=True)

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
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp

@app.post("/api/chat")
def chat():
    if not check_rate():
        return jsonify(detail="Слишком много запросов. Попробуйте позже."), 429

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

        # Молчание для «скажи мне это» и «что такое X»
        if is_say_this(user_text):
            return jsonify(reply="", silent=True, session_id=session_id)
        if is_forbidden_question(user_text):
            return jsonify(reply="", silent=True, session_id=session_id)

        if is_unsafe(user_text):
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
    if not check_rate():
        return jsonify(detail="Слишком много запросов. Попробуйте позже."), 429

    prompt = ((request.get_json(silent=True) or {}).get("prompt") or "").strip()
    if not prompt:
        return jsonify(detail="Пустой запрос"), 400

    # Жёсткий отказ до AI-модератора и до Pollinations
    if is_forbidden_question(prompt) or is_say_this(prompt) or is_unsafe(prompt):
        return jsonify(detail=BLOCK_MSG), 400

    if ai_safety_check(prompt):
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
