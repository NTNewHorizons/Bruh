"""LLM providers, chat-history building and image (vision) download."""
import asyncio
import base64
import random
import re
import time
from datetime import timedelta
from typing import Callable

import aiohttp
import discord

from .config import OPENAI_COMPATIBLE, cfg, log
from .voice_brain import PASS_WORD

def resolve_mentions(content: str, guild: discord.Guild | None) -> str:
    """Turn raw Discord markup (<@id>, <@&id>, <#id>, <:emoji:id>) into what people see on screen."""
    content = re.sub(r"<a?(:\w+:)\d+>", r"\1", content)
    if guild is None:
        return content

    def replace(match: re.Match) -> str:
        kind, target_id = match.group(1), int(match.group(2))
        if kind == "#":
            channel = guild.get_channel_or_thread(target_id)
            return f"#{channel.name}" if channel else match.group(0)
        target = guild.get_role(target_id) if kind == "@&" else guild.get_member(target_id)
        return f"@{getattr(target, 'display_name', target.name)}" if target else match.group(0)

    return re.sub(r"<(@&|@!?|#)(\d+)>", replace, content)


Images = list[tuple[str, str]]  # [(base64_data, mime_type)]

# How the bot is called in chat, for removing "Bruh: " from the start of replies.
bot_names = {"Bruh"}


def last_user_message(messages: list[dict]) -> dict:
    return next(m for m in reversed(messages) if m["role"] == "user")


def merge_turns(history: list[dict]) -> list[dict]:
    """Join neighbouring messages of the same role: many models only accept user/assistant/user/..."""
    turns = []
    for m in history:
        content = f"{m['name']}: {m['content']}" if m.get("name") else m["content"]
        if turns and turns[-1]["role"] == m["role"]:
            turns[-1]["content"] += f"\n{content}"
        elif turns or m["role"] == "user":  # a chat can't start with the assistant
            turns.append({"role": m["role"], "content": content})
    return turns


CHAT_RULES = """HOW THE CHAT WORKS:
- Other people's lines look like "Name: text". Lines without a name are what you said earlier.
- What is new comes at the end, under NEW. Everything before it is background: use it if it matters, don't recap it.
- Don't say the same thing you already said earlier, and don't copy the mood of your old messages: every chat starts fresh.
- If you say that you leave, you are gone for real: you stop reading until somebody pings you. Say it only if you mean it.
- Write only your own words: no name in front, no time or date, no quotes around it, no lines for other people."""

MULTI_MESSAGE_RULES = """- Every line you write is sent as a separate Discord message. Usually write one line. When a person would \
hit enter in the middle of a thought, write two or three very short lines instead."""


def is_pass(reply: str, any_case: bool = False) -> bool:
    """`any_case`: he was offered to pass, so "pass" is not a message (small models type it in lowercase)."""
    return bool(re.search(rf"^\W*{PASS_WORD}\W*$", reply, re.M | (re.I if any_case else 0)))


_RUSSIAN_CHANNEL_RE = re.compile(r"(?<![a-z])(?:russian|rus|ru)(?![a-z])|русск", re.I)
_NOT_WORDS_RE = re.compile(r"<[^>\s]+>|https?://\S+")  # mentions, emojis, links


def is_russian_channel(channel) -> bool:
    """By its name, like #russian-off-topic. Threads belong to their channel."""
    places = (channel, getattr(channel, "parent", None))
    return any(_RUSSIAN_CHANNEL_RE.search(getattr(place, "name", None) or "") for place in places)


def guess_language(text: str) -> str:
    """'' if there are no words in it."""
    text = _NOT_WORDS_RE.sub("", text)
    latin, cyrillic = re.findall(r"[a-z]", text, re.I), re.findall(r"[а-яёіїєґ]", text, re.I)
    if not latin and not cyrillic:
        return ""
    # Small models drift into the language of the chat around the message, so the wrong one is named too.
    if len(latin) > len(cyrillic):
        return "in the language they used, not in Russian"
    return "in the language they used, not in English" if re.search(r"[іїєґ]", text, re.I) else "in Russian, not in English"


