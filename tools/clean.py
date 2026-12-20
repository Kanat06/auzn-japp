"""Очистка звука капы — цепочка шагов на numpy (без внешних зависимостей).

Шаги (в этом порядке, каждый отключается):
  0. declick     — подавление щелчков (зубы/язык/слюна во рту): короткие широкополосные всплески, у которых
                   энергия кадра много выше медианы соседей, а спектр плоский; 0 — выкл, 1 — сильно.
  1. hpf_hz      — срез низких частот: гул, дыхание, удары/касания, дрейф PDM.
  2. denoise     — спектральный гейтинг: профиль шума = тихие кадры записи (или 20-й перцентиль по времени),
                   маска Винера с порогом и сглаживанием по времени/частоте; 0 — выкл, 1 — сильно.
  3. tilt_db_oct — подъём ВЧ (дБ на октаву выше tilt_pivot_hz, не больше tilt_max_db): возвращает ослабленные
                   во рту согласные (1.5–6 кГц).
  4. lpf_hz      — срез сверху (шипение АЦП/радио выше полезной полосы).
  5. agc_db      — выравнивание громкости по кадрам к цели (компрессор): тихие слоги подтягиваются.
  6. нормализация пика до 0.7 полной шкалы.
Всё в STFT: окно Ханна 512 (32 мс), шаг 128 (8 мс), восстановление overlap-add.
"""
import numpy as np

N, HOP = 512, 128

DEFAULTS = {"declick": 0.0, "hpf_hz": 100, "denoise": 0.0, "noise_pct": 15, "tilt_db_oct": 0.0, "tilt_pivot_hz": 500,
            "tilt_max_db": 24, "lpf_hz": 7600, "agc_db": 0.0}

PRESETS = {
    "сырой": {"hpf_hz": 0, "lpf_hz": 8000},
    "фильтр 80–7600": {"hpf_hz": 80},
    "шумодав": {"hpf_hz": 100, "denoise": 0.7},
    "ВЧ +6": {"hpf_hz": 120, "tilt_db_oct": 6},
    "шумодав + ВЧ +6": {"hpf_hz": 120, "denoise": 0.7, "tilt_db_oct": 6},
    "шумодав + ВЧ +9 + AGC": {"hpf_hz": 150, "denoise": 0.8, "tilt_db_oct": 9, "agc_db": 12},
    "сильно: ВЧ +12, AGC": {"hpf_hz": 200, "denoise": 0.9, "tilt_db_oct": 12, "tilt_pivot_hz": 400, "agc_db": 18},
    "антищелчки + фильтр": {"declick": 0.7, "hpf_hz": 100},
    "антищелчки + шумодав": {"declick": 0.8, "hpf_hz": 120, "denoise": 0.6},
    "антищелчки + шумодав + ВЧ +6": {"declick": 0.8, "hpf_hz": 120, "denoise": 0.6, "tilt_db_oct": 6},
    "телефонная полоса": {"hpf_hz": 300, "lpf_hz": 3400, "denoise": 0.6, "tilt_db_oct": 4, "agc_db": 10},
}


def stft(x):
    pad = np.concatenate([np.zeros(N), x, np.zeros(N)])
    n = 1 + (len(pad) - N) // HOP
    idx = np.arange(N)[None, :] + HOP * np.arange(n)[:, None]
    return np.fft.rfft(pad[idx] * np.hanning(N), axis=1), len(x)


def istft(S, length):
    w = np.hanning(N)
    fr = np.fft.irfft(S, N, axis=1) * w
    out = np.zeros(HOP * (len(S) - 1) + N)
    norm = np.zeros_like(out)
    for i, f in enumerate(fr):
        out[i * HOP:i * HOP + N] += f
        norm[i * HOP:i * HOP + N] += w * w
    out /= np.maximum(norm, 1e-8)
    return out[N:N + length]


def _smooth(a, k, axis):
    if k <= 1:
        return a
    ker = np.ones(k) / k
    return np.apply_along_axis(lambda v: np.convolve(v, ker, mode="same"), axis, a)


