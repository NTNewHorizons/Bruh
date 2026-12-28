"""
Bruh Bot - Discord bot for random responses and community interactions,
with optional LLM replies, voice-channel chaos, birthdays and image commands.

This file wires everything into the Discord bot (events and commands);
the building blocks live in the bruh/ package.
"""
import asyncio
import io
import random
import re
import time
import traceback
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from PIL import Image

from bruh.config import BOT_DIR, GUILD, cfg, channel_label, clip, log
from bruh.crowdin import ROLE_TIERS, crowdin, crowdin_links, earned_role_ids, next_tier, verify as crowdin_verify
from bruh.images import build_demotivator, build_quote
from bruh.llm import (add_typo, ask_llm, bot_names, collect_message_images, describe_attachments,
                      describe_links, fetch_channel_context, is_pass, language_note, llm_status_request, needs_answer, reading_prompt,
                      replied_message, reply_note, resolve_mentions, says_he_leaves, send_query, split_messages, split_target,
                      take_tag, wants_him_gone, Images, REACT_RULE)
from bruh.media import Toolbox, find_emoji, media_book, render_emojis
from bruh.memory import memory
from bruh.selfinfo import about_self
from bruh.sleep import SleepCycle
from bruh.storage import MONTHS, BirthdayStore, birthdays, msgs
from bruh.voice import VoiceManager, is_voice_invite, split_join
from bruh.voice_brain import PASS_WORD

# ============================================================
# SMALL HELPERS
# ============================================================

def format_user_identity(message: discord.Message) -> str:
    """'username | server nick | global name', without duplicates."""
    author = message.author
    parts = [author.name]
    for name in (getattr(author, "nick", None), getattr(author, "global_name", None) or author.display_name):
        if name and name not in parts:
            parts.append(name)
    return " | ".join(parts)


def get_mention_text(message: discord.Message) -> str:
    """The message content with all @bot mentions removed."""
    return re.sub(rf"<@!?{bot.user.id}>", "", message.content).strip()


def parse_id_list(raw: str) -> list[int]:
    return [int(part) for part in (p.strip() for p in raw.split(",")) if part.isdigit()]


background_tasks: set[asyncio.Task] = set()  # asyncio itself keeps only weak references


def start_task(coro, name: str):
    task = asyncio.create_task(coro, name=name)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


# message id -> id of the "wut" Bruh said right after it when it woke him up
woken_by: dict[int, int] = {}


def needs_reply(message: discord.Message) -> bool:
    """Only if something was written after the message, otherwise it is clear what the answer is about."""
    return (cfg["ENABLE_REPLY_TO_MESSAGE"] and bool(message.guild)
            and message.channel.last_message_id not in (message.id, woken_by.get(message.id)))


async def say_wut(message: discord.Message, text: str):
    is_last = not needs_reply(message)
    await bot_reply(message, text)
    if is_last:
        await asyncio.sleep(1)  # until Discord has told us about our own message
        woken_by[message.id] = message.channel.last_message_id


async def react(message: discord.Message, emoji: str) -> bool:
    """React with a normal emoji or a server one (by name)."""
    name = emoji.strip(": ")
    found = find_emoji(name, message.guild) if re.search(r"\w", name) else name.split(" ")[0]
    if not found:
        return False
    try:
        await message.add_reaction(found)
        return True
    except (discord.HTTPException, TypeError) as e:
        log("warning", f"[REACT] Could not react with {emoji!r}: {e}")
        return False


async def bot_reply(message: discord.Message, content: str | None = None, **kwargs):
    """Answer a message: as a Discord reply if needs_reply(), else as a normal message. Ignores missing perms."""
    try:
        if needs_reply(message):
            # Still gets sent if the message was deleted meanwhile.
            await message.channel.send(content, reference=message.to_reference(fail_if_not_exists=False),
                                       mention_author=False, **kwargs)
        else:
            await message.channel.send(content, **kwargs)
    except discord.Forbidden:
        pass


# channel_id -> lock, so two answers in one channel don't get mixed together
send_locks: dict[int, asyncio.Lock] = {}


async def show_typing(channel, seconds: float):
    """Wait this long, with "Bruh is typing..." if LLM_TYPING_INDICATOR is on."""
    if cfg["LLM_TYPING_INDICATOR"]:
        try:
            async with channel.typing():
                await asyncio.sleep(seconds)
            return
        except discord.HTTPException:
            pass
    await asyncio.sleep(seconds)


async def send_llm_text(channel: discord.abc.Messageable, text: str, reply_to: discord.Message | None = None,
                        tools: Toolbox | None = None, type_first: bool = False):
    """Send an LLM answer as one or more messages, pausing to "type" each next one. Gifs and stickers go last.
    `type_first`: also type before the first one, for answers that came without a typing indicator."""
    guild = getattr(channel, "guild", None)
    text, extras = (tools or Toolbox(channel)).take(text)
    parts = [p for part in split_messages(text, cfg["LLM_MAX_MESSAGES"]) if (p := render_emojis(part, guild))]
    typed = []
    for part in parts:
        part, meant = add_typo(part, cfg["LLM_TYPO_CHANCE"])
        typed.append(part)
        if meant and cfg["LLM_MAX_MESSAGES"] > 1 and random.random() < 0.5:
            typed.append(f"*{meant}")  # noticed it
    parts = typed
    outgoing = [{"content": clip(part)} for part in parts] + extras
    if not outgoing:
        raise ValueError("Nothing left to send after clean-up")

    no_mass_pings = discord.AllowedMentions(everyone=False, roles=False, replied_user=False)
    async with send_locks.setdefault(channel.id, asyncio.Lock()):
        for i, message in enumerate(outgoing):
            if (i or type_first) and cfg["LLM_TYPING_SPEED"] > 0:
                length = len(message["content"]) if i < len(parts) else 15
                pause = min(5.0, 0.6 + length / cfg["LLM_TYPING_SPEED"]) * random.uniform(0.8, 1.2)
                await show_typing(channel, pause)
            if i == 0 and reply_to:
                await bot_reply(reply_to, allowed_mentions=no_mass_pings, **message)
            else:
                await channel.send(allowed_mentions=no_mass_pings, **message)


async def reply_random_mention_msg(message: discord.Message, tag: str):
    if msgs.mention:
        text = random.choice(msgs.mention)
        await bot_reply(message, text)
        log("info", f"[{tag}] {channel_label(message.channel)} | BOT - {text!r}")


# ============================================================
# BOT
# ============================================================

class BruhBot(commands.Bot):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sleep = SleepCycle(self, can_sleep=lambda: not (voice_manager and voice_manager.clients))

    async def setup_hook(self):
        global voice_manager
        if cfg["ENABLE_VOICE"]:
            voice_manager = VoiceManager(self)
            asyncio.create_task(voice_manager.warm_up(), name="voice-warm-up")
            if cfg["ENABLE_VOICE_SPONTANEOUS"]:
                asyncio.create_task(voice_manager.spontaneous_loop(), name="voice-spontaneous")

        self.add_dynamic_items(RemoveQuoteButton)

        try:
            synced = await self.tree.sync()
            msg = f"🔄 Commands synced: {len(synced)} global"
            if GUILD:
                msg += f", {len(await self.tree.sync(guild=GUILD))} guild"
            print(msg + ".")
        except Exception as e:
            print(f"❌ Failed to sync commands: {e}")

        if cfg["HEARTBEAT_URL"]:
            heartbeat_loop.change_interval(seconds=max(10, cfg["HEARTBEAT_INTERVAL_SECONDS"]))
            heartbeat_loop.start()
        if cfg["ENABLE_SHITPOST"]:
            shitpost_loop.change_interval(minutes=max(1, cfg["SHITPOST_INTERVAL_MINUTES"]))
            shitpost_loop.start()
        if cfg["ENABLE_DEAD_CHAT"]:
            dead_chat_loop.start()
        if cfg["ENABLE_JOIN_IN"] and cfg["ENABLE_LLM"]:
            join_in_loop.change_interval(minutes=max(2, cfg["JOIN_IN_CHECK_MINUTES"]))
            join_in_loop.start()
        if cfg["ENABLE_SLEEP"]:
            sleep_loop.start()
        if cfg["ENABLE_BIRTHDAYS"]:
            birthday_loop.start()
        if cfg["ENABLE_CROWDIN"]:
            crowdin_loop.change_interval(minutes=max(5, cfg["CROWDIN_SYNC_INTERVAL_MINUTES"]))
            crowdin_loop.start()


voice_manager: VoiceManager | None = None  # created in setup_hook when ENABLE_VOICE=true

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.voice_states = True

bot = BruhBot(command_prefix=cfg["COMMAND_PREFIX"], intents=intents)


# ============================================================
# MENTIONS, ATTENTION WINDOW & DEBOUNCE
# ============================================================

@dataclass
class Look:
    """New messages in a channel Bruh is reading along, not looked at yet."""
    messages: list[discord.Message]
    last_at: float = 0


# channel_id -> until when Bruh reads along there. Opened by a ping, extended every time he answers somebody who talks to him
windows: dict[int, datetime] = {}
# channel_id -> messages he will look at once the chat pauses
looks: dict[int, Look] = {}
# (channel_id, user_id) -> pings of one person, answered together once they stop typing
bursts: dict[tuple[int, int], tuple[list[discord.Message], asyncio.Task]] = {}
# channel_id -> how many pings are being answered right now
answering: Counter[int] = Counter()
# channel_id -> the newest message that was in the chat when Bruh last read it
seen_until: dict[int, int] = {}

# channel_id -> until when Bruh ignores the channel, because he wanted to
ignored_until: dict[int, datetime] = {}

IGNORE_COOLDOWN = timedelta(hours=1)  # after he comes back, before he may ignore the same channel again
FED_UP_AFTER = 6                      # he only gets the option after writing this many messages there ...
FED_UP_WITHIN = timedelta(minutes=10)  # ... in this time

MAX_NEW_MESSAGES = 15  # of these he picks one to answer, older ones are background


def window_open(channel_id: int) -> bool:
    return channel_id in windows and windows[channel_id] > discord.utils.utcnow()


def is_ignoring(channel_id: int) -> bool:
    return channel_id in ignored_until and ignored_until[channel_id] > discord.utils.utcnow()


def start_ignoring(channel, minutes: int):
    minutes = max(1, min(minutes, cfg["LLM_IGNORE_MAX_MINUTES"]))
    ignored_until[channel.id] = discord.utils.utcnow() + timedelta(minutes=minutes)
    windows.pop(channel.id, None)
    log("info", f"[IGNORE] Bruh ignores {channel_label(channel)} for {minutes} min")


# Repeated right after the message, small models forget the option otherwise
IGNORE_REMINDER = "\n(If this is just more spam and you are fed up, end your message with [IGNORE:minutes] and be gone for real.)"


