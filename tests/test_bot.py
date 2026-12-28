"""Offline tests: fake AI API, fake Telegram, real workspace and commands."""
import asyncio, io, json, os, shutil, sys, tempfile, time, zipfile
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest

os.environ.update(BOT_TOKEN="1:test", ALLOWED_USERS="42", API_KEY="secret-key", API_MODEL="m1,m2",
                  API_BASE_URL="https://ai.test/v1/chat/completions", WORKSPACE_DIR=tempfile.mkdtemp())
for k in ("GROQ_API_KEY", "CEREBRAS_API_KEY", "OPENROUTER_KEY"):
    os.environ.pop(k, None)
os.chmod(os.environ["WORKSPACE_DIR"], 0o755)
sys.path.insert(0, str(Path(__file__).parents[1]))
import bot  # noqa: E402

CHAT = 42
TWEAK = {
    "Makefile": "TARGET := iphone:clang:16.5:14.0\nARCHS = arm64\nINSTALL_TARGET_PROCESSES = SpringBoard\n"
                "include $(THEOS)/makefiles/common.mk\nTWEAK_NAME = CITest\nCITest_FILES = Tweak.x\n"
                "CITest_CFLAGS = -fobjc-arc\ninclude $(THEOS_MAKE_PATH)/tweak.mk\n",
    "Tweak.x": "#import <UIKit/UIKit.h>\n%hook SpringBoard\n- (void)applicationDidFinishLaunching:(id)app {\n"
               "\t%orig;\n\tNSLog(@\"[CITest] loaded\");\n}\n%end\n",
    "CITest.plist": "{ Filter = { Bundles = ( \"com.apple.springboard\" ); }; }\n",
    "control": "Package: com.example.citest\nName: CITest\nVersion: 0.0.1\nArchitecture: iphoneos-arm\n"
               "Description: test\nMaintainer: test\nAuthor: test\nSection: Tweaks\nDepends: mobilesubstrate\n",
}


class FakeBot:
    id = 7

    def __init__(self, pinned=None):
        self.pinned, self.texts, self.docs, self.mid, self.edits = pinned, [], {}, 100, []
        self.reactions = []

    async def send_message(self, chat, text, **k):
        self.mid += 1; self.texts.append(text); return NS(message_id=self.mid)
    async def edit_message_text(self, text, *a, **k): self.edits.append(text)
    async def set_message_reaction(self, chat, mid, emoji): self.reactions.append(emoji)
    async def send_chat_action(self, *a): pass
    async def send_document(self, chat, f, filename=None, **k):
        self.mid += 1; self.docs[self.mid] = (filename, f if isinstance(f, bytes) else f.read())
        return NS(message_id=self.mid)
    async def edit_message_media(self, media, chat, mid, **k):
        self.docs[mid] = (bot.BACKUP_NAME, media.media.input_file_content)
    async def pin_chat_message(self, chat, mid, **k): self.pin = mid
    async def get_chat(self, chat): return NS(pinned_message=self.pinned)


def pinned(data, fail=False):
    async def dl(out):
        if fail: raise OSError("network")
        out.write(data)
    async def get_file(): return NS(download_to_memory=dl)
    return NS(document=NS(file_name=bot.BACKUP_NAME, get_file=get_file), from_user=NS(id=7), message_id=55)


def restart():
    bot.API_CALLS.clear()
    for d in (bot.HISTORY, bot.CHAT_MODEL, bot.LOCKS, bot.TASKS, bot.UPLOADS, bot.COOLDOWN, bot.RESTORED,
              bot.BACKUP_MSG, bot.BACKUP_SIG, bot.SOURCES, bot.BACKUP_TIME, bot.BACKUP_LOCKS, bot.BUSY, bot.INTERRUPTED):
        d.clear()
    shutil.rmtree(bot.workspace(CHAT))


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    restart()
    monkeypatch.setattr(bot, "AI_WAIT_HOURS", 0); monkeypatch.setattr(bot, "MAX_GIVE_UPS", 0)


def ai(monkeypatch, handler):
    seen = []
    def h(req):
        seen.append((req, json.loads(req.content)))
        return handler(len(seen), seen[-1][1])
    monkeypatch.setattr(bot, "HTTP", httpx.AsyncClient(transport=httpx.MockTransport(h)))
    return seen


