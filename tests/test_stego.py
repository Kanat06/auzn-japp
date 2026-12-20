import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from stego import (PHRASES, amount_for, hide, new_key, phrase_from_amount, reveal,  # noqa: E402
                   visible)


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
