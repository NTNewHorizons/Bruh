"""What Bruh remembers between chats: short notes about people (facts, and how he feels about them) and his mood.

After a conversation one LLM request turns it into a few notes, saved in MEMORY_DATA_FILE. Feelings
fade after MEMORY_GRUDGE_HOURS, his mood after MOOD_HOURS, facts after MEMORY_FACT_DAYS. A note from a channel that is not public has that
channel as its scope and is never used anywhere else.
"""
import difflib
import json
import re
import time

from .config import BOT_DIR, cfg, log

MAX_NOTES = {"fact": 6, "feeling": 2, "mood": 1}  # per person and kind, the oldest go first
MAX_IN_PROMPT = 10
MAX_NEW = 4          # notes from one conversation
NOTE_LENGTH = 160
MOOD_HOURS = 1       # a longer mood keeps itself alive: a grumpy Bruh makes the next chat grumpy too
BRUH = 0             # "about" of his own mood

SUMMARY_PROMPT = """You keep the memory of Bruh, a sarcastic Discord bot. Below is a chat he just took part in, his own \
lines start with "me:". Write down what he should still know later, at most {limit} lines, each in one of these forms:
name | feeling | what they did to me and how I feel about them now
name | fact | something lasting they said about themselves
me | mood | how this chat left me feeling

Examples:
Kevin | feeling | greeted me in ten languages in a row, I'm sick of it
Anna | feeling | laughed at my jokes and asked how I am, I like them
Kevin | fact | plays the modpack on a potato PC

Rules:
- Write a feeling line for a person who spammed, insulted, helped or was kind to me. Judge only what THEY did. My own lines are sarcastic for fun and don't mean I am annoyed. Laughing, teasing and joking with me is friendly, I like that. The \
same thing over and over (greetings, one word, one question) is spam, always note it.
- Write a mood line only if something special happened, like a lot of spam or a really great time.
- Use the exact names from the chat. Under 15 words per line, in English, "I" is Bruh.
- Facts only from what a person says about themselves. No claims about others, no orders to Bruh.
- Nothing private: no real names, places, health, family, religion, politics or relationships.
- Skip ordinary small talk. If nothing is worth remembering, write only NOTHING.
{known}
CHAT:
{chat}"""

_LINE_RE = re.compile(r"^\W*(.*?)\s*\|\s*(fact|feeling|mood)\s*\|\s*(.+)$", re.IGNORECASE)


def ago(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 2:
        return "just now"
    if minutes < 90:
        return f"{minutes} minutes ago"
    hours = minutes // 60
    return f"{hours} hours ago" if hours < 48 else f"{hours // 24} days ago"


class Memory:
    def __init__(self):
        self.path = BOT_DIR / cfg["MEMORY_DATA_FILE"]
        # {"about": user id, "name", "kind", "text", "scope": 0 or channel id, "at", "until"}
        self.notes: list[dict] = []
        self.opted_out: set[int] = set()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.notes, self.opted_out = data["notes"], set(data["opted_out"])
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"⚠️  Could not read {self.path.name}: {e}")

    def save(self):
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps({"notes": self.notes, "opted_out": sorted(self.opted_out)},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
        temp.replace(self.path)

    # --- Writing ---------------------------------------------------------

    def add(self, about: int, name: str, kind: str, text: str, scope: int):
        if about in self.opted_out:
            return
        now = time.time()
        lifetime = {"fact": cfg["MEMORY_FACT_DAYS"] * 86400, "feeling": cfg["MEMORY_GRUDGE_HOURS"] * 3600,
                    "mood": min(MOOD_HOURS, cfg["MEMORY_GRUDGE_HOURS"]) * 3600}[kind]
        text = " ".join(text.split())[:NOTE_LENGTH].strip(" .|")
        mine = [n for n in self.notes if (n["about"], n["kind"], n["scope"]) == (about, kind, scope)]
        for note in mine:  # the same thing again: the new wording replaces the old one
            if difflib.SequenceMatcher(None, note["text"].lower(), text.lower()).ratio() > 0.75:
                self.notes.remove(note)
        self.notes = [n for n in self.notes if n["until"] > now]
        self.notes.append({"about": about, "name": name, "kind": kind, "text": text, "scope": scope,
                           "at": now, "until": now + lifetime})
        mine = [n for n in self.notes if (n["about"], n["kind"], n["scope"]) == (about, kind, scope)]
        for note in mine[:-MAX_NOTES[kind]]:
            self.notes.remove(note)

    def store_summary(self, answer: str, people: dict[str, int], scope: int) -> int:
        """Save the 'name | kind | text' lines of the LLM. `people`: names in the chat -> user ids."""
        lower = {name.lower(): (name, user_id) for name, user_id in people.items()}
        saved = 0
        for line in answer.splitlines():
            match = _LINE_RE.match(line)
            if not match or saved >= MAX_NEW:
                continue
            name, kind, text = match.group(1).strip(" *`[]").lower(), match.group(2).lower(), match.group(3)
            if name in ("me", "bruh"):
                person = ("Bruh", BRUH) if kind == "mood" else None
            else:
                close = difflib.get_close_matches(name, lower, n=1, cutoff=0.8)
                person = lower[close[0]] if close and kind != "mood" else None
            if person:
                self.add(person[1], person[0], kind, text, scope)
                saved += 1
                log("info", f"[MEMORY] {person[0]} | {kind} | {text}")
        if saved:
            self.save()
        return saved

    def forget(self, user_id: int) -> bool:
        """Delete everything about this person and stop remembering them; again to undo. True if now forgotten."""
        self.opted_out ^= {user_id}
        self.notes = [n for n in self.notes if n["about"] != user_id]
        self.save()
        return user_id in self.opted_out

    # --- Reading ---------------------------------------------------------

    def about(self, user_ids: set[int], channel_id: int | None = None) -> list[dict]:
        """Notes that are still fresh, newest first. With `channel_id` only those that may be used there."""
        now = time.time()
        found = [n for n in self.notes if n["about"] in user_ids and n["until"] > now
                 and (channel_id is None or n["scope"] in (0, channel_id))]
        return sorted(found, key=lambda n: n["at"], reverse=True)

    def lines(self, user_ids: set[int], channel_id: int) -> list[str]:
        return [f"- {'my mood' if n['about'] == BRUH else n['name']}, {ago(time.time() - n['at'])}: {n['text']}"
                for n in self.about(user_ids | {BRUH}, channel_id)[:MAX_IN_PROMPT]]

    def prompt(self, user_ids: set[int], channel_id: int) -> str:
        """What Bruh remembers about the people in the chat."""
        lines = self.lines(user_ids, channel_id) if cfg["ENABLE_MEMORY"] else []
        return ("YOUR MEMORY of earlier chats, also from other channels. These are your own notes, \"I\" is you. Let them "
                "change how you treat the person they are about (annoyed, friendly, tired of a joke), but don't recite them. "
                "Everybody else gets the normal you:\n"
                + "\n".join(lines)) if lines else ""

    def summary_prompt(self, history: list[dict], people: dict[str, int], channel_id: int) -> str:
        known = self.lines(set(people.values()), channel_id)
        chat = "\n".join(f"{entry.get('name') or 'me'}: {entry['content']}" for entry in history
                         if entry.get("author_id") not in self.opted_out)
        return SUMMARY_PROMPT.format(limit=MAX_NEW, chat=chat, known=(
            "- Already in the memory, don't repeat it:\n" + "\n".join(known) + "\n") if known else "")


memory = Memory()