def say(text): return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})
def call(*calls):
    return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [
        {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
        for i, (n, a) in enumerate(calls)]}}]})


def update(b, **msg):
    replies = []
    async def reply_text(t, **k): replies.append(t)
    m = NS(**{**dict(document=None, video=None, audio=None, voice=None, photo=(), caption=None, text=None,
                     message_id=9, reply_to_message=None, quote=None), **msg}, reply_text=reply_text)
    return NS(message=m, effective_message=m, effective_user=NS(id=CHAT), effective_chat=NS(id=CHAT)), NS(bot=b), replies


def test_request_goes_to_custom_api_and_file_is_sent(monkeypatch):
    seen = ai(monkeypatch, lambda n, body: call(("create_file", {"name": "a.txt", "content": "hi"}),
                                                ("send_file", {"name": "a.txt"})) if n == 1 else say("done"))
    b = FakeBot(); u, c, _ = update(b, text="make a.txt")
    asyncio.run(bot.on_text(u, c))
    assert str(seen[0][0].url) == "https://ai.test/v1/chat/completions"
    assert seen[0][0].headers["authorization"] == "Bearer secret-key" and seen[0][1]["model"] == "m1"
    assert "done" in b.texts and ("a.txt", b"hi") in b.docs.values()


def test_fallback_then_failed_model_is_skipped(monkeypatch):
    seen = ai(monkeypatch, lambda n, body: httpx.Response(429, text="slow") if body["model"] == "m1" else say("ok"))
    async def go():
        for _ in range(2):
            await bot.call_llm([], ["api|m1", "api|m2"])
    asyncio.run(go())
    assert [s[1]["model"] for s in seen] == ["m1", "m2", "m2"]


def test_waits_when_api_allows_one_request(monkeypatch):
    async def fast(_): pass
    monkeypatch.setattr(bot.asyncio, "sleep", fast)
    seen = ai(monkeypatch, lambda n, b: httpx.Response(429, text="concurrency_limit") if n < 3 else say("ok"))
    msg, used = asyncio.run(bot.call_llm([], ["api|m1", "api|m2"]))
    assert msg["content"] == "ok" and used == "api|m1" and len(seen) == 3


def test_per_minute_limit_waits_instead_of_failing(monkeypatch):
    slept = []
    async def fast(t): slept.append(t)
    monkeypatch.setattr(bot.asyncio, "sleep", fast)
    seen = ai(monkeypatch, lambda n, b: httpx.Response(429, text='{"code":"rate_limited"}') if n == 1 else say("ok"))
    job = bot.Job()
    async def go():
        for _ in range(10):
            assert (await bot.call_llm([], ["api|m1", "api|m2"], job))[1] == "api|m1"
    asyncio.run(go())
    assert len(seen) == 11 and slept[0] == 21 and len(slept) == 2 and 55 < slept[1] <= 61
    assert not bot.COOLDOWN


def test_hanging_ai_is_abandoned(monkeypatch):
    async def h(req):
        if json.loads(req.content)["model"] == "m1": await asyncio.sleep(30)
        return say("ok")
    monkeypatch.setattr(bot, "HTTP", httpx.AsyncClient(transport=httpx.MockTransport(h)))
    monkeypatch.setattr(bot, "LLM_TIMEOUT", 0.3)
    assert asyncio.run(bot.call_llm([], ["api|m1", "api|m2"]))[1] == "api|m2"


def test_finished_files_are_sent_even_if_the_ai_fails(monkeypatch):
    ai(monkeypatch, lambda n, b: call(("create_file", {"name": "a", "content": "hi"}), ("send_file", {"name": "a"}))
       if n == 1 else httpx.Response(500, text="down"))
    b = FakeBot(); u, c, _ = update(b, text="go"); asyncio.run(bot.on_text(u, c))
    assert "AI error" in b.texts[-1] and ("a", b"hi") in b.docs.values()


def test_build_progress_follows_theos():
    out, seen = "", []
    for line in ["==> Cleaning…", "> Making all for tweak T…", "==> \x1b[1mPreprocessing Tweak.x…\x1b[m", "==> Compiling Tweak.x (arm64)…",
                 "==> Compiling b.m (arm64)…", "==> Linking tweak T (arm64)…", "==> Signing T…", "dm.pl: building package `x'"]:
        out += line + "\n"; seen.append(bot.build_progress(out, 2))
    assert [p for p, _ in seen] == [3, 8, 12, 15, 40, 70, 86, 97]
    assert seen[3][1] == "Compiling Tweak.x (arm64)" and bot.build_progress("", 1) == (0, "Starting")