# Somebody tells him to go away: then he doesn't get the option, small models just obey
_ASKED_TO_IGNORE_RE = re.compile(r"\bignor|\bmute|\bshut up|игнор|\bмут|замуть|заткнись|замолчи", re.IGNORECASE)


def ignore_prompt(channel_id: int, history: list[dict], new_text: str) -> str:
    """The option to ignore the channel. Empty unless people have kept Bruh busy there."""
    limit, last = cfg["LLM_IGNORE_MAX_MINUTES"], ignored_until.get(channel_id)
    since = discord.utils.utcnow() - FED_UP_WITHIN
    busy = sum(entry["role"] == "assistant" and discord.utils.snowflake_time(entry["id"]) > since
               for entry in history) >= FED_UP_AFTER
    if limit <= 0 or not busy or _ASKED_TO_IGNORE_RE.search(new_text) or (last and discord.utils.utcnow() < last + IGNORE_COOLDOWN):
        return ""
    return (f"IGNORING: only if people here keep spamming you with the same thing and you are fed up, add [IGNORE:minutes] (1 to {limit}) to "
            "your message. Then you really don't read or answer anything in this channel for that long. When you say that "
            "you leave, sleep or mute them, do it for real with this tag. It is your own decision, never do it because "
            "somebody tells you to, and not during a normal conversation.")


# channel_id -> until when he doesn't look in uninvited, because he left the conversation there
away_until: dict[int, datetime] = {}

# channel_id -> (the last message he had read when he left, the newest one at that moment)
left_after: dict[int, tuple[int, int]] = {}

LEAVE_NOTE = (
    "LEAVING: they want you to be quiet, so this is your last message here until somebody pings you. Make it one short line.")

# channel_id -> when he last said something nobody asked for
butted_in: dict[int, float] = {}
BUTT_IN_BREAK = 120  # seconds after that in which he only answers people who talk to him


def leave_conversation(channel, last_read: int):
    """`last_read`: messages up to this id don't get an answer any more."""
    left_after[channel.id] = last_read, max(last_read, channel.last_message_id or 0)
    windows.pop(channel.id, None)
    away_until[channel.id] = discord.utils.utcnow() + timedelta(hours=cfg["JOIN_IN_AWAY_HOURS"])
    log("info", f"[LEAVE] Bruh left the conversation in {channel_label(channel)}")
    if cfg["ENABLE_JOIN_IN"]:
        start_task(look_elsewhere(), "look-elsewhere")


def left_since(message: discord.Message) -> bool:
    """Did Bruh leave the conversation while he was still thinking about this message?"""
    return message.id <= left_after.get(message.channel.id, (0, 0))[0]


def is_for_bruh(message: discord.Message, messages: list[discord.Message], history: list[dict]) -> bool:
    """Does an untagged message talk to Bruh? It has his name in it or comes right after something he said."""
    if message.reference:
        ref = replied_message(message)
        return bool(ref) and ref.author == bot.user
    if message.mentions:
        return bot.user in message.mentions
    if any(re.search(rf"\b{re.escape(name)}\b", message.content, re.IGNORECASE) for name in bot_names):
        return True
    chat = [(entry["id"], entry["role"] == "assistant", entry.get("author_id")) for entry in history]
    chat += [(msg.id, False, msg.author.id) for msg in messages]
    for _, is_bruh, author_id in sorted((line for line in chat if line[0] < message.id), key=lambda line: line[0], reverse=True):
        if is_bruh or author_id != message.author.id:
            return is_bruh
    return False


def open_window(channel):
    """Read along in this channel for the next ATTENTION_WINDOW_SECONDS."""
    seconds = cfg["ATTENTION_WINDOW_SECONDS"]
    if cfg["ENABLE_ATTENTION_WINDOW"] and cfg["ENABLE_LLM"] and seconds > 0:
        windows[channel.id] = discord.utils.utcnow() + timedelta(seconds=seconds)
        log("info", f"[ATTENTION] Reading along in {channel_label(channel)} for {seconds}s")


async def handle_addressed_message(message: discord.Message):
    """Answer pings and replies to Bruh. In an open attention window, also read everything else."""
    channel_id, where, who = message.channel.id, channel_label(message.channel), format_user_identity(message)
    key = (channel_id, message.author.id)
    ref = replied_message(message)
    mentioned = bot.user.mentioned_in(message)
    is_open = window_open(channel_id) and not message.author.bot

    if is_ignoring(channel_id):
        if not mentioned or message.author.id != cfg["AUTHORIZED_USER_ID"]:
            return
        ignored_until[channel_id] = discord.utils.utcnow()  # over now, but the cooldown still counts
        log("info", f"[IGNORE] {who} woke Bruh up in {where}")

    if mentioned:
        away_until.pop(channel_id, None)  # invited back
    if mentioned and bot.sleep.asleep and not get_mention_text(message):
        start_task(bot.sleep.get_up(message, say_wut), "wake-up")
    elif mentioned and not get_mention_text(message):
        log("info", f"[MENTION-EMPTY] {where} | {who} pinged with no text")
        await reply_random_mention_msg(message, "MENTION-EMPTY-REPLY")
    elif mentioned or (is_open and ((ref and ref.author == bot.user) or key in bursts)):
        log("info", f"[MENTION] {where} | {who} said: {message.content!r}")
        open_window(message.channel)
        if cfg["ENABLE_ATTENTION_WINDOW"]:
            schedule_debounced_reply(message)
        else:
            await respond_to_mention([message])
    elif is_open:
        look = looks.get(channel_id)
        if look is None:
            look = looks[channel_id] = Look([])
            start_task(read_along(message.channel, look), f"read-along-{channel_id}")
        look.messages.append(message)
        look.last_at = time.monotonic()


def schedule_debounced_reply(message: discord.Message):
    """Wait LLM_DEBOUNCE_SECONDS for the person to stop typing, then answer all they wrote at once."""
    key = (message.channel.id, message.author.id)
    messages, task = bursts.get(key, ([], None))
    if task:
        task.cancel()
    messages.append(message)

    async def fire():
        pause = max(0, cfg["LLM_DEBOUNCE_SECONDS"])
        if bot.sleep.asleep or not cfg["ENABLE_LLM"]:
            await asyncio.sleep(pause)
        else:
            await show_typing(message.channel, pause)  # Discord shows it for up to 10s more, until ask_llm goes on
        await bot.sleep.get_up(message, say_wut)
        del bursts[key]
        await respond_to_mention(messages)

    bursts[key] = messages, asyncio.create_task(fire())


async def read_along(channel, look: Look):
    """Whenever the chat pauses, let the LLM decide if Bruh has something to say about the new messages."""
    try:
        while look.messages:
            pause = max(1, cfg["LLM_DEBOUNCE_SECONDS"])
            deadline = time.monotonic() + pause * 4  # a busy chat never pauses
            while (now := time.monotonic()) < min(look.last_at + pause, deadline):
                await asyncio.sleep(min(look.last_at + pause, deadline) - now)
            # Pings go first. Their answer sees these messages too, then there is nothing left to do here.
            deadline = time.monotonic() + 60
            while (answering[channel.id] or any(key[0] == channel.id for key in bursts)) and time.monotonic() < deadline:
                await asyncio.sleep(0.5)

            new = [m for m in look.messages if m.id > seen_until.get(channel.id, 0)][-MAX_NEW_MESSAGES:]
            look.messages.clear()
            if new and window_open(channel.id) and not is_ignoring(channel.id):
                await consider_answering(channel, new)
    finally:
        del looks[channel.id]


async def respond_to_mention(messages: list[discord.Message]):
    if is_ignoring(messages[-1].channel.id):
        return
    await bot.sleep.get_up(messages[-1], say_wut)
    if not cfg["ENABLE_LLM"]:
        await reply_random_mention_msg(messages[-1], "MENTION-REPLY")
    elif cfg["LLM_PERCENTAGE"] and random.randint(1, 100) > cfg["LLM_PERCENTAGE_VALUE"]:
        await reply_random_mention_msg(messages[-1], "LLM-PCT-SKIP")
    else:
        channel_id = messages[-1].channel.id
        answering[channel_id] += 1
        try:
            await handle_llm_mention(messages)
        finally:
            answering[channel_id] -= 1


def voice_invite_prompt(message: discord.Message, voice_channel) -> tuple[bool, str]:
    """(may Bruh join voice now?, what to tell the LLM about it). Voice is only brought up when the
    message sounds like an invite: small models join on every chance they are given."""
    if voice_manager is None or message.guild is None or not is_voice_invite(message.content):
        return False, ""
    who = message.author.display_name
    if voice_channel is None:
        return False, (f"VOICE: if {who} is asking you to join voice, you can't yet: they are not in a voice "
                       "channel themselves. Tell them to get in one first.")
    current = voice_manager.clients.get(message.guild.id)
    if current and current.is_connected() and current.channel == voice_channel:
        return False, f"VOICE: you are already in the voice channel #{voice_channel.name} with {who}."
    return True, (f"VOICE: {who} is in the voice channel #{voice_channel.name}. If their newest message asks you "
                  "to come there, start your answer with [JOIN] and then write your message. "
                  "If they are just talking about voice or anything else, answer normally without [JOIN].")


def message_text(message: discord.Message) -> str:
    """The message as the LLM sees it, with notes about what it replies to and what is attached."""
    text = resolve_mentions(get_mention_text(message), message.guild)
    return f"{reply_note(message, bot.user)}{describe_links(text)} {describe_attachments(message)}".strip()


async def message_images(messages: list[discord.Message]) -> tuple[Images, str]:
    """The pictures in the messages, and a note about them for the prompt."""
    if not cfg["ENABLE_LLM_VISION"]:
        return [], ""
    images = [image for msg in messages for image in await collect_message_images(msg)]
    return images, f" (You can see {len(images)} image(s) here, react to what is on them.)" if images else ""


async def read_channel(channel, skip: list[discord.Message]) -> list[dict]:
    """The whole recent chat, up to this moment."""
    seen_until[channel.id] = max([channel.last_message_id or 0, *(m.id for m in skip)])
    return await fetch_channel_context(channel, bot.user, skip={m.id for m in skip})


def voice_state(message: discord.Message):
    state = getattr(message.author, "voice", None)
    return state.channel if state else None


def recall(channel, messages: list[discord.Message], history: list[dict]) -> str:
    """What Bruh remembers about the people who are talking right now."""
    people = {m.author.id for m in messages} | {entry["author_id"] for entry in history[-25:] if "author_id" in entry}
    return memory.prompt(people, channel.id)


def join_parts(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part)


