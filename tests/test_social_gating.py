"""Standalone checks for context.check_gating (social mode / default-deny).

Run from the project root:  python3 -m tests.test_social_gating
Uses fake Discord objects; touches the real registry DB only for read-only
lookups (only_chat_channel / social focus), which return nothing for the fake
guild and channel names used here.
"""
import asyncio
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord

import config
from modules import state
from modules import context as C

BOT = NS(id=1, name="alcovebot", display_name="Alcove", bot=True)
ME = NS(id=2, name="alienChewingGum", display_name="Rob", bot=False)
FRIEND = NS(id=3, name="friend", display_name="Friend", bot=False)
OTHERBOT = NS(id=4, name="otherbot", display_name="OtherBot", bot=True)
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


_MSG_IDS = iter(range(1000, 10**9))


def msg(author, content="hello", *, mentions=(), ref=None, minutes_ago=0, mtype=discord.MessageType.default,
        history=(), guild=True, role_mentions=(), mention_everyone=False, webhook_id=None):
    class Chan:
        def history(self, limit, before):
            async def gen():
                for h in history:
                    yield h
            return gen()

        async def fetch_message(self, _id):
            return ref
    m = NS(id=next(_MSG_IDS), author=author, content=content, mentions=list(mentions), role_mentions=list(role_mentions),
           mention_everyone=mention_everyone, webhook_id=webhook_id, type=mtype,
           guild=NS(name="g") if guild else None, channel=Chan(),
           created_at=NOW - timedelta(minutes=minutes_ago), reference=None, attachments=[], embeds=[])
    if ref is not None:
        m.reference = NS(resolved=ref, message_id=99)
    return m


def past(author, minutes_ago, mtype=discord.MessageType.default):
    return NS(author=author, created_at=NOW - timedelta(minutes=minutes_ago), type=mtype)


def ctx(social, auto=False):
    return NS(channel_name="g:::chan", guild_name="g", social_mode=social, auto_mode=auto)


CLIENT = NS(user=BOT)
results = []


def check(name, got, want):
    ok = got == want
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  got={got} want={want}"))


async def gate(m, social, auth="alienChewingGum", quiet=30, interject=False, auto=False):
    return await C.check_gating(m, ctx(social, auto), CLIENT, auth, interjected_replies=interject,
                                interjected_replies_odds=10, auto_reply_quiet_minutes=quiet)