def test_live_progress_message_and_finish(monkeypatch):
    ai(monkeypatch, lambda n, b: call(("run_shell", {"command": "sleep 2"}), ("run_shell", {"command": "false"}))
       if n == 1 else say("ok"))
    b = FakeBot(); u, c, _ = update(b, text="go"); asyncio.run(bot.on_text(u, c))
    assert "⏳ Running: sleep 2" in b.texts[0] and "▓▓▓" in b.texts[0]
    assert "✅ Running: sleep 2" in b.edits[-1] and "❌ Running: false" in b.edits[-1] and "Finished in" in b.edits[-1]
    assert not bot.JOBS


def test_plain_chat_shows_no_progress_message(monkeypatch):
    ai(monkeypatch, lambda n, b: say("hello")); b = FakeBot(); u, c, _ = update(b, text="hi")
    asyncio.run(bot.on_text(u, c)); assert b.texts == ["hello"]


def old(uid, mid=5, **k):
    return NS(**{**dict(document=None, video=None, audio=None, voice=None, photo=(), caption=None, text=None,
                        message_id=mid, from_user=NS(id=uid)), **k})


def test_reply_to_own_message_and_quote(monkeypatch):
    seen = ai(monkeypatch, lambda n, b: say("ok")); b = FakeBot()
    u, c, _ = update(b, text="do this now", reply_to_message=old(CHAT, text="make a tweak that hides the dock"),
                     quote=NS(text="hides the dock"))
    asyncio.run(bot.on_text(u, c)); sent = seen[0][1]["messages"][-1]["content"]
    assert "their own earlier message" in sent and "make a tweak that hides the dock" in sent
    assert "highlighted" in sent and sent.endswith("do this now") and b.reactions == ["👀", "👍"]


def test_reply_to_files(monkeypatch):
    seen = ai(monkeypatch, lambda n, b: say("ok")); b = FakeBot(); got = []
    async def dl(p): got.append(1); Path(p).write_bytes(b"x")
    async def get_file(): return NS(download_to_drive=dl)
    bot.write_text(bot.workspace(CHAT), "T/packages/t.deb", "x")
    def ask(name, uid):
        bot.LOCKS.clear()
        u, c, _ = update(b, text="use this", reply_to_message=old(uid, document=NS(file_size=1, file_name=name, get_file=get_file)))
        asyncio.run(bot.on_text(u, c)); return seen[-1][1]["messages"][-1]["content"]
    r = ask("t.deb", 7); assert "your own earlier" in r and "as: T/packages/t.deb" in r and not got
    assert "as: old.dylib" in ask("old.dylib", CHAT) and got == [1]
    ask("old.dylib", CHAT); assert got == [1]


def test_stopped_job_is_remembered(monkeypatch):
    ai(monkeypatch, lambda n, b: httpx.Response(500, text="down")); b = FakeBot()
    u, c, _ = update(b, text="build X"); asyncio.run(bot.on_text(u, c))
    assert bot.HISTORY[CHAT][0]["content"] == "build X" and "error" in bot.HISTORY[CHAT][1]["content"]


def test_formatting():
    h = bot.to_html("# Hi **you**\n- a **b** `x<y`\n[l](https://a.b/?q=1&r=2) <i>\n```objc\nif (a < b) **p\n```")
    assert "<b>Hi you</b>" in h and "• a <b>b</b> <code>x&lt;y</code>" in h and "&lt;i&gt;" in h
    assert '<a href="https://a.b/?q=1&amp;r=2">l</a>' in h
    assert '<pre><code class="language-objc">if (a &lt; b) **p</code></pre>' in h
    parts = bot.split_md("```c\n" + "int a;\n" * 1500 + "```\nend")
    assert len(parts) > 2 and all(len(p) < 3600 and p.count("```") % 2 == 0 for p in parts)
    assert sum(p.count("int a;") for p in parts) == 1500


