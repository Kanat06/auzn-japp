#!/usr/bin/env python3
"""Auzn Japp (Úmit Silent Pay) — тихий диалог и платёж между двумя людьми с капами (концепт для Zcash Build Weekend).

Ход: говорящий шепчет фразу изо рта → капа пишет звук в свою память (BLE рвётся во рту) → хаб забирает
запись по BLE → распознаёт фразу своей моделью (DTW-kNN по личным шаблонам говорящего) → фраза шифруется
(ChaCha20-Poly1305, общий ключ пары) и прячется в текст-прикрытие (стеганография, tools/stego.py) →
отправляется shielded-транзакцией Zcash testnet с этим memo (реальный TXID) → собеседник слышит фразу
в наушнике (espeak-ng, свой канал: А — левое ухо, Б — правое).
«отправь пять долларов» → плательщик слышит запрос и подтверждает словом «да» → перевод TAZ на сумму $5
по курсу ZEC (zingolib current_price; без курса — фиксированно) → получатель слышит «получено».

    .venv/bin/python tools/silent_pay.py --script     # сценарий для видео: А и Б по очереди
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from batch_take import post  # noqa: E402
from live_recognize import classify, load_templates  # noqa: E402
from stego import hide, visible  # noqa: E402
import stego  # noqa: E402
from zec_whisper import load_key, zingo  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VOCAB = ["hello", "how are you", "good", "send five dollars", "yes"]
PEOPLE = {
    "A": {"name": "Kanat", "wallet": "~/zec/sender", "pan": "left",
          "addr": "utest1wzktzzxe6v58yzp5dxqfthpn659ew27q0vm452yfwmnleyxg5qzxxuqlehc89qcr75ynywsxuc66aa2vsves6ertg20a2n0x4gk7qyua"},
    "B": {"name": "Friend", "wallet": "~/zec/receiver", "pan": "right",
          "addr": "utest16kwrtzfwxnel34ecer79srtyfu2a5lh8we4vdfx48l3dntudffjhg3h7sc95zz0zcu498rchwp3jm3wancecdxnx6vqn6ka7eglufmsn"},
}
LOG = os.path.join(ROOT, "recordings", "silent_pay_log.jsonl")
USD_FALLBACK_ZAT = 1_000_000  # 0.01 TAZ, если курс недоступен (тестнет)


def log(ev):
    ev["t"] = time.strftime("%H:%M:%S")
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    try:
        post("show", {"stage": "dialog", **ev})
    except Exception:
        pass


def say(who, text):
    """Голос в наушник собеседника: espeak → стерео, только своё ухо."""
    pan = PEOPLE[who]["pan"]
    tmp = tempfile.mktemp(suffix=".wav")
    subprocess.run(["espeak-ng", "-v", "en-us", "-s", "150", "-w", tmp, text], check=False)
    flt = "pan=stereo|c0=c0|c1=0*c0" if pan == "left" else "pan=stereo|c0=0*c0|c1=c0"
    st = tmp + ".st.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", tmp, "-af", flt, st], check=False)
    subprocess.run(["pw-play", st if os.path.exists(st) else tmp], check=False)
    print(f"  🎧 [{PEOPLE[who]['name']}, {pan}] «{text}»", flush=True)


def listen(who, templates, seconds=3.0):
    """Одна фраза изо рта говорящего: запись в память его капы → выгрузка → распознавание."""
    cap = PEOPLE[who].get("capa")
    post("connect", {"address": cap} if cap else {})
    t_cmd = time.time()
    r = post("flash", {"test": "t2_mouth_voice", "gain": 20, "note": f"silent_pay:{who}",
                       "ms": int(seconds * 1000) + 600, "delay_ms": 1500, "quiet": True})
    if not r.get("ok"):
        raise RuntimeError(f"капа {who}: {r}")
    time.sleep(1.4)
    subprocess.run(["pw-play", BEEP], check=False)  # «говори»
    deadline, path = time.time() + 120, None
    import glob
    while time.time() < deadline:
        c = [p[:-4] + ".json" for p in glob.glob(os.path.join(ROOT, "recordings/sessions/*/t2_mouth_voice_*.wav"))
             if os.path.getmtime(p) > t_cmd and os.path.exists(p[:-4] + ".json")]
        if c:
            path = max(c, key=os.path.getmtime)
            break
        time.sleep(1)
    if not path:
        raise RuntimeError("капа не отдала запись")
    w = wave.open(path[:-5] + ".wav")
    x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    feats, labels = templates
    top, _ = classify(x, feats, labels)
    return top[0][0], top


def zec_message(frm, to, phrase, amount_zat=None, cover=None):
    """Фраза → шифр + стего в memo → shielded-транзакция; в фоне, чтобы диалог не ждал блок."""
    key = load_key()
    memo = hide(phrase, key, cover)
    zat = amount_zat or stego.amount_for(phrase)

    def run():
        with WALLET_LOCKS[frm]:  # один кошелёк — одна сессия zingo за раз
            _send(frm, to, phrase, memo, zat)

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th


WALLET_LOCKS = {"A": threading.Lock(), "B": threading.Lock()}


def _send(frm, to, phrase, memo, zat):
    if True:
        tx = json.dumps([{"address": PEOPLE[to]["addr"], "amount": zat, "memo": memo}], ensure_ascii=False)
        out = zingo(PEOPLE[frm]["wallet"], [f"send '{tx}'", "confirm"], settle=15)
        txid = (re.findall(r"\b[0-9a-f]{64}\b", out) or [None])[-1]
        log({"from": frm, "to": to, "phrase": phrase, "zat": zat, "visible_memo": visible(memo), "txid": txid})
        print(f"  ⛓  {frm}→{to} «{visible(memo)}» {zat} zat TXID {txid}", flush=True)


def usd_to_zat(usd):
    out = zingo(PEOPLE["A"]["wallet"], ["current_price"], settle=3)
    m = re.search(r"(\d+(?:\.\d+)?)", out.split("current_price")[-1]) if "current_price" in out else None
    try:
        price = float(m.group(1)) if m else 0
    except ValueError:
        price = 0
    if price > 1:
        return int(usd / price * 1e8), price
    return USD_FALLBACK_ZAT, None


BEEP = None


def main():
    global BEEP
    ap = argparse.ArgumentParser()
    ap.add_argument("--capa-a")
    ap.add_argument("--capa-b")
    ap.add_argument("--templates-a", default="recordings/dataset/dialog_A")
    ap.add_argument("--templates-b", default="recordings/dataset/dialog_B")
    ap.add_argument("--script", action="store_true", help="сценарий видео: привет/привет/как дела/хорошо/отправь/да")
    a = ap.parse_args()
    from batch_take import beep_file
    BEEP = beep_file()
    PEOPLE["A"]["capa"], PEOPLE["B"]["capa"] = a.capa_a, a.capa_b
    tA = load_templates(a.templates_a)
    tB = load_templates(a.templates_b) if os.path.exists(os.path.join(a.templates_b, "manifest.csv")) else tA
    tmpl = {"A": tA, "B": tB}
    turns = [("A", "B"), ("B", "A"), ("A", "B"), ("B", "A"), ("B", "A")] if a.script else []
    threads = []
    for speaker, other in turns:
        print(f"\n🗣  говорит {PEOPLE[speaker]['name']} (капа {speaker})", flush=True)
        phrase, top = listen(speaker, tmpl[speaker])
        print(f"  распознано: «{phrase}»  ({', '.join(f'{t} {p*100:.0f}%' for t, p, _ in top)})", flush=True)
        log({"speaker": speaker, "recognized": phrase, "top": top})
        if phrase == "send five dollars":
            say(other, f"{PEOPLE[speaker]['name']} asks for five dollars. Say yes to send.")
            ans, _ = listen(other, tmpl[other])
            print(f"  ответ: «{ans}»", flush=True)
            if ans == "yes":
                zat, price = usd_to_zat(5)
                say(other, "Sending five dollars.")
                threads.append(zec_message(other, speaker, "send five dollars", amount_zat=zat,
                                           cover="Lunch money"))
                say(speaker, "Received five dollars.")
                log({"payment_usd": 5, "zat": zat, "price_usd": price, "from": other, "to": speaker})
            else:
                say(other, "Payment cancelled.")
            continue
        threads.append(zec_message(speaker, other, phrase))
        say(other, phrase)
    for th in threads:
        th.join(timeout=240)
    print("\nдиалог завершён; журнал:", LOG)


if __name__ == "__main__":
    main()
