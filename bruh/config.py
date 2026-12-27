"""Settings from config.txt and secrets from .env (with defaults), the chat logger and tiny shared helpers."""
import logging
import os
import pathlib
import shutil
import sys

import discord

BOT_DIR = pathlib.Path(__file__).resolve().parent.parent  # the folder bot.py lives in
CONFIG_FILE = BOT_DIR / "config.txt"
CONFIG_EXAMPLE = BOT_DIR / "config.example.txt"
ENV_FILE = BOT_DIR / ".env"
ENV_EXAMPLE = BOT_DIR / ".env.example"
PROMPT_FILE = BOT_DIR / "PROMPT.txt"

DISCORD_LIMIT = 1990
SOUND_EXTENSIONS = {".mp3", ".ogg", ".wav", ".flac"}

# ============================================================
# CONFIGURATION
# ============================================================

# Every setting with its default. The type of the default decides how the
# value in config.txt is parsed (bool / int / str). See config.example.txt.
DEFAULTS = {
    # Core
    "COMMAND_PREFIX": "/", "GUILD_ID": 0,
    "DEFAULT_MSGS_FILE": "default_msgs.txt", "MENTION_MSGS_FILE": "mention_msgs.txt",
    "COMMANDS_FOLDER": "commands",
    # Channels / roles / users
    "SUGGESTION_CHANNEL_ID": 0, "AUTO_THREAD_CHANNEL_ID": 0, "CHICKEN_OUT_CHANNEL_ID": 0,
    "HONEYPOT_CHANNEL_ID": 0, "SUGGESTION_PING_ROLE_ID": 0, "AUTHORIZED_USER_ID": 0,
    # Feature toggles
    "ENABLE_RANDOM_MESSAGES": True, "ENABLE_MENTION_RESPONSES": True, "ENABLE_REPLY_TO_MESSAGE": True,
    "ENABLE_AUTO_THREAD": False, "ENABLE_CHICKEN_OUT": True, "ENABLE_SUGGESTIONS": True,
    "ENABLE_HONEYPOT": False, "ENABLE_GREETING": False,
    # Behavior
    "RANDOM_MESSAGE_CHANCE": 100, "CHICKEN_OUT_TIMEOUT": 900,
    "CHICKENED_OUT_MSG": "https://tenor.com/view/walk-away-gif-8390063",
    "GREETING_CHANNEL_ID": 0,
    "ENABLE_ATTENTION_WINDOW": False, "ATTENTION_WINDOW_SECONDS": 300, "LLM_DEBOUNCE_SECONDS": 2,
    # Shitpost
    "ENABLE_SHITPOST": False, "SHITPOST_CHANNEL_ID": 0, "SHITPOST_INTERVAL_MINUTES": 60,
    "SHITPOST_LLM_EXTRA_PROMPT": "",
    # Dead chat
    "ENABLE_DEAD_CHAT": False, "DEAD_CHAT_CHANNEL_IDS": "", "DEAD_CHAT_QUIET_HOURS": 8, "DEAD_CHAT_MAX_DAYS": 5,
    # Joining in, memory, sleep
    "ENABLE_JOIN_IN": False, "JOIN_IN_CHANNEL_IDS": "", "JOIN_IN_MAX_PER_DAY": 4, "JOIN_IN_CHECK_MINUTES": 10,
    "JOIN_IN_AWAY_HOURS": 4,
    "ENABLE_MEMORY": False, "MEMORY_GRUDGE_HOURS": 6, "MEMORY_FACT_DAYS": 30, "MEMORY_DATA_FILE": "memory.json",
    "ENABLE_SLEEP": False, "SLEEP_HOURS": "", "SLEEP_NAP_CHANCE": 2,
    # Birthdays
    "ENABLE_BIRTHDAYS": False, "BIRTHDAY_CHANNEL_ID": 0, "BIRTHDAY_PING_ROLES": "",
    "BIRTHDAY_CHECK_HOUR": 0, "BIRTHDAY_MESSAGE": "Happy Birthday {name}!",
    "BIRTHDAY_DATA_FILE": "birthday_data.json",
    # LLM
    "ENABLE_LLM": False, "LLM_PROVIDER": "ollama", "LLM_BASE_URL": "",
    "LLM_MODEL": "mistral", "LLM_SYSTEM_PROMPT": "", "LLM_MAX_TOKENS": 200, "LLM_TIMEOUT": 30,
    "LLM_FALLBACK_ON_ERROR": True, "LLM_FALLBACK_MSG": "", "LLM_TYPING_INDICATOR": True,
    "LLM_PERCENTAGE": False, "LLM_PERCENTAGE_VALUE": 75, "LLM_CONTEXT_MESSAGES": 20,
    "LLM_CONTEXT_MAX_AGE_HOURS": 6, "LLM_MAX_MESSAGES": 3, "LLM_TYPING_SPEED": 15, "LLM_TYPO_CHANCE": 1000, "LLM_IGNORE_MAX_MINUTES": 15,
    "LLM_RETRY_UNTIL_SUCCESS": False, "LLM_RETRY_MAX_MINUTES": 60,
    "ENABLE_LLM_EMOJIS": True, "LLM_EMOJI_LIMIT": 60, "ENABLE_LLM_MEDIA": True, "LLM_MEDIA_COOLDOWN": 60,
    "LLM_DESCRIBE_MODEL": "", "MEDIA_DATA_FILE": "media_data.json",
    "ENABLE_LLM_VISION": False, "LLM_VISION_MAX_MB": 10,
    # Logging
    "ENABLE_LOGGING": True, "LOG_DIR": "logs", "LOG_FILE": "chat.log",
    # Heartbeat
    "HEARTBEAT_URL": "", "HEARTBEAT_INTERVAL_SECONDS": 180,
    # Voice
    "ENABLE_VOICE": False, "SOUNDS_FOLDER": "sounds", "ENABLE_VOICE_SOUNDS": True,
    "VOICE_SOUND_INTERVAL_BASE": 45, "VOICE_SOUND_INTERVAL_VARIANCE": 20,
    "VOICE_ALONE_DISCONNECT_SECONDS": 30,
    "ENABLE_VOICE_SPONTANEOUS": True, "VOICE_SPONTANEOUS_CHECK_INTERVAL": 300,
    "VOICE_SPONTANEOUS_JOIN_CHANCE": 25, "VOICE_SPONTANEOUS_MIN_STAY": 60,
    "VOICE_SPONTANEOUS_MAX_STAY": 300,
    # Voice: listening & talking (see requirements-voice.txt)
    "ENABLE_VOICE_LISTEN": False, "VOICE_IGNORE_FILE": "voice_ignore.json",
    "VOICE_LISTEN_ANNOUNCE": True, "VOICE_POST_TRANSCRIPTS": False, "VOICE_GREETINGS": "",
    "VOICE_WAKE_WORDS": "", "VOICE_FOLLOWUP_SECONDS": 8, "VOICE_CHATTINESS": 30,
    "VOICE_AMBIENT_COOLDOWN": 45, "VOICE_AMBIENT_MAX_PER_10MIN": 4, "VOICE_MAX_REPLY_CHARS": 300,
    "VOICE_REPLY_SOUNDS": True, "VOICE_REPLY_SOUND_COOLDOWN": 180,
    "VOICE_STOP_WHEN_INTERRUPTED": True, "VOICE_LLM_EXTRA_PROMPT": "",
    "VOICE_VAD_AGGRESSIVENESS": 2, "VOICE_END_SILENCE_MS": 700, "VOICE_MIN_SPEECH_MS": 300,
    "VOICE_STT_PROVIDER": "faster_whisper", "VOICE_STT_MODEL": "", "VOICE_STT_DEVICE": "auto",
    "VOICE_STT_COMPUTE_TYPE": "", "VOICE_STT_LANGUAGE": "", "VOICE_STT_PROMPT": "",
    "VOICE_STT_URL": "",
    "VOICE_TTS_PROVIDER": "qwen3", "VOICE_TTS_MODEL": "", "VOICE_TTS_VOICE": "",
    "VOICE_TTS_REFERENCE": "voice/primm_slim.wav", "VOICE_TTS_REFERENCE_TEXT": "",
    "VOICE_TTS_LANGUAGE": "", "VOICE_TTS_DEVICE": "auto", "VOICE_TTS_URL": "", "VOICE_TTS_CACHE_FOLDER": "voice/cache",
    "VOICE_ROBOT_FILTER": "default",
    # Crowdin
    "ENABLE_CROWDIN": False, "CROWDIN_API_URL": "https://api.crowdin.com/api/v2",
    "CROWDIN_PROJECT_ID": 0, "CROWDIN_DISCUSSION_URL": "",
    "CROWDIN_ROLE_TIERS": "", "CROWDIN_STACK_ROLES": True,
    "CROWDIN_SYNC_INTERVAL_MINUTES": 60, "CROWDIN_CODE_TTL_MINUTES": 30,
    "CROWDIN_DELETE_VERIFICATION_REPLIES": True, "CROWDIN_ANNOUNCE_CHANNEL_ID": 0,
    "CROWDIN_ANNOUNCE_MESSAGE": "{mention} translated {words} words on Crowdin and earned **{role}**!",
    "CROWDIN_DATA_FILE": "crowdin_links.json",
}

