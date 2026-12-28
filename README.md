# 🤖 Bruh Bot

> A single-file Discord bot for random responses and community interactions.

| | |
|---|---|
| **Language** | Python 3.10+ |
| **Library** | discord.py 2.x |
| **Config** | `config.txt` (settings) + `.env` (secrets) |
| **Prefix** | `!` (configurable) |

---

## Table of Contents

1. [Overview](#1-overview)
2. [Requirements](#2-requirements)
3. [Installation & First Run](#3-installation--first-run)
4. [Configuration Reference](#4-configuration-reference)
5. [Message Files](#5-message-files)
6. [Features](#6-features)
   - [6.1 Random Messages](#61-random-messages)
   - [6.2 Mention Responses](#62-mention-responses)
   - [6.3 Message Suggestions](#63-message-suggestions)
   - [6.4 Auto-Thread Channel](#64-auto-thread-channel)
   - [6.5 Chicken Out Detection](#65-chicken-out-detection)
   - [6.6 !hbm Command](#66-hbm-command)
   - [6.7 Crowdin Translator Roles](#67-crowdin-translator-roles)
   - [6.8 Voice Listening & Talking](#68-voice-listening--talking)
7. [Commands Reference](#7-commands-reference)
8. [Folder Structure](#8-folder-structure)
9. [Troubleshooting](#9-troubleshooting)

---

## 1. Overview

Bruh Bot is a Discord bot written in Python using `discord.py` 2.x (`bot.py` plus a small `bruh/` package). It is designed to be lightweight and easy to self-host - settings live in a plain-text file (`config.txt`), secrets such as the bot token live in `.env`, and no database is required.

Its core purpose is to add personality to a Discord server: it fires off random text responses, reacts to mentions, auto-threads posts in designated channels, and includes a small community feature set.

| Feature | Description | Toggle |
|---|---|---|
| Random Messages | Randomly replies to any message based on a configured probability | `ENABLE_RANDOM_MESSAGES` |
| Mention Responses | Replies whenever the bot is @mentioned | `ENABLE_MENTION_RESPONSES` |
| Message Suggestions | Members can suggest new messages; a moderator approves/rejects them | `ENABLE_SUGGESTIONS` |
| Auto-Thread | Auto-creates a thread and adds reactions to posts in a channel | `ENABLE_AUTO_THREAD` |
| Chicken Out | Detects members who leave shortly after joining and posts a gif | `ENABLE_CHICKEN_OUT` |
| !hbm | Sends `misc/hbm.png` to the current channel | *(prefix command)* |
| Make it a Quote | Right-click a message → Apps → turns it into a quote image with the author's avatar | *(always on)* |
| Crowdin Roles | Members link their Crowdin account and get roles for translated words | `ENABLE_CROWDIN` |
| Voice Talking | Hears people in voice, answers out loud in a cloned voice (local or API) | `ENABLE_VOICE_LISTEN` |

---

## 2. Requirements

- **Python 3.10 or later** - required for the `X | Y` type union syntax used throughout the code.
- **discord.py 2.4 or later** - the async Discord library (`pip install -r requirements.txt`).
- **A Discord Bot Token** - from the [Discord Developer Portal](https://discord.com/developers/applications).
- The bot needs the **MESSAGE CONTENT** and **SERVER MEMBERS** Privileged Gateway Intents enabled in the Developer Portal.

> **⚠️ Important:** Privileged intents must be turned **ON** in the Developer Portal under **Bot → Privileged Gateway Intents**, otherwise the bot will fail to start.

---

## 3. Installation & First Run

### Install dependencies

```bash
pip install discord.py

# or with a virtual environment:
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install discord.py
```

### Generate config

Run the bot once with no `config.txt` / `.env` present - it will copy `config.example.txt` and `.env.example` and exit:

```bash
python bot.py
```

Output:
```
❌ config.txt and .env not found. Created from the templates.
✅ Fill in your values (bot token goes in .env) and restart.
```

### Edit .env and config.txt

Put your secrets in `.env` (it is git-ignored, so the token never ends up in the repo):

- `TOKEN` - your bot token.
- `LLM_API_KEY` - only if your LLM provider needs one.

Real environment variables with the same names override `.env`, which is handy for Docker or systemd.
**Upgrading from an older Bruh?** If your `config.txt` still contains `TOKEN` / `LLM_API_KEY`, the bot moves them into `.env` automatically on startup (creating `.env` if needed) and comments the old lines out. If `.env` already holds a *different* value, `.env` wins and the bot leaves `config.txt` alone and tells you to clean it up.

Then open `config.txt` and fill in at minimum:

- `AUTHORIZED_USER_ID` - your Discord user ID (right-click your name → Copy User ID with Developer Mode on).
- Any channel/role IDs for the features you want to enable.

### Start the bot

```bash
python bot.py
```

Successful start output:
```
🚀 Starting Bruh Bot...
✅ Loaded 12 messages from default_msgs.txt
✅ Loaded 8 messages from mention_msgs.txt
✅ BruhBot#1234 is online!
🔄 Slash commands synced.
```

---

## 4. Configuration Reference

All settings live in `config.txt` next to `bot.py` (secrets go in `.env`, see above). Lines beginning with `#` are ignored. Values do **not** need to be quoted.

> **ℹ️ Auto-tidy:** on every start, `config.txt` is rewritten to match the layout of `config.example.txt`: same sections and comments, with your values kept. Settings added in a new Bruh version appear with their defaults, and settings Bruh no longer uses (plus your own comments and stray lines) are removed. The console lists what was added or removed, and the previous file is saved as `config.txt.bak`. If the file already matches, it is left alone. `.env` is tidied the same way against `.env.example` (backup: `.env.bak`, git-ignored because it holds your secrets).

### Core

| Key | Description |
|---|---|
| `TOKEN` | Your Discord bot token **(required, set in `.env`)**. |
| `COMMAND_PREFIX` | Prefix for text commands. Default: `/` |

### Message Files

| Key | Description |
|---|---|
| `DEFAULT_MSGS_FILE` | Path to the random response messages file. Default: `default_msgs.txt` |
| `MENTION_MSGS_FILE` | Path to the mention response messages file. Default: `mention_msgs.txt` |

### Channel IDs

| Key | Description |
|---|---|
| `SUGGESTION_CHANNEL_ID` | Channel where suggestion embeds are posted for review. |
| `AUTO_THREAD_CHANNEL_ID` | Channel where every new message gets an auto-thread. |
| `CHICKEN_OUT_CHANNEL_ID` | Channel where chicken-out alerts are posted. |

### Role & User IDs

| Key | Description |
|---|---|
| `SUGGESTION_PING_ROLE_ID` | Role that gets pinged when a new suggestion arrives. |
| `AUTHORIZED_USER_ID` | User ID of the person who can approve/reject suggestions. |

### Behaviour

| Key | Description |
|---|---|
| `RANDOM_MESSAGE_CHANCE` | 1-in-X chance to send a random message on any message. Default: `100` (1%). |
| `CHICKEN_OUT_TIMEOUT` | Seconds after joining that count as "chickening out". Default: `900` (15 min). |
| `CHICKENED_OUT_MSG` | Message or URL sent when a chicken-out is detected. |

### Feature Toggles

All toggles accept `true` or `false`.

| Key | Default |
|---|---|
| `ENABLE_RANDOM_MESSAGES` | `true` |
| `ENABLE_MENTION_RESPONSES` | `true` |
| `ENABLE_AUTO_THREAD` | `false` |
| `ENABLE_CHICKEN_OUT` | `true` |
| `ENABLE_SUGGESTIONS` | `true` |

---

## 5. Message Files

The bot reads two plain-text files at startup. If they do not exist they are created as empty files automatically.

- `default_msgs.txt` - messages sent randomly to any channel.
- `mention_msgs.txt` - messages sent when the bot is @mentioned.

```
# default_msgs.txt example
bruh
imagine
https://tenor.com/view/some-gif-12345
ratio
```

**Rules:**
- One message per line.
- Lines starting with `#` are treated as comments and ignored.
- Blank lines are ignored.
- Messages can be plain text, Discord markdown, or URLs (images/GIFs work).
- Duplicates are silently ignored when added via the suggestion system.

> **ℹ️ Hot-reload:** Use `/reload-msgs` to pick up file changes without restarting the bot.

---

## 6. Features

### 6.1 Random Messages

When `ENABLE_RANDOM_MESSAGES=true`, the bot rolls a random number between 1 and `RANDOM_MESSAGE_CHANCE` on every message it sees. If the result is 1, it picks a random line from `default_msgs.txt` and sends it to the same channel.

> **⚠️ Note:** The bot processes every message in every server it is in. Keep `RANDOM_MESSAGE_CHANCE` reasonably high (≥50) to avoid being spammy.

---

### 6.2 Mention Responses

When `ENABLE_MENTION_RESPONSES=true`, any message that @mentions the bot triggers a response. The bot picks a random line from `mention_msgs.txt` and sends it.

> If `mention_msgs.txt` is empty, no response is sent and no error is raised.

With `ENABLE_LLM=true` the answer comes from the LLM instead (personality: `PROMPT.txt`):

- **Several messages in a row:** every line the LLM writes becomes its own Discord message, with a short typing pause in between. `LLM_MAX_MESSAGES` sets the maximum (`1` = always one message), `LLM_TYPING_SPEED` the pause. Rarely (`LLM_TYPO_CHANCE`) he makes a typo and may correct it in the next message. Lists and code are never split.
- **Attention window** (`ENABLE_ATTENTION_WINDOW`): after a ping Bruh reads along in that channel for `ATTENTION_WINDOW_SECONDS`, and every answer to somebody who talks to him extends it. Remarks nobody asked for don't, and after one he only answers people who talk to him for 2 minutes. When the chat pauses for `LLM_DEBOUNCE_SECONDS` (or after 4 times that in a busy chat), the LLM gets the whole recent chat with the new messages marked and decides: answer any of them, from anybody, or stay silent.
- **Pings:** a real question always gets an answer. Things like "lol" or "ok" he may leave alone or only react to with an emoji.
- **Language:** he answers in the language people write to him in. In channels with `russian`, `rus`, `ru` or `русск` in the name (like `#russian-off-topic`, threads included) he only writes Russian.
- **Leaving:** when he says he is leaving, or somebody tells him to shut up or go away (then he gets one last line), he stops reading that channel until somebody pings him. Answers he was still writing are dropped.
- **Replies:** he uses a Discord reply only if something was written after the message he answers. Otherwise he just sends the answer.
- **Ignoring a channel** (`LLM_IGNORE_MAX_MINUTES`): when Bruh wrote 6 or more messages there within 10 minutes, the LLM may decide it has had enough and ignore the channel for a few minutes, pings included. After that he can't do it again there for an hour. A ping from `AUTHORIZED_USER_ID` ends it early.
- **Dead chat** (`ENABLE_DEAD_CHAT`): in `DEAD_CHAT_CHANNEL_IDS` he writes something once after `DEAD_CHAT_QUIET_HOURS` of silence, if at least two people were chatting within the last `DEAD_CHAT_MAX_DAYS` days.
- **Joining in** (`ENABLE_JOIN_IN`): now and then he looks into one of `JOIN_IN_CHANNEL_IDS` where people are talking, and the LLM decides: join them, only read along, or go away. At most `JOIN_IN_MAX_PER_DAY` times a day. After leaving a conversation he doesn't look into that channel for `JOIN_IN_AWAY_HOURS` unless somebody pings him.
- **Memory** (`ENABLE_MEMORY`, `bruh/memory.py`): when a conversation is over (or every 10 minutes in a long one), one LLM request turns it into a few notes: facts people said about themselves, how he feels about them, and his mood. Feelings fade after `MEMORY_GRUDGE_HOURS`, his mood after an hour, facts after `MEMORY_FACT_DAYS`. In a chat he only gets the notes about the people in it. Notes from a channel that less than half of the server can read are only used in that channel. `/my-memory` shows a member's notes, `/forget-me` deletes them and opts out.
- **Sleep** (`ENABLE_SLEEP`, `bruh/sleep.py`): during `SLEEP_HOURS` and for random naps he is idle and doesn't chat. A ping wakes him up after 20-90 seconds, he says something like "wut" and then answers. He doesn't fall asleep within half an hour of talking to somebody.
- **What he knows about himself** (`bruh/selfinfo.py`): his model, abilities, limits, memory and sleep, taken from the settings, plus the current time. He uses it when somebody asks about him. Keys, IDs and the honeypot are left out.
- **What he sees:** the last `LLM_CONTEXT_MESSAGES` messages not older than `LLM_CONTEXT_MAX_AGE_HOURS`, who replied to what, and notes about images, files and stickers. Slash command output is left out.
- **Clean-up:** timestamps, `Bruh:` prefixes, `<think>` blocks and made-up lines of other people are removed from replies in code, since small models add them whatever the prompt says.
- **Emojis, stickers and gifs** (`bruh/media.py`): Bruh knows the server's emojis and stickers and the gifs, images and videos in `default_msgs.txt` / `mention_msgs.txt`.
  - *Describing:* a vision model looks at each item once (25 emojis or 12 gifs per request, two frames of anything that moves) and gives it a short description and moods, saved in `media_data.json`. Added and removed items are picked up about a minute later, and only new ones cost a request. Needs `ENABLE_LLM_VISION=true` or `LLM_DESCRIBE_MODEL`, otherwise Bruh only knows the names. Videos need ffmpeg.
  - *Using:* emoji names grouped by mood are in every request (`LLM_EMOJI_LIMIT`). For the rest the LLM writes `[FIND:annoyed cat]`, the bot searches the library locally, and a second request shows the best 8 matches. He then answers with text, emojis, a gif, a sticker or a mix. This works with every provider, no native tool calling needed.
  - *Understanding:* known gif links in the chat history are replaced with their description, so Bruh knows what was sent.
- **When the LLM fails:** a fallback message, or with `LLM_RETRY_UNTIL_SUCCESS=true` new attempts until it answers (at most `LLM_RETRY_MAX_MINUTES`).
- **Joining voice:** the LLM only gets the option to join when the message sounds like an invite (`is_voice_invite` in `bruh/voice.py`) and the author is in a voice channel.

---

### 6.3 Message Suggestions

The suggestion system lets any server member propose a new message for the bot's response pool. There are two ways to submit:

- **Right-click context menu:** right-click any message → Apps → **Suggest message**. The text content of that message is forwarded.
- **Slash command:** `/suggest-msg <your message>`

Both methods post an embed to `SUGGESTION_CHANNEL_ID` and ping `SUGGESTION_PING_ROLE_ID`. The embed contains action buttons visible only to `AUTHORIZED_USER_ID`:

| Button | Action |
|---|---|
| ❌ Reject | Discards the suggestion. The embed is struck through. |
| ✅ Default | Adds the message to `default_msgs.txt`. |
| ✅ Mention | Adds the message to `mention_msgs.txt`. |
| ✅ Both | Adds the message to both files. |

> **ℹ️ Note:** If a message already exists in the target file, the button reports a warning but does not create a duplicate.

---

### 6.4 Auto-Thread Channel

When `ENABLE_AUTO_THREAD=true`, every message posted in `AUTO_THREAD_CHANNEL_ID` automatically:

1. Receives a ✅ and ❌ reaction.
2. Gets a thread created using the first 100 characters of the message as the thread name.
3. The author is mentioned inside the new thread, then that ping is immediately deleted (so they get a notification without visual clutter).

> **ℹ️ Required permissions:** The bot must have **Manage Threads** and **Add Reactions** permissions in that channel.

---

### 6.5 Chicken Out Detection

When `ENABLE_CHICKEN_OUT=true`, the bot records a timestamp when each member joins. If that member leaves within `CHICKEN_OUT_TIMEOUT` seconds, the bot posts to `CHICKEN_OUT_CHANNEL_ID`:

```
@MemberName chickened out
<CHICKENED_OUT_MSG>
```

> The tracking is in-memory only. Members who joined before a restart will not trigger chicken-out detection.

---

### 6.6 /hbm Command

A simple prefix command. When a user types `/hbm`, the bot sends `misc/hbm.png` to the current channel.

The `misc/` folder must be in the same directory as `bot.py`. If the file is missing, the bot replies with an error message.

---

### 6.7 Crowdin Translator Roles

When `ENABLE_CROWDIN=true`, members can link their Crowdin account and earn roles for the words they translate in your Crowdin project. No web server or OAuth app is needed.

**Linking:**

1. The member runs `/crowdin link`. The bot replies (only they can see it) with a one-time code like `BRUH-1A2B3C4D` and a link to the verification Discussion.
2. They post the code as a reply in that Discussion on Crowdin.
3. They click **I've posted it**. The bot reads the Discussion's replies, finds the code and links the Discord account to whichever Crowdin account posted it. The reply is then deleted (`CROWDIN_DELETE_VERIFICATION_REPLIES`).

A Crowdin account can be linked to only one Discord account. Codes expire after `CROWDIN_CODE_TTL_MINUTES`.

**Roles:** every `CROWDIN_SYNC_INTERVAL_MINUTES` the bot generates a Crowdin *Top Members* report (words, all time, all languages) for linked accounts and gives the roles from `CROWDIN_ROLE_TIERS`. With `CROWDIN_STACK_ROLES=false` only the highest earned role is kept. Unlinking removes the tier roles. New roles can be announced in `CROWDIN_ANNOUNCE_CHANNEL_ID`.

**Setup:**

1. In your Crowdin project, open **Discussions** and start one (e.g. "Discord verification"). Copy its URL into `CROWDIN_DISCUSSION_URL`.
2. Put the numeric project ID in `CROWDIN_PROJECT_ID`.
3. Create a personal access token with Projects, Reports and Discussions scopes and put it in `.env` as `CROWDIN_TOKEN`. The token's account must be able to generate reports (project manager/owner).
4. Set `CROWDIN_ROLE_TIERS`, e.g. `1000:<roleId>,5000:<roleId>`. The bot needs **Manage Roles** and its role must be above the tier roles.

Links are stored in `crowdin_links.json` (git-ignored).

### 6.8 Voice Listening & Talking

With `ENABLE_VOICE_LISTEN=true` Bruh hears what people say in a voice channel, thinks with the LLM from the LLM section and answers out loud. By default he talks in **Primm Slim's** voice (only the voice: the personality stays Bruh's own from `PROMPT.txt`): a clone of a voice sample, run through a "Protectron speaker" audio filter. Each step (hearing, thinking, speaking) can run **locally for free** or through an **API**.

```
each person's audio (Discord sends one stream per speaker, so we always know who talks)
 → DAVE decryption → WebRTC VAD cuts it into phrases → speech-to-text (Whisper locally, or an API)
 → the brain decides whether to answer → your LLM (local Ollama or an API)
 → text-to-speech (Qwen3-TTS / XTTS / Piper locally, or an API) → robot filter (ffmpeg)
 → played in the channel, one sentence at a time
```

**When he talks** (`bruh/voice_brain.py`):

- **Called by name:** "брух", "bruh", "брюх"… anywhere in a phrase, matched loosely because speech recognition mangles names. He always answers.
- **Follow-up:** the person he just answered can carry on without saying his name for `VOICE_FOLLOWUP_SECONDS`.
- **Butting in:** once everyone has been quiet for ~1.5 s after something new was said, he *may* add a remark. How often depends on `VOICE_CHATTINESS`, and he does it less the more people are in the channel. A cooldown and a cap per 10 minutes apply, and the LLM can always answer `PASS`.
- **Many people at once:** only one answer is prepared at a time. Anyone who calls him meanwhile is answered together in the next reply ("Вася — нет. Петя — тоже нет."). A remark the conversation has already moved past is dropped. He waits for people to stop talking before he speaks, and if someone talks over him he skips the rest of a long reply.
- **Actions:** the LLM can add `[SOUND:name]` to play a file from `sounds/`, or `[LEAVE]` to leave the channel. Random sounds pause while he is talking.

**Choosing local or API**

| Step | Local (free) | API (key in `.env`) |
|---|---|---|
| Hearing: `VOICE_STT_PROVIDER` | `faster_whisper` | `groq` (free tier, fastest), `openai`, `openai_compat` (`VOICE_STT_API_KEY`) |
| Thinking: `LLM_PROVIDER` | `ollama`, `lmstudio` | `groq`, `openrouter`, `openai`, `anthropic`, … (`LLM_API_KEY`) |
| Speaking: `VOICE_TTS_PROVIDER` | `qwen3` (clone, GPU), `xtts` (clone, CPU ok), `piper` (no clone, any CPU) | `qwen_api`, `elevenlabs`, `fish_audio` (all can use a cloned voice), `openai`, `openai_compat`, `edge` (free, no key, no clone) (`VOICE_TTS_API_KEY`) |

The steps mix freely, e.g. Groq for hearing on a machine without a GPU and Qwen3-TTS locally for the voice. With an API for hearing, what people say is sent to that company, and Bruh says so when he joins. API voices with cloning (`qwen_api`, `elevenlabs`, `fish_audio`): clone or pick the voice on the provider's site, then put its ID or name in `VOICE_TTS_VOICE`. For `qwen_api`, a cloned voice also needs `VOICE_TTS_MODEL` set to the target model it was made for.

**Setup**

1. `pip install -r requirements.txt -r requirements-voice.txt`, plus the local TTS you chose: `pip install -U qwen-tts` (qwen3), `coqui-tts` (xtts), `piper-tts` (piper) or `edge-tts` (edge). ffmpeg must be installed (it already is if voice sounds work). On Python 3.15 `onnxruntime` and `webrtcvad-wheels` have no wheels yet: `requirements-voice.txt` skips them there, local Whisper is installed with `pip install ctranslate2 tokenizers huggingface-hub av` and then `pip install --no-deps faster-whisper` (Bruh does not use the part that needs `onnxruntime`), and phrases are cut by loudness instead of WebRTC VAD.
2. Set `ENABLE_VOICE=true`, `ENABLE_LLM=true` and `ENABLE_VOICE_LISTEN=true`, then pick the providers above. API keys go in `.env`.
3. **The voice sample** (for `qwen3` / `xtts`). Put 5-30 seconds of clean speech in `voice/primm_slim.wav` (git-ignored: the game's audio is Bethesda's, so don't commit or share it). For `qwen3`, also write what is said in it, word for word, in `VOICE_TTS_REFERENCE_TEXT`; the clone gets much closer. To get Primm Slim's lines from your own copy of Fallout: New Vegas:
   - open `Data/Fallout - Voices1.bsa` with a BSA extractor (BSA Browser or FNVEdit). Voice lines are `.ogg` files under `sound/voice/falloutnv.esm/<voice type>/`. Primm Slim's lines are in the `robotprotectron` folder, in files with `primmslim` in the name);
   - extract a few lines, then convert and join them: `ffmpeg -i a.ogg -i b.ogg -i c.ogg -filter_complex concat=n=3:v=0:a=1 -ac 1 -ar 24000 voice/primm_slim.wav`.

   Pick lines without music or effects. The robot filter is added by Bruh (`VOICE_ROBOT_FILTER`), so if the sample is already very metallic, set `VOICE_ROBOT_FILTER=` (empty).
4. Start the bot. Local models download on first start (Whisper small ~0.5 GB, Qwen3-TTS 1.7B ~4 GB). Then use `/voice-join` in a voice channel, or invite Bruh the usual way. Test the voice with `/voice-say`.

**Hardware for the local options**

| Setup | Hearing | Speaking | Reply time |
|---|---|---|---|
| NVIDIA GPU (8 GB+) | `faster_whisper` + `large-v3-turbo` | `qwen3` (1.7B) | ~1.5-3 s |
| NVIDIA GPU (4-6 GB) | `faster_whisper` + `small` | `qwen3` with `Qwen/Qwen3-TTS-12Hz-0.6B-Base` | ~2-4 s |
| CPU only | `faster_whisper` + `small`/`base`, or `groq` | `xtts` (2-6 s per sentence), `piper`, or an API | ~3-8 s |

**Privacy:** on joining, Bruh posts that he is listening (`VOICE_LISTEN_ANNOUNCE`). Audio is never written to disk; only the text of the last few minutes is kept in memory. Anyone can run `/voice-ignore-me` and Bruh drops their audio before it is even decoded.

**Licenses:** faster-whisper (MIT), Qwen3-TTS (Apache 2.0), Piper (MIT/GPL), davey (MIT) and WebRTC VAD (BSD) are free for any use. XTTS-v2 weights are under the Coqui Public Model License: free, but **non-commercial only**. APIs follow their own terms. Most forbid cloning a voice you have no rights to, which includes a game character.

**Troubleshooting:** if Bruh joins but never reacts, turn on `VOICE_POST_TRANSCRIPTS=true` and look at `/voice-status`. A growing "DAVE decrypt failures" count means the E2EE support did not work with your library versions: keep the exact versions from `requirements-voice.txt`. Whisper inventing phrases in silence ("Продолжение следует…") is filtered out; if noise still gets through, raise `VOICE_VAD_AGGRESSIVENESS` or `VOICE_MIN_SPEECH_MS`. API errors (wrong key, unknown voice) are printed to the console with the provider's message.

---

## 7. Commands Reference

### Slash Commands

| Command | Permission | Description |
|---|---|---|
| `/suggest-msg` | Everyone | Submit a new message suggestion. |
| `/reload-msgs` | Administrator | Reload both message files from disk. |
| `/crowdin link` | Everyone | Get a verification code to link your Crowdin account. |
| `/crowdin unlink` | Everyone | Unlink your Crowdin account and remove translator roles. |
| `/crowdin stats [member]` | Everyone | Words translated and the next role. |
| `/crowdin sync` | Administrator | Refresh word counts and roles now. |
| `/crowdin unlink-user <member>` | Administrator | Unlink another member's Crowdin account. |
| `/voice-join` | Administrator | Bruh joins your voice channel. |
| `/voice-say <text>` | Administrator | Bruh says the text out loud (tests the voice). |
| `/my-memory` | Everyone | See what Bruh remembers about you. |
| `/forget-me` | Everyone | Delete it and opt out (run again to undo). |
| `/voice-ignore-me` | Everyone | Bruh stops (or starts again) hearing you in voice. |
| `/voice-status` | Administrator | Voice connection, listening and STT/TTS status. |
| `/voice-disconnect` | Administrator | Force Bruh out of voice. |

### Context Menu Commands *(right-click → Apps)*

| Command | Applies to | Description |
|---|---|---|
| Suggest message | Messages | Forwards the message text to the suggestion channel. |
| Make it a Quote | Messages | Posts a quote card (grayscale avatar, message text, author name) with a link to the original. The quoted person, the person who made it, or anyone with Manage Messages can remove it with the **Remove my Quote** button. |

### Prefix Commands

| Command | Description |
|---|---|
| `/hbm` | Sends `misc/hbm.png` to the current channel. |

---

## 8. Folder Structure

```
bot.py                  ← entry point: events and commands
bruh/                   ← building blocks used by bot.py
├── config.py           ← config.txt / .env loading, defaults, logging
├── storage.py          ← message lists and birthdays
├── llm.py              ← LLM providers, chat history, vision
├── media.py            ← emojis, stickers and gifs: describing, searching, picking
├── memory.py           ← what Bruh remembers about people between chats
├── selfinfo.py         ← what Bruh knows about himself
├── sleep.py            ← when Bruh sleeps and how a ping wakes him
├── voice.py            ← voice channel joining and sounds
├── voice_listen.py     ← hearing and talking in voice (audio in/out, sessions)
├── voice_brain.py      ← when to talk in voice, reply parsing
├── vad.py              ← cutting audio into phrases
├── stt.py              ← speech-to-text (local Whisper or APIs)
├── tts.py              ← text-to-speech (local Qwen3-TTS / XTTS / Piper or APIs) and the robot filter
├── crowdin.py          ← Crowdin account linking and word counts
└── images.py           ← demotivator and quote images
config.example.txt      ← documented config template
config.txt              ← configuration (copied from the template on first run)
.env.example            ← secrets template
.env                    ← secrets: TOKEN, LLM_API_KEY, CROWDIN_TOKEN, VOICE_*_API_KEY (git-ignored)
default_msgs.txt        ← default random response messages
mention_msgs.txt        ← mention response messages
misc/
└── hbm.png             ← image used by /hbm command
voice/                  ← voice sample (primm_slim.wav) and TTS cache (git-ignored)
requirements-voice.txt  ← optional packages for voice listening
```

---

## 9. Troubleshooting

| Problem | Solution |
|---|---|
| Login failed / Invalid TOKEN | Double-check `TOKEN` in `.env`. Regenerate it in the Developer Portal if needed. |
| Slash commands not showing up | They can take up to an hour to propagate globally. Re-invite the bot or wait. |
| Suggestions not posting | Ensure `SUGGESTION_CHANNEL_ID` and `SUGGESTION_PING_ROLE_ID` are set and the bot has Send Messages permission there. |
| Auto-thread silently failing | The bot needs **Manage Threads** + **Add Reactions** in `AUTO_THREAD_CHANNEL_ID`. Check channel permission overrides. |
| Bot responds to its own messages | Should not happen - the `on_message` guard returns early for `bot.user`. Check for other bots forwarding messages. |
| Chicken out fires on restart | By design - the in-memory join log is cleared on restart. Pre-restart members are not tracked. |
| `/hbm` returns "file not found" | Create the `misc/` folder next to `bot.py` and put `hbm.png` inside it. |
| Message not added after approval | The message may already be in the file. The button warns but will not duplicate. |
| Crowdin roles not given | The bot needs **Manage Roles** and its role must be above the tier roles. Run `/crowdin sync` and check the console for errors. |
| Crowdin code not found | The code must be posted as a reply in the exact discussion from `CROWDIN_DISCUSSION_URL`, and the token needs the Discussions read scope. |
