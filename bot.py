"""
Telegram AI agent with a workspace.
- Free OpenRouter models (auto-picks free models that support tools, falls back if one fails)
- Tools: create/read/list/send files, run Python, run shell, fetch web pages, web search
- Commands: /start /help /new /model /files /getfile /wipe
- Only users listed in ALLOWED_USERS can use it.
"""
import asyncio
import hashlib
import html as htmllib
import json
import logging
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

# ---------------- Config ----------------
BOT_TOKEN = os.environ["BOT_TOKEN"]
def env_key(name: str) -> str:
    return os.environ.get(name, "").strip().strip("\"'").strip()


OPENROUTER_KEY = env_key("OPENROUTER_KEY")
GROQ_KEY = env_key("GROQ_API_KEY")
CEREBRAS_KEY = env_key("CEREBRAS_API_KEY")
if not (GROQ_KEY or CEREBRAS_KEY or OPENROUTER_KEY):
    raise SystemExit("Set GROQ_API_KEY (recommended), CEREBRAS_API_KEY or OPENROUTER_KEY in the environment variables.")
ALLOWED = set()
for part in os.environ.get("ALLOWED_USERS", "").split(","):
    part = part.strip()
    if part.lstrip("-").isdigit():
        ALLOWED.add(int(part))

WORKSPACE_ROOT = Path(os.environ.get("WORKSPACE_DIR", "/tmp/workspace"))
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]
MAX_STEPS = int(os.environ.get("MAX_STEPS", "30"))        # max tool-use rounds per message
MAX_HISTORY = 20        # messages remembered per chat
RUN_TIMEOUT = int(os.environ.get("RUN_TIMEOUT", "240"))   # seconds a code/shell run may take
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"

PREFERRED = [
    "meta-llama/llama-3.3-70b-instruct:free",
    "qwen/qwen3-235b-a22b:free",
    "deepseek/deepseek-chat-v3-0324:free",
    "mistralai/mistral-small-3.2-24b-instruct:free",
    "google/gemma-3-27b-it:free",
]

# Providers are tried in this order: Groq (fastest), Cerebras, OpenRouter.
PROVIDERS = {}
if GROQ_KEY:
    PROVIDERS["groq"] = {
        "base": "https://api.groq.com/openai/v1", "key": GROQ_KEY, "limit": 4,
        "pref": ["openai/gpt-oss-120b", "llama-3.3-70b-versatile", "qwen/qwen3-32b",
                 "openai/gpt-oss-20b", "llama-3.1-8b-instant"],
    }
if CEREBRAS_KEY:
    PROVIDERS["cerebras"] = {
        "base": "https://api.cerebras.ai/v1", "key": CEREBRAS_KEY, "limit": 3,
        "pref": ["gpt-oss-120b", "llama-3.3-70b", "qwen-3-235b-a22b-instruct-2507", "llama3.1-8b"],
    }
if OPENROUTER_KEY:
    PROVIDERS["openrouter"] = {
        "base": "https://openrouter.ai/api/v1", "key": OPENROUTER_KEY, "limit": 4, "pref": PREFERRED,
    }
SKIP_MODELS = ("whisper", "guard", "tts", "orpheus", "playai", "allam", "embed", "safeguard")

SYSTEM_PROMPT = """You are a capable AI agent inside a Telegram bot. You have a private workspace (a folder) and tools.
Tools: create_file, send_zip, read_file, list_files, send_file, run_python, run_shell, web_fetch, web_search.
Rules:
- Be FAST. Use as few tool calls as possible. Don't explain a plan first, just do the work.
- When asked to make a file (txt, md, csv, html, code, docx, xlsx, pdf...), create it in the workspace and then call send_file so the user receives it. Never say you cannot create files.
- For a project with several files (e.g. an iOS Theos tweak), make ONE send_zip call with all the files. For a Theos tweak the files are: Tweak.x, Makefile, control, and <Name>.plist. Do NOT install or build Theos here, there is no iOS SDK on this server. The user compiles it elsewhere. Just write correct Theos/Logos code and send the zip.
- For calculations, data work, or generating binary files, write Python and run it with run_python. Libraries available: requests, openpyxl, python-docx, fpdf2.
- Use web_search / web_fetch for anything current or that you don't know.
- If a tool errors, read the error, fix the problem and try again.
- Reply in the user's language. Keep answers short and clear, plain text (no markdown tables).
"""