DEFAULT_SYSTEM_PROMPT = (
    "You are Bruh - a sarcastic Discord bot. Speak ONLY as yourself. Never write lines for other "
    "users. Never simulate conversations. Raw answer only. 1-3 sentences max."
)

PROVIDER_URLS = {
    "ollama": "http://localhost:11434",
    "ollama_cloud": "https://ollama.com",
    "lmstudio": "http://localhost:1234",
    "openai": "https://api.openai.com",
    "anthropic": "https://api.anthropic.com",
    "groq": "https://api.groq.com/openai",
    "openrouter": "https://openrouter.ai/api",
    "gemini": "https://generativelanguage.googleapis.com",
    "openai_compat": "http://localhost:8080",
    "openmodel": "https://api.openmodel.ai",
}
OPENAI_COMPATIBLE = {"openai", "lmstudio", "groq", "openrouter", "openai_compat"}


def fail(msg: str):
    print(f"❌ {msg}")
    sys.exit(1)


def parse_value(key: str, value: str):
    default = DEFAULTS.get(key)
    if isinstance(default, bool):  # check bool before int: bool is a subclass of int
        return value.lower() in ("true", "1", "yes", "on")
    if isinstance(default, int):
        try:
            return int(value) if value else 0
        except ValueError:
            fail(f"{key} must be a number, got '{value}'. Fix {CONFIG_FILE.name}.")
    return value


