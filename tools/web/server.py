#!/usr/bin/env python3
"""Úmit Voice — локальный веб-интерфейс: капа по BLE -> запись -> NCSpeech -> текст.

    .venv/bin/python tools/web/server.py        # затем открыть http://127.0.0.1:8765

Сервер сам держит BLE-подключение (bleak), пишет WAV + JSON в recordings/sessions/<дата>/,
после «Стоп» отправляет WAV в NCSpeech (файловый режим, verbose_json) и показывает текст.
Ключ: NCSPEECH_API_KEY или .env в корне репозитория. Слушает только 127.0.0.1.
"""
import array
import asyncio
import json
import math
import os
import struct
import sys
import time
from datetime import datetime, timezone

import re
import subprocess
import zlib

import aiohttp
import numpy as np
from aiohttp import web
from bleak import BleakClient, BleakScanner

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.dirname(HERE))
from ble_stream import CHUNK, CTRL, DATA, FWREV, RATE, STAT, Stream, api_key  # noqa: E402
from wavio import pcm16_stats, write_wav  # noqa: E402
from analysis import features  # noqa: E402
import asr as asrlib  # noqa: E402
from clean import DEFAULTS as CLEAN_DEFAULTS, PRESETS as CLEAN_PRESETS, process as clean_process, to_int16  # noqa: E402

PHRASES = [
    "привет как дела",
    "один два три четыре пять",
    "да", "нет", "помогите", "проблема",
    "меня зовут канат",
    "как меня слышно",
    "включи свет",
    "позвони маме",
    "сегодня хорошая погода",
    "у нас проблема с распознаванием",
    "барабан шепот проблема",
    "сәлем қалайсың",
    "рахмет",
]

ASR_FILE_URL = "https://api-studio.ncspeech.ai/v1/audio/transcriptions"
OUT_ROOT = os.path.join(ROOT, "recordings", "sessions")

TESTS = {
    "t1_hand_voice": "Тест 1 — голос, капа в руке",
    "t2_mouth_voice": "Тест 2 — голос, капа во рту",
    "t3_mouth_whisper": "Тест 3 — шёпот, капа во рту",
    "free": "Свободная запись",
}


