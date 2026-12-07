#!/usr/bin/env python3
"""Render Cloud Bridge for SathiBot ESP32 <-> Hermes Agent (port $PORT).

Endpoints:
  GET  /             -> Healthcheck JSON (keeps Render awake)
  GET  /esp32_poll   -> Pops queued hardware command from Telegram/Hermes (speak/alarm/timer/app/mood)
  POST /esp32_voice  -> Receives raw 8kHz WAV from ESP32 -> Hindi/Hinglish check -> Hermes Unified Brain
"""
import base64
import datetime
import json
import os
import re
import sqlite3
import struct
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERMES_HOME = os.environ.get("HERMES_HOME", "/opt/data")
QUEUE_PATH = os.path.join(HERMES_HOME, "sathi_device_queue.json")
SESSION_STATE_PATH = os.path.join(HERMES_HOME, "sathi_active_session.json")
PROFILE_PATH = os.path.join(HERMES_HOME, "sathi_user_profile.json")
FIREBASE_PROFILE_URL = "https://like-boostgame-default-rtdb.firebaseio.com/buddy/hermes_profile.json"
FIREBASE_SEED_MEMORY_URL = "https://like-boostgame-default-rtdb.firebaseio.com/buddy/memory.json"
BRIDGE_SECRET = os.environ.get("SATHI_BRIDGE_KEY", "sathi_hermes_2026")
ALLOWED_VOICES = {"Puck", "Kore", "Zephyr", "Fenrir"}
_LOCK = threading.Lock()
_PROFILE_LOCK = threading.Lock()
_PROFILE_HYDRATED = False


def _read_env_var(name, default=""):
    val = os.environ.get(name, "").strip()
    if val:
        return val
    try:
        with open(os.path.join(HERMES_HOME, ".env")) as f:
            for line in f:
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return default


def _send_telegram_direct(text):
    """Send message directly to Juber on Telegram without waiting for bash tool."""
    clean = (text or "").strip()
    if not clean:
        return False
    token = _read_env_var("TELEGRAM_BOT_TOKEN")
    chat_id = _read_env_var("TELEGRAM_HOME_CHANNEL")
    if not chat_id:
        users = _read_env_var("TELEGRAM_ALLOWED_USERS")
        chat_id = users.split(",")[0].strip() if users else "6638808745"
    if not token:
        print("[Telegram Direct] Missing TELEGRAM_BOT_TOKEN")
        return False
    try:
        payload = json.dumps({"chat_id": chat_id, "text": clean}).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            ok = bool(res.get("ok"))
            print(f"[Telegram Direct] sent={ok} len={len(clean)}")
            return ok
    except Exception as e:
        print(f"[Telegram Direct] failed: {e}")
        return False


def _load_session_cache():
    try:
        with open(SESSION_STATE_PATH, "r") as f:
            data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("tg_session_id", "")
                data.setdefault("tg_session_key", "")
                data.setdefault("tg_msg_count", 0)
                data.setdefault("turns", [])
                return data
    except Exception:
        pass
    return {"tg_session_id": "", "tg_session_key": "", "tg_msg_count": 0, "turns": []}


def _save_session_cache(data):
    try:
        os.makedirs(os.path.dirname(SESSION_STATE_PATH), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(SESSION_STATE_PATH))
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, SESSION_STATE_PATH)
    except Exception:
        pass


def _inspect_hermes_tg_session():
    """Safely read latest active Telegram session and its recent messages from state.db."""
    db_path = os.path.join(HERMES_HOME, "state.db")
    if not os.path.exists(db_path):
        return "", "", 0, []
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
        cur = con.cursor()
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "sessions" not in tables:
            con.close()
            return "", "", 0, []

        scols = [r[1] for r in cur.execute("PRAGMA table_info(sessions)")]
        id_col = "session_id" if "session_id" in scols else ("id" if "id" in scols else scols[0])
        key_col = "key" if "key" in scols else ("session_key" if "session_key" in scols else id_col)
        src_col = "source" if "source" in scols else ("platform" if "platform" in scols else None)
        ord_col = "updated_at" if "updated_at" in scols else ("started_at" if "started_at" in scols else "rowid")

        if src_col:
            row = cur.execute(
                f"SELECT {id_col}, {key_col} FROM sessions WHERE {src_col} LIKE '%telegram%' OR {key_col} LIKE '%telegram%' ORDER BY {ord_col} DESC, rowid DESC LIMIT 1"
            ).fetchone()
        else:
            row = cur.execute(
                f"SELECT {id_col}, {key_col} FROM sessions WHERE {key_col} LIKE '%telegram%' ORDER BY {ord_col} DESC, rowid DESC LIMIT 1"
            ).fetchone()

        if not row:
            con.close()
            return "", "", 0, []

        sess_id, sess_key = str(row[0] or ""), str(row[1] or "")
        msgs = []
        msg_count = 0
        if "messages" in tables:
            mcols = [r[1] for r in cur.execute("PRAGMA table_info(messages)")]
            msid = "session_id" if "session_id" in mcols else None
            rcol = "role" if "role" in mcols else None
            ccol = "content" if "content" in mcols else ("text" if "text" in mcols else None)
            if msid and rcol and ccol:
                msg_count = cur.execute(f"SELECT COUNT(*) FROM messages WHERE {msid}=?", (sess_id,)).fetchone()[0]
                mrows = cur.execute(
                    f"SELECT {rcol}, {ccol} FROM messages WHERE {msid}=? ORDER BY rowid DESC LIMIT 14",
                    (sess_id,),
                ).fetchall()
                for mr, mc in reversed(mrows):
                    if mr in ("user", "assistant") and mc and isinstance(mc, str):
                        txt = mc.strip()
                        if txt.startswith("/new") or txt.startswith("/reset") or txt.startswith("/clear"):
                            msgs = []
                            continue
                        msgs.append({"role": mr, "content": txt[:400]})
        con.close()
        return sess_id, sess_key, int(msg_count), msgs
    except Exception as e:
        print(f"[SessionSync] db inspect err: {e}")
        return "", "", 0, []


