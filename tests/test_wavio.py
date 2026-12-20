import array
import os
import sys
import wave

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from wavio import pcm16_stats, unsigned16_to_signed, write_wav  # noqa: E402


def test_unsigned_offset_conversion():
    raw = array.array("H", [0, 32768, 65535]).tobytes()
    assert list(unsigned16_to_signed(raw)) == [-32768, 0, 32767]


def test_wav_header_rate_and_length(tmp_path):
    s = array.array("h", [0, 1000, -1000] * 5333)
    p = tmp_path / "x.wav"
    write_wav(str(p), s, 16000)
    with wave.open(str(p)) as w:
        assert w.getframerate() == 16000
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getnframes() == len(s)
        assert array.array("h", w.readframes(len(s))) == s


def test_stats_detect_constant_and_clip():
    assert pcm16_stats(array.array("h", [5] * 100))["constant"]
    st = pcm16_stats(array.array("h", [32767, -32768, 0, 0]))
    assert st["clipped"] == 2
