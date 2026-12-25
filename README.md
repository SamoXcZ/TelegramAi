# Telegram AI Agent (free, with workspace)

A Telegram bot that uses free OpenRouter models and can create and send files,
run Python/shell, search the web and read pages. Only you can use it.

## 1. Get your keys (do this first)

1. Telegram: message @BotFather -> /newbot (or /revoke for a new token). Copy the token.
2. OpenRouter: openrouter.ai/keys -> create a NEW key.
3. OpenRouter: openrouter.ai/settings/privacy -> turn ON the option that allows free
   models (the one about free endpoints that may train on inputs). Without it free models return errors.
4. Telegram: message @userinfobot and copy your numeric ID (e.g. 123456789).

Never paste keys in chats or commit them to GitHub. They go into Render as environment variables.

## 2. Upload to GitHub

1. Create a free GitHub account, then a new repository (can be private).
2. Add file -> Upload files -> upload bot.py, requirements.txt, README.md (all at the top level, not in a folder).
3. Commit.

## 3. Deploy on Render (free)

1. render.com -> sign up with GitHub.
2. New -> Web Service -> pick your repository.
3. Settings:
   - Runtime: Python 3
   - Build Command: pip install -r requirements.txt
   - Start Command: python bot.py
   - Instance type: Free
4. Environment variables (Add):
   - BOT_TOKEN = your Telegram token
   - OPENROUTER_KEY = your OpenRouter key
   - ALLOWED_USERS = your Telegram ID (several IDs: separate with commas)
   - PYTHON_VERSION = 3.12.3
5. Create Web Service. After the build, the logs should say "Starting webhook mode".
6. Message your bot: /start

The bot sets its own webhook using Render's URL, so no extra setup is needed.

## Notes

- Free Render sleeps after ~15 min idle. The first reply after a break can take up to a minute.
  Telegram retries the message, so it still gets answered.
- Files in the workspace are temporary and disappear when Render restarts the service.
  Ask the bot to send files to you in Telegram.
- If the bot says "Not authorized", it shows your Telegram ID. Put that in ALLOWED_USERS and redeploy.
- Run on your own PC instead: install Python, run `pip install -r requirements.txt`, set the
  BOT_TOKEN, OPENROUTER_KEY and ALLOWED_USERS environment variables, then `python bot.py`.
  Without a public URL it uses polling mode automatically.

## Safety

run_python and run_shell run real commands on the server. This is not a hardened sandbox.
That is why only ALLOWED_USERS can use the bot. Keep that list to yourself and trusted people.
The bot and API keys are not passed to code the bot runs, but never run this open to the public.

## Commands

/start /help /new /model /files /getfile name /wipe

You can also send the bot a file (with a caption saying what to do) and it will work with it.