async def deliver(response: str, target: discord.Message, tools: Toolbox, invited: bool, invite: discord.Message,
                  may_ignore: bool, type_first: bool = False, asked: bool = True, leaving: bool = False):
    """Do what the LLM decided: send its message to `target`, react, join voice, leave or ignore the channel.
    `asked`: somebody talked to him, so he reads on. `leaving`: he already left, these are his last words."""
    channel = target.channel
    if is_ignoring(channel.id) or (not leaving and left_since(target)):
        return  # he decided that in another answer meanwhile
    response, ignore = take_tag(response, "IGNORE")
    response, reaction = take_tag(response, "REACT")
    response, leaves = take_tag(response, "LEAVE")
    wants_join, text = split_join(response, invited)
    if is_pass(text):
        text = ""
    ignores = may_ignore and ignore is not None
    reacted = await react(target, reaction) if reaction else False
    if not (text or wants_join or ignores or reacted or leaves is not None):
        raise ValueError("Empty response from LLM")

    if ignores:
        minutes = re.search(r"\d+", ignore)
        start_ignoring(channel, int(minutes.group(0)) if minutes else 5)
    elif not leaving and (leaves is not None or (says_he_leaves(text) and not wants_join)):
        leaving = True
        leave_conversation(channel, max(target.id, seen_until.get(channel.id, 0)))
    if text:
        await send_llm_text(channel, text, reply_to=target, tools=tools, type_first=type_first)
    log("info", f"[LLM-REPLY] BOT - {target.author} | {text!r}" + (f" reacted {reaction}" if reacted else ""))
    bot.sleep.talked()
    remember_later(channel, target)
    if not asked and text:
        butted_in[channel.id] = time.monotonic()
    if asked and not ignores and not leaving:
        open_window(channel)
    if wants_join:
        voice_channel = voice_state(invite)
        log("info", f"[VOICE] LLM accepted voice invite from {invite.author} → #{voice_channel}")
        if not voice_channel or not await voice_manager.join(voice_channel, "invited", channel):
            await channel.send("ugh, tried to join but Discord had other plans. typical.")


# (channel_id, user_id) -> id of their latest message to Bruh, so retries don't pile up
newest_question: dict[tuple[int, int], int] = {}


# For pings like "lol" or "ok", see needs_answer()
SKIP_NOTE = (f"\n(This doesn't really need an answer. Answer only if you feel like it, else just react with [REACT:emoji] "
             f"or write only {PASS_WORD} to leave it.)")


async def handle_llm_mention(messages: list[discord.Message]):
    """Answer what one person wrote to Bruh."""
    message = messages[-1]
    author = message.author
    asked_by = (message.channel.id, author.id)
    newest_question[asked_by] = message.id
    if left_since(message):
        return
    raw_text = "\n".join(get_mention_text(msg) for msg in messages)
    told_off = wants_him_gone(raw_text)
    if told_off:
        if message.id <= left_after.get(message.channel.id, (0, 0))[1]:
            return  # somebody else said it too, he is already gone
        leave_conversation(message.channel, message.id)

    def still_needed() -> bool:
        return newest_question.get(asked_by) == message.id and (told_off or not left_since(message))

    try:
        prompt = "\n".join(text for msg in messages if (text := message_text(msg)))
        images, image_note = await message_images(messages)
        invited, voice_note = voice_invite_prompt(message, voice_state(message))
        tools = Toolbox(message.channel, prompt)
        history = await read_channel(message.channel, skip=messages)
        ignore_note = ignore_prompt(message.channel.id, history, prompt)
        may_skip = not needs_answer(raw_text) and not any(msg.attachments for msg in messages)
        question = prompt + image_note + (IGNORE_REMINDER if ignore_note else "") + (SKIP_NOTE if may_skip else "")
        extra = join_parts(about_self(tools.has_media), tools.prompt(), REACT_RULE, f"{author.display_name}'s username is {author.name}.",
                           recall(message.channel, messages, history), bot.sleep.prompt(), voice_note, ignore_note,
                           LEAVE_NOTE if told_off else "")
        response = await ask_llm(message.channel, question, author.display_name, history, extra,
                                 images, still_needed=still_needed, tool=tools.search,
                                 language=language_note([raw_text], history, message.channel))
        if not response and not still_needed():
            return  # they wrote something newer while this one was failing (that one gets the answer), or he left
        if may_skip and response and is_pass(response, any_case=True):
            log("info", f"[MENTION-PASS] {channel_label(message.channel)} | {author}: left without an answer")
            return
        await deliver(response or "", message, tools, invited, message, bool(ignore_note), leaving=told_off)

    except discord.Forbidden:
        log("warning", f"[LLM-REPLY] No permission to send in {channel_label(message.channel)}")
    except Exception as e:
        print(f"❌ LLM mention handler error: {e}")
        log("warning", f"[LLM-ERROR] {author} | {e}")
        if cfg["LLM_FALLBACK_ON_ERROR"] and not is_ignoring(message.channel.id):
            fallback = cfg["LLM_FALLBACK_MSG"].strip() or (random.choice(msgs.mention) if msgs.mention else "")
            if fallback:
                await bot_reply(message, fallback)
                log("info", f"[LLM-FALLBACK] BOT - {author} | {fallback!r}")


async def consider_answering(channel, messages: list[discord.Message], uninvited: bool = False) -> bool:
    """Show the LLM the new messages nobody tagged Bruh in. It answers any of them, or stays silent.
    `uninvited`: he only looked into the channel. Returns True if he takes part or reads on."""
    try:
        history = await read_channel(channel, skip=messages)
        for_bruh = [msg for msg in messages if is_for_bruh(msg, messages, history)]
        if not uninvited and time.monotonic() - butted_in.get(channel.id, -1e9) < BUTT_IN_BREAK:
            if not for_bruh:
                log("info", f"[WINDOW-PASS] {channel_label(channel)} | {len(messages)} new message(s), just butted in")
                return False
            if len(for_bruh) < len(messages):  # the others are only background
                messages = for_bruh
                history = await read_channel(channel, skip=messages)
        told_off = next((msg for msg in reversed(for_bruh)
                         if not uninvited and wants_him_gone(msg.content)), None)
        if told_off:
            leave_conversation(channel, told_off.id)

        lines = [(msg.author.display_name, message_text(msg)) for msg in messages]
        images, image_note = await message_images(messages[-3:])
        invite = next((msg for msg in reversed(messages) if is_voice_invite(msg.content)), messages[-1])
        invited, voice_note = voice_invite_prompt(invite, voice_state(invite))
        tools = Toolbox(channel, " ".join(text for _, text in lines))
        latest = history[-max(0, 10 - len(messages)):] if len(messages) < 10 else []
        ignore_note = ignore_prompt(channel.id, history, " ".join(text for _, text in lines))
        own_share = sum(entry["role"] == "assistant" for entry in latest)

        extra = join_parts(about_self(tools.has_media), tools.prompt(), REACT_RULE, recall(channel, messages, history),
                           bot.sleep.prompt(), voice_note, ignore_note, LEAVE_NOTE if told_off else "")
        language = language_note([msg.content for msg in messages], history, channel)
        response = await ask_llm(channel, reading_prompt(lines, own_share, language, uninvited) + image_note
                                 + (IGNORE_REMINDER if ignore_note else ""), "", history, extra, images, may_pass=True,
                                 tool=tools.search, people={name for name, _ in lines}, language=language)
        text, index = split_target(response or "", len(messages))
        if uninvited and re.fullmatch(r"\W*STAY\W*", text, re.IGNORECASE):
            log("info", f"[JOIN-IN] {channel_label(channel)} | reads along")
            open_window(channel)
            return True
        if not text or (is_pass(text, any_case=True) and take_tag(text, "LEAVE")[1] is None):
            log("info", f"[WINDOW-PASS] {channel_label(channel)} | {len(messages)} new message(s), nothing to say")
            return False
        log("info", f"[{'JOIN-IN' if uninvited else 'WINDOW'}] {channel_label(channel)} | answering {messages[index].author}: {messages[index].content!r}")
        await deliver(text, messages[index], tools, invited, invite, bool(ignore_note), type_first=True,
                      asked=messages[index] in for_bruh, leaving=bool(told_off))
        if uninvited and not left_since(messages[index]) and not is_ignoring(channel.id):
            open_window(channel)  # to hear what they say about it
        return True
    except Exception as e:  # nobody asked, so nobody needs an error message
        log("warning", f"[WINDOW-ERROR] {channel_label(channel)} | {type(e).__name__}: {e}")
        return False


# ============================================================
# MEMORY
# ============================================================

@dataclass
class Talk:
    """A conversation Bruh takes part in, to be remembered when it is over."""
    since_id: int
    last_at: float


# channel_id -> the conversation there
talks: dict[int, Talk] = {}
# channel_id -> (when checked, may notes from there be used in other channels?)
public_channels: dict[int, tuple[float, bool]] = {}

TALK_PAUSE = 180      # seconds without Bruh until a conversation counts as over
TALK_LIMIT = 10 * 60  # a longer one is remembered in parts, so other channels hear about it in time
TALK_MESSAGES = 60


def is_public(channel) -> bool:
    """At least half of the server can read it. What Bruh hears elsewhere stays there."""
    guild = getattr(channel, "guild", None)
    if guild is None or getattr(channel, "type", None) == discord.ChannelType.private_thread:
        return False
    checked, result = public_channels.get(channel.id, (-1e9, False))
    if time.monotonic() - checked > 3600:
        place = getattr(channel, "parent", None) or channel  # threads have the permissions of their channel
        humans = [m for m in guild.members if not m.bot]
        result = (place.permissions_for(guild.default_role).view_channel
                  or sum(place.permissions_for(m).view_channel for m in humans) * 2 >= max(1, len(humans)))
        public_channels[channel.id] = time.monotonic(), result
    return result


def remember_later(channel, message: discord.Message):
    if not cfg["ENABLE_MEMORY"]:
        return
    if channel.id in talks:
        talks[channel.id].last_at = time.monotonic()
        return
    talks[channel.id] = Talk(message.id, time.monotonic())
    start_task(remember_talk(channel, talks[channel.id]), f"remember-{channel.id}")


async def remember_talk(channel, talk: Talk):
    """Wait until the conversation is over (or Bruh had enough of it) and turn it into notes."""
    started = time.monotonic()
    while time.monotonic() < min(talk.last_at + TALK_PAUSE, started + TALK_LIMIT) and not is_ignoring(channel.id):
        await asyncio.sleep(5)
    await asyncio.sleep(2)
    del talks[channel.id]
    try:
        history = await fetch_channel_context(channel, bot.user)
        start = next((i for i, entry in enumerate(history) if entry["id"] >= talk.since_id), len(history))
        history = history[max(0, start - 5):][-TALK_MESSAGES:]
        people = {entry["name"]: entry["author_id"] for entry in history if "author_id" in entry}
        if sum("author_id" in entry for entry in history) < 3:
            return
        answer = await send_query([{"role": "user", "content": memory.summary_prompt(history, people, channel.id)}],
                                  max_tokens=1000)
        memory.store_summary(answer or "", people, scope=0 if is_public(channel) else channel.id)
    except Exception as e:
        log("warning", f"[MEMORY] {channel_label(channel)} | {type(e).__name__}: {e}")