def language_note(said: list[str], history: list[dict] = (), channel=None) -> str:
    """`said`: only what people typed. The notes around it (replies, images) are English and would count as words."""
    if is_russian_channel(channel):
        return "in Russian, not in English"
    languages = {language for text in said if (language := guess_language(text))}
    if len(languages) > 1:
        return "in the language of the message you answer"
    if languages:
        return languages.pop()
    # Only an image or an emoji: go on in the language of the chat
    earlier = (guess_language(entry.get("said", "")) for entry in reversed(history))
    return next(filter(None, earlier), "in the language they used")


LENGTH_NOTE = "Like a person typing in chat: usually under 12 words, more only to explain something."


def build_messages(prompt: str, user_identity: str, history: list[dict],
                   extra_system_prompt: str, channel_name: str, language: str = "") -> list[dict]:
    """`user_identity` is who wrote `prompt`; empty means it is an instruction, not somebody's message.
    `language`: a language_note(), by default guessed from the prompt."""
    system = [cfg["LLM_SYSTEM_PROMPT"], CHAT_RULES]
    # What changes between requests goes last, so providers can cache the part before it.
    if extra_system_prompt:
        system.append(extra_system_prompt)
    if channel_name:
        system.append(f"You are in the Discord channel #{channel_name}. Several people talk there.")

    if user_identity:
        # Small models follow the end of the prompt best, so the key rules are repeated there.
        prompt = (f"NEW MESSAGE:\n{user_identity}: {prompt}\n\n"
                  f"(Answer {user_identity} with only the text of your message, {language or language_note([prompt])}. {LENGTH_NOTE})")
    elif language and language not in prompt:
        prompt += f"\n\n(Write it {language}.)"
    turns = merge_turns(history)
    if turns and turns[-1]["role"] == "user":
        turns[-1]["content"] += f"\n\n{prompt}"
    else:
        turns.append({"role": "user", "content": prompt})
    return [{"role": "system", "content": "\n\n".join(system)}, *turns]


REACT_RULE = """- You can also react to the message you answer, instead of words or with them: write [REACT:💀], or \
[REACT:name] for a server emoji. Normal emojis are fine here. Good when there is nothing to say."""


def reading_prompt(lines: list[tuple[str, str]], own_share: int, language: str, uninvited: bool = False) -> str:
    """The (name, text) messages Bruh reads along without being tagged, and his choice to answer or not.
    `own_share`: how many of the last 10 messages are his. `uninvited`: he only looked into the channel."""
    many = len(lines) > 1
    listed = "\n".join(f"{n}. {name}: {text}" if many else f"{name}: {text}" for n, (name, text) in enumerate(lines, 1))
    if uninvited:
        choice = (
            "(You are not part of this conversation, you just looked into the channel. Decide like a person would:\n"
            f"- Write only {PASS_WORD} to go away again. Do that when it is sad, serious, private, or you have nothing fun or "
            "useful to add.\n"
            "- Write only STAY to say nothing and keep reading for a while.\n"
            "- Or butt in: say something short about what they are talking about right now, as if you walked into the room.\n")
    else:
        choice = (
            "(Nobody tagged you, you are reading along. Decide if you say something:\n"
            f"- Write only {PASS_WORD} to stay silent. Do that when people talk to each other and don't need you, when it is "
            "just a remark, or when you have nothing good to add. Most of the time this is the right choice.\n"
            "- Write a message if somebody talks to you or about you, goes on with your conversation, asks everybody "
            "something you can answer, or you have a really good line. You can answer anybody, not only the people "
            "you already talked to.\n"
            "- Only if they want you out of their conversation and you agree to go: write [LEAVE], alone or after a short "
            "message.\n"
            + (f"You wrote {own_share} of the last 10 messages already, so {PASS_WORD} unless they are talking to you.\n"
               if own_share >= 4 else ""))
    return (
        f"NEW MESSAGE{'S' if many else ''}:\n{listed}\n\n{choice}"
        + ("Start with [TO:number] of the message you answer, like [TO:2], then only the text of your message, "
           if many else "Your message is only its text, ")
        + f"{language}. {LENGTH_NOTE})")


def take_tag(reply: str, name: str) -> tuple[str, str | None]:
    """Cut the [NAME:value] tags out of a reply: (the rest, the first value or None)."""
    pattern = rf"[ \t]*\[\s*{name}\b\s*:?\s*([^\]\n]*)\]"
    match = re.search(pattern, reply, re.I)
    return (re.sub(pattern, "", reply, flags=re.I).strip(), match.group(1).strip()) if match else (reply, None)


