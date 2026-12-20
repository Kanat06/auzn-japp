#!/usr/bin/env python3
"""Úmit × Zcash: фраза с капы → скрытое зашифрованное сообщение в shielded memo (ZIP 302) тестнета.

  key   — создать общий ключ пары (32 байта), показать его hex: передаётся собеседнику заранее, офлайн
  send  — фраза (или --from-capa: распознать фразу изо рта) → memo = текст-прикрытие + шифротекст невидимыми
          символами (tools/stego.py), сумма = база + id фразы → shielded-перевод через zingolib-cli
  read  — прочитать memo кошелька (ключом просмотра хватило бы — тратить не нужно), найти скрытые сообщения,
          расшифровать общим ключом пары

Кошелёк: zingolib-cli (zingolabs/zingolib, сборка из исходников), индексатор testnet.zec.rocks (NU8, 42e13092).
    .venv/bin/python tools/zec_whisper.py send --to utest1... --phrase "помогите"
    .venv/bin/python tools/zec_whisper.py read --wallet ~/zec/receiver
"""
import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from stego import PHRASES, amount_for, hide, new_key, phrase_from_amount, reveal, visible  # noqa: E402

ZINGO = os.path.expanduser(os.environ.get("ZINGO_CLI", "~/ext/zingolib/target/release/zingolib-cli"))
SERVER = os.environ.get("ZEC_SERVER", "https://testnet.zec.rocks:443")
KEY_FILE = os.path.expanduser(os.environ.get("UMIT_PAIR_KEY", "~/zec/pair.key"))


def load_key():
    if not os.path.exists(KEY_FILE):
        sys.exit(f"нет ключа пары {KEY_FILE}: сначала `key --new` (или `key --set <hex>` у собеседника)")
    return bytes.fromhex(open(KEY_FILE).read().strip())


def zingo(wallet, commands, timeout=600, settle=25):
    """Интерактивная сессия zingolib-cli: send+confirm должны идти в одной сессии.
    --waitsync на этой сборке подвисает, поэтому даём фоновой синхронизации `settle` секунд, затем команды."""
    import time
    p = subprocess.Popen([ZINGO, "--chain", "testnet", "--data-dir", os.path.expanduser(wallet), "--server", SERVER],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(settle)
    try:
        out, _ = p.communicate("\n".join(commands + ["quit"]) + "\n", timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, _ = p.communicate()
    return out


def cmd_key(a):
    os.makedirs(os.path.dirname(KEY_FILE), exist_ok=True)
    if a.set:
        k = bytes.fromhex(a.set)
        assert len(k) == 32
    elif a.new or not os.path.exists(KEY_FILE):
        k = new_key()
    else:
        k = load_key()
    with open(os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(k.hex())
    print(f"ключ пары в {KEY_FILE} (права 600). Передайте собеседнику офлайн: {k.hex()}")


def capa_phrase():
    """Одна фраза изо рта: живое распознавание капы (tools/live_recognize.py) с одним бипом."""
    from live_recognize import load_templates, classify  # noqa: F401
    out = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "live_recognize.py"), "--n", "1"],
                         capture_output=True, text=True, timeout=200).stdout
    m = re.search(r"1: «(.+?)» \((\d+)%\)", out)
    if not m:
        sys.exit("капа не распознала фразу:\n" + out[-500:])
    print(f"капа распознала: «{m.group(1)}» (уверенность {m.group(2)}%)")
    return m.group(1)


def cmd_send(a):
    key = load_key()
    phrase = capa_phrase() if a.from_capa else a.phrase
    if phrase not in PHRASES:
        sys.exit(f"фраза вне словаря: {phrase!r}; словарь: {PHRASES}")
    memo = hide(phrase, key, a.cover)
    assert len(memo.encode()) <= 512, "memo > 512 байт (ZIP 302) — не обрезаем молча"
    zat = amount_for(phrase)
    print(f"фраза: «{phrase}» → memo видно как «{visible(memo)}» ({len(memo.encode())} байт), сумма {zat} zatoshi")
    tx = json.dumps([{"address": a.to, "amount": zat, "memo": memo}], ensure_ascii=False)
    out = zingo(a.wallet, [f"send '{tx}'", "confirm"])
    txids = re.findall(r"\b[0-9a-f]{64}\b", out)
    if not txids:
        print(out[-2500:])
        sys.exit("транзакция не отправлена (см. вывод кошелька выше)")
    print(f"✅ отправлено. TXID: {txids[-1]}")
    log = os.path.expanduser("~/zec/sent.jsonl")
    with open(log, "a") as f:
        f.write(json.dumps({"txid": txids[-1], "to": a.to, "zat": zat, "phrase_id": PHRASES.index(phrase)}) + "\n")


def cmd_read(a):
    key = load_key()
    out = zingo(a.wallet, ["messages"])
    m = re.search(r"(\[.*\]|\{.*\})", out, re.S)
    try:
        data = json.loads(m.group(1)) if m else []
    except json.JSONDecodeError:
        data = []
    items = data if isinstance(data, list) else data.get("value_transfers", data.get("messages", []))
    found = 0
    for it in items if isinstance(items, list) else []:
        memos = it.get("memos") or ([it["memo"]] if it.get("memo") else [])
        for memo in memos:
            try:
                r = reveal(memo, key)
            except Exception as e:  # чужой ключ / подмена — отклоняем, не «угадываем»
                r = {"error": f"не расшифровано: {type(e).__name__}"}
            if r is None:
                continue
            found += 1
            zat = it.get("value") or it.get("amount")
            print(f"txid {it.get('txid', '?')[:16]}… | видно: «{visible(memo)}» | скрыто: {r}"
                  + (f" | по сумме: «{phrase_from_amount(int(zat))}»" if zat else ""))
    if not found:
        print("скрытых сообщений не найдено. Сырой вывод кошелька:\n" + out[-1500:])


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("key"); k.add_argument("--new", action="store_true"); k.add_argument("--set")
    s = sub.add_parser("send")
    s.add_argument("--to", required=True); s.add_argument("--phrase"); s.add_argument("--from-capa", action="store_true")
    s.add_argument("--cover"); s.add_argument("--wallet", default="~/zec/sender")
    r = sub.add_parser("read"); r.add_argument("--wallet", default="~/zec/receiver")
    a = ap.parse_args()
    {"key": cmd_key, "send": cmd_send, "read": cmd_read}[a.cmd](a)


if __name__ == "__main__":
    main()
