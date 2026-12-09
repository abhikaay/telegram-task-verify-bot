# Telegram Task-Verify Bot (Render Free Web Service + MongoDB)

A Python Telegram bot built for **Render's free Web Service** with **MongoDB Atlas** persistence (plus automatic SQLite fallback for local testing).

## How It Works

1. **Admin adds tasks** (`/addtask`):
   - **Bot / Website Link**: e.g., another Telegram bot's link (`https://t.me/OtherBot?start=123`) or YouTube/website link, with custom button title, instructions, and wait timer.
   - **Telegram Channel / Group**: checks real membership via Telegram `getChatMember` (bot must be admin in that channel/group).
2. **Admin generates a custom link**:
   - Simply send a URL like `youtube.com` or `Here YouTube | https://youtube.com` directly to the bot (or use `/newlink`).
   - Bot replies with a custom share link: `https://t.me/<YourBot>?start=<slug>` and button label (e.g. `Here YouTube`).
3. **User opens the custom link**:
   - Sees the title (`🔒 Here YouTube`), task instructions, task button(s), and **`✅ Verify & Unlock`**.
   - When the user taps a Bot/Website task button, Render's `/go/<token>` endpoint records the click timestamp and redirects to your task link.
   - When the user returns and taps **`✅ Verify & Unlock`**:
     - External/bot links verify that the user actually clicked the link and waited the configured seconds.
     - Channel/group tasks verify actual membership via `getChatMember`.
   - Once all tasks pass, the bot unlocks and shows the destination button (`🔗 Here YouTube` -> `https://youtube.com`).

---

## Deploy on Render (Free Web Service)

1. **Create a free MongoDB database** on [MongoDB Atlas](https://www.mongodb.com/atlas):
   - Create an M0 Free cluster.
   - In **Network Access**, allow `0.0.0.0/0` (Render free IPs are dynamic).
   - Copy your connection string (`mongodb+srv://...`).
2. **Create a Telegram Bot**:
   - Message [@BotFather](https://t.me/BotFather) -> `/newbot` -> copy `BOT_TOKEN`.
   - Get your Telegram numeric user ID from [@userinfobot](https://t.me/userinfobot).
3. **Push this folder to GitHub**, then on [Render](https://render.com):
   - Click **New + -> Web Service** (or **Blueprint** using `render.yaml`).
   - Plan: **Free**
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `python main.py`
   - Health Check Path: `/health`
   - Add Environment Variables:
     - `BOT_TOKEN` = your BotFather token
     - `ADMIN_IDS` = your Telegram user ID (comma-separated for multiple admins)
     - `MONGODB_URI` = your MongoDB Atlas `mongodb+srv://...` URI
     - `MONGODB_DB_NAME` = `task_verify_bot`
     - `WEBHOOK_SECRET` = any random string
     - `DEFAULT_WAIT_SECONDS` = `5`
   - *Note:* Render automatically injects `RENDER_EXTERNAL_URL` and `PORT`, so the bot automatically registers its `/webhook` and `/go/` click tracker!

> **Tip for Render Free Tier:** Free Web Services sleep after 15 minutes of inactivity. Incoming Telegram webhooks wake the service up automatically, or you can point [UptimeRobot](https://uptimerobot.com/) at `https://<your-app>.onrender.com/health` every 5–10 minutes to keep it warm.

---

## Admin Commands

- `/admin` — Open Admin Control Panel
- `/addtask` — Add a task (another bot link, website, or Telegram channel/group)
- `/tasks` — Enable, disable, or delete tasks
- `/newlink` — Step-by-step custom locked link creator
- `/links` — List recent custom links and unlock counts
- `/setnotice` — Customize the instruction message shown above tasks
- **Quick Send**: Send `youtube.com` or `Here YouTube | https://youtube.com` directly to generate a locked link immediately.

## Local Testing

```bash
pip install -r requirements.txt
cp .env.example .env
# Edit .env with BOT_TOKEN and ADMIN_IDS (leave MONGODB_URI empty for SQLite fallback)
FORCE_POLLING=true python main.py
```

Run unit tests:

```bash
python -m unittest discover -s tests -v
```
