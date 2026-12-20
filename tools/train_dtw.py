#!/usr/bin/env python3
"""Первая проверка «своей модели»: ближайший сосед по DTW на лог-мел признаках (без обучения весов).

Для каждой записи датасета: обрезка до речи (энергия > пол + 6 дБ, с запасом), фильтр 80–7600 Гц,
40 лог-мел полос × кадры 25 мс / шаг 10 мс, нормализация по записи (CMVN). Метка записи угадывается
по ближайшим (k=3, голосование) записям остальных; честный режим исключает ВЕСЬ заход, из которого запись
(соседние записи одного захода похожи по положению капы и не должны подсказывать).

    .venv/bin/python tools/train_dtw.py recordings/dataset/session_01
"""
import argparse
import collections
import csv
import json
import os
import sys
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from analysis import highpass  # noqa: E402

RATE, NFFT, WIN, HOP, NMEL = 16000, 512, 400, 160, 40


def mel_fb():
    hz2mel = lambda f: 2595 * np.log10(1 + f / 700)  # noqa: E731
    mel2hz = lambda m: 700 * (10 ** (m / 2595) - 1)  # noqa: E731
    pts = mel2hz(np.linspace(hz2mel(80), hz2mel(7600), NMEL + 2))
    bins = np.floor((NFFT + 1) * pts / RATE).astype(int)
    fb = np.zeros((NMEL, NFFT // 2 + 1))
    for i in range(NMEL):
        a, b, c = bins[i], bins[i + 1], bins[i + 2]
        fb[i, a:b] = (np.arange(a, b) - a) / max(1, b - a)
        fb[i, b:c] = (c - np.arange(b, c)) / max(1, c - b)
    return fb


FB = mel_fb()


def featurize(x):
    y = highpass(x.astype(np.float64) - x.mean(), RATE) / 32768
    n = 1 + (len(y) - WIN) // HOP
    fr = y[np.arange(WIN)[None, :] + HOP * np.arange(n)[:, None]] * np.hamming(WIN)
    p = np.abs(np.fft.rfft(fr, NFFT, axis=1)) ** 2
    e = 10 * np.log10(p.sum(axis=1) + 1e-12)
    act = np.where(e > np.percentile(e, 10) + 6)[0]
    if len(act) < 5:
        act = np.arange(n)
    a, b = max(0, act[0] - 5), min(n, act[-1] + 6)  # ±50 мс запаса
    m = np.log(p[a:b] @ FB.T + 1e-10)
    m = (m - m.mean(axis=0)) / (m.std(axis=0) + 1e-6)
    return m.astype(np.float32), (b - a) * HOP / RATE


def dtw(a, b):
    """DTW с косинусной дистанцией и полосой Сако–Чиба; нормировка на длину пути."""
    an = a / (np.linalg.norm(a, axis=1, keepdims=True) + 1e-9)
    bn = b / (np.linalg.norm(b, axis=1, keepdims=True) + 1e-9)
    c = 1 - an @ bn.T
    n, m = c.shape
    band = max(abs(n - m) + 10, int(0.3 * max(n, m)))
    D = np.full((n + 1, m + 1), np.inf)
    D[0, 0] = 0
    for i in range(1, n + 1):
        j0, j1 = max(1, i * m // n - band), min(m, i * m // n + band)
        for j in range(j0, j1 + 1):
            D[i, j] = c[i - 1, j - 1] + min(D[i - 1, j], D[i, j - 1], D[i - 1, j - 1])
    return D[n, m] / (n + m)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("--k", type=int, default=3)
    a = ap.parse_args()
    rows = list(csv.DictReader(open(os.path.join(a.dataset, "manifest.csv"), encoding="utf-8")))
    X, y, grp, dur = [], [], [], []
    for r in rows:
        w = wave.open(os.path.join(a.dataset, r["file"]))
        f, d = featurize(np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16))
        X.append(f); y.append(r["text"]); dur.append(d)
        grp.append(r["source"].split("@")[0])  # один 31-с заход = одна группа
    labels = sorted(set(y))
    N = len(X)
    print(f"записей {N}, фраз {len(labels)}, заходов {len(set(grp))}; длина речи {np.min(dur):.2f}–{np.max(dur):.2f} с")
    Dm = np.zeros((N, N))
    for i in range(N):
        for j in range(i + 1, N):
            Dm[i, j] = Dm[j, i] = dtw(X[i], X[j])
    res = {}
    for mode in ("обычный (без самой записи)", "честный (без всего её захода)"):
        conf = collections.Counter()
        ok = 0
        for i in range(N):
            cand = [j for j in range(N) if j != i and (mode.startswith("обычный") or grp[j] != grp[i])]
            nn = sorted(cand, key=lambda j: Dm[i, j])[:a.k]
            vote = collections.Counter(y[j] for j in nn)
            pred = max(vote, key=lambda t: (vote[t], -min(Dm[i, j] for j in nn if y[j] == t)))
            conf[(y[i], pred)] += 1
            ok += pred == y[i]
        acc = ok / N
        res[mode] = {"accuracy": round(acc, 3), "confusion": {f"{t}→{p}": c for (t, p), c in conf.items()}}
        print(f"\n{mode}: точность {acc * 100:.0f}% ({ok}/{N}); случайно было бы {100 / len(labels):.0f}%")
        print("  по фразам: " + ", ".join(f"{t} {sum(c for (tt, p), c in conf.items() if tt == t and p == t)}/"
                                         f"{sum(c for (tt, p), c in conf.items() if tt == t)}" for t in labels))
        errs = sorted(((c, t, p) for (t, p), c in conf.items() if t != p), reverse=True)[:6]
        print("  частые путаницы: " + ("; ".join(f"«{t}»→«{p}» ×{c}" for c, t, p in errs) or "нет"))
    json.dump({"n": N, "labels": labels, "k": a.k, "results": res},
              open(os.path.join(a.dataset, "dtw_eval.json"), "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