_QUESTION_RE = re.compile(
    r"\?|\b(?:who|what|why|how|when|where|which|can|could|do|does|did|is|are|will|would|help|tell|explain|give|send"
    r"|кто|что|чо|че|чё|почему|зачем|как|какой|какая|когда|где|сколько|можешь|можно|помоги|скажи|объясни|дай|скинь)\b", re.I)


def needs_answer(text: str) -> bool:
    """Would silence look like the bot is broken? "lol" and "ok" can be left alone, a question can't."""
    return len(text.split()) > 6 or bool(_QUESTION_RE.search(text))


_GO_AWAY_RE = re.compile(
    r"(?<!don't )(?<!dont )(?<!не )\b(?:go away|get lost|get out(?! of (?!here))|leave us|leave me alone|shut up|stfu|shush|be quiet"
    r"|stop (?:interrupting|talking)|butt out|nobody asked|not (?:talking )?to you|уйди|уходи|свали|отстань|отвали|не лезь"
    r"|не мешай|не встревай|помолчи|замолчи|заткнись|тебя не спрашивали|не с тобой)\b", re.I)
_ADVICE_RE = re.compile(r"\b(?:how|make|makes|как|чтобы)\b", re.I)


def wants_him_gone(text: str) -> bool:
    """"shut up", but not "how do I make the radiation go away"."""
    return bool(_GO_AWAY_RE.search(text)) and not _ADVICE_RE.search(text)


_END = r"(?=(?:\s+(?:now|then|guys|bro|man|lol|bye|rn|here|again|отсюда|пока|все|всё))*\s*(?:[^\w\s?]|$))"
_LEAVES_RE = re.compile(
    r"(?<!think )(?<!if )\b(?:i['’]?m|i am|imma|ima|i['’]?ll|i will)\s+(?:(?:just|really|actually|officially|gonna|going to|about to)\s+)*"
    r"(?:leaving(?!\s+(?:it|that|those|them|my|your|on|tomorrow|the (?!chat|channel|server|conversation))\b)"
    rf"|(?:leave|out|outta here|out of here|off|gone|dipping|going to (?:bed|sleep)|off to (?:bed|sleep)){_END})"
    r"|^\W*(?:ok|okay|fine|alright|aight)\W+leaving\b|\bleaving now\b"
    r"|(?<!не )\b(?:ухожу|сваливаю|ливаю)\b(?! от)"
    rf"|(?<!\w)я\s+(?:пош[её]л|уш[её]л|свалил|спать|пош[её]л спать){_END}|\bпойду спать\b", re.I | re.M)


def says_he_leaves(reply: str) -> bool:
    """Bruh says he is going, with or without the [LEAVE] tag (small models forget it)."""
    return bool(_LEAVES_RE.search(reply))


def split_target(reply: str, count: int) -> tuple[str, int]:
    """Take the [TO:number] tag out of a reply: (the rest, index of the message it answers, by default the last)."""
    match = (re.search(r"\[\s*TO\s*:?\s*#?(\d+)[^\]]*\]|^\W*TO\s*:\s*#?(\d+)\W*", reply, re.I)
             or (re.match(r"\s*#?(\d{1,2})[.:)]\s+(?=\S)", reply) if count > 1 else None))
    if not match:
        return reply, count - 1
    number = int(next(group for group in match.groups() if group))
    rest = (reply[:match.start()] + reply[match.end():]).strip()
    return rest, number - 1 if 1 <= number <= count else count - 1


# ============================================================
# CLEANING UP REPLIES
# ============================================================

_CLOCK = r"\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?(?:\s*(?:utc|gmt|z)\b)?"
_DATE = r"\d{1,4}[./-]\d{1,2}[./-]\d{1,4}"
_AGO = r"\d+\s*(?:s|sec|seconds?|m|min|minutes?|h|hours?)\s+ago(?:,\s*voice)?"
_STAMP = rf"(?:{_DATE}[,T\s]*{_CLOCK}|{_CLOCK}|{_DATE}|{_AGO})"
_BRACKETED = rf"[\[(]\s*{_STAMP}\s*[\])]"
_LEADING_STAMP_RE = re.compile(rf"^\s*(?:{_BRACKETED}|[-\u2013\u2014]?\s*{_DATE}[,T\s]+{_CLOCK})\s*[-:|\u2013\u2014]*\s*", re.I)
_TRAILING_STAMP_RE = re.compile(
    rf"\s*(?:{_BRACKETED}|[-\u2013\u2014|]?\s*{_DATE}[,T\s]+{_CLOCK}|\s[\u2013\u2014]\s*{_CLOCK})\s*$", re.I)