TOOLS = [
    {"type": "function", "function": {
        "name": "create_file", "description": "Create or overwrite a text file in the workspace.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "File name, e.g. notes.txt or src/app.py"},
            "content": {"type": "string"}}, "required": ["name", "content"]}}},
    {"type": "function", "function": {
        "name": "send_zip",
        "description": "Create a zip from several files and send it to the user in ONE step. "
                       "files is an object mapping file path to file content, e.g. {\"Tweak.x\": \"...\", \"Makefile\": \"...\"}.",
        "parameters": {"type": "object", "properties": {
            "zip_name": {"type": "string", "description": "e.g. MyTweak.zip"},
            "files": {"type": "object", "additionalProperties": {"type": "string"}}},
            "required": ["zip_name", "files"]}}},
    {"type": "function", "function": {
        "name": "read_file", "description": "Read a text file from the workspace.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "list_files", "description": "List files in the workspace.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "send_file", "description": "Send a workspace file to the user in Telegram.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "run_python", "description": "Run Python 3 code in the workspace folder. Returns stdout/stderr.",
        "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}},
    {"type": "function", "function": {
        "name": "run_shell", "description": "Run a shell command in the workspace folder (e.g. ls, pip install x).",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "web_fetch", "description": "Download a web page and return its text.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "web_search", "description": "Search the web and return top results (title, url, snippet).",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
]

HISTORY: dict[int, list] = {}
CHAT_MODEL: dict[int, str] = {}
_models_cache = {"t": 0.0, "list": []}
HTTP = httpx.AsyncClient(timeout=90)


# ---------------- Workspace + tools ----------------
def workspace(chat_id: int) -> Path:
    p = WORKSPACE_ROOT / str(chat_id)
    p.mkdir(parents=True, exist_ok=True)
    return p


def safe_path(ws: Path, name: str) -> Path:
    root = ws.resolve()
    p = (ws / name).resolve()
    if p != root and root not in p.parents:
        raise ValueError("path is outside the workspace")
    return p


def clip(text: str, n: int = 3500) -> str:
    return text if len(text) <= n else text[:n] + f"\n...[cut, {len(text) - n} more chars]"


def trim_history(h: list, n: int) -> list:
    h = h[-n:]
    while h and h[0].get("role") != "user":  # never start in the middle of a tool exchange
        h = h[1:]
    return h


def run_proc(cmd, ws: Path, shell: bool) -> str:
    # Secrets (bot token, API key) are NOT passed to the child process.
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(ws), "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8"}
    try:
        p = subprocess.run(cmd, shell=shell, cwd=ws, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT)
        out = p.stdout or ""
        if p.stderr:
            out += "\n[stderr]\n" + p.stderr
        out += f"\n[exit code {p.returncode}]"
        return clip(out)
    except subprocess.TimeoutExpired:
        return f"Timed out after {RUN_TIMEOUT}s"
    except Exception as e:
        return f"Run error: {e}"


def strip_html(t: str) -> str:
    t = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", t)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", htmllib.unescape(t)).strip()


def tool_web_search(q: str) -> str:
    r = httpx.post("https://html.duckduckgo.com/html/", data={"q": q}, headers={"User-Agent": UA},
                   timeout=20, follow_redirects=True)
    items = re.findall(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</a>',
                       r.text, re.S)
    if not items:
        return "No results (search may be blocked). Try web_fetch on a specific URL."
    out = []
    for href, title, snip in items[:6]:
        if "uddg=" in href:
            href = parse_qs(urlparse(href).query).get("uddg", [href])[0]
        out.append(f"{strip_html(title)}\n{href}\n{strip_html(snip)}")
    return "\n\n".join(out)


def exec_tool(name: str, args: dict, ws: Path, outbox: list) -> str:
    try:
        if name == "create_file":
            p = safe_path(ws, args["name"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(args.get("content", ""), encoding="utf-8")
            return f"Created {args['name']} ({p.stat().st_size} bytes)"
        if name == "send_zip":
            zname = re.sub(r"[^\w.\- ]", "_", str(args["zip_name"]))
            if not zname.lower().endswith(".zip"):
                zname += ".zip"
            files = args["files"]
            if isinstance(files, str):
                files = json.loads(files)
            zp = safe_path(ws, zname)
            with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
                for fname, content in files.items():
                    safe_path(ws, fname)  # rejects paths outside the workspace
                    z.writestr(fname, content)
            outbox.append(zp)
            return f"Created {zname} with {len(files)} files and queued it to be sent to the user"
        if name == "read_file":
            p = safe_path(ws, args["name"])
            return clip(p.read_text(encoding="utf-8", errors="replace"), 6000)
        if name == "list_files":
            files = [f for f in sorted(ws.rglob("*")) if f.is_file() and not f.name.startswith(".")]
            return "\n".join(f"{f.relative_to(ws)} ({f.stat().st_size} bytes)" for f in files) or "(workspace is empty)"
        if name == "send_file":
            p = safe_path(ws, args["name"])
            if not p.is_file():
                return "File not found"
            if p.stat().st_size > 49 * 1024 * 1024:
                return "File too large for Telegram (limit ~50MB)"
            outbox.append(p)
            return f"Queued {args['name']} to be sent to the user"
        if name == "run_python":
            script = ws / ".run.py"
            script.write_text(args["code"], encoding="utf-8")
            return run_proc([sys.executable, str(script)], ws, shell=False)
        if name == "run_shell":
            return run_proc(args["command"], ws, shell=True)
        if name == "web_fetch":
            r = httpx.get(args["url"], headers={"User-Agent": UA}, timeout=20, follow_redirects=True)
            ctype = r.headers.get("content-type", "")
            body = strip_html(r.text) if "html" in ctype else r.text
            return clip(f"[HTTP {r.status_code}]\n{body}", 6000)
        if name == "web_search":
            return tool_web_search(args["query"])
        return f"Unknown tool {name}"
    except Exception as e:
        return f"Tool error: {type(e).__name__}: {e}"


# ---------------- OpenRouter ----------------
class LLMError(Exception):
    pass


async def provider_models(name: str, cfg: dict) -> list[str]:
    ids = []
    try:
        r = await HTTP.get(cfg["base"] + "/models", headers={"Authorization": f"Bearer {cfg['key']}"}, timeout=15)
        data = r.json()["data"]
        if name == "openrouter":
            data = [m for m in data
                    if m["id"].endswith(":free") and "tools" in (m.get("supported_parameters") or [])]
            data.sort(key=lambda m: -(m.get("context_length") or 0))
        ids = [m["id"] for m in data if not any(s in m["id"].lower() for s in SKIP_MODELS)]
    except Exception as e:
        log.warning("%s model list failed: %s", name, e)
    pref = cfg["pref"]
    ordered = ([m for m in pref if m in ids] + [m for m in ids if m not in pref]) if ids else list(pref)
    return ordered[:cfg["limit"]]


async def free_models() -> list[str]:
    """Returns entries like 'groq|openai/gpt-oss-120b', fastest provider first."""
    if _models_cache["list"] and time.time() - _models_cache["t"] < 6 * 3600:
        return _models_cache["list"]
    lst = []
    for name, cfg in PROVIDERS.items():
        lst += [f"{name}|{m}" for m in await provider_models(name, cfg)]
    _models_cache.update(t=time.time(), list=lst)
    return lst


async def call_llm(messages: list, order: list[str]):
    errors = []
    bad = set()  # providers with a bad key
    for key in order[:8]:
        prov, model = key.split("|", 1)
        cfg = PROVIDERS.get(prov)
        if not cfg or prov in bad:
            continue
        label = f"{prov}/{model.replace(':free', '')}"
        try:
            r = await HTTP.post(
                cfg["base"] + "/chat/completions",
                headers={"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json"},
                json={"model": model, "messages": messages, "tools": TOOLS, "tool_choice": "auto"},
                timeout=60,
            )
            if r.status_code != 200:
                errors.append(f"{label}: {r.status_code} {r.text[:200]}")
                if r.status_code == 401:
                    bad.add(prov)
                continue
            data = r.json()
            if "choices" not in data:
                errors.append(f"{label}: {str(data)[:200]}")
                continue
            return data["choices"][0]["message"], key
        except Exception as e:
            errors.append(f"{label}: {type(e).__name__} {e}")
    raise LLMError("\n\n".join(errors[:3]) or "No models available")


async def run_agent(chat_id: int, user_text: str, typing) -> tuple[str, list]:
    ws = workspace(chat_id)
    hist = HISTORY.setdefault(chat_id, [])
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + hist + [{"role": "user", "content": user_text}]
    outbox: list[Path] = []

    models = await free_models()
    chosen = CHAT_MODEL.get(chat_id, "auto")
    order = ([chosen] + [m for m in models if m != chosen]) if chosen != "auto" else list(models)

    final = ""
    stopped = False
    for _ in range(MAX_STEPS):
        await typing()
        msg, used = await call_llm(messages, order)
        order = [used] + [m for m in order if m != used]  # stick with the model that works
        calls = msg.get("tool_calls")
        if not calls:
            final = (msg.get("content") or "").strip()
            break
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for c in calls:
            fn = c["function"]
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = None
            if args is None:
                result = "Invalid JSON arguments, try again."
            else:
                await typing()
                result = await asyncio.to_thread(exec_tool, fn["name"], args, ws, outbox)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
    else:
        stopped = True
        final = "Stopped: too many steps for one request. Say 'continue' and I'll pick up where I left off."

    if stopped:
        # keep the tool work in memory so "continue" resumes instead of starting over
        kept = messages[1:] + [{"role": "assistant", "content": final}]
        HISTORY[chat_id] = trim_history(kept, 40)
    else:
        hist.append({"role": "user", "content": user_text})
        hist.append({"role": "assistant", "content": final or "(done)"})
        HISTORY[chat_id] = trim_history(hist, MAX_HISTORY)
    return final, outbox


# ---------------- Telegram ----------------
async def authorized(update: Update) -> bool:
    uid = update.effective_user.id
    if uid in ALLOWED:
        return True
    if update.effective_message:
        await update.effective_message.reply_text(
            f"Not authorized. Your Telegram ID is {uid}.\n"
            "The bot owner must add it to the ALLOWED_USERS setting."
        )
    return False


async def send_long(bot, chat_id: int, text: str):
    text = text or "(empty reply)"
    for i in range(0, len(text), 4000):
        await bot.send_message(chat_id, text[i:i + 4000])


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update):
        return
    await update.message.reply_text(
        "Hi! I'm an AI agent with a workspace. I can write and send files, run Python, browse the web and more.\n\n"
        "Just tell me what to do.\n"
        "/new - new chat (clears memory)\n/model - switch model\n/files - list workspace files\n"
        "/getfile name - download a file\n/wipe - delete all workspace files\n/help"
    )


async def cmd_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update):
        return
    HISTORY.pop(update.effective_chat.id, None)
    await update.message.reply_text("New chat started. Memory cleared (files are kept, use /wipe to delete them).")


async def cmd_files(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update):
        return
    ws = workspace(update.effective_chat.id)
    files = [f for f in sorted(ws.rglob("*")) if f.is_file() and not f.name.startswith(".")]
    await update.message.reply_text("\n".join(f"{f.relative_to(ws)} ({f.stat().st_size} B)" for f in files) or "Workspace is empty.")


async def cmd_getfile(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update):
        return
    if not ctx.args:
        return await update.message.reply_text("Usage: /getfile name.txt")
    try:
        p = safe_path(workspace(update.effective_chat.id), " ".join(ctx.args))
        with open(p, "rb") as f:
            await update.message.reply_document(f, filename=p.name)
    except Exception as e:
        await update.message.reply_text(f"Can't send that file: {e}")


async def cmd_wipe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update):
        return
    ws = workspace(update.effective_chat.id)
    for f in sorted(ws.rglob("*"), reverse=True):
        try:
            f.unlink() if f.is_file() else f.rmdir()
        except Exception:
            pass
    await update.message.reply_text("Workspace wiped.")


