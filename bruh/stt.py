"""Speech-to-text: local or through an API.

VOICE_STT_PROVIDER:
  faster_whisper - local, in the bot process (pip install faster-whisper). Free.
                   CPU: VOICE_STT_MODEL=small/base/tiny; NVIDIA GPU: large-v3-turbo.
  groq           - Groq API, whisper-large-v3-turbo, very fast; free tier with limits. Key: VOICE_STT_API_KEY.
  openai         - OpenAI API (paid). Key: VOICE_STT_API_KEY.
  openai_compat  - any server with the OpenAI /v1/audio/transcriptions API at VOICE_STT_URL
                   (a local whisper.cpp server or speaches, or another cloud).
Audio in: 16 kHz mono int16 numpy array.
"""
import asyncio
import io
import wave
from concurrent.futures import ThreadPoolExecutor

import aiohttp
import numpy as np

from .config import cfg, log

SAMPLE_RATE = 16000

# provider -> (default base URL, default model)
API_PRESETS = {
    "groq": ("https://api.groq.com/openai", "whisper-large-v3-turbo"),
    "openai": ("https://api.openai.com", "gpt-4o-mini-transcribe"),
    "openai_compat": ("http://localhost:8000", "whisper-1"),
}
LOCAL_DEFAULT_MODEL = "small"


def to_wav_bytes(audio: np.ndarray, rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(audio.astype(np.int16).tobytes())
    return buf.getvalue()


class SpeechToText:
    def __init__(self):
        self.provider = cfg["VOICE_STT_PROVIDER"].lower()
        self.is_api = self.provider in API_PRESETS
        if not self.is_api and self.provider != "faster_whisper":
            print(f"❌ Unknown VOICE_STT_PROVIDER '{self.provider}', using faster_whisper")
            self.provider = "faster_whisper"
        url, model = API_PRESETS.get(self.provider, ("", LOCAL_DEFAULT_MODEL))
        self.url = (cfg["VOICE_STT_URL"].strip() or url).rstrip("/")
        self.model_name = cfg["VOICE_STT_MODEL"].strip() or model
        self.key = cfg["VOICE_STT_API_KEY"]
        self.language = cfg["VOICE_STT_LANGUAGE"].strip() or None
        # Biases Whisper towards spelling the bot's name right (helps the wake word). Kept to bare
        # names: a full sentence in one language pushes the language detection towards it.
        self.prompt = cfg["VOICE_STT_PROMPT"].strip() or "Bruh, Брух."
        # One worker: the local model is big and not meant to be used from several threads at once.
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stt")
        self.model = None
        if self.provider in ("groq", "openai") and not self.key:
            print(f"❌ VOICE_STT_PROVIDER={self.provider} needs VOICE_STT_API_KEY in .env")

    def describe(self) -> str:
        return f"{self.provider} ({self.model_name})"

    # --- local -------------------------------------------------------------

    def _load(self):
        if self.model is not None:
            return self.model
        from faster_whisper import WhisperModel  # optional dependency
        device = cfg["VOICE_STT_DEVICE"].lower() or "auto"
        compute = cfg["VOICE_STT_COMPUTE_TYPE"] or ("int8" if device == "cpu" else "default")
        print(f"🧠 Loading Whisper '{self.model_name}' on {device} ({compute}) - first time downloads it...")
        self.model = WhisperModel(self.model_name, device=device, compute_type=compute)
        print("✅ Whisper loaded")
        return self.model

    def _transcribe_local(self, audio: np.ndarray) -> str:
        model = self._load()
        samples = audio.astype(np.float32) / 32768.0
        segments, _ = model.transcribe(
            samples, language=self.language, beam_size=1, vad_filter=False,
            condition_on_previous_text=False, initial_prompt=self.prompt, without_timestamps=True)
        texts = [seg.text for seg in segments if seg.no_speech_prob < 0.6 and seg.avg_logprob > -1.0]
        return " ".join(t.strip() for t in texts).strip()

    # --- API ---------------------------------------------------------------

    async def _transcribe_api(self, audio: np.ndarray) -> str:
        form = aiohttp.FormData()
        form.add_field("file", to_wav_bytes(audio), filename="speech.wav", content_type="audio/wav")
        form.add_field("model", self.model_name)
        form.add_field("response_format", "json")
        if self.language:
            form.add_field("language", self.language)
        if self.prompt:
            form.add_field("prompt", self.prompt)
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(f"{self.url}/v1/audio/transcriptions", data=form, headers=headers) as resp:
                if resp.status != 200:
                    hint = " - check VOICE_STT_API_KEY" if resp.status in (401, 403) else ""
                    print(f"❌ STT {self.provider} HTTP {resp.status}{hint}: {(await resp.text())[:200]}")
                    return ""
                return ((await resp.json()).get("text") or "").strip()

    # -----------------------------------------------------------------------

    async def warm_up(self):
        if not self.is_api:
            await asyncio.get_running_loop().run_in_executor(self.pool, self._load)

    async def transcribe(self, audio: np.ndarray) -> str:
        try:
            if self.is_api:
                return await self._transcribe_api(audio)
            return await asyncio.get_running_loop().run_in_executor(self.pool, self._transcribe_local, audio)
        except ImportError:
            print("❌ faster-whisper is not installed: pip install faster-whisper")
        except Exception as e:
            log("error", f"[STT] {type(e).__name__}: {e}")
            print(f"❌ Speech-to-text failed: {type(e).__name__}: {e}")
        return ""
