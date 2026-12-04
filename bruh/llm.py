"""LLM providers, chat-history building and image (vision) download."""
import asyncio
import base64
import re

import aiohttp
import discord

from .config import OPENAI_COMPATIBLE, cfg, log

def resolve_mentions(content: str, guild: discord.Guild | None) -> str:
    """Replace raw <@id> mentions with <DisplayName> so the LLM can read them."""
    if guild is None:
        return content

    def replace(match: re.Match) -> str:
        member = guild.get_member(int(match.group(1)))
        return f"<{member.display_name}>" if member else match.group(0)

    return re.sub(r"<@!?(\d+)>", replace, content)


Images = list[tuple[str, str]]  # [(base64_data, mime_type)]


def last_user_message(messages: list[dict]) -> dict:
    return next(m for m in reversed(messages) if m["role"] == "user")


def build_messages(prompt: str, user_identity: str, history: list[dict],
                   extra_system_prompt: str, channel_name: str) -> list[dict]:
    system = cfg["LLM_SYSTEM_PROMPT"]
    if extra_system_prompt:
        system += f"\n\n{extra_system_prompt}"
    system += "\n\nYou are participating in a group Discord chat. Multiple people may talk to you."
    if channel_name:
        system += f"\nYou are currently active in channel: #{channel_name}."
    system += (f"\nThe person currently addressing you is: {user_identity}"
               "\nBe aware of what others said, who said it, and when.")
    return [{"role": "system", "content": system}, *history,
            {"role": "user", "content": f"[{user_identity}]: {prompt}"}]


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


async def query_ollama(session, messages: list[dict], images: Images) -> str | None:
    """Local Ollama and Ollama Cloud (cloud needs a key and rejects 'options')."""
    payload = {"model": cfg["LLM_MODEL"], "stream": False, "messages": messages}
    headers = {}
    if cfg["LLM_PROVIDER"] == "ollama_cloud":
        if not cfg["LLM_API_KEY"]:
            print("❌ ollama_cloud requires LLM_API_KEY. Get one at https://ollama.com/settings/keys")
            return None
        headers = bearer(cfg["LLM_API_KEY"])
    else:
        payload["options"] = {"num_predict": cfg["LLM_MAX_TOKENS"]}
    if images:
        last_user_message(messages)["images"] = [b64 for b64, _ in images]

    data = await post_json(session, f"{cfg['LLM_BASE_URL']}/api/chat", payload, headers)
    content = (data or {}).get("message", {}).get("content", "").strip()
    if data and not content:
        print(f"⚠️  Ollama returned empty content. Raw response: {data}")
    return content or None


async def query_openai_compat(session, messages: list[dict], images: Images) -> str | None:
    if images:
        msg = last_user_message(messages)
        msg["content"] = [
            *({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}} for b64, mime in images),
            {"type": "text", "text": msg["content"]},
        ]
    payload = {"model": cfg["LLM_MODEL"], "max_tokens": cfg["LLM_MAX_TOKENS"], "messages": messages}
    data = await post_json(session, f"{cfg['LLM_BASE_URL']}/v1/chat/completions", payload,
                           bearer(cfg["LLM_API_KEY"]))
    return data["choices"][0]["message"]["content"].strip() if data else None


async def query_anthropic(session, messages: list[dict], images: Images) -> str | None:
    system, chat = split_system(messages)
    if images:
        msg = last_user_message(chat)
        msg["content"] = [
            *({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}} for b64, mime in images),
            {"type": "text", "text": msg["content"]},
        ]
    headers = {"x-api-key": cfg["LLM_API_KEY"], "anthropic-version": "2023-06-01"}
    payload = {"model": cfg["LLM_MODEL"], "max_tokens": cfg["LLM_MAX_TOKENS"],
               "system": system, "messages": chat}
    data = await post_json(session, f"{cfg['LLM_BASE_URL']}/v1/messages", payload, headers)
    if not data:
        return None
    text = next((b["text"] for b in data["content"] if b["type"] == "text"), None)
    if text is None:
        print(f"❌ Anthropic: no text block in response: {data}")
    return text.strip() if text else None


async def query_gemini(session, messages: list[dict], images: Images) -> str | None:
    system, chat = split_system(messages)
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                for m in chat]
    if images:
        last_user_message(contents)["parts"][:0] = [
            {"inline_data": {"mime_type": mime, "data": b64}} for b64, mime in images]
    payload = {"contents": contents, "generationConfig": {"maxOutputTokens": cfg["LLM_MAX_TOKENS"]}}
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    url = (f"{cfg['LLM_BASE_URL']}/v1beta/models/{cfg['LLM_MODEL']}:generateContent"
           f"?key={cfg['LLM_API_KEY']}")
    data = await post_json(session, url, payload)
    return data["candidates"][0]["content"]["parts"][0]["text"].strip() if data else None


async def query_openmodel(session, messages: list[dict], images: Images) -> str | None:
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
    payload = {"model": cfg["LLM_MODEL"], "input": items, "max_output_tokens": cfg["LLM_MAX_TOKENS"]}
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


async def query_llm(prompt: str, user_identity: str, history: list[dict], extra_system_prompt: str = "",
                    channel_name: str = "", images: Images | None = None) -> str | None:
    provider = cfg["LLM_PROVIDER"]
    query = PROVIDERS.get(provider)
    if query is None:
        print(f"❌ Unknown LLM_PROVIDER '{provider}'.")
        return None
    messages = build_messages(prompt, user_identity, history, extra_system_prompt, channel_name)
    try:
        timeout = aiohttp.ClientTimeout(total=cfg["LLM_TIMEOUT"])
        async with aiohttp.ClientSession(timeout=timeout) as session:
            return await query(session, messages, images or [])
    except asyncio.TimeoutError:
        print(f"❌ LLM request timed out after {cfg['LLM_TIMEOUT']}s")
    except aiohttp.ClientConnectorError as e:
        print(f"❌ Cannot connect to LLM at {cfg['LLM_BASE_URL']} - is it running? ({e})")
    except Exception as e:
        print(f"❌ LLM error ({provider}): {e}")
    return None


async def ask_llm(channel, prompt: str, user_identity: str, history: list[dict],
                  extra_system_prompt: str = "", images: Images | None = None) -> str | None:
    """query_llm with the channel name filled in and an optional typing indicator."""
    args = dict(prompt=prompt, user_identity=user_identity, history=history,
                extra_system_prompt=extra_system_prompt, channel_name=getattr(channel, "name", ""),
                images=images)
    if not cfg["LLM_TYPING_INDICATOR"]:
        return await query_llm(**args)
    async with channel.typing():
        return await query_llm(**args)


async def fetch_channel_context(channel, bot_user: discord.ClientUser,
                                before: discord.Message | None = None) -> list[dict]:
    """The last LLM_CONTEXT_MESSAGES channel messages as LLM chat history."""
    limit = cfg["LLM_CONTEXT_MESSAGES"]
    if limit <= 0:
        return []
    guild = getattr(channel, "guild", None)
    history = []
    async for msg in channel.history(limit=limit, before=before):
        if not msg.content:
            continue
        content = resolve_mentions(msg.content, guild)
        if msg.author == bot_user:
            history.append({"role": "assistant", "content": content})
        else:
            history.append({"role": "user", "content": f"[{msg.author.display_name}]: {content}"})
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
    """Images from a message's attachments and embeds."""
    urls = [a.url for a in message.attachments if a.content_type and a.content_type.startswith("image/")]
    urls += [url for e in message.embeds for url in (e.image.url, e.thumbnail.url) if url]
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