# Secrets come from environment variables or .env, never from config.txt.
SECRET_KEYS = ("TOKEN", "LLM_API_KEY", "CROWDIN_TOKEN", "VOICE_STT_API_KEY", "VOICE_TTS_API_KEY")
TOKEN_PLACEHOLDER = "YOUR_BOT_TOKEN_HERE"


def is_set(value: str | None) -> bool:
    return bool(value) and value != TOKEN_PLACEHOLDER


def parse_line(line: str) -> tuple[str, str] | None:
    """'KEY=value' -> (KEY, value); None for blank lines and # comments."""
    line = line.strip()
    if line.startswith("export "):
        line = line[len("export "):]
    if not line or line.startswith("#") or "=" not in line:
        return None
    key, _, value = line.partition("=")
    return key.strip(), value.strip().strip("\"'")


def read_key_values(path: pathlib.Path) -> dict[str, str]:
    return dict(pair for pair in map(parse_line, path.read_text(encoding="utf-8").splitlines()) if pair)


def raw_value(line: str) -> str:
    """The text after '=' exactly as written (quotes kept), for writing a value back."""
    return line.partition("=")[2].strip()


def tidy_file(target: pathlib.Path, template: pathlib.Path):
    """Rewrite `target` (config.txt or .env) in its template's layout: the template's sections and
    comments, with the user's values filled in. New settings appear with their defaults, settings
    Bruh no longer knows are dropped. The previous file is kept as <name>.bak."""
    if not (target.exists() and template.exists()):
        return
    old_lines = target.read_text(encoding="utf-8").splitlines()
    user = {pair[0]: raw_value(line) for line in old_lines if (pair := parse_line(line))}

    template_keys, new_lines = set(), []
    for line in template.read_text(encoding="utf-8").splitlines():
        pair = parse_line(line)
        if pair:
            template_keys.add(pair[0])
            if pair[0] in user:
                line = f"{pair[0]}={user[pair[0]]}"
        new_lines.append(line)

    if new_lines == old_lines:
        return
    added = sorted(template_keys - user.keys())
    removed = sorted(user.keys() - template_keys)
    backup = target.with_name(target.name + ".bak")
    shutil.copyfile(target, backup)
    target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    print(f"🧹 Tidied {target.name} to match {template.name} (old file saved as {backup.name}).")
    if added:
        print(f"   ➕ New settings with defaults: {', '.join(added)}")
    if removed:
        print(f"   ➖ Removed unknown settings: {', '.join(removed)}")