def _sync_session_and_history():
    """Return (tg_sess_id, tg_sess_key, recent_turns) synchronized with Telegram /new /reset /clear."""
    with _LOCK:
        cache = _load_session_cache()
        db_id, db_key, db_cnt, db_msgs = _inspect_hermes_tg_session()

        # If Telegram started a brand new session (/new, /reset) OR DB messages were cleared -> wipe voice cache!
        if db_id and cache.get("tg_session_id") and db_id != cache["tg_session_id"]:
            print(f"[SessionSync] New Telegram session detected ({cache['tg_session_id']} -> {db_id}), resetting memory")
            cache["turns"] = []
        elif db_id == cache.get("tg_session_id") and db_cnt < cache.get("tg_msg_count", 0):
            print("[SessionSync] Telegram session DB cleared, resetting memory")
            cache["turns"] = []

        if db_id:
            cache["tg_session_id"] = db_id
            cache["tg_session_key"] = db_key or db_id
            cache["tg_msg_count"] = db_cnt
            _save_session_cache(cache)

        combined = []
        seen = set()
        for m in db_msgs[-10:]:
            sig = (m["role"], m["content"][:80])
            if sig not in seen:
                seen.add(sig)
                combined.append(m)
        for m in cache.get("turns", [])[-10:]:
            sig = (m.get("role", ""), m.get("content", "")[:80])
            if sig not in seen:
                seen.add(sig)
                combined.append(m)
        return cache.get("tg_session_id", ""), cache.get("tg_session_key", ""), combined[-12:]


def _append_session_turn(user_text, assistant_text):
    with _LOCK:
        cache = _load_session_cache()
        turns = cache.get("turns", [])
        if user_text:
            turns.append({"role": "user", "content": user_text[:350]})
        if assistant_text:
            turns.append({"role": "assistant", "content": assistant_text[:350]})
        cache["turns"] = turns[-16:]
        _save_session_cache(cache)


def _clear_all_session_memory():
    """Wipe voice session cache AND clear active session messages in state.db if present."""
    with _LOCK:
        cache = _load_session_cache()
        old_id = cache.get("tg_session_id", "")
        cache["turns"] = []
        cache["tg_msg_count"] = 0
        _save_session_cache(cache)
        db_path = os.path.join(HERMES_HOME, "state.db")
        if old_id and os.path.exists(db_path):
            try:
                con = sqlite3.connect(db_path, timeout=2.0)
                cur = con.cursor()
                cur.execute("DELETE FROM messages WHERE session_id=?", (old_id,))
                con.commit()
                con.close()
                print(f"[SessionSync] Cleared DB messages for session {old_id}")
            except Exception as e:
                print(f"[SessionSync] DB clear note: {e}")


def _sync_profile_to_firebase_bg(prof):
    def _push():
        try:
            payload = json.dumps({"facts": prof.get("facts", []), "updated_at": int(time.time())}).encode("utf-8")
            req = urllib.request.Request(
                FIREBASE_PROFILE_URL,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="PUT",
            )
            with urllib.request.urlopen(req, timeout=8):
                pass
        except Exception as e:
            print(f"[Profile] Firebase backup note: {e}")
    threading.Thread(target=_push, daemon=True).start()


def _load_user_profile():
    """Load SathiBot learned profile; hydrate from Firebase cloud backup on cold container start."""
    global _PROFILE_HYDRATED
    with _PROFILE_LOCK:
        prof = {"facts": []}
        if os.path.exists(PROFILE_PATH):
            try:
                with open(PROFILE_PATH, "r") as f:
                    d = json.load(f)
                if isinstance(d, dict) and isinstance(d.get("facts"), list):
                    prof["facts"] = [str(x).strip() for x in d["facts"] if str(x).strip()]
            except Exception:
                pass
        if not _PROFILE_HYDRATED and not prof["facts"]:
            _PROFILE_HYDRATED = True
            for url in (FIREBASE_PROFILE_URL, FIREBASE_SEED_MEMORY_URL):
                try:
                    with urllib.request.urlopen(url, timeout=4) as r:
                        raw = json.loads(r.read().decode("utf-8") or "{}")
                    if isinstance(raw, dict):
                        if isinstance(raw.get("facts"), list) and raw["facts"]:
                            prof["facts"] = [str(x).strip() for x in raw["facts"] if str(x).strip()][:20]
                            break
                        if isinstance(raw.get("facts"), str) and raw["facts"].strip():
                            parts = [x.strip() for x in re.split(r'[;\n]+', raw["facts"]) if x.strip()]
                            if parts:
                                prof["facts"] = parts[:20]
                                break
                except Exception:
                    continue
            if prof["facts"]:
                try:
                    os.makedirs(os.path.dirname(PROFILE_PATH), exist_ok=True)
                    with open(PROFILE_PATH, "w") as f:
                        json.dump(prof, f, ensure_ascii=False)
                except Exception:
                    pass
        _PROFILE_HYDRATED = True
        return prof


