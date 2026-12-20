#!/usr/bin/env python3
"""Живое распознавание фраз изо рта: запись в память капы с бипами, нарезка, DTW-kNN по датасету, вывод на страницу.

После каждого бипа пользователь говорит ЛЮБУЮ из обученных фраз. Шаблоны — все записи датасета
(признаки кешируются в <датасет>/templates.npz). Результат: топ-3 фразы с голосами и дистанцией;
каждый кусок сохраняется в recordings/live/ (с угаданной фразой — для проверки и дообучения).

    .venv/bin/python tools/live_recognize.py --dataset recordings/dataset/session_01 --n 5
"""
import argparse
import collections
import csv
import glob
import json
import os
import subprocess
import sys
import time
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from batch_take import API, beep_file, post  # noqa: E402
from train_dtw import dtw, featurize  # noqa: E402
from wavio import write_wav  # noqa: E402
import array  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RATE, SPEAK_S, GAP_S, PRE_S = 16000, 3.0, 1.5, 0.2


def load_templates(ds):
    rows = list(csv.DictReader(open(os.path.join(ds, "manifest.csv"), encoding="utf-8")))
    cache = os.path.join(ds, "templates.npz")
    key = ",".join(r["file"] for r in rows)
    if os.path.exists(cache):
        z = np.load(cache, allow_pickle=True)
        if str(z["key"]) == key:
            return list(z["feats"]), list(z["labels"])
    feats, labels = [], []
    for r in rows:
        w = wave.open(os.path.join(ds, r["file"]))
        f, _ = featurize(np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16))
        feats.append(f)
        labels.append(r["text"])
    np.savez(cache, feats=np.array(feats, dtype=object), labels=np.array(labels), key=key)
    return feats, labels


def classify(seg, feats, labels, k=5):
    f, dur = featurize(seg)
    d = np.array([dtw(f, t) for t in feats])
    order = np.argsort(d)[:k]
    vote = collections.Counter()
    for j in order:
        vote[labels[j]] += 1.0 / (1e-3 + d[j])  # голос ближе — весомее
    tot = sum(vote.values())
    top = [(lab, round(v / tot, 2), round(float(min(d[j] for j in order if labels[j] == lab)), 3))
           for lab, v in vote.most_common(3)]
    return top, dur


def show(payload):
    try:
        post("show", payload)
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="recordings/dataset/session_01")
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--gain", type=int, default=20)
    ap.add_argument("--delay", type=float, default=6.0)
    a = ap.parse_args()
    feats, labels = load_templates(a.dataset)
    total_ms = int((a.n * (SPEAK_S + GAP_S + 0.3) + 2.0) * 1000)
    if total_ms > 32000:
        sys.exit("слишком много бипов на один заход")
    beep = beep_file()
    show({"stage": "start", "n": a.n, "phrases": sorted(set(labels))})
    post("connect", {})
    t_cmd = time.time()
    r = post("flash", {"test": "t2_mouth_voice", "gain": a.gain, "note": "live", "ms": total_ms,
                       "delay_ms": int(a.delay * 1000), "quiet": True})
    if not r.get("ok"):
        sys.exit(f"капа не начала запись: {r}")
    t_rec = time.time() + a.delay
    time.sleep(max(0, t_rec - time.time()) + 0.7)
    marks = []
    for i in range(a.n):
        subprocess.run(["pw-play", beep], check=False)
        tb = time.time() - t_rec
        marks.append(tb)
        show({"stage": "speak", "i": i + 1, "n": a.n})
        print(f"  бип {i + 1}: {tb:5.1f} с", flush=True)
        time.sleep(SPEAK_S + GAP_S)
    show({"stage": "fetch"})
    deadline, path = time.time() + 150, None
    while time.time() < deadline:
        c = [p[:-4] + ".json" for p in glob.glob(os.path.join(ROOT, "recordings/sessions/*/t2_mouth_voice_*.wav"))
             if os.path.getmtime(p) > t_cmd and os.path.exists(p[:-4] + ".json")]
        if c:
            path = max(c, key=os.path.getmtime)
            break
        time.sleep(1.5)
    if not path:
        show({"stage": "error", "text": "капа не отдала запись"})
        sys.exit("капа не отдала запись")
    w = wave.open(path[:-5] + ".wav")
    x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    out_dir = os.path.join(ROOT, "recordings/live", time.strftime("%Y-%m-%d"))
    os.makedirs(out_dir, exist_ok=True)
    results = []
    for i, tb in enumerate(marks):
        seg = x[int((tb - PRE_S) * RATE):int((tb + SPEAK_S) * RATE)]
        top, dur = classify(seg, feats, labels)
        name = f"{time.strftime('%H%M%S')}_{i + 1}"
        aa = array.array("h")
        aa.frombytes(seg.tobytes())
        write_wav(os.path.join(out_dir, name + ".wav"), aa, RATE)
        json.dump({"guess": top, "source": os.path.relpath(path, ROOT), "beep_s": tb},
                  open(os.path.join(out_dir, name + ".json"), "w"), ensure_ascii=False, indent=1)
        results.append({"i": i + 1, "top": top, "wav": None})
        show({"stage": "result", "i": i + 1, "n": a.n, "top": top})
        print(f"  {i + 1}: «{top[0][0]}» ({top[0][1] * 100:.0f}%)   затем: " +
              ", ".join(f"«{t}» {p * 100:.0f}%" for t, p, _ in top[1:]), flush=True)
    show({"stage": "done", "results": results})


if __name__ == "__main__":
    main()
