"""The voice "brain": who said what, when Bruh should talk, and what to do with the LLM's answer.

Kept free of Discord and of config.txt so it can be tested on its own: VoiceSession
(bruh/voice_listen.py) feeds it utterances and calls tick() a few times a second.

How it decides to talk (LLMs are bad at "should I speak now?" in a group, so most of it is rules):
  1. Direct: someone says one of the wake words ("брух", "bruh", ...)       -> always answers.
  2. Follow-up: the person Bruh just answered speaks again within a few s  -> answers.
  3. Ambient: everybody has been silent for a moment and something new was said
     -> maybe interjects, rarer the more people are talking, with a cooldown and an hourly-ish cap,
        and the LLM may still say PASS.
Only one answer is prepared at a time; calls that arrive meanwhile are merged into the next one.
An ambient answer that the conversation has moved past is thrown away.
"""
import asyncio
import difflib
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable


@dataclass
class BrainSettings:
    wake_words: list[str] = field(default_factory=lambda: ["брух", "bruh", "брюх", "бруха", "бруху", "брухом"])
    followup_seconds: float = 8.0       # answer the last addressee without a wake word for this long
    gap_seconds: float = 1.5            # silence needed before an ambient interjection
    chattiness: int = 30                # 0 = only when called, 100 = interjects a lot
    ambient_cooldown: float = 45.0      # min seconds between two ambient interjections
    ambient_max_per_window: int = 4     # at most this many ambient interjections ...
    ambient_window: float = 600.0       # ... per this many seconds
    context_seconds: float = 300.0      # how far back the transcript goes
    context_max: int = 40               # and at most this many lines
    stale_after: int = 3                # drop an ambient reply if this many new lines came in meanwhile
    max_reply_chars: int = 300
    wait_for_silence: float = 4.0       # max seconds to wait for people to stop talking before speaking
    reply_sounds: bool = True           # let the LLM add a [SOUND:name] to its replies
    reply_sound_cooldown: float = 180.0 # after such a sound, no new one for this many seconds


@dataclass
class Utterance:
    speaker_id: int          # 0 = Bruh itself
    name: str
    text: str
    t: float = field(default_factory=time.monotonic)


@dataclass
class Reply:
    text: str = ""                          # what to say (may be empty)
    sounds: list[str] = field(default_factory=list)
    leave: bool = False


# Whisper "hears" these in silence and noise (mostly from subtitled YouTube in its training data).
HALLUCINATIONS = [
    r"продолжение следует", r"субтитр", r"dimatorzok", r"спасибо за просмотр", r"подписывайтесь",
    r"ставьте лайк", r"редактор субтитров", r"корректор", r"amara\.org", r"thanks? for watching",
    r"thank you for watching", r"subscribe", r"like and subscribe", r"www\.", r"\.com\b",
    r"^\W*(you|thank you|спасибо|угу|ага|а|м+|э+|хм+)\W*$",
]
_HALLUCINATION_RE = re.compile("|".join(HALLUCINATIONS), re.IGNORECASE)

PASS_WORD = "PASS"
_ACTION_RE = re.compile(r"\[\s*(SOUND|LEAVE)\s*(?::\s*([^\]]*))?\]", re.IGNORECASE)
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF☀-➿️]")


def is_junk(text: str) -> bool:
    """Empty, too short, or a known Whisper hallucination."""
    stripped = re.sub(r"[\W_]+", "", text)
    return len(stripped) < 2 or bool(_HALLUCINATION_RE.search(text))


def _words(text: str) -> list[str]:
    return re.findall(r"[\w']+", text.lower().replace("ё", "е"))


def mentions_wake_word(text: str, wake_words: list[str], cutoff: float = 0.8) -> bool:
    """Fuzzy match, because speech-to-text mangles names ("брух" -> "брюх", "брух," -> "бро ух")."""
    words = _words(text)
    wakes = [w.lower().replace("ё", "е") for w in wake_words if w.strip()]
    for word in words:
        for wake in wakes:
            if word == wake or word.startswith(wake) and len(word) - len(wake) <= 3:
                return True
            if len(word) >= 3 and difflib.SequenceMatcher(None, word, wake).ratio() >= cutoff:
                return True
    # Name split in two by the recogniser ("бр ух"): check neighbouring word pairs.
    pairs = [a + b for a, b in zip(words, words[1:])]
    return any(pair == wake for pair in pairs for wake in wakes)