def _save_user_profile(facts_list, sync_cloud=True):
    with _PROFILE_LOCK:
        clean = []
        seen = set()
        for item in facts_list:
            s = _clean_ascii_hinglish(item)[:110]
            k = s.lower()
            if s and k not in seen:
                seen.add(k)
                clean.append(s)
        prof = {"facts": clean[-20:]}
        try:
            os.makedirs(os.path.dirname(PROFILE_PATH), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(PROFILE_PATH))
            with os.fdopen(fd, "w") as f:
                json.dump(prof, f, ensure_ascii=False)
            os.replace(tmp, PROFILE_PATH)
        except Exception:
            pass
        if sync_cloud:
            _sync_profile_to_firebase_bg(prof)
        return prof["facts"]


def _add_profile_fact(new_fact):
    if not new_fact or not new_fact.strip():
        return
    prof = _load_user_profile()
    facts = prof.get("facts", [])
    facts.append(new_fact.strip())
    _save_user_profile(facts, sync_cloud=True)


def _learn_from_turn_bg(transcript, reply, user_name="Juber"):
    """Zero-latency background auto-learner: learns Juber's habits, projects, likes & context."""
    def _worker():
        gkey = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
        if not gkey or not transcript or len(transcript) < 6:
            return
        prof = _load_user_profile()
        existing = prof.get("facts", [])
        prompt = (
            f"Existing learned facts about {user_name}: {json.dumps(existing)}. "
            f"New voice turn -> User: '{transcript}' | Bot: '{reply}'. "
            "If the user revealed ANY new lasting personal fact, hobby, dislike, name, location, ongoing project, habit, or preference "
            "(not temporary one-time chatter), output JSON: {\"add\":[\"short ASCII fact\"],\"remove\":[\"exact obsolete fact if updated\"]}. "
            "If nothing lasting to learn, return {\"add\":[],\"remove\":[]}."
        )
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"thinkingConfig": {"thinkingLevel": "minimal"}, "responseMimeType": "application/json", "maxOutputTokens": 120},
        }).encode("utf-8")
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite-preview:generateContent?key={gkey}",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for p in reversed(data.get("candidates", [{}])[0].get("content", {}).get("parts", [])):
                if not p.get("thought") and p.get("text"):
                    parsed = json.loads(p["text"].strip())
                    adds = [str(x).strip() for x in parsed.get("add", []) if str(x).strip()]
                    rems = {str(x).strip().lower() for x in parsed.get("remove", []) if str(x).strip()}
                    if adds or rems:
                        updated = [x for x in existing if x.lower() not in rems] + adds
                        _save_user_profile(updated, sync_cloud=True)
                        print(f"[AutoLearn] Added={adds} Removed={list(rems)}")
                    break
        except Exception:
            pass
    threading.Thread(target=_worker, daemon=True).start()


def _ist_now_str():
    ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
    return ist.strftime("%Y-%m-%d (%a) %H:%M (%I:%M %p) IST")


def _pop_device_cmd():
    with _LOCK:
        if not os.path.exists(QUEUE_PATH):
            return None
        try:
            with open(QUEUE_PATH, "r") as f:
                q = json.load(f)
            if not isinstance(q, list) or not q:
                return None
            item = q.pop(0)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(QUEUE_PATH))
            with os.fdopen(fd, "w") as f:
                json.dump(q, f)
            os.replace(tmp, QUEUE_PATH)
            return item
        except Exception:
            return None


_IMA_INDEX_TABLE = (
    -1, -1, -1, -1, 2, 4, 6, 8,
    -1, -1, -1, -1, 2, 4, 6, 8,
)
_IMA_STEP_TABLE = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487,
    12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
)


def _clean_ascii_hinglish(text):
    """Strip markdown, smart quotes, emojis & non-ASCII so ESP32 OLED + TTS work cleanly."""
    if not text:
        return ""
    s = str(text)
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("—", "-").replace("–", "-")
    s = s.replace("&", " aur ").replace("%", " percent ").replace("@", " at ")
    s = re.sub(r'[*_`#]+', '', s)
    s = s.encode("ascii", "ignore").decode("ascii")
    s = re.sub(r'\s+', ' ', s).strip()
    s = re.sub(r'^(?:SathiBot|Sathi|Reply|Assistant|Bot)\s*[:\-]\s*', '', s, flags=re.I)
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()
    return s