async def main():
    state._bot_cooldown_by_channel.clear()
    state._bot_to_bot_counter_by_channel.clear()

    # --- default-deny (non-social channels) ---
    g = await gate(msg(ME), False); check("auth set, non-social: authorized replies", g.allowed, True)
    g = await gate(msg(FRIEND), False); check("auth set, non-social: other human ignored", (g.allowed, g.save_context), (False, False))
    g = await gate(msg(OTHERBOT), False); check("auth set, non-social: other bot ignored", g.allowed, False)
    g = await gate(msg(FRIEND, "!amIAuthorized"), False); check("auth set: !amIAuthorized open", g.allowed, True)
    g = await gate(msg(FRIEND), False, auth=""); check("auth blank, non-social: everyone replies", g.allowed, True)
    g = await gate(msg(OTHERBOT), False, auth=""); check("auth blank, non-social: bots reply (as today)", g.allowed, True)
    g = await gate(msg(FRIEND, "!help"), False, auth=""); check("auth blank: commands open", g.allowed, True)

    # --- social mode: auto-reply ---
    g = await gate(msg(FRIEND), True); check("social: lone counterpart, empty history -> auto", (g.allowed, g.auto_reply, g.addressed_to_bot), (True, True, True))
    g = await gate(msg(FRIEND, history=[past(FRIEND, 2), past(BOT, 1)]), True); check("social: only sender+bot in window -> auto", g.auto_reply, True)
    g = await gate(msg(FRIEND, history=[past(OTHERBOT, 10)]), True); check("social: bot posted 10m ago -> no auto", (g.allowed, g.save_context), (False, True))
    g = await gate(msg(FRIEND, history=[past(ME, 20)]), True); check("social: other human 20m ago -> no auto", g.allowed, False)
    g = await gate(msg(FRIEND, history=[past(OTHERBOT, 40)]), True); check("social: third party 40m ago -> auto", g.auto_reply, True)
    g = await gate(msg(FRIEND, history=[past(ME, 5, discord.MessageType.new_member)]), True); check("social: system join msg ignored", g.auto_reply, True)
    g = await gate(msg(FRIEND, mentions=[ME]), True); check("social: mentions someone else -> no auto", g.allowed, False)
    g = await gate(msg(FRIEND, mention_everyone=True), True); check("social: @everyone -> no auto", g.allowed, False)
    g = await gate(msg(FRIEND, ref=NS(author=ME, id=5)), True); check("social: reply to someone else -> no auto", g.allowed, False)
    g = await gate(msg(FRIEND, ref=NS(author=FRIEND, id=5)), True); check("social: reply to own msg -> auto", g.auto_reply, True)
    g = await gate(msg(FRIEND, ref=NS(id=5)), True); check("social: reply to deleted msg -> no crash, no auto", (g.allowed, g.auto_reply), (False, False))
    g = await gate(msg(OTHERBOT), True); check("social: bot sender -> no auto", (g.allowed, g.auto_reply), (False, False))
    g = await gate(msg(FRIEND, webhook_id=77), True); check("social: webhook sender -> no auto", g.auto_reply, False)
    g = await gate(msg(FRIEND, mentions=[BOT]), True); check("social: mention of bot -> normal path", (g.allowed, g.auto_reply, g.addressed_to_bot), (True, False, True))
    g = await gate(msg(FRIEND, ref=NS(author=BOT, id=5)), True); check("social: reply to bot -> normal path", (g.allowed, g.auto_reply, g.addressed_to_bot), (True, False, True))
    g = await gate(msg(FRIEND), True, quiet=None); check("social: auto-reply disabled -> dropped", g.allowed, False)
    g = await gate(msg(FRIEND, "!help"), True); check("social: non-auth command denied", g.allowed, False)
    _orig_randint = C.random.randint
    C.random.randint = lambda a, b: round(b / 2)  # force the interjection roll to hit
    g = await gate(msg(FRIEND, history=[past(OTHERBOT, 10)]), True, interject=True)
    C.random.randint = _orig_randint
    check("social: interjection marks interjected", (g.allowed, g.interjected, g.addressed_to_bot), (True, True, False))
    g = await gate(msg(FRIEND, guild=False), True); check("social DM: lone counterpart", g.auto_reply, True)

    # --- social-mode focus: other channels in the guild are silenced AND not saved ---
    _orig_focus = C.get_social_mode_focus
    C.get_social_mode_focus = lambda guild: "g:::elsewhere"
    g = await gate(msg(ME, mentions=[BOT]), False); check("focus elsewhere: authorized user not answered or saved", (g.allowed, g.save_context), (False, False))
    g = await gate(msg(FRIEND), False, auth=""); check("focus elsewhere: other human not answered or saved", (g.allowed, g.save_context), (False, False))
    g = await gate(msg(OTHERBOT, mentions=[BOT]), True); check("focus elsewhere: bot not answered or saved", (g.allowed, g.save_context), (False, False))
    g = await gate(msg(ME, "!socialmode"), False); check("focus elsewhere: !socialmode still reaches the handler", g.allowed, True)
    g = await gate(msg(ME, "!nosocialmode"), False); check("focus elsewhere: !nosocialmode still reaches the handler", g.allowed, True)
    C.get_social_mode_focus = lambda guild: "g:::chan"
    g = await gate(msg(FRIEND, mentions=[BOT]), True); check("focus here: mention answered", g.allowed, True)
    g = await gate(msg(FRIEND, history=[past(OTHERBOT, 10)]), True); check("focus here: unaddressed message still saved as context", (g.allowed, g.save_context), (False, True))
    C.get_social_mode_focus = lambda guild: None
    g = await gate(msg(ME), False); check("no focus: normal channel unchanged", g.allowed, True)
    C.get_social_mode_focus = _orig_focus

    # --- bot-to-bot reset + cooldown scoping ---
    state._bot_to_bot_counter_by_channel["g:::chan"] = 5
    await gate(msg(FRIEND, history=[past(OTHERBOT, 1)]), True)
    check("unaddressed human msg resets bot-to-bot counter", state._bot_to_bot_counter_by_channel["g:::chan"], 0)
    state._bot_to_bot_counter_by_channel["g:::chan"] = 5
    g = await gate(msg(OTHERBOT, mentions=[BOT]), True); check("bot msg dropped at chain cap", (g.allowed, g.save_context), (False, True))
    state._bot_to_bot_counter_by_channel["g:::chan"] = 0
    state._bot_cooldown_by_channel["g:::chan"] = 50
    g = await gate(msg(ME, mentions=[BOT]), True); check("cooldown does not block humans", g.allowed, True)
    g = await gate(msg(ME, "!nosocialmode"), True); check("cooldown does not block commands", g.allowed, True)
    g = await gate(msg(OTHERBOT, mentions=[BOT]), True); check("cooldown blocks bots", g.allowed, False)

    # --- multi-part (chunked) bot messages ---
    G_OK = NS(allowed=True, save_context=False)
    G_CTX = NS(allowed=False, save_context=True)
    G_NO = NS(allowed=False, save_context=False)
    CH = "g:::chunks"

    def part(author, mid, sec, length):
        m = msg(author, "x" * length)
        m.id = mid
        m.created_at = NOW + timedelta(seconds=sec)
        return m

    def reset():
        state._last_bot_msg_by_channel.clear()
        state._continuations_by_root.clear()

    reset()
    p1, p2, p3 = part(OTHERBOT, 101, 0, 1900), part(OTHERBOT, 102, 0.4, 1900), part(OTHERBOT, 103, 0.8, 1900)
    check("chunks: part 1 is an ordinary message", C.track_bot_message(p1, CH, G_OK), None)
    check("chunks: part 2 absorbed into answered root", C.track_bot_message(p2, CH, G_OK), "absorbed")
    check("chunks: part 3 absorbed (chain keeps root)", C.track_bot_message(p3, CH, G_OK), "absorbed")
    state.CONTINUATION_SETTLE_SECONDS, _old = 0.05, state.CONTINUATION_SETTLE_SECONDS
    parts = await C.collect_continuations(101)
    state.CONTINUATION_SETTLE_SECONDS = _old
    check("chunks: root drains parts in order", [x.id for x in parts], [102, 103])
    check("chunks: queue removed after drain", 101 in state._continuations_by_root, False)
    late = part(OTHERBOT, 104, 1.0, 300)
    check("chunks: straggler after drain -> context", C.track_bot_message(late, CH, G_OK), "context")

    reset()
    p1, p2 = part(OTHERBOT, 201, 0, 1900), part(OTHERBOT, 202, 0.4, 500)
    check("chunks: unanswered root: part 1 ordinary", C.track_bot_message(p1, CH, G_CTX), None)
    check("chunks: unanswered root: part 2 -> context", C.track_bot_message(p2, CH, G_OK), "context")

    reset()
    s1, s2 = part(OTHERBOT, 301, 0, 400), part(OTHERBOT, 302, 0.4, 400)
    C.track_bot_message(s1, CH, G_OK)
    check("chunks: short previous message is not a split", C.track_bot_message(s2, CH, G_OK), None)

    reset()
    q1, q2 = part(OTHERBOT, 401, 0, 1900), part(OTHERBOT, 402, 20, 300)
    C.track_bot_message(q1, CH, G_OK)
    check("chunks: slow second message (20s) is separate", C.track_bot_message(q2, CH, G_OK), None)

    reset()
    r1, r2 = part(OTHERBOT, 501, 0, 1900), part(NS(id=9, name="b2", display_name="B2", bot=True), 502, 0.4, 300)
    C.track_bot_message(r1, CH, G_OK)
    check("chunks: different bot is not a continuation", C.track_bot_message(r2, CH, G_OK), None)

    reset()
    t1, t2 = part(OTHERBOT, 601, 0, 1900), part(OTHERBOT, 602, 0.4, 300)
    C.track_bot_message(t1, CH, G_OK)
    C.forget_bot_message_if_other_author(CH, FRIEND.id)
    check("chunks: someone else speaking breaks the chain", C.track_bot_message(t2, CH, G_OK), None)

    reset()
    u1, u2 = part(OTHERBOT, 701, 0, 1900), part(OTHERBOT, 702, 0.4, 300)
    C.track_bot_message(u1, CH, G_OK)
    check("chunks: ungated part (no save) is not tracked", C.track_bot_message(u2, CH, G_NO), None)

    reset()
    v1, v2 = part(OTHERBOT, 801, 0, 1900), part(OTHERBOT, 802, 0.4, 300)
    C.track_bot_message(v1, CH, G_OK)
    state.CONTINUATION_SETTLE_SECONDS = 0.3
    async def _late_part():
        await asyncio.sleep(0.15)
        C.track_bot_message(v2, CH, G_OK)
    _t = asyncio.create_task(_late_part())
    got = await C.collect_continuations(801)
    await _t
    state.CONTINUATION_SETTLE_SECONDS = _old
    check("chunks: settle waits for a part that is still landing", [x.id for x in got], [802])
    reset()

    # --- reply reference threading (!reply / social replies) ---
    from modules.utils import ReplyRef, reply_kwargs, safe_send_chunked
    from modules.directives import process_response

    class FakeChan:
        def __init__(self, fail_with_reference=False):
            self.sent, self.fail = [], fail_with_reference
        async def send(self, content=None, **kw):
            if self.fail and kw.get("reference") is not None:
                raise discord.HTTPException(NS(status=400, reason="Bad Request"), "Unknown message")
            self.sent.append((content, kw.get("reference")))

    TARGET = NS(id=555)
    rr = ReplyRef(TARGET)
    check("ReplyRef: first take gives the reference", reply_kwargs(rr), {"reference": TARGET})
    check("ReplyRef: second take is empty", reply_kwargs(rr), {})
    check("ReplyRef: None is safe", reply_kwargs(None), {})

    ch = FakeChan(); rr = ReplyRef(TARGET)
    await safe_send_chunked(ch, "x" * 2500, **reply_kwargs(rr))
    check("chunked send: only the first chunk is a reply", [r for _, r in ch.sent], [TARGET, None])

    ch = FakeChan(); rr = ReplyRef(TARGET)
    reacted = []
    async def add_reaction(e): reacted.append(e)
    um = NS(add_reaction=add_reaction)
    display, *_ = await process_response("Hello there <react>👍</react> and more", ch, user_message=um, reply_ref=rr)
    check("directive reply: text before a directive is the reply; later text is plain", ch.sent, [("Hello there", TARGET), ("and more", None)])
    check("directive reply: reference consumed, caller's final send is plain", reply_kwargs(rr), {})
    check("directive reply: nothing left for the caller to send", display.strip(), "")

    ch = FakeChan(fail_with_reference=True)
    await safe_send_chunked(ch, "still delivered", reference=TARGET)
    check("deleted reply target: text still delivered without reference", ch.sent, [("still delivered", None)])

    # --- bot-to-bot delay schedule and chain counter ---
    import time as _time
    random.seed(7)
    for n, lo, hi in [(0, 15, 30), (1, 30, 60), (2, 45, 90), (3, 60, 120), (4, 75, 150)]:
        ds = [state.bot_reply_delay(n) for _ in range(300)]
        check(f"delay exchange #{n + 1} within {lo}-{hi}s", lo <= min(ds) and max(ds) <= hi, True)
    check("delay grows with the chain", sum(state.bot_reply_delay(4) for _ in range(200)) > sum(state.bot_reply_delay(1) for _ in range(200)), True)
    check("delay capped as a backstop", state.bot_reply_delay(100), state.BOT_REPLY_DELAY_CAP)

    state.bot_chain_reset("c1")
    for _ in range(3):
        state.bot_chain_bump("c1")
    check("chain count builds with each reply", state.bot_chain_count("c1"), 3)
    state._bot_to_bot_last_ts_by_channel["c1"] = _time.time() - 60
    check("chain does NOT decay after a minute", state.bot_chain_count("c1"), 3)
    state._bot_to_bot_last_ts_by_channel["c1"] = _time.time() - state.BOT_CHAIN_IDLE_RESET_SECONDS - 1
    check("chain resets after the idle period", state.bot_chain_count("c1"), 0)
    state.bot_chain_bump("c1"); state.bot_chain_reset("c1")
    check("chain reset clears the count", state.bot_chain_count("c1"), 0)

    # chain cap + human reset apply in non-social channels too
    state.bot_chain_reset("g:::chan")
    for _ in range(state.BOT_TO_BOT_MAX_EXCHANGES):
        state.bot_chain_bump("g:::chan")
    g = await gate(msg(OTHERBOT), False, auth=""); check("non-social: bot chain cap enforced", (g.allowed, g.save_context), (False, True))
    g = await gate(msg(FRIEND), False, auth=""); check("non-social: human still answered at the cap", g.allowed, True)
    check("non-social: human message reset the chain", state.bot_chain_count("g:::chan"), 0)

    # --- typing ---
    state._active_typers.clear(); state._bot_typer_ids.clear()
    now = _time.time()
    check("typing: nobody typing", state._is_other_typing(10, now), False)
    state._active_typers[10] = {FRIEND.id: now}
    check("typing: human typing detected", state._is_other_typing(10, now), True)
    state._active_typers[10] = {OTHERBOT.id: now}; state._bot_typer_ids.add(OTHERBOT.id)
    check("typing: bot typing now counts", state._is_other_typing(10, now), True)
    state._active_typers[10] = {FRIEND.id: now - 30}
    check("typing: stale typing ignored", state._is_other_typing(10, now), False)

    # streak start + bots yielding only to bots that started typing first
    state._active_typers.clear(); state._bot_typer_ids.clear(); state._typing_streak_start.clear()
    state.note_typing(10, OTHERBOT.id, now - 6, True)
    state.note_typing(10, OTHERBOT.id, now - 1, True)
    check("typing: streak start kept while typing continues", state._typing_streak_start[10][OTHERBOT.id], now - 6)
    check("typing: other bot began BEFORE us -> we wait", state._is_other_typing(10, now, yield_before=now - 3), True)
    check("typing: other bot began AFTER us -> we do not wait", state._is_other_typing(10, now, yield_before=now - 8), False)
    check("typing: no own indicator yet -> wait for any bot", state._is_other_typing(10, now, yield_before=None), True)
    state.note_typing(10, FRIEND.id, now, False)
    check("typing: a human is always waited for, even if they began after us", state._is_other_typing(10, now, yield_before=now - 8), True)
    state.clear_typing(10, FRIEND.id); state.clear_typing(10, OTHERBOT.id)
    check("typing: posting a message clears the typer", state._is_other_typing(10, now), False)
    state.note_typing(10, OTHERBOT.id, now - 30, True)
    state.note_typing(10, OTHERBOT.id, now, True)
    check("typing: a new streak restarts the start time", state._typing_streak_start[10][OTHERBOT.id], now)
    state._active_typers.clear(); state._bot_typer_ids.clear(); state._typing_streak_start.clear()

    saved = (state.SOCIAL_TYPING_POLL_SECONDS, state.SOCIAL_TYPING_MAX_WAIT_SECONDS)
    state.SOCIAL_TYPING_POLL_SECONDS, state.SOCIAL_TYPING_MAX_WAIT_SECONDS = 0.05, 0.6
    state._active_typers.clear()
    t0 = _time.monotonic()
    check("typing wait: returns at once when nobody types", await C.wait_for_others_to_stop_typing(10, "c"), True)
    check("typing wait: no pointless delay", _time.monotonic() - t0 < 0.05, True)

    async def typer(stop_after):
        end = _time.time() + stop_after
        while _time.time() < end:
            state._active_typers[10] = {FRIEND.id: _time.time()}
            await asyncio.sleep(0.02)
        state._active_typers.pop(10, None)  # they sent their message (on_message pops the typer)
    task = asyncio.create_task(typer(0.25))
    await asyncio.sleep(0.03)
    t0 = _time.monotonic()
    ok = await C.wait_for_others_to_stop_typing(10, "c")
    state._active_typers.clear()
    await task
    check("typing wait: waits for typing to stop, then proceeds", ok, True)

    async def forever():
        end = _time.time() + 1.0
        while _time.time() < end:
            state._active_typers[10] = {FRIEND.id: _time.time()}
            await asyncio.sleep(0.02)
    task = asyncio.create_task(forever())
    await asyncio.sleep(0.03)
    check("typing wait: times out if typing never stops", await C.wait_for_others_to_stop_typing(10, "c"), False)
    await task
    state._active_typers.clear()
    state.SOCIAL_TYPING_POLL_SECONDS, state.SOCIAL_TYPING_MAX_WAIT_SECONDS = saved

    # --- social-mode bot odds: interjection 1-in-2, decreasing reply chance ---
    random.seed(11)
    N = 3000
    state._bot_cooldown_by_channel.clear(); state.bot_chain_reset("g:::chan")
    check("odds table: 100/50/25/12.5/6.25%, then 0", [state.bot_reply_chance(i) for i in range(6)], [1.0, 0.5, 0.25, 0.125, 0.0625, 0.0])
    check("bot interjection constant is internal (not in config)", (state.BOT_INTERJECT_ODDS, hasattr(config, "BOT_INTERJECT_ODDS")), (2, False))

    async def rate(make_msg, social, n=N, **kw):
        hits = 0
        for _ in range(n):
            state._bot_cooldown_by_channel.clear()
            g = await gate(make_msg(), social, **kw)
            hits += 1 if g.allowed else 0
        return hits / n

    third = [past(FRIEND, 5)]
    r = await rate(lambda: msg(OTHERBOT, history=third), True, interject=True)
    check("social: unaddressed bot interjects ~1 in 2", 0.45 < r < 0.55, True)
    r = await rate(lambda: msg(OTHERBOT, mentions=[FRIEND], history=third), True, interject=True)
    check("social: bot addressing someone else is NOT halved (~1 in 2)", 0.45 < r < 0.55, True)
    r = await rate(lambda: msg(FRIEND, history=[past(OTHERBOT, 5)]), True, interject=True)
    check("social: human interjection odds unchanged (~1 in 10 in this harness)", 0.07 < r < 0.13, True)

    for count, want in enumerate([1.0, 0.5, 0.25, 0.125, 0.0625]):
        state.bot_chain_reset("g:::chan")
        for _ in range(count):
            state.bot_chain_bump("g:::chan")
        r = await rate(lambda: msg(OTHERBOT, mentions=[BOT]), True)
        check(f"social: mentioned by bot at exchange #{count + 1} replies ~{want:.4g}", abs(r - want) < 0.03, True)

    state.bot_chain_reset("g:::chan")
    for _ in range(2):
        state.bot_chain_bump("g:::chan")
    r = await rate(lambda: msg(OTHERBOT, history=third), True, interject=True)
    check("social: interjection and chain odds multiply (~1/2 * 1/4)", abs(r - 0.125) < 0.03, True)

    state.bot_chain_reset("g:::chan")
    for _ in range(3):
        state.bot_chain_bump("g:::chan")
    state._bot_cooldown_by_channel.clear()
    random.seed(3)
    skipped = None
    for _ in range(200):
        g = await gate(msg(OTHERBOT, mentions=[BOT]), True)
        if not g.allowed:
            skipped = g; break
    check("social: skipped bot message is saved as context", (skipped.allowed, skipped.save_context), (False, True))
    check("social: a skipped roll does not advance the chain", state.bot_chain_count("g:::chan"), 3)
    g = await gate(msg(FRIEND, mentions=[BOT]), True)
    check("social: human mention is never rolled and resets the chain", (g.allowed, state.bot_chain_count("g:::chan")), (True, 0))
    state.bot_chain_reset("g:::chan")
    for _ in range(4):
        state.bot_chain_bump("g:::chan")
    r = await rate(lambda: msg(OTHERBOT, "!help", mentions=[BOT]), True)
    check("social: bot commands are not rolled", r in (0.0, 1.0), True)

    state.bot_chain_reset("g:::chan")
    for _ in range(4):
        state.bot_chain_bump("g:::chan")
    r = await rate(lambda: msg(OTHERBOT, mentions=[BOT]), False, auth="")
    check("non-social: no decreasing odds (bot always passes below the cap)", r, 1.0)
    r = await rate(lambda: msg(OTHERBOT, history=third), False, auth="", interject=True)
    check("non-social: bot message interjection path unaffected by bot odds", r, 1.0)
    state.bot_chain_reset("g:::chan")

    # --- unseen-message query + pre-send check in run_llm_loop ---
    import sqlite3
    from modules.database import save_message, get_recent_messages, get_max_message_id
    from modules import llm_loop as LL
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, channel TEXT NOT NULL, role TEXT NOT NULL, name TEXT, content TEXT NOT NULL)")
    a = save_message(db, "ch", "user", "old", "A")
    trig = save_message(db, "ch", "user", "trigger", "B")
    n1 = save_message(db, "ch", "user", "late one", "C")
    save_message(db, "other", "user", "elsewhere", "D")
    check("max id is per channel", get_max_message_id(db, "ch"), n1)
    check("unseen rows: after the trigger, excluding it", [m["content"].split("\n")[-1] for m in get_recent_messages(db, "ch", after_id=trig, exclude_ids=(trig,))], ["C: late one"])
    check("unseen rows: media path excludes its own late-saved trigger", [m["content"].split("\n")[-1] for m in get_recent_messages(db, "ch", after_id=a, exclude_ids=(trig,))], ["C: late one"])
    check("unseen rows: none when nothing new", get_recent_messages(db, "ch", after_id=n1), [])

    gen_calls = []
    async def fake_ai(msgs, **kw):
        gen_calls.append(len(msgs))
        return "a reply", ""
    LL.get_ai_response = fake_ai
    lctx = NS(current_voice_model="v", current_text_model="t", current_voice_text_provider_lock=None,
              current_text_provider_lock=None, current_reasoning_effort="off", current_temperature=1,
              current_top_k=None, channel_name="g:::chan", debug_enabled=False)
    full = [{"role": "user", "content": "hi"}]

    calls = []
    async def drop(can_regen):
        calls.append(can_regen); return ("drop", "someone was still typing", None)
    r = await LL.run_llm_loop(list(full), lctx, NS(channel=None), False, {}, {}, None, presend_check=drop)
    check("presend drop: nothing sent, reason reported", (r.dropped_reason, r.display_text, r.pending_saves, calls, len(gen_calls)), ("someone was still typing", "", [], [True], 1))

    gen_calls.clear(); calls.clear()
    note = {"role": "user", "content": "new messages"}
    async def regen_then_drop(can_regen):
        calls.append(can_regen)
        return ("regen", "", note) if can_regen else ("drop", "still busy", None)
    msgs = list(full)
    r = await LL.run_llm_loop(msgs, lctx, NS(channel=None), False, {}, {}, None, presend_check=regen_then_drop)
    check("presend regen: model called twice with the new messages appended", (gen_calls, msgs[-1]), ([1, 2], note))
    check("presend regen: re-check cannot regen again", calls, [True, False])

    # --- our own typing indicator is paused while we hold ---
    from modules.utils import PausableTyping
    class FakeTyping:
        def __init__(self, log): self.log = log
        async def __aenter__(self): self.log.append("on")
        async def __aexit__(self, *a): self.log.append("off")
    class TChan:
        def __init__(self): self.log = []
        def typing(self): return FakeTyping(self.log)

    tc = TChan()
    pt = PausableTyping(tc)
    async with pt:
        check("own typing: on while composing", (tc.log, pt.started_at is not None), (["on"], True))
    check("own typing: off on exit", tc.log, ["on", "off"])

    tc = TChan(); pt = PausableTyping(tc)
    try:
        async with pt:
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    check("own typing: exceptions propagate and the indicator is stopped", tc.log, ["on", "off"])

    saved = (state.SOCIAL_TYPING_POLL_SECONDS, state.SOCIAL_TYPING_MAX_WAIT_SECONDS)
    state.SOCIAL_TYPING_POLL_SECONDS, state.SOCIAL_TYPING_MAX_WAIT_SECONDS = 0.05, 0.6
    state._active_typers.clear(); state._bot_typer_ids.clear(); state._typing_streak_start.clear()
    tc = TChan(); pt = PausableTyping(tc)
    async with pt:
        ok = await C.wait_for_others_to_stop_typing(10, "c", typing_ctl=pt)
        check("own typing: nobody typing -> indicator untouched", (ok, tc.log), (True, ["on"]))

        async def friend_types(stop_after):
            end = _time.time() + stop_after
            while _time.time() < end:
                state.note_typing(10, FRIEND.id, _time.time(), False)
                await asyncio.sleep(0.02)
            state.clear_typing(10, FRIEND.id)
        task = asyncio.create_task(friend_types(0.25))
        await asyncio.sleep(0.03)
        ok = await C.wait_for_others_to_stop_typing(10, "c", typing_ctl=pt)
        await task
        check("own typing: paused while a human types, back on after", (ok, tc.log), (True, ["on", "off", "on"]))
        check("own typing: start time refreshed on resume", pt.started_at is not None, True)

        async def forever():
            end = _time.time() + 1.0
            while _time.time() < end:
                state.note_typing(10, FRIEND.id, _time.time(), False)
                await asyncio.sleep(0.02)
        tc.log.clear()
        task = asyncio.create_task(forever())
        await asyncio.sleep(0.03)
        ok = await C.wait_for_others_to_stop_typing(10, "c", typing_ctl=pt)
        await task
        check("own typing: back on even when the wait times out", (ok, tc.log), (False, ["off", "on"]))
    check("own typing: stopped at the end", tc.log[-1], "off")
    state._active_typers.clear(); state._bot_typer_ids.clear(); state._typing_streak_start.clear()
    state.SOCIAL_TYPING_POLL_SECONDS, state.SOCIAL_TYPING_MAX_WAIT_SECONDS = saved

    # --- auto-mode delay caps the bot-to-bot delay ---
    C.get_auto_mode_delay = lambda ch: 40
    random.seed(5)
    ws = [C.bot_reply_wait(ctx(True, auto=True), 4) for _ in range(500)]
    check("auto delay:40 caps the late-exchange wait at 35-45s (normally 75-150s)", max(ws) <= 45, True)
    ws = [C.bot_reply_wait(ctx(True, auto=True), 0) for _ in range(500)]
    check("auto mode: an early exchange keeps its own shorter wait (never above 30s)", max(ws) <= 30, True)
    ws = [C.bot_reply_wait(ctx(True, auto=False), 4) for _ in range(500)]
    check("auto off: the normal backoff is untouched (75-150s)", 75 <= min(ws) and max(ws) <= 150, True)
    C.get_auto_mode_delay = lambda ch: None
    ws = [C.bot_reply_wait(ctx(True, auto=True), 4) for _ in range(500)]
    check("auto mode default delay caps the wait at 65s", max(ws) <= 65, True)

    # --- !autoMode / !stop ---
    from modules import idle as IDLE
    from modules import commands as CMD
    state._bot_cooldown_by_channel.clear(); state.bot_chain_reset("g:::chan")
    state._auto_pending.clear(); state._auto_forced.clear(); state._auto_suspended.clear()
    random.seed(21)

    async def arate(make_msg, n=2000, **kw):
        hits = 0; marked = 0
        for _ in range(n):
            state._bot_cooldown_by_channel.clear()
            g = await gate(make_msg(), True, auto=True, **kw)
            hits += g.allowed; marked += (g.allowed and g.interjected)
        return hits / n, marked

    r, marked = await arate(lambda: msg(OTHERBOT, history=[past(FRIEND, 5)]))
    check("auto: unaddressed bot message answered ~50%, marked as an optional opening", (0.45 < r < 0.55, marked > 0), (True, True))
    r, _ = await arate(lambda: msg(OTHERBOT, mentions=[BOT]))
    check("auto: mentioned by a bot is a flat ~50% (not 100% at exchange 1)", 0.45 < r < 0.55, True)
    for _ in range(state.BOT_TO_BOT_MAX_EXCHANGES + 3):
        state.bot_chain_bump("g:::chan")
    r, _ = await arate(lambda: msg(OTHERBOT, mentions=[BOT]))
    check("auto: no exchange cap and no decreasing odds (still ~50% after 8 exchanges)", 0.45 < r < 0.55, True)
    g = await gate(msg(OTHERBOT, mentions=[BOT]), True, auto=False)
    check("auto off: the same chain IS capped", (g.allowed, g.save_context), (False, True))
    state.bot_chain_reset("g:::chan")

    m_forced = msg(OTHERBOT, history=[past(FRIEND, 5)])
    state._auto_forced.add(m_forced.id)
    g = await gate(m_forced, True, auto=True)
    check("auto re-roll: a won roll is not rolled again", (g.allowed, g.interjected), (True, True))
    state._auto_forced.clear()
    g = await gate(msg(FRIEND, mentions=[BOT]), True, auto=True)
    check("auto: humans unaffected", g.allowed, True)

    # !stop suspension
    state._auto_suspended.add("g:::chan")
    g = await gate(msg(OTHERBOT, mentions=[BOT]), True, auto=True)
    check("stopped: bot message kept as context, not answered", (g.allowed, g.save_context), (False, True))
    g = await gate(msg(ME, "!help"), True)
    check("stopped: a command does not lift it", "g:::chan" in state._auto_suspended, True)
    g = await gate(msg(FRIEND, "hi there"), True)
    check("stopped (auth set): another human does not lift it", "g:::chan" in state._auto_suspended, True)
    g = await gate(msg(ME, "hi there"), True)
    check("stopped: the authorized user's next prompt lifts it", "g:::chan" in state._auto_suspended, False)
    state._auto_suspended.add("g:::chan")
    g = await gate(msg(FRIEND, "hi there"), True, auth="")
    check("stopped (auth blank): any human lifts it", "g:::chan" in state._auto_suspended, False)

    # arming + re-roll delay
    C.get_auto_mode_delay = lambda ch: None
    ds = [C.auto_reroll_delay("c") for _ in range(500)]
    check("re-roll delay default is 55-65s", 55 <= min(ds) and max(ds) <= 65, True)
    C.get_auto_mode_delay = lambda ch: 40
    ds = [C.auto_reroll_delay("c") for _ in range(500)]
    check("re-roll delay n=40 is 35-45s", 35 <= min(ds) and max(ds) <= 45, True)
    C.get_auto_mode_delay = lambda ch: 3
    ds = [C.auto_reroll_delay("c") for _ in range(500)]
    check("re-roll delay is floored at 5s", 5 <= min(ds) and max(ds) <= 8, True)
    C.get_auto_mode_delay = lambda ch: None

    state._auto_pending.clear()
    C.arm_auto_reroll(ctx(True, auto=False), msg(OTHERBOT)); check("arm: not in auto mode -> nothing", state._auto_pending, {})
    C.arm_auto_reroll(ctx(True, auto=True), msg(FRIEND)); check("arm: a human message is scheduled too", "g:::chan" in state._auto_pending, True); state._auto_pending.clear()
    state._auto_suspended.add("g:::chan")
    C.arm_auto_reroll(ctx(True, auto=True), msg(OTHERBOT)); check("arm: stopped -> nothing", state._auto_pending, {})
    state._auto_suspended.clear()
    bm = msg(OTHERBOT)
    C.arm_auto_reroll(ctx(True, auto=True), bm)
    check("arm: bot message in auto mode is scheduled", (state._auto_pending["g:::chan"]["message"] is bm, state._auto_pending["g:::chan"]["next_at"] > _time.time() + 20), (True, True))

    # tick task
    dispatched = []
    async def fake_dispatch(m):
        dispatched.append((m.id, m.id in state._auto_forced))
    state.auto_dispatch = fake_dispatch
    IDLE.is_social_mode = lambda ch: True
    IDLE.is_auto_mode = lambda ch: True
    chan = NS(id=77)
    def pending_msg(author=OTHERBOT, content="hi"): return NS(id=next(_MSG_IDS), channel=chan, author=author, content=content)
    async def run_tick(win=True, typing=False):
        IDLE.random.random = (lambda: 0.0) if win else (lambda: 0.99)
        state._active_typers.clear()
        if typing:
            state.note_typing(77, FRIEND.id, _time.time(), False)
        await IDLE.auto_mode_tick_task.coro()
        await asyncio.gather(*list(IDLE._auto_dispatch_tasks))
    _orig_random = IDLE.random.random

    def speak(m, from_me=False):
        state._last_message_by_channel_id[77] = (m.id, m.author.id, from_me)
        state._last_message_obj_by_channel_id[77] = m

    pm = pending_msg()
    speak(pm)
    state._auto_pending["g:::chan"] = {"message": pm, "next_at": _time.time() + 100}
    await run_tick(); check("tick: not due yet -> nothing", dispatched, [])
    state._auto_pending["g:::chan"]["next_at"] = _time.time() - 1
    await run_tick(win=False)
    check("tick: lost roll -> rescheduled 55-65s out, not dispatched", (dispatched, 50 < state._auto_pending["g:::chan"]["next_at"] - _time.time() < 66), ([], True))
    state._auto_pending["g:::chan"]["next_at"] = _time.time() - 1
    await run_tick(typing=True)
    check("tick: won roll but someone typing -> try again later", (dispatched, "g:::chan" in state._auto_pending), ([], True))
    state.ON_MESSAGE_IN_FLIGHT.add("g:::chan")
    state._auto_pending["g:::chan"]["next_at"] = _time.time() - 1
    await run_tick()
    check("tick: a message is being handled -> wait, keep the re-roll", (dispatched, "g:::chan" in state._auto_pending), ([], True))
    state.ON_MESSAGE_IN_FLIGHT.discard("g:::chan")
    state._auto_pending["g:::chan"]["next_at"] = _time.time() - 1
    await run_tick()
    check("tick: won roll, nobody typing -> dispatched as a re-roll", (dispatched, "g:::chan" in state._auto_pending, state._auto_forced), ([(pm.id, True)], False, set()))

    # a split multi-part message: the re-roll was scheduled for part 1, parts 2 and 3 arrived after
    dispatched.clear()
    part1, part2, part3 = pending_msg(), pending_msg(), pending_msg()
    speak(part1)
    state._auto_pending["g:::chan"] = {"message": part1, "next_at": _time.time() - 1}
    speak(part2); speak(part3)
    await run_tick()
    check("split message: the re-roll answers the LATEST part instead of being cancelled", dispatched, [(part3.id, True)])

    # another bot posts in between: still a bot, so still re-rolled (for it)
    dispatched.clear()
    third = NS(id=next(_MSG_IDS), channel=chan, content="hi", author=NS(id=9, name="third", display_name="Third", bot=True))
    speak(pm); state._auto_pending["g:::chan"] = {"message": pm, "next_at": _time.time() - 1}
    speak(third)
    await run_tick()
    check("a third bot posting in between: re-roll targets it", dispatched, [(third.id, True)])

    # a human spoke last: re-rolled just the same
    dispatched.clear()
    hm = pending_msg(FRIEND, "anyone around?")
    speak(pm); state._auto_pending["g:::chan"] = {"message": pm, "next_at": _time.time() - 1}
    speak(hm)
    await run_tick()
    check("a human spoke last: the re-roll answers the human", dispatched, [(hm.id, True)])

    dispatched.clear()
    for label, last, suspended in [("I spoke last", pending_msg(ME), False),
                                   ("the last message is a command", pending_msg(FRIEND, "!help"), False),
                                   ("the last message is a mention-prefixed command", pending_msg(FRIEND, "<@1> !help"), False),
                                   ("!stop is in effect", pending_msg(), True)]:
        speak(last, from_me=(last.author is ME))
        state._auto_suspended.clear()
        if suspended: state._auto_suspended.add("g:::chan")
        state._auto_pending["g:::chan"] = {"message": pm, "next_at": _time.time() - 1}
        await run_tick()
        check(f"tick: cancelled when {label}", (dispatched, "g:::chan" in state._auto_pending), ([], False))

    # arming no longer needs a bot author
    # gate: a re-rolled human message gets through without the interjection roll
    random.seed(3)
    hits = 0
    for _ in range(200):
        mh = msg(FRIEND, "random chatter", history=[past(OTHERBOT, 5)])
        state._auto_forced.add(mh.id)
        g = await gate(mh, True, auto=True, interject=True)
        hits += (g.allowed and g.interjected)
    check("auto re-roll: a human message that won its roll is always answered, as an optional opening", hits, 200)
    state._auto_forced.clear()

    IDLE.random.random = _orig_random
    state._auto_suspended.clear(); state._auto_pending.clear(); state._active_typers.clear()

    # commands
    class CChan:
        def __init__(self, prev=None): self.sent = []; self.prev = prev
        async def send(self, text, **kw): self.sent.append(text)
        def history(self, limit, before):
            async def gen():
                if self.prev is not None:
                    yield self.prev
            return gen()
    store = {}
    CMD.is_social_mode = lambda ch: SOCIAL[0]
    CMD.set_auto_mode = lambda ch, delay=None: store.update(on=True, delay=delay)
    CMD.clear_auto_mode = lambda ch: store.update(on=False, delay=None)
    SOCIAL = [False]
    cctx = NS(channel_name="g:::chan", auto_mode=False, social_mode=True)
    def cmsg(ch): return NS(channel=ch, author=ME)
    for name, fn, text in [("!autoMode", CMD._cmd_automode, "!autoMode"), ("!reply", CMD._cmd_reply, "!reply"), ("!stop", CMD._cmd_stop, "!stop")]:
        ch = CChan(); await fn(cmsg(ch), text, cctx, CLIENT)
        check(f"{name} without !socialMode: told it requires it", ch.sent, ["*This feature requires `!socialMode` to be active.*"])
    check("nothing stored without social mode", (store, state._auto_suspended), ({}, set()))
    SOCIAL[0] = True
    ch = CChan(); await CMD._cmd_automode(cmsg(ch), "!autoMode", cctx, CLIENT)
    check("!autoMode: on with the default delay", (store, "55–65" in ch.sent[0]), ({"on": True, "delay": None}, True))
    ch = CChan(); await CMD._cmd_automode(cmsg(ch), "!autoMode delay:40", cctx, CLIENT)
    check("!autoMode delay:40: stored, shown as 35-45", (store, "35–45" in ch.sent[0]), ({"on": True, "delay": 40}, True))
    ch = CChan(); await CMD._cmd_automode(cmsg(ch), "!autoMode delay: 3", cctx, CLIENT)
    check("!autoMode delay:3: floored to 5-8", "5–8" in ch.sent[0], True)
    store.clear()
    ch = CChan(); await CMD._cmd_automode(cmsg(ch), "!autoMode soon", cctx, CLIENT)
    check("!autoMode: bad argument -> usage, nothing stored", (store, "Usage" in ch.sent[0]), ({}, True))
    state._auto_suspended.add("g:::chan")
    prev = msg(OTHERBOT)
    ch = CChan(prev=prev); await CMD._cmd_automode(cmsg(ch), "!autoMode", cctx, CLIENT)
    check("!autoMode: lifts a !stop and re-rolls a bot message that was last", ("g:::chan" in state._auto_suspended, state._auto_pending["g:::chan"]["message"] is prev), (False, True))
    ch = CChan(); await CMD._cmd_noautomode(cmsg(ch), "!noAutoMode", cctx, CLIENT)
    check("!noAutoMode: off, pending cleared", (store["on"], state._auto_pending), (False, {}))
    state._auto_pending["g:::chan"] = {"message": prev, "next_at": 0}
    ch = CChan(); await CMD._cmd_stop(cmsg(ch), "!stop", cctx, CLIENT)
    check("!stop: suspends and cancels the pending re-roll", ("g:::chan" in state._auto_suspended, state._auto_pending), (True, {}))
    state._auto_suspended.clear()
    check("!autoMode/!noAutoMode/!stop registered, and not in !help", (
        all(n in CMD._commands for n in ("!automode", "!noautomode", "!stop")),
        any(w in open("modules/commands.py").read().split("@_command(\"!help\")")[1].split("@_command(")[0].lower() for w in ("automode", "!stop"))),
        (True, False))

    print(f"\n{sum(results)}/{len(results)} passed")
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    random.seed(1)
    asyncio.run(main())