def test_buttons(monkeypatch):
    b = FakeBot(); bot.write_text(bot.workspace(CHAT), "d/a.txt", "hi"); u, c, _ = update(b)
    kb = []
    async def reply(t, reply_markup=None, **k): kb.append(reply_markup)
    async def answer(t=None): kb.append(t)
    u.effective_message.reply_text = reply
    asyncio.run(bot.cmd_files(u, c)); data = kb[0].inline_keyboard[0][0].callback_data
    def tap(d, uid=CHAT):
        u.callback_query = NS(data=d, from_user=NS(id=uid), answer=answer); asyncio.run(bot.on_callback(u, c))
    tap(data, 666); assert kb[-1] == "Not allowed" and not b.docs
    tap(data); assert ("a.txt", b"hi") in b.docs.values()
    tap("stop"); assert kb[-1] == "Nothing is running"


def test_strangers_are_refused(monkeypatch):
    seen = ai(monkeypatch, lambda n, b: say("no"))
    u, c, replies = update(FakeBot(), text="hi"); u.effective_user.id = 666
    asyncio.run(bot.on_text(u, c)); asyncio.run(bot.on_file(u, c))
    assert not seen and all("Not authorized" in r for r in replies)


def test_upload_without_caption_is_saved_and_used_next(monkeypatch):
    seen = ai(monkeypatch, lambda n, b: say("ok"))
    async def dl(p): Path(p).write_bytes(b"\0bin")
    async def get_file(): return NS(download_to_drive=dl)
    b = FakeBot()
    u, c, replies = update(b, document=NS(file_size=4, file_name="../x.dylib", get_file=get_file))
    asyncio.run(bot.on_file(u, c))
    assert not seen and "Saved" in replies[0]
    bot.LOCKS.clear()
    u, c, _ = update(b, text="analyze it"); asyncio.run(bot.on_text(u, c))
    assert "x.dylib" in seen[0][1]["messages"][-1]["content"]
    assert len(list(bot.workspace(CHAT).iterdir())) == 1


def test_files_and_memory_survive_restart(monkeypatch):
    ai(monkeypatch, lambda n, b: call(("create_file", {"name": "src/k.txt", "content": "keep"})) if n == 1 else say("ok"))
    b = FakeBot(); u, c, _ = update(b, text="save"); asyncio.run(bot.on_text(u, c))
    data = b.docs[b.pin][1]
    restart()
    b2 = FakeBot(pinned(data)); asyncio.run(bot.ensure_restored(b2, CHAT))
    assert (bot.workspace(CHAT) / "src/k.txt").read_text() == "keep"
    assert bot.HISTORY[CHAT][0]["content"].startswith("save\n[Steps done for this: ✅ Writing src/k.txt") and bot.BACKUP_MSG[CHAT] == 55


def test_failed_restore_never_overwrites_the_old_backup():
    b = FakeBot(pinned(b"", fail=True))
    async def go():
        await bot.ensure_restored(b, CHAT); await bot.backup(b, CHAT)
    asyncio.run(go())
    assert "couldn't restore" in b.texts[0] and 55 not in b.docs and bot.BACKUP_MSG[CHAT] != 55


def test_backup_stays_below_telegram_limit(monkeypatch):
    monkeypatch.setattr(bot, "BACKUP_MAX", 5000)
    ws = bot.workspace(CHAT)
    (ws / "big").write_bytes(os.urandom(9000)); (ws / "small").write_bytes(b"x")
    out = io.BytesIO(); _, left = bot.make_backup(CHAT, out)
    assert left == 1 and set(zipfile.ZipFile(out).namelist()) == {bot.STATE_NAME, "small"}


class FakeBig:
    """Stands in for the Telethon client."""
    def __init__(self, data, size=None): self.data, self.size, self.sent = data, size or len(data), []
    async def get_messages(self, chat, ids): self.asked = ids; return NS(file=NS(size=self.size))
    async def download_media(self, msg, file, progress_callback=None): file.write(self.data)
    async def send_file(self, chat, path, **k): self.sent.append(Path(path).name)


def big(monkeypatch, client):
    async def get(): return client
    monkeypatch.setattr(bot, "big_client", get)
    monkeypatch.setattr(bot, "BIG_FILES", True); monkeypatch.setattr(bot, "MAX_IN", 2000 * bot.MB)


def big_upload(b, size=30):
    return update(b, document=NS(file_size=size * bot.MB, file_name="big.ipa", get_file=None))