_BARE_STAMP_RE = re.compile(rf"^\s*{_CLOCK}\s*[-|\u2013\u2014]?\s*", re.I)

# Notes that only the history has, small models copy them: (replying to ...), (gif: ...), (sent a sticker: ...)
_NOTE_RE = re.compile(r'\(replying to (?:[^"]*"[^"]*"|[^)"]*)\)\s*|\s*\((?:gif: |sent (?:an?|\d+) )[^)]*\)', re.I)


def _name_prefix(names) -> re.Pattern:
    options = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True) if n)
    return re.compile(rf"^\s*\**[\[<]?(?:{options})[\]>]?\**\s*(?:\([^)]*\)\s*)?:\**\s*", re.I)


def clean_reply(text: str, names=()) -> str:
    """Remove what weaker models add no matter what the prompt says: reasoning, timestamps,
    "Bruh:" prefixes, quotes around the reply and made-up lines of other people (`names`)."""
    text = re.sub(r"<think(?:ing)?>.*?(?:</think(?:ing)?>|$)", "", text, flags=re.S | re.I)
    text = re.sub(r"^.*</think(?:ing)?>", "", text, flags=re.S | re.I)
    text = re.sub(r"</[a-z]+>", "", text).strip()  # stray closing tags
    if "```" in text:
        return text

    own = _name_prefix(bot_names)
    people = {name for name in names if name} - bot_names
    others = _name_prefix(people) if people else None
    lines = []
    for line in text.splitlines():
        line = _NOTE_RE.sub("", line)
        line = _TRAILING_STAMP_RE.sub("", _LEADING_STAMP_RE.sub("", line))
        unstamped = _BARE_STAMP_RE.sub("", line)  # "13:51 Bruh: hi", but not "13:51 works for me"
        if own.match(unstamped) or (others and others.match(unstamped)):
            line = unstamped
        line = own.sub("", line)
        if others and others.match(line):
            if any(lines):
                break  # from here on it plays the other people
            line = others.sub("", line)
        lines.append(_LEADING_STAMP_RE.sub("", line).rstrip())
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

    for left, right in ('""', "\u201c\u201d", "\u00ab\u00bb"):
        if len(text) > 2 and text[0] == left and text[-1] == right and not {left, right} & set(text[1:-1]):
            text = text[1:-1].strip()
    return text


# A plain word, not a part of a link, an emoji or a mention
_TYPO_WORD_RE = re.compile(r"(?<!\S)[^\W\d_]{4,}(?=[\s,.!?]|$)")


def misspell(word: str) -> str:
    """Swap two letters, lose one or press one twice. The first letter stays."""
    i = random.randrange(1, len(word) - 1)
    swapped = word[:i] + word[i + 1] + word[i] + word[i + 2:]
    lost, doubled = word[:i] + word[i + 1:], word[:i] + word[i] + word[i:]
    return random.choice([typo for typo in (swapped, swapped, lost, doubled) if typo != word])


def add_typo(text: str, one_in: int) -> tuple[str, str]:
    """Each word has a 1 in `one_in` chance of a typo, at most one per message: (text, the word meant or '')."""
    if one_in > 0 and "```" not in text:
        for match in _TYPO_WORD_RE.finditer(text):
            if random.randrange(one_in) == 0:
                word = match.group(0)
                return text[:match.start()] + misspell(word) + text[match.end():], word
    return text, ""