def _gemini_transcribe_and_gate(wav_bytes, require_wake=False):
    """Verify speech, optional 'Sathi' wake word, and classify Task (Hermes) vs Normal Chat (Gemini)."""
    gkey = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    if not gkey or len(wav_bytes) <= 44:
        return False, False, False, ""
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    task_rule = (
        "Also classify isTask: true ONLY if user wants an external action/tool (send Telegram message/note, set reminder/cron/task, "
        "live web/news/weather search, coding/script/skill creation, or wipe/delete memory); "
        "false for normal chat, greetings, jokes, sharing personal feelings/info, casual Q&A, or opening Dino/Settings."
    )
    if require_wake:
        prompt = (
            "Listen carefully to this 8kHz microphone clip from Juber's desk buddy 'Sathi'. "
            "1) Did the speaker call 'Sathi', 'Saathi', 'Sati', 'SathiBot', or 'Hey Sathi'? "
            "If NOT (background noise, coughing, unrelated talk), return {\"wake\":false,\"onlyWake\":false,\"isTask\":false,\"transcript\":\"\"}. "
            "2) If YES and they ONLY called the wake name with no question/command yet, return {\"wake\":true,\"onlyWake\":true,\"isTask\":false,\"transcript\":\"\"}. "
            "3) If YES and they ALSO spoke a question/command in the same breath, "
            "return {\"wake\":true,\"onlyWake\":false,\"isTask\":true/false,\"transcript\":\"exact clean Hinglish words without wake word\"}. "
            + task_rule
        )
    else:
        prompt = (
            "Listen carefully to this 8kHz audio from Juber's desk buddy microphone. "
            "ONLY accept clear Hindi, Hinglish, or English speech meant for SathiBot. "
            "If audio is silence, fan/ambient noise, coughing, mumble, or unrelated language like Bengali/Tamil, "
            "return {\"wake\":false,\"onlyWake\":false,\"isTask\":false,\"transcript\":\"\"}. "
            "Otherwise return JSON ONLY: {\"wake\":true,\"onlyWake\":false,\"isTask\":true/false,\"transcript\":\"exact clean Hinglish/Hindi words\"}. "
            + task_rule
        )
    body = json.dumps({
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inlineData": {"mimeType": "audio/wav", "data": b64}},
            ]
        }],
        "generationConfig": {
            "thinkingConfig": {"thinkingLevel": "low"},
            "responseMimeType": "application/json",
            "maxOutputTokens": 190,
        },
    }).encode("utf-8")
    for model in ("gemini-3.1-flash-lite-preview", "gemini-2.5-flash-lite", "gemini-2.5-flash"):
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gkey}",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            txt = ""
            for p in reversed(parts):
                if not p.get("thought") and p.get("text"):
                    txt = p["text"].strip()
                    break
            if txt:
                parsed = json.loads(txt)
                return (
                    bool(parsed.get("wake", False)),
                    bool(parsed.get("onlyWake", False)),
                    bool(parsed.get("isTask", False)),
                    str(parsed.get("transcript", "")).strip(),
                )
        except Exception:
            continue
    return False, False, False, ""


def _gemini_verify_wake_word(wav_bytes):
    """Fast wake-word check for passive 'Sathi' detection (~2s)."""
    gkey = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    if not gkey or len(wav_bytes) <= 44:
        return False
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    prompt = (
        "Listen carefully to this short audio clip. Did the speaker call the wake name "
        "'Sathi', 'Saathi', 'Sati', 'SathiBot', 'Hey Sathi', or 'Hello Sathi'? "
        "Answer JSON ONLY: {\"isSathi\":true} if yes, else {\"isSathi\":false}."
    )
    body = json.dumps({
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inlineData": {"mimeType": "audio/wav", "data": b64}},
            ]
        }],
        "generationConfig": {
            "thinkingConfig": {"thinkingLevel": "minimal"},
            "responseMimeType": "application/json",
            "maxOutputTokens": 48,
        },
    }).encode("utf-8")
    for model in ("gemini-3.1-flash-lite-preview", "gemini-2.5-flash-lite"):
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gkey}",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            for p in reversed(parts):
                if not p.get("thought") and p.get("text"):
                    return bool(json.loads(p["text"].strip()).get("isSathi", False))
        except Exception:
            continue
    return False


