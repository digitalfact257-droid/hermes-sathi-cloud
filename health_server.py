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
import struct
import tempfile
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERMES_HOME = os.environ.get("HERMES_HOME", "/opt/data")
QUEUE_PATH = os.path.join(HERMES_HOME, "sathi_device_queue.json")
BRIDGE_SECRET = os.environ.get("SATHI_BRIDGE_KEY", "sathi_hermes_2026")
ALLOWED_VOICES = {"Puck", "Kore", "Zephyr", "Fenrir"}
_LOCK = threading.Lock()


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
    s = re.sub(r'[*_`#]+', '', s)
    s = s.encode("ascii", "ignore").decode("ascii")
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def _gemini_transcribe_and_gate(wav_bytes, require_wake=False):
    """Verify Hindi/Hinglish/English speech (and optional 'Sathi' wake word in one-shot mode)."""
    gkey = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    if not gkey or len(wav_bytes) <= 44:
        return False, False, ""
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    if require_wake:
        prompt = (
            "Listen carefully to this 8kHz microphone clip from Juber's desk buddy 'Sathi'. "
            "1) Did the speaker call 'Sathi', 'Saathi', 'Sati', 'SathiBot', or 'Hey Sathi'? "
            "If NOT (background noise, coughing, unrelated talk), return {\"wake\":false,\"onlyWake\":false,\"transcript\":\"\"}. "
            "2) If YES and they ONLY called the wake name with no question/command yet, return {\"wake\":true,\"onlyWake\":true,\"transcript\":\"\"}. "
            "3) If YES and they ALSO spoke a question/command in the same breath (like 'Sathi time kya hua' or 'Hey Sathi ek joke sunao'), "
            "return {\"wake\":true,\"onlyWake\":false,\"transcript\":\"exact clean Hinglish question/command without the wake word\"}."
        )
    else:
        prompt = (
            "Listen carefully to this 8kHz audio from Juber's desk buddy microphone. "
            "ONLY accept clear Hindi, Hinglish, or English speech meant for SathiBot. "
            "If audio is silence, fan/ambient noise, coughing, unintelligible mumble, or another language like Bengali/Tamil, "
            "return {\"wake\":false,\"onlyWake\":false,\"transcript\":\"\"}. "
            "Otherwise return JSON ONLY: {\"wake\":true,\"onlyWake\":false,\"transcript\":\"exact clean Hinglish/Hindi words spoken\"}."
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
            "maxOutputTokens": 180,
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
                    str(parsed.get("transcript", "")).strip(),
                )
        except Exception:
            continue
    return False, False, ""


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

    body = json.dumps({
        "contents": [{
            "parts": [{
                "text": f"Read aloud only this exact Hinglish sentence naturally and cheerfully, do not add extra words: '{clean_text}'"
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

    # Smart vocal gain normalization so PAM8403 speaker stays crisp & loud without clipping
    target_peak = (30000 * gain_pct) // 95
    scale = min(2.8, target_peak / peak) if peak > 300 else 1.0

    if fmt != "adpcm":
        out = bytearray(usable_triples)
        for i, s in enumerate(pcm8k):
            v = 128 + int((s * scale) / 256.0)
            out[i] = 0 if v < 0 else (255 if v > 255 else v)
        return bytes(out)

    # Encode signed 16-bit 8kHz -> packed 4-bit IMA ADPCM (even sample=low nibble, odd=high nibble)
    n_pairs = usable_triples // 2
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
    """Send SathiBot hardware voice turn into live Hermes Agent Gateway (shares memory/skills/Telegram)."""
    api_srv_key = os.environ.get("API_SERVER_KEY", "").strip()
    if not api_srv_key:
        try:
            with open(os.path.join(HERMES_HOME, ".env")) as f:
                for line in f:
                    if line.startswith("API_SERVER_KEY="):
                        api_srv_key = line.split("=", 1)[1].strip()
        except Exception:
            pass
    if not api_srv_key:
        return None

    clean_user = _clean_ascii_hinglish(user_name) or "Juber"
    user_msg = (
        f"[SOURCE: SATHIBOT_HARDWARE_VOICE | ExactTime: {_ist_now_str()} | User: {clean_user}]\n"
        f"{clean_user} spoke aloud to SathiBot hardware: \"{transcript}\"\n\n"
        "Instructions: Reply in clear, warm, ASCII Roman Hinglish (no markdown, no asterisks, no emojis, no Devanagari, max 190 chars). "
        "Use your sathi-desk-buddy skill / memory / terminal tools if asked to save tasks/reminders or send Telegram (`sathi_ctl.py telegram`). "
        "Hardware OLED only has 3 modes ('face', 'dino', 'settings') + Wi-Fi 'portal'. Do NOT pretend to open clock/alarm/timer/weather on OLED. "
        "Optionally append at very end ONLY if switching mode/voice/setting: "
        "||CTRL:{\"mood\":\"happy\",\"openApp\":\"\",\"cmd\":\"\"}|| "
        "(openApp: 'face'|'dino'|'settings'|'portal'|''; cmd: 'tts_puck'|'tts_kore'|'tts_zeph'|'tts_fenr'|'tts_beep'|'vol_up'|'vol_down'|'hide_text'|'show_text'|'free_off'|'')."
    )
    payload = json.dumps({
        "model": "hermes-agent",
        "messages": [{"role": "user", "content": user_msg}],
        "stream": False,
    }).encode("utf-8")

    try:
        req = urllib.request.Request(
            "http://127.0.0.1:8642/v1/chat/completions",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_srv_key}",
                "X-Hermes-Session-Id": "sathibot-juber-unified",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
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
        }
    except Exception as e:
        print(f"[Bridge] Hermes API fallback ({e})")
        return None


def _fallback_gemini_reply(transcript, user_name="Juber"):
    gkey = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    if not gkey:
        return {"wake": True, "reply": "Hermes abhi start ho raha hai, ek second me try karo.", "mood": "happy"}
    clean_user = _clean_ascii_hinglish(user_name) or "Juber"
    body = json.dumps({
        "contents": [{"parts": [{"text": f"Tu SathiBot hai. Time: {_ist_now_str()}. User {clean_user} said: '{transcript}'. Short ASCII Roman Hinglish reply (max 120 chars, no emojis)."}]}],
        "generationConfig": {"maxOutputTokens": 120},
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
                return {"wake": True, "reply": _clean_ascii_hinglish(txt)[:140], "mood": "happy"}
        except Exception:
            continue
    return {"wake": True, "reply": "Haan bhai suna, abhi server sync ho raha hai.", "mood": "happy"}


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
            # Forward Telegram webhook update to internal Hermes Telegram adapter (port 8443)
            import time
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
            wake, only_wake, transcript = _gemini_transcribe_and_gate(wav_bytes, require_wake=require_wake)
            print(f"[ESP32 Talk] user={user_name!r} reqWake={require_wake} wake={wake} onlyWake={only_wake} text={transcript!r}")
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
            ans = _ask_hermes_unified(transcript, user_name=user_name) or _fallback_gemini_reply(transcript, user_name=user_name)
            reply = _clean_ascii_hinglish(ans.get("reply", ""))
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
            wake, only_wake, transcript = _gemini_transcribe_and_gate(wav_bytes, require_wake=False)
            print(f"[ESP32 Voice] bytes={len(wav_bytes)} wake={wake} text={transcript!r}")
            if not wake or not transcript:
                self._send_json({"wake": False, "reply": ""})
                return
            ans = _ask_hermes_unified(transcript) or _fallback_gemini_reply(transcript)
            self._send_json(ans)
            return

        self._send_json({"error": "not found"}, 404)

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