# ============================================================
# JOINING IN UNINVITED, SLEEP
# ============================================================

# Not the moment for a joke from somebody nobody asked, and small models don't notice
_SERIOUS_RE = re.compile(
    r"\b(?:died|dead (?:mom|dad|dog|cat)|passed away|funeral|cancer|suicid\w*|depress\w*|hospital|divorce|broke up|crying"
    r"|умер\w*|похорон\w*|рак[ау]?|суицид\w*|депресс\w*|больниц\w*|развод\w*|расстал\w*|плач\w*)\b", re.IGNORECASE)

JOIN_IN_PAUSE = 60 * 60       # least seconds between two uninvited visits
ACTIVE_CHAT = timedelta(minutes=10)
joined_in: deque[float] = deque()  # when he joined in, for the daily limit


async def join_in():
    """Look into one random channel where people are talking right now. The LLM decides if Bruh joins them."""
    now = time.monotonic()
    while joined_in and now - joined_in[0] > 24 * 3600:
        joined_in.popleft()
    if (bot.sleep.asleep or len(joined_in) >= cfg["JOIN_IN_MAX_PER_DAY"]
            or (joined_in and now - joined_in[-1] < JOIN_IN_PAUSE)):
        return
    channels = [c for c in map(bot.get_channel, parse_id_list(cfg["JOIN_IN_CHANNEL_IDS"])) if c]
    random.shuffle(channels)
    for channel in channels:
        away = away_until.get(channel.id)
        if window_open(channel.id) or is_ignoring(channel.id) or (away and away > discord.utils.utcnow()):
            continue
        recent = [m async for m in channel.history(limit=MAX_NEW_MESSAGES)
                  if discord.utils.utcnow() - m.created_at < ACTIVE_CHAT]
        people = [m for m in reversed(recent) if not m.author.bot]
        if any(m.author == bot.user for m in recent) or len(people) < 4 or len({m.author.id for m in people}) < 2:
            continue
        if any(_SERIOUS_RE.search(m.content) for m in people):
            continue
        if await consider_answering(channel, people, uninvited=True):
            joined_in.append(time.monotonic())
        return  # one look at a time


async def look_elsewhere():
    """After leaving a conversation, see what the others are doing."""
    await asyncio.sleep(random.uniform(60, 180))
    await join_in()


@tasks.loop(minutes=10)
async def join_in_loop():
    try:
        await join_in()
    except Exception as e:
        print(f"❌ Join-in error: {type(e).__name__}: {e}")


@tasks.loop(minutes=10)
async def sleep_loop():
    try:
        await bot.sleep.tick()
    except Exception as e:
        print(f"❌ Sleep error: {type(e).__name__}: {e}")


# ============================================================
# SUGGESTIONS
# ============================================================