def parse_reply(raw: str, known_sounds: list[str], max_chars: int = 300) -> Reply:
    """Turn the LLM's text into something speakable plus actions ([SOUND:name], [LEAVE])."""
    reply = Reply()
    raw = (raw or "").strip()
    if not raw or raw.strip(" .!\"'").upper() == PASS_WORD:
        return reply

    lookup = {s.lower(): s for s in known_sounds}
    for kind, arg in _ACTION_RE.findall(raw):
        if kind.upper() == "LEAVE":
            reply.leave = True
            continue
        name = (arg or "").strip().lower()
        match = lookup.get(name) or next(iter(difflib.get_close_matches(name, list(lookup), n=1, cutoff=0.6)), None)
        if match:
            reply.sounds.append(lookup.get(match, match))

    text = _ACTION_RE.sub(" ", raw)
    text = re.sub(r"^\s*\[?bruh\]?\s*:\s*", "", text, flags=re.IGNORECASE)  # "[Bruh]: ..." prefixes
    text = re.sub(r"\*[^*]{0,80}\*", " ", text)   # *stage directions*
    text = re.sub(r"[`_#>~|]", " ", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = _EMOJI_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if text.upper().rstrip(".! ") == PASS_WORD:
        text = ""
    if len(text) > max_chars:
        cut = text[:max_chars]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        text = cut[:end + 1] if end > max_chars // 3 else cut.rsplit(" ", 1)[0] + "..."
    reply.text = text
    return reply


def split_sentences(text: str) -> list[str]:
    """Sentences to synthesize one by one, so the first can play while the next is generated."""
    parts = re.split(r"(?<=[.!?…])\s+", text.strip())
    out: list[str] = []
    for part in parts:
        if out and len(out[-1]) < 25:  # glue very short bits ("Ну." "Да.") to the next one
            out[-1] = f"{out[-1]} {part}"
        elif part:
            out.append(part)
    return out


# LLM call: (prompt, user_identity, history, extra_system_prompt) -> text or None
LlmFn = Callable[[str, str, list[dict], str], Awaitable[str | None]]


class VoiceBrain:
    def __init__(self, settings: BrainSettings, llm: LlmFn, extra_prompt: str = "",
                 sounds: list[str] | None = None, clock: Callable[[], float] = time.monotonic):
        self.s = settings
        self.llm = llm
        self.extra_prompt = extra_prompt
        self.sounds = sounds or []
        self.clock = clock

        self.transcript: deque[Utterance] = deque(maxlen=settings.context_max)
        self.heard = 0                      # total utterances ever heard (for staleness checks)
        self.considered = 0                 # `heard` when ambient was last considered
        self.pending_direct: list[Utterance] = []
        self.last_addressee: int | None = None
        self.last_spoke_at = -1e9
        self.ambient_times: deque[float] = deque()
        self.busy = False                   # set by VoiceSession while an answer is prepared or spoken
        self.last_activity = -1e9           # last time a human said something
        self.last_sound_at = -1e9           # last time a reply came with a sound effect

    # --- input ---------------------------------------------------------

    def hear(self, speaker_id: int, name: str, text: str) -> str | None:
        """A finished utterance from a human. Returns the trigger it caused ('direct' / 'followup') or None."""
        text = text.strip()
        if is_junk(text):
            return None
        now = self.clock()
        u = Utterance(speaker_id, name, text, now)
        self.transcript.append(u)
        self.heard += 1
        self.last_activity = now

        if mentions_wake_word(text, self.s.wake_words):
            self.pending_direct.append(u)
            return "direct"
        if speaker_id == self.last_addressee and now - self.last_spoke_at <= self.s.followup_seconds:
            self.pending_direct.append(u)
            return "followup"
        return None

    def said(self, text: str):
        """Record Bruh's own line."""
        now = self.clock()
        self.transcript.append(Utterance(0, "Bruh", text, now))
        self.last_spoke_at = now

    # --- deciding ------------------------------------------------------

    def ambient_allowed(self, humans: int, silent_for: float, rand: float | None = None) -> bool:
        """Should Bruh consider butting in right now (before asking the LLM)?"""
        s, now = self.s, self.clock()
        if s.chattiness <= 0 or self.busy or self.pending_direct:
            return False
        if self.heard == self.considered or silent_for < s.gap_seconds:
            return False
        if now - self.last_spoke_at < s.ambient_cooldown:
            return False
        while self.ambient_times and now - self.ambient_times[0] > s.ambient_window:
            self.ambient_times.popleft()
        if len(self.ambient_times) >= s.ambient_max_per_window:
            return False
        self.considered = self.heard
        # More people -> fewer interjections. chattiness 30 with 2 people ~ 30%, with 5 people ~ 12%.
        chance = s.chattiness / 100 * 2 / max(2, humans)
        return (random.random() if rand is None else rand) < chance

    def _history(self) -> list[dict]:
        now = self.clock()
        history = []
        for u in self.transcript:
            if now - u.t > self.s.context_seconds:
                continue
            ago = int(now - u.t)
            if u.speaker_id == 0:
                history.append({"role": "assistant", "content": u.text})
            else:
                history.append({"role": "user", "content": f"[{u.name}] ({ago}s ago, voice): {u.text}"})
        return history

    def _system_extra(self, humans: list[str]) -> str:
        parts = [self.extra_prompt.strip()] if self.extra_prompt.strip() else []
        if humans:
            parts.append("People in the voice channel right now: " + ", ".join(humans) + ".")
        if self._sounds_allowed():
            sample = random.sample(self.sounds, min(25, len(self.sounds)))
            parts.append("Rarely, only when it really lands as a joke, you may add ONE sound effect by writing "
                         "[SOUND:name] using one of: " + ", ".join(sample) + ". Most replies have no sound.")
        parts.append("Write [LEAVE] if you want to leave the voice channel.")
        return "\n\n".join(parts)

    def _sounds_allowed(self) -> bool:
        return (bool(self.sounds) and self.s.reply_sounds
                and self.clock() - self.last_sound_at >= self.s.reply_sound_cooldown)

    async def think(self, humans: list[str], ambient: bool = False) -> Reply | None:
        """Ask the LLM for a reply to the pending direct calls (or an ambient interjection)."""
        # The caller (VoiceSession) makes sure only one think() runs at a time.
        heard_at_start = self.heard
        history = self._history()
        if ambient:
            prompt = ("(The voice chat went quiet for a moment. If you have something genuinely funny "
                      f"to add to what was just said, say it in one short sentence. Otherwise reply exactly {PASS_WORD}.)")
            who = "SYSTEM"
        else:
            calls, self.pending_direct = self.pending_direct, []
            if not calls:
                return None
            # The calls are already the last lines of history; repeat them as the prompt.
            for u in reversed(calls):
                if history and history[-1]["role"] == "user" and history[-1]["content"].endswith(u.text):
                    history.pop()
            speakers = list(dict.fromkeys(u.name for u in calls))
            prompt = " / ".join(f"{u.name}: {u.text}" if len(speakers) > 1 else u.text for u in calls)
            who = speakers[0] if len(speakers) == 1 else ", ".join(speakers)
            if len(speakers) > 1:
                prompt = f"(Several people talked to you at once, answer them all in one go.) {prompt}"
            self.last_addressee = calls[-1].speaker_id

        sounds_allowed = self._sounds_allowed()
        raw = await self.llm(prompt, who, history, self._system_extra(humans))
        reply = parse_reply(raw or "", self.sounds, self.s.max_reply_chars)
        if reply.sounds:
            if sounds_allowed:
                self.last_sound_at = self.clock()
            else:
                reply.sounds = []  # the LLM added one anyway (it can still see older ones in the history)
        if ambient:
            if self.heard - heard_at_start >= self.s.stale_after or self.pending_direct:
                return None  # conversation moved on, or someone called us directly meanwhile
            if reply.text or reply.sounds:
                self.ambient_times.append(self.clock())
                self.last_addressee = None
        return reply
