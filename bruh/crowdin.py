"""Crowdin integration: link a Discord account to a Crowdin account by posting a one-time code
in a project Discussion, then hand out roles once the linked user has translated enough words.

API reference: https://support.crowdin.com/developer/api/v2/
"""
import asyncio
import json
import re
import secrets
import time
from dataclasses import dataclass

import aiohttp

from .config import BOT_DIR, cfg, fail, log

CODE_PREFIX = "BRUH-"
PAGE_LIMIT = 500  # Crowdin's maximum page size for list endpoints
REPORT_POLL_SECONDS = 2
REPORT_TIMEOUT_SECONDS = 120


class CrowdinError(Exception):
    pass


# ============================================================
# SETTINGS PARSING
# ============================================================

def parse_role_tiers(raw: str) -> list[tuple[int, int]]:
    """'1000:111,5000:222' -> [(1000, 111), (5000, 222)], sorted by word threshold."""
    tiers = []
    for part in filter(None, (p.strip() for p in raw.split(","))):
        words, sep, role = part.partition(":")
        if not (sep and words.strip().isdigit() and role.strip().isdigit()):
            fail(f"Bad CROWDIN_ROLE_TIERS entry {part!r}: expected words:roleId, e.g. 1000:123456789")
        tiers.append((int(words), int(role)))
    return sorted(tiers)


def parse_discussion_id(url: str) -> int:
    """https://crowdin.com/project/<name>/discussions/123 -> 123."""
    match = re.match(r"https?://\S+/discussions/(\d+)", url.strip())
    if not match:
        fail(f"CROWDIN_DISCUSSION_URL must be the discussion's full link "
             f"(https://crowdin.com/project/<name>/discussions/<id>), got {url!r}")
    return int(match[1])


ROLE_TIERS = parse_role_tiers(cfg["CROWDIN_ROLE_TIERS"]) if cfg["ENABLE_CROWDIN"] else []
DISCUSSION_ID = parse_discussion_id(cfg["CROWDIN_DISCUSSION_URL"]) if cfg["ENABLE_CROWDIN"] else 0


def earned_role_ids(words: int) -> set[int]:
    """Roles a member with this many words should have."""
    earned = [role for threshold, role in ROLE_TIERS if words >= threshold]
    if not cfg["CROWDIN_STACK_ROLES"]:
        earned = earned[-1:]
    return set(earned)


def next_tier(words: int) -> tuple[int, int] | None:
    return next(((t, r) for t, r in ROLE_TIERS if words < t), None)


# ============================================================
# API CLIENT
# ============================================================

class CrowdinClient:
    def __init__(self):
        self.base = cfg["CROWDIN_API_URL"]
        self.project_id = cfg["CROWDIN_PROJECT_ID"]
        self.headers = {"Authorization": f"Bearer {cfg['CROWDIN_TOKEN']}"}
        # None = unknown yet; True = top-members reports need a languageId (one report per language)
        self.report_needs_language: bool | None = None

    async def request(self, session: aiohttp.ClientSession, method: str, path: str, **kwargs) -> dict:
        url = f"{self.base}{path}"
        for attempt in range(4):
            async with session.request(method, url, headers=self.headers, **kwargs) as resp:
                if resp.status == 429 and attempt < 3:  # rate limited: back off and retry
                    await asyncio.sleep(float(resp.headers.get("Retry-After", 2 ** attempt)))
                    continue
                if resp.status == 204:
                    return {}
                body = await resp.text()
                if resp.status >= 400:
                    raise CrowdinError(f"{method} {path} -> HTTP {resp.status}: {body[:300]}")
                return json.loads(body) if body else {}
        raise CrowdinError(f"{method} {path} -> still rate limited after retries")

    async def list_all(self, session: aiohttp.ClientSession, path: str) -> list[dict]:
        """Every item of a paginated list endpoint (unwrapping Crowdin's {"data": {...}} items)."""
        items, offset = [], 0
        while True:
            page = await self.request(session, "GET", path, params={"limit": PAGE_LIMIT, "offset": offset})
            batch = [entry["data"] for entry in page.get("data", [])]
            items += batch
            if len(batch) < PAGE_LIMIT:
                return items
            offset += PAGE_LIMIT

    # --- Discussion verification ---------------------------------------

    def _discussion_path(self) -> str:
        return f"/projects/{self.project_id}/discussions/{DISCUSSION_ID}"

    async def find_code_reply(self, session: aiohttp.ClientSession, code: str) -> dict | None:
        """The discussion reply containing `code`, or None."""
        needle = code.upper()
        for reply in await self.list_all(session, f"{self._discussion_path()}/replies"):
            user = reply.get("user") or {}
            if user.get("id") and needle in (reply.get("text") or "").upper():
                return reply
        return None

    async def delete_reply(self, session: aiohttp.ClientSession, reply_id: int):
        await self.request(session, "DELETE", f"{self._discussion_path()}/replies/{reply_id}")

    # --- Word counts (Top Members report) ------------------------------

    async def _run_report(self, session: aiohttp.ClientSession, schema: dict) -> dict:
        reports = f"/projects/{self.project_id}/reports"
        created = await self.request(session, "POST", reports, json={"name": "top-members", "schema": schema})
        report_id = created["data"]["identifier"]

        deadline = time.monotonic() + REPORT_TIMEOUT_SECONDS
        status = created["data"]["status"]
        while status != "finished":
            if status in ("failed", "canceled", "cancelled") or time.monotonic() > deadline:
                raise CrowdinError(f"Top members report {report_id} ended as {status!r}")
            await asyncio.sleep(REPORT_POLL_SECONDS)
            status = (await self.request(session, "GET", f"{reports}/{report_id}"))["data"]["status"]

        link = (await self.request(session, "GET", f"{reports}/{report_id}/download"))["data"]["url"]
        async with session.get(link) as resp:  # pre-signed URL: no auth header
            resp.raise_for_status()
            return json.loads(await resp.text())

    @staticmethod
    def _words_by_user(report: dict) -> dict[int, int]:
        totals: dict[int, int] = {}
        for row in report.get("data", []):
            user_id = (row.get("user") or {}).get("id")
            if user_id:
                totals[int(user_id)] = totals.get(int(user_id), 0) + int(row.get("translated") or 0)
        return totals

    async def translated_words(self, user_ids: list[int]) -> dict[int, int]:
        """Crowdin user id -> words translated in the project (all time, all languages)."""
        if not user_ids:
            return {}
        schema = {"unit": "words", "format": "json", "userIds": user_ids}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            if self.report_needs_language is not True:
                try:
                    result = self._words_by_user(await self._run_report(session, schema))
                    self.report_needs_language = False
                    return result
                except CrowdinError as e:
                    if self.report_needs_language is False or "languageId" not in str(e):
                        raise
                    self.report_needs_language = True  # fall through to one report per language

            project = await self.request(session, "GET", f"/projects/{self.project_id}")
            totals: dict[int, int] = {}
            for language in project["data"].get("targetLanguageIds", []):
                report = await self._run_report(session, {**schema, "languageId": language})
                for user_id, words in self._words_by_user(report).items():
                    totals[user_id] = totals.get(user_id, 0) + words
            return totals


