"""Voice channels: joining, random sound playback, leaving when alone, and (optionally)
listening and talking back - see voice_listen.py."""
import asyncio
import json
import pathlib
import random
import re

import discord

from .config import BOT_DIR, SOUND_EXTENSIONS, cfg, log
from .voice_listen import VoiceSession, listening_available, voice_recv

# Words people use when they call somebody into voice, in English and Russian.
_INVITE_RE = re.compile(
    r"\b(?:vc|voice|join|hop (?:in|on)|pull up|(?:in|on|to) (?:the |a |our |my )?call|get (?:in|over) here"
    r"|come (?:here|in|on in|over|hang|talk|chat)|войс\w*|вц|гс|голосов\w*|зайди|зайд[её]шь|заходи|залетай|залетишь"
    r"|залезай|подключ(?:ай|и)сь|присоединяйся|(?:иди|го|давай) (?:сюда|к нам))\b", re.IGNORECASE)


def is_voice_invite(text: str) -> bool:
    """Could this message be calling Bruh into voice? The LLM decides, but only gets asked if so."""
    return bool(_INVITE_RE.search(text))


def split_join(response: str, invited: bool) -> tuple[bool, str]:
    """Take the [JOIN] tag out of an LLM reply: (wants to join, the rest). Ignored unless invited."""
    text, tags = re.subn(r"[ \t]*\[\s*JOIN\s*\][ \t]*", " ", response, flags=re.IGNORECASE)
    if invited and not tags:
        text, tags = re.subn(r"^\s*JOIN\b[\s,.!?:]*", "", text)  # small models forget the brackets
    return invited and tags > 0, text.strip()