def test_big_upload_and_return_after_restart(monkeypatch):
    client = FakeBig(b"x" * 9000); big(monkeypatch, client); monkeypatch.setattr(bot, "BACKUP_MAX", 5000)
    b = FakeBot(); u, c, replies = big_upload(b); asyncio.run(bot.on_file(u, c))
    assert "Saved" in replies[-1] and (bot.workspace(CHAT) / "big.ipa").stat().st_size == 9000
    data = b.docs[b.pin][1]; restart(); client.asked = None
    asyncio.run(bot.ensure_restored(FakeBot(pinned(data)), CHAT))
    assert client.asked == 9 and (bot.workspace(CHAT) / "big.ipa").stat().st_size == 9000


def test_incomplete_big_download_is_reported(monkeypatch):
    big(monkeypatch, FakeBig(b"x", size=5))
    u, c, replies = big_upload(FakeBot()); asyncio.run(bot.on_file(u, c))
    assert "Couldn't download" in replies[-1] and not (bot.workspace(CHAT) / "big.ipa").exists()


def test_big_upload_without_setup_explains():
    u, c, replies = big_upload(FakeBot()); asyncio.run(bot.on_file(u, c))
    assert "TG_API_ID" in replies[0]


def test_big_file_is_sent_directly(monkeypatch):
    client = FakeBig(b""); big(monkeypatch, client); b = FakeBot()
    p = bot.workspace(CHAT) / "out.ipa"
    with open(p, "wb") as f: f.truncate(60 * bot.MB)
    asyncio.run(bot.send_path(b, CHAT, p))
    assert client.sent == ["out.ipa"] and not b.docs


async def start(b):
    await bot.post_init(NS(bot=b)); await bot._greeting["task"]


def test_start_does_not_wait_for_the_restore(monkeypatch):
    async def slow(*a): await asyncio.sleep(30)
    monkeypatch.setattr(bot, "ensure_restored", slow)
    b = FakeBot()
    async def cmds(x): pass
    b.set_my_commands = cmds
    async def go(): await bot.post_init(NS(bot=b)); await bot.post_stop(None)
    t = time.time(); asyncio.run(go()); assert time.time() - t < 2


def test_wake_message_on_start_and_command():
    b = FakeBot()
    async def cmds(x): pass
    b.set_my_commands = cmds
    asyncio.run(start(b))
    assert "awake" in b.texts[0]
    u, c, replies = update(b, text="/wake"); asyncio.run(bot.cmd_wake(u, c))
    assert "awake" in replies[0]


def test_paths_and_symlinks_cannot_leave_workspace():
    ws = bot.workspace(CHAT); target = Path(tempfile.mkdtemp()) / "t"; target.write_text("safe")
    (ws / ".run.py").symlink_to(target)
    assert "outside" in bot.exec_tool("run_python", {"code": "1"}, ws, [])
    assert "outside" in bot.exec_tool("create_file", {"name": "../../e", "content": ""}, ws, [])
    assert "outside" in bot.exec_tool("build_tweak", {"project": "p", "files": {"../e": ""}}, ws, [])
    assert target.read_text() == "safe"


def test_edit_and_read():
    ws = bot.workspace(CHAT); bot.write_text(ws, "f", "one two" + "x" * 13000)
    assert "Edited" in bot.exec_tool("edit_file", {"name": "f", "old": "two", "new": "2"}, ws, [])
    assert "0 times" in bot.exec_tool("edit_file", {"name": "f", "old": "zz", "new": ""}, ws, [])
    assert "offset 12000" in bot.exec_tool("read_file", {"name": "f"}, ws, [])


def test_commands_get_no_secrets_and_big_output_is_cut():
    ws = bot.workspace(CHAT)
    env = bot.exec_tool("run_shell", {"command": "env; cat /proc/$PPID/environ 2>&1"}, ws, [])
    assert "secret-key" not in env and "BOT_TOKEN" not in env
    out = bot.exec_tool("run_shell", {"command": "seq 1 200000; echo THE_END"}, ws, [])
    assert "THE_END" in out and len(out) < 10000


def test_timeout_kills_command(monkeypatch):
    monkeypatch.setattr(bot, "RUN_TIMEOUT", 1); t = time.time()
    assert "timed out" in bot.exec_tool("run_shell", {"command": "sleep 30"}, bot.workspace(CHAT), [])
    assert time.time() - t < 5


