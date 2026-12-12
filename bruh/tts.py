"""Text-to-speech: local or through an API, plus the "Protectron" robot filter.

VOICE_TTS_PROVIDER, local (free):
  qwen3         - Qwen3-TTS Base (pip install qwen-tts). Clones the voice in VOICE_TTS_REFERENCE
                  (5-15 s clip; with VOICE_TTS_REFERENCE_TEXT = what is said in it, the clone is
                  much closer). Russian, English and 8 more. Apache 2.0. Wants an NVIDIA GPU
                  (1.7B ~ 6 GB VRAM, 0.6B ~ 3 GB); on CPU it is slow.
  xtts          - Coqui XTTS-v2 (pip install coqui-tts). Clones from VOICE_TTS_REFERENCE; runs on CPU
                  better than qwen3. Non-commercial license.
  piper         - Piper (pip install piper-tts). Very fast on any CPU, no cloning:
                  VOICE_TTS_MODEL = path to a Piper .onnx voice; the robot filter does the rest.
VOICE_TTS_PROVIDER, API (key in .env as VOICE_TTS_API_KEY):
  qwen_api      - Qwen3-TTS on Alibaba Cloud Model Studio (DashScope). VOICE_TTS_VOICE = a stock voice
                  or the name of a voice you cloned there (then VOICE_TTS_MODEL = its target model).
  elevenlabs    - VOICE_TTS_VOICE = voice ID from your ElevenLabs voice library.
  fish_audio    - VOICE_TTS_VOICE = voice model ID (reference_id) on fish.audio.
  openai        - OpenAI speech (no cloning). VOICE_TTS_VOICE = onyx, ash, ...
  openai_compat - any server with the OpenAI /v1/audio/speech API at VOICE_TTS_URL
                  (Chatterbox-TTS-Server, Kokoro-FastAPI, speaches... local or remote).
  edge          - Microsoft Edge read-aloud voices (pip install edge-tts). Free, no key, no cloning:
                  VOICE_TTS_VOICE = en-US-AndrewMultilingualNeural (any language), ru-RU-DmitryNeural...
Every result is cached on disk by text, so repeated lines cost nothing (and no API calls).
"""
import asyncio
import hashlib
import io
import pathlib
import sys
import wave
from concurrent.futures import ThreadPoolExecutor

import aiohttp

from .config import BOT_DIR, cfg, log

# Default "Protectron" chain for ffmpeg -af: tinny speaker band, short metallic echoes,
# a 60 Hz amplitude buzz and a bit of bit-crushing.
DEFAULT_ROBOT_FILTER = ("highpass=f=180,lowpass=f=5500,"
                        "aecho=0.8:0.55:7|13:0.35|0.25,"
                        "tremolo=f=60:d=0.2,"
                        "acrusher=bits=12:mix=0.15:mode=log,"
                        "volume=1.4")

LOCAL = {"qwen3", "xtts", "piper"}
# provider -> (base URL, default model, default voice, file extension)
API_PRESETS = {
    "qwen_api": ("https://dashscope-intl.aliyuncs.com", "qwen3-tts-flash", "Ethan", "wav"),
    "elevenlabs": ("https://api.elevenlabs.io", "eleven_flash_v2_5", "", "mp3"),
    "fish_audio": ("https://api.fish.audio", "", "", "mp3"),
    "openai": ("https://api.openai.com", "gpt-4o-mini-tts", "onyx", "wav"),
    "openai_compat": ("http://localhost:8004", "tts-1", "default", "wav"),
    "edge": ("", "", "en-US-AndrewMultilingualNeural", "mp3"),
}
LOCAL_MODELS = {"qwen3": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
                "xtts": "tts_models/multilingual/multi-dataset/xtts_v2", "piper": ""}
QWEN_LANGUAGES = {"ru": "Russian", "en": "English", "zh": "Chinese", "ja": "Japanese", "ko": "Korean",
                  "de": "German", "fr": "French", "pt": "Portuguese", "es": "Spanish", "it": "Italian"}


def robot_filter() -> str:
    value = cfg["VOICE_ROBOT_FILTER"].strip()
    return DEFAULT_ROBOT_FILTER if value.lower() == "default" else value


