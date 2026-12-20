import os
import sys
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from protocol import ClipAssembler, ClipHeader  # noqa: E402


def make(pcm, payload=240):
    hdr = ClipHeader(1, 16000, len(pcm) // 2, zlib.crc32(pcm), 0)
    pkts = [bytes([i & 0xFF, i >> 8]) + pcm[o:o + payload] for i, o in enumerate(range(0, len(pcm), payload))]
    return hdr, pkts


def test_header_parse():
    h = ClipHeader.parse("CLIP 3 16000 32000 0000abcd 2001234")
    assert (h.clip_id, h.rate, h.samples, h.crc32, h.dur_us) == (3, 16000, 32000, 0xABCD, 2001234)


def test_complete_out_of_order():
    pcm = bytes(range(256)) * 25
    hdr, pkts = make(pcm)
    a = ClipAssembler(hdr)
    for p in reversed(pkts):
        a.add(p)
    out, problems = a.finish(len(pkts))
    assert problems == [] and out == pcm


def test_missing_packet_rejected():
    pcm = bytes(range(256)) * 25
    hdr, pkts = make(pcm)
    a = ClipAssembler(hdr)
    for p in pkts[:3] + pkts[4:]:
        a.add(p)
    _, problems = a.finish(len(pkts))
    assert any("потеряно" in p for p in problems)


def test_corrupt_payload_rejected():
    pcm = bytes(range(256)) * 25
    hdr, pkts = make(pcm)
    pkts[2] = pkts[2][:5] + bytes([pkts[2][5] ^ 1]) + pkts[2][6:]
    a = ClipAssembler(hdr)
    for p in pkts:
        a.add(p)
    _, problems = a.finish(len(pkts))
    assert "CRC32 не совпал" in problems