def migrate_secrets_to_env():
    """Older Bruh versions kept TOKEN / LLM_API_KEY in config.txt. Move them into .env
    (creating it from .env.example if needed) and comment them out in config.txt."""
    config_lines = CONFIG_FILE.read_text(encoding="utf-8").splitlines()
    found = {pair[0]: pair[1] for pair in map(parse_line, config_lines)
             if pair and pair[0] in SECRET_KEYS and is_set(pair[1])}
    if not found:
        return

    env_source = ENV_FILE if ENV_FILE.exists() else ENV_EXAMPLE
    env_lines = env_source.read_text(encoding="utf-8").splitlines()
    env_values = dict(pair for pair in map(parse_line, env_lines) if pair)

    moved = {}
    for key, value in found.items():
        if is_set(env_values.get(key)) and env_values[key] != value:
            print(f"⚠️  {key} is set differently in {CONFIG_FILE.name} and {ENV_FILE.name}. "
                  f"Using {ENV_FILE.name}; remove the old line from {CONFIG_FILE.name} yourself.")
            continue
        moved[key] = value
    if not moved:
        return

    # Write .env first, so a crash in between can never lose the secret.
    pending = dict(moved)
    for i, line in enumerate(env_lines):
        pair = parse_line(line)
        if pair and pair[0] in pending:
            env_lines[i] = f"{pair[0]}={pending.pop(pair[0])}"
    env_lines += [f"{key}={value}" for key, value in pending.items()]
    ENV_FILE.write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    for i, line in enumerate(config_lines):
        pair = parse_line(line)
        if pair and pair[0] in moved:
            config_lines[i] = f"# {pair[0]} was moved to {ENV_FILE.name}"
    CONFIG_FILE.write_text("\n".join(config_lines) + "\n", encoding="utf-8")
    print(f"🔐 Moved {', '.join(moved)} from {CONFIG_FILE.name} to {ENV_FILE.name}.")


def create_missing_templates():
    """First run: copy the templates, then exit so the user can fill them in."""
    created = []
    for target, template in ((CONFIG_FILE, CONFIG_EXAMPLE), (ENV_FILE, ENV_EXAMPLE)):
        if not target.exists():
            shutil.copyfile(template, target)
            created.append(target.name)
    if created:
        print(f"❌ {' and '.join(created)} not found. Created from the templates.")
        print("✅ Fill in your values (bot token goes in .env) and restart.")
        sys.exit(1)


def load_secrets(config_values: dict[str, str]) -> dict[str, str]:
    """Real environment variables win over .env, which wins over a leftover line in config.txt."""
    env_file = read_key_values(ENV_FILE) if ENV_FILE.exists() else {}
    candidates = (os.environ.get, env_file.get, config_values.get)
    return {key: next((v for get in candidates if is_set(v := get(key))), "") for key in SECRET_KEYS}