class VoiceManager:
    """Joins/leaves voice channels, plays random sounds, leaves when alone.

    Join modes:
      "invited"     - stays until the channel has been empty for VOICE_ALONE_DISCONNECT_SECONDS.
      "spontaneous" - leaves after a random stay, or as soon as it is alone.
    """

    def __init__(self, bot: discord.Client):
        self.bot = bot
        self.clients: dict[int, discord.VoiceClient] = {}  # guild_id -> voice client
        self.tasks: dict[int, list[asyncio.Task]] = {}  # guild_id -> watcher/sound tasks
        self.sounds: list[pathlib.Path] = []
        self.load_sounds()
        self.sessions: dict[int, VoiceSession] = {}  # guild_id -> listening session
        self.play_locks: dict[int, asyncio.Lock] = {}
        self.ignore_file = BOT_DIR / cfg["VOICE_IGNORE_FILE"]
        self.ignored: set[int] = self._load_ignored()
        self.stt = self.tts = None
        self.listening = False
        if cfg["ENABLE_VOICE_LISTEN"]:
            missing = listening_available()
            if missing:
                print(f"❌ ENABLE_VOICE_LISTEN=true but {missing}. Run: pip install -r requirements-voice.txt")
            else:
                from .stt import SpeechToText
                from .tts import TextToSpeech
                self.stt, self.tts, self.listening = SpeechToText(), TextToSpeech(), True
                print(f"👂 Voice listening on: STT={self.stt.describe()}, TTS={self.tts.describe()}")

    async def warm_up(self):
        """Load the speech models at startup instead of on the first word somebody says."""
        if not self.listening:
            return
        for model in (self.stt, self.tts):
            try:
                await model.warm_up()
            except Exception as e:
                print(f"❌ Could not load {type(model).__name__}: {type(e).__name__}: {e}")

    # --- Opt-out list ---------------------------------------------------

    def _load_ignored(self) -> set[int]:
        try:
            return {int(x) for x in json.loads(self.ignore_file.read_text(encoding="utf-8"))}
        except FileNotFoundError:
            return set()
        except Exception as e:
            print(f"⚠️  Could not read {self.ignore_file.name}: {e}")
            return set()

    def toggle_ignore(self, user_id: int) -> bool:
        """Flip whether Bruh listens to this user; returns True if they are now ignored."""
        if user_id in self.ignored:
            self.ignored.discard(user_id)
        else:
            self.ignored.add(user_id)
        self.ignore_file.write_text(json.dumps(sorted(self.ignored)), encoding="utf-8")
        return user_id in self.ignored

    def load_sounds(self):
        folder = BOT_DIR / cfg["SOUNDS_FOLDER"]
        folder.mkdir(parents=True, exist_ok=True)
        self.sounds = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SOUND_EXTENSIONS]
        log("info", f"[VOICE] {len(self.sounds)} sound(s) loaded from {folder}")

    def is_connected(self, guild_id: int) -> bool:
        vc = self.clients.get(guild_id)
        return vc is not None and vc.is_connected()

    # --- Connecting -----------------------------------------------------

    async def _reset_voice_state(self, guild: discord.Guild):
        """Drop zombie voice clients and stale Discord voice sessions (fixes error 4006 /
        'Already connected' after a broken connection)."""
        zombie = discord.utils.get(self.bot.voice_clients, guild=guild)
        if zombie:
            try:
                await zombie.disconnect(force=True)
            except Exception:
                pass
            await asyncio.sleep(0.2)
        try:
            await guild.change_voice_state(channel=None)
            await asyncio.sleep(0.6)
        except Exception as e:
            log("warning", f"[VOICE] Could not clear stale state: {e}")

    async def _connect(self, channel: discord.VoiceChannel, attempts: int = 3) -> discord.VoiceClient | None:
        for attempt in range(1, attempts + 1):
            await self._reset_voice_state(channel.guild)
            log("info", f"[VOICE] Connecting to #{channel.name} (attempt {attempt}/{attempts})")
            try:
                kwargs = {"cls": voice_recv.VoiceRecvClient} if self.listening else {}
                vc = await channel.connect(self_mute=True, self_deaf=False, reconnect=False, timeout=20.0, **kwargs)
                if vc.is_connected():
                    return vc
                log("warning", f"[VOICE] connect() returned a dead client (attempt {attempt}).")
                await vc.disconnect(force=True)
            except discord.errors.ConnectionClosed as e:
                if e.code != 4006:
                    print(f"❌ Voice WS closed with code {e.code}")
                    break
                print(f"⚠️  Voice 4006 (session invalid) on attempt {attempt}/{attempts}. "
                      "Try: pip install -U 'discord.py[voice]'")
            except (discord.ClientException, asyncio.TimeoutError) as e:
                print(f"⚠️  Voice connect failed on attempt {attempt}: {type(e).__name__} {e}")
            except Exception as e:
                print(f"❌ Voice connect error: {e}")
                break
            if attempt < attempts:
                await asyncio.sleep(2 * attempt)
        log("error", f"[VOICE] Could not connect to #{channel.name}.")
        return None

    async def join(self, channel: discord.VoiceChannel, mode: str,
                   text_channel: discord.abc.Messageable | None = None) -> bool:
        guild_id = channel.guild.id
        await self.disconnect(guild_id, reason="rejoining")
        self.load_sounds()

        vc = await self._connect(channel)
        if vc is None:
            print(f"❌ Voice: failed to connect to #{channel.name}")
            return False

        self.clients[guild_id] = vc
        tasks_ = [asyncio.create_task(self._watch(guild_id, mode))]
        if cfg["ENABLE_VOICE_SOUNDS"] and self.sounds:
            tasks_.append(asyncio.create_task(self._sound_loop(guild_id)))
        if self.listening:
            try:
                session = VoiceSession(self, vc, text_channel)
                tasks_ += session.start()
                self.sessions[guild_id] = session
                tasks_.append(asyncio.create_task(session.greet()))
            except Exception as e:
                print(f"❌ Could not start listening: {type(e).__name__}: {e}")
        self.tasks[guild_id] = tasks_
        log("info", f"[VOICE] Joined #{channel.name} in guild {guild_id} (mode={mode})")
        print(f"🎙️ Joined voice: #{channel.name} (mode={mode})")
        return True

    async def disconnect(self, guild_id: int, reason: str = "manual") -> bool:
        current = asyncio.current_task()
        session = self.sessions.pop(guild_id, None)
        if session:
            session.stop()
        for task in self.tasks.pop(guild_id, []):
            if task is not current:
                task.cancel()

        vc = self.clients.pop(guild_id, None)
        if vc is None:
            return False
        try:
            await vc.disconnect(force=False)
        except Exception as e:
            log("warning", f"[VOICE] Error during disconnect ({reason}): {e}")
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass
        log("info", f"[VOICE] Disconnected from guild {guild_id} (reason: {reason})")
        print(f"🔇 Voice disconnected (guild {guild_id}, reason: {reason})")
        return True

    # --- Background tasks ----------------------------------------------

    async def _sound_loop(self, guild_id: int):
        base, variance = cfg["VOICE_SOUND_INTERVAL_BASE"], cfg["VOICE_SOUND_INTERVAL_VARIANCE"]
        while True:
            await asyncio.sleep(max(5.0, base + random.uniform(-variance, variance)))
            vc = self.clients.get(guild_id)
            if not vc or not vc.is_connected():
                return
            session = self.sessions.get(guild_id)
            if session and session.brain.busy:
                continue  # don't fart over our own sentence
            if self.sounds and not vc.is_playing():
                await self.play(guild_id, random.choice(self.sounds))

    async def mute(self, guild_id: int, muted: bool = True):
        vc = self.clients.get(guild_id)
        if vc and vc.is_connected():
            try:
                await vc.guild.change_voice_state(channel=vc.channel, self_mute=muted, self_deaf=False)
            except Exception as e:
                log("warning", f"[VOICE] Could not {'mute' if muted else 'unmute'}: {e}")

    async def play(self, guild_id: int, path: pathlib.Path, audio_filter: str = "",
                   keep_unmuted: bool = False):
        """Unmute, play the file (through an ffmpeg audio filter, if given), mute again."""
        vc = self.clients.get(guild_id)
        if not vc or not vc.is_connected():
            return
        lock = self.play_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            log("info", f"[VOICE] Playing: {path.name}")
            done = asyncio.Event()
            loop = asyncio.get_running_loop()

            def after(error):
                if error:
                    log("warning", f"[VOICE] Playback error: {error}")
                loop.call_soon_threadsafe(done.set)

            options = "-vn" + (f' -af "{audio_filter}"' if audio_filter else "")
            try:
                await self.mute(guild_id, False)
                if vc.is_playing():
                    vc.stop()
                vc.play(discord.FFmpegPCMAudio(str(path), options=options), after=after)
                try:
                    await asyncio.wait_for(done.wait(), timeout=300)
                except asyncio.TimeoutError:
                    vc.stop()
            except Exception as e:
                log("error", f"[VOICE] Playback failed ({path.name}): {type(e).__name__}: {e}")
            finally:
                if not keep_unmuted:
                    await self.mute(guild_id, True)

    async def _watch(self, guild_id: int, mode: str):
        """Leave when alone (or, for spontaneous joins, when the stay timer runs out)."""
        loop = asyncio.get_running_loop()
        alone_timeout = max(5, cfg["VOICE_ALONE_DISCONNECT_SECONDS"])
        deadline = loop.time() + random.uniform(cfg["VOICE_SPONTANEOUS_MIN_STAY"], cfg["VOICE_SPONTANEOUS_MAX_STAY"])
        alone_since = None

        while True:
            await asyncio.sleep(5)
            vc = self.clients.get(guild_id)
            if not vc or not vc.is_connected():
                return
            now = loop.time()
            has_humans = any(not m.bot for m in vc.channel.members)

            if mode == "spontaneous":
                if has_humans and now < deadline:
                    continue
                reason = "spontaneous-timeout" if has_humans else "spontaneous-alone"
            elif has_humans:
                alone_since = None
                continue
            else:
                alone_since = alone_since if alone_since is not None else now
                if now - alone_since < alone_timeout:
                    continue
                reason = "alone-timeout"

            log("info", f"[VOICE] Leaving #{vc.channel.name}: {reason}")
            await self.disconnect(guild_id, reason=reason)
            return

    async def spontaneous_loop(self):
        """Every check interval, maybe join a random voice channel that has people in it."""
        await self.bot.wait_until_ready()
        await asyncio.sleep(60)
        while True:
            await asyncio.sleep(max(30, cfg["VOICE_SPONTANEOUS_CHECK_INTERVAL"]))
            if self.bot.sleep.asleep:
                continue
            try:
                for guild in self.bot.guilds:
                    if self.is_connected(guild.id):
                        continue
                    populated = [ch for ch in guild.voice_channels if any(not m.bot for m in ch.members)]
                    if populated and random.randint(1, 100) <= cfg["VOICE_SPONTANEOUS_JOIN_CHANCE"]:
                        channel = random.choice(populated)
                        print(f"🎲 Spontaneous join: #{channel.name} in {guild.name}")
                        await self.join(channel, mode="spontaneous")
            except Exception as e:
                print(f"❌ Spontaneous loop error: {e}")

    def status_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title="🎙️ Voice Manager Status",
            color=discord.Color.green() if self.clients else discord.Color.red(),
            timestamp=discord.utils.utcnow(),
        )
        yes_no = lambda flag: "✅ Yes" if flag else "❌ No"
        fields = {
            "Feature enabled": yes_no(cfg["ENABLE_VOICE"]),
            "Connected guilds": str(len(self.clients)),
            "Sounds loaded": str(len(self.sounds)),
            "Sounds enabled": yes_no(cfg["ENABLE_VOICE_SOUNDS"]),
            "Sound interval": f"{cfg['VOICE_SOUND_INTERVAL_BASE']}s ± {cfg['VOICE_SOUND_INTERVAL_VARIANCE']}s",
            "Alone timeout": f"{cfg['VOICE_ALONE_DISCONNECT_SECONDS']}s",
            "Listening": yes_no(self.listening),
            "STT / TTS": f"{self.stt.describe()} / {self.tts.describe()}" if self.listening else "-",
            "Ignored users": str(len(self.ignored)),
        }
        for name, value in fields.items():
            embed.add_field(name=name, value=value, inline=True)
        sessions = [
            f"Guild `{gid}` → #{vc.channel.name} ({sum(not m.bot for m in vc.channel.members)} humans)"
            for gid, vc in self.clients.items() if vc.channel
        ]
        embed.add_field(name="Active sessions", value="\n".join(sessions) or "None", inline=False)
        for gid, session in self.sessions.items():
            embed.add_field(name=f"Listening in {gid}", value="\n".join(session.status_lines()), inline=False)
        embed.set_footer(text=f"Sounds folder: {BOT_DIR / cfg['SOUNDS_FOLDER']}")
        return embed
