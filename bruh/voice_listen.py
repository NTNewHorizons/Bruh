"""Listening and talking in a voice channel: Discord audio -> VAD -> Whisper -> brain -> TTS -> Discord.

Needs the optional packages from requirements-voice.txt. Discord encrypts voice end-to-end (DAVE)
since March 2026; discord.py 2.7 + davey handle it for sending, and ListenSink below decrypts what
it receives with the same DAVE session before decoding it.
"""
import asyncio
import logging
import random
import threading
import time
from typing import TYPE_CHECKING

import discord

from .config import cfg, log
from .llm import query_llm
from .tts import robot_filter
from .vad import Endpointer, Vad, Utterance as AudioUtterance, discord_pcm_to_16k
from .voice_brain import BrainSettings, Reply, VoiceBrain, split_sentences

# voice_recv logs every RTCP sender report Discord sends (about once a second) and every new
# gateway field it does not know yet ("WS payload has extra keys") at INFO. Both are harmless.
for _name in ("discord.ext.voice_recv.reader", "discord.ext.voice_recv.gateway"):
    logging.getLogger(_name).setLevel(logging.WARNING)

if TYPE_CHECKING:
    from .voice import VoiceManager

try:
    from discord.ext import voice_recv
    LISTEN_IMPORT_ERROR = None
except ImportError as e:  # optional dependency
    voice_recv = None
    LISTEN_IMPORT_ERROR = e

try:
    import davey
except ImportError:
    davey = None

OPUS_SILENCE = b"\xf8\xff\xfe"

DEFAULT_VOICE_PROMPT = (
    "You are talking OUT LOUD in a Discord voice channel; your words are turned into speech. "
    "You are still yourself, with the same personality and humor as in the text chat: only the medium changed.\n"
    "Speech rules: ONE short sentence, two at most. No emojis, markdown, lists, links or *actions*. "
    "Write numbers as words.\n"
    "Language: answer each person in the language THEY speak. People in the channel may speak different "
    "languages: reply in English to someone speaking English, in Russian to someone speaking Russian, and so on. "
    "If you answer two people with different languages, give each one a separate sentence in their language.\n"
    "What you hear comes from speech recognition and can be garbled: roll with it, don't nitpick spelling. "
    "Several people can talk at once; call them by name when it helps."
)


def listening_available() -> str | None:
    """None if listening can work, else what is missing."""
    if voice_recv is None:
        return f"discord-ext-voice-recv is not installed ({LISTEN_IMPORT_ERROR})"
    try:
        import numpy  # noqa: F401
    except ImportError:
        return "numpy is not installed"
    return None


def brain_settings() -> BrainSettings:
    words = [w.strip() for w in cfg["VOICE_WAKE_WORDS"].split(",") if w.strip()]
    s = BrainSettings(
        followup_seconds=cfg["VOICE_FOLLOWUP_SECONDS"],
        chattiness=max(0, min(100, cfg["VOICE_CHATTINESS"])),
        ambient_cooldown=cfg["VOICE_AMBIENT_COOLDOWN"],
        ambient_max_per_window=cfg["VOICE_AMBIENT_MAX_PER_10MIN"],
        ambient_window=600,
        max_reply_chars=cfg["VOICE_MAX_REPLY_CHARS"],
        reply_sounds=cfg["VOICE_REPLY_SOUNDS"],
        reply_sound_cooldown=max(0, cfg["VOICE_REPLY_SOUND_COOLDOWN"]),
    )
    if words:
        s.wake_words = words
    return s