def test_stop_ends_running_command(monkeypatch):
    ai(monkeypatch, lambda n, b: call(("run_shell", {"command": "sleep 30"})))
    b = FakeBot(); u, c, _ = update(b, text="go")
    async def go():
        job = asyncio.create_task(bot.on_text(u, c))
        while not bot.PROCS.get(str(CHAT)): await asyncio.sleep(.05)
        await bot.cmd_stop(u, c); await job
    t = time.time(); asyncio.run(go())
    assert "🛑 Stopped." in b.texts and time.time() - t < 5 and not bot.PROCS[str(CHAT)]


def test_crash_during_a_job_is_reported_and_remembered(monkeypatch):
    ai(monkeypatch, lambda n, b: call(("create_file", {"name": "a.x", "content": "code"}),
                                      ("run_shell", {"command": "true || make"})) if n == 1 else say("ok"))
    b = FakeBot(); u, c, _ = update(b, text="build it"); saves = []
    real = bot.upload_backup
    async def spy(*a): await real(*a); saves.append(b.docs[b.pin][1])
    monkeypatch.setattr(bot, "upload_backup", spy)
    asyncio.run(bot.on_text(u, c))
    assert len(saves) == 2                       # before the heavy command and at the end
    async def cmds(x): pass
    for data, crashed in zip(saves, (True, False)):
        restart(); b2 = FakeBot(pinned(data)); b2.set_my_commands = cmds
        asyncio.run(start(b2))
        assert (bot.workspace(CHAT) / "a.x").read_text() == "code"
        assert ("continuing by myself" in b2.texts[0] and "build it" in b2.texts[0]) == crashed
        assert ("ok" in b2.texts) == crashed         # the job was finished without the user
        assert not bot.BUSY and not bot.INTERRUPTED


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="needs Linux")
def test_command_that_eats_memory_is_stopped(monkeypatch):
    ws = bot.workspace(CHAT)
    monkeypatch.setattr(bot, "total_memory", lambda: bot.used_memory("self") + bot.commands_memory() + 150 * bot.MB)
    limit = bot.total_memory(); monkeypatch.setattr(bot, "total_memory", lambda: limit)
    eat = "import time\nx = []\nfor _ in range(60): x.append(b'x' * 5_000_000); time.sleep(.05)\nprint('survived')"
    r = bot.exec_tool("run_python", {"code": eat}, ws, [])
    assert r.startswith("MEMORY LIMIT") and "survived" not in r
    r = bot.exec_tool("run_python", {"code": "x = b'x' * 20_000_000; import time; time.sleep(1); print('fine')"}, ws, [])
    assert "fine" in r and "MEMORY LIMIT" not in r


def test_failing_build_is_not_given_up(monkeypatch):
    results = iter(["BUILD FAILED\na.x:1:1: error: bad", "BUILD FAILED\na.x:9:1: error: bad", "BUILD OK"])
    real = bot.exec_tool
    monkeypatch.setattr(bot, "exec_tool", lambda n, *a: next(results) if n == "build_tweak" else real(n, *a))
    build = call(("build_tweak", {"project": "P"}))
    seen = ai(monkeypatch, lambda n, b: {1: build, 2: say("it is broken, sorry"), 3: build, 4: build}.get(n) or say("works"))
    monkeypatch.setattr(bot, "API_RPM", 0)
    b = FakeBot(); u, c, _ = update(b, text="go"); asyncio.run(bot.on_text(u, c))
    assert "Automatic check" in seen[2][1]["messages"][-1]["content"]
    assert "came back 2 times" in seen[3][1]["messages"][-1]["content"]
    assert "works" in b.texts and not any("still fails" in t for t in b.texts)


def test_job_that_keeps_crashing_the_server_is_paused(monkeypatch):
    seen = ai(monkeypatch, lambda n, b: say("ok"))
    async def cmds(x): pass
    def boot(restarts):
        restart()
        bot.BUSY[CHAT] = {"text": "bad job", "message": 9, "restarts": restarts}
        out = io.BytesIO(); bot.make_backup(CHAT, out); restart()
        b = FakeBot(pinned(out.getvalue())); b.set_my_commands = cmds; saves = []
        real = bot.make_backup
        def spy(chat, dest): saves.append(json.loads(json.dumps(bot.BUSY.get(chat)))); return real(chat, dest)
        monkeypatch.setattr(bot, "make_backup", spy); asyncio.run(start(b)); monkeypatch.setattr(bot, "make_backup", real)
        return b, saves
    b, saves = boot(0)
    assert "ok" in b.texts and saves[0]["restarts"] == 1 and saves[0]["text"] == "bad job" and saves[-1] is None
    n = len(seen); b, saves = boot(bot.MAX_RESTARTS)
    assert "paused" in b.texts[0] and len(seen) == n and saves == [None]


