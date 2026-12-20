#!/usr/bin/env python3
"""Быстрый словарь по USB (капа на кабеле — только в руке у губ, не во рту): подсказка → бип → 3 с записи.

    .venv/bin/python tools/usb_vocab.py record --reps 3 --dataset recordings/dataset/en_usb
    .venv/bin/python tools/usb_vocab.py live --dataset recordings/dataset/en_usb
"""
import argparse
import array
import csv
import os
import subprocess
import sys
import time
import zlib

import numpy as np
import serial

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from batch_take import beep_file  # noqa: E402
from live_recognize import classify, load_templates  # noqa: E402
from protocol import ClipHeader  # noqa: E402
from wavio import write_wav  # noqa: E402

VOCAB = ["hello", "how are you", "good", "send five dollars", "yes"]
BEEP = beep_file()


def rec(ser, ms=3000):
    ser.reset_input_buffer()
    ser.write(f"REC {ms}\n".encode())
    end = time.time() + ms / 1000 + 8
    line = b""
    while time.time() < end:
        line = ser.readline().strip()
        if line.startswith(b"CLIP") or line.startswith(b"ERR"):
            break
    if not line.startswith(b"CLIP"):
        raise RuntimeError(f"плата: {line!r}")
    h = ClipHeader.parse(line.decode())
    pcm = ser.read(h.samples * 2)
    ser.readline(); ser.readline()
    if len(pcm) != h.samples * 2 or zlib.crc32(pcm) != h.crc32:
        raise RuntimeError("клип повреждён")
    return np.frombuffer(pcm, dtype=np.int16)


def say(text):
    subprocess.run(["espeak-ng", "-v", "en-us", "-s", "150", text], check=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["record", "live"])
    ap.add_argument("--dataset", default="recordings/dataset/en_usb")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--port", default="/dev/ttyACM0")
    a = ap.parse_args()
    ser = serial.Serial(a.port, 115200, timeout=1)
    time.sleep(0.3)
    ser.write(b"STOP\n"); time.sleep(0.2)
    ser.write(b"GAIN 40\n"); time.sleep(0.2); ser.reset_input_buffer()
    if a.mode == "record":
        os.makedirs(a.dataset, exist_ok=True)
        man = os.path.join(a.dataset, "manifest.csv")
        rows = list(csv.DictReader(open(man, encoding="utf-8"))) if os.path.exists(man) else []
        n = len(rows)
        for r in range(a.reps):
            for ph in VOCAB:
                say(ph)
                subprocess.run(["pw-play", BEEP], check=False)
                x = rec(ser)
                n += 1
                fname = f"{n:04d}_usb.wav"
                aa = array.array("h"); aa.frombytes(x.tobytes())
                write_wav(os.path.join(a.dataset, fname), aa, 16000)
                rows.append({"id": f"{n:04d}", "file": fname, "text": ph, "source": f"usb@{time.time():.0f}"})
                print(f"  ✔ {n:04d} «{ph}»", flush=True)
                time.sleep(0.5)
        with open(man, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, ["id", "file", "text", "source"]); w.writeheader(); w.writerows(rows)
        cache = os.path.join(a.dataset, "templates.npz")
        if os.path.exists(cache):
            os.remove(cache)
        print(f"словарь: {len(rows)} записей")
    else:
        feats, labels = load_templates(a.dataset)
        for i in range(a.n):
            subprocess.run(["pw-play", BEEP], check=False)
            x = rec(ser)
            top, _ = classify(x, feats, labels, k=3)
            print(f"  {i + 1}: «{top[0][0]}» ({top[0][1] * 100:.0f}%)   затем: " +
                  ", ".join(f"«{t}» {p * 100:.0f}%" for t, p, _ in top[1:]), flush=True)
            say(top[0][0])
            time.sleep(0.8)


if __name__ == "__main__":
    main()
