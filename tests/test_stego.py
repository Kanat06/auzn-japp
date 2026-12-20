import os
import sys

import pytest
from cryptography.exceptions import InvalidTag

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from stego import (COVERS, PHRASES, ZW, amount_for, hide, new_key, phrase_from_amount,  # noqa: E402
                   reveal, visible)


def test_roundtrip_all_phrases_and_memo_limit():
    key = new_key()
    for p in PHRASES:
        t = hide(p, key)
        assert reveal(t, key)["phrase"] == p
        assert len(t.encode()) <= 512  # Zcash memo


def test_cover_looks_normal():
    t = hide("помогите", new_key(), cover="Спасибо за кофе ☕")
    assert visible(t) == "Спасибо за кофе ☕"
    assert len(t) > len(visible(t))


def test_sos_flag():
    key = new_key()
    assert reveal(hide("помогите", key), key)["sos"] is True
    assert reveal(hide("да", key), key)["sos"] is False


def test_wrong_key_and_tamper_rejected():
    t = hide("да", new_key())
    with pytest.raises(Exception):
        reveal(t, new_key())
    key = new_key()
    t = hide("нет", key)
    i = next(i for i, c in enumerate(t) if c in "​‌‍⁠")
    swap = "‌" if t[i] != "‌" else "‍"
    with pytest.raises(Exception):
        reveal(t[:i] + swap + t[i + 1:], key)


def test_plain_text_has_nothing():
    assert reveal("просто текст", new_key()) is None


def test_amount_channel():
    for p in PHRASES:
        assert phrase_from_amount(amount_for(p)) == p


def test_amount_channel_accepts_only_emitted_values():
    emitted = {amount_for(p) for p in PHRASES}
    assert len(emitted) == len(PHRASES)  # у каждой фразы своя сумма
    for zat in range(9_990, 10_130):
        same_phrase = phrase_from_amount(zat) is not None
        assert same_phrase == (zat in emitted), zat


def test_amount_channel_layout():
    assert amount_for(PHRASES[0]) == 10_000  # база
    assert amount_for("hello") == 10_014  # база + id фразы (id 14)
    assert amount_for("помогите") == 10_103  # база + id фразы + 100 за SOS


def test_every_flipped_zero_width_char_rejected():
    key = new_key()
    t = hide("нет", key)
    spots = [i for i, c in enumerate(t) if c in ZW]
    assert len(spots) == 136  # 34 байта × 4 символа по 2 бита
    for i in spots:
        for swap in ZW:
            if swap != t[i]:
                with pytest.raises(InvalidTag):
                    reveal(t[:i] + swap + t[i + 1:], key)


def test_partially_stripped_hidden_block_rejected():
    key = new_key()
    t = hide("да", key)
    i0 = next(i for i, c in enumerate(t) if c in ZW)
    block = t[i0:i0 + 136]
    with pytest.raises(ValueError):
        reveal(t[:i0] + block[:-1] + t[i0 + 136:], key)  # срезан 1 символ: не кратно 4
    with pytest.raises(InvalidTag):
        reveal(t[:i0] + block[:-4] + t[i0 + 136:], key)  # срезан 1 байт
    assert reveal(t[:i0] + t[i0 + 136:], key) is None  # срезано всё: обычный текст


def test_memo_limit_holds_for_every_cover():
    key = new_key()
    sizes = [len(hide(p, key, cover=c).encode()) for p in PHRASES for c in COVERS]
    assert 512 >= max(sizes) > 408  # 408 = 136 символов × 3 байта UTF-8