def test_used_up_limit_is_waited_for(monkeypatch):
    monkeypatch.setattr(bot, "AI_WAIT_HOURS", 1); monkeypatch.setattr(bot, "API_RPM", 0)
    real, waits = asyncio.sleep, []
    async def quick(s): waits.append(s); await real(0.001)
    monkeypatch.setattr(bot.asyncio, "sleep", quick)
    seen = ai(monkeypatch, lambda n, b: httpx.Response(402, text="insufficient_quota") if n < 7 else say("finished"))
    b = FakeBot(); u, c, _ = update(b, text="go"); asyncio.run(bot.on_text(u, c))
    assert "finished" in b.texts and {30, 60} <= set(waits)
    seen = ai(monkeypatch, lambda n, b: httpx.Response(401, text="bad key"))
    b = FakeBot(); u, c, _ = update(b, text="go"); asyncio.run(bot.on_text(u, c))
    assert any("AI error" in t for t in b.texts)    # waiting would not help here


def test_memory_is_read_without_rssanon(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "Path", lambda *a: tmp_path / "status")
    (tmp_path / "status").write_text("Name:\tx\nVmRSS:\t  2048 kB\n")
    assert bot.used_memory("1") == 2 * bot.MB


def long_job(monkeypatch, end_at):
    """An AI that keeps calling tools. Its notes are 'NOTES'."""
    for k, v in dict(API_RPM=0, MAX_STEPS=8, MAX_ROUNDS=3).items(): monkeypatch.setattr(bot, k, v)
    def h(n, body):
        if body["tool_choice"] == "none": return say("NOTES")
        return say("finished") if n >= end_at else call(("run_shell", {"command": f"echo {n}"}))
    seen = ai(monkeypatch, h)
    b = FakeBot(); u, c, _ = update(b, text="big job"); asyncio.run(bot.on_text(u, c))
    return [s[1] for s in seen], b


def test_step_limit_continues_by_itself(monkeypatch):
    seen, b = long_job(monkeypatch, end_at=14)
    assert "finished" in b.texts and not any("very long time" in t for t in b.texts)
    assert any("part 2" in t for t in b.texts + b.edits)
    after = seen[9]["messages"]                  # 8 steps, the notes, then the first request of part 2
    assert any(m["content"] == "big job" for m in after) and any("NOTES" in str(m["content"]) for m in after)
    open_calls = set()
    for m in after:                              # every tool result must follow its call
        open_calls |= {c["id"] for c in m.get("tool_calls") or []}
        assert m["role"] != "tool" or m["tool_call_id"] in open_calls
    assert after[-1]["content"].startswith("8")  # the latest result is still there


def test_very_long_job_ends_and_is_remembered(monkeypatch):
    seen, b = long_job(monkeypatch, end_at=999)
    assert len(seen) == 3 * 8 + 2 and any("very long time" in t for t in b.texts)
    h = bot.HISTORY[CHAT]
    assert h[0]["content"].startswith("big job") and "NOTES" in h[0]["content"]


def test_giving_up_is_said_honestly(monkeypatch):
    monkeypatch.setattr(bot, "exec_tool", lambda *a: "BUILD FAILED\nerror: bad"); monkeypatch.setattr(bot, "API_RPM", 0)
    seen = ai(monkeypatch, lambda n, b: call(("build_tweak", {"project": "P"})) if n == 1 else say("all done!"))
    b = FakeBot(); u, c, _ = update(b, text="go"); asyncio.run(bot.on_text(u, c))
    assert len(seen) == 5 and any("last build still fails" in t for t in b.texts)


def test_code_around_errors_is_shown():
    ws = bot.workspace(CHAT); bot.write_text(ws, "P/src/a.mm", "\n".join(f"line{i}" for i in range(1, 30)))
    for path in ("src/a.mm", "/home/runner/work/r/r/project/src/a.mm"):
        assert ">> 12: line12" in bot.error_places(f"{path}:12:3: error: x\n../../etc/passwd:1:1: error: y", ws / "P")


