"""When Bruh sleeps: at night (SLEEP_HOURS) and for random naps. Only his chatting sleeps, commands and
moderation keep working. A ping wakes him up, but it takes him a moment."""
import asyncio
import random
import re
import time
from datetime import datetime, timedelta
from typing import Awaitable, Callable

import discord

from .config import cfg, fail, log

WAKE_SECONDS = (20, 90)       # how long a ping needs to wake him
NAP_MINUTES = (20, 60)
AWAKE_AFTER_TALK = 30 * 60    # he doesn't fall asleep this many seconds after talking to somebody
SLEEPY_SECONDS = 5 * 60       # after being woken up

WAKE_WORDS = ("wut", "huh", "wha", "what", "hm?", "im awake im awake", "who pinged me")
WAKE_WORDS_RU = ("чо", "а", "ммм чо", "чего", "я не сплю", "кто меня звал")


def night_hours(raw: str) -> tuple[int, int] | None:
    """'1-9' -> (1, 9)."""
    if not raw.strip():
        return None
    match = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", raw)
    if not match or not all(int(hour) <= 23 for hour in match.groups()):
        fail(f"SLEEP_HOURS must look like 1-9 (UTC hours, 0 to 23), got '{raw}'.")
    return int(match.group(1)), int(match.group(2))


def night_end(now: datetime, hours: tuple[int, int] | None) -> datetime | None:
    """When the current night is over, or None if it is day."""
    if not hours or hours[0] == hours[1]:
        return None
    start, end = hours
    is_night = start <= now.hour < end if start < end else now.hour >= start or now.hour < end
    if not is_night:
        return None
    morning = now.replace(hour=end, minute=0, second=0, microsecond=0)
    return morning if morning > now else morning + timedelta(days=1)


class SleepCycle:
    def __init__(self, bot: discord.Client, can_sleep: Callable[[], bool]):
        self.bot = bot
        self.can_sleep = can_sleep
        self.hours = night_hours(cfg["SLEEP_HOURS"])
        self.until: datetime | None = None
        self.waking_at: float | None = None  # a ping came in, he wakes up at this moment
        self.woken_at = -1e9
        self.last_talk = time.monotonic()  # awake for a while after a restart

    @property
    def asleep(self) -> bool:
        return self.until is not None

    def talked(self):
        self.last_talk = time.monotonic()

    async def show(self):
        """Idle and "sleeping" while asleep. Not offline: that would look like a crash."""
        activity = discord.CustomActivity("sleeping") if self.asleep else None
        await self.bot.change_presence(status=discord.Status.idle if self.asleep else discord.Status.online,
                                       activity=activity)

    async def wake_up(self, reason: str):
        self.until = self.waking_at = None
        log("info", f"[SLEEP] Bruh is awake ({reason})")
        await self.show()

    async def tick(self):
        """Called every few minutes: fall asleep or wake up when it is time."""
        now = discord.utils.utcnow()
        if self.asleep:
            if now >= self.until and self.waking_at is None:
                await self.wake_up("slept enough")
            return
        if time.monotonic() - self.last_talk < AWAKE_AFTER_TALK or not self.can_sleep():
            return
        morning = night_end(now, self.hours)
        if morning:
            self.until = morning + timedelta(minutes=random.uniform(0, 45))
        elif random.uniform(0, 100) < cfg["SLEEP_NAP_CHANCE"]:
            self.until = now + timedelta(minutes=random.uniform(*NAP_MINUTES))
        else:
            return
        log("info", f"[SLEEP] Bruh sleeps until {self.until:%H:%M} UTC")
        await self.show()

    async def get_up(self, message: discord.Message, say: Callable[[discord.Message, str], Awaitable]):
        """Let a ping wake him: wait a bit, then the first one to get here makes him say "wut"."""
        if not self.asleep:
            return
        if self.waking_at is None:
            self.waking_at = time.monotonic() + random.uniform(*WAKE_SECONDS)
        while self.asleep and (left := self.waking_at - time.monotonic()) > 0:
            await asyncio.sleep(left)
        if not self.asleep:
            return
        self.woken_at = self.last_talk = time.monotonic()
        await self.wake_up(f"pinged by {message.author}")
        is_russian = re.search(r"[а-яё]", message.content, re.IGNORECASE)
        await say(message, random.choice(WAKE_WORDS_RU if is_russian else WAKE_WORDS))

    def prompt(self) -> str:
        """The time and how awake he is."""
        now = discord.utils.utcnow()
        parts = [f"It is {now:%A, %H:%M} UTC now. Mention the time only if it matters."]
        if time.monotonic() - self.woken_at <= SLEEPY_SECONDS:
            parts.append("You were asleep and a ping has just woken you up. Be a bit sleepy, but not annoyed.")
        elif cfg["ENABLE_SLEEP"] and self.hours:
            if night_end(now, self.hours):
                parts.append("It is your bedtime, you are only still up because people talk to you.")
            elif night_end(now + timedelta(hours=1), self.hours):
                parts.append("You go to bed in less than an hour.")
        return " ".join(parts)