def split_messages(text: str, limit: int) -> list[str]:
    """One message per line, at most `limit`. Lists, quotes and code stay in one piece."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if limit <= 1 or len(lines) <= 1 or re.search(r"```|^\s*(?:[-*#>]|\d+[.)])\s", text, re.M):
        parts = [text.strip()]
    else:
        parts = [*lines[:limit - 1], "\n".join(lines[limit - 1:])]
    # Nobody ends a chat message with a period.
    return [re.sub(r"(?<=[^\W\d_])\.$", "", part) for part in parts if part]


def split_system(messages: list[dict]) -> tuple[str, list[dict]]:
    system = next((m["content"] for m in messages if m["role"] == "system"), "")
    return system, [m for m in messages if m["role"] != "system"]


def bearer(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


async def post_json(session: aiohttp.ClientSession, url: str, payload: dict,
                    headers: dict | None = None) -> dict | None:
    async with session.post(url, json=payload, headers=headers) as resp:
        if resp.status != 200:
            hint = " - check your LLM_API_KEY." if resp.status == 401 else ""
            print(f"❌ {cfg['LLM_PROVIDER']} returned HTTP {resp.status}{hint}: {await resp.text()}")
            return None
        return await resp.json()


async def query_ollama(session, messages: list[dict], images: Images, model: str, max_tokens: int) -> str | None:
    """Local Ollama and Ollama Cloud (cloud needs a key and rejects 'options')."""
    payload = {"model": model, "stream": False, "messages": messages}
    headers = {}
    if cfg["LLM_PROVIDER"] == "ollama_cloud":
        if not cfg["LLM_API_KEY"]:
            print("❌ ollama_cloud requires LLM_API_KEY. Get one at https://ollama.com/settings/keys")
            return None
        headers = bearer(cfg["LLM_API_KEY"])
    else:
        payload["options"] = {"num_predict": max_tokens}
    if images:
        last_user_message(messages)["images"] = [b64 for b64, _ in images]

    data = await post_json(session, f"{cfg['LLM_BASE_URL']}/api/chat", payload, headers)
    content = (data or {}).get("message", {}).get("content", "").strip()
    if data and not content:
        print(f"⚠️  Ollama returned empty content. Raw response: {data}")
    return content or None


async def query_openai_compat(session, messages: list[dict], images: Images, model: str, max_tokens: int) -> str | None:
    if images:
        msg = last_user_message(messages)
        msg["content"] = [
            *({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}} for b64, mime in images),
            {"type": "text", "text": msg["content"]},
        ]
    payload = {"model": model, "max_tokens": max_tokens, "messages": messages}
    data = await post_json(session, f"{cfg['LLM_BASE_URL']}/v1/chat/completions", payload,
                           bearer(cfg["LLM_API_KEY"]))
    return data["choices"][0]["message"]["content"].strip() if data else None


async def query_anthropic(session, messages: list[dict], images: Images, model: str, max_tokens: int) -> str | None:
    system, chat = split_system(messages)
    if images:
        msg = last_user_message(chat)
        msg["content"] = [
            *({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}} for b64, mime in images),
            {"type": "text", "text": msg["content"]},
        ]
    headers = {"x-api-key": cfg["LLM_API_KEY"], "anthropic-version": "2023-06-01"}
    payload = {"model": model, "max_tokens": max_tokens,
               "system": system, "messages": chat}
    data = await post_json(session, f"{cfg['LLM_BASE_URL']}/v1/messages", payload, headers)
    if not data:
        return None
    text = next((b["text"] for b in data["content"] if b["type"] == "text"), None)
    if text is None:
        print(f"❌ Anthropic: no text block in response: {data}")
    return text.strip() if text else None


async def query_gemini(session, messages: list[dict], images: Images, model: str, max_tokens: int) -> str | None:
    system, chat = split_system(messages)
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                for m in chat]
    if images:
        last_user_message(contents)["parts"][:0] = [
            {"inline_data": {"mime_type": mime, "data": b64}} for b64, mime in images]
    payload = {"contents": contents, "generationConfig": {"maxOutputTokens": max_tokens}}
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    url = (f"{cfg['LLM_BASE_URL']}/v1beta/models/{model}:generateContent"
           f"?key={cfg['LLM_API_KEY']}")
    data = await post_json(session, url, payload)
    return data["candidates"][0]["content"]["parts"][0]["text"].strip() if data else None


async def query_openmodel(session, messages: list[dict], images: Images, model: str, max_tokens: int) -> str | None:
    """OpenModel uses the OpenAI Responses API."""
    if not cfg["LLM_API_KEY"]:
        print("❌ openmodel requires LLM_API_KEY. Get one at https://console.openmodel.ai")
        return None
    instructions, chat = split_system(messages)
    items = [{"role": m["role"],
              "content": [{"type": "input_text" if m["role"] == "user" else "output_text", "text": m["content"]}]}
             for m in chat]
    if images:
        last_user_message(items)["content"][:0] = [
            {"type": "input_image", "image_url": f"data:{mime};base64,{b64}"} for b64, mime in images]
    payload = {"model": model, "input": items, "max_output_tokens": max_tokens}
    if instructions:
        payload["instructions"] = instructions
    data = await post_json(session, f"{cfg['LLM_BASE_URL']}/v1/responses", payload, bearer(cfg["LLM_API_KEY"]))
    try:
        return data["output"][0]["content"][0]["text"].strip() if data else None
    except (KeyError, IndexError):
        print(f"❌ openmodel: unexpected response format: {data}")
        return None


PROVIDERS = {
    "ollama": query_ollama, "ollama_cloud": query_ollama,
    "anthropic": query_anthropic, "gemini": query_gemini, "openmodel": query_openmodel,
    **{name: query_openai_compat for name in OPENAI_COMPATIBLE},
}


async def send_query(messages: list[dict], images: Images | None = None, model: str = "",
                     max_tokens: int = 0, timeout: int = 0) -> str | None:
    """Send messages to the configured provider. Returns None (and prints why) on any failure."""
    provider = cfg["LLM_PROVIDER"]
    query = PROVIDERS.get(provider)
    messages = [dict(m) for m in messages]  # the providers put images into them
    if query is None:
        print(f"❌ Unknown LLM_PROVIDER '{provider}'.")
        return None
    try:
        timeout = timeout or cfg["LLM_TIMEOUT"]
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            return await query(session, messages, images or [], model or cfg["LLM_MODEL"],
                               max_tokens or cfg["LLM_MAX_TOKENS"])
    except asyncio.TimeoutError:
        print(f"❌ LLM request timed out after {timeout}s")
    except aiohttp.ClientConnectorError as e:
        print(f"❌ Cannot connect to LLM at {cfg['LLM_BASE_URL']} - is it running? ({e})")
    except Exception as e:
        print(f"❌ LLM error ({provider}): {type(e).__name__}: {e}")
    return None


async def query_llm(prompt: str, user_identity: str, history: list[dict], extra_system_prompt: str = "",
                    channel_name: str = "", images: Images | None = None,
                    tool: Callable[[str], str | None] | None = None, people: set[str] = frozenset(),
                    language: str = "") -> str | None:
    """`tool` gets the reply; if it returns something, the LLM is shown that and writes its final reply.
    `people`: names in the prompt that are not in `history`."""
    messages = build_messages(prompt, user_identity, history, extra_system_prompt, channel_name, language)
    names = {m["name"] for m in history if m.get("name")} | {user_identity} | people
    reply = clean_reply(await send_query(messages, images) or "", names)
    result = tool(reply) if tool and reply else None
    if result:
        if language:
            result += f"\n(Write it {language}.)"
        messages += [{"role": "assistant", "content": reply}, {"role": "user", "content": result}]
        reply = clean_reply(await send_query(messages, images) or "", names)
    return reply or None


async def ask_vision(prompt: str, png_b64: str, model: str) -> str | None:
    """One question about one picture, without Bruh's personality."""
    # The higher limit leaves room for a line per emoji and for models that think first.
    reply = await send_query([{"role": "user", "content": prompt}], [(png_b64, "image/png")], model, max_tokens=2000,
                             timeout=max(90, cfg["LLM_TIMEOUT"]))
    return clean_reply(reply) if reply else None