def fake_github(monkeypatch, log_text, deb, conclusion, private=True):
    asked = []
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("build.log", log_text)
        if deb: z.writestr("t.deb", b"DEB")
    def h(req):
        path = req.url.path.removeprefix("/repos/me/builds"); asked.append((req.method, path, req.content))
        if path == "": return httpx.Response(200, json={"private": private})
        if path.startswith("/git/"): return httpx.Response(201, json={"sha": "s" + path[-5:]})
        if path == "/actions/runs":
            done = sum(p == path for _, p, _ in asked) > 1
            return httpx.Response(200, json={"workflow_runs": [{"id": 1, "html_url": "u", "conclusion": conclusion,
                                                               "status": "completed" if done else "in_progress"}]})
        if path.endswith("/artifacts"): return httpx.Response(200, json={"artifacts": [{"id": 5}]})
        if path.endswith("/zip"): return httpx.Response(200, content=out.getvalue())
        return httpx.Response(404)
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **k: httpx.MockTransport(h))
    for k, v in dict(GITHUB_ON=True, GITHUB_TOKEN="gh-secret", GITHUB_REPO="me/builds", GITHUB_POLL=0).items():
        monkeypatch.setattr(bot, k, v)
    return asked


def test_github_build_errors_come_back_then_the_deb_is_sent(monkeypatch):
    ws, outbox = bot.workspace(CHAT), []
    asked = fake_github(monkeypatch, "Tweak.x:3:1: error: oops\n" + "noise\n" * 5000, False, "failure")
    r = bot.exec_tool("build_on_github", {"project": "P", "files": TWEAK}, ws, outbox)
    assert r.startswith("BUILD FAILED") and "error: oops" in r and len(r) < 10000 and not outbox and "gh-secret" not in r
    sent = zipfile.ZipFile(io.BytesIO(__import__("base64").b64decode(json.loads(asked[1][2])["content"])))
    assert set(sent.namelist()) == set(TWEAK) and asked[-1][0] == "DELETE"
    fake_github(monkeypatch, "done", True, "success")
    r = bot.exec_tool("build_on_github", {"project": "P"}, ws, outbox)
    assert r.startswith("BUILD OK") and outbox[0].read_bytes() == b"DEB"


def test_shell_compiles_are_sent_to_github(monkeypatch):
    ws = bot.workspace(CHAT); monkeypatch.setattr(bot, "GITHUB_ON", True)
    for c in ("make", "cd P && make package 2>&1 | tail", "cd P; FOO=1 make -j4", "cd P\ntimeout 200 make all"):
        assert "build_on_github" in bot.exec_tool("run_shell", {"command": c}, ws, []), c
    for c in ("echo make", "cat Makefile", "grep -n make f; true", "make --version", "echo 'please make it'"):
        assert "build_on_github" not in bot.exec_tool("run_shell", {"command": c}, ws, []), c


def test_github_never_uploads_to_a_public_repo(monkeypatch):
    asked = fake_github(monkeypatch, "", False, "failure", private=False)
    assert "public" in bot.exec_tool("build_on_github", {"project": "P", "files": TWEAK}, bot.workspace(CHAT), [])
    assert len(asked) == 1


@pytest.mark.skipif(not Path(bot.THEOS, "makefiles").is_dir(), reason="needs Theos")
@pytest.mark.parametrize("scheme", ["rootless", "rootful"])
def test_builds_a_real_tweak(scheme):
    ws, outbox = bot.workspace(CHAT), []
    seen = []
    class Spy(bot.Job):
        def __setattr__(self, k, v):
            if k == "pct" and v is not None: seen.append(v)
            super().__setattr__(k, v)
    bot.JOBS[str(CHAT)] = Spy()
    r = bot.exec_tool("build_tweak", {"project": "CITest", "files": TWEAK, "scheme": scheme}, ws, outbox)
    assert r.startswith("BUILD OK"), r
    assert seen == sorted(seen) and "\x1b" not in r
    bot.JOBS.clear()
    assert len(outbox) == 1 and outbox[0].stat().st_size > 500
    r = bot.exec_tool("build_tweak", {"project": "CITest", "files": {"Tweak.x": "%hook Broken\n- (void)a { oops }\n%end\n"}}, ws, outbox)
    assert r.startswith("BUILD FAILED") and "oops" in r and len(outbox) == 1
