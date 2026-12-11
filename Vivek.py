import asyncio
import json
import os
import threading
import logging
import urllib.request
from flask import Flask, render_template_string, request, redirect, url_for, flash, jsonify
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession
from telethon.tl.functions.photos import UploadProfilePhotoRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.functions.account import UpdateProfileRequest

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "vivek_super_secret_key")

DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)
SESSION_FILE = os.path.join(DATA_DIR, "sessions.txt")
STATE_FILE = os.path.join(DATA_DIR, "bot_state.json")

# Optional external backup/restore endpoint (recommended so logins don't reset on ephemeral disks)
SESSION_BACKUP_URL = os.getenv("SESSION_BACKUP_URL", "").strip()
SESSION_BACKUP_TOKEN = os.getenv("SESSION_BACKUP_TOKEN", "").strip()

# Checks / pings every 4 minutes (240 seconds) by default; set ENABLE_SELF_PING=0 to disable
ENABLE_SELF_PING = os.getenv("ENABLE_SELF_PING", "1").strip() == "1"
SELF_PING_INTERVAL = int(os.getenv("SELF_PING_INTERVAL", "240"))  # 4 minutes = 240s
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")

temp_logins = {}
temp_lock = threading.Lock()
state_lock = threading.Lock()

# Key format: (chat_id, client_id, task_type) -> asyncio.Task
active_tasks = {}
running_clients = {}

# Persistent states per account: {str(client_id): {str(chat_id): {str(user_id): reply_text}}}
autoreply_storage = {}
# Persistent muted users per account: {str(client_id): [user_id, ...]}
muted_users = {}

SUPEROWNER_ID = 6133172474
P = r"/"
current_delay = 1.0

DEFAULT_API_ID = 30357864
DEFAULT_API_HASH = "8d8a1027816b1724b0b420480ea06a6f"

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("VIV1-WEB-PANEL")


def _backup_headers():
    headers = {"Content-Type": "application/json"}
    if SESSION_BACKUP_TOKEN:
        headers["Authorization"] = f"Bearer {SESSION_BACKUP_TOKEN}"
    return headers