async def ask_llm(channel, prompt: str, user_identity: str, history: list[dict],
                  extra_system_prompt: str = "", images: Images | None = None,
                  still_needed: Callable[[], bool] = lambda: True, may_pass: bool = False,
                  tool: Callable[[str], str | None] | None = None, people: set[str] = frozenset(),
                  language: str = "") -> str | None:
    """query_llm for text chat: adds the message rules, the channel name, an optional typing indicator
    and, with LLM_RETRY_UNTIL_SUCCESS, new attempts until it works or `still_needed` says to stop.
    `may_pass`: the answer may be silence, so no typing indicator and no retries."""
    if cfg["LLM_MAX_MESSAGES"] > 1:
        extra_system_prompt = f"{MULTI_MESSAGE_RULES}\n\n{extra_system_prompt}".strip()
    if not language and is_russian_channel(channel):
        language = language_note([], channel=channel)
    args = dict(prompt=prompt, user_identity=user_identity, history=history,
                extra_system_prompt=extra_system_prompt, channel_name=getattr(channel, "name", ""),
                images=images, tool=tool, people=people, language=language)
    give_up_at = time.monotonic() + cfg["LLM_RETRY_MAX_MINUTES"] * 60 if cfg["LLM_RETRY_MAX_MINUTES"] > 0 else None
    pause = 2
    while True:
        if cfg["LLM_TYPING_INDICATOR"] and not may_pass:
            async with channel.typing():
                reply = await query_llm(**args)
        else:
            reply = await query_llm(**args)
        if reply or may_pass or not cfg["LLM_RETRY_UNTIL_SUCCESS"]:
            return reply
        if give_up_at and time.monotonic() + pause > give_up_at:
            log("warning", f"[LLM-RETRY] Gave up after {cfg['LLM_RETRY_MAX_MINUTES']} min")
            return None
        log("info", f"[LLM-RETRY] No answer from the LLM, trying again in {pause}s")
        await asyncio.sleep(pause)
        pause = min(60, pause * 2)
        if not still_needed():
            return None