class App:
    def __init__(self):
        self.client = None
        self.fw = None
        self.address = None
        self.status_lines = []
        self.stream = None
        self.rec = None  # {test, gain, note, t0}
        self.sockets = set()
        self.busy = False
        self.level_db = None
        self.pending = []  # сырые BLE-пакеты для браузеров (живые графики)
        self.seq_offset = 0  # сдвиг seq для прошивок, начинающих поток заново после обрыва
        self.flash_job = None
        self.lost_at = None
        self.rate_hist = []  # (время, число пакетов) для пакетов/с

    # ---------- рассылка состояния в браузеры ----------
    def state(self):
        s = {"type": "state", "connected": bool(self.client and self.client.is_connected),
             "fw": self.fw, "address": self.address, "busy": self.busy,
             "recording": self.rec is not None, "level_db": self.level_db,
             "has_key": bool(api_key())}
        if self.flash_job:
            j = self.flash_job
            now = time.monotonic()
            s.update(flash_phase=j["phase"], flash_in=round(j["t_rec"] - now, 1) if j["phase"] == "delay" else None,
                     flash_left=round(j["t_end"] - now, 1) if j["phase"] == "recording" else None)
        if self.rec and self.stream:
            missing, _ = self.stream.gaps()
            now = time.monotonic()
            self.rate_hist = [(t, n) for t, n in self.rate_hist if now - t < 2] + [(now, len(self.stream.packets))]
            pps = (self.rate_hist[-1][1] - self.rate_hist[0][1]) / max(1e-3, self.rate_hist[-1][0] - self.rate_hist[0][0])
            s.update(seconds=round(now - self.rec["t0"], 1), packets=len(self.stream.packets),
                     missing=missing, test=self.rec["test"], save=self.rec["save"],
                     pps=round(pps, 1), dups=self.stream.dups,
                     mtu=self.client.mtu_size if self.client else None,
                     device=self.status_lines[-1] if self.status_lines else None)
        return s

    async def push(self, msg):
        dead = []
        for ws in self.sockets:
            try:
                await ws.send_json(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.sockets.discard(ws)

    async def audio_ticker(self):
        """Каждые 40 мс — пачка сырых пакетов [seq u32][240 Б] в браузеры (бинарно)."""
        while True:
            await asyncio.sleep(0.04)
            if not self.pending:
                continue
            blob, self.pending = b"".join(self.pending), []
            dead = []
            for ws in self.sockets:
                try:
                    await ws.send_bytes(blob)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self.sockets.discard(ws)

    def on_data(self, b):
        if self.seq_offset and len(b) == 4 + CHUNK * 2:  # fw 0.3.0: после переподключения seq снова с 0
            b = struct.pack("<I", struct.unpack_from("<I", b)[0] + self.seq_offset) + b[4:]
        if self.stream is not None and len(b) == 4 + CHUNK * 2:
            self.stream.add(b)
            self.pending.append(b)

    async def ticker(self):
        while True:
            await asyncio.sleep(0.25)
            if self.rec and self.stream and self.stream.packets:
                last = [self.stream.packets[s] for s in sorted(self.stream.packets)[-8:]]
                a = array.array("h")
                a.frombytes(b"".join(last))
                m = sum(a) / len(a)
                rms = math.sqrt(sum((x - m) ** 2 for x in a) / len(a))
                self.level_db = round(20 * math.log10(rms / 32768), 1) if rms > 0 else -120
            await self.push(self.state())

    # ---------- BLE ----------
    def on_disconnect(self, _client):
        self.fw = None
        loop = asyncio.get_event_loop()
        loop.create_task(self.push({"type": "log", "text": "Bluetooth: связь потеряна"}))
        if self.rec and not self.rec.get("stopping") and not self.flash_job:
            self.rec["disconnects"] = self.rec.get("disconnects", 0) + 1
            self.lost_at = time.monotonic()
            loop.create_task(self.reconnect())

    async def _link(self, dev):
        self.client = BleakClient(dev, disconnected_callback=self.on_disconnect)
        await self.client.connect()
        backend = getattr(self.client, "_backend", None)
        if hasattr(backend, "_acquire_mtu"):
            try:
                await backend._acquire_mtu()
            except Exception:
                pass
        self.fw = (await self.client.read_gatt_char(FWREV)).decode()
        await self.client.start_notify(DATA, lambda _h, b: self.on_data(bytes(b)))
        await self.client.start_notify(STAT, lambda _h, b: self.status_lines.append(bytes(b).decode(errors="replace")))

    async def reconnect(self):
        """Обрыв во время записи: капа продолжает писать в своё кольцо (~3 с) — переподключаемся и шлём STREAM."""
        t0 = time.monotonic()
        while self.rec and not self.rec.get("stopping") and time.monotonic() - t0 < 25:
            try:
                await self.push({"type": "log", "text": "Переподключаюсь к капе…"})
                dev = await BleakScanner.find_device_by_address(self.address, timeout=5) if self.address else None
                if dev:
                    await self._link(dev)
                    if self.fw and self.fw < "0.3.1" and self.stream is not None:
                        # старая прошивка начнёт seq с 0: ставим новый поток после дыры длиной во время обрыва
                        gap = int((time.monotonic() - (self.lost_at or time.monotonic())) * RATE / CHUNK)
                        self.seq_offset = self.stream.max_seq + 1 + gap
                    await self.client.write_gatt_char(CTRL, b"STREAM", response=True)
                    await self.push({"type": "log", "text": f"Связь восстановлена за {time.monotonic() - t0:.1f} с, запись продолжается"})
                    return
            except Exception as e:
                await self.push({"type": "log", "text": f"Переподключение не удалось: {e}"})
            await asyncio.sleep(0.5)
        if self.rec:
            await self.push({"type": "log", "text": "Капа не вернулась за 25 с — останавливаю запись"})
            await self.stop()

    async def connect(self, address=None):
        if self.client and self.client.is_connected and (not address or (self.address or "").upper() == address.upper()):
            return {"ok": True}
        if self.client and self.client.is_connected:  # переключение на другую капу
            try:
                await self.client.disconnect()
            except Exception:
                pass
        self.busy = True
        try:
            await self.push({"type": "log", "text": "Ищу капу UmitVoice…"})
            dev = (await BleakScanner.find_device_by_address(address, timeout=15) if address
                   else await BleakScanner.find_device_by_name("UmitVoice", timeout=15))
            if not dev:
                return {"ok": False, "error": "Капа не найдена. Включена ли она? Рядом ли?"}
            self.address = dev.address
            await self._link(dev)
            await self.push({"type": "log", "text": f"Подключено: {dev.address}, прошивка {self.fw}, MTU {self.client.mtu_size}"})
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": f"Ошибка подключения: {e}"}
        finally:
            self.busy = False

    # ---------- запись в память капы (во рту связь рвётся — капа пишет сама, отдаёт потом) ----------
    def say(self, text):
        try:
            subprocess.Popen(["espeak-ng", "-v", "ru", "-s", "140", text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

    async def wait_status(self, prefix, timeout):
        t0 = time.monotonic()
        seen = len(self.status_lines)
        while time.monotonic() - t0 < timeout:
            for line in self.status_lines[seen:]:
                if line.startswith(prefix) or line.startswith("ERR"):
                    return line
            seen = len(self.status_lines)
            await asyncio.sleep(0.05)
        return None

    async def flash_start(self, test, gain, note, ms, delay_ms, quiet=False):
        if not (self.client and self.client.is_connected):
            return {"ok": False, "error": "Сначала подключите капу"}
        if self.rec or self.flash_job:
            return {"ok": False, "error": "Уже идёт запись"}
        if not self.fw or self.fw < "0.4.0":
            return {"ok": False, "error": f"Нужна прошивка ≥ 0.4.0 (сейчас {self.fw})"}
        self.status_lines.clear()
        await self.client.write_gatt_char(CTRL, f"GAIN {int(gain)}".encode(), response=True)
        await self.client.write_gatt_char(CTRL, f"FREC {int(ms)} {int(delay_ms)}".encode(), response=True)
        line = await self.wait_status("FARM", 15)
        if not line or line.startswith("ERR"):
            return {"ok": False, "error": f"Капа не начала запись: {line}"}
        t_rec = time.monotonic() + delay_ms / 1000
        self.flash_job = {"test": test, "gain": int(gain), "note": note, "ms": int(ms), "t_rec": t_rec,
                          "t_end": t_rec + ms / 1000, "utc": datetime.now(timezone.utc).isoformat(), "phase": "delay",
                          "quiet": bool(quiet)}
        asyncio.get_event_loop().create_task(self.flash_flow())
        return {"ok": True}

    async def flash_flow(self):
        job = self.flash_job
        try:
            # голосовой отсчёт так, чтобы «говорите» закончилось к началу записи на капе
            lead = job["t_rec"] - time.monotonic()
            if lead > 3.2:
                await asyncio.sleep(lead - 3.2)
            if not job.get("quiet"):
                self.say("Три. Два. Один. Говорите.")
            else:
                self.say("Начинаем. Повторяйте после сигнала.")
            await asyncio.sleep(max(0, job["t_rec"] - time.monotonic()))
            job["phase"] = "recording"
            await asyncio.sleep(max(0, job["t_end"] - time.monotonic()))
            self.say("Стоп.")
            job["phase"] = "fetch"
            await self.push({"type": "log", "text": "Запись в капе закончена — забираю (если капа во рту, выньте её)"})
            await asyncio.sleep(1.0)
            info = await self.flash_info_retry(60)
            if not info:
                raise RuntimeError("капа не ответила за 60 с — запись осталась в её памяти (FINFO/FGET позже)")
            await self.flash_fetch_and_save(job, info)
        except Exception as e:
            await self.push({"type": "log", "text": f"Запись в капу: {e}"})
        finally:
            self.flash_job = None

    async def flash_info_retry(self, timeout):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if not (self.client and self.client.is_connected):
                try:
                    dev = await BleakScanner.find_device_by_address(self.address, timeout=5) if self.address else None
                    if dev:
                        await self._link(dev)
                        await self.push({"type": "log", "text": "Связь с капой восстановлена"})
                except Exception:
                    pass
                continue
            try:
                self.status_lines.clear()
                await self.client.write_gatt_char(CTRL, b"FINFO", response=True)
                line = await self.wait_status("FINFO", 3)
                if line and line.startswith("FINFO id="):
                    return dict(kv.split("=") for kv in line.split()[1:])
            except Exception:
                pass
            await asyncio.sleep(0.5)
        return None

    async def flash_fetch_and_save(self, job, info):
        total = int(info["packets"])
        samples_n = int(info["samples"])
        self.stream = Stream()
        for attempt in range(6):
            missing = [s for s in range(total) if s not in self.stream.packets]
            if not missing:
                break
            # непрерывные диапазоны пропусков
            ranges, a = [], missing[0]
            for prev, cur in zip(missing, missing[1:] + [None]):
                if cur != prev + 1:
                    ranges.append((a, prev - a + 1))
                    a = cur
            await self.push({"type": "log", "text": f"Выгрузка из капы: попытка {attempt + 1}, не хватает {len(missing)} из {total} пакетов"})
            for st, cnt in ranges[:20]:
                if not (self.client and self.client.is_connected):
                    if not await self.flash_info_retry(30):
                        break
                self.status_lines.clear()
                await self.client.write_gatt_char(CTRL, f"FGET {st} {cnt}".encode(), response=True)
                await self.wait_status("FEND", 10 + cnt * 0.02)
            await asyncio.sleep(0.3)
        pcm = b"".join(self.stream.packets.get(s, b"\x00" * CHUNK * 2) for s in range(total))[: samples_n * 2]
        missing = [s for s in range(total) if s not in self.stream.packets]
        crc_ok = zlib.crc32(pcm) == int(info["crc"], 16)
        self.stream = None
        samples = array.array("h")
        samples.frombytes(pcm)
        day = datetime.now().strftime("%Y-%m-%d")
        os.makedirs(os.path.join(OUT_ROOT, day), exist_ok=True)
        name = f"{job['test']}_{datetime.now():%H%M%S}"
        stem = os.path.join(OUT_ROOT, day, name)
        meta = {
            "test": job["test"], "test_title": TESTS.get(job["test"], job["test"]), "note": job["note"],
            "fw": self.fw, "transport": "flash-then-ble", "codec": "pcm_s16le", "rate": int(info.get("rate", RATE)),
            "gain_reg": job["gain"], "gain_db": (job["gain"] - 0x28) / 2,
            "device_clip_id": int(info["id"]), "device_dropped_chunks": int(info["dropped"]),
            "device_record_us": int(info["dur_us"]),
            "packets_expected": total, "packets_received": total - len(missing), "packets_missing": len(missing),
            "loss": round(len(missing) / total, 4) if total else None, "gap_runs_seq_len": [],
            "crc_ok": crc_ok,
            "integrity": "ok" if crc_ok and not missing and int(info["dropped"]) == 0 else "bad",
            "audio_s": round(samples_n / RATE, 2), "utc_start": job["utc"], "disconnects": None,
        }
        write_wav(stem + ".wav", samples, RATE)
        meta["stats"] = pcm16_stats(samples)
        meta["features"] = features(samples, RATE)
        self._save(stem, meta)
        result = {"type": "result", "name": f"{day}/{name}", "meta": meta, "wav": f"/rec/{day}/{name}.wav"}
        await self.push(result)
        await self.push({"type": "log", "text": f"Из капы получено {total - len(missing)}/{total} пакетов, CRC {'совпал' if crc_ok else 'НЕ совпал'}"})
        if crc_ok:
            asyncio.get_event_loop().create_task(self.transcribe(stem, meta, result))

    async def disconnect(self):
        if self.rec:
            await self.stop()
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        self.client = None
        self.fw = None
        return {"ok": True}

    async def start(self, test, gain, note, save=True):
        if not (self.client and self.client.is_connected):
            return {"ok": False, "error": "Сначала подключите капу"}
        if self.rec:
            return {"ok": False, "error": "Запись уже идёт"}
        self.status_lines.clear()
        self.stream = Stream()
        await self.client.write_gatt_char(CTRL, f"GAIN {int(gain)}".encode(), response=True)
        await self.client.write_gatt_char(CTRL, b"STREAM", response=True)
        await asyncio.sleep(0.3)
        errs = [s for s in self.status_lines if s.startswith("ERR")]
        if errs:
            return {"ok": False, "error": "Плата: " + "; ".join(errs)}
        self.seq_offset = 0
        self.rec = {"test": test, "gain": int(gain), "note": note, "t0": time.monotonic(), "save": bool(save),
                    "utc": datetime.now(timezone.utc).isoformat()}
        self.rate_hist = []
        return {"ok": True}

    async def stop(self):
        if not self.rec:
            return {"ok": False, "error": "Запись не идёт"}
        rec, st = self.rec, self.stream
        rec["stopping"] = True
        if self.client and self.client.is_connected:
            try:
                await self.client.write_gatt_char(CTRL, b"STOP", response=True)
            except Exception:
                pass
        await asyncio.sleep(0.4)
        self.rec = None
        self.level_db = None
        if not rec["save"]:
            return {"ok": True, "monitor": True}
        wall = time.monotonic() - rec["t0"]
        missing, runs = st.gaps()
        total = st.max_seq + 1
        samples = array.array("h")
        samples.frombytes(b"".join(st.packets[s] for s in sorted(st.packets)))
        day = datetime.now().strftime("%Y-%m-%d")
        os.makedirs(os.path.join(OUT_ROOT, day), exist_ok=True)
        name = f"{rec['test']}_{datetime.now():%H%M%S}"
        stem = os.path.join(OUT_ROOT, day, name)
        meta = {
            "test": rec["test"], "test_title": TESTS.get(rec["test"], rec["test"]), "note": rec["note"],
            "fw": self.fw, "transport": "ble-stream", "codec": "pcm_s16le", "rate": RATE,
            "gain_reg": rec["gain"], "gain_db": (rec["gain"] - 0x28) / 2,
            "packets_expected": total, "packets_received": len(st.packets), "packets_missing": missing,
            "loss": round(missing / total, 4) if total else None, "gap_runs_seq_len": runs[:200],
            "integrity": "ok" if total and missing == 0 else ("gaps" if total else "empty"),
            "note_gaps": "дыры не заполнены: отсчёты склеены подряд",
            "disconnects": rec.get("disconnects", 0),
            "wall_s": round(wall, 2), "audio_s": round(len(samples) / RATE, 2),
            "device_status": self.status_lines[-3:], "utc_start": rec["utc"],
        }
        result = {"type": "result", "name": f"{day}/{name}", "meta": meta}
        if len(samples) == 0:
            meta["error"] = "звук не пришёл"
        else:
            write_wav(stem + ".wav", samples, RATE)
            meta["stats"] = pcm16_stats(samples)
            meta["features"] = features(samples, RATE)
            result["wav"] = f"/rec/{day}/{name}.wav"
        self._save(stem, meta)
        await self.push(result)
        if len(samples):
            asyncio.get_event_loop().create_task(self.transcribe(stem, meta, result))
        return {"ok": True, "name": result["name"]}

    def _save(self, stem, meta):
        with open(stem + ".json", "w") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)

    async def transcribe(self, stem, meta, result):
        key = api_key()
        if not key:
            meta["asr_error"] = "нет ключа NCSPEECH_API_KEY"
        else:
            await self.push({"type": "log", "text": "Отправляю в NCSpeech…"})
            try:
                form = aiohttp.FormData()
                form.add_field("file", open(stem + ".wav", "rb"), filename=os.path.basename(stem) + ".wav",
                               content_type="audio/wav")
                form.add_field("response_format", "verbose_json")
                async with aiohttp.ClientSession() as s:
                    async with s.post(ASR_FILE_URL, data=form, headers={"Authorization": f"Bearer {key}"},
                                      timeout=aiohttp.ClientTimeout(total=120)) as r:
                        body = await r.text()
                        if r.status != 200:
                            meta["asr_error"] = f"HTTP {r.status}: {body[:300]}"
                        else:
                            asr = json.loads(body)
                            meta["asr"] = asr
                            meta["text"] = asr.get("text", "")
            except Exception as e:
                meta["asr_error"] = f"{type(e).__name__}: {e}"
        self._save(stem, meta)
        result = dict(result, meta=meta, type="result")
        await self.push(result)


app_state = App()


async def index(_req):
    return web.FileResponse(os.path.join(HERE, "index.html"))


async def shot(req):
    """Отладка: та же страница, но событие load откладывается (для headless-скриншота с живыми данными)."""
    ms = min(20000, int(req.query.get("ms", 7000)))
    html = open(os.path.join(HERE, "index.html"), encoding="utf-8").read()
    html = html.replace("</body>", f'<img src="/api/slow?ms={ms}" alt="" style="display:none"></body>')
    return web.Response(text=html, content_type="text/html")


async def slow(req):
    await asyncio.sleep(min(20000, int(req.query.get("ms", 7000))) / 1000)
    return web.Response(body=b"GIF89a\x01\x00\x01\x00\x00\x00\x00;", content_type="image/gif")


async def ws_handler(req):
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(req)
    app_state.sockets.add(ws)
    await ws.send_json(app_state.state())
    await ws.send_json({"type": "tests", "tests": TESTS})
    await ws.send_json({"type": "config", "rate": RATE, "chunk": CHUNK})
    async for _ in ws:
        pass
    app_state.sockets.discard(ws)
    return ws


async def api(req):
    op = req.match_info["op"]
    body = await req.json() if req.can_read_body else {}
    if op == "connect":
        res = await app_state.connect(body.get("address"))
    elif op == "disconnect":
        res = await app_state.disconnect()
    elif op == "start":
        res = await app_state.start(body.get("test", "free"), body.get("gain", 0x28), body.get("note", ""),
                                    body.get("save", True))
    elif op == "flash":
        res = await app_state.flash_start(body.get("test", "t2_mouth_voice"), body.get("gain", 20), body.get("note", ""),
                                          body.get("ms", 10000), body.get("delay_ms", 6000), body.get("quiet", False))
    elif op == "stop":
        res = await app_state.stop()
    else:
        raise web.HTTPNotFound()
    await app_state.push(app_state.state())
    return web.json_response(res)


async def recordings(_req):
    items = []
    if os.path.isdir(OUT_ROOT):
        for day in sorted(os.listdir(OUT_ROOT), reverse=True):
            d = os.path.join(OUT_ROOT, day)
            for f in sorted(os.listdir(d), reverse=True):
                if f.endswith(".json") and not f.endswith(".clean_eval.json"):
                    try:
                        m = json.load(open(os.path.join(d, f)))
                    except Exception:
                        continue
                    name = f[:-5]
                    wav = os.path.join(d, name + ".wav")
                    if "features" not in m and os.path.exists(wav):  # старые записи — досчитать
                        import wave
                        w = wave.open(wav)
                        a = array.array("h")
                        a.frombytes(w.readframes(w.getnframes()))
                        m["features"] = features(a, w.getframerate())
                        with open(os.path.join(d, f), "w") as fh:
                            json.dump(m, fh, ensure_ascii=False, indent=1)
                    items.append({"name": f"{day}/{name}", "meta": m,
                                  "wav": f"/rec/{day}/{name}.wav" if os.path.exists(os.path.join(d, name + ".wav")) else None})
    return web.json_response(items[:100])


async def rec_file(req):
    day, fname = req.match_info["day"], req.match_info["fname"]
    if "/" in day or ".." in day or "/" in fname or ".." in fname or not fname.endswith(".wav"):
        raise web.HTTPForbidden()
    path = os.path.join(OUT_ROOT, day, fname)
    if not os.path.exists(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path)


# ---------- лаборатория очистки ----------
def _rec_paths(name):
    day, base = name.split("/", 1)
    if "/" in base or ".." in name:
        raise web.HTTPForbidden()
    d = os.path.join(OUT_ROOT, day)
    return d, os.path.join(d, base + ".wav"), os.path.join(d, base + ".json")


def _load_wav(path):
    import wave
    w = wave.open(path)
    return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


async def lab_meta(_req):
    return web.json_response({"defaults": CLEAN_DEFAULTS, "presets": CLEAN_PRESETS, "phrases": PHRASES})


async def lab_clean(req):
    b = await req.json()
    d, wav, meta = _rec_paths(b["name"])
    params = {k: float(v) for k, v in (b.get("params") or {}).items() if k in CLEAN_DEFAULTS}
    loop = asyncio.get_event_loop()
    x = await loop.run_in_executor(None, _load_wav, wav)
    y, rep = await loop.run_in_executor(None, lambda: clean_process(x, **params))
    os.makedirs(os.path.join(d, "clean"), exist_ok=True)
    tag = "%08x" % (zlib.crc32(json.dumps(rep["params"], sort_keys=True).encode()) & 0xffffffff)
    base = os.path.basename(wav)[:-4] + "__" + tag
    out = os.path.join(d, "clean", base + ".wav")
    a = array.array("h")
    a.frombytes(to_int16(y).tobytes())
    write_wav(out, a, RATE)
    f = await loop.run_in_executor(None, lambda: features(a, RATE))
    day = b["name"].split("/")[0]
    return web.json_response({"wav": f"/rec/{day}/clean/{base}.wav", "params": rep["params"], "features": f,
                              "noise_frames": rep.get("noise_frames"), "clicks": rep.get("clicks")})


async def lab_asr(req):
    b = await req.json()
    d, wav, meta = _rec_paths(b["name"])
    ref = (json.load(open(meta)).get("note") if os.path.exists(meta) else "") or b.get("ref", "")
    params = {k: float(v) for k, v in (b.get("params") or {}).items() if k in CLEAN_DEFAULTS}
    loop = asyncio.get_event_loop()
    x = await loop.run_in_executor(None, _load_wav, wav)
    y, _ = await loop.run_in_executor(None, lambda: clean_process(x, **params))
    res = {"ref": ref}
    if "ncspeech" in b.get("engines", ["ncspeech"]):
        r = await loop.run_in_executor(None, lambda: asrlib.ncspeech(asrlib.wav_bytes(y)))
        res["ncspeech"] = dict(r, score=asrlib.wer(ref, r.get("text", "")))
    if "whisper" in b.get("engines", []):
        r = await loop.run_in_executor(None, lambda: asrlib.whisper(y))
        res["whisper"] = dict(r, score=asrlib.wer(ref, r.get("text", "")))
    return web.json_response(res)


async def lab_autotune(req):
    """Все пресеты × выбранные распознаватели; прогресс идёт в журнал страницы."""
    b = await req.json()
    d, wav, meta = _rec_paths(b["name"])
    ref = (json.load(open(meta)).get("note") if os.path.exists(meta) else "") or ""
    if not ref:
        return web.json_response({"ok": False, "error": "у записи нет эталонного текста — впишите, что говорили"})
    engines = b.get("engines", ["ncspeech"])
    loop = asyncio.get_event_loop()
    x = await loop.run_in_executor(None, _load_wav, wav)
    rows = []
    for name, params in CLEAN_PRESETS.items():
        y, _ = await loop.run_in_executor(None, lambda p=params: clean_process(x, **p))
        row = {"preset": name, "params": dict(CLEAN_DEFAULTS, **params)}
        for eng in engines:
            fn = (lambda: asrlib.ncspeech(asrlib.wav_bytes(y))) if eng == "ncspeech" else (lambda: asrlib.whisper(y))
            r = await loop.run_in_executor(None, fn)
            row[eng] = dict(r, score=asrlib.wer(ref, r.get("text", "")))
        rows.append(row)
        await app_state.push({"type": "log", "text": f"автоподбор: {name} → " + "; ".join(
            f"{e}: «{row[e].get('text', row[e].get('error', ''))[:40]}»" for e in engines)})
    json.dump({"ref": ref, "rows": rows}, open(meta[:-5] + ".clean_eval.json", "w"), ensure_ascii=False, indent=1)
    return web.json_response({"ok": True, "ref": ref, "rows": rows})


async def show_recog(req):
    """Скрипт живого распознавания шлёт сюда этапы/результаты — рассылаем на страницу."""
    b = await req.json()
    await app_state.push(dict(b, type="recog"))
    return web.json_response({"ok": True})


async def set_note(req):
    b = await req.json()
    _d, _wav, meta = _rec_paths(b["name"])
    m = json.load(open(meta))
    m["note"] = b.get("note", "")
    if b.get("test"):
        m["test"] = b["test"]
    json.dump(m, open(meta, "w"), ensure_ascii=False, indent=1)
    return web.json_response({"ok": True})


async def rec_clean_file(req):
    day, fname = req.match_info["day"], req.match_info["fname"]
    if "/" in day or ".." in day or "/" in fname or ".." in fname or not fname.endswith(".wav"):
        raise web.HTTPForbidden()
    path = os.path.join(OUT_ROOT, day, "clean", fname)
    if not os.path.exists(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path)


async def on_startup(app):
    app["ticker"] = asyncio.get_event_loop().create_task(app_state.ticker())
    app["audio"] = asyncio.get_event_loop().create_task(app_state.audio_ticker())


async def on_cleanup(_app):
    await app_state.disconnect()


def main():
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/shot", shot)
    app.router.add_get("/api/slow", slow)
    app.router.add_post("/api/note", set_note)  # до шаблона /api/{op}
    app.router.add_post("/api/show", show_recog)
    app.router.add_post("/api/{op}", api)
    app.router.add_get("/api/recordings", recordings)
    app.router.add_get("/rec/{day}/{fname}", rec_file)
    app.router.add_get("/rec/{day}/clean/{fname}", rec_clean_file)
    app.router.add_get("/api/lab", lab_meta)
    app.router.add_post("/api/lab/clean", lab_clean)
    app.router.add_post("/api/lab/asr", lab_asr)
    app.router.add_post("/api/lab/autotune", lab_autotune)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    port = int(os.environ.get("PORT", 8765))
    print(f"Úmit Voice: http://127.0.0.1:{port}")
    web.run_app(app, host="127.0.0.1", port=port, print=None)


if __name__ == "__main__":
    main()
