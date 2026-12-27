"""What Bruh knows about the server's emojis and stickers and about the gifs, images and videos in his
message pools (default_msgs.txt / mention_msgs.txt), and how he picks from them.

Every item is looked at once: new ones are drawn on numbered sheets and one vision request describes a whole
sheet. Descriptions and moods are kept in MEDIA_DATA_FILE, so later only added items cost anything.

The LLM is not given the whole library. It sees the emoji names grouped by mood, and can write [FIND:words]
to search the rest: the search runs here for free, and a second request shows it the matches to pick from.
"""
import asyncio
import base64
import difflib
import html
import io
import json
import pathlib
import random
import re
import tempfile
import time
from collections import deque

import aiohttp
import discord
from PIL import Image

from .config import BOT_DIR, cfg, log
from .images import build_sheet
from .llm import ask_vision, known_links, link_title
from .storage import msgs

MOODS = ("happy", "laughing", "love", "sad", "angry", "annoyed", "shocked", "confused", "scared", "cringe", "smug",
         "sarcastic", "tired", "bored", "hype", "chaos", "greeting", "bye", "yes", "no", "thinking", "food")
KINDS = {"emoji": "emoji", "sticker": "sticker", "media": "gif/image"}  # kind -> what the LLM is told
MAX_TRIES = 2         # how often an item that could not be described is tried again
MAX_DOWNLOAD = 25 * 1024 * 1024
SHEET_PAUSE = 4       # seconds between two sheets, for providers with a low request limit
FOUND_LIMIT = 8       # matches shown to the LLM
MAX_SENT = 2          # gifs and stickers per answer

DESCRIBE_PROMPT = (
    "The picture is a numbered grid of {what}. For each number write one line: what it shows and any big text on it, "
    "at most 10 words, then | and one to three moods it fits as a chat reaction, only from this list: "
    + ", ".join(MOODS) + ".\nExample: `3: cat crying over spilled milk | sad, tired`. Nothing else.\n"
    "Names, as a hint: {names}"
)
WHAT = {"emoji": "custom emojis from a Discord server", "sticker": "stickers from a Discord server",
        "media": "gifs, videos and images used as chat reactions (moving ones are shown as two frames side by side)"}

_URL_RE = re.compile(r"https?://\S+")
_EMOJI_TAG_RE = re.compile(r"(?<![\w:<]):(\w{2,32}):(?![\w:])")
_FIND_RE = re.compile(r"\[\s*FIND\s*:\s*([^\]\n]+)\]?", re.IGNORECASE)
_SEND_RE = re.compile(r"\[\s*SEND\s*:?\s*([\d,\s]+)\]", re.IGNORECASE)
_WANTS_MEDIA_RE = re.compile(r"\b(?:gifs?|stickers?|memes?|pics?|pictures?|гиф\w*|стикер\w*|мем\w*|картинк\w*)\b", re.I)


def enabled(kind: str) -> bool:
    return cfg["ENABLE_LLM_EMOJIS"] if kind == "emoji" else cfg["ENABLE_LLM_MEDIA"]


# ============================================================
# LOADING PICTURES
# ============================================================

