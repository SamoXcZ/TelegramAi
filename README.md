# Telegram AI agent with Theos

A private Telegram bot with its own workspace. It saves the files you send, writes code, runs Python and shell
commands, builds Theos tweaks (.deb), inspects iOS binaries and searches the web. Only `ALLOWED_USERS` can use it.

## Deploy on Render

It must run as a **Docker** service (Theos cannot be installed on Render's Python runtime).

1. Render -> New -> Blueprint -> pick this repository (it reads `render.yaml`).
   Or: New -> Web Service -> Language: Docker.
2. Fill in the environment variables:

| Variable | Value |
|---|---|
| `BOT_TOKEN` | token from @BotFather |
| `ALLOWED_USERS` | your numeric Telegram ID (separate several with commas) |
| `API_KEY` | your AI API key |
| `API_BASE_URL` | the API's OpenAI-compatible address, usually ending in `/v1` |
| `API_MODEL` | model name(s), separated by commas. The first is used, the others are fallbacks |
| `TG_API_ID`, `TG_API_HASH` | optional, from https://my.telegram.org -> API development tools. Allows files up to 2GB |

`API_RPM` is how many requests per minute your API allows (default 10, 0 = no limit). The bot waits when it is reached.

The model must support tool calling, otherwise the bot can only chat.

Optional, for big projects: `GITHUB_REPO` (a **private** repository with a README, e.g. `you/tweak-builds`) and `GITHUB_TOKEN`
(a fine-grained token for only that repository, with read and write access to Contents, Workflows and Actions).
The bot then compiles on GitHub Actions, reads the errors, fixes them and tries again.

3. Suspend the old Python service. Two services with the same bot token fight over the webhook.

Never put keys in this repository. They only belong in Render's environment variables.

## Good to know

- Reply to any message or file (yours or the bot's) and say "do this now": the bot knows which one you mean.
- The workspace and memory are backed up to one pinned file in your chat and restored after a restart.
  Keep it pinned. The limit is about 20MB; newest files go first and the bot warns you if something doesn't fit.
- Without `TG_API_ID` and `TG_API_HASH`, Telegram limits the bot to receiving 20MB and sending 50MB.
- Free Render servers sleep when idle. Send /wake (or any message): the bot says when it is awake. They have little memory, so
  very large binaries may fail to analyze.
- A command that would use up the server's memory is stopped, so the bot stays alive. If the server does restart during a job,
  the bot tells you and "continue" picks it up from the last save.
- Long jobs continue by themselves when they reach the step limit (up to `MAX_ROUNDS`, default 10). /stop ends them.
- The bot can compile tweaks but cannot run iOS code. Test on your own device.

## Safety

The AI runs real commands on the server. In Docker they run as a separate user that cannot read the bot's keys,
but this is not a hardened sandbox. Only add people you trust to `ALLOWED_USERS`.

## Commands

/start /help /wake /new /stop /model /files /getfile name /wipe

## Tests

`pip install -r requirements.txt pytest && python -m pytest tests`
