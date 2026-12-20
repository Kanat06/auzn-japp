#!/usr/bin/env python3
"""Пакетная запись датасета: одна длинная запись в память капы, ноутбук подсказывает фразы по очереди.

Для каждой фразы: ноутбук произносит фразу → бип → 3 с на ответ → 1 с паузы. Время бипов фиксируется
от начала записи на капе, после выгрузки запись режется на куски [бип − 0.2 с; бип + 3.0 с] и каждый кусок
попадает в датасет со своей меткой (как tools/dataset_add.py). Нужен запущенный tools/web/server.py.

    .venv/bin/python tools/batch_take.py --dataset recordings/dataset/session_01 "включи свет" "да" "нет"
"""
import argparse
import csv
import glob
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave
from datetime import datetime, timezone

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from analysis import features  # noqa: E402
from wavio import write_wav  # noqa: E402
import array  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API = "http://127.0.0.1:8765/api/"
RATE = 16000
SPEAK_S, GAP_S, PRE_S = 3.0, 1.0, 0.2
FIELDS = ["id", "file", "text", "mode", "duration_s", "integrity", "snr_db", "clipped", "gain_db", "fw",
          "asr_raw", "wer_raw", "asr_clean", "wer_clean", "source", "utc"]


def post(op, body):
    req = urllib.request.Request(API + op, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=60).read())


def beep_file():
    p = os.path.join(tempfile.gettempdir(), "umit_beep.wav")
    t = np.arange(int(0.18 * 48000)) / 48000
    y = (0.5 * np.sin(2 * np.pi * 880 * t) * np.hanning(len(t)) * 32767).astype(np.int16)
    w = wave.open(p, "wb")
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000); w.writeframes(y.tobytes()); w.close()
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("phrases", nargs="+")
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--mode", default="mouth_voice")
    ap.add_argument("--gain", type=int, default=20)
    ap.add_argument("--delay", type=float, default=6.0, help="секунд, чтобы положить капу в рот")
    ap.add_argument("--address", help="MAC капы (если их несколько)")
    ap.add_argument("--lang", default="ru", help="голос подсказок espeak: ru / en")
    ap.add_argument("--reslice", help="не записывать: нарезать готовую запись (json) по --marks")
    ap.add_argument("--marks", type=float, nargs="*", default=[], help="время бипов, с (для --reslice)")
    a = ap.parse_args()
    slot = 1.8 + SPEAK_S + GAP_S  # подсказка (оценка) + ответ + пауза
    total_ms = int((len(a.phrases) * slot + 2.0) * 1000)
    if total_ms > 32000:
        sys.exit(f"слишком много фраз на один заход ({total_ms / 1000:.0f} с > 32 с памяти капы)")
    if a.reslice:
        path, marks = a.reslice, list(zip(a.phrases, a.marks))
        return save_slices(a, path, marks)
    beep = beep_file()
    post("connect", {"address": a.address} if a.address else {})
    t_cmd = time.time()
    r = post("flash", {"test": "t2_mouth_voice", "gain": a.gain, "note": " | ".join(a.phrases),
                       "ms": total_ms, "delay_ms": int(a.delay * 1000), "quiet": True})
    if not r.get("ok"):
        sys.exit(f"капа не начала запись: {r}")
    t_rec = time.time() + a.delay  # капа стартует через delay после FARM (ответ пришёл после FARM)
    print(f"запись {total_ms / 1000:.0f} с, старт через {a.delay:.0f} с", flush=True)
    time.sleep(max(0, t_rec - time.time()) + 0.5)
    marks = []
    for ph in a.phrases:
        if time.time() - t_rec + 1.5 + SPEAK_S > total_ms / 1000:  # не успеем записать ответ до конца памяти
            print(f"  «{ph}»: не помещается в этот заход — пропуск")
            continue
        subprocess.run(["espeak-ng", "-v", a.lang, "-s", "150", ph], check=False)
        subprocess.run(["pw-play", beep], check=False)
        tb = time.time() - t_rec
        marks.append((ph, tb))
        print(f"  {tb:5.1f} с  «{ph}»", flush=True)
        time.sleep(SPEAK_S + GAP_S)
    # ждём, пока сервер выгрузит запись в recordings/sessions
    deadline = time.time() + 150
    path = None
    while time.time() < deadline:
        # по WAV: JSON переписывается позже (распознавание) и может «омолодить» старую запись
        c = [p[:-4] + ".json" for p in glob.glob(os.path.join(ROOT, "recordings/sessions/*/t2_mouth_voice_*.wav"))
             if os.path.getmtime(p) > t_cmd and os.path.exists(p[:-4] + ".json")]
        if c:
            path = max(c, key=os.path.getmtime)
            break
        time.sleep(2)
    if not path:
        sys.exit("капа не отдала запись (за 150 с) — выньте капу, запись осталась в её памяти")
    save_slices(a, path, marks)


def save_slices(a, path, marks):
    m = json.load(open(path))
    w = wave.open(path[:-5] + ".wav")
    x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    print(f"получено: {os.path.basename(path)}, {len(x) / RATE:.1f} с, целостность {m.get('integrity')}")
    os.makedirs(a.dataset, exist_ok=True)
    man = os.path.join(a.dataset, "manifest.csv")
    n = sum(1 for _ in open(man, encoding="utf-8")) - 1 if os.path.exists(man) else 0
    rows = []
    for ph, tb in marks:
        s0, s1 = int((tb - PRE_S) * RATE), int((tb + SPEAK_S) * RATE)
        seg = x[max(0, s0):min(len(x), s1)]
        if len(seg) < RATE:
            print(f"  «{ph}»: кусок вне записи — пропуск")
            continue
        n += 1
        rid = f"{n:04d}"
        fname = f"{rid}_{a.mode}.wav"
        aa = array.array("h")
        aa.frombytes(seg.tobytes())
        write_wav(os.path.join(a.dataset, fname), aa, RATE)
        f = features(seg, RATE)
        row = {"id": rid, "file": fname, "text": ph, "mode": a.mode, "duration_s": round(len(seg) / RATE, 2),
               "integrity": m.get("integrity"), "snr_db": f.get("snr_db"), "clipped": f.get("clipped"),
               "gain_db": m.get("gain_db"), "fw": m.get("fw"), "source": os.path.relpath(path, ROOT) + f"@{tb:.2f}s",
               "utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        json.dump(dict(row, beep_s=round(tb, 3), window_s=[round(tb - PRE_S, 3), round(tb + SPEAK_S, 3)],
                       session_meta={k: v for k, v in m.items() if k not in ("asr",)}),
                  open(os.path.join(a.dataset, f"{rid}_{a.mode}.json"), "w"), ensure_ascii=False, indent=1)
        new = not os.path.exists(man)
        with open(man, "a", newline="", encoding="utf-8") as fh:
            wr = csv.DictWriter(fh, FIELDS)
            if new:
                wr.writeheader()
            wr.writerow({k: row.get(k, "") for k in FIELDS})
        rows.append(row)
        print(f"  ✔ {rid} «{ph}» SNR {row['snr_db']} дБ, клиппинг {row['clipped']}")
    print(f"в датасет добавлено {len(rows)} из {len(marks)}")


if __name__ == "__main__":
    main()