async def cmd_model(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update):
        return
    models = await free_models()
    cur = CHAT_MODEL.get(update.effective_chat.id, "auto")
    rows = [[InlineKeyboardButton(("✅ " if cur == "auto" else "") + "🤖 Auto (best available)", callback_data="m:auto")]]
    for m in models[:10]:
        if len(m) > 60:
            continue
        label = m.replace("|", ": ").replace(":free", "")
        rows.append([InlineKeyboardButton(("✅ " if m == cur else "") + label, callback_data="m:" + m)])
    await update.message.reply_text("Choose a model (tool-capable free models):", reply_markup=InlineKeyboardMarkup(rows))


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in ALLOWED or not (q.data or "").startswith("m:"):
        return await q.answer("Not allowed")
    choice = q.data[2:]
    CHAT_MODEL[q.message.chat.id] = choice
    await q.answer("Model switched")
    await q.edit_message_text(f"Model: {'Auto' if choice == 'auto' else choice}\nUse /model to change.")


async def handle_request(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str):
    chat_id = update.effective_chat.id

    async def typing():
        try:
            await ctx.bot.send_chat_action(chat_id, ChatAction.TYPING)
        except Exception:
            pass

    try:
        reply, files = await run_agent(chat_id, text, typing)
    except LLMError as e:
        return await send_long(ctx.bot, chat_id, f"AI error details:\n\n{e}")
    except Exception as e:
        log.exception("agent failed")
        return await send_long(ctx.bot, chat_id, f"Error: {type(e).__name__}: {e}")

    if reply:
        await send_long(ctx.bot, chat_id, reply)
    seen = set()
    for p in files:
        if p in seen or not p.is_file():
            continue
        seen.add(p)
        try:
            with open(p, "rb") as f:
                await ctx.bot.send_document(chat_id, f, filename=p.name)
        except Exception as e:
            await ctx.bot.send_message(chat_id, f"Couldn't send {p.name}: {e}")
    if not reply and not files:
        await ctx.bot.send_message(chat_id, "(no reply)")


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update):
        return
    await handle_request(update, ctx, update.message.text)


