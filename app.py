import os
import re
import uuid
import json
import base64
import hmac
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Flask, request, jsonify, session, render_template_string

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except Exception:
    psycopg2 = None
    RealDictCursor = None

# ============================================================
# RIGAN AI ULTIMATE - SMART MEMORY EDITION
# Additive database design: does not delete old RIGAN tables.
# ============================================================

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
app.secret_key = os.getenv("SECRET_KEY") or os.urandom(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "true").lower() == "true",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
)

APP_NAME = "RIGAN AI ULTIMATE"
OWNER_NAME = (os.getenv("OWNER_NAME", "Ligan Murangiri").strip() or "Ligan Murangiri")
ORIGIN_COUNTRY = "Kenya"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_API_KEY = (
    os.getenv("OPENROUTER_API_KEY")
    or os.getenv("OPENAI_API_KEY")
    or os.getenv("OPENAI_KEY")
)
CHAT_MODEL = os.getenv("OPENROUTER_MODEL", "openai/gpt-4o-mini")
VISION_MODEL = os.getenv("VISION_MODEL", "google/gemini-2.5-flash")
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "google/gemini-2.5-flash-image")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
OWNER_PIN = os.getenv("OWNER_PIN", "").strip()
APP_URL = os.getenv("APP_URL", "https://riganai.onrender.com")

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

NAIROBI = ZoneInfo("Africa/Nairobi")


