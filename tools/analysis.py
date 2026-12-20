"""Акустические признаки записи — одни формулы для веб-интерфейса, сравнения тестов и датасета.

Кадры 32 мс (512 отсч.), шаг 16 мс, окно Ханна, предварительно ВЧ-фильтр 80 Гц (убирает дрейф/DC PDM).
Шумовой пол = 10-й перцентиль энергии кадров; «активные» кадры (VAD) = выше пола на 6 дБ.
Полосы выбраны под речь/шёпот: шёпот почти без голосового тона (<500 Гц), энергия в шумных
согласных 1.5–6 кГц.
"""
import numpy as np

FRAME = 512
HOP = 256
BANDS = [(80, 500), (500, 1500), (1500, 3000), (3000, 6000), (6000, 8000)]
BAND_NAMES = ["80–500", "500–1.5k", "1.5–3k", "3–6k", "6–8k"]
VAD_DB = 6.0
EPS = 1e-12


def _frames(x):
    n = 1 + max(0, (len(x) - FRAME) // HOP)
    idx = np.arange(FRAME)[None, :] + HOP * np.arange(n)[:, None]
    return x[idx] if len(x) >= FRAME else np.zeros((0, FRAME))


def highpass(x, rate, fc=80.0):
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / rate)
    X[f < fc] = 0
    return np.fft.irfft(X, len(x))


def features(samples, rate=16000):
    """samples: int16-подобный массив. Возвращает словарь признаков (JSON-совместимый)."""
    raw = np.asarray(samples, dtype=np.float64)
    if len(raw) < FRAME * 4:
        return {"error": "слишком коротко"}
    x = highpass(raw - raw.mean(), rate) / 32768.0
    fr = _frames(x) * np.hanning(FRAME)
    spec = np.abs(np.fft.rfft(fr, axis=1)) ** 2  # мощность, кадр × частота
    freqs = np.fft.rfftfreq(FRAME, 1 / rate)
    frame_rms = np.sqrt(np.mean(_frames(x) ** 2, axis=1)) + EPS
    frame_db = 20 * np.log10(frame_rms)
    floor_db = float(np.percentile(frame_db, 10))
    active = frame_db > floor_db + VAD_DB
    quiet = frame_db <= np.percentile(frame_db, 30)
    act = active if active.any() else np.ones_like(active)

    p = spec[act]
    psum = p.sum(axis=1) + EPS
    centroid = float(np.mean((p * freqs).sum(axis=1) / psum))
    cum = np.cumsum(p, axis=1) / psum[:, None]
    rolloff = float(np.mean(freqs[np.argmax(cum >= 0.85, axis=1)]))
    band_mask = (freqs >= 80)
    flat = np.exp(np.mean(np.log(p[:, band_mask] + EPS), axis=1)) / (np.mean(p[:, band_mask], axis=1) + EPS)
    zc = np.mean(np.abs(np.diff(np.sign(_frames(x)[act]), axis=1)) > 0, axis=1)

    bands = []
    for (lo, hi), name in zip(BANDS, BAND_NAMES):
        m = (freqs >= lo) & (freqs < hi)
        e_act = spec[act][:, m].sum(axis=1).mean() + EPS
        e_quiet = spec[quiet][:, m].sum(axis=1).mean() + EPS if quiet.any() else EPS
        bands.append({"band": name, "lo": lo, "hi": hi,
                      "level_db": round(float(10 * np.log10(e_act)), 1),
                      "snr_db": round(float(10 * np.log10(e_act / e_quiet)), 1)})
    total = sum(10 ** (b["level_db"] / 10) for b in bands)
    for b in bands:
        b["share"] = round(10 ** (b["level_db"] / 10) / total, 3)

    return {
        "duration_s": round(len(raw) / rate, 2),
        "peak_dbfs": round(float(20 * np.log10(np.max(np.abs(raw)) / 32768 + EPS)), 1),
        "clipped": int(np.sum(np.abs(raw) >= 32767)),
        "dc": round(float(raw.mean()), 1),
        "floor_dbfs": round(floor_db, 1),
        "active_dbfs": round(float(20 * np.log10(np.sqrt(np.mean(frame_rms[act] ** 2)))), 1),
        "snr_db": round(float(np.percentile(frame_db, 95) - floor_db), 1),
        "vad_frac": round(float(active.mean()), 3),
        "centroid_hz": round(centroid),
        "rolloff85_hz": round(rolloff),
        "flatness": round(float(np.mean(flat)), 3),
        "zcr": round(float(np.mean(zc)), 3),
        "bands": bands,
        "frame_ms": FRAME * 1000 // rate, "hop_ms": HOP * 1000 // rate, "vad_db": VAD_DB,
    }