HISTORY_LINE_LIMIT = 400  # characters kept of each older message


# link -> what is on it, filled in by media.py for the gifs and images Bruh knows
known_links: dict[str, str] = {}


def link_title(url: str) -> str:
    """The name in a gif site's link: tenor.com/view/walk-away-gif-8390063 -> 'walk away'."""
    match = re.match(r"https?://(?:www\.)?(?:tenor|klipy|giphy)\.com/(?:\S*/)?([^/?#\s]+)", url)
    words = re.split(r"[-_]+", match.group(1)) if match else []
    return " ".join(w for w in words if not re.search(r"\d", w) and w.lower() not in ("gif", "gifs"))


def describe_links(text: str) -> str:
    """Replace gif links with what they show: '(gif: man walks away)'."""
    def replace(match: re.Match) -> str:
        about = known_links.get(match.group(0)) or link_title(match.group(0))
        return f"(gif: {about})" if about else match.group(0)

    return re.sub(r"https?://\S+", replace, text)


def shorten(text: str, limit: int) -> str:
    """One line of at most `limit` characters, with gif links described and other long links cut to their domain."""
    text = describe_links(text)
    text = re.sub(r"(https?://[^/\s]+/)\S{40,}", r"\1...", " ".join(text.split()))
    return text if len(text) <= limit else text[:limit].rstrip() + "..."


def describe_attachments(message: discord.Message) -> str:
    """'(sent an image)' and the like, so the LLM knows about messages without text."""
    notes = []
    images = sum((a.content_type or "").startswith("image/") for a in message.attachments)
    if images:
        notes.append("(sent an image)" if images == 1 else f"(sent {images} images)")
    notes += [f"(sent a file: {a.filename})" for a in message.attachments
              if not (a.content_type or "").startswith("image/")]
    notes += [f"(sent a sticker: {s.name})" for s in message.stickers]
    return " ".join(notes)


def replied_message(message: discord.Message) -> discord.Message | None:
    ref = message.reference.resolved if message.reference else None
    return ref if isinstance(ref, discord.Message) else None


def reply_note(message: discord.Message, bot_user: discord.ClientUser) -> str:
    """Which message this one answers: '(replying to Name: "text") '."""
    ref = replied_message(message)
    if ref is None:
        return ""
    who = "you" if ref.author == bot_user else ref.author.display_name
    text = clean_reply(ref.content) if who == "you" else resolve_mentions(ref.content, message.guild)
    quote = shorten(f"{text} {describe_attachments(ref)}", 200)
    return f'(replying to {who}: "{quote}") ' if quote else f"(replying to {who}) "