def picture_frames(data: bytes) -> list[Image.Image]:
    """The picture, or two frames of an animated one."""
    image = Image.open(io.BytesIO(data))
    count = getattr(image, "n_frames", 1)
    frames = []
    for index in ([count // 4, count * 3 // 4] if count > 1 else [0]):
        image.seek(index)
        frames.append(image.convert("RGBA"))
    return frames


async def video_frames(data: bytes) -> list[Image.Image]:
    """Two frames of a video, cut out by ffmpeg."""
    with tempfile.TemporaryDirectory() as folder:
        source = pathlib.Path(folder) / "video"
        source.write_bytes(data)
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-t", "10", "-i", str(source), "-vf", "fps=2,scale=320:-2",
            str(pathlib.Path(folder) / "%03d.png"),
            stdin=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, error = await asyncio.wait_for(process.communicate(), timeout=60)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise
        files = sorted(pathlib.Path(folder).glob("*.png"))
        if not files:
            raise ValueError(f"ffmpeg found no frames: {error.decode(errors='replace')[:200]}")
        picked = dict.fromkeys((files[len(files) // 4], files[len(files) * 3 // 4]))
        return [Image.open(io.BytesIO(f.read_bytes())).convert("RGBA") for f in picked]


async def download(session: aiohttp.ClientSession, url: str) -> tuple[bytes, str]:
    async with session.get(url) as resp:
        resp.raise_for_status()
        data = bytearray()
        async for chunk in resp.content.iter_chunked(1 << 16):
            data += chunk
            if len(data) > MAX_DOWNLOAD:
                raise ValueError("file is too big")
        return bytes(data), resp.headers.get("Content-Type", "").split(";")[0].lower()


def page_meta(page: str) -> dict[str, str]:
    """The og:... tags of a web page (Tenor, Klipy, Giphy...), the same ones link previews are built from."""
    meta = {}
    for tag in re.findall(r"<meta\s[^>]*>", page, re.I):
        fields = dict(re.findall(r'([\w:-]+)\s*=\s*"([^"]*)"', tag))
        name = fields.get("property") or fields.get("name") or ""
        if name.startswith("og:") and name not in meta:
            meta[name] = html.unescape(fields.get("content", ""))
    return meta


async def load_link(session: aiohttp.ClientSession, url: str) -> tuple[list[Image.Image], str]:
    """(frames, page title) of a gif page or a direct link to an image or video."""
    data, mime = await download(session, url)
    title = ""
    if mime == "text/html":
        meta = page_meta(data.decode("utf-8", errors="replace"))
        title = re.sub(r"\s*-?\s*Discover & Share GIFs|\bGIFs?\b", "", meta.get("og:title", ""))
        title = " ".join(title.split()).strip(" -|")
        source = meta.get("og:image") or meta.get("og:video")
        if not source:
            raise ValueError("no picture on the page")
        data, mime = await download(session, source)
    if mime.startswith("video/"):
        return await video_frames(data), title
    return await asyncio.to_thread(picture_frames, data), title


# ============================================================
# THE LIBRARY
# ============================================================

class MediaBook:
    def __init__(self):
        self.path = BOT_DIR / cfg["MEDIA_DATA_FILE"]
        # Discord id, or the pool line for media -> {"kind", "guild", "name", "desc", "moods", "uses", "tries"}
        self.data: dict[str, dict] = {}
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"⚠️  Could not read {self.path.name}: {e}")
        self.bot: discord.Client | None = None
        self.emoji_prompts: dict[int, str] = {}
        self.waiting: set[int] = set()  # guild ids (0 = the message pools) with a sync about to start
        self.lock = asyncio.Lock()
        self.unsaved_uses = 0
        self.last_sent: dict[int, float] = {}  # channel_id -> when Bruh last picked a gif or sticker
        self.recent: deque[str] = deque(maxlen=15)
        self._publish_links()

    def save(self):
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        temp.replace(self.path)
        self.unsaved_uses = 0

    def _publish_links(self):
        """Let the chat history show what is behind the links of the message pools."""
        known_links.clear()
        for line, entry in self.data.items():
            if entry["kind"] == "media" and (about := entry["desc"] or entry["name"]):
                known_links[_URL_RE.search(line).group(0)] = about

    # --- Keeping it up to date -------------------------------------------

    async def sync(self, guild: discord.Guild | None = None, delay: float = 0):
        """Match the library with a server's emojis and stickers (or, without `guild`, with the message pools)
        and describe what is new. `delay` lets somebody finish adding a batch: one request instead of ten."""
        key = guild.id if guild else 0
        if key in self.waiting:
            return
        self.waiting.add(key)
        await asyncio.sleep(delay)
        self.waiting.discard(key)
        if guild and guild.unavailable:
            return
        async with self.lock:
            current = self._server_items(guild) if guild else self._pool_items()
            old = {item_id for item_id, entry in self.data.items() if entry["guild"] == key}
            added = current.keys() - old
            # Empty pools are more likely a misplaced file than a clean-up: keep the paid descriptions.
            removed = old - current.keys() if guild or current else set()
            for item_id in removed:
                del self.data[item_id]
            for item_id, (kind, name, _) in current.items():
                entry = self.data.setdefault(item_id, {"kind": kind, "guild": key, "name": name, "desc": "",
                                                       "moods": [], "uses": 0, "tries": 0})
                if guild:
                    entry["name"] = name  # emojis can be renamed, media names come from the page title
            if added or removed:
                log("info", f"[MEDIA] {guild or 'message pools'}: {len(added)} new, {len(removed)} removed")
            self._refresh(guild)
            for kind in filter(enabled, KINDS):
                await self._describe(kind, {i: source for i, (k, _, source) in current.items() if k == kind})
            self._refresh(guild)

    def _refresh(self, guild: discord.Guild | None):
        self.save()
        self._publish_links()
        if guild:
            self.emoji_prompts[guild.id] = self._emoji_prompt(guild)

    @staticmethod
    def _server_items(guild: discord.Guild) -> dict[str, tuple]:
        return {**{str(e.id): ("emoji", e.name, e) for e in guild.emojis},
                **{str(s.id): ("sticker", s.name, s) for s in guild.stickers}}

    @staticmethod
    def _pool_items() -> dict[str, tuple]:
        return {line: ("media", link_title(match.group(0)), match.group(0))
                for line in msgs.default + msgs.mention if (match := _URL_RE.search(line))}

    async def _fresh_link(self, url: str) -> str:
        """Discord's file links expire after a day; ask Discord for a working one."""
        if self.bot is None or not re.match(r"https?://(?:cdn|media)\.discordapp\.(?:com|net)/attachments/", url):
            return url
        answer = await self.bot.http.request(discord.http.Route("POST", "/attachments/refresh-urls"),
                                             json={"attachment_urls": [url]})
        return answer["refreshed_urls"][0]["refreshed"] or url

    async def _load(self, session: aiohttp.ClientSession, item_id: str, source) -> list[Image.Image] | None:
        entry = self.data[item_id]
        try:
            if entry["kind"] != "media":
                return await asyncio.to_thread(picture_frames, await source.read())
            frames, title = await load_link(session, await self._fresh_link(source))
            entry["name"] = title or entry["name"]
            return frames
        except Exception as e:
            entry["tries"] += 1
            if getattr(e, "status", 0) in (404, 410):
                entry["dead"] = True
            log("warning", f"[MEDIA] Could not load {entry['name'] or item_id}: {type(e).__name__}: {e}")
            return None

    async def _describe(self, kind: str, sources: dict):
        model = cfg["LLM_DESCRIBE_MODEL"] or (cfg["LLM_MODEL"] if cfg["ENABLE_LLM_VISION"] else "")
        if not model:
            return  # names only
        todo = [i for i, source in sources.items()
                if not self.data[i]["desc"] and self.data[i]["tries"] < MAX_TRIES
                and getattr(source, "format", None) != discord.StickerFormatType.lottie]
        if not todo:
            return
        columns, rows, cell = (3, 4, (328, 170)) if kind == "media" else (5, 5, (96, 96))
        per_sheet = columns * rows
        print(f"🖼️  Describing {len(todo)} new {kind} item(s), {per_sheet} per request...")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60),
                                         headers={"User-Agent": "Mozilla/5.0 (compatible; BruhBot)"}) as session:
            for start in range(0, len(todo), per_sheet):
                batch = todo[start:start + per_sheet]
                loaded = await asyncio.gather(*(self._load(session, i, sources[i]) for i in batch))
                pictures = [(i, frames) for i, frames in zip(batch, loaded) if frames]
                if not pictures:
                    continue
                sheet = await asyncio.to_thread(build_sheet, [frames for _, frames in pictures], columns, cell)
                names = "; ".join(f"{n} {self.data[i]['name'][:60]}" for n, (i, _) in enumerate(pictures, 1))
                answer = await self._ask(DESCRIBE_PROMPT.format(what=WHAT[kind], names=names), sheet, model)
                if not answer:
                    print(f"⚠️  Could not describe all {kind} items, will go on at the next start or change.")
                    return
                self._store_answer(answer, [i for i, _ in pictures])
                self.save()
                await asyncio.sleep(SHEET_PAUSE)

    def _store_answer(self, answer: str, item_ids: list[str]):
        """Read the '3: crying cat | sad, tired' lines."""
        found = {int(n): text for n, text in re.findall(r"^\W*(\d+)\W+(.+)$", answer, re.M)}
        for n, item_id in enumerate(item_ids, 1):
            entry = self.data[item_id]
            desc, _, moods = found.get(n, "").partition("|")
            entry["tries"] += 1
            entry["desc"] = " ".join(re.sub(r"[`*\[\]()]", "", desc).split()[:14]).strip(" .,")
            entry["moods"] = [m for m in re.findall(r"[a-z]+", moods.lower()) if m in MOODS][:3]
        log("info", f"[MEDIA] Described {sum(bool(self.data[i]['desc']) for i in item_ids)} of {len(item_ids)}")

    @staticmethod
    async def _ask(prompt: str, sheet: bytes, model: str) -> str | None:
        for pause in (20, 60, 0):
            answer = await ask_vision(prompt, base64.b64encode(sheet).decode(), model)
            if answer or not pause:
                return answer
            await asyncio.sleep(pause)

    def count_uses(self, message: discord.Message):
        """Remember which emojis people really use: the popular ones go to the LLM first."""
        for item_id in set(re.findall(r"<a?:\w+:(\d+)>", message.content)) & self.data.keys():
            self.data[item_id]["uses"] += 1
            self.unsaved_uses += 1
        if self.unsaved_uses >= 20:
            self.save()

    # --- What the LLM sees -----------------------------------------------

    def _emoji_prompt(self, guild: discord.Guild) -> str:
        """Built only on sync, so the text stays the same between requests and providers can cache it."""
        if not enabled("emoji"):
            return ""
        entries = [self.data[str(e.id)] for e in guild.emojis if e.is_usable() and str(e.id) in self.data]
        entries.sort(key=lambda e: (-e["uses"], e["name"].lower()))
        groups: dict[str, list[str]] = {}
        for entry in entries[:max(0, cfg["LLM_EMOJI_LIMIT"])]:
            groups.setdefault(entry["moods"][0] if entry["moods"] else "other", []).append(f":{entry['name']}:")
        if not groups:
            return ""
        table = "\n".join(f"{mood}: {' '.join(names)}" for mood, names in sorted(groups.items()))
        return ("SERVER EMOJIS by mood. Most messages have none. When one really fits, write its :name: exactly, "
                f"at most one per answer:\n{table}")

    def available(self, guild: discord.Guild | None) -> dict[str, tuple[dict, object]]:
        """Everything Bruh can send here: id -> (entry, Discord object or pool line)."""
        items: dict[str, object] = {line: line for line in msgs.default + msgs.mention}
        if guild:
            items |= {str(e.id): e for e in guild.emojis if e.is_usable()}
            items |= {str(s.id): s for s in guild.stickers if s.available}
        return {i: (self.data[i], item) for i, item in items.items()
                if i in self.data and not self.data[i].get("dead") and enabled(self.data[i]["kind"])}

    def search(self, query: str, guild: discord.Guild | None) -> list[tuple[dict, object]]:
        """The best matches by mood, description and name; random ones if nothing matches."""
        words = set(re.findall(r"\w{2,}", query.lower())) - {"gif", "the", "and", "for", "some", "with"}
        matches, rest = [], []
        for item_id, (entry, item) in self.available(guild).items():
            texts = set(re.findall(r"\w{2,}", f"{entry['name']} {entry['desc']}".lower().replace("_", " ")))
            score = sum(3 if word in entry["moods"] else 2 if word in texts
                        else bool(difflib.get_close_matches(word, texts, n=1, cutoff=0.8)) for word in words)
            if score and item_id in self.recent:
                score = 0.5  # sent not long ago: only if there is nothing better
            if score:
                matches.append((score + random.random() / 2, entry, item))
            elif entry["desc"] or entry["name"]:
                rest.append((entry, item))
        matches.sort(key=lambda m: m[0], reverse=True)
        return ([(entry, item) for _, entry, item in matches[:FOUND_LIMIT]]
                or random.sample(rest, min(FOUND_LIMIT, len(rest))))


class Toolbox:
    """What Bruh can use in one answer: emojis, and the search for gifs and stickers."""

    def __init__(self, channel, asked: str = ""):
        self.channel_id = channel.id
        self.guild = getattr(channel, "guild", None)
        self.found: list[tuple[dict, object]] = []
        rested = time.monotonic() - media_book.last_sent.get(channel.id, -1e9) >= cfg["LLM_MEDIA_COOLDOWN"]
        self.has_media = enabled("media") and any(e["kind"] != "emoji" for e, _ in media_book.available(self.guild).values())
        self.can_search = bool(self.has_media and (rested or _WANTS_MEDIA_RE.search(asked)))

    def prompt(self) -> str:
        parts = [media_book.emoji_prompts.get(self.guild.id, "") if self.guild else ""]
        if self.can_search:
            parts.append(
                "GIFS, IMAGES AND STICKERS: you have a collection. When a reaction picture would be funnier than words, "
                "or somebody asks for one, write only [FIND:what you want] in English, like [FIND:annoyed cat] or "
                "[FIND:laughing]. You will get a list and then write your answer. Do this rarely, most answers are "
                f"just text. Moods: {', '.join(MOODS)}.")
        return "\n\n".join(p for p in parts if p)

    def search(self, reply: str) -> str | None:
        """If the LLM asked for a search, the results to show it."""
        query = _FIND_RE.search(reply)
        return self.offer(query.group(1)) if query and self.can_search else None

    def offer(self, query: str) -> str:
        """Search and list the matches for the LLM to pick from."""
        self.found = media_book.search(query, self.guild)
        log("info", f"[MEDIA-FIND] {query!r}: {len(self.found)} match(es)")
        lines = [f"{n}. {KINDS[e['kind']]}: {e['desc'] or e['name']}" for n, (e, _) in enumerate(self.found, 1)]
        return ("FOUND:\n" + ("\n".join(lines) or "nothing") +
                "\n\n(Now write your final answer: text, or [SEND:number] to send one of these, or text and "
                "[SEND:number] together. If none of them fits, just text.)")

    def take(self, reply: str) -> tuple[str, list[dict]]:
        """Cut the tags out of the final answer: (text, the picked gifs and stickers as send() arguments)."""
        extras = []

        def pick(match: re.Match) -> str:
            emojis = " "
            for number in map(int, re.findall(r"\d+", match.group(1))):
                if not 1 <= number <= len(self.found):
                    continue
                entry, item = self.found[number - 1]
                if entry["kind"] == "emoji":
                    emojis += f"{item} "
                    continue
                extra = {"content": item} if entry["kind"] == "media" else {"stickers": [item]}
                if extra not in extras and len(extras) < MAX_SENT:
                    extras.append(extra)
                    media_book.recent.append(item if entry["kind"] == "media" else str(item.id))
            return emojis

        text = _FIND_RE.sub(" ", _SEND_RE.sub(pick, reply))
        if text != reply:
            text = "\n".join(re.sub(r"[ \t]{2,}", " ", line).strip() for line in text.splitlines())
        if extras:
            media_book.last_sent[self.channel_id] = time.monotonic()
        return text.strip(), extras


def find_emoji(name: str, guild: discord.Guild | None) -> discord.Emoji | None:
    """A server emoji by its exact name, else the closest one: models misspell names."""
    usable = [e for e in guild.emojis if e.is_usable()] if guild else []
    exact, lower = {e.name: e for e in usable}, {e.name.lower(): e for e in usable}
    close = difflib.get_close_matches(name.lower(), lower, n=1, cutoff=0.8)
    return exact.get(name) or (lower[close[0]] if close else None)


def render_emojis(text: str, guild: discord.Guild | None) -> str:
    """:name: -> the real server emoji. Names that don't exist are removed."""
    if "```" in text:
        return text

    def replace(match: re.Match) -> str:
        if not re.search(r"[^\W\d]", match.group(1)):
            return match.group(0)
        return str(find_emoji(match.group(1), guild) or "")

    rendered = _EMOJI_TAG_RE.sub(replace, text)
    return text if rendered == text else re.sub(r"[ \t]{2,}", " ", rendered).strip()


media_book = MediaBook()