def _gemini_tts_to_8k_audio(text, voice_name="Puck", gain_pct=75, fmt="adpcm"):
    """Synthesize Hinglish reply via Gemini TTS (3.1/3.8) -> loud normalized 8kHz IMA-ADPCM (up to 14s!) or uint8 PCM."""
    gkey = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    clean_text = _clean_ascii_hinglish(text)
    if not gkey or not clean_text:
        return b""
    if voice_name not in ALLOWED_VOICES:
        voice_name = "Puck"
    gain_pct = max(30, min(95, int(gain_pct)))

    # Pass pure spoken text only so Gemini TTS never speaks an English wrapper prompt aloud
    body = json.dumps({
        "contents": [{
            "parts": [{
                "text": clean_text
            }]
        }],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {"voiceName": voice_name}
                }
            },
        },
    }).encode("utf-8")

    b64_audio = ""
    for model in ("gemini-3.1-flash-tts-preview", "gemini-3.8-flash-tts"):
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gkey}",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            for p in parts:
                d = p.get("inlineData", {}).get("data", "")
                if d:
                    b64_audio = d
                    break
            if b64_audio:
                break
        except Exception as e:
            print(f"[Bridge TTS] {model} failed: {e}")
            continue

    if not b64_audio:
        return b""

    raw_pcm = base64.b64decode(b64_audio)
    total_i16 = len(raw_pcm) // 2
    max_samples = 112000 if fmt == "adpcm" else 52000  # 14s in 56KB ADPCM vs 6.5s in PCM8
    usable_triples = min(total_i16 // 3, max_samples)
    if usable_triples < 200:
        return b""

    raw_samples = struct.unpack_from(f"<{usable_triples * 3}h", raw_pcm)
    pcm8k = [0] * usable_triples
    peak = 1
    for i in range(usable_triples):
        idx = i * 3
        s = (raw_samples[idx] + raw_samples[idx + 1] + raw_samples[idx + 2]) // 3
        pcm8k[i] = s
        a = -s if s < 0 else s
        if a > peak:
            peak = a

    # Trim tiny leading dead silence cleanly (keep 20ms pre-pad) before gain & ADPCM
    first_active = 0
    for i, s in enumerate(pcm8k):
        if s > 120 or s < -120:
            first_active = i
            break
    if first_active > 160:
        pcm8k = pcm8k[first_active - 160:]

    # Smart vocal gain normalization so PAM8403 speaker stays crisp & loud without clipping
    target_peak = (30000 * gain_pct) // 95
    scale = min(2.8, target_peak / peak) if peak > 300 else 1.0

    if fmt != "adpcm":
        out = bytearray(len(pcm8k))
        for i, s in enumerate(pcm8k):
            v = 128 + int((s * scale) / 256.0)
            out[i] = 0 if v < 0 else (255 if v > 255 else v)
        return bytes(out)

    # Encode signed 16-bit 8kHz -> packed 4-bit IMA ADPCM (even sample=low nibble, odd=high nibble)
    n_pairs = len(pcm8k) // 2
    out = bytearray(n_pairs)
    pred = 0
    step_idx = 0
    for p in range(n_pairs):
        byte_val = 0
        for sub in range(2):
            sample = int(pcm8k[p * 2 + sub] * scale)
            if sample > 32767:
                sample = 32767
            elif sample < -32768:
                sample = -32768
            step = _IMA_STEP_TABLE[step_idx]
            diff = sample - pred
            nibble = 0
            if diff < 0:
                nibble = 8
                diff = -diff
            vpdiff = step >> 3
            if diff >= step:
                nibble |= 4; diff -= step; vpdiff += step
            step >>= 1
            if diff >= step:
                nibble |= 2; diff -= step; vpdiff += step
            step >>= 1
            if diff >= step:
                nibble |= 1; vpdiff += step
            if nibble & 8:
                pred -= vpdiff
            else:
                pred += vpdiff
            if pred > 32767:
                pred = 32767
            elif pred < -32768:
                pred = -32768
            step_idx += _IMA_INDEX_TABLE[nibble]
            if step_idx < 0:
                step_idx = 0
            elif step_idx > 88:
                step_idx = 88
            if sub == 0:
                byte_val = nibble & 0x0F
            else:
                byte_val |= (nibble & 0x0F) << 4
        out[p] = byte_val
    return bytes(out)


def _ask_hermes_unified(transcript, user_name="Juber"):
    """Route tasks/tools/Telegram/reminders to live Hermes Agent Gateway with learned user profile & active session."""
    api_srv_key = _read_env_var("API_SERVER_KEY")
    if not api_srv_key:
        return None

    tg_sess_id, tg_sess_key, history = _sync_session_and_history()
    prof = _load_user_profile()
    facts_str = "; ".join(prof.get("facts", [])) or "None yet"
    clean_user = _clean_ascii_hinglish(user_name) or "Juber"
    sys_msg = (
        f"[SOURCE: SATHIBOT_HARDWARE_VOICE | ExactTime: {_ist_now_str()} | User: {clean_user}]\n"
        f"You are SathiBot, {clean_user}'s warm, clever, loyal desk buddy AND unified Telegram @Indiasikshabot brain. "
        f"Learned facts about {clean_user}: [{facts_str}]. "
        "Personalize replies based on what you know about him, and remember the previous conversation turns provided in chat history! "
        "Start directly with the answer in natural, warm ASCII Roman Hinglish (no English filler intros like 'Sure'/'Here is', no markdown, no asterisks, no emojis, no Devanagari, max 190 chars). "
        "Important commands in ||CTRL:...|| at the VERY END of your reply:\n"
        "- If user wants to send a message, note, summary, or reminder on Telegram, "
        "PUT the full clear Telegram message inside \"tgMsg\": \"...\" (bridge sends tgMsg directly!).\n"
        "- If user says to delete/clear chat memory or start a fresh session, set \"clearMem\": true.\n"
        "- If user reveals a new personal fact/preference, optionally put it in \"saveFact\".\n"
        "- Hardware OLED only has 'face', 'dino', 'settings', 'portal' modes.\n"
        "Format: ||CTRL:{\"mood\":\"happy\",\"openApp\":\"\",\"cmd\":\"\",\"tgMsg\":\"\",\"saveFact\":\"\",\"clearMem\":false}||"
    )
    msgs = [{"role": "system", "content": sys_msg}]
    for h in history:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": h["content"]})
    msgs.append({"role": "user", "content": f"{clean_user} (voice task): {transcript}"})

    payload = json.dumps({
        "model": "hermes-agent",
        "messages": msgs,
        "stream": False,
    }).encode("utf-8")

    try:
        req = urllib.request.Request(
            "http://127.0.0.1:8642/v1/chat/completions",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_srv_key}",
                "X-Hermes-Session-Id": tg_sess_id or "sathibot-juber-unified",
                "X-Hermes-Session-Key": tg_sess_key or "agent:main:telegram:dm:6638808745",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=28) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        content = res["choices"][0]["message"]["content"].strip()
        ctrl = {}
        m = re.search(r'\|\|CTRL:(\{.*?\})\|\|', content, re.S)
        if m:
            try:
                ctrl = json.loads(m.group(1))
            except Exception:
                ctrl = {}
            content = (content[:m.start()] + content[m.end():]).strip()
        content = _clean_ascii_hinglish(content)
        if len(content) > 220:
            content = content[:217].rsplit(" ", 1)[0] + "..."
        return {
            "wake": True,
            "reply": content or "Haan bhai, ho gaya!",
            "mood": str(ctrl.get("mood", "happy") or "happy"),
            "openApp": str(ctrl.get("openApp", "") or ""),
            "cmd": str(ctrl.get("cmd", "") or ""),
            "tgMsg": str(ctrl.get("tgMsg", "") or "").strip(),
            "saveFact": str(ctrl.get("saveFact", "") or "").strip(),
            "clearMem": bool(ctrl.get("clearMem", False)),
        }
    except Exception as e:
        print(f"[Bridge] Hermes API fallback ({e})")
        return None


