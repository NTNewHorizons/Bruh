"""Turning a stream of 20 ms Discord audio frames into finished utterances.

No Discord and no config.txt here, so it can be tested on its own.
Discord gives decoded audio as 48 kHz stereo int16; speech recognition wants 16 kHz mono.
"""
from dataclasses import dataclass, field

import numpy as np

RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = RATE * FRAME_MS // 1000  # 320


def discord_pcm_to_16k(pcm: bytes) -> np.ndarray:
    """48 kHz stereo int16 -> 16 kHz mono int16 (channel average, then 3:1 box-filter decimation)."""
    x = np.frombuffer(pcm, dtype=np.int16)
    if x.size < 6:
        return np.zeros(0, dtype=np.int16)
    x = x[: x.size // 6 * 6].reshape(-1, 2).astype(np.float32).mean(axis=1)
    return x.reshape(-1, 3).mean(axis=1).astype(np.int16)


class Vad:
    """WebRTC VAD when installed (pip install webrtcvad-wheels), else a plain loudness threshold."""

    def __init__(self, aggressiveness: int = 2, energy_threshold: float = 450.0):
        self.energy_threshold = energy_threshold
        try:
            import webrtcvad
            self.vad = webrtcvad.Vad(max(0, min(3, aggressiveness)))
        except ImportError:
            self.vad = None

    def is_speech(self, frame: np.ndarray) -> bool:
        if frame.size != FRAME_SAMPLES:
            return False
        if self.vad is not None:
            # Very quiet frames are never speech, even if WebRTC thinks so (it loves breathing).
            if float(np.sqrt(np.mean(frame.astype(np.float32) ** 2))) < self.energy_threshold / 4:
                return False
            return self.vad.is_speech(frame.tobytes(), RATE)
        return float(np.sqrt(np.mean(frame.astype(np.float32) ** 2))) >= self.energy_threshold


@dataclass
class Utterance:
    audio: np.ndarray        # 16 kHz mono int16
    start: float             # monotonic time of the first voiced frame
    end: float               # monotonic time of the last voiced frame


@dataclass
class Endpointer:
    """Per-speaker state machine: silence -> speech -> (enough silence) -> finished utterance."""
    vad: Vad
    end_silence_ms: int = 700     # this much silence ends an utterance
    min_speech_ms: int = 300      # shorter blips (coughs, clicks) are dropped
    max_utterance_ms: int = 20000
    preroll_ms: int = 200         # audio kept from just before speech started

    _buf: list = field(default_factory=list)
    _pre: list = field(default_factory=list)
    _rest: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int16))
    _in_speech: bool = False
    _voiced_ms: int = 0
    _silence_ms: int = 0
    _start: float = 0.0
    _last_voiced: float = 0.0
    last_packet: float = 0.0

    def feed(self, samples: np.ndarray, now: float) -> list[Utterance]:
        """Feed 16 kHz mono audio; returns utterances that just finished."""
        self.last_packet = now
        data = np.concatenate([self._rest, samples]) if self._rest.size else samples
        n = data.size // FRAME_SAMPLES
        self._rest = data[n * FRAME_SAMPLES:]
        done = []
        for i in range(n):
            frame = data[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES]
            result = self._frame(frame, self.vad.is_speech(frame), now)
            if result is not None:
                done.append(result)
        return done

    @property
    def speaking(self) -> bool:
        return self._in_speech and self._silence_ms < 300

    def _frame(self, frame: np.ndarray, voiced: bool, now: float) -> Utterance | None:
        if not self._in_speech:
            self._pre.append(frame)
            if len(self._pre) > self.preroll_ms // FRAME_MS:
                self._pre.pop(0)
            if voiced:
                self._in_speech, self._buf, self._pre = True, list(self._pre), []
                self._voiced_ms, self._silence_ms = FRAME_MS, 0
                self._start = self._last_voiced = now
            return None

        self._buf.append(frame)
        if voiced:
            self._voiced_ms += FRAME_MS
            self._silence_ms = 0
            self._last_voiced = now
        else:
            self._silence_ms += FRAME_MS
        total_ms = len(self._buf) * FRAME_MS
        if self._silence_ms >= self.end_silence_ms or total_ms >= self.max_utterance_ms:
            return self._finish()
        return None

    def flush_if_idle(self, now: float) -> Utterance | None:
        """Discord stops sending packets when someone goes quiet, so time out on the clock too."""
        if self._in_speech and now - self.last_packet >= self.end_silence_ms / 1000:
            return self._finish()
        return None

    def _finish(self) -> Utterance | None:
        buf, voiced = self._buf, self._voiced_ms
        self._buf, self._in_speech, self._voiced_ms, self._silence_ms = [], False, 0, 0
        if voiced < self.min_speech_ms or not buf:
            return None
        # Trim trailing silence beyond 200 ms.
        keep = len(buf) - max(0, (self._silence_ms_trailing(buf) - 200) // FRAME_MS)
        return Utterance(np.concatenate(buf[:max(1, keep)]), self._start, self._last_voiced)

    def _silence_ms_trailing(self, buf: list) -> int:
        count = 0
        for frame in reversed(buf):
            if self.vad.is_speech(frame):
                break
            count += 1
        return count * FRAME_MS
