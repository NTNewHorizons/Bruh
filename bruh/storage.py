"""Message lists and birthdays, stored as plain files next to bot.py."""
import json
import pathlib

from .config import BOT_DIR, cfg


class MessageLists:
    """The 'default' (random) and 'mention' message lists, one message per line."""

    def __init__(self):
        self.files = {"default": BOT_DIR / cfg["DEFAULT_MSGS_FILE"],
                      "mention": BOT_DIR / cfg["MENTION_MSGS_FILE"]}
        self.default: list[str] = []
        self.mention: list[str] = []
        self.load()

    @staticmethod
    def _read(path: pathlib.Path) -> list[str]:
        if not path.exists():
            print(f"ℹ️  '{path}' not found - creating empty file.")
            path.write_text("", encoding="utf-8")
        lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
        lines = [line for line in lines if line and not line.startswith("#")]
        print(f"✅ Loaded {len(lines)} messages from {path.name}")
        return lines

    def load(self):
        self.default = self._read(self.files["default"])
        self.mention = self._read(self.files["mention"])

    def add(self, message: str, list_type: str) -> bool:
        target = getattr(self, list_type)
        if message in target:
            return False
        target.append(message)
        self.files[list_type].write_text("\n".join(target) + "\n", encoding="utf-8")
        return True


msgs = MessageLists()


# ============================================================
# BIRTHDAY STORE
# ============================================================

MONTHS = ["", "January", "February", "March", "April", "May", "June",
          "July", "August", "September", "October", "November", "December"]
DAYS_IN_MONTH = [0, 31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]


class BirthdayStore:
    """Birthdays persisted as JSON: { "user_id": {"month": int, "day": int} }."""

    def __init__(self):
        self.path = BOT_DIR / cfg["BIRTHDAY_DATA_FILE"]
        self.data: dict[str, dict] = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"⚠️  Could not load birthday data: {e}")

    def _save(self):
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")

    def set(self, user_id: int, month: int, day: int):
        self.data[str(user_id)] = {"month": month, "day": day}
        self._save()

    def remove(self, user_id: int) -> bool:
        if self.data.pop(str(user_id), None) is None:
            return False
        self._save()
        return True

    def get(self, user_id: int) -> dict | None:
        return self.data.get(str(user_id))

    def on(self, month: int, day: int) -> list[int]:
        return [int(uid) for uid, bd in self.data.items() if bd["month"] == month and bd["day"] == day]

    @staticmethod
    def is_valid(month: int, day: int) -> bool:
        return 1 <= month <= 12 and 1 <= day <= DAYS_IN_MONTH[month]


birthdays = BirthdayStore()