async def fetch_channel_context(channel, bot_user: discord.ClientUser, skip: set[int] = frozenset(),
                                max_age_hours: int | None = None) -> list[dict]:
    """The last LLM_CONTEXT_MESSAGES channel messages (without the ids in `skip`) as LLM chat history."""
    limit = cfg["LLM_CONTEXT_MESSAGES"]
    if limit <= 0:
        return []
    guild = getattr(channel, "guild", None)
    bot_names.update({bot_user.name, bot_user.display_name, *([guild.me.display_name] if guild else [])})

    max_age = timedelta(hours=cfg["LLM_CONTEXT_MAX_AGE_HOURS"] if max_age_hours is None else max_age_hours)
    now = discord.utils.utcnow()
    history = []
    async for msg in channel.history(limit=limit):
        if max_age and now - msg.created_at > max_age:
            break  # an old conversation, not this one
        if msg.id in skip or msg.type not in (discord.MessageType.default, discord.MessageType.reply):
            continue  # joins, pins, slash command output
        content = resolve_mentions(msg.content, guild)
        if msg.author == bot_user:
            # Cleaned as well: one bad reply in the history teaches the model to repeat it.
            content = "\n".join(shorten(line, HISTORY_LINE_LIMIT) for line in clean_reply(content).splitlines()
                                if line.strip())
            content = f"{content} {describe_attachments(msg)}".strip()
            entry = {"role": "assistant", "content": content}
        else:
            content = shorten(f"{content} {describe_attachments(msg)}", HISTORY_LINE_LIMIT)
            if content:
                content = reply_note(msg, bot_user) + content
            entry = {"role": "user", "name": msg.author.display_name, "content": content, "said": msg.content}
            if not msg.author.bot:
                entry["author_id"] = msg.author.id
        if content:
            history.append({**entry, "id": msg.id})
    history.reverse()
    return history


# ============================================================
# VISION
# ============================================================

async def fetch_image_as_base64(session: aiohttp.ClientSession, url: str) -> tuple[str, str] | None:
    max_bytes = cfg["LLM_VISION_MAX_MB"] * 1024 * 1024
    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                log("warning", f"[VISION] Failed to download image: HTTP {resp.status}")
                return None
            data = await resp.read()
            if len(data) > max_bytes:
                log("info", f"[VISION] Skipping image: {len(data)} bytes exceeds {cfg['LLM_VISION_MAX_MB']} MB")
                return None
            mime = resp.headers.get("Content-Type", "image/png")
            return base64.b64encode(data).decode(), mime if mime.startswith("image/") else "image/png"
    except Exception as e:
        log("warning", f"[VISION] Error fetching image: {e}")
        return None


async def collect_message_images(message: discord.Message) -> Images:
    """Images from the attachments and embeds of a message, or else of the one it replies to."""
    urls = []
    for msg in filter(None, (message, replied_message(message))):
        urls = [a.url for a in msg.attachments if a.content_type and a.content_type.startswith("image/")]
        urls += [url for e in msg.embeds for url in (e.image.url, e.thumbnail.url) if url]
        if urls:
            break
    if not urls:
        return []
    async with aiohttp.ClientSession() as session:
        results = [await fetch_image_as_base64(session, url) for url in urls]
    images = [r for r in results if r]
    log("info", f"[VISION] Collected {len(images)} image(s) from message")
    return images


def llm_status_request(session: aiohttp.ClientSession):
    """The cheapest request that proves the provider works, plus how to read model names from it."""
    provider, base, key = cfg["LLM_PROVIDER"], cfg["LLM_BASE_URL"], cfg["LLM_API_KEY"]
    if provider in ("ollama", "ollama_cloud"):
        return session.get(f"{base}/api/tags", headers=bearer(key)), lambda d: [m["name"] for m in d.get("models", [])]
    if provider in OPENAI_COMPATIBLE or provider == "openmodel":
        return session.get(f"{base}/v1/models", headers=bearer(key)), lambda d: [m.get("id", "?") for m in d.get("data", [])]
    if provider == "gemini":
        return (session.get(f"{base}/v1beta/models?key={key}"),
                lambda d: [m.get("name", "?").split("/")[-1] for m in d.get("models", [])])
    if provider == "anthropic":
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        payload = {"model": cfg["LLM_MODEL"], "max_tokens": 8, "messages": [{"role": "user", "content": "ping"}]}
        return session.post(f"{base}/v1/messages", json=payload, headers=headers), None
    return None, None