async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorized(update):
        return
    doc = update.message.document
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        return await update.message.reply_text("File too big (Telegram bots can download up to 20MB).")
    ws = workspace(update.effective_chat.id)
    name = re.sub(r"[^\w.\- ]", "_", doc.file_name or "upload.bin")
    tgfile = await doc.get_file()
    await tgfile.download_to_drive(ws / name)
    caption = update.message.caption or "I uploaded this file. Look at it and tell me what it is."
    await handle_request(update, ctx, f"[The user uploaded a file saved in the workspace as: {name}]\n{caption}")


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=ctx.error)


async def post_init(app):
    await app.bot.set_my_commands([
        BotCommand("start", "Start the bot"),
        BotCommand("new", "New chat (clear memory)"),
        BotCommand("model", "Switch AI model"),
        BotCommand("files", "List workspace files"),
        BotCommand("getfile", "Download a file: /getfile name"),
        BotCommand("wipe", "Delete all workspace files"),
        BotCommand("help", "Help"),
    ])


def main():
    # Python 3.14+ no longer creates an event loop automatically, python-telegram-bot needs one.
    asyncio.set_event_loop(asyncio.new_event_loop())
    if not ALLOWED:
        log.warning("ALLOWED_USERS is empty: the bot will refuse everyone and show their Telegram ID.")
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler(["new", "reset"], cmd_new))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CommandHandler("files", cmd_files))
    app.add_handler(CommandHandler("getfile", cmd_getfile))
    app.add_handler(CommandHandler("wipe", cmd_wipe))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    url = os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if url:
        port = int(os.environ.get("PORT", "10000"))
        log.info("Starting webhook mode on port %s", port)
        app.run_webhook(
            listen="0.0.0.0", port=port, url_path="tg",
            webhook_url=url.rstrip("/") + "/tg", secret_token=WEBHOOK_SECRET,
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        log.info("No public URL found: starting polling mode (good for running on your own PC)")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