def write_wav(path: pathlib.Path, samples, rate: int):
    """float [-1, 1] or int16 numpy samples -> 16-bit mono WAV."""
    import numpy as np
    data = np.asarray(samples)
    if data.dtype != np.int16:
        data = (np.clip(data.astype(np.float32), -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(rate))
        w.writeframes(data.reshape(-1).tobytes())


class TextToSpeech:
    def __init__(self):
        self.provider = cfg["VOICE_TTS_PROVIDER"].lower()
        if self.provider not in LOCAL and self.provider not in API_PRESETS:
            print(f"❌ Unknown VOICE_TTS_PROVIDER '{self.provider}'")
        url, model, voice, self.ext = API_PRESETS.get(self.provider, ("", "", "", "wav"))
        self.url = (cfg["VOICE_TTS_URL"].strip() or url).rstrip("/")
        self.model_name = cfg["VOICE_TTS_MODEL"].strip() or LOCAL_MODELS.get(self.provider) or model
        self.voice = cfg["VOICE_TTS_VOICE"].strip() or voice
        self.key = cfg["VOICE_TTS_API_KEY"]
        # Empty = guess from each line's text, so the bot can answer in whatever language it was spoken to.
        self.language = cfg["VOICE_TTS_LANGUAGE"].strip().lower()
        self.reference = self._path(cfg["VOICE_TTS_REFERENCE"])
        self.reference_text = cfg["VOICE_TTS_REFERENCE_TEXT"].strip()
        self.cache = BOT_DIR / cfg["VOICE_TTS_CACHE_FOLDER"]
        self.cache.mkdir(parents=True, exist_ok=True)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tts")
        self.model = None
        self.clone_prompt = None
        if self.provider in ("qwen_api", "elevenlabs", "fish_audio", "openai") and not self.key:
            print(f"❌ VOICE_TTS_PROVIDER={self.provider} needs VOICE_TTS_API_KEY in .env")
        if self.provider in ("elevenlabs", "fish_audio") and not self.voice:
            print(f"❌ VOICE_TTS_PROVIDER={self.provider} needs VOICE_TTS_VOICE (the voice ID)")

    def describe(self) -> str:
        return f"{self.provider} ({self.model_name or self.voice})"

    @staticmethod
    def _path(value: str) -> pathlib.Path | None:
        if not value.strip():
            return None
        path = pathlib.Path(value.strip())
        return path if path.is_absolute() else BOT_DIR / path

    def _cache_path(self, text: str) -> pathlib.Path:
        key = "|".join((self.provider, self.model_name, self.voice, str(self.reference or ""),
                        self.reference_text, self.language, text))
        return self.cache / f"{hashlib.sha1(key.encode()).hexdigest()[:20]}.{self.ext}"

    def _language_of(self, text: str) -> str:
        """The configured language, or a guess from the line's alphabet: Cyrillic -> ru, else en."""
        if self.language:
            return self.language
        cyrillic = sum(1 for ch in text if "\u0400" <= ch <= "\u04ff")
        latin = sum(1 for ch in text if ch.isascii() and ch.isalpha())
        return "ru" if cyrillic >= latin else "en"

    def _need_reference(self):
        if not self.reference or not self.reference.exists():
            raise FileNotFoundError(f"VOICE_TTS_REFERENCE not found: {self.reference}. "
                                    "Put a clean 5-30 s WAV of the voice there (see README).")

    @staticmethod
    def _device(setting: str) -> str:
        device = setting.lower() or "auto"
        if device == "auto":
            import torch
            device = "cuda" if torch.cuda.is_available() else "cpu"
        return device

    # --- local: Qwen3-TTS ----------------------------------------------------

    def _load_qwen3(self):
        if self.model is None:
            import torch
            from qwen_tts import Qwen3TTSModel  # optional dependency (pip install qwen-tts)
            device = self._device(cfg["VOICE_TTS_DEVICE"])
            if device == "cuda":
                # bf16 needs an Ampere+ GPU (RTX 30xx and newer). Older cards (RTX 20xx): the 1.7B model runs
                # in fp16; the 0.6B one overflows in fp16 (CUDA assert while sampling), but is small enough for fp32.
                if torch.cuda.is_bf16_supported(including_emulation=False):
                    dtype = torch.bfloat16
                else:
                    dtype = torch.float32 if "0.6B" in self.model_name else torch.float16
            else:
                dtype = torch.float32
            kwargs = {"device_map": "cuda:0" if device == "cuda" else device, "dtype": dtype}
            try:
                import flash_attn  # noqa: F401
                if device == "cuda":
                    kwargs["attn_implementation"] = "flash_attention_2"
            except ImportError:
                pass
            print(f"🗣️ Loading Qwen3-TTS '{self.model_name}' on {device} - first time downloads it...")
            self.model = Qwen3TTSModel.from_pretrained(self.model_name, **kwargs)
            self._need_reference()
            # Built once, reused for every line.
            if not self.reference_text:
                print("ℹ️  VOICE_TTS_REFERENCE_TEXT is empty: cloning from the voice timbre only. "
                      "Write what is said in the sample there for a closer clone.")
            self.clone_prompt = self.model.create_voice_clone_prompt(
                ref_audio=str(self.reference), ref_text=self.reference_text or None,
                x_vector_only_mode=not self.reference_text)
            print("✅ Qwen3-TTS loaded")
        return self.model

    def _qwen3(self, text: str, out: pathlib.Path):
        model = self._load_qwen3()
        wavs, rate = model.generate_voice_clone(
            text=text, language=QWEN_LANGUAGES.get(self._language_of(text), "Auto"), voice_clone_prompt=self.clone_prompt)
        write_wav(out, wavs[0], rate)

    # --- local: XTTS ---------------------------------------------------------

    def _load_xtts(self):
        if self.model is None:
            import os
            os.environ.setdefault("COQUI_TOS_AGREED", "1")  # non-commercial CPML; see README
            from TTS.api import TTS  # optional dependency (pip install coqui-tts)
            device = self._device(cfg["VOICE_TTS_DEVICE"])
            print(f"🗣️ Loading XTTS '{self.model_name}' on {device} - first time downloads ~2 GB...")
            self.model = TTS(self.model_name).to(device)
            print("✅ XTTS loaded")
        return self.model

    def _xtts(self, text: str, out: pathlib.Path):
        self._need_reference()
        self._load_xtts().tts_to_file(text=text, speaker_wav=str(self.reference),
                                      language=self._language_of(text), file_path=str(out))

    # --- local: Piper --------------------------------------------------------

    async def _piper(self, text: str, out: pathlib.Path):
        model = self._path(self.model_name)
        if not model:
            raise FileNotFoundError("VOICE_TTS_MODEL must point to a Piper .onnx voice (see README).")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "piper", "-m", str(model), "-f", str(out),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(proc.communicate(text.encode()), timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(f"piper exited with {proc.returncode}: {err.decode(errors='ignore')[-300:]}")

    # --- APIs ---------------------------------------------------------------

    async def _post(self, session: aiohttp.ClientSession, url: str, payload: dict, headers: dict) -> bytes:
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status != 200:
                hint = " - check VOICE_TTS_API_KEY" if resp.status in (401, 403) else ""
                raise RuntimeError(f"HTTP {resp.status}{hint}: {(await resp.text())[:300]}")
            return await resp.read()

    async def _api(self, text: str, out: pathlib.Path):
        bearer = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            p = self.provider
            if p in ("openai", "openai_compat"):
                payload = {"model": self.model_name, "input": text, "voice": self.voice, "response_format": "wav"}
                data = await self._post(session, f"{self.url}/v1/audio/speech", payload, bearer)
            elif p == "elevenlabs":
                payload = {"text": text, "model_id": self.model_name}
                if len(self.language) == 2:
                    payload["language_code"] = self.language
                data = await self._post(session, f"{self.url}/v1/text-to-speech/{self.voice}"
                                                 "?output_format=mp3_44100_128", payload, {"xi-api-key": self.key})
            elif p == "fish_audio":
                headers = dict(bearer, **({"model": self.model_name} if self.model_name else {}))
                payload = {"text": text, "reference_id": self.voice, "format": "mp3"}
                data = await self._post(session, f"{self.url}/v1/tts", payload, headers)
            elif p == "qwen_api":
                payload = {"model": self.model_name, "input": {
                    "text": text, "voice": self.voice,
                    "language_type": QWEN_LANGUAGES.get(self._language_of(text), "Auto")}}
                raw = await self._post(session, f"{self.url}/api/v1/services/aigc/multimodal-generation/generation",
                                       payload, bearer)
                import json
                audio_url = (json.loads(raw).get("output") or {}).get("audio", {}).get("url")
                if not audio_url:
                    raise RuntimeError(f"no audio in response: {raw[:300]!r}")
                async with session.get(audio_url) as resp:
                    resp.raise_for_status()
                    data = await resp.read()
            else:
                raise ValueError(f"unknown provider {p}")
        out.write_bytes(data)

    async def _edge(self, text: str, out: pathlib.Path):
        import edge_tts  # optional dependency (pip install edge-tts)
        await edge_tts.Communicate(text, self.voice).save(str(out))

    # -------------------------------------------------------------------------

    async def warm_up(self):
        loaders = {"qwen3": self._load_qwen3, "xtts": self._load_xtts}
        if self.provider in loaders:
            await asyncio.get_running_loop().run_in_executor(self.pool, loaders[self.provider])

    async def synthesize(self, text: str) -> pathlib.Path | None:
        """Audio file with `text` spoken, or None on failure."""
        text = text.strip()
        if not text:
            return None
        out = self._cache_path(text)
        if out.exists() and out.stat().st_size > 0:
            return out
        tmp = out.with_name(out.stem + ".tmp." + self.ext)
        loop = asyncio.get_running_loop()
        try:
            if self.provider == "qwen3":
                await loop.run_in_executor(self.pool, self._qwen3, text, tmp)
            elif self.provider == "xtts":
                await loop.run_in_executor(self.pool, self._xtts, text, tmp)
            elif self.provider == "piper":
                await self._piper(text, tmp)
            elif self.provider == "edge":
                await self._edge(text, tmp)
            elif self.provider in API_PRESETS:
                await self._api(text, tmp)
            else:
                return None
            tmp.replace(out)
            return out
        except ImportError as e:
            print(f"❌ TTS provider '{self.provider}' is not installed ({e}). See requirements-voice.txt.")
        except Exception as e:
            log("error", f"[TTS] {type(e).__name__}: {e}")
            print(f"❌ Text-to-speech failed ({self.provider}): {type(e).__name__}: {e}")
        tmp.unlink(missing_ok=True)
        return None
