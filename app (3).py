import os
import re
import random
from pathlib import Path
from urllib.parse import quote

from flask import Flask, request, jsonify, send_from_directory, Response
from openai import OpenAI

HERE = Path(__file__).parent
app = Flask(__name__)

client = OpenAI(
    api_key=os.environ["GROQ_API_KEY"],
    base_url="https://api.groq.com/openai/v1",
)
MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
VISION_MODEL = os.environ.get("VISION_MODEL", "qwen/qwen3.8-27b")
IMAGE_BASE = os.environ.get("IMAGE_BASE", "https://image.pollinations.ai/prompt")

SYSTEM = os.environ.get(
    "SYSTEM_PROMPT",
    "Ты Amir AI — умный и живой собеседник. Отвечай на языке пользователя "
    "как нормальный человек: естественно, по делу, без канцелярита и лишних "
    "оговорок. На простые вопросы отвечай коротко и прямо, на сложные — "
    "подробнее. Не повторяй вопрос, не извиняйся без причины. Если чего-то "
    "не знаешь, так и скажи.",
)


def clean(text):
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()


@app.get("/")
def index():
    return send_from_directory(HERE, "index.html")


@app.post("/api/chat")
def chat():
    data = request.get_json(silent=True) or {}
    history = (data.get("messages") or [])[-30:]
    image = data.get("image")
    model = MODEL
    if image and history:
        last = history[-1]
        history = history[:-1] + [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": image}},
                {"type": "text", "text": last.get("content", "")},
            ],
        }]
        model = VISION_MODEL
    try:
        r = client.chat.completions.create(
            model=model,
            temperature=0.8,
            messages=[{"role": "system", "content": SYSTEM}] + history,
        )
        return jsonify(reply=clean(r.choices[0].message.content))
    except Exception as e:
        return jsonify(detail=f"Ошибка модели: {str(e)[:200]}"), 502


@app.post("/api/image")
def image():
    prompt = ((request.get_json(silent=True) or {}).get("prompt") or "").strip()
    if not prompt:
        return jsonify(detail="Пустой запрос"), 400
    en = prompt
    try:  # переводим просьбу в хорошее английское описание
        r = client.chat.completions.create(
            model=MODEL,
            temperature=0.7,
            max_tokens=120,
            messages=[
                {"role": "system", "content": (
                    "Преврати просьбу пользователя в короткое подробное описание "
                    "картинки на английском для генератора изображений. Убери слова "
                    "вроде 'нарисуй'. Ответь только описанием.")},
                {"role": "user", "content": prompt},
            ],
        )
        en = clean(r.choices[0].message.content) or prompt
    except Exception:
        pass
    url = f"{IMAGE_BASE}/{quote(en, safe='')}?width=1024&height=1024&nologo=true&seed={random.randint(1, 10**6)}"
    return jsonify(url=url)


@app.get("/manifest.json")
def manifest():
    return jsonify(
        name="Amir AI", short_name="Amir AI", start_url="/", display="standalone",
        background_color="#0b0d17", theme_color="#0b0d17",
        icons=[{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
    )


@app.get("/icon.svg")
def icon():
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
           '<rect width="512" height="512" rx="112" fill="#0b0d17"/>'
           '<text x="256" y="330" font-size="260" font-family="sans-serif" '
           'font-weight="700" text-anchor="middle" fill="#8b7cff">A</text></svg>')
    return Response(svg, mimetype="image/svg+xml")
