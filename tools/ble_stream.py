#!/usr/bin/env python3
"""Непрерывный поток с UmitVoice по BLE -> WAV (+ по желанию распознавание NCSpeech в реальном времени).

Пакет данных: [seq u32 LE][120 отсчётов int16 LE] (fw >= 0.3.0, команда STREAM).
Пропавшие пакеты видны по дырам в seq. В WAV для датасета дыры НЕ заполняются — их список и
доля потерь пишутся в JSON рядом; в распознавание (--asr) дыры уходят тишиной, чтобы не сбить время.

    .venv/bin/python tools/ble_stream.py --seconds 20 --gain 40 --label whisper
    .venv/bin/python tools/ble_stream.py --asr            # до Ctrl-C, текст в консоль и в JSON
Ключ NCSpeech: переменная NCSPEECH_API_KEY или строка в .env в корне репозитория (в git не попадает).
"""
import argparse
import array
import asyncio
import json
import os
import struct
import sys
import time
from datetime import datetime, timezone

from bleak import BleakClient, BleakScanner

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wavio import pcm16_stats, write_wav  # noqa: E402

CTRL = "4f6d6974-0002-4a2b-9c2e-0a1b2c3d4e5f"
STAT = "4f6d6974-0003-4a2b-9c2e-0a1b2c3d4e5f"
DATA = "4f6d6974-0004-4a2b-9c2e-0a1b2c3d4e5f"
FWREV = "00002a26-0000-1000-8000-00805f9b34fb"
CHUNK = 120
RATE = 16000
ASR_URL = "wss://api-studio.ncspeech.ai/v1/audio/transcriptions/stream"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def api_key():
    key = os.environ.get("NCSPEECH_API_KEY")
    if key:
        return key.strip()
    env = os.path.join(ROOT, ".env")
    if os.path.exists(env):
        for line in open(env):
            if line.strip().startswith("NCSPEECH_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


class Stream:
    """Сборка потока по seq: целые пакеты, дыры, дубликаты."""

    def __init__(self):
        self.packets = {}
        self.max_seq = -1
        self.dups = 0
        self.live = asyncio.Queue()  # (seq, pcm) в порядке прихода — для ASR

    def add(self, data: bytes):
        if len(data) != 4 + CHUNK * 2:
            return
        seq = struct.unpack_from("<I", data)[0]
        pcm = bytes(data[4:])
        if seq in self.packets:
            self.dups += 1
            return
        self.packets[seq] = pcm
        self.max_seq = max(self.max_seq, seq)
        self.live.put_nowait((seq, pcm))

    def gaps(self):
        missing, runs, start = 0, [], None
        for s in range(self.max_seq + 1):
            if s not in self.packets:
                missing += 1
                start = s if start is None else start
            elif start is not None:
                runs.append((start, s - start))
                start = None
        return missing, runs


async def asr_task(stream: Stream, key: str, transcript: list, stop: asyncio.Event):
    import websockets

    url = f"{ASR_URL}?sample_rate={RATE}&channels=1&name=umit-voice"
    hdr = {"Authorization": f"Bearer {key}"}
    try:
        ws = await websockets.connect(url, additional_headers=hdr, max_size=None)
    except TypeError:  # старые версии websockets
        ws = await websockets.connect(url, extra_headers=hdr, max_size=None)

    async def sender():
        expected = 0
        while not stop.is_set():
            try:
                seq, pcm = await asyncio.wait_for(stream.live.get(), 0.5)
            except asyncio.TimeoutError:
                continue
            if seq < expected:
                continue  # опоздавший пакет: время уже ушло тишиной
            if seq > expected:  # дыра -> тишина той же длины
                await ws.send(b"\x00" * (CHUNK * 2) * (seq - expected))
            await ws.send(pcm)
            expected = seq + 1
        await ws.send(json.dumps({"type": "input_audio_buffer.end"}))

    async def receiver():
        async for msg in ws:
            ev = json.loads(msg)
            t = ev.get("type")
            if t == "transcription.final":
                langs = sorted({w.get("language") for w in ev.get("words", []) if w.get("language")})
                print(f"\n🗣  [{ev.get('start', 0):6.1f}–{ev.get('end', 0):6.1f} с] ({'/'.join(langs) or ev.get('language')})"
                      f"  {ev.get('text', '')}\n", flush=True)
                transcript.append(ev)
            elif t == "error":
                print("NCSpeech ошибка:", ev, file=sys.stderr)
            elif t == "session.closed":
                transcript.append(ev)
                break

    await asyncio.gather(sender(), receiver())
    await ws.close()


async def run(a):
    print("ищу UmitVoice по Bluetooth…")
    dev = await BleakScanner.find_device_by_name(a.name, timeout=20)
    if not dev:
        print(f"устройство {a.name} не найдено", file=sys.stderr)
        return 1
    key = api_key() if a.asr else None
    if a.asr and not key:
        print("нет ключа NCSPEECH_API_KEY (переменная или .env)", file=sys.stderr)
        return 1
    async with BleakClient(dev) as c:
        backend = getattr(c, "_backend", None)
        if hasattr(backend, "_acquire_mtu"):
            try:
                await backend._acquire_mtu()
            except Exception:
                pass
        fw = (await c.read_gatt_char(FWREV)).decode()
        print(f"подключено {dev.address}, fw {fw}, MTU {c.mtu_size}")
        st = Stream()
        status = []
        await c.start_notify(DATA, lambda _h, b: st.add(bytes(b)))
        await c.start_notify(STAT, lambda _h, b: status.append((time.monotonic(), bytes(b).decode(errors="replace"))))
        if a.gain is not None:
            await c.write_gatt_char(CTRL, f"GAIN {a.gain}".encode(), response=True)
        await c.write_gatt_char(CTRL, b"STREAM", response=True)
        await asyncio.sleep(0.5)
        if any(s.startswith("ERR") for _, s in status):
            print("плата:", [s for _, s in status])
            return 2
        stop = asyncio.Event()
        transcript = []
        asr = asyncio.create_task(asr_task(st, key, transcript, stop)) if a.asr else None
        t0 = time.monotonic()
        print("🎙  поток идёт" + (f" {a.seconds} с" if a.seconds else " (Ctrl-C — стоп)"))
        try:
            last = 0
            while not a.seconds or time.monotonic() - t0 < a.seconds:
                await asyncio.sleep(1)
                n = len(st.packets)
                missing, _ = st.gaps()
                rate = (n - last) * CHUNK
                last = n
                if not a.asr:
                    print(f"  {time.monotonic() - t0:5.1f} с  принято {n} пакетов, {rate} отсч/с, потеряно {missing}",
                          flush=True)
                if not c.is_connected:
                    print("СВЯЗЬ ПОТЕРЯНА")
                    break
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        if c.is_connected:
            await c.write_gatt_char(CTRL, b"STOP", response=True)
            await asyncio.sleep(0.5)
        stop.set()
        if asr:
            try:
                await asyncio.wait_for(asr, 15)
            except asyncio.TimeoutError:
                print("NCSpeech не закрыл сессию за 15 с", file=sys.stderr)
    dur = time.monotonic() - t0
    missing, runs = st.gaps()
    total = st.max_seq + 1
    pcm = b"".join(st.packets[s] for s in sorted(st.packets))
    samples = array.array("h")
    samples.frombytes(pcm)
    os.makedirs(a.out, exist_ok=True)
    stem = os.path.join(a.out, f"{a.label}_{datetime.now():%Y%m%d_%H%M%S}")
    loss = missing / total if total else 1.0
    meta = {
        "label": a.label, "fw": fw, "transport": "ble-stream", "codec": "pcm_s16le", "rate": RATE,
        "packets_expected": total, "packets_received": len(st.packets), "packets_missing": missing,
        "loss": round(loss, 4), "gap_runs_seq_len": runs[:200], "duplicates": st.dups,
        "note": "дыры в WAV не заполнены: отсчёты склеены подряд; см. gap_runs",
        "integrity": "ok" if missing == 0 else "gaps",
        "wall_s": round(dur, 2), "device_status": [s for _, s in status][-5:],
        "utc": datetime.now(timezone.utc).isoformat(),
    }
    if samples:
        write_wav(stem + ".wav", samples, RATE)
        meta["stats"] = pcm16_stats(samples)
    if transcript:
        meta["transcript"] = [e for e in transcript if e.get("type") == "transcription.final"]
        meta["text"] = " ".join(e.get("text", "") for e in meta["transcript"])
        closed = [e for e in transcript if e.get("type") == "session.closed"]
        if closed:
            meta["asr_session"] = closed[-1]
    with open(stem + ".json", "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print(f"\nитог: {len(st.packets)}/{total} пакетов ({total * CHUNK / RATE:.1f} с звука за {dur:.1f} с), "
          f"потеряно {missing} ({100 * loss:.2f} %), дубликатов {st.dups}")
    if meta.get("text"):
        print("текст:", meta["text"])
    print("файлы:", stem + ".wav", stem + ".json")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="UmitVoice")
    ap.add_argument("--seconds", type=float, default=0, help="0 = до Ctrl-C")
    ap.add_argument("--gain", help="0..80 (0x28 = 0 дБ, 0x3c = +10 дБ)")
    ap.add_argument("--asr", action="store_true", help="распознавание NCSpeech в реальном времени")
    ap.add_argument("--label", default="stream")
    ap.add_argument("--out", default="recordings/stream")
    try:
        return asyncio.run(run(ap.parse_args()))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
