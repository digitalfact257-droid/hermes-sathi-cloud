#!/bin/sh
set -e

export HOME=/opt/data
export HERMES_HOME=/opt/data
export GOOGLE_API_KEY="${GOOGLE_API_KEY:-${GEMINI_API_KEY:-}}"
export API_SERVER_KEY="${API_SERVER_KEY:-$(python3 -c 'import secrets; print(secrets.token_hex(24))')}"
export TELEGRAM_WEBHOOK_URL="${TELEGRAM_WEBHOOK_URL:-https://hermes-sathi-cloud.onrender.com/telegram}"
export TELEGRAM_WEBHOOK_PORT="${TELEGRAM_WEBHOOK_PORT:-8443}"
export TELEGRAM_WEBHOOK_HOST="${TELEGRAM_WEBHOOK_HOST:-127.0.0.1}"
export TELEGRAM_WEBHOOK_SECRET="${TELEGRAM_WEBHOOK_SECRET:-sathi_tg_hook_sec_2026_x9k2}"
export TELEGRAM_HOME_CHANNEL="${TELEGRAM_HOME_CHANNEL:-${TELEGRAM_ALLOWED_USERS%%,*}}"
export TELEGRAM_HOME_CHANNEL="${TELEGRAM_HOME_CHANNEL:-6638808745}"
export TELEGRAM_HOME_CHANNEL_NAME="${TELEGRAM_HOME_CHANNEL_NAME:-Juber}"
export PATH="/command:/package/admin/s6/command:/opt/hermes/bin:/opt/hermes/.venv/bin:/opt/data/.local/bin:${PATH}"

# 1. Seed /opt/data directories & defaults cleanly as root
/opt/hermes/docker/stage2-hook.sh

# 2. Seed Juber's Desk Buddy SOUL.md & sathi-desk-buddy skill into $HERMES_HOME
if [ -f /opt/hermes-hf/SOUL.md ]; then
    cp /opt/hermes-hf/SOUL.md "$HERMES_HOME/SOUL.md"
    chown hermes:hermes "$HERMES_HOME/SOUL.md" 2>/dev/null || true
fi
if [ -d /opt/hermes-hf/skills/sathi-desk-buddy ]; then
    mkdir -p "$HERMES_HOME/skills"
    cp -r /opt/hermes-hf/skills/sathi-desk-buddy "$HERMES_HOME/skills/"
    chown -R hermes:hermes "$HERMES_HOME/skills/sathi-desk-buddy" 2>/dev/null || true
fi

# 3. Write secrets from Cloud Environment Variables into /opt/data/.env & update config.yaml
python3 - <<'PY'
import os, re

hermes_home = os.environ.get("HERMES_HOME", "/opt/data")
env_path = os.path.join(hermes_home, ".env")
cfg_path = os.path.join(hermes_home, "config.yaml")

api_key_srv = os.environ["API_SERVER_KEY"]
gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
tg_users = os.environ.get("TELEGRAM_ALLOWED_USERS", "").strip()
tg_home = os.environ.get("TELEGRAM_HOME_CHANNEL", "").strip() or (tg_users.split(",")[0].strip() if tg_users else "6638808745")
tg_home_name = os.environ.get("TELEGRAM_HOME_CHANNEL_NAME", "Juber").strip() or "Juber"
model_name = os.environ.get("HERMES_MODEL", "").strip()

lines = [
    f"API_SERVER_KEY={api_key_srv}",
    "API_SERVER_HOST=127.0.0.1",
    f"TELEGRAM_WEBHOOK_URL={os.environ['TELEGRAM_WEBHOOK_URL']}",
    f"TELEGRAM_WEBHOOK_PORT={os.environ['TELEGRAM_WEBHOOK_PORT']}",
    f"TELEGRAM_WEBHOOK_HOST={os.environ['TELEGRAM_WEBHOOK_HOST']}",
    f"TELEGRAM_WEBHOOK_SECRET={os.environ['TELEGRAM_WEBHOOK_SECRET']}",
]
if gemini_key:
    lines.append(f"GEMINI_API_KEY={gemini_key}")
    lines.append(f"GOOGLE_API_KEY={gemini_key}")
if openrouter_key:
    lines.append(f"OPENROUTER_API_KEY={openrouter_key}")
if tg_token:
    lines.append(f"TELEGRAM_BOT_TOKEN={tg_token}")
if tg_users:
    lines.append(f"TELEGRAM_ALLOWED_USERS={tg_users}")
if tg_home:
    lines.append(f"TELEGRAM_HOME_CHANNEL={tg_home}")
    lines.append(f"TELEGRAM_HOME_CHANNEL_NAME={tg_home_name}")

with open(env_path, "w") as f:
    f.write("\n".join(lines) + "\n")
os.chmod(env_path, 0o600)

if gemini_key and not openrouter_key:
    provider = "gemini"
    default_model = model_name or "gemini-2.5-flash"
    base_url = "https://generativelanguage.googleapis.com/v1beta"
elif openrouter_key:
    provider = "openrouter"
    default_model = model_name or "google/gemini-2.5-flash-preview:free"
    base_url = "https://openrouter.ai/api/v1"
else:
    provider = "auto"
    default_model = model_name or "gemini-2.5-flash"
    base_url = "https://generativelanguage.googleapis.com/v1beta"

if os.path.exists(cfg_path):
    with open(cfg_path, "r") as f:
        txt = f.read()
    txt = re.sub(r'(?m)^(\s*default:\s*).*$', f'\\g<1>"{default_model}"', txt, count=1)
    if re.search(r'(?m)^\s*provider:\s*', txt):
        txt = re.sub(r'(?m)^(\s*provider:\s*).*$', f'\\g<1>"{provider}"', txt, count=1)
    else:
        txt = re.sub(r'(?m)^(model:\s*\n)', f'\\g<1>  provider: "{provider}"\n', txt, count=1)
    if re.search(r'(?m)^\s*base_url:\s*', txt):
        txt = re.sub(r'(?m)^(\s*base_url:\s*).*$', f'\\g<1>"{base_url}"', txt, count=1)
    else:
        txt = re.sub(r'(?m)^(\s*provider:\s*.*\n)', f'\\g<1>  base_url: "{base_url}"\n', txt, count=1)
    if not re.search(r'(?m)^timezone:\s*', txt):
        txt += '\ntimezone: "Asia/Kolkata"\n'
    with open(cfg_path, "w") as f:
        f.write(txt)
else:
    with open(cfg_path, "w") as f:
        f.write(f'model:\n  provider: "{provider}"\n  default: "{default_model}"\n  base_url: "{base_url}"\ntimezone: "Asia/Kolkata"\n')
print(f"[Cloud Boot] provider={provider} model={default_model} base_url={base_url} tg_set={bool(tg_token)} skill_installed=True")
PY

chown -R hermes:hermes "$HERMES_HOME/.env" "$HERMES_HOME/config.yaml" 2>/dev/null || true

# 4. Start Render unified ESP32<->Hermes bridge & health endpoint on 0.0.0.0:$PORT
python3 /opt/hermes-hf/health_server.py &

# 5. Launch Hermes Gateway (Telegram + API Server + Scheduler + Memory + Desk-Buddy Skill)
exec /opt/hermes/docker/main-wrapper.sh gateway run
