"""WAV и простые метрики PCM16 без внешних зависимостей."""
import array
import math
import os
import struct
import sys
import wave


def unsigned16_to_signed(raw: bytes) -> array.array:
    """PDMIn CircuitPython с массивом 'H' даёт беззнаковые отсчёты со смещением 32768."""
    u = array.array("H")
    u.frombytes(raw)
    if sys.byteorder != "little":
        u.byteswap()
    return array.array("h", (v - 32768 for v in u))


def write_wav(path: str, samples: array.array, rate: int) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    data = samples
    if sys.byteorder != "little":
        data = array.array("h", samples)
        data.byteswap()
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data.tobytes())


def pcm16_stats(samples) -> dict:
    n = len(samples)
    if n == 0:
        return {"n": 0}
    mean = sum(samples) / n
    rms = math.sqrt(sum((s - mean) ** 2 for s in samples) / n)
    clip = sum(1 for s in samples if s >= 32767 or s <= -32768)
    peak = max(abs(s - mean) for s in samples)
    return {
        "n": n,
        "dc": round(mean, 1),
        "rms": round(rms, 1),
        "rms_dbfs": round(20 * math.log10(rms / 32768), 1) if rms > 0 else float("-inf"),
        "peak": int(peak),
        "clipped": clip,
        "constant": rms == 0,
    }