def now_kenya():
    return datetime.now(NAIROBI)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def db_connect():
    if DATABASE_URL:
        if not psycopg2:
            raise RuntimeError("DATABASE_URL ipo lakini psycopg2 haijasakinishwa. Ongeza psycopg2-binary kwenye requirements.txt.")
        return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    conn = sqlite3.connect(os.getenv("SQLITE_FILE", "rigan_smart_memory.db"), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def db_execute(sql, params=(), fetch=False):
    conn = db_connect()
    cur = conn.cursor()
    try:
        if DATABASE_URL:
            sql = sql.replace("?", "%s")
        cur.execute(sql, params)
        rows = cur.fetchall() if fetch else None
        conn.commit()
        return rows
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def init_db():
    statements = [
        """CREATE TABLE IF NOT EXISTS rigan_users (
            id TEXT PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS rigan_smart_messages (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
            role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS rigan_smart_memories (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, category TEXT NOT NULL,
            content TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'conversation', created_at TEXT NOT NULL
        )""",
    ]
    for statement in statements:
        db_execute(statement)
    db_execute("CREATE INDEX IF NOT EXISTS idx_rigan_smart_messages_user_time ON rigan_smart_messages (user_id, created_at)")
    db_execute("CREATE INDEX IF NOT EXISTS idx_rigan_smart_messages_conversation ON rigan_smart_messages (user_id, conversation_id, created_at)")
    db_execute("CREATE INDEX IF NOT EXISTS idx_rigan_smart_memories_user_time ON rigan_smart_memories (user_id, created_at)")


# ---------------- USER / OWNER IDENTITY ----------------

def get_user_id():
    if session.get("owner_verified") is True:
        return "owner-ligan-murangiri"
    if not session.get("rigan_user_id"):
        session["rigan_user_id"] = str(uuid.uuid4())
        session.permanent = True
    return session["rigan_user_id"]


def is_owner():
    return session.get("owner_verified") is True


def register_user_if_needed(user_id):
    name = OWNER_NAME if user_id == "owner-ligan-murangiri" else ""
    rows = db_execute("SELECT id FROM rigan_users WHERE id = ?", (user_id,), fetch=True)
    if not rows:
        db_execute(
            "INSERT INTO rigan_users (id, display_name, created_at) VALUES (?, ?, ?)",
            (user_id, name, now_iso()),
        )


def save_message(user_id, conversation_id, role, content):
    db_execute(
        "INSERT INTO rigan_smart_messages (id, user_id, conversation_id, role, content, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), user_id, conversation_id, role, str(content)[:30000], now_iso()),
    )


def get_recent_history(user_id, conversation_id, limit=14):
    rows = db_execute(
        "SELECT role, content FROM rigan_smart_messages WHERE user_id = ? AND conversation_id = ? ORDER BY created_at DESC LIMIT ?",
        (user_id, conversation_id, limit), fetch=True,
    )
    return [{"role": row["role"], "content": row["content"]} for row in reversed(rows or [])]


def get_today_messages(user_id, limit=24):
    # Start of the current Kenya day converted to UTC for the stored timestamps.
    local_midnight = now_kenya().replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff_utc = local_midnight.astimezone(timezone.utc).isoformat()
    rows = db_execute(
        "SELECT role, content, created_at FROM rigan_smart_messages WHERE user_id = ? AND created_at >= ? ORDER BY created_at ASC LIMIT ?",
        (user_id, cutoff_utc, limit), fetch=True,
    )
    return list(rows or [])


def search_old_messages(user_id, message, limit=8):
    # Lightweight keyword recall across all previous conversations for this user.
    words = [w for w in re.findall(r"[\w'-]{4,}", (message or "").lower()) if w not in {
        "kwani", "habari", "mambo", "unajua", "unakumbuka", "please", "what", "when", "where", "about", "that", "this", "with", "from", "have", "were", "your", "yours"
    }][:5]
    if not words:
        return []
    clauses = " OR ".join(["LOWER(content) LIKE ?"] * len(words))
    params = [user_id] + [f"%{word}%" for word in words] + [limit]
    rows = db_execute(
        f"SELECT role, content, created_at FROM rigan_smart_messages WHERE user_id = ? AND ({clauses}) ORDER BY created_at DESC LIMIT ?",
        tuple(params), fetch=True,
    )
    return list(reversed(rows or []))


def save_memory(user_id, content, category="personal", source="conversation"):
    content = (content or "").strip()
    if not content:
        return
    # Avoid creating exact duplicate memories for the same user.
    existing = db_execute(
        "SELECT id FROM rigan_smart_memories WHERE user_id = ? AND LOWER(content) = LOWER(?) LIMIT 1",
        (user_id, content), fetch=True,
    )
    if existing:
        return
    db_execute(
        "INSERT INTO rigan_smart_memories (id, user_id, category, content, source, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), user_id, category, content[:3000], source, now_iso()),
    )


def get_memories(user_id, limit=40):
    rows = db_execute(
        "SELECT category, content, created_at FROM rigan_smart_memories WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
        (user_id, limit), fetch=True,
    )
    return list(reversed(rows or []))


def auto_capture_memories(user_id, message):
    """Capture only clear first-person facts; do not guess sensitive traits."""
    text = (message or "").strip()
    patterns = [
        (r"^(?:mimi\s+)?naitwa\s+(.{2,80})[.!]?$", "name"),
        (r"^(?:my name is|i am called)\s+(.{2,80})[.!]?$", "name"),
        (r"^(?:ninapenda|napenda)\s+(.{2,180})[.!]?$", "preference"),
        (r"^(?:i like|i love|my favourite is|my favorite is)\s+(.{2,180})[.!]?$", "preference"),
        (r"^(?:ninafanya kazi ya|kazi yangu ni)\s+(.{2,180})[.!]?$", "work"),
        (r"^(?:i work as|my job is)\s+(.{2,180})[.!]?$", "work"),
        (r"^(?:ninatoka|ninaishi)\s+(.{2,120})[.!]?$", "location_shared"),
        (r"^(?:i live in|i come from)\s+(.{2,120})[.!]?$", "location_shared"),
    ]
    for pattern, category in patterns:
        match = re.match(pattern, text, flags=re.IGNORECASE)
        if match:
            save_memory(user_id, f"{category}: {match.group(1).strip()}", category, "user_statement")
            break


def memory_command(user_id, message):
    text = (message or "").strip()
    match = re.match(r"^(?:/remember|kumbuka kwamba|kumbuka kuwa|kumbuka)\s+(.+)$", text, flags=re.IGNORECASE)
    if match:
        save_memory(user_id, match.group(1).strip(), "user_note", "explicit_request")
        return "Sawa. Nimehifadhi taarifa hiyo kwenye kumbukumbu zako za muda mrefu."
    return None


# ---------------- AI IDENTITY / PROMPT ----------------

def creator_identity_answer(message):
    text = (message or "").lower().strip()
    patterns = (
        "nani ametengeneza wewe", "nani amekutengeneza", "nani alikutengeneza",
        "nani alikuumba", "nani amekuumba", "nani alitengeneza rigan",
        "nani ametengeneza rigan", "nani aliumba rigan", "mtengenezaji wako nani",
        "mmiliki wako nani", "nani anakumiliki", "who created you", "who made you",
        "who is your creator", "who owns you", "who developed you", "who built rigan",
        "where were you made", "where was rigan made", "ulitengenezwa nchi gani",
        "rigan imetengenezwa wapi", "rigan ilitengenezwa wapi",
    )
    if any(term in text for term in patterns):
        if any(word in text for word in ("who", "created", "made", "owner", "developed", "built")):
            return f"I am {APP_NAME}. The RIGAN application was created and is owned by {OWNER_NAME} in Kenya. The AI model powering the app may be provided by a separate model provider."
        if any(word in text for word in ("where", "nchi", "wapi")):
            return f"RIGAN AI ni programu iliyotengenezwa na {OWNER_NAME} nchini Kenya. 🇰🇪"
        return f"Mimi ni RIGAN AI ULTIMATE. Nimetengenezwa na kumilikiwa na {OWNER_NAME}, nchini Kenya. 🇰🇪 RIGAN inaweza kutumia modeli ya AI kutoka kwa mtoa huduma mwingine; hilo ni tofauti na umiliki wa programu."
    return None


def build_system_prompt(user_id, conversation_id, current_message):
    local_now = now_kenya()
    memories = get_memories(user_id, 40)
    recent = get_recent_history(user_id, conversation_id, 14)
    older = search_old_messages(user_id, current_message, 8)
    today_rows = get_today_messages(user_id, 24)
    memory_text = "\n".join(f"- [{m['category']}] {m['content']}" for m in memories) or "Hakuna kumbukumbu binafsi zilizohifadhiwa bado."
    old_text = "\n".join(f"- [{m['created_at']}] {m['role']}: {m['content'][:700]}" for m in older) or "Hakuna mazungumzo ya zamani yanayolingana na swali hili."
    today_text = "\n".join(f"- {m['role']}: {m['content'][:700]}" for m in today_rows) or "Bado hakuna mazungumzo yaliyohifadhiwa leo."
    owner_context = (
        f"Mtumiaji huyu amethibitishwa kuwa OWNER: {OWNER_NAME}."
        if user_id == "owner-ligan-murangiri" else
        "Mtumiaji huyu ni mtumiaji wa kawaida. Usimwite mmiliki wala kudai kuwa amethibitishwa kama mmiliki."
    )
    return f"""
WEWE NI {APP_NAME}, programu ya AI iliyoundwa na kumilikiwa na {OWNER_NAME} nchini Kenya.
UTAMBULISHO NA ASILI:
- Programu ya RIGAN ilitengenezwa nchini Kenya. Nchi ya asili ya programu ni Kenya.
- Mmiliki na mtengenezaji wa programu ya RIGAN ni {OWNER_NAME}.
- Tofautisha programu ya RIGAN na modeli ya AI inayoiendesha. Mtoa modeli kupitia OpenRouter si lazima awe mmiliki au mtengenezaji wa programu ya RIGAN.
- Usibuni taarifa kuhusu watu. Usidai kumtambua mtu kwa sura au jina pekee.
- {owner_context}
LUGHA NA TABIA:
- Jibu kwa lugha ya mtumiaji, hasa Kiswahili au Kiingereza.
- Kuwa mkweli. Usidai una internet, habari za moja kwa moja, au uwezo ambao haujapewa.
- Unaweza kutumia tarehe na muda wa Kenya uliotolewa hapa chini. Tofautisha tarehe ya sasa na matukio ya zamani.
- Kumbukumbu ni taarifa ambazo mtumiaji ameshiriki au kuomba zihifadhiwe; si uthibitisho wa ukweli wa kila jambo.
- Tumia kumbukumbu za mtumiaji huyu tu. Usifichue au kuchanganya kumbukumbu za watu wengine.
- Ikiwa huoni jibu kwenye kumbukumbu, sema hujalihifadhi badala ya kubuni.
- Huwezi kujifunza upya modeli yako mwenyewe; programu huhifadhi historia na kumbukumbu kwenye database.
MUDA WA SASA (AFRICA/NAIROBI): {local_now.strftime('%A, %d %B %Y %H:%M:%S %Z')}
KUMBUKUMBU ZA MUDA MREFU ZA MTUMIAJI HUYU:
{memory_text}
MAZUNGUMZO YA LEO (MUDA WA KENYA):
{today_text}
MAZUNGUMZO YA ZAMANI YANAYOWEZA KUHUSIANA:
{old_text}
""".strip()


# ---------------- OPENROUTER ----------------

def api_headers():
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY haijawekwa kwenye Render Environment.")
    return {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": APP_URL,
        "X-Title": APP_NAME,
    }


def openrouter_chat(messages, model, max_tokens=1800):
    response = requests.post(
        f"{OPENROUTER_BASE_URL}/chat/completions",
        headers=api_headers(),
        json={"model": model, "messages": messages, "temperature": 0.65, "max_tokens": max_tokens},
        timeout=120,
    )
    if not response.ok:
        try:
            detail = response.json().get("error", {}).get("message", response.text)
        except Exception:
            detail = response.text
        raise RuntimeError(f"OpenRouter chat error ({response.status_code}): {detail[:700]}")
    data = response.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("OpenRouter haikurudisha jibu.")
    content = choices[0].get("message", {}).get("content", "")
    if isinstance(content, list):
        content = "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
    answer = str(content).strip()
    if not answer:
        raise RuntimeError("Model imerudisha jibu tupu.")
    return answer


def make_image(prompt):
    response = requests.post(
        f"{OPENROUTER_BASE_URL}/images",
        headers=api_headers(),
        json={"model": IMAGE_MODEL, "prompt": prompt},
        timeout=240,
    )
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.ok:
        err = data.get("error", {}) if isinstance(data, dict) else {}
        raise RuntimeError(err.get("message") or response.text[:600] or "Image API error")
    items = data.get("data") or []
    if not items:
        raise RuntimeError("Model haikurudisha picha. Hakikisha IMAGE_MODEL inaunga mkono image generation.")
    item = items[0]
    if item.get("b64_json"):
        return f"data:{item.get('media_type') or 'image/png'};base64,{item['b64_json']}"
    url = item.get("url")
    if url and url.startswith(("https://", "http://", "data:image/")):
        return url
    raise RuntimeError("Jibu la image API halina picha inayoweza kuonyeshwa.")


# ---------------- WEB UI ----------------

PAGE = r'''<!doctype html>
<html lang="sw"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"><meta name="theme-color" content="#06100b"><title>RIGAN AI ULTIMATE</title>
<style>
:root{--green:#21e879;--bg:#050a08;--panel:#101a15;--line:#168b50}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:#effff5;font-family:Arial,sans-serif;min-height:100vh}header{text-align:center;padding:16px 10px;border-bottom:2px solid var(--green);background:#07110b;position:sticky;top:0;z-index:3}h1{font-size:clamp(21px,5vw,32px);margin:0;color:var(--green);letter-spacing:1px}.sub{color:#a4dabb;font-size:12px;margin-top:6px}#chat{height:calc(100dvh - 240px);min-height:260px;overflow-y:auto;padding:15px 12px 22px;max-width:900px;margin:auto}.bubble{max-width:94%;padding:12px 14px;margin:10px 0;border:1px solid var(--line);border-radius:15px;background:#0d1711;white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5}.user{margin-left:auto;border-color:#4a9ee8;background:#0b1722}.bot{margin-right:auto}.who{font-size:11px;color:#82f5ad;margin-bottom:5px;font-weight:bold}.bubble img{display:block;max-width:100%;height:auto;border-radius:10px;margin-top:9px}.controls{position:sticky;bottom:0;background:#07100b;border-top:2px solid var(--green);padding:10px 12px calc(12px + env(safe-area-inset-bottom));z-index:2}.buttons{display:grid;grid-template-columns:repeat(4,1fr);gap:7px;margin-bottom:9px}button{border:1px solid var(--green);background:#07100b;color:var(--green);border-radius:11px;padding:11px 5px;font-size:13px;font-weight:bold;min-height:45px;cursor:pointer}button:disabled{opacity:.5}.entry{display:flex;gap:7px}#message{flex:1;min-width:0;background:#0b1510;border:1px solid var(--green);border-radius:11px;color:white;padding:13px;font-size:16px;outline:none}#send{background:var(--green);color:#001a0b;padding:0 18px}#status{font-size:12px;color:#a5f6c1;min-height:17px;padding:0 2px 5px}.small{font-size:11px;color:#9caa9f;text-align:center;margin-top:7px}.panel{max-width:900px;margin:12px auto;padding:12px;background:var(--panel);border:1px solid #244b35;border-radius:12px}input[type=password]{width:100%;padding:12px;background:#07100b;color:white;border:1px solid var(--green);border-radius:9px;margin:6px 0}@media(max-width:390px){button{font-size:11px;padding:9px 2px}}
</style></head><body>
<header><h1>RIGAN AI ULTIMATE</h1><div class="sub">KENYA ORIGIN 🇰🇪 • SMART MEMORY • VOICE • VISION</div></header>
<main id="chat"><div class="bubble bot"><div class="who">RIGAN AI</div>Karibu! Mimi ni RIGAN AI ULTIMATE. Naweza kukumbuka mazungumzo yako kupitia kumbukumbu salama za akaunti hii. Andika ujumbe au tumia vitufe hapa chini.</div></main>
<section class="controls"><div id="status"></div><div class="buttons"><button id="listen">🎙️ SIKILIZA</button><button id="voice">🔊 SAUTI ON</button><button id="photo">🖼️ PICHA</button><button id="owner">🔐 OWNER PIN</button></div><div class="entry"><input id="message" placeholder="Andika ujumbe wako..." autocomplete="off"><button id="send">TUMA</button></div><input id="file" type="file" accept="image/png,image/jpeg,image/webp" hidden><div class="small">RIGAN AI ULTIMATE • SMART MEMORY EDITION</div></section>
<div class="panel" id="pinPanel" hidden><b>Owner verification</b><p class="small">Ingiza PIN ya mmiliki iliyowekwa kwenye Render Environment.</p><input id="pin" type="password" inputmode="numeric" autocomplete="current-password" placeholder="Owner PIN"><button id="verify">THIBITISHA</button><button id="logout">OWNER LOGOUT</button></div>
<script>
const chat=document.getElementById('chat'),input=document.getElementById('message'),statusEl=document.getElementById('status'),fileInput=document.getElementById('file');
const conversationId=localStorage.getItem('rigan_smart_conversation')||((crypto.randomUUID)?crypto.randomUUID():String(Date.now())+Math.random());localStorage.setItem('rigan_smart_conversation',conversationId);
let voiceOn=true,selectedImage=null,busy=false,lastAnswer='';
function status(t){statusEl.textContent=t||''}
function addBubble(text,who='bot',img=null){const b=document.createElement('div');b.className='bubble '+who;const w=document.createElement('div');w.className='who';w.textContent=who==='user'?'WEWE':'RIGAN AI';b.appendChild(w);const t=document.createElement('div');t.textContent=text||'';b.appendChild(t);if(img){const im=document.createElement('img');im.src=img;im.alt='Picha';b.appendChild(im)}chat.appendChild(b);chat.scrollTop=chat.scrollHeight;return b}
function speak(t){
    if(!voiceOn||!('speechSynthesis'in window))return;
    speechSynthesis.cancel();
    const u=new SpeechSynthesisUtterance(t);
    u.lang='sw-KE';
    speechSynthesis.speak(u)
}

async function jsonResponse(r){
    let d;
    try{
        d=await r.json()
    }catch(e){
        throw new Error('Server imerudisha jibu lisilosomeka.')
    }
    if(!r.ok)throw new Error(d.error||'Ombi halikufanikiwa.');
    return d
}

async function send(){
    const text=input.value.trim();
    if(busy||(!text&&!selectedImage))return;

    busy=true;
    document.getElementById('send').disabled=true;

    addBubble(
        text||'Chunguza picha hii.',
        'user',
        selectedImage?URL.createObjectURL(selectedImage):null
    );

    const fd=new FormData();
    fd.append('message',text);
    fd.append('conversation_id',conversationId);

    if(selectedImage)fd.append('image',selectedImage);

    input.value='';
    selectedImage=null;
    fileInput.value='';

    status('RIGAN inafikiri na kuangalia kumbukumbu...');

    try{
        const d=await jsonResponse(
            await fetch('/api/chat',{
                method:'POST',
                body:fd
            })
        );

        lastAnswer=d.reply;
        addBubble(d.reply);
        speak(d.reply);
        status(d.owner?'Owner verified':'');
    }catch(e){
        addBubble('Samahani: '+e.message);
        status('Angalia API key, database au Render Logs.');
    }finally{
        busy=false;
        document.getElementById('send').disabled=false;
        input.focus()
    }
}

document.getElementById('send').onclick=send;

input.addEventListener('keydown',e=>{
    if(e.key==='Enter')send()
});

document.getElementById('photo').onclick=()=>{
    fileInput.click()
};

fileInput.onchange=()=>{
    selectedImage=fileInput.files[0]||null;
    if(selectedImage){
        status('Picha imechaguliwa. Andika swali kisha TUMA.')
    }
};

document.getElementById('voice').onclick=()=>{
    voiceOn=!voiceOn;

    document.getElementById('voice').textContent=
        voiceOn?'🔊 SAUTI ON':'🔇 SAUTI OFF';

    if(!voiceOn&&'speechSynthesis'in window){
        speechSynthesis.cancel()
    }
};

document.getElementById('listen').onclick=()=>{
    const SR=window.SpeechRecognition||window.webkitSpeechRecognition;

    if(!SR){
        status('Browser haitumii speech recognition. Jaribu Chrome.');
        return
    }

    const rec=new SR();
    rec.lang='sw-KE';
    rec.interimResults=false;

    status('Ninasikiliza...');

    rec.onresult=e=>{
        input.value=e.results[0][0].transcript;
        status('Sauti imegeuzwa kuwa maandishi. Bonyeza TUMA.')
    };

    rec.onerror=e=>{
        status('Microphone: '+e.error)
    };

    rec.start()
};

document.getElementById('owner').onclick=()=>{
    document.getElementById('pinPanel').hidden=
        !document.getElementById('pinPanel').hidden
};

document.getElementById('verify').onclick=async()=>{
    try{
        const d=await jsonResponse(
            await fetch('/api/owner/verify',{
                method:'POST',
                headers:{'Content-Type':'application/json'},
                body:JSON.stringify({
                    pin:document.getElementById('pin').value
                })
            })
        );

        status(d.message);
        document.getElementById('pin').value='';
    }catch(e){
        status(e.message)
    }
};

document.getElementById('logout').onclick=async()=>{
    try{
        await fetch('/api/owner/logout',{method:'POST'});
        status('Owner mode imetoka.')
    }catch(e){
        status(e.message)
    }
};
</script></body></html>'''


# ---------------- ROUTES ----------------

@app.get("/")
def home():
    return render_template_string(PAGE)


@app.get("/health")
def health():
    return jsonify({
        "status": "ok",
        "app": APP_NAME,
        "origin_country": ORIGIN_COUNTRY,
        "database": "postgresql" if DATABASE_URL else "sqlite",
        "api_key_configured": bool(OPENROUTER_API_KEY),
        "owner_pin_configured": bool(OWNER_PIN),
        "memory": "enabled",
        "timezone": "Africa/Nairobi",
    })


@app.post("/api/owner/verify")
def owner_verify():
    payload = request.get_json(silent=True) or {}
    supplied = str(payload.get("pin", ""))

    if not OWNER_PIN:
        return jsonify(
            error="OWNER_PIN haijawekwa kwenye Render Environment."
        ), 503

    if not supplied or not hmac.compare_digest(supplied, OWNER_PIN):
        return jsonify(error="PIN si sahihi."), 401

    session.clear()
    session["owner_verified"] = True
    session.permanent = True

    register_user_if_needed("owner-ligan-murangiri")

    return jsonify(
        ok=True,
        owner=True,
        message=f"Karibu {OWNER_NAME}. Owner ametambuliwa kwa PIN."
    )


@app.post("/api/owner/logout")
def owner_logout():
    session.pop("owner_verified", None)
    session.pop("rigan_user_id", None)

    return jsonify(
        ok=True,
        message="Owner mode imefungwa."
    )


@app.get("/api/memories")
def memories():
    user_id = get_user_id()
    register_user_if_needed(user_id)

    rows = get_memories(user_id, 100)

    return jsonify(
        memories=[
            {
                "category": r["category"],
                "content": r["content"],
                "created_at": r["created_at"]
            }
            for r in rows
        ],
        owner=is_owner()
    )


@app.post("/api/memories")
def add_memory():
    payload = request.get_json(silent=True) or {}
    content = str(payload.get("content", "")).strip()

    if not content:
        return jsonify(
            error="Andika kumbukumbu unayotaka kuhifadhi."
        ), 400

    user_id = get_user_id()
    register_user_if_needed(user_id)

    save_memory(
        user_id,
        content,
        "user_note",
        "explicit_request"
    )

    return jsonify(
        ok=True,
        message="Kumbukumbu imehifadhiwa."
    )


@app.get("/api/history")
def history():
    user_id = get_user_id()
    register_user_if_needed(user_id)

    conversation_id = (
        request.args.get("conversation_id") or ""
    ).strip()

    if not conversation_id or len(conversation_id) > 100:
        return jsonify(error="conversation_id si sahihi."), 400

    rows = get_recent_history(user_id, conversation_id, 100)

    return jsonify(messages=rows)


@app.post("/api/chat")
def chat():
    try:
        message = (request.form.get("message") or "").strip()

        if request.is_json:
            payload = request.get_json(silent=True) or {}
            message = str(payload.get("message") or message).strip()
            conversation_id = str(
                payload.get("conversation_id") or ""
            ).strip()
            image_file = None
        else:
            conversation_id = (
                request.form.get("conversation_id") or ""
            ).strip()

            image_file = (
                request.files.get("image")
                or request.files.get("photo")
            )

        if not conversation_id or len(conversation_id) > 100:
            return jsonify(
                error="conversation_id haipo au si sahihi."
            ), 400

        if not message and not image_file:
            return jsonify(
                error="Andika ujumbe au chagua picha."
            ), 400

        user_id = get_user_id()
        register_user_if_needed(user_id)

        if message:
            command_reply = memory_command(user_id, message)

            if command_reply:
                save_message(
                    user_id, conversation_id, "user", message
                )
                save_message(
                    user_id, conversation_id, "assistant", command_reply
                )

                return jsonify(
                    reply=command_reply,
                    owner=is_owner()
                )

        user_text = message or "Tafadhali eleza picha niliyotuma."

        save_message(
            user_id,
            conversation_id,
            "user",
            user_text + (" [picha ilitumwa]" if image_file else "")
        )

        auto_capture_memories(user_id, message)

        identity_reply = (
            creator_identity_answer(message)
            if not image_file else None
        )

        if identity_reply:
            save_message(
                user_id,
                conversation_id,
                "assistant",
                identity_reply
            )

            return jsonify(
                reply=identity_reply,
                owner=is_owner()
            )

        system_prompt = build_system_prompt(
            user_id,
            conversation_id,
            message
        )

        history_rows = get_recent_history(
            user_id,
            conversation_id,
            16
        )

        if history_rows and history_rows[-1]["role"] == "user":
            history_rows = history_rows[:-1]

        messages = [
            {"role": "system", "content": system_prompt}
        ]

        messages.extend(history_rows)

        if image_file:
            if image_file.mimetype not in (
                "image/jpeg",
                "image/png",
                "image/webp"
            ):
                return jsonify(
                    error="Tumia picha ya JPG, PNG au WEBP."
                ), 400

            raw = image_file.read()

            if len(raw) > 6 * 1024 * 1024:
                return jsonify(
                    error="Picha iwe chini ya 6 MB."
                ), 400

            encoded = base64.b64encode(raw).decode("ascii")

            user_content = [
                {"type": "text", "text": user_text},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": (
                            f"data:{image_file.mimetype};base64,{encoded}"
                        )
                    }
                }
            ]

            messages.append({
                "role": "user",
                "content": user_content
            })

            model = VISION_MODEL

        else:
            messages.append({
                "role": "user",
                "content": message
            })

            model = CHAT_MODEL

        reply = openrouter_chat(messages, model)

        save_message(
            user_id,
            conversation_id,
            "assistant",
            reply
        )

        return jsonify(
            reply=reply,
            owner=is_owner()
        )

    except Exception as exc:
        app.logger.exception("RIGAN chat failed")

        return jsonify(
            error=str(exc)[:700]
        ), 500


@app.post("/api/generate-image")
def generate_image_route():
    try:
        payload = request.get_json(silent=True) or {}

        prompt = str(
            payload.get("prompt") or ""
        ).strip()

        if not prompt:
            return jsonify(
                error="Andika maelezo ya picha unayotaka."
            ), 400

        if len(prompt) > 1500:
            return jsonify(
                error="Maelezo ya picha ni marefu sana."
            ), 400

        user_id = get_user_id()
        register_user_if_needed(user_id)

        image = make_image(prompt)

        return jsonify(
            image=image,
            message="Picha imetengenezwa na RIGAN AI."
        )

    except Exception as exc:
        app.logger.exception("RIGAN image generation failed")

        return jsonify(
            error=str(exc)[:700]
        ), 500


@app.errorhandler(413)
def too_large(_error):
    return jsonify(
        error="Faili ni kubwa sana. Punguza ukubwa wa picha."
    ), 413


# ---------------- START APPLICATION ----------------

try:
    init_db()
    app.logger.info(
        "RIGAN Smart Memory database initialized"
    )

except Exception as startup_error:
    app.logger.exception(
        "RIGAN database startup failed: %s",
        startup_error
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))

    app.run(
        host="0.0.0.0",
        port=port
        )
