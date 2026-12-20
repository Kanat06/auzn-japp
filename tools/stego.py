"""Шёпот → скрытое зашифрованное сообщение: шифрование + стеганография для Zcash memo и Bitchat.

Схема (у пары собеседников общий 32-байтный ключ, обмен — заранее, офлайн, QR/NFC):
  1. фраза из словаря капы → id (1 байт) + флаги (1 байт: SOS и т.п.) + метка времени (4 байта)
  2. шифрование ChaCha20-Poly1305 (12 байт nonce + 6 байт данных + 16 байт тег = 34 байта),
     связанные данные (AAD) = "umit1" — контейнер нельзя подменить незаметно
  3. 34 байта → невидимые символы нулевой ширины (2 бита на символ, 136 символов)
  4. невидимые символы вклеиваются в обычный «текст-прикрытие» («Спасибо за кофе ☕»)
  5. дополнительно id фразы прячется в «копейках» суммы Zcash: zatoshi = база + id (вторая независимая метка)
Посторонний видит обычный текст/перевод; прочитать фразу может только владелец ключа.
Zcash memo ≤ 512 байт: прикрытие (~40 байт) + 136 × 3 байта UTF-8 = ~450 байт — помещается.
"""
import os
import random
import struct
import time

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

PHRASES = [
    "привет как дела", "да", "нет", "помогите", "проблема", "один два три",
    "меня зовут канат", "как меня слышно", "включи свет", "позвони маме",
    # словарь диалога Silent Pay (добавлен в конец: id прежних фраз не меняются)
    "привет", "как дела", "хорошо", "отправь пять долларов",
    "hello", "how are you", "good", "send five dollars", "yes",
]
FLAG_SOS = 0x01
SOS_PHRASES = {"помогите", "проблема"}
AAD = b"umit1"
ZW = ["​", "‌", "‍", "⁠"]  # 4 невидимых символа = 2 бита
ZW_SET = set(ZW)
COVERS = ["Спасибо за кофе ☕", "Хорошего дня!", "Как погода у вас?", "Увидимся вечером",
          "Отличная встреча 👍", "Скинул за обед", "С наступающим!", "Ок, договорились"]
ZAT_BASE = 10_000  # 0.0001 ZEC; итоговая сумма = база + id фразы (+100 при SOS)


def new_key() -> bytes:
    return ChaCha20Poly1305.generate_key()


def seal(phrase: str, key: bytes, ts: int | None = None) -> bytes:
    pid = PHRASES.index(phrase)
    flags = FLAG_SOS if phrase in SOS_PHRASES else 0
    plain = struct.pack("<BBI", pid, flags, int(ts if ts is not None else time.time()) & 0xFFFFFFFF)
    nonce = os.urandom(12)
    return nonce + ChaCha20Poly1305(key).encrypt(nonce, plain, AAD)


def open_sealed(blob: bytes, key: bytes) -> dict:
    plain = ChaCha20Poly1305(key).decrypt(blob[:12], blob[12:], AAD)  # бросит InvalidTag при подмене/чужом ключе
    pid, flags, ts = struct.unpack("<BBI", plain)
    return {"phrase": PHRASES[pid], "id": pid, "sos": bool(flags & FLAG_SOS), "ts": ts}


def to_zw(data: bytes) -> str:
    return "".join(ZW[(b >> s) & 3] for b in data for s in (6, 4, 2, 0))


def from_zw(text: str) -> bytes:
    sym = [ZW.index(c) for c in text if c in ZW_SET]
    if len(sym) % 4:
        raise ValueError("повреждённый скрытый блок")
    return bytes((sym[i] << 6) | (sym[i + 1] << 4) | (sym[i + 2] << 2) | sym[i + 3] for i in range(0, len(sym), 4))


def hide(phrase: str, key: bytes, cover: str | None = None) -> str:
    """Текст-прикрытие со спрятанным зашифрованным сообщением (невидимые символы после 1-го слова)."""
    cover = cover or random.choice(COVERS)
    hidden = to_zw(seal(phrase, key))
    sp = cover.find(" ")
    return cover + hidden if sp < 0 else cover[:sp] + hidden + cover[sp:]


def reveal(text: str, key: bytes) -> dict | None:
    if not any(c in ZW_SET for c in text):
        return None
    return open_sealed(from_zw(text), key)


def visible(text: str) -> str:
    return "".join(c for c in text if c not in ZW_SET)


def amount_for(phrase: str) -> int:
    return ZAT_BASE + PHRASES.index(phrase) + (100 if phrase in SOS_PHRASES else 0)


def phrase_from_amount(zat: int) -> str | None:
    """Обратно к amount_for: принимает только суммы, которые кодер реально выдаёт."""
    return next((p for p in PHRASES if amount_for(p) == zat), None)