def process(samples, rate=16000, **params):
    """samples: int16/float массив. Возвращает (float32 в [-1,1], отчёт по шагам)."""
    p = dict(DEFAULTS, **{k: v for k, v in params.items() if v is not None})
    x = np.asarray(samples, dtype=np.float64)
    x = (x - x.mean()) / 32768.0
    S, n = stft(x)
    f = np.fft.rfftfreq(N, 1 / rate)
    mag = np.abs(S)
    report = {}
    if p["declick"] > 0:
        e = np.sum(mag ** 2, axis=1) + 1e-12
        k = 15  # медиана по ±60 мс
        pad = np.pad(np.log(e), k, mode="edge")
        med = np.array([np.median(pad[i:i + 2 * k + 1]) for i in range(len(e))])
        excess = np.log(e) - med                                # во сколько раз (ln) кадр громче окружения
        lm = np.log(mag + 1e-12)
        flat = np.exp(lm.mean(axis=1)) / (mag.mean(axis=1) + 1e-12)  # 0 тон … 1 шум
        thr = 2.5 - 1.5 * p["declick"]                          # ln: от ~12 до ~2.7 раза
        click = (excess > thr) & (flat > 0.25 - 0.1 * p["declick"])
        click = np.convolve(click.astype(float), np.ones(3), "same") > 0  # захватить фронты
        gain = np.where(click, np.exp(-(excess - thr * 0.5).clip(0) * p["declick"]), 1.0)
        S = S * gain[:, None]
        mag = np.abs(S)
        report["clicks"] = int(click.sum())
    # 1–4: частотные маски
    g = np.ones_like(f)
    if p["hpf_hz"] > 0:
        g *= 1 / (1 + (p["hpf_hz"] / np.maximum(f, 1)) ** 8)  # ~ Баттерворт 4-го порядка по модулю
    if p["lpf_hz"] < rate / 2:
        g *= 1 / (1 + (f / p["lpf_hz"]) ** 8)
    if p["tilt_db_oct"]:
        oct_ = np.log2(np.maximum(f, 1) / p["tilt_pivot_hz"])
        g *= 10 ** (np.clip(oct_ * p["tilt_db_oct"], 0, p["tilt_max_db"]) / 20)
    S = S * g
    mag = np.abs(S)
    # 2: спектральный гейтинг
    if p["denoise"] > 0:
        e = mag.mean(axis=1)
        quiet = e <= np.percentile(e, p["noise_pct"])
        noise = np.median(mag[quiet], axis=0) if quiet.sum() > 5 else np.percentile(mag, 20, axis=0)
        snr = mag / (noise[None, :] * (1 + 2 * p["denoise"]) + 1e-12)
        mask = np.clip((snr ** 2 - 1) / (snr ** 2 + 1e-12), 0, 1)  # Винер-подобная маска
        floor = 10 ** (-(6 + 24 * p["denoise"]) / 20)            # не глушим в ноль: меньше «музыкального» шума
        mask = np.maximum(_smooth(_smooth(mask, 5, 0), 3, 1), floor)
        S = S * mask
        report["noise_frames"] = int(quiet.sum())
    y = istft(S, n)
    # 5: AGC по кадрам 20 мс
    if p["agc_db"] > 0:
        w = int(0.02 * rate)
        nfr = max(1, len(y) // w)
        rms = np.sqrt(np.mean(y[:nfr * w].reshape(nfr, w) ** 2, axis=1)) + 1e-9
        lvl = 20 * np.log10(rms)
        target = np.percentile(lvl, 90)
        gate = lvl > np.percentile(lvl, 30)  # тишину не поднимаем
        gain_db = np.where(gate, np.clip(target - lvl, 0, p["agc_db"]), 0)
        gain_db = _smooth(gain_db, 9, 0)
        gain = np.repeat(10 ** (gain_db / 20), w)
        gain = np.concatenate([gain, np.full(len(y) - len(gain), gain[-1] if len(gain) else 1)])
        y = y * gain
    peak = np.max(np.abs(y)) + 1e-12
    y = (y / peak * 0.7).astype(np.float32)
    report["params"] = p
    return y, report


def to_int16(y):
    return (np.clip(y, -1, 1) * 32767).astype(np.int16)