# ============================================================
# LINK STORE + PENDING CODES
# ============================================================

@dataclass
class PendingCode:
    code: str
    expires: float


class CrowdinLinks:
    """Links persisted as JSON:
    { "discord_id": {"crowdin_id": int, "username": str, "words": int, "linked_at": int} }."""

    def __init__(self):
        self.path = BOT_DIR / cfg["CROWDIN_DATA_FILE"]
        self.data: dict[str, dict] = {}
        self.pending: dict[int, PendingCode] = {}  # discord id -> code, in memory only
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"⚠️  Could not load Crowdin links: {e}")

    def save(self):
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")

    def get(self, discord_id: int) -> dict | None:
        return self.data.get(str(discord_id))

    def owner_of(self, crowdin_id: int) -> int | None:
        return next((int(uid) for uid, link in self.data.items() if link["crowdin_id"] == crowdin_id), None)

    def link(self, discord_id: int, crowdin_id: int, username: str):
        self.data[str(discord_id)] = {"crowdin_id": crowdin_id, "username": username,
                                      "words": 0, "linked_at": int(time.time())}
        self.pending.pop(discord_id, None)
        self.save()

    def unlink(self, discord_id: int) -> dict | None:
        link = self.data.pop(str(discord_id), None)
        if link is not None:
            self.save()
        return link

    def code_for(self, discord_id: int) -> PendingCode:
        """The user's current code, or a fresh one if it expired."""
        pending = self.pending.get(discord_id)
        if not pending or pending.expires < time.time():
            code = CODE_PREFIX + secrets.token_hex(4).upper()
            pending = PendingCode(code, time.time() + cfg["CROWDIN_CODE_TTL_MINUTES"] * 60)
            self.pending[discord_id] = pending
        return pending


crowdin_links = CrowdinLinks()
crowdin = CrowdinClient()


async def verify(discord_id: int) -> tuple[bool, str]:
    """Look for the user's code in the discussion and link the account. Returns (ok, message)."""
    pending = crowdin_links.pending.get(discord_id)
    if not pending or pending.expires < time.time():
        return False, "⌛ Your code expired. Run `/crowdin link` again to get a new one."

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        reply = await crowdin.find_code_reply(session, pending.code)
        if reply is None:
            return False, (f"🔍 Couldn't find `{pending.code}` in the discussion yet. Post it as a reply "
                           f"there ({cfg['CROWDIN_DISCUSSION_URL']}), then try again.")

        user = reply["user"]
        crowdin_id, username = int(user["id"]), user.get("username") or str(user["id"])
        owner = crowdin_links.owner_of(crowdin_id)
        if owner is not None and owner != discord_id:
            return False, f"❌ Crowdin account **{username}** is already linked to another Discord account."

        crowdin_links.link(discord_id, crowdin_id, username)
        log("info", f"[CROWDIN-LINK] Discord {discord_id} linked to Crowdin {username} ({crowdin_id})")

        if cfg["CROWDIN_DELETE_VERIFICATION_REPLIES"]:
            try:
                await crowdin.delete_reply(session, reply["id"])
            except Exception as e:
                log("warning", f"[CROWDIN-LINK] Could not delete verification reply {reply['id']}: {e}")
    return True, f"✅ Linked to Crowdin account **{username}**!"