if voice_recv is not None:
    class ListenSink(voice_recv.AudioSink):
        """Receives every speaker's audio on voice_recv's thread and cuts it into utterances."""

        def __init__(self, session: "VoiceSession"):
            super().__init__()
            self.session = session
            self.lock = threading.Lock()
            self.decoders: dict[int, discord.opus.Decoder] = {}
            self.endpointers: dict[int, Endpointer] = {}
            self.members: dict[int, discord.abc.User] = {}
            self.last_voice: dict[int, float] = {}
            self.dave_failures = 0
            self.vad = Vad(cfg["VOICE_VAD_AGGRESSIVENESS"])

        def wants_opus(self) -> bool:
            return True  # we decrypt (DAVE) and decode ourselves

        def _dave_decrypt(self, user_id: int, opus: bytes) -> bytes | None:
            conn = getattr(self.voice_client, "_connection", None)
            dave = getattr(conn, "dave_session", None)
            if davey is None or dave is None or not getattr(conn, "dave_protocol_version", 0) or not dave.ready:
                return opus
            try:
                return dave.decrypt(user_id, davey.MediaType.audio, opus)
            except Exception as e:
                try:
                    if dave.can_passthrough(user_id):
                        return opus
                except Exception:
                    pass
                self.dave_failures += 1
                if self.dave_failures in (1, 50, 500):
                    log("warning", f"[VOICE-LISTEN] DAVE decrypt failed ({self.dave_failures}x): {e}")
                return None

        def write(self, user, data):
            if user is None or getattr(user, "bot", False) or user.id in self.session.manager.ignored:
                return
            opus = data.opus
            if not opus:
                return
            if opus != OPUS_SILENCE:
                opus = self._dave_decrypt(user.id, opus)
                if opus is None:
                    return
            now = time.monotonic()
            with self.lock:
                decoder = self.decoders.get(user.id)
                if decoder is None:
                    decoder = self.decoders[user.id] = discord.opus.Decoder()
                    self.endpointers[user.id] = Endpointer(
                        self.vad, end_silence_ms=cfg["VOICE_END_SILENCE_MS"],
                        min_speech_ms=cfg["VOICE_MIN_SPEECH_MS"])
                try:
                    pcm = decoder.decode(opus, fec=False)
                except discord.opus.OpusError:
                    return
                self.members[user.id] = user
                ep = self.endpointers[user.id]
                finished = ep.feed(discord_pcm_to_16k(pcm), now)
                if ep.speaking:
                    self.last_voice[user.id] = now
            for utt in finished:
                self.session.submit(user, utt)

        def flush_idle(self):
            """Called from the event loop: finish utterances of people whose packets stopped."""
            now = time.monotonic()
            with self.lock:
                done = [(self.members[uid], utt) for uid, ep in self.endpointers.items()
                        if (utt := ep.flush_if_idle(now)) is not None]
            for user, utt in done:
                self.session.submit(user, utt)

        def cleanup(self):
            pass
else:
    ListenSink = None


