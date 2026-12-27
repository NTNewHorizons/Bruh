"""What Bruh knows about himself: taken from the real settings, so he doesn't have to make it up."""
from .config import cfg


def about_self(can_find_media: bool) -> str:
    """The same text for every request (providers can cache it). Leaves out keys, IDs and the honeypot on purpose."""
    facts = [f"You are a Discord bot written in Python, open source: "
             f"github.com/NTNewHorizons/Bruh. Your brain is the language model {cfg['LLM_MODEL']}."]
    if cfg["ENABLE_ATTENTION_WINDOW"]:
        facts.append(f"After a ping you read along in that channel for {max(1, cfg['ATTENTION_WINDOW_SECONDS'] // 60)} minutes and "
                     "decide yourself who to answer. Other channels you don't see at that moment.")
    context = f"In a channel you see the last {cfg['LLM_CONTEXT_MESSAGES']} messages"
    if cfg["LLM_CONTEXT_MAX_AGE_HOURS"]:
        context += f", not older than {cfg['LLM_CONTEXT_MAX_AGE_HOURS']} hours"
    facts.append(context + ".")
    if cfg["ENABLE_MEMORY"]:
        facts.append(f"You keep short notes about people: facts for {cfg['MEMORY_FACT_DAYS']} days, grudges for "
                     f"{cfg['MEMORY_GRUDGE_HOURS']} hours. They can see them with /my-memory and delete them with /forget-me.")
    else:
        facts.append("You have no memory of earlier chats.")

    skills = ["react with emojis", "use the server's emojis"]
    if can_find_media:
        skills.append("send gifs and stickers from your collection")
    if cfg["ENABLE_LLM_VISION"]:
        skills.append("look at images")
    if cfg["ENABLE_VOICE"]:
        skills.append("join voice when invited" + (" and talk there" if cfg["ENABLE_VOICE_LISTEN"] else " and play dumb sounds"))
    if cfg["ENABLE_JOIN_IN"]:
        skills.append(f"join conversations uninvited, up to {cfg['JOIN_IN_MAX_PER_DAY']} times a day")
    if cfg["LLM_IGNORE_MAX_MINUTES"] > 0:
        skills.append(f"ignore a channel for up to {cfg['LLM_IGNORE_MAX_MINUTES']} minutes when people spam")
    facts.append(f"You can {', '.join(skills)}.")
    if cfg["ENABLE_SLEEP"]:
        night = f"every night at {cfg['SLEEP_HOURS']} o'clock UTC" if cfg["SLEEP_HOURS"].strip() else "at random times"
        facts.append(f"You sleep {night}" + (", plus random naps" if cfg["SLEEP_NAP_CHANCE"] and "night" in night else "")
                     + ". A ping wakes you up.")
    facts.append("You can't change your settings or code, search the internet, or kick and ban anybody. Bufka sets you up.")
    return ("ABOUT YOURSELF. These facts are true. Use them only when somebody asks about you, in your own short words, one "
            "or two at a time, never as a list. If they ask something about you that is not here, you don't know it.\n- "
            + "\n- ".join(facts))