def load_config() -> dict:
    if CONFIG_FILE.exists():
        migrate_secrets_to_env()
        tidy_file(CONFIG_FILE, CONFIG_EXAMPLE)
    tidy_file(ENV_FILE, ENV_EXAMPLE)
    if not (CONFIG_FILE.exists() and (ENV_FILE.exists() or os.environ.get("TOKEN"))):
        create_missing_templates()

    values = read_key_values(CONFIG_FILE)
    config = dict(DEFAULTS)
    config.update({key: parse_value(key, value) for key, value in values.items() if key not in SECRET_KEYS})
    config.update(load_secrets(values))

    if not config["TOKEN"]:
        fail(f"TOKEN is not set. Put your bot token in {ENV_FILE.name}: TOKEN=...")
    if config["RANDOM_MESSAGE_CHANCE"] < 1:
        fail("RANDOM_MESSAGE_CHANCE must be at least 1.")
    if not 0 <= config["LLM_PERCENTAGE_VALUE"] <= 100:
        fail("LLM_PERCENTAGE_VALUE must be between 0 and 100.")
    if not 0 <= config["BIRTHDAY_CHECK_HOUR"] <= 23:
        fail("BIRTHDAY_CHECK_HOUR must be between 0 and 23.")

    if config["ENABLE_CROWDIN"]:
        missing = [key for key in ("CROWDIN_TOKEN", "CROWDIN_PROJECT_ID", "CROWDIN_DISCUSSION_URL",
                                   "CROWDIN_ROLE_TIERS") if not config[key]]
        if missing:
            fail(f"ENABLE_CROWDIN=true but {', '.join(missing)} not set "
                 f"(CROWDIN_TOKEN goes in {ENV_FILE.name}, the rest in {CONFIG_FILE.name}).")
    config["CROWDIN_API_URL"] = config["CROWDIN_API_URL"].rstrip("/")

    config["LLM_PROVIDER"] = config["LLM_PROVIDER"].lower()
    if not config["LLM_BASE_URL"]:
        config["LLM_BASE_URL"] = PROVIDER_URLS.get(config["LLM_PROVIDER"], PROVIDER_URLS["ollama"])
    config["LLM_BASE_URL"] = config["LLM_BASE_URL"].rstrip("/")

    # PROMPT.txt wins over the inline LLM_SYSTEM_PROMPT.
    prompt = PROMPT_FILE.read_text(encoding="utf-8").strip() if PROMPT_FILE.exists() else ""
    if prompt:
        print(f"✅ Loaded system prompt from {PROMPT_FILE.name} ({len(prompt)} chars)")
    config["LLM_SYSTEM_PROMPT"] = prompt or config["LLM_SYSTEM_PROMPT"] or DEFAULT_SYSTEM_PROMPT
    return config


cfg = load_config()

# Guild used for guild-scoped slash commands (instant sync). None = global.
GUILD = discord.Object(id=cfg["GUILD_ID"]) if cfg["GUILD_ID"] else None


# ============================================================
# LOGGING
# ============================================================

def setup_logger() -> logging.Logger | None:
    if not cfg["ENABLE_LOGGING"]:
        return None
    log_dir = BOT_DIR / cfg["LOG_DIR"]
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / cfg["LOG_FILE"]

    logger = logging.getLogger("bruh_bot")
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter("[%(asctime)s] %(levelname)s | %(message)s", "%Y-%m-%d %H:%M:%S")

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(fmt)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(fmt)
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)

    print(f"📝 Logging to {log_path}")
    return logger


chat_log = setup_logger()


def log(level: str, text: str):
    """Write to the chat log; no-op if logging is disabled."""
    if chat_log:
        getattr(chat_log, level)(text)



def clip(text: str) -> str:
    """Trim text to fit in one Discord message."""
    return text if len(text) <= DISCORD_LIMIT else text[:DISCORD_LIMIT] + "..."


def channel_label(channel) -> str:
    return f"#{channel.name}" if hasattr(channel, "name") else "DM"