class VoiceSession:
    """One per guild while Bruh is in a voice channel with listening on."""

    def __init__(self, manager: "VoiceManager", vc, text_channel: discord.abc.Messageable | None):
        self.manager = manager
        self.vc = vc
        self.guild_id = vc.guild.id
        self.text_channel = text_channel or vc.channel  # voice channels have their own text chat
        self.loop = asyncio.get_running_loop()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.brain = VoiceBrain(brain_settings(), self._llm, cfg["VOICE_LLM_EXTRA_PROMPT"] or DEFAULT_VOICE_PROMPT,
                                sounds=[p.stem for p in manager.sounds])
        self.sink = ListenSink(self)
        self.responder: asyncio.Task | None = None
        self.tasks: list[asyncio.Task] = []

    # --- lifecycle -------------------------------------------------------

    def start(self) -> list[asyncio.Task]:
        self.vc.listen(self.sink, after=lambda e: e and log("error", f"[VOICE-LISTEN] stopped: {e}"))
        self.tasks = [asyncio.create_task(self._stt_worker(), name=f"voice-stt-{self.guild_id}"),
                      asyncio.create_task(self._tick_loop(), name=f"voice-brain-{self.guild_id}")]
        log("info", f"[VOICE-LISTEN] Listening in #{self.vc.channel.name}")
        return self.tasks

    def stop(self):
        for task in [*self.tasks, self.responder]:
            if task and task is not asyncio.current_task():
                task.cancel()
        try:
            if self.vc.is_listening():
                self.vc.stop_listening()
        except Exception:
            pass

    # --- audio in -------------------------------------------------------

    def submit(self, user, utt: AudioUtterance):
        """Thread-safe: queue a finished utterance for speech recognition."""
        self.loop.call_soon_threadsafe(self.queue.put_nowait, (user, utt))

    def humans(self) -> list[discord.Member]:
        return [m for m in self.vc.channel.members if not m.bot] if self.vc.channel else []

    def anyone_speaking(self, within: float = 0.4) -> bool:
        now = time.monotonic()
        return any(now - t < within for t in list(self.sink.last_voice.values()))

    def silent_for(self) -> float:
        times = list(self.sink.last_voice.values())
        return time.monotonic() - max(times) if times else 1e9

    async def _stt_worker(self):
        stt = self.manager.stt
        while True:
            user, utt = await self.queue.get()
            # If recognition fell far behind, skip old lines instead of answering them late.
            if time.monotonic() - utt.end > 15:
                continue
            text = await stt.transcribe(utt.audio)
            if not text:
                continue
            name = getattr(user, "display_name", str(user))
            trigger = self.brain.hear(user.id, name, text)
            log("info", f"[VOICE-HEARD] {name}: {text!r}" + (f" ({trigger})" if trigger else ""))
            if cfg["VOICE_POST_TRANSCRIPTS"]:
                await self._post(f"🎙️ **{name}:** {text}")

    # --- deciding -------------------------------------------------------

    async def _tick_loop(self):
        while True:
            await asyncio.sleep(0.2)
            try:
                self.sink.flush_idle()
                if self.responder and not self.responder.done():
                    continue
                if self.brain.pending_direct:
                    self.responder = asyncio.create_task(self._respond(ambient=False))
                elif self.brain.ambient_allowed(len(self.humans()), self.silent_for()):
                    self.responder = asyncio.create_task(self._respond(ambient=True))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log("error", f"[VOICE-BRAIN] tick error: {type(e).__name__}: {e}")

    async def _llm(self, prompt: str, who: str, history: list[dict], extra: str) -> str | None:
        return await query_llm(prompt, who, history, extra, channel_name=self.vc.channel.name)

    async def _respond(self, ambient: bool):
        self.brain.busy = True
        try:
            reply = await self.brain.think([m.display_name for m in self.humans()], ambient=ambient)
            if not reply or not (reply.text or reply.sounds or reply.leave):
                return
            log("info", f"[VOICE-REPLY] {'ambient' if ambient else 'direct'}: {reply.text!r} "
                        f"sounds={reply.sounds} leave={reply.leave}")
            await self.perform(reply)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log("error", f"[VOICE-BRAIN] respond error: {type(e).__name__}: {e}")
            print(f"❌ Voice reply failed: {type(e).__name__}: {e}")
        finally:
            self.brain.busy = False

    # --- audio out ------------------------------------------------------

    async def _wait_for_silence(self, limit: float):
        deadline = time.monotonic() + limit
        while self.anyone_speaking() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)

    async def perform(self, reply: Reply):
        if reply.text:
            await self.say(reply.text)
        for name in reply.sounds[:1]:
            path = next((p for p in self.manager.sounds if p.stem == name), None)
            if path:
                await self.manager.play(self.guild_id, path)
        if reply.leave:
            asyncio.create_task(self.manager.disconnect(self.guild_id, reason="bruh-decided-to-leave"))

    async def say(self, text: str):
        """Synthesize sentence by sentence; play each while the next one is generated."""
        tts = self.manager.tts
        sentences = split_sentences(text)
        if not sentences:
            return
        self.brain.said(text)
        if cfg["VOICE_POST_TRANSCRIPTS"]:
            await self._post(f"🤖 **Bruh:** {text}")
        next_file = asyncio.create_task(tts.synthesize(sentences[0]))
        await self._wait_for_silence(self.brain.s.wait_for_silence)
        unmuted = False
        try:
            for i in range(len(sentences)):
                path = await next_file
                more = i + 1 < len(sentences)
                if more:
                    next_file = asyncio.create_task(tts.synthesize(sentences[i + 1]))
                if path:
                    await self.manager.play(self.guild_id, path, robot_filter(), keep_unmuted=more)
                    unmuted = more
                # Someone started talking over us: don't read out the rest of a long answer.
                if more and cfg["VOICE_STOP_WHEN_INTERRUPTED"] and self.anyone_speaking(0.3):
                    next_file.cancel()
                    log("info", "[VOICE] Interrupted, dropping the rest of the reply")
                    break
        finally:
            if unmuted:
                await self.manager.mute(self.guild_id)

    async def _post(self, text: str):
        try:
            await self.text_channel.send(text[:1990], allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    async def greet(self):
        if cfg["VOICE_LISTEN_ANNOUNCE"]:
            stt = self.manager.stt
            where = (f"speech is transcribed by {stt.provider}" if stt.is_api
                     else "speech is transcribed locally")
            await self._post(f"🎙️ Bruh is listening to this voice channel ({where}, audio is not saved). "
                             "Don't want him to hear you? `/voice-ignore-me`.")
        line = random.choice([s.strip() for s in cfg["VOICE_GREETINGS"].split("|") if s.strip()] or [""])
        if line:
            await self.say(line)

    def status_lines(self) -> list[str]:
        b = self.brain
        return [f"Heard lines: {b.heard}", f"Pending calls: {len(b.pending_direct)}",
                f"Busy: {'yes' if b.busy else 'no'}", f"DAVE decrypt failures: {self.sink.dave_failures}",
                f"Speaking now: {', '.join(str(self.sink.members[u]) for u, t in self.sink.last_voice.items() if time.monotonic() - t < 0.5) or 'nobody'}"]