def _ask_gemini_sathi_chat(transcript, user_name="Juber"):
    """Fast intelligent SathiBot path for normal conversation using learned user profile + live history."""
    gkey = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    if not gkey:
        return {"wake": True, "reply": "Haan bhai suna, abhi key sync ho rahi hai.", "mood": "happy", "tgMsg": "", "saveFact": "", "clearMem": False}
    _, _, history = _sync_session_and_history()
    prof = _load_user_profile()
    facts_str = "; ".join(prof.get("facts", [])) or "None yet"
    clean_user = _clean_ascii_hinglish(user_name) or "Juber"
    hist_txt = " | ".join(f"{h['role']}:{h['content'][:110]}" for h in history[-10:])
    prompt = (
        f"Tu SathiBot hai, {clean_user} ka smart, caring, witty desi AI dost aur desk buddy. "
        f"ExactTime: {_ist_now_str()}. "
        f"Things you learned about {clean_user}: [{facts_str}]. "
        f"Recent conversation memory: [{hist_txt}]. "
        f"{clean_user} now said: '{transcript}'. "
        "Adapt your tone and answer personally using what you know about him and the chat history! "
        "Start directly with the answer in warm ASCII Roman Hinglish (NEVER start with English intros like 'Sure', 'Here is', or 'Okay', no emojis/Devanagari, max 175 chars, concise for voice). "
        "Hardware openApp: 'face'|'dino'|'settings'|'portal' or ''. "
        "cmd: 'tts_puck'|'tts_kore'|'tts_zeph'|'tts_fenr'|'tts_beep'|'vol_up'|'vol_down'|'hide_text'|'show_text'|'free_off' or ''. "
        "If user tells you a new personal fact/like/habit/goal, set saveFact concisely. "
        "If user asks to send a Telegram msg/note, set tgMsg. If user asks to clear memory, set clearMem=true. "
        "Reply ONLY JSON: {\"reply\":\"...\",\"mood\":\"happy\",\"openApp\":\"\",\"cmd\":\"\",\"saveFact\":\"\",\"tgMsg\":\"\",\"clearMem\":false}"
    )
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"thinkingConfig": {"thinkingLevel": "low"}, "responseMimeType": "application/json", "maxOutputTokens": 220},
    }).encode("utf-8")
    for model in ("gemini-3.1-flash-lite-preview", "gemini-2.5-flash"):
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gkey}",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            parts = data["candidates"][0]["content"]["parts"]
            txt = ""
            for p in reversed(parts):
                if not p.get("thought") and p.get("text"):
                    txt = p["text"].strip()
                    break
            if txt:
                p = json.loads(txt)
                return {
                    "wake": True,
                    "reply": _clean_ascii_hinglish(p.get("reply", ""))[:185] or "Haan bhai suna!",
                    "mood": str(p.get("mood", "happy") or "happy"),
                    "openApp": str(p.get("openApp", "") or ""),
                    "cmd": str(p.get("cmd", "") or ""),
                    "saveFact": str(p.get("saveFact", "") or "").strip(),
                    "tgMsg": str(p.get("tgMsg", "") or "").strip(),
                    "clearMem": bool(p.get("clearMem", False)),
                }
        except Exception:
            continue
    return {"wake": True, "reply": "Haan bhai suna, dubara bolo thoda sa.", "mood": "happy", "tgMsg": "", "saveFact": "", "clearMem": False}


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/esp32_poll"):
            key = self.headers.get("X-Sathi-Key", "")
            if BRIDGE_SECRET and key != BRIDGE_SECRET and f"key={BRIDGE_SECRET}" not in self.path:
                self._send_json({"error": "unauthorized"}, 401)
                return
            cmd = _pop_device_cmd()
            if cmd:
                self._send_json({
                    "hasCmd": True,
                    "speak": cmd.get("speak", ""),
                    "alarmTime": cmd.get("alarm", ""),
                    "timerSec": int(cmd.get("timer", 0) or 0),
                    "openApp": cmd.get("app", ""),
                    "mood": cmd.get("mood", "happy"),
                })
            else:
                self._send_json({"hasCmd": False})
            return

        self._send_json({
            "status": "ok",
            "service": "SathiBot Hermes Cloud Agent",
            "telegram_configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN")),
            "llm_configured": bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("OPENROUTER_API_KEY")),
            "ist_time": _ist_now_str(),
        })

    def do_POST(self):
        if self.path.startswith("/telegram"):
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b""
            secret_hdr = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            # Detect Telegram /new, /reset, /clear immediately so voice memory stays 100% synced!
            try:
                upd = json.loads(raw_body.decode("utf-8", errors="ignore")) if raw_body else {}
                tg_txt = str((upd.get("message") or upd.get("edited_message") or {}).get("text", "")).strip()
                tg_low = tg_txt.lower()
                if tg_low.startswith("/new") or tg_low.startswith("/reset") or tg_low.startswith("/clear"):
                    print(f"[SessionSync] Telegram command {tg_txt!r} -> resetting voice session memory")
                    _clear_all_session_memory()
                elif tg_txt and not tg_txt.startswith("/"):
                    _append_session_turn(f"[Telegram] {tg_txt}", "")
            except Exception:
                pass
            # Forward Telegram webhook update to internal Hermes Telegram adapter (port 8443)
            last_err = None
            for _ in range(18):
                try:
                    req = urllib.request.Request(
                        "http://127.0.0.1:8443/telegram",
                        data=raw_body,
                        headers={
                            "Content-Type": self.headers.get("Content-Type", "application/json"),
                            "X-Telegram-Bot-Api-Secret-Token": secret_hdr,
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        r_body = resp.read()
                        self.send_response(resp.status)
                        self.send_header("Content-Length", str(len(r_body)))
                        self.end_headers()
                        self.wfile.write(r_body)
                        return
                except Exception as exc:
                    last_err = exc
                    time.sleep(1.0)
            self._send_json({"error": f"hermes warming up: {last_err}"}, 503)
            return

        if self.path.startswith("/esp32_wake"):
            key = self.headers.get("X-Sathi-Key", "")
            if BRIDGE_SECRET and key != BRIDGE_SECRET and f"key={BRIDGE_SECRET}" not in self.path:
                self._send_json({"error": "unauthorized"}, 401)
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 44 or length > 120000:
                self._send_json({"isSathi": False})
                return
            wav_bytes = self.rfile.read(length)
            is_sathi = _gemini_verify_wake_word(wav_bytes)
            print(f"[ESP32 Wake] bytes={len(wav_bytes)} isSathi={is_sathi}")
            self._send_json({"isSathi": is_sathi})
            return

        if self.path.startswith("/esp32_tts"):
            key = self.headers.get("X-Sathi-Key", "")
            if BRIDGE_SECRET and key != BRIDGE_SECRET and f"key={BRIDGE_SECRET}" not in self.path:
                self._send_json({"error": "unauthorized"}, 401)
                return
            parsed_url = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed_url.query)
            voice = (qs.get("voice", ["Puck"])[0] or "Puck").strip()
            gain = int((qs.get("gain", ["75"])[0] or "75"))
            fmt = (qs.get("fmt", ["adpcm"])[0] or "adpcm").strip()
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw_body = self.rfile.read(length).decode("utf-8", errors="ignore") if length > 0 else ""
            text = raw_body.strip()
            if text.startswith("{"):
                try:
                    text = str(json.loads(text).get("text", "")).strip()
                except Exception:
                    pass
            audio_bytes = _gemini_tts_to_8k_audio(text, voice, gain, fmt)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(audio_bytes)))
            self.end_headers()
            if audio_bytes:
                self.wfile.write(audio_bytes)
            return

        if self.path.startswith("/esp32_talk"):
            key = self.headers.get("X-Sathi-Key", "")
            if BRIDGE_SECRET and key != BRIDGE_SECRET and f"key={BRIDGE_SECRET}" not in self.path:
                self._send_json({"error": "unauthorized"}, 401)
                return
            parsed_url = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed_url.query)
            voice = (qs.get("voice", ["Puck"])[0] or "Puck").strip()
            gain = int((qs.get("gain", ["75"])[0] or "75"))
            want_tts = (qs.get("wantTts", ["1"])[0] != "0")
            require_wake = (qs.get("requireWake", ["0"])[0] == "1")
            user_name = (qs.get("user", ["Juber"])[0] or "Juber").strip()
            fmt = (qs.get("fmt", ["adpcm"])[0] or "adpcm").strip()
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 44 or length > 300000:
                meta = json.dumps({"wake": False, "onlyWake": False, "reply": "", "mood": "happy", "openApp": "", "cmd": "", "pcmLen": 0}).encode("utf-8") + b"\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(meta)))
                self.end_headers()
                self.wfile.write(meta)
                return
            wav_bytes = self.rfile.read(length)
            wake, only_wake, is_task, transcript = _gemini_transcribe_and_gate(wav_bytes, require_wake=require_wake)
            print(f"[ESP32 Talk] user={user_name!r} reqWake={require_wake} wake={wake} onlyWake={only_wake} task={is_task} text={transcript!r}")
            if not wake:
                meta = json.dumps({"wake": False, "onlyWake": False, "reply": "", "mood": "happy", "openApp": "", "cmd": "", "pcmLen": 0}).encode("utf-8") + b"\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(meta)))
                self.end_headers()
                self.wfile.write(meta)
                return
            if only_wake or not transcript:
                meta = json.dumps({"wake": True, "onlyWake": True, "reply": "", "mood": "happy", "openApp": "", "cmd": "", "pcmLen": 0}).encode("utf-8") + b"\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(meta)))
                self.end_headers()
                self.wfile.write(meta)
                return

            # Dual Smart Routing: Tasks -> Hermes Agent; Normal Chat -> Fast Adaptive Gemini SathiBot!
            tlow = transcript.lower()
            asked_tg = ("telegram" in tlow) and any(k in tlow for k in ("bhej", "send", "likh", "message", "msg", "bata", "notes", "note", "daal"))
            if is_task or asked_tg:
                ans = _ask_hermes_unified(transcript, user_name=user_name) or _ask_gemini_sathi_chat(transcript, user_name=user_name)
            else:
                ans = _ask_gemini_sathi_chat(transcript, user_name=user_name)

            reply = _clean_ascii_hinglish(ans.get("reply", ""))
            tg_msg = str(ans.get("tgMsg", "") or "").strip()
            save_fact = str(ans.get("saveFact", "") or "").strip()
            clear_mem = bool(ans.get("clearMem", False))

            if clear_mem:
                _clear_all_session_memory()
                if any(k in tlow for k in ("sab", "profile", "mere baare", "everything")):
                    _save_user_profile([], sync_cloud=True)
                _send_telegram_direct("SathiBot: Session memory aur chat history clear kar di gayi hai. Naya session shuru!")
            else:
                if save_fact:
                    _add_profile_fact(save_fact)
                if tg_msg:
                    _send_telegram_direct(tg_msg)
                elif asked_tg and reply:
                    _send_telegram_direct(f"SathiBot Note: {reply}")
                _append_session_turn(transcript, reply)
                _learn_from_turn_bg(transcript, reply, user_name=user_name)

            audio_bytes = _gemini_tts_to_8k_audio(reply, voice, gain, fmt) if (want_tts and reply) else b""
            out_meta = {
                "wake": True,
                "onlyWake": False,
                "reply": reply,
                "mood": str(ans.get("mood", "happy") or "happy"),
                "openApp": str(ans.get("openApp", "") or ""),
                "cmd": str(ans.get("cmd", "") or ""),
                "pcmLen": len(audio_bytes),
            }
            header_line = (json.dumps(out_meta, ensure_ascii=True) + "\n").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(header_line) + len(audio_bytes)))
            self.end_headers()
            self.wfile.write(header_line)
            if audio_bytes:
                self.wfile.write(audio_bytes)
            return

        if self.path.startswith("/esp32_voice"):
            key = self.headers.get("X-Sathi-Key", "")
            if BRIDGE_SECRET and key != BRIDGE_SECRET and f"key={BRIDGE_SECRET}" not in self.path:
                self._send_json({"error": "unauthorized"}, 401)
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 44 or length > 300000:
                self._send_json({"wake": False, "reply": ""})
                return
            wav_bytes = self.rfile.read(length)
            wake, only_wake, is_task, transcript = _gemini_transcribe_and_gate(wav_bytes, require_wake=False)
            print(f"[ESP32 Voice] bytes={len(wav_bytes)} wake={wake} task={is_task} text={transcript!r}")
            if not wake or not transcript:
                self._send_json({"wake": False, "reply": ""})
                return
            if is_task:
                ans = _ask_hermes_unified(transcript) or _ask_gemini_sathi_chat(transcript)
            else:
                ans = _ask_gemini_sathi_chat(transcript)
            self._send_json(ans)
            return

        self._send_json({"error": "not found"}, 404)

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