def sync_backup_to_remote():
    if not SESSION_BACKUP_URL:
        return
    try:
        sessions_text = read_session_text()
        state_data = {
            "autoreply": autoreply_storage,
            "muted": muted_users,
        }
        payload = json.dumps({
            "sessions": sessions_text,
            "state": state_data,
        }).encode("utf-8")
        req = urllib.request.Request(
            SESSION_BACKUP_URL,
            data=payload,
            headers=_backup_headers(),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception as e:
        log.error(f"Remote backup failed: {e}")


def restore_backup_from_remote():
    if not SESSION_BACKUP_URL:
        return
    try:
        req = urllib.request.Request(
            SESSION_BACKUP_URL,
            headers=_backup_headers(),
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
        if not raw.strip():
            return
        data = json.loads(raw)
        remote_sessions = data.get("sessions", "")
        remote_state = data.get("state", {})

        if isinstance(remote_sessions, str) and remote_sessions.strip():
            lines = [ln.strip() for ln in remote_sessions.splitlines() if ln.strip()]
            write_session_lines(lines, trigger_backup=False)

        if isinstance(remote_state, dict):
            global autoreply_storage, muted_users
            autoreply_storage = remote_state.get("autoreply", autoreply_storage)
            muted_users = remote_state.get("muted", muted_users)
            save_persistent_state(trigger_backup=False)
    except Exception as e:
        log.error(f"Remote restore skipped/failed: {e}")


def load_persistent_state():
    global autoreply_storage, muted_users
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        autoreply_storage = data.get("autoreply", {})
        muted_users = data.get("muted", {})
    except Exception as e:
        log.error(f"Failed to load bot_state.json: {e}")


def save_persistent_state(trigger_backup=True):
    with state_lock:
        tmp_path = STATE_FILE + ".tmp"
        payload = {
            "autoreply": autoreply_storage,
            "muted": muted_users,
        }
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STATE_FILE)
    if trigger_backup:
        sync_backup_to_remote()


def read_session_text():
    if not os.path.exists(SESSION_FILE):
        return ""
    with open(SESSION_FILE, "r", encoding="utf-8") as f:
        return f.read()


def read_session_lines():
    if not os.path.exists(SESSION_FILE):
        return []
    with open(SESSION_FILE, "r", encoding="utf-8") as f:
        return [line.strip() for line in f.readlines() if line.strip()]


def write_session_lines(lines, trigger_backup=True):
    tmp_path = SESSION_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        for line in lines:
            f.write(line.strip() + "\n")
    os.replace(tmp_path, SESSION_FILE)
    if trigger_backup:
        sync_backup_to_remote()


def append_session_line(api_id, api_hash, session_str):
    with state_lock:
        lines = read_session_lines()
        for line in lines:
            parts = line.split("|")
            if len(parts) == 3 and parts[2] == session_str:
                return
        lines.append(f"{api_id}|{api_hash}|{session_str}")
        write_session_lines(lines, trigger_backup=False)
    sync_backup_to_remote()


load_persistent_state()
restore_backup_from_remote()

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Vivek's Command Center</title>
    <style>
        body { background-color: #0b0f19; color: #f8fafc; font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; padding: 15px; box-sizing: border-box; }
        .card { background: #111827; padding: 30px; border-radius: 16px; width: 100%; max-width: 520px; box-shadow: 0 15px 35px rgba(0,0,0,0.6); border: 1px solid #1f2937; }
        .brand { text-align: center; margin-bottom: 20px; }
        .brand h1 { color: #38bdf8; font-size: 22px; margin: 0; font-weight: 700; }
        .brand p { color: #94a3b8; font-size: 12px; margin-top: 5px; }
        label { display: block; margin-top: 12px; font-size: 13px; color: #cbd5e1; font-weight: 500; }
        input { width: 100%; padding: 10px; margin-top: 5px; border-radius: 8px; border: 1px solid #374151; background: #030712; color: white; box-sizing: border-box; font-size: 14px; }
        button { width: 100%; background: #0284c7; color: white; padding: 10px; border: none; border-radius: 8px; font-weight: 600; margin-top: 18px; cursor: pointer; font-size: 14px; }
        button:hover { background: #0ea5e9; }
        .flash { background: rgba(239, 68, 68, 0.15); border: 1px solid #ef4444; color: #fca5a5; padding: 10px; border-radius: 8px; margin-bottom: 15px; font-size: 13px; text-align: center; }
        .success { background: rgba(34, 197, 94, 0.15); border: 1px solid #22c55e; color: #86efac; padding: 10px; border-radius: 8px; margin-bottom: 15px; font-size: 13px; text-align: center; }
        .account-box { background: #1f2937; padding: 12px; border-radius: 8px; margin-top: 10px; border: 1px solid #374151; display: flex; justify-content: space-between; align-items: center; gap: 10px; }
        .account-info { font-size: 13px; color: #e2e8f0; }
        .btn-danger { background: #ef4444; width: auto; padding: 6px 12px; margin: 0; font-size: 12px; }
        .btn-danger:hover { background: #dc2626; }
        .btn-success { background: #22c55e; width: auto; padding: 6px 12px; margin: 0; font-size: 12px; }
        .btn-success:hover { background: #16a34a; }
        .footer { text-align: center; margin-top: 20px; font-size: 12px; color: #64748b; }
        hr { border: 0; border-top: 1px solid #1f2937; margin: 20px 0; }
    </style>
</head>
<body>
    <div class="card">
        <div class="brand">
            <h1>⚡ Vivek's Command Center ⚡</h1>
            <p>Fast Multi-Account Host Suite</p>
        </div>

        {% with messages = get_flashed_messages(with_categories=true) %}
          {% if messages %}
            {% for cat, msg in messages %}
              <div class="{{ 'success' if cat == 'success' else 'flash' }}">{{ msg }}</div>
            {% endfor %}
          {% endif %}
        {% endwith %}

        {% if step == 'phone' %}
        <form method="POST" action="/send_code">
            <label>Phone Number (with +91):</label>
            <input type="text" name="phone" required placeholder="+91xxxxxxxxxx">
            <button type="submit">Send OTP Code</button>
        </form>

        <hr>
        <h3 style="font-size: 15px; color: #38bdf8; margin-bottom: 10px;">📱 Connected Accounts ({{ accounts|length }})</h3>
        {% if accounts %}
            {% for acc in accounts %}
            <div class="account-box">
                <div class="account-info">
                    <b>{{ acc.name }}</b><br>
                    <span style="color: #94a3b8; font-size: 11px;">ID: {{ acc.id }} | Status: {{ acc.status }}</span>
                </div>
                <div style="display: flex; gap: 6px;">
                    {% if acc.status == 'Offline' %}
                    <a href="/host/{{ loop.index0 }}"><button type="button" class="btn-success">Host</button></a>
                    {% endif %}
                    <a href="/delete/{{ loop.index0 }}"><button type="button" class="btn-danger">Delete</button></a>
                </div>
            </div>
            {% endfor %}
        {% else %}
            <p style="font-size: 12px; color: #64748b; text-align: center;">No accounts added yet.</p>
        {% endif %}

        {% elif step == 'otp' %}
        <form method="POST" action="/verify_otp">
            <label>Enter Telegram OTP Code:</label>
            <input type="text" name="otp" required placeholder="12345">
            <button type="submit">Verify OTP</button>
        </form>
        {% elif step == 'password' %}
        <form method="POST" action="/verify_password">
            <label>Enter 2FA Cloud Password:</label>
            <input type="password" name="password" required placeholder="Your 2FA password">
            <button type="submit">Complete Login</button>
        </form>
        {% endif %}
        <div class="footer">Automated by Vivek 🇧🇼</div>
    </div>
</body>
</html>
"""


def get_saved_accounts():
    accounts = []
    lines = read_session_lines()
    for idx, line in enumerate(lines):
        parts = line.split("|")
        if len(parts) == 3:
            api_id, api_hash, session_str = parts
            status = "Online" if session_str in running_clients else "Offline"
            name = running_clients.get(session_str, {}).get("name", f"Account {idx+1}")
            acc_id = running_clients.get(session_str, {}).get("id", "Unknown")
            accounts.append({
                "name": name,
                "id": acc_id,
                "status": status,
                "api_id": api_id,
                "api_hash": api_hash,
                "session": session_str,
            })
    return accounts


def schedule_coro(coro):
    if bot_loop and bot_loop.is_running():
        return asyncio.run_coroutine_threadsafe(coro, bot_loop)
    return None


@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "active_clients": len(running_clients),
        "ping_interval_sec": SELF_PING_INTERVAL,
    }), 200


@app.route("/")
def index():
    accounts = get_saved_accounts()
    return render_template_string(HTML_TEMPLATE, step="phone", accounts=accounts)


@app.route("/send_code", methods=["POST"])
def send_code():
    try:
        phone = request.form.get("phone", "").strip()
        if not phone:
            flash("Phone number is required!", "error")
            return redirect(url_for("index"))

        loop = asyncio.new_event_loop()
        client = TelegramClient(StringSession(), DEFAULT_API_ID, DEFAULT_API_HASH, loop=loop)
        loop.run_until_complete(client.connect())
        sent = loop.run_until_complete(client.send_code_request(phone))

        with temp_lock:
            old = temp_logins.get("current")
            if old and old.get("loop") and not old["loop"].is_closed():
                try:
                    old["loop"].run_until_complete(old["client"].disconnect())
                    old["loop"].close()
                except Exception:
                    pass
            temp_logins["current"] = {
                "client": client,
                "phone": phone,
                "phone_code_hash": sent.phone_code_hash,
                "loop": loop,
            }

        return render_template_string(HTML_TEMPLATE, step="otp", accounts=[])
    except Exception as e:
        flash(f"Error: {str(e)}", "error")
        return redirect(url_for("index"))


@app.route("/verify_otp", methods=["POST"])
def verify_otp():
    otp = request.form.get("otp", "").strip()
    with temp_lock:
        data = temp_logins.get("current")
    if not data:
        flash("Session expired. Please request OTP again.", "error")
        return redirect(url_for("index"))

    client = data["client"]
    phone = data["phone"]
    phone_code_hash = data["phone_code_hash"]
    loop = data["loop"]

    try:
        loop.run_until_complete(client.sign_in(phone=phone, code=otp, phone_code_hash=phone_code_hash))
        session_str = client.session.save()
        append_session_line(DEFAULT_API_ID, DEFAULT_API_HASH, session_str)

        try:
            loop.run_until_complete(client.disconnect())
        except Exception:
            pass
        loop.close()

        with temp_lock:
            temp_logins.pop("current", None)

        schedule_coro(start_single_client(DEFAULT_API_ID, DEFAULT_API_HASH, session_str))
        flash("Account connected and saved!", "success")
        return redirect(url_for("index"))
    except SessionPasswordNeededError:
        return render_template_string(HTML_TEMPLATE, step="password", accounts=[])
    except Exception as e:
        flash(f"Invalid OTP or Error: {str(e)}", "error")
        return redirect(url_for("index"))


@app.route("/verify_password", methods=["POST"])
def verify_password():
    password = request.form.get("password", "").strip()
    with temp_lock:
        data = temp_logins.get("current")
    if not data:
        flash("Session expired. Please start again.", "error")
        return redirect(url_for("index"))

    client = data["client"]
    loop = data["loop"]

    try:
        loop.run_until_complete(client.sign_in(password=password))
        session_str = client.session.save()
        append_session_line(DEFAULT_API_ID, DEFAULT_API_HASH, session_str)

        try:
            loop.run_until_complete(client.disconnect())
        except Exception:
            pass
        loop.close()

        with temp_lock:
            temp_logins.pop("current", None)

        schedule_coro(start_single_client(DEFAULT_API_ID, DEFAULT_API_HASH, session_str))
        flash("Account connected and saved!", "success")
        return redirect(url_for("index"))
    except Exception as e:
        flash(f"2FA Error: {str(e)}", "error")
        return redirect(url_for("index"))


@app.route("/delete/<int:index>")
def delete_account(index):
    lines = read_session_lines()
    if 0 <= index < len(lines):
        parts = lines[index].split("|")
        if len(parts) == 3:
            s_str = parts[2]
            if s_str in running_clients:
                try:
                    fut = schedule_coro(running_clients[s_str]["client"].disconnect())
                    if fut:
                        fut.result(timeout=5)
                except Exception:
                    pass
                running_clients.pop(s_str, None)
        lines.pop(index)
        write_session_lines(lines)
        flash("Account deleted successfully!", "success")
    return redirect(url_for("index"))


@app.route("/host/<int:index>")
def host_account(index):
    accounts = get_saved_accounts()
    if 0 <= index < len(accounts):
        acc = accounts[index]
        if acc["session"] not in running_clients:
            schedule_coro(start_single_client(acc["api_id"], acc["api_hash"], acc["session"]))
            flash(f"Hosting started for {acc['name']}!", "success")
    return redirect(url_for("index"))


# ═══════════════ USERBOT COMMAND REGISTRATION ═══════════════

def cancel_task(chat_id, client_id, task_type):
    key = (chat_id, client_id, task_type)
    task = active_tasks.pop(key, None)
    if task and not task.done():
        task.cancel()
        return True
    return False


def register_userbot_events(client, client_id):
    acc_key = str(client_id)

    @client.on(events.NewMessage(pattern=rf"{P}execute$"))
    async def execute_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        menu_text = (
            f"<i>author : V I V E K [Acc: {client_id}]</i>\n"
            "<code>────────────────────────</code>\n\n"
            "› <code>swipe</code> | <code>stopswipe</code>\n"
            "› <code>spam</code> | <code>stopspam</code>\n"
            "› <code>photospam</code> | <code>stopphotospam</code>\n"
            "› <code>forwardspam</code> | <code>stopforwardspam</code>\n"
            "› <code>stickerspam</code> | <code>stopstickerspam</code>\n"
            "› <code>autoreply</code> | <code>stopautoreply</code>\n"
            "› <code>mute</code> | <code>stopmute</code>\n"
            "› <code>clone</code> | <code>reverse</code>\n"
            "› <code>bio</code> | <code>dp</code> | <code>name</code>\n"
            "› <code>delay</code> | <code>ping</code> | <code>stop</code>\n\n"
            "<code>────────────────────────</code>\n"
            f"<i>author : V I V E K [Acc: {client_id}]</i>"
        )
        await event.edit(menu_text, parse_mode="html")

    @client.on(events.NewMessage(pattern=rf"{P}ping$"))
    async def ping_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        start = asyncio.get_event_loop().time()
        msg = await event.reply("⚡ Pinging...")
        end = asyncio.get_event_loop().time()
        await msg.edit(f"**🏓 Pong [{client_id}]!** `{(end - start) * 1000:.2f}ms`")

    @client.on(events.NewMessage(pattern=rf"{P}delay\s+(.+)"))
    async def delay_cmd(event):
        global current_delay
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        try:
            new_delay = float(event.pattern_match.group(1).strip())
            if new_delay < 0:
                return await event.reply("**❌ Delay cannot be negative!**")
            current_delay = new_delay
            await event.reply(f"**⚡ Delay updated to:** `{current_delay}s`")
        except ValueError:
            await event.reply("**❌ Invalid number!**")

    @client.on(events.NewMessage(pattern=rf"{P}bio\s+(.+)"))
    async def bio_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        new_bio = event.pattern_match.group(1).strip()
        await event.reply("🔄 Updating bio for all hosted accounts...")
        count = 0
        for s_str, data in list(running_clients.items()):
            acc_client = data["client"]
            try:
                await acc_client(UpdateProfileRequest(about=new_bio))
                count += 1
                await asyncio.sleep(0.5)
            except Exception as e:
                log.error(f"Bio update error: {e}")
        await event.reply(f"**✅ Bio updated successfully for `{count}` accounts!**")

    @client.on(events.NewMessage(pattern=rf"{P}name\s+(.+)"))
    async def name_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        new_name = event.pattern_match.group(1).strip()
        await event.reply("🔄 Updating name for all hosted accounts...")
        count = 0
        for s_str, data in list(running_clients.items()):
            acc_client = data["client"]
            try:
                await acc_client(UpdateProfileRequest(first_name=new_name, last_name=""))
                count += 1
                await asyncio.sleep(0.5)
            except Exception as e:
                log.error(f"Name update error: {e}")
        await event.reply(f"**✅ Name updated successfully for `{count}` accounts!**")

    @client.on(events.NewMessage(pattern=rf"{P}dp$"))
    async def dp_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        reply = await event.get_reply_message()
        if not reply or not reply.media:
            return await event.reply("**❌ Reply to a photo to set DP!**")

        await event.reply("🔄 Downloading photo and updating DP for all hosted accounts...")
        photo_path = await client.download_media(reply.media)

        count = 0
        for s_str, data in list(running_clients.items()):
            acc_client = data["client"]
            try:
                file = await acc_client.upload_file(photo_path)
                await acc_client(UploadProfilePhotoRequest(file=file))
                count += 1
                await asyncio.sleep(1)
            except Exception as e:
                log.error(f"DP update error: {e}")

        if photo_path and os.path.exists(photo_path):
            os.remove(photo_path)

        await event.reply(f"**✅ Profile picture updated successfully for `{count}` accounts!**")

    @client.on(events.NewMessage(pattern=rf"{P}swipe(?:\s+(.+))?$"))
    async def swipe_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        reply = await event.get_reply_message()
        if not reply:
            return await event.reply("**❌ Reply to a message!**")
        text = (event.pattern_match.group(1) or reply.text or "").strip()
        if not text:
            return await event.reply("**❌ Replied message has no text!**")
        chat_id = event.chat_id
        await event.delete()

        cancel_task(chat_id, client_id, "swipe")

        async def loop_swipe():
            try:
                while True:
                    await client.send_message(chat_id, text, reply_to=reply.id)
                    await asyncio.sleep(current_delay)
            except asyncio.CancelledError:
                pass

        active_tasks[(chat_id, client_id, "swipe")] = asyncio.create_task(loop_swipe())

    @client.on(events.NewMessage(pattern=rf"{P}stopswipe$"))
    async def stopswipe_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        stopped = cancel_task(event.chat_id, client_id, "swipe")
        await event.reply("**🛑 Swipe stopped!**" if stopped else "**ℹ️ No active swipe in this chat.**")

    @client.on(events.NewMessage(pattern=rf"{P}spam(?:\s+(.+))?$"))
    async def spam_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        arg_text = (event.pattern_match.group(1) or "").strip()
        reply = await event.get_reply_message()
        replied_text = (reply.text or "").strip() if reply else ""
        text = arg_text or replied_text
        if not text:
            return await event.reply("**❌ Reply to a text message or use `/spam <text>`!**")

        chat_id = event.chat_id
        await event.delete()

        cancel_task(chat_id, client_id, "spam")

        async def loop_spam():
            try:
                while True:
                    clients_list = [data["client"] for data in running_clients.values()]
                    if not clients_list:
                        clients_list = [client]

                    for acc_client in clients_list:
                        try:
                            await acc_client.send_message(chat_id, text)
                        except Exception:
                            pass
                        await asyncio.sleep(current_delay)
            except asyncio.CancelledError:
                pass

        active_tasks[(chat_id, client_id, "spam")] = asyncio.create_task(loop_spam())

    @client.on(events.NewMessage(pattern=rf"{P}stopspam$"))
    async def stopspam_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        stopped = cancel_task(event.chat_id, client_id, "spam")
        await event.reply("**🛑 Spam stopped!**" if stopped else "**ℹ️ No active spam in this chat.**")

    @client.on(events.NewMessage(pattern=rf"{P}autoreply\s+(.+)"))
    async def autoreply_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        reply = await event.get_reply_message()
        if not reply or not reply.sender_id:
            return await event.reply("**❌ Reply to target user!**")
        text = event.pattern_match.group(1).strip()
        c_key = str(event.chat_id)
        u_key = str(reply.sender_id)
        autoreply_storage.setdefault(acc_key, {}).setdefault(c_key, {})[u_key] = text
        save_persistent_state()
        await event.reply(f"**✅ Autoreply set for user ID:** `{reply.sender_id}`")

    @client.on(events.NewMessage(pattern=rf"{P}stopautoreply$"))
    async def stopautoreply_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        c_key = str(event.chat_id)
        reply = await event.get_reply_message()
        acc_map = autoreply_storage.get(acc_key, {})
        chat_map = acc_map.get(c_key, {})

        if not chat_map:
            return await event.reply("**ℹ️ No active autoreply in this chat.**")

        if reply and reply.sender_id:
            u_key = str(reply.sender_id)
            if u_key in chat_map:
                del chat_map[u_key]
                if not chat_map:
                    acc_map.pop(c_key, None)
                save_persistent_state()
                return await event.reply(f"**🛑 Autoreply stopped for user ID:** `{reply.sender_id}`")
            return await event.reply("**ℹ️ No autoreply set for this replied user.**")

        acc_map.pop(c_key, None)
        save_persistent_state()
        await event.reply("**🛑 All autoreplies in this chat stopped!**")

    @client.on(events.NewMessage(incoming=True))
    async def incoming_autoreply(event):
        c_key = str(event.chat_id)
        u_key = str(event.sender_id)
        reply_text = autoreply_storage.get(acc_key, {}).get(c_key, {}).get(u_key)
        if reply_text:
            try:
                await event.reply(reply_text)
            except Exception:
                pass

    @client.on(events.NewMessage(pattern=rf"{P}photospam$"))
    async def photospam_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        reply = await event.get_reply_message()
        if not reply or not reply.media:
            return await event.reply("**❌ Reply to a photo!**")
        chat_id = event.chat_id
        media = reply.media
        await event.delete()

        cancel_task(chat_id, client_id, "photospam")

        async def loop_photo():
            try:
                while True:
                    await client.send_file(chat_id, media)
                    await asyncio.sleep(current_delay)
            except asyncio.CancelledError:
                pass

        active_tasks[(chat_id, client_id, "photospam")] = asyncio.create_task(loop_photo())

    @client.on(events.NewMessage(pattern=rf"{P}stopphotospam$"))
    async def stopphotospam_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        stopped = cancel_task(event.chat_id, client_id, "photospam")
        await event.reply("**🛑 Photo spam stopped!**" if stopped else "**ℹ️ No active photo spam in this chat.**")

    @client.on(events.NewMessage(pattern=rf"{P}forwardspam$"))
    async def forwardspam_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        reply = await event.get_reply_message()
        if not reply:
            return await event.reply("**❌ Reply to a message!**")
        chat_id = event.chat_id
        await event.delete()

        cancel_task(chat_id, client_id, "forwardspam")

        async def loop_fwd():
            try:
                while True:
                    await client.forward_messages(chat_id, reply)
                    await asyncio.sleep(current_delay)
            except asyncio.CancelledError:
                pass

        active_tasks[(chat_id, client_id, "forwardspam")] = asyncio.create_task(loop_fwd())

    @client.on(events.NewMessage(pattern=rf"{P}stopforwardspam$"))
    async def stopforwardspam_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        stopped = cancel_task(event.chat_id, client_id, "forwardspam")
        await event.reply("**🛑 Forward spam stopped!**" if stopped else "**ℹ️ No active forward spam in this chat.**")

    @client.on(events.NewMessage(pattern=rf"{P}stickerspam$"))
    async def stickerspam_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        reply = await event.get_reply_message()
        if not reply or not reply.sticker:
            return await event.reply("**❌ Reply to a sticker!**")
        chat_id = event.chat_id
        sticker = reply.sticker
        await event.delete()

        cancel_task(chat_id, client_id, "stickerspam")

        async def loop_sticker():
            try:
                while True:
                    await client.send_file(chat_id, sticker)
                    await asyncio.sleep(current_delay)
            except asyncio.CancelledError:
                pass

        active_tasks[(chat_id, client_id, "stickerspam")] = asyncio.create_task(loop_sticker())

    @client.on(events.NewMessage(pattern=rf"{P}stopstickerspam$"))
    async def stopstickerspam_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        stopped = cancel_task(event.chat_id, client_id, "stickerspam")
        await event.reply("**🛑 Sticker spam stopped!**" if stopped else "**ℹ️ No active sticker spam in this chat.**")

    @client.on(events.NewMessage(pattern=rf"{P}mute$"))
    async def mute_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        reply = await event.get_reply_message()
        if not reply or not reply.sender_id:
            return await event.reply("**❌ Reply to user!**")
        user_list = muted_users.setdefault(acc_key, [])
        if reply.sender_id not in user_list:
            user_list.append(reply.sender_id)
            save_persistent_state()
        await event.reply(f"**🔇 Muted user ID:** `{reply.sender_id}`")

    @client.on(events.NewMessage(pattern=rf"{P}stopmute$"))
    async def stopmute_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        reply = await event.get_reply_message()
        user_list = muted_users.get(acc_key, [])
        if not user_list:
            return await event.reply("**ℹ️ No muted users for this account.**")

        if reply and reply.sender_id:
            if reply.sender_id in user_list:
                user_list.remove(reply.sender_id)
                save_persistent_state()
                return await event.reply(f"**🔊 Unmuted user ID:** `{reply.sender_id}`")
            return await event.reply("**ℹ️ Replied user is not muted.**")

        muted_users[acc_key] = []
        save_persistent_state()
        await event.reply("**🔊 Unmuted all users for this account!**")

    @client.on(events.NewMessage(incoming=True))
    async def mute_listener(event):
        if event.sender_id in muted_users.get(acc_key, []):
            try:
                await event.delete()
            except Exception:
                pass

    original_profile = {}

    @client.on(events.NewMessage(pattern=rf"{P}clone$"))
    async def clone_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        reply = await event.get_reply_message()
        target = reply.sender_id if reply else None
        if not target:
            return await event.reply("**❌ Reply to target user!**")

        try:
            me = await client.get_me()
            my_full = await client(GetFullUserRequest(me.id))
            original_profile["first_name"] = me.first_name
            original_profile["last_name"] = me.last_name or ""
            original_profile["about"] = my_full.about or ""

            old_photos = await client.get_profile_photos("me", limit=1)
            original_profile["photo"] = await client.download_profile_photo(old_photos[0]) if old_photos else None

            user_full = await client(GetFullUserRequest(target))
            user_entity = await client.get_entity(target)

            await client(UpdateProfileRequest(
                first_name=user_entity.first_name,
                last_name=user_entity.last_name or "",
                about=user_full.about or "",
            ))

            photo = await client.download_profile_photo(target)
            if photo:
                await client(UploadProfilePhotoRequest(file=await client.upload_file(photo)))
                os.remove(photo)
            await event.reply("**✨ Profile cloned successfully!**")
        except Exception as e:
            await event.reply(f"**❌ Error:** {str(e)}")

    @client.on(events.NewMessage(pattern=rf"{P}reverse$"))
    async def reverse_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        if not original_profile:
            return await event.reply("**❌ No backup found!**")
        try:
            await client(UpdateProfileRequest(
                first_name=original_profile["first_name"],
                last_name=original_profile["last_name"],
                about=original_profile["about"],
            ))
            if original_profile.get("photo") and os.path.exists(original_profile["photo"]):
                await client(UploadProfilePhotoRequest(file=await client.upload_file(original_profile["photo"])))
            await event.reply("**✨ Profile restored successfully!**")
        except Exception as e:
            await event.reply(f"**❌ Error:** {str(e)}")

    @client.on(events.NewMessage(pattern=rf"{P}stop$"))
    async def stop_cmd(event):
        if event.sender_id != SUPEROWNER_ID and not event.out:
            return
        chat_id = event.chat_id
        c_key = str(chat_id)
        count = 0

        for key in list(active_tasks.keys()):
            c_id, c_acc, _ = key
            if c_id == chat_id and c_acc == client_id:
                task = active_tasks.pop(key, None)
                if task and not task.done():
                    task.cancel()
                count += 1

        state_changed = False
        if acc_key in autoreply_storage and c_key in autoreply_storage[acc_key]:
            autoreply_storage[acc_key].pop(c_key, None)
            state_changed = True
            count += 1

        if muted_users.get(acc_key):
            muted_users[acc_key] = []
            state_changed = True
            count += 1

        if state_changed:
            save_persistent_state()

        await event.reply(f"**🛑 Stopped `{count}` active handlers/tasks!**")


async def start_single_client(api_id, api_hash, session_str):
    try:
        client = TelegramClient(
            StringSession(session_str),
            int(api_id),
            int(api_hash) if str(api_hash).isdigit() else api_hash,
        )
        await client.start()
        me = await client.get_me()
        running_clients[session_str] = {"client": client, "name": me.first_name, "id": me.id}
        register_userbot_events(client, me.id)
        log.info(f"✅ Userbot ready: {me.first_name} (ID: {me.id})")
        await client.run_until_disconnected()
    except Exception as e:
        log.error(f"Client error: {e}")
    finally:
        running_clients.pop(session_str, None)


async def load_saved_sessions():
    for line in read_session_lines():
        parts = line.split("|")
        if len(parts) == 3:
            asyncio.create_task(start_single_client(parts[0], parts[1], parts[2]))


def self_ping_worker():
    if not ENABLE_SELF_PING:
        return
    port = int(os.environ.get("PORT", 8080))
    target_url = f"{RENDER_EXTERNAL_URL}/health" if RENDER_EXTERNAL_URL else f"http://127.0.0.1:{port}/health"
    log.info(f"⏱️ 4-minute health check started ({SELF_PING_INTERVAL}s) -> {target_url}")
    while True:
        threading.Event().wait(SELF_PING_INTERVAL)
        try:
            with urllib.request.urlopen(target_url, timeout=10) as resp:
                resp.read()
            log.info("✅ 4-min health check OK")
        except Exception as e:
            log.warning(f"⚠️ 4-min health check failed: {e}")


bot_loop = None


def run_bot_loop():
    global bot_loop
    bot_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(bot_loop)
    bot_loop.run_until_complete(load_saved_sessions())
    bot_loop.run_forever()


def run_flask():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    threading.Thread(target=run_flask, daemon=True).start()
    if ENABLE_SELF_PING:
        threading.Thread(target=self_ping_worker, daemon=True).start()
    run_bot_loop()