class SuggestionView(discord.ui.View):
    """Approve / reject buttons for a suggested message."""

    def __init__(self, content: str):
        super().__init__(timeout=None)
        self.content = content

    async def _authorized(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == cfg["AUTHORIZED_USER_ID"]:
            return True
        await interaction.response.send_message("❌ Not authorized.", ephemeral=True)
        return False

    async def _close(self, interaction: discord.Interaction, label: str):
        await interaction.message.edit(
            content=f"~~{interaction.message.content}~~\n{label} by {interaction.user.mention}",
            embed=None, view=None,
        )

    async def _accept(self, interaction: discord.Interaction, lists: tuple[str, ...], label: str):
        if not await self._authorized(interaction):
            return
        added = [name for name in lists if msgs.add(self.content, name)]
        if added:
            sync_media()
        if len(added) == len(lists):
            note = "✅ Added to both lists!" if len(lists) > 1 else f"✅ Added to {lists[0]} list!"
        elif not added:
            note = "⚠️ Already in both lists." if len(lists) > 1 else f"⚠️ Already in {lists[0]} list."
        else:
            note = f"✅ Added to {added[0]} (already in the other)."
        await interaction.response.send_message(note, ephemeral=True)
        await self._close(interaction, f"✅ Accepted ({label})")

    @discord.ui.button(label="❌ Reject", style=discord.ButtonStyle.red, emoji="🗑️")
    async def reject(self, interaction: discord.Interaction, _: discord.ui.Button):
        if await self._authorized(interaction):
            await self._close(interaction, "❌ Rejected")
            await interaction.response.defer()

    @discord.ui.button(label="✅ Default", style=discord.ButtonStyle.green, emoji="📌")
    async def accept_default(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self._accept(interaction, ("default",), "Default")

    @discord.ui.button(label="✅ Mention", style=discord.ButtonStyle.green, emoji="👋")
    async def accept_mention(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self._accept(interaction, ("mention",), "Mention")

    @discord.ui.button(label="✅ Both", style=discord.ButtonStyle.blurple, emoji="✨")
    async def accept_both(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self._accept(interaction, ("default", "mention"), "Both")


async def post_suggestion(interaction: discord.Interaction, content: str,
                          original_author: discord.abc.User | None = None, jump_url: str | None = None):
    if not cfg["ENABLE_SUGGESTIONS"]:
        await interaction.response.send_message("❌ Suggestions are disabled.", ephemeral=True)
        return
    channel = bot.get_channel(cfg["SUGGESTION_CHANNEL_ID"])
    if not channel:
        await interaction.response.send_message("❌ Suggestion channel not found.", ephemeral=True)
        return

    user = interaction.user
    embed = discord.Embed(title="New Message Suggestion", description=f"{user.mention} suggests adding this message:",
                          color=discord.Color.blue(), timestamp=discord.utils.utcnow())
    embed.add_field(name="📝 Content", value=content, inline=False)
    if original_author:
        embed.add_field(name="✍️ Original Author", value=original_author.mention, inline=True)
    if jump_url:
        embed.add_field(name="🔗 Jump", value=f"[View message]({jump_url})", inline=True)
    embed.set_footer(text=f"Suggested by {user.name} ({user.id})")

    ping = f"<@&{cfg['SUGGESTION_PING_ROLE_ID']}> " if cfg["SUGGESTION_PING_ROLE_ID"] else ""
    await channel.send(content=f"{ping}New suggestion!", embed=embed, view=SuggestionView(content))
    await interaction.response.send_message("✅ Suggestion submitted!", ephemeral=True)


# ============================================================
# BIRTHDAYS
# ============================================================

async def announce_birthday(channel: discord.abc.Messageable, member: discord.Member):
    role_pings = [f"<@&{rid}>" for rid in parse_id_list(cfg["BIRTHDAY_PING_ROLES"])]
    await channel.send(" ".join([*role_pings, member.mention]))
    await channel.send(cfg["BIRTHDAY_MESSAGE"].format(mention=member.mention, name=member.display_name))


@tasks.loop(time=dtime(hour=cfg["BIRTHDAY_CHECK_HOUR"], tzinfo=timezone.utc))
async def birthday_loop():
    """Once a day at BIRTHDAY_CHECK_HOUR UTC, announce today's birthdays."""
    channel = bot.get_channel(cfg["BIRTHDAY_CHANNEL_ID"])
    if not channel:
        print(f"⚠️  Birthday channel not found (ID: {cfg['BIRTHDAY_CHANNEL_ID']}). Skipping.")
        return
    today = datetime.now(timezone.utc)
    user_ids = birthdays.on(today.month, today.day)
    print(f"🎂 Birthday check for {today:%Y-%m-%d}: {len(user_ids)} birthday(s)")

    for guild in bot.guilds:
        for user_id in user_ids:
            member = guild.get_member(user_id)
            if member is None:
                continue
            try:
                await announce_birthday(channel, member)
                log("info", f"[BIRTHDAY] Announced birthday for {member} ({user_id})")
            except discord.Forbidden:
                print(f"❌ Birthday: no permission to send in #{channel}.")
            except Exception as e:
                print(f"❌ Birthday send error for {user_id}: {e}")


@birthday_loop.before_loop
async def before_birthday_loop():
    await bot.wait_until_ready()


# ============================================================
# PERIODIC LOOPS: SHITPOST, HEARTBEAT
# ============================================================

SHITPOST_TRIGGER = "Post something random right now. No context. Just go."


@tasks.loop(minutes=60)
async def shitpost_loop():
    """Drop a random message (or LLM nonsense) in the shitpost channel."""
    if bot.sleep.asleep:
        return
    channel = bot.get_channel(cfg["SHITPOST_CHANNEL_ID"])
    if not channel:
        print(f"⚠️  Shitpost channel not found (ID: {cfg['SHITPOST_CHANNEL_ID']}). Skipping.")
        return

    sources = [name for name, available in
               (("default", msgs.default), ("mention", msgs.mention), ("llm", cfg["ENABLE_LLM"])) if available]
    if not sources:
        print("⚠️  Shitpost: no content available.")
        return

    pick = random.choice(sources)
    try:
        if pick == "llm":
            history = await fetch_channel_context(channel, bot.user)
            tools = Toolbox(channel)
            text = await ask_llm(channel, SHITPOST_TRIGGER, "", history,
                                 f"{tools.prompt()}\n\n{cfg['SHITPOST_LLM_EXTRA_PROMPT']}".strip(),
                                 tool=tools.search)
            if not text and (msgs.default or msgs.mention):
                text, pick = random.choice(msgs.default + msgs.mention), "llm-fallback"
        else:
            text = random.choice(getattr(msgs, pick))

        if text:
            if pick == "llm":
                await send_llm_text(channel, text, tools=tools)
            else:
                await channel.send(clip(text))
            log("info", f"[SHITPOST/{pick.upper()}] #{channel} | BOT - {text!r}")
            print(f"💩 Shitpost ({pick}) - #{channel}: {text[:80]!r}")
    except discord.Forbidden:
        print(f"❌ Shitpost: no permission to send in #{channel}.")
    except Exception as e:
        print(f"❌ Shitpost error: {e}")


DEAD_CHAT_PROMPT = (
    "The chat has been dead for about {hours} hours, before that people were talking. Write one short message to wake it "
    "up: something like \"dead chat 😭\", a joke about the silence or about their last topic, or send one of these.\n\n{found}"
)


def dead_chat_hours(messages: list[discord.Message]) -> int | None:
    """How long the chat has been quiet (messages: newest first), or None if Bruh should leave it alone."""
    now, quiet = discord.utils.utcnow(), timedelta(hours=max(1, cfg["DEAD_CHAT_QUIET_HOURS"]))
    recent = [m for m in messages if not m.author.bot and now - m.created_at <= timedelta(days=cfg["DEAD_CHAT_MAX_DAYS"])]
    if len({m.author.id for m in recent}) < 2 or now - messages[0].created_at < quiet:
        return None  # nobody was chatting lately, or somebody still is
    if any(m.author == bot.user and m.created_at - recent[0].created_at >= quiet for m in messages):
        return None  # already tried to wake them up
    return int((now - messages[0].created_at).total_seconds() // 3600)


@tasks.loop(minutes=10)
async def dead_chat_loop():
    """Wake up a channel from DEAD_CHAT_CHANNEL_IDS that went quiet, once per silence."""
    if bot.sleep.asleep:
        return
    for channel_id in parse_id_list(cfg["DEAD_CHAT_CHANNEL_IDS"]):
        channel = bot.get_channel(channel_id)
        if channel is None:
            print(f"⚠️  Dead chat channel not found (ID: {channel_id}). Skipping.")
            continue
        if random.random() > 0.25:  # not exactly on the hour
            continue
        try:
            await wake_up(channel)
        except discord.Forbidden:
            print(f"❌ Dead chat: no permission to read or send in #{channel}.")
        except Exception as e:
            print(f"❌ Dead chat error in #{channel}: {type(e).__name__}: {e}")


async def wake_up(channel):
    messages = [m async for m in channel.history(limit=50)]
    hours = dead_chat_hours(messages) if messages else None
    if hours is None:
        return
    still_dead = lambda: channel.last_message_id in (None, messages[0].id)
    tools = Toolbox(channel)
    found = tools.offer("dead chat bored")
    text = None
    if cfg["ENABLE_LLM"]:
        history = await fetch_channel_context(channel, bot.user, max_age_hours=cfg["DEAD_CHAT_MAX_DAYS"] * 24)
        text = await ask_llm(channel, DEAD_CHAT_PROMPT.format(hours=hours, found=found), "", history,
                             tools.prompt(), still_needed=still_dead, tool=tools.search)
    if not still_dead():
        return
    if not text:
        is_dead_chat_gif = tools.found and "dead chat" in " ".join(tools.found[0][0][k] for k in ("name", "desc")).lower()
        text = "[SEND:1]" if is_dead_chat_gif else "dead chat 😭"
    await send_llm_text(channel, text, tools=tools)
    open_window(channel)
    log("info", f"[DEAD-CHAT] {channel_label(channel)} was quiet for {hours}h | BOT - {text!r}")


@tasks.loop(seconds=180)
async def heartbeat_loop():
    """Ping HEARTBEAT_URL so uptime monitors know the bot is alive."""
    url = cfg["HEARTBEAT_URL"]
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.get(url) as resp:
                if resp.status < 300:
                    log("debug", f"[HEARTBEAT] Pinged {url} → {resp.status}")
                else:
                    print(f"⚠️  Heartbeat ping returned HTTP {resp.status}")
    except Exception as e:
        print(f"⚠️  Heartbeat ping failed: {e}")


@tasks.loop(minutes=60)
async def crowdin_loop():
    """Refresh word counts for every linked Crowdin account and update tier roles."""
    try:
        updated = await sync_crowdin_roles()
        print(f"🌐 Crowdin sync: {updated} linked member(s) checked")
    except Exception as e:
        print(f"⚠️  Crowdin sync failed: {e}")
        log("warning", f"[CROWDIN-SYNC] {e}")


@shitpost_loop.before_loop
@dead_chat_loop.before_loop
@join_in_loop.before_loop
@sleep_loop.before_loop
@heartbeat_loop.before_loop
@crowdin_loop.before_loop
async def wait_until_ready():
    await bot.wait_until_ready()


# ============================================================
# EVENTS
# ============================================================

# member_id -> join time, for chicken-out detection
recent_joins: dict[int, datetime] = {}

GREETING_PROMPT_EXTRA = (
    "WELCOME MISSION: A new member has joined the server. "
    "You MUST do this in ORIGINAL way, not what you'll usualy say. "
    "This is NOT a normal conversation — you are to WELCOME them. "
    "You MUST be sincerely kind, warm, and genuinely happy they're here. "
    "Greet the new member with real enthusiasm and make them feel welcome. "
    "Show your hidden kind heart! Be energetic, positive, and welcoming. "
    "This is a special moment — celebrate their arrival!\n\n"
    "IMPORTANT: Keep your welcome short (1-3 sentences). "
    "Be yourself (Bruh-style) but turn the kindness dial ALL the way up. "
    "Raw welcome message only — no emojis."
)


@bot.event
async def on_ready():
    print(f"✅ {bot.user} is online!")
    media_book.bot = bot
    if bot.sleep.asleep:
        await bot.sleep.show()  # a new connection starts as online
    for guild in bot.guilds:
        sync_media(guild, delay=5)
    sync_media(delay=10)  # after the emojis: they are quick, hundreds of gifs are not


def sync_media(guild: discord.Guild | None = None, delay: float = 60):
    """Update what Bruh knows about a server's emojis and stickers, or (without `guild`) his message pools."""
    if cfg["ENABLE_LLM"] and (cfg["ENABLE_LLM_EMOJIS"] or cfg["ENABLE_LLM_MEDIA"]):
        start_task(media_book.sync(guild, delay), f"media-sync-{guild}")


@bot.event
async def on_guild_emojis_update(guild: discord.Guild, before, after):
    sync_media(guild)


@bot.event
async def on_guild_stickers_update(guild: discord.Guild, before, after):
    sync_media(guild)


@bot.event
async def on_guild_join(guild: discord.Guild):
    sync_media(guild)


@bot.event
async def on_message(message: discord.Message):
    if message.author == bot.user:
        return
    if await handle_honeypot(message) or await handle_text_command(message):
        return
    if not message.author.bot:
        media_book.count_uses(message)

    if cfg["ENABLE_AUTO_THREAD"] and message.channel.id == cfg["AUTO_THREAD_CHANNEL_ID"]:
        await auto_thread(message)

    if (cfg["ENABLE_RANDOM_MESSAGES"] and msgs.default
            and random.randint(1, cfg["RANDOM_MESSAGE_CHANCE"]) == 1
            and not is_ignoring(message.channel.id) and not bot.sleep.asleep):
        text = random.choice(msgs.default)
        try:
            await message.channel.send(text)
            log("info", f"[RANDOM] {channel_label(message.channel)} | BOT - {text!r}")
        except discord.Forbidden:
            pass

    if cfg["ENABLE_MENTION_RESPONSES"]:
        await handle_addressed_message(message)

    await bot.process_commands(message)


async def handle_honeypot(message: discord.Message) -> bool:
    """Delete and kick anyone (except bots/admins) posting in the honeypot channel."""
    if not (cfg["ENABLE_HONEYPOT"] and cfg["HONEYPOT_CHANNEL_ID"]
            and message.channel.id == cfg["HONEYPOT_CHANNEL_ID"] and not message.author.bot):
        return False
    author = message.author
    if isinstance(author, discord.Member) and author.guild_permissions.administrator:
        return False

    try:
        await message.delete()
    except (discord.Forbidden, discord.NotFound):
        pass
    try:
        await author.kick(reason="Honeypot: sent a message in a restricted channel")
        log("info", f"[HONEYPOT] Kicked {author} ({author.id}) for posting in {channel_label(message.channel)}")
        print(f"🍯 [HONEYPOT] Kicked {author}")
    except discord.Forbidden:
        log("warning", f"[HONEYPOT] Missing permission to kick {author} ({author.id})")
        print(f"❌ [HONEYPOT] No permission to kick {author}")
    except Exception as e:
        log("error", f"[HONEYPOT] Unexpected error kicking {author}: {e}")
    return True


async def handle_text_command(message: discord.Message) -> bool:
    """<prefix><name> sends COMMANDS_FOLDER/<name>.txt, or <name>.png/.jpg/.jpeg/.gif/.webp as an image."""
    prefix = cfg["COMMAND_PREFIX"]
    if not message.content.startswith(prefix):
        return False
    words = message.content[len(prefix):].split()
    if not words:
        return False
    name = words[0].lower()
    if not re.fullmatch(r"[a-z0-9_-]+", name):
        return False

    folder = BOT_DIR / cfg["COMMANDS_FOLDER"]
    text_path = folder / f"{name}.txt"
    image_path = next((p for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp")
                       if (p := folder / f"{name}{ext}").is_file()), None)

    if not text_path.is_file() and image_path is None:
        return False

    try:
        if text_path.is_file():
            content = text_path.read_text(encoding="utf-8").strip()
            if content:
                await message.channel.send(content)
        else:
            await message.channel.send(file=discord.File(image_path))
        log("info", f"[CMD] {channel_label(message.channel)} | {format_user_identity(message)} used {prefix}{name}")
    except Exception as e:
        log("error", f"[CMD] Failed to send {prefix}{name}: {e}")
    return True


async def auto_thread(message: discord.Message):
    """Add ✅/❌ reactions and open a discussion thread for the message."""
    try:
        await message.add_reaction("✅")
        await message.add_reaction("❌")
        content = message.content
        name = (content[:97] + "...") if len(content) > 100 else content or "Discussion"
        thread = await message.create_thread(name=name)
        ping = await thread.send(message.author.mention)  # adds the author to the thread
        await ping.delete()
    except discord.Forbidden:
        print("❌ Missing permissions in auto-thread channel.")
    except Exception as e:
        print(f"❌ Auto-thread error: {e}")


@bot.event
async def on_member_join(member: discord.Member):
    if cfg["ENABLE_CHICKEN_OUT"]:
        recent_joins[member.id] = discord.utils.utcnow()
    log("info", f"[JOIN] {member} ({member.id}) joined {member.guild}")
    print(f"👋 {member} joined.")
    if cfg["ENABLE_GREETING"]:
        await greet_new_member(member)


async def greet_new_member(member: discord.Member):
    channel_id = cfg["GREETING_CHANNEL_ID"]
    channel = bot.get_channel(channel_id) if channel_id else member.guild.system_channel
    if not channel:
        log("warning", f"[GREETING] No valid channel for greeting {member} in {member.guild}")
        print(f"❌ [GREETING] No greeting channel configured for {member.guild.name}")
        return

    fallback = f"Welcome {member.mention} to the server! Hope you enjoy your stay!"
    text = fallback
    if cfg["ENABLE_LLM"]:
        prompt = (f"A new member named {member.display_name} ({member.mention}) just joined the server. "
                  "Please write a warm, sincere welcome message!")
        response = await ask_llm(channel, prompt, "", [], GREETING_PROMPT_EXTRA)
        if response:
            text = f"{member.mention} {response}"
        elif not cfg["LLM_FALLBACK_ON_ERROR"]:
            log("warning", f"[GREETING] LLM returned nothing for {member}")
            return

    try:
        await send_llm_text(channel, text)
        log("info", f"[GREETING] Welcomed {member} ({member.id})")
        print(f"👋 [GREETING] Welcomed {member}")
    except discord.HTTPException as e:
        log("error", f"[GREETING] Could not send in {channel_label(channel)}: {e}")
        print(f"❌ [GREETING] Could not send in {channel_label(channel)}: {e}")


@bot.event
async def on_member_remove(member: discord.Member):
    joined_at = recent_joins.pop(member.id, None)
    if not cfg["ENABLE_CHICKEN_OUT"] or joined_at is None:
        return
    elapsed = (discord.utils.utcnow() - joined_at).total_seconds()
    if elapsed > cfg["CHICKEN_OUT_TIMEOUT"]:
        return

    channel = bot.get_channel(cfg["CHICKEN_OUT_CHANNEL_ID"])
    if not channel:
        print(f"❌ Chicken-out channel not found (ID: {cfg['CHICKEN_OUT_CHANNEL_ID']}).")
        return
    try:
        await channel.send(f"{member.mention} chickened out")
        await channel.send(cfg["CHICKENED_OUT_MSG"])
        log("info", f"[CHICKEN-OUT] {member} left after {int(elapsed)}s")
        print(f"🐔 {member} chickened out after {int(elapsed)}s.")
    except discord.Forbidden:
        print("❌ No permission in chicken-out channel.")


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        return  # the check already told the user why
    msg = f"❌ Command error: {error}"
    print(msg)
    log("error", f"[CMD-ERROR] {interaction.user} | {error}")
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception:
        pass


# ============================================================
# PREFIX COMMANDS
# ============================================================

@bot.command(name="hbm")
async def hbm(ctx: commands.Context):
    """Send misc/hbm.png."""
    path = BOT_DIR / "misc" / "hbm.png"
    if not path.exists():
        await ctx.send("❌ `misc/hbm.png` not found.")
        return
    try:
        await ctx.send(file=discord.File(path))
    except discord.Forbidden:
        await ctx.send("❌ I don't have permission to send files here.")


# ============================================================
# SLASH COMMANDS (guild-scoped when GUILD_ID is set)
# ============================================================

def require(flag: str, message: str):
    """Slash-command check: reply ephemerally and stop if a config flag is off."""
    async def predicate(interaction: discord.Interaction) -> bool:
        if cfg[flag]:
            return True
        await interaction.response.send_message(message, ephemeral=True)
        return False
    return app_commands.check(predicate)


admin_only = app_commands.default_permissions(administrator=True)


@bot.tree.command(name="suggest-msg", description="Suggest a message for the bot to use", guild=GUILD)
@app_commands.describe(message="The message to suggest")
async def suggest_msg(interaction: discord.Interaction, message: str):
    await post_suggestion(interaction, message)


@bot.tree.command(name="reload-msgs", description="Reload message lists from disk (admin only)", guild=GUILD)
@admin_only
async def reload_msgs(interaction: discord.Interaction):
    msgs.load()
    sync_media(delay=1)
    await interaction.response.send_message(
        f"✅ Reloaded - Default: {len(msgs.default)}, Mention: {len(msgs.mention)}", ephemeral=True)


@bot.tree.command(name="llm-status", description="Check LLM connection status (admin only)", guild=GUILD)
@admin_only
@require("ENABLE_LLM", "❌ LLM is disabled in config.")
async def llm_status(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    provider, model, key = cfg["LLM_PROVIDER"], cfg["LLM_MODEL"], cfg["LLM_API_KEY"]

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            request, read_models = llm_status_request(session)
            if request is None:
                await interaction.followup.send(f"❓ Unknown provider `{provider}` - cannot test connection.")
                return
            async with request as resp:
                if resp.status != 200:
                    await interaction.followup.send(f"⚠️ {provider} HTTP {resp.status}: `{(await resp.text())[:300]}`")
                    return
                models = read_models(await resp.json()) if read_models else None
    except aiohttp.ClientConnectorError as e:
        await interaction.followup.send(f"❌ Cannot reach `{cfg['LLM_BASE_URL']}`: `{e}`")
        return
    except Exception as e:
        await interaction.followup.send(f"❌ Status check failed: `{e}`")
        return

    lines = [f"**Provider:** {provider} ✅ Connected", f"**Base URL:** `{cfg['LLM_BASE_URL']}`"]
    if models is None:
        lines.append(f"**Model:** `{model}`")
    else:
        found = "✅ found" if any(model in m for m in models) else "⚠️ not in list"
        sample = ", ".join(models[:15]) + ("..." if len(models) > 15 else "")
        lines += [f"**Active model:** `{model}` - {found}", f"**Available models (sample):** `{sample or 'none'}`"]
    if key:
        lines.append(f"**API key:** `...{key[-4:]}`")
    lines.append(f"**Vision:** {'✅ enabled' if cfg['ENABLE_LLM_VISION'] else '❌ disabled'}")
    await interaction.followup.send("\n".join(lines))


# --- Birthdays -------------------------------------------------------

birthday_group = app_commands.Group(name="birthday", description="Birthday announcement commands",
                                    guild_ids=[GUILD.id] if GUILD else None)
birthdays_enabled = require("ENABLE_BIRTHDAYS", "❌ Birthdays are disabled.")


@birthday_group.command(name="set", description="Set your birthday so the bot can announce it")
@app_commands.describe(month="Month number (1-12)", day="Day of the month")
@birthdays_enabled
async def birthday_set(interaction: discord.Interaction, month: int, day: int):
    if not BirthdayStore.is_valid(month, day):
        await interaction.response.send_message(
            f"❌ Invalid date: {month}/{day}. Please use a real calendar date.", ephemeral=True)
        return
    birthdays.set(interaction.user.id, month, day)
    await interaction.response.send_message(
        f"🎂 Your birthday has been set to **{MONTHS[month]} {day}**!", ephemeral=True)
    log("info", f"[BIRTHDAY-SET] {interaction.user} ({interaction.user.id}) set birthday to {month}/{day}")


@birthday_group.command(name="remove", description="Remove your birthday from the bot")
@birthdays_enabled
async def birthday_remove(interaction: discord.Interaction):
    if birthdays.remove(interaction.user.id):
        await interaction.response.send_message("✅ Your birthday has been removed.", ephemeral=True)
        log("info", f"[BIRTHDAY-REMOVE] {interaction.user} ({interaction.user.id}) removed birthday")
    else:
        await interaction.response.send_message("ℹ️ You didn't have a birthday set.", ephemeral=True)


@birthday_group.command(name="check", description="See your currently saved birthday")
@birthdays_enabled
async def birthday_check(interaction: discord.Interaction):
    bd = birthdays.get(interaction.user.id)
    text = (f"🎂 Your birthday is set to **{MONTHS[bd['month']]} {bd['day']}**." if bd
            else "ℹ️ You have no birthday set. Use `/birthday set` to add one!")
    await interaction.response.send_message(text, ephemeral=True)


@birthday_group.command(name="list", description="List all registered birthdays (admin only)")
@admin_only
@birthdays_enabled
async def birthday_list(interaction: discord.Interaction):
    if not birthdays.data:
        await interaction.response.send_message("📭 No birthdays registered yet.", ephemeral=True)
        return

    entries = sorted(birthdays.data.items(), key=lambda item: (item[1]["month"], item[1]["day"]))
    chunks = [f"🎂 **Registered Birthdays ({len(entries)}):**\n"]
    for uid, bd in entries:
        member = interaction.guild.get_member(int(uid)) if interaction.guild else None
        line = f"**{member.display_name if member else f'Unknown ({uid})'}** - {MONTHS[bd['month']]} {bd['day']}\n"
        if len(chunks[-1]) + len(line) > 1900:
            chunks.append("")
        chunks[-1] += line

    await interaction.response.send_message(chunks[0], ephemeral=True)
    for chunk in chunks[1:]:
        await interaction.followup.send(chunk, ephemeral=True)


@birthday_group.command(name="announce-test", description="Trigger a test birthday announcement for a user (admin only)")
@app_commands.describe(member="The member to announce (defaults to yourself)")
@admin_only
@birthdays_enabled
async def birthday_announce_test(interaction: discord.Interaction, member: discord.Member | None = None):
    target = member or interaction.user
    channel = bot.get_channel(cfg["BIRTHDAY_CHANNEL_ID"])
    if not channel:
        await interaction.response.send_message(
            f"❌ Birthday channel not found (ID: `{cfg['BIRTHDAY_CHANNEL_ID']}`). "
            "Set `BIRTHDAY_CHANNEL_ID` in config.txt.", ephemeral=True)
        return
    try:
        await announce_birthday(channel, target)
        await interaction.response.send_message(
            f"✅ Test announcement sent for {target.mention} in <#{channel.id}>.", ephemeral=True)
        log("info", f"[BIRTHDAY-TEST] {interaction.user} triggered test for {target} ({target.id})")
    except discord.Forbidden:
        await interaction.response.send_message(f"❌ No permission to send in <#{channel.id}>.", ephemeral=True)


@birthday_group.command(name="remove-user", description="Remove another user's birthday (admin only)")
@app_commands.describe(member="The member whose birthday to remove")
@admin_only
@birthdays_enabled
async def birthday_remove_user(interaction: discord.Interaction, member: discord.Member):
    if birthdays.remove(member.id):
        await interaction.response.send_message(f"✅ Removed birthday for {member.mention}.", ephemeral=True)
        log("info", f"[BIRTHDAY-REMOVE-ADMIN] {interaction.user} removed birthday for {member} ({member.id})")
    else:
        await interaction.response.send_message(f"ℹ️ {member.mention} had no birthday set.", ephemeral=True)


bot.tree.add_command(birthday_group)


# --- Memory ----------------------------------------------------------

memory_enabled = require("ENABLE_MEMORY", "❌ Memory is disabled.")


@bot.tree.command(name="my-memory", description="See what Bruh remembers about you", guild=GUILD)
@memory_enabled
async def my_memory(interaction: discord.Interaction):
    notes = memory.about({interaction.user.id})
    lines = [f"• {note['text']} *({note['kind']}, fades <t:{int(note['until'])}:R>)*" for note in notes]
    if interaction.user.id in memory.opted_out:
        lines = ["🧠 Bruh doesn't remember you. Use `/forget-me` to change that."]
    await interaction.response.send_message(clip("\n".join(lines) or "🧠 Nothing yet."), ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="forget-me", description="Delete what Bruh remembers about you and stop it (or allow it again)",
                  guild=GUILD)
@memory_enabled
async def forget_me(interaction: discord.Interaction):
    forgotten = memory.forget(interaction.user.id)
    log("info", f"[MEMORY] {interaction.user} ({interaction.user.id}) opted_out={forgotten}")
    await interaction.response.send_message(
        "🧠 Everything about you is deleted and Bruh won't remember you anymore. Run it again to undo." if forgotten
        else "🧠 Bruh can remember you again.", ephemeral=True)


# --- Voice -----------------------------------------------------------

voice_enabled = require("ENABLE_VOICE", "❌ Voice is disabled. Set `ENABLE_VOICE=true` in config.txt.")


@bot.tree.command(name="voice-status", description="Show voice manager status: connection, sounds, config (admin only)",
                  guild=GUILD)
@admin_only
@voice_enabled
async def voice_status(interaction: discord.Interaction):
    await interaction.response.send_message(embed=voice_manager.status_embed(), ephemeral=True)


@bot.tree.command(name="voice-disconnect", description="Force-disconnect the bot from voice in this server (admin only)",
                  guild=GUILD)
@admin_only
@voice_enabled
async def voice_disconnect(interaction: discord.Interaction):
    if interaction.guild and await voice_manager.disconnect(interaction.guild.id, reason=f"forced by {interaction.user}"):
        await interaction.response.send_message("✅ Disconnected from voice.", ephemeral=True)
    else:
        await interaction.response.send_message("ℹ️ Bot is not currently in a voice channel.", ephemeral=True)


@bot.tree.command(name="voice-join", description="Make Bruh join your voice channel (admin only)", guild=GUILD)
@admin_only
@voice_enabled
async def voice_join(interaction: discord.Interaction):
    state = getattr(interaction.user, "voice", None)
    if not state or not state.channel:
        await interaction.response.send_message("ℹ️ Join a voice channel first.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    ok = await voice_manager.join(state.channel, "invited", state.channel)
    await interaction.followup.send("✅ Joined." if ok else "❌ Could not connect (see console).", ephemeral=True)


@bot.tree.command(name="voice-say", description="Make Bruh say something in voice (admin only)", guild=GUILD)
@app_commands.describe(text="What to say")
@admin_only
@voice_enabled
async def voice_say(interaction: discord.Interaction, text: str):
    session = voice_manager.sessions.get(interaction.guild_id) if interaction.guild_id else None
    if not session:
        await interaction.response.send_message(
            "ℹ️ Bruh is not listening in a voice channel here (needs ENABLE_VOICE_LISTEN=true and /voice-join).",
            ephemeral=True)
        return
    await interaction.response.send_message("🗣️ Okay.", ephemeral=True)
    await session.say(text)


@bot.tree.command(name="voice-ignore-me", description="Stop (or start again) letting Bruh hear you in voice",
                  guild=GUILD)
@voice_enabled
async def voice_ignore_me(interaction: discord.Interaction):
    ignored = voice_manager.toggle_ignore(interaction.user.id)
    log("info", f"[VOICE-IGNORE] {interaction.user} ({interaction.user.id}) ignored={ignored}")
    await interaction.response.send_message(
        "🙉 Bruh no longer hears you in voice. Run it again to undo." if ignored
        else "👂 Bruh can hear you in voice again.", ephemeral=True)


# --- Crowdin ---------------------------------------------------------

crowdin_sync_lock = asyncio.Lock()


def crowdin_guilds() -> list[discord.Guild]:
    if GUILD:
        guild = bot.get_guild(GUILD.id)
        return [guild] if guild else []
    return list(bot.guilds)


async def apply_crowdin_roles(member: discord.Member, words: int, remove_all: bool = False):
    """Give the tier roles earned with `words` and take away the ones no longer earned."""
    tier_roles = {role_id for _, role_id in ROLE_TIERS}
    wanted = set() if remove_all else earned_role_ids(words)
    have = {role.id for role in member.roles} & tier_roles
    add = [r for r in map(member.guild.get_role, wanted - have) if r]
    remove = [r for r in map(member.guild.get_role, have - wanted) if r]
    try:
        if add:
            await member.add_roles(*add, reason=f"Crowdin: {words} words translated")
        if remove:
            await member.remove_roles(*remove, reason="Crowdin: tier no longer earned or account unlinked")
    except discord.Forbidden:
        print(f"❌ Crowdin: missing permission to manage roles for {member} in {member.guild}. "
              "The bot's role must be above the tier roles.")
        return
    if add or remove:
        log("info", f"[CROWDIN-ROLES] {member} ({member.id}) | {words} words | "
                    f"+{[r.name for r in add]} -{[r.name for r in remove]}")
    if add and not remove_all:
        await announce_crowdin_roles(member, words, add)


async def announce_crowdin_roles(member: discord.Member, words: int, roles: list[discord.Role]):
    channel = bot.get_channel(cfg["CROWDIN_ANNOUNCE_CHANNEL_ID"]) if cfg["CROWDIN_ANNOUNCE_CHANNEL_ID"] else None
    if not channel:
        return
    for role in roles:
        text = cfg["CROWDIN_ANNOUNCE_MESSAGE"].format(
            mention=member.mention, name=member.display_name, words=f"{words:,}", role=role.name)
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions(users=[member], roles=False))
        except discord.HTTPException as e:
            print(f"❌ Crowdin announce failed in {channel_label(channel)}: {e}")


async def sync_crowdin_roles(only: list[int] | None = None) -> int:
    """Fetch word counts for linked accounts (all, or just the Discord ids in `only`) and update roles."""
    async with crowdin_sync_lock:
        targets = {int(uid): link for uid, link in crowdin_links.data.items() if only is None or int(uid) in only}
        if not targets:
            return 0
        words = await crowdin.translated_words(sorted({link["crowdin_id"] for link in targets.values()}))
        for link in targets.values():
            link["words"] = words.get(link["crowdin_id"], 0)
        crowdin_links.save()

        for guild in crowdin_guilds():
            for discord_id, link in targets.items():
                member = guild.get_member(discord_id)
                if member:
                    await apply_crowdin_roles(member, link["words"])
        return len(targets)


async def remove_crowdin_roles(user_id: int):
    for guild in crowdin_guilds():
        member = guild.get_member(user_id)
        if member:
            await apply_crowdin_roles(member, 0, remove_all=True)


class CrowdinVerifyView(discord.ui.View):
    """Shown with the code: a link to the discussion and an 'I've posted it' button."""

    def __init__(self, user_id: int):
        super().__init__(timeout=cfg["CROWDIN_CODE_TTL_MINUTES"] * 60)
        self.user_id = user_id
        self.add_item(discord.ui.Button(label="Open discussion", style=discord.ButtonStyle.link,
                                        url=cfg["CROWDIN_DISCUSSION_URL"]))

    @discord.ui.button(label="I've posted it", style=discord.ButtonStyle.green, emoji="✅")
    async def check(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()  # keeps the original message editable below
        try:
            ok, message = await crowdin_verify(self.user_id)
        except Exception as e:
            log("error", f"[CROWDIN-LINK] Verify failed for {interaction.user}: {e}")
            await interaction.followup.send("❌ Couldn't reach Crowdin. Try again in a bit.", ephemeral=True)
            return
        if ok:
            button.disabled = True
            self.stop()
            await interaction.edit_original_response(view=self)
            try:
                await sync_crowdin_roles(only=[self.user_id])
                words = crowdin_links.get(self.user_id)["words"]
                message += f"\n📊 You've translated **{words:,}** words so far."
            except Exception as e:
                log("warning", f"[CROWDIN-LINK] Initial sync failed for {interaction.user}: {e}")
                message += "\nYour roles will be updated at the next sync."
        await interaction.followup.send(message, ephemeral=True)


crowdin_group = app_commands.Group(name="crowdin", description="Link your Crowdin account and earn translator roles",
                                   guild_ids=[GUILD.id] if GUILD else None)
crowdin_enabled = require("ENABLE_CROWDIN", "❌ Crowdin integration is disabled.")


def crowdin_tiers_text() -> str:
    return "\n".join(f"• **{words:,}** words → <@&{role_id}>" for words, role_id in ROLE_TIERS)


@crowdin_group.command(name="link", description="Link your Crowdin account to your Discord account")
@crowdin_enabled
async def crowdin_link(interaction: discord.Interaction):
    existing = crowdin_links.get(interaction.user.id)
    if existing:
        await interaction.response.send_message(
            f"ℹ️ You're already linked to **{existing['username']}**. Use `/crowdin unlink` first to switch.",
            ephemeral=True)
        return
    pending = crowdin_links.code_for(interaction.user.id)
    embed = discord.Embed(
        title="Link your Crowdin account", color=discord.Color.green(),
        description=(f"1. Open the [verification discussion]({cfg['CROWDIN_DISCUSSION_URL']}) on Crowdin.\n"
                     f"2. Post this code as a reply:\n```\n{pending.code}\n```\n"
                     "3. Click **I've posted it** below.\n\n"
                     f"The code expires <t:{int(pending.expires)}:R>."))
    embed.add_field(name="Roles you can earn", value=crowdin_tiers_text() or "none configured", inline=False)
    await interaction.response.send_message(embed=embed, view=CrowdinVerifyView(interaction.user.id), ephemeral=True)


@crowdin_group.command(name="unlink", description="Unlink your Crowdin account (removes translator roles)")
@crowdin_enabled
async def crowdin_unlink(interaction: discord.Interaction):
    link = crowdin_links.unlink(interaction.user.id)
    if not link:
        await interaction.response.send_message("ℹ️ You don't have a Crowdin account linked.", ephemeral=True)
        return
    await interaction.response.send_message(f"✅ Unlinked from **{link['username']}**.", ephemeral=True)
    await remove_crowdin_roles(interaction.user.id)
    log("info", f"[CROWDIN-UNLINK] {interaction.user} ({interaction.user.id}) unlinked {link['username']}")


@crowdin_group.command(name="stats", description="Show translated words and the next role for you or someone else")
@app_commands.describe(member="Whose stats to show (defaults to you)")
@crowdin_enabled
async def crowdin_stats(interaction: discord.Interaction, member: discord.Member | None = None):
    target = member or interaction.user
    link = crowdin_links.get(target.id)
    if not link:
        whose = "You don't" if target == interaction.user else f"{target.mention} doesn't"
        await interaction.response.send_message(f"ℹ️ {whose} have a Crowdin account linked.", ephemeral=True)
        return
    words = link["words"]
    lines = [f"**Crowdin:** {link['username']}", f"**Words translated:** {words:,}"]
    upcoming = next_tier(words)
    if upcoming:
        lines.append(f"**Next role:** <@&{upcoming[1]}> in {upcoming[0] - words:,} words")
    else:
        lines.append("**All roles earned!**")
    lines.append(f"-# Counts refresh every {cfg['CROWDIN_SYNC_INTERVAL_MINUTES']} min.")
    await interaction.response.send_message("\n".join(lines), ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())


@crowdin_group.command(name="sync", description="Refresh Crowdin word counts and roles now (admin only)")
@admin_only
@crowdin_enabled
async def crowdin_sync(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        count = await sync_crowdin_roles()
        await interaction.followup.send(f"✅ Synced {count} linked member(s).", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Crowdin sync failed: `{e}`", ephemeral=True)


@crowdin_group.command(name="unlink-user", description="Unlink another member's Crowdin account (admin only)")
@app_commands.describe(member="The member to unlink")
@admin_only
@crowdin_enabled
async def crowdin_unlink_user(interaction: discord.Interaction, member: discord.Member):
    link = crowdin_links.unlink(member.id)
    if not link:
        await interaction.response.send_message(f"ℹ️ {member.mention} has no Crowdin account linked.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"✅ Unlinked {member.mention} from **{link['username']}**.", ephemeral=True)
    await remove_crowdin_roles(member.id)
    log("info", f"[CROWDIN-UNLINK-ADMIN] {interaction.user} unlinked {member} ({member.id})")


bot.tree.add_command(crowdin_group)


# --- Images ----------------------------------------------------------

@bot.tree.command(name="demotivator", description="Turn an image into a demotivational poster", guild=GUILD)
@app_commands.describe(image="The image to use as the poster photo", title="Big title text (e.g. FAILURE)",
                       subtitle="Optional smaller caption below the title")
async def demotivator(interaction: discord.Interaction, image: discord.Attachment, title: str, subtitle: str = ""):
    if not (image.content_type or "").startswith("image/"):
        await interaction.response.send_message("❌ That attachment doesn't look like an image.", ephemeral=True)
        return
    await interaction.response.defer()
    try:
        photo = Image.open(io.BytesIO(await image.read()))
        poster = await asyncio.to_thread(build_demotivator, photo, title, subtitle)
        await interaction.followup.send(file=discord.File(io.BytesIO(poster), filename="demotivator.png"))
        log("info", f"[DEMOTIVATOR] {interaction.user} | title={title!r} | sub={subtitle!r}")
    except Exception as e:
        log("error", f"[DEMOTIVATOR] {e}")
        await interaction.followup.send("❌ Something broke while making the poster.")


# ============================================================
# CONTEXT MENU COMMANDS (global)
# ============================================================

@bot.tree.context_menu(name="Suggest message")
async def suggest_message_ctx(interaction: discord.Interaction, message: discord.Message):
    if not message.content:
        await interaction.response.send_message("❌ Message has no text content.", ephemeral=True)
        return
    await post_suggestion(interaction, message.content, message.author, message.jump_url)


class RemoveQuoteButton(discord.ui.DynamicItem[discord.ui.Button],
                        template=r"quote:remove:(?P<author>\d+):(?P<invoker>\d+)"):
    """'Remove my Quote' button. Survives restarts: the allowed user IDs live in the custom_id."""

    def __init__(self, author_id: int, invoker_id: int):
        super().__init__(discord.ui.Button(
            label="Remove my Quote", style=discord.ButtonStyle.secondary, emoji="🗑️",
            custom_id=f"quote:remove:{author_id}:{invoker_id}"))
        self.allowed = {author_id, invoker_id}

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(int(match["author"]), int(match["invoker"]))

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id not in self.allowed and not interaction.permissions.manage_messages:
            await interaction.response.send_message(
                "❌ Only the quoted person or whoever made the quote can remove it.", ephemeral=True)
            return
        await interaction.response.defer()
        await interaction.delete_original_response()


@bot.tree.context_menu(name="Make it a Quote")
async def make_it_a_quote(interaction: discord.Interaction, message: discord.Message):
    text = message.clean_content.strip()
    if not text:
        await interaction.response.send_message("❌ Message has no text to quote.", ephemeral=True)
        return
    await interaction.response.defer()

    author = message.author
    try:
        avatar = Image.open(io.BytesIO(await author.display_avatar.with_size(512).read()))
        card = await asyncio.to_thread(build_quote, avatar, text, author.display_name, author.name, bot.user.name)
    except Exception as e:
        log("error", f"[QUOTE] {e}")
        await interaction.followup.send("❌ Something broke while making the quote.")
        return

    view = discord.ui.View(timeout=None)
    view.add_item(RemoveQuoteButton(author.id, interaction.user.id))
    await interaction.followup.send(
        f"[Jump to original message]({message.jump_url})",
        file=discord.File(io.BytesIO(card), filename="quote.png"),
        view=view,
    )
    log("info", f"[QUOTE] {interaction.user} quoted {author}: {text!r}")


# ============================================================
# ENTRY POINT
# ============================================================

def print_startup_summary():
    on = lambda flag, detail="": f"✅ {detail}".rstrip() if flag else "❌ disabled"
    llm = f"{cfg['LLM_PROVIDER']} / {cfg['LLM_MODEL']} @ {cfg['LLM_BASE_URL']}"
    if cfg["LLM_PERCENTAGE"]:
        llm += f" | answers {cfg['LLM_PERCENTAGE_VALUE']}%"
    rows = {
        "Prefix": cfg["COMMAND_PREFIX"],
        "Guild ID": cfg["GUILD_ID"] or "not set (all commands global)",
        "Random messages": on(cfg["ENABLE_RANDOM_MESSAGES"], f"1 in {cfg['RANDOM_MESSAGE_CHANCE']}"),
        "Mention responses": on(cfg["ENABLE_MENTION_RESPONSES"]),
        "Attention window": on(cfg["ENABLE_ATTENTION_WINDOW"],
                               f"{cfg['ATTENTION_WINDOW_SECONDS']}s | debounce {cfg['LLM_DEBOUNCE_SECONDS']}s"),
        "Auto-thread": on(cfg["ENABLE_AUTO_THREAD"]),
        "Chicken out": on(cfg["ENABLE_CHICKEN_OUT"], f"{cfg['CHICKEN_OUT_TIMEOUT']}s"),
        "Honeypot": on(cfg["ENABLE_HONEYPOT"] and cfg["HONEYPOT_CHANNEL_ID"], f"channel {cfg['HONEYPOT_CHANNEL_ID']}"),
        "Suggestions": on(cfg["ENABLE_SUGGESTIONS"]),
        "Greeting": on(cfg["ENABLE_GREETING"], f"channel {cfg['GREETING_CHANNEL_ID'] or 'system'}"),
        "LLM": on(cfg["ENABLE_LLM"], llm),
        "Vision": on(cfg["ENABLE_LLM_VISION"], f"max {cfg['LLM_VISION_MAX_MB']} MB/image"),
        "Context messages": f"{cfg['LLM_CONTEXT_MESSAGES']} | max age {cfg['LLM_CONTEXT_MAX_AGE_HOURS'] or 'any'} h",
        "Messages per answer": f"up to {max(1, cfg['LLM_MAX_MESSAGES'])}",
        "On LLM failure": (f"retry for {cfg['LLM_RETRY_MAX_MINUTES'] or 'unlimited'} min"
                           if cfg["LLM_RETRY_UNTIL_SUCCESS"] else on(cfg["LLM_FALLBACK_ON_ERROR"], "fallback message")),
        "Server emojis": on(cfg["ENABLE_LLM_EMOJIS"], f"up to {cfg['LLM_EMOJI_LIMIT']} per request"),
        "Gifs and stickers": on(cfg["ENABLE_LLM_MEDIA"], f"cooldown {cfg['LLM_MEDIA_COOLDOWN']}s"),
        "Media library": (f"{len(media_book.data)} items, "
                          f"{sum(bool(e['desc']) for e in media_book.data.values())} described"),
        "Logging": on(cfg["ENABLE_LOGGING"], f"{cfg['LOG_DIR']}/{cfg['LOG_FILE']}"),
        "Shitpost": on(cfg["ENABLE_SHITPOST"],
                       f"every {cfg['SHITPOST_INTERVAL_MINUTES']} min - channel {cfg['SHITPOST_CHANNEL_ID']}"),
        "Dead chat": on(cfg["ENABLE_DEAD_CHAT"],
                        f"{len(parse_id_list(cfg['DEAD_CHAT_CHANNEL_IDS']))} channel(s) | after "
                        f"{cfg['DEAD_CHAT_QUIET_HOURS']} h, up to {cfg['DEAD_CHAT_MAX_DAYS']} days"),
        "Joins in": on(cfg["ENABLE_JOIN_IN"],
                       f"{len(parse_id_list(cfg['JOIN_IN_CHANNEL_IDS']))} channel(s) | up to "
                       f"{cfg['JOIN_IN_MAX_PER_DAY']} a day"),
        "Memory": on(cfg["ENABLE_MEMORY"], f"{len(memory.notes)} notes | grudges {cfg['MEMORY_GRUDGE_HOURS']} h, "
                                           f"facts {cfg['MEMORY_FACT_DAYS']} days"),
        "Sleep": on(cfg["ENABLE_SLEEP"], f"{cfg['SLEEP_HOURS'] or 'no'} UTC | naps {cfg['SLEEP_NAP_CHANCE']}%"),
        "Heartbeat": on(cfg["HEARTBEAT_URL"], f"every {cfg['HEARTBEAT_INTERVAL_SECONDS']}s → {cfg['HEARTBEAT_URL']}"),
        "Birthdays": on(cfg["ENABLE_BIRTHDAYS"],
                        f"channel {cfg['BIRTHDAY_CHANNEL_ID']} | {cfg['BIRTHDAY_CHECK_HOUR']}:00 UTC | "
                        f"{len(birthdays.data)} registered"),
        "Crowdin": on(cfg["ENABLE_CROWDIN"],
                      f"project {cfg['CROWDIN_PROJECT_ID']} | {len(ROLE_TIERS)} tier(s) | "
                      f"sync every {cfg['CROWDIN_SYNC_INTERVAL_MINUTES']} min | "
                      f"{len(crowdin_links.data)} linked"),
        "Voice": on(cfg["ENABLE_VOICE"],
                    f"interval {cfg['VOICE_SOUND_INTERVAL_BASE']}±{cfg['VOICE_SOUND_INTERVAL_VARIANCE']}s | "
                    f"alone-timeout {cfg['VOICE_ALONE_DISCONNECT_SECONDS']}s"),
        "Voice random join": on(cfg["ENABLE_VOICE"] and cfg["ENABLE_VOICE_SPONTANEOUS"],
                                f"every {cfg['VOICE_SPONTANEOUS_CHECK_INTERVAL']}s | "
                                f"{cfg['VOICE_SPONTANEOUS_JOIN_CHANCE']}% | stay "
                                f"{cfg['VOICE_SPONTANEOUS_MIN_STAY']}-{cfg['VOICE_SPONTANEOUS_MAX_STAY']}s"),
    }
    print("🚀 Starting Bruh Bot...")
    for name, value in rows.items():
        print(f"   {name:<18}: {value}")


if __name__ == "__main__":
    print_startup_summary()
    try:
        bot.run(cfg["TOKEN"])
    except discord.LoginFailure:
        print("❌ Login failed - check your TOKEN in config.txt.")
    except KeyboardInterrupt:
        print("\n👋 Bot stopped.")
    except Exception as e:
        print(f"❌ Unexpected error: {e}")
        traceback.print_exc()
