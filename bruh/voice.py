"""Voice channels: joining, random sound playback, leaving when alone."""
import asyncio
import pathlib
import random

import discord

from .config import BOT_DIR, SOUND_EXTENSIONS, cfg, clip, log

def split_join(response: str) -> tuple[bool, str]:
    """If the LLM reply starts with the word JOIN, return (True, rest of the reply)."""
    words = response.strip().split(maxsplit=1)
    if words and words[0].upper().rstrip(",.!?:") == "JOIN":
        return True, words[1].strip() if len(words) > 1 else ""
    return False, response.strip()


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
                vc = await channel.connect(self_mute=True, self_deaf=False, reconnect=False, timeout=20.0)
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
                   text_channel: discord.abc.Messageable | None = None, intro: str = "") -> bool:
        guild_id = channel.guild.id
        await self.disconnect(guild_id, reason="rejoining")
        self.load_sounds()

        if text_channel and intro:
            try:
                await text_channel.send(clip(intro))
            except discord.Forbidden:
                pass

        vc = await self._connect(channel)
        if vc is None:
            print(f"❌ Voice: failed to connect to #{channel.name}")
            return False

        self.clients[guild_id] = vc
        tasks_ = [asyncio.create_task(self._watch(guild_id, mode))]
        if cfg["ENABLE_VOICE_SOUNDS"] and self.sounds:
            tasks_.append(asyncio.create_task(self._sound_loop(guild_id)))
        self.tasks[guild_id] = tasks_
        log("info", f"[VOICE] Joined #{channel.name} in guild {guild_id} (mode={mode})")
        print(f"🎙️ Joined voice: #{channel.name} (mode={mode})")
        return True

    async def disconnect(self, guild_id: int, reason: str = "manual") -> bool:
        current = asyncio.current_task()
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
            if self.sounds and not vc.is_playing():
                await self._play_sound(vc, random.choice(self.sounds))

    @staticmethod
    async def _play_sound(vc: discord.VoiceClient, path: pathlib.Path):
        """Unmute, play the file, mute again."""
        log("info", f"[VOICE] Playing sound: {path.name}")
        print(f"🔊 Playing: {path.name}")
        done = asyncio.Event()
        loop = asyncio.get_running_loop()

        def after(error):
            if error:
                log("warning", f"[VOICE] Playback error: {error}")
            loop.call_soon_threadsafe(done.set)

        try:
            await vc.guild.change_voice_state(channel=vc.channel, self_mute=False, self_deaf=False)
            vc.play(discord.FFmpegPCMAudio(str(path), options="-vn"), after=after)
            try:
                await asyncio.wait_for(done.wait(), timeout=300)
            except asyncio.TimeoutError:
                vc.stop()
        except Exception as e:
            log("error", f"[VOICE] Playback failed ({path.name}): {type(e).__name__}: {e}")
        finally:
            if vc.is_connected():
                try:
                    await vc.guild.change_voice_state(channel=vc.channel, self_mute=True, self_deaf=False)
                except Exception as e:
                    log("warning", f"[VOICE] Could not re-mute: {e}")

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
        }
        for name, value in fields.items():
            embed.add_field(name=name, value=value, inline=True)
        sessions = [
            f"Guild `{gid}` → #{vc.channel.name} ({sum(not m.bot for m in vc.channel.members)} humans)"
            for gid, vc in self.clients.items() if vc.channel
        ]
        embed.add_field(name="Active sessions", value="\n".join(sessions) or "None", inline=False)
        embed.set_footer(text=f"Sounds folder: {BOT_DIR / cfg['SOUNDS_FOLDER']}")
        return embed
