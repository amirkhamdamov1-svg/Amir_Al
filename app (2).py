import os
from flask import Flask, request, jsonify, render_template_string
from openai import OpenAI

app = Flask(__name__)
client = OpenAI(
    api_key=os.environ["GROQ_API_KEY"],
    base_url="https://api.groq.com/openai/v1",
)
MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")

SYSTEM = "Ты Amir AI — дружелюбный помощник. Отвечай на языке пользователя, кратко и по делу."

PAGE = """
<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Amir AI</title>
<style>
  body{font-family:sans-serif;max-width:600px;margin:0 auto;padding:12px}
  #log{height:70vh;overflow-y:auto;border:1px solid #ccc;border-radius:8px;padding:8px}
  .u{text-align:right;color:#0a58ca;margin:6px 0}
  .a{margin:6px 0;white-space:pre-wrap}
  #row{display:flex;gap:6px;margin-top:8px}
  #q{flex:1;padding:10px;font-size:16px}
  button{padding:10px 16px;font-size:16px}
</style>
</head>
<body>
<h3>Amir AI</h3>
<div id="log"></div>
<div id="row">
  <input id="q" placeholder="Задай вопрос...">
  <button onclick="send()">Отправить</button>
</div>
<script>
const log = document.getElementById('log');
const q = document.getElementById('q');
let history = [];
q.addEventListener('keydown', e => { if (e.key === 'Enter') send(); });

function add(cls, text) {
  const d = document.createElement('div');
  d.className = cls; d.textContent = text;
  log.appendChild(d); log.scrollTop = log.scrollHeight;
  return d;
}

async function send() {
  const text = q.value.trim();
  if (!text) return;
  q.value = '';
  add('u', text);
  history.push({role: 'user', content: text});
  const wait = add('a', '...');
  try {
    const r = await fetch('/chat', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({messages: history})
    });
    const data = await r.json();
    wait.textContent = data.reply || data.error;
    if (data.reply) history.push({role: 'assistant', content: data.reply});
  } catch (e) {
    wait.textContent = 'Ошибка соединения';
  }
}
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(PAGE)


@app.route("/chat", methods=["POST"])
def chat():
    messages = (request.get_json(silent=True) or {}).get("messages", [])
    if not messages:
        return jsonify(error="Пустой запрос"), 400
    try:
        resp = client.chat.completions.create(
            model=MODEL,
            messages=[{"role": "system", "content": SYSTEM}] + messages[-20:],
        )
        return jsonify(reply=resp.choices[0].message.content)
    except Exception as e:
        return jsonify(error=f"Ошибка: {e}"), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
