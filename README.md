# Auzn Japp — talk and pay with your mouth closed

*“Auzyńdy jap” — Kazakh for “close your mouth”. Built on the Úmit smart mouthguard.*

> **Two people. Two smart mouthguards. No phones out, nothing on camera.**
> You whisper *“hello”* inside your mouth — your friend hears *“hello”* in one earbud.
> They whisper *“send five dollars”* — you hear the request, whisper *“yes”* —
> a **shielded Zcash transaction** carries the money and an **encrypted, steganographically hidden memo**.
> An observer sees two people sitting quietly. The chain sees a shielded note. Nobody else sees anything.

Category: **II — Identity, Access & Communication** · Zcash Build Weekend Kazakhstan, Dec 19–20 2026
Network: **Zcash testnet (NU8, branch `42e13092`)** · Wallet engine: **zingolib** · Hardware: **Seeed XIAO nRF52840 Sense** in a custom mouthguard

<p align="center"><img src="docs/img/system.svg" alt="Auzn Japp system overview" width="100%"></p>

### For judges — where each criterion is answered

| Judging criterion (weight) | Where to look |
|---|---|
| **Functionality (30 %)** | §2.4 “What is actually real” (CRC-checked in-mouth audio, recogniser numbers, live TXIDs), §5 Running, §6 Testing |
| **Use of Zcash (25 %)** | §3 Zcash Integration: shielded transfers, ZIP 302 memos, amount as covert channel, spoken-confirmation payments, real testnet TXIDs |
| **Usefulness & creativity (20 %)** | §2.1–2.3: invisible input + earbud output + steganography — a channel no camera or bystander can read |
| **Privacy & security (15 %)** | §2.3 layer table, §7 “who can still see what”, threat boundaries, tests that reject wrong keys and tampering |
| **Code & documentation (10 %)** | §8 repository map, unit tests, this README, honest status markers ✅ 🔧 🗺️ |

**Submitted version:** repository `https://github.com/Kanat06/auzn-japp`, branch `main`, commit given in the submission form (the last commit before the deadline, 20 Dec 2026 23:59 UTC+5).

---

## 1. Team

| | |
|---|---|
| **Kanat Tazhikhan** (GitHub [Kanat06](https://github.com/Kanat06)) | founder of the Úmit mouthguard project (assistive tongue/head interface, AICA Awards 2025 “Best AI startup”), hardware, firmware testing, data collection, demo |
| **Amir Zhakyshev** (GitHub [Jakisheff](https://github.com/Jakisheff)) | teammate — second speaker in the two-mouthguard demo, development |
| AI pair-programmer | Claude (Anthropic) — most of the code in this repo was written with AI assistance and reviewed/run by Kanat; see §6 |

License: **MIT** (see `LICENSE`). Third-party components keep their own licenses (§6 “Existing work”).

---

## 2. Project Description

### 2.1 The problem

Privacy now dies **before** the blockchain:

* **Input leaks.** Cameras plus multimodal AI read lips, screens, finger movements and handwriting. Typing a message or approving a payment on a phone is visible.
* **Metadata leaks.** Messengers show *that* two people talk, when, and how much. Payment apps show who paid whom.
* **Coercion.** A phone or hardware wallet can be taken away; a request for help can be seen.

### 2.2 The solution

A mouthguard is the most private input device a human can wear: **invisible, hands-free, and physically attached to the person.**
Auzn Japp turns two mouthguards into a private, silent channel for **short messages and payments**, with Zcash as the trust-minimised, server-less layer for value and delivery receipts.

```
 PERSON A                                   HUB (pocket device; laptop today)                      PERSON B
 ┌───────────────┐  BLE (records to own     ┌───────────────────────────────────────────────┐     ┌──────────────┐
 │ mouthguard A  │  flash, CRC-checked) ──▶ │ 1 recognise phrase (personal model, offline)  │ ──▶ │ earbud R:    │
 │ mic in mouth  │                          │ 2 seal: ChaCha20-Poly1305 (pair key)          │     │ “hello”      │
 │ nRF52840 BLE  │                          │ 3 hide: zero-width stego in an innocent cover │     └──────────────┘
 └───────────────┘                          │ 4 Zcash: shielded tx, memo = cover+secret     │
                                            │   amount ≡ phrase id (2nd covert channel)     │──▶ Zcash testnet
 earbud L: “Friend asks for five dollars.   │ 5 “send five dollars” → spoken confirmation   │    (shielded pool,
            Say yes to send.”  ◀─────────── │   → real shielded payment + receipt           │     TXID on chain)
                                            └───────────────────────────────────────────────┘
```

#### Four sensors, one whisper — multimodal silent-speech input

A whisper inside a closed mouth is weak as *sound*, but it is rich as *motion and contact*. The Úmit mouthguard
listens to the same word through four physically different channels and fuses them:

| Sensor (inside the mouthguard) | What it captures while you whisper | Why it helps | Status today |
|---|---|---|---|
| **PDM microphone** (16 kHz) | the muffled in-mouth sound of the whisper | spectral shape of vowels and fricatives | ✅ recorded, CRC-checked, used by the recogniser |
| **Resistive force sensors (FSR) on the palate** | *where and when the tongue touches the palate* (like electropalatography) | consonants such as т/д/н/с/к are tongue–palate contacts; independent of noise | 🔧 sensors are part of the Úmit mouthguard (they drive the existing tongue-mouse); being added to the speech data stream |
| **6-axis IMU** (accelerometer + gyroscope, LSM6DS3) | jaw and head micro-motion during articulation | syllable rhythm and word boundaries; robust to sound leakage | 🔧 on the board; being added to the data stream |
| **Bone-conduction voice-pickup unit (VPU)** | vibrations of teeth/bone from the vocal tract | the signal used by ETH Zurich *InvisiSpeech* (91.5 % on 50 commands); immune to ambient noise | 🗺️ being integrated |

**Fusion plan:** per-sensor feature streams (log-mel for audio and VPU, contact maps for FSR, motion features for IMU)
→ time-aligned in the mouthguard (one clock, one packet stream) → a small per-user encoder trained on the
user’s own calibration phrases. Today’s recogniser uses only the microphone; the measured accuracy in §2.4 is for
that single channel. Adding contact, motion and bone-conduction channels is the main path to the accuracy of
published systems (*SilentSpeller* palate contacts: 97.5 % per character while walking; *InvisiSpeech* VPU: 91.5 %).

### 2.3 What each layer hides

| Layer | Hides | From whom |
|---|---|---|
| Mouthguard input (mouth closed, no screen) | *what* you say/approve | cameras, people nearby, lip-reading AI |
| Earbud output (one ear per person) | what you receive | cameras, screen-watchers |
| ChaCha20-Poly1305 with a pair key | message content | anyone without the pair key (incl. the hub’s network) |
| Steganography (zero-width chars inside “Thanks for the coffee ☕”) | *that* a secret message exists | anyone who sees the decrypted memo text without the key |
| **Zcash shielded transaction** (ZIP 302 memo) | sender, receiver, amount, memo | the whole chain and every indexer |
| Amount ≡ phrase id (e.g. `10 014` zatoshi for “hello”) | a second, independent covert channel | everyone without the codebook |

---

### 2.4 What is **actually real** today (verified) — full numbers in [docs/RESULTS.md](docs/RESULTS.md)

| Component | Status | Evidence |
|---|---|---|
| Mouthguard records audio **inside the mouth** and survives broken BLE links (writes to its own QSPI flash, then uploads with CRC32 check) | ✅ works | 10 s in-mouth takes: **1334/1334 packets, CRC ok** (firmware `firmware/umit_voice`, commands `FREC/FINFO/FGET`) |
| Live BLE audio stream from the mouthguard (in hand) | ✅ works | 0 % packet loss, 16 kHz, real time; in the mouth BLE drops → hence the flash mode above |
| **Personal recogniser** of whispered/in-mouth phrases (own data, offline) | ⚠️ works, modest accuracy | 100 in-mouth recordings, 10 phrases: **37 % leave-one-take-out vs 10 % chance**; one live session **4/5** correct; English 5-phrase vocabulary (40 in-mouth takes recorded on Dec 20): **52 % leave-one-take-out vs 20 % chance**, live tests **2/4** twice (chance 20 %; the model is biased towards “send five dollars” — which is exactly why payments need a spoken “yes”); general ASR (cloud + Whisper) recognised **nothing** from inside the mouth |
| Encryption + steganography (`tools/stego.py`) | ✅ works, tested | 11 unit tests: round-trip, wrong key rejected, every single flipped zero-width char rejected (all 408 flips), stripped block rejected, memo ≤ 512 B for every cover (ZIP 302 limit, **no silent truncation**) |
| **Real shielded Zcash testnet transaction with a stego memo** | ✅ on chain | TXID **`d75cd150b9102cba6a62cab218c8480fc72fe7cf93a404063d2a55b482afa68f`**, block **4 766 442**, 10 000 zat; visible memo “Привет! Как прошёл день?”, hidden: encrypted phrase |
| “Send five dollars” payment to a phone wallet: 0.01 TAZ, cover memo “Lunch money 🍔 thanks bro”, hidden sealed phrase | ✅ on chain | TXID `2f8b9eb5c6e9e5b8a2539f6e0f0df68d1527992fbe3694917f5db0f14bbd3908` |
| Funding of the second party (shielded → shielded) | ✅ on chain | TXID `3bc26f4db5526d1ef88038c717962fa9957818c4829e91b7971dd4016b8c9c10` |
| Two-person dialogue hub (`tools/silent_pay.py`: recognise → seal → Zcash → earbud; spoken payment confirmation) | 🚧 implemented during the event, shown in the video | earbud routing L/R, `yes`-gated payment, wallet locks, notes pre-split for fast replies |
| Phones relaying over **Bitchat / Zigbee(802.15.4) / LoRa** mesh instead of a laptop hub | 🗺️ roadmap | see §9 roadmap |
| Multimodal input: palate force sensors (tongue contact), IMU (jaw motion), bone-conduction VPU fused with the microphone | 🔧 / 🗺️ in progress | sensor table in §2.2; today only the microphone feeds the recogniser |

---

## 3. Zcash Integration

* **Shielded transfers** (Orchard → Ironwood pool after NU8) built and broadcast with **zingolib** (`zingolib-cli`, built from source, Dec 2026) against `https://testnet.zec.rocks:443` (lightwalletd, branch id `42e13092`).
* **ZIP 302 memos** carry the message: an innocent cover text + the sealed message as zero-width characters. Total ≈ 432–444 bytes for the built-in covers, always checked against the 512-byte limit before sending.
* **Amount as a covert channel**: `10 000 + phrase_id (+100 for SOS phrases)` zatoshi.
* **Payments**: “send five dollars” → the payer hears the request and must say “yes” → a shielded payment of the USD amount converted at the wallet’s ZEC price (fallback 0.01 TAZ on testnet), memo cover “Lunch money”.
* **Receiving side** reads memos from the wallet and decrypts with the pair key. (Planned: a **watch-only UFVK** wallet on the receiving hub so the listening device never holds a spending key.)
* Zcash gives us what a messenger server would otherwise have to be trusted for: **no server, no phone number, no visible social graph, a durable receipt.**

---

## 4. Installation

Linux (tested on Ubuntu, Python 3.12).

```bash
# 1. Python tools
python3 -m venv .venv && .venv/bin/pip install bleak numpy cryptography aiohttp pytest pyserial

# 2. Zcash wallet engine (Rust; ~5 min build)
git clone https://github.com/zingolabs/zingolib ~/ext/zingolib
cd ~/ext/zingolib && cargo build --release -p zingolib-cli

# 3. Two testnet wallets + a pair key (shared offline between the two people)
~/ext/zingolib/target/release/zingolib-cli --chain testnet --data-dir ~/zec/sender --remember-online addresses
~/ext/zingolib/target/release/zingolib-cli --chain testnet --data-dir ~/zec/receiver --remember-online addresses
.venv/bin/python tools/zec_whisper.py key --new
# fund the sender: https://faucet.testnet.valargroup.dev (0.125 TAZ / day)

# 4. Mouthguard firmware: Arduino core Seeeduino:nrf52 1.1.13, board xiaonRF52840Sense
arduino-cli compile -b Seeeduino:nrf52:xiaonRF52840Sense firmware/umit_voice
# double-tap RESET → copy the .uf2 to the XIAO-SENSE drive
```

## 5. Running the Project

```bash
.venv/bin/python tools/web/server.py &                 # BLE hub + lab UI on http://127.0.0.1:8765
# personal vocabulary, recorded in the mouth (5 phrases × N takes, prompts + beeps):
.venv/bin/python tools/batch_take.py --lang en --dataset recordings/dataset/dialog_A \
    "hello" "how are you" "good" "send five dollars" "yes"
# one hidden message on chain:
.venv/bin/python tools/zec_whisper.py send --to utest1... --phrase "hello"
.venv/bin/python tools/zec_whisper.py read --wallet ~/zec/receiver
# the full silent dialogue (video script):
.venv/bin/python tools/silent_pay.py --script --templates-a recordings/dataset/dialog_A
```

## 6. Testing

```bash
.venv/bin/python -m pytest -q tests      # stego/crypto, BLE packet assembly & loss detection, WAV I/O
```
Hardware checks we ran (numbers in §2.4): in-mouth flash recording with CRC, BLE loss counting, tone test, leave-one-take-out recogniser evaluation, real testnet transactions.

<p align="center"><img src="docs/img/signal_lab_top.png" alt="Live signal lab: waveform, spectrum, spectrogram, level and band energy from the mouthguard" width="90%"><br>
<sub>Real screenshot of our signal lab (<code>tools/web</code>) while the mouthguard streams over BLE: waveform, spectrum with peak-hold, 10-s spectrogram, level vs noise floor, energy per speech band.</sub></p>

### Existing work, reuse and AI
* **Before the event** (Nov 1 – Dec 10 2026): mouthguard hardware (Úmit), audio firmware for XIAO nRF52840 Sense (PDM driver, BLE streaming, record-to-flash), data collection tools and the DTW recogniser, the 100-recording in-mouth dataset (kept private — it is the author’s voice).
* **During the event** (Dec 19–20): `tools/stego.py`, `tools/zec_whisper.py`, `tools/silent_pay.py`, the English dialogue vocabulary, zingolib integration, testnet transactions, this README.
* **Reused**: [zingolib](https://github.com/zingolabs/zingolib) (wallet engine, built locally, not vendored), Adafruit/Seeed nRF52 Arduino core & Bluefruit, `cryptography` (ChaCha20-Poly1305), `bleak`, `numpy`, `espeak-ng`.
* **AI**: most code was generated with Claude and then run, measured and corrected on real hardware; all numbers above come from those runs. The stego hardening commits (amount decoder, stego tests, README numbers) were written with GLM-5.4 via OpenCode and reviewed by Amir before push.

---

## 7. Project Limitations (and privacy boundaries)

**What stays private:** message content (pair-key encryption + shielded memo), the existence of a secret (stego cover), sender/receiver/amount on chain (shielded pool), the act of typing/approving (no screen, mouth closed), what you hear (one earbud).

**Who can still see what:**
* The **hub** (today a laptop) sees plaintext phrases — it is the user’s own device; the product moves this into the user’s phone.
* The **lightwalletd indexer** sees the hub’s **IP address** and timing (zingolib can route *transmissions* over the Nym mixnet; sync still uses a normal connection — use Tor/NymVPN for full network privacy).
* **People within ~0.5 m** may hear a whisper; the mouthguard reduces but does not eliminate acoustic leakage (not yet measured).
* **Radio presence**: a BLE device in the mouth is detectable by RF scanners.

**Known limitations:**
* Recognition is personal and small-vocabulary; accuracy is modest and drops between sessions. A wrong recognition can never move money: payments require a separate spoken **“yes”** after the earbud reads the amount back.
* Zcash block time (~25 s after NU7) is the delivery latency on chain; the instant earbud delivery happens through the local hub.
* Testnet only, test funds only. Memo encryption is classical (not post-quantum).
* The mouthguard is a prototype, not a medical device; in-mouth use requires a sealed enclosure and a medical-grade battery. The current prototype uses a microphone for the wearer’s own speech only; the roadmap replaces it with tongue-pressure gestures (no ambient recording).

## 8. Repository map

| Path | What it is |
|---|---|
| `firmware/umit_voice/` | mouthguard firmware (XIAO nRF52840 Sense): PDM microphone driver, BLE audio service, live stream, record-to-flash `FREC/FINFO/FGET` with CRC32, BLE DFU entry |
| `tools/stego.py` | ChaCha20-Poly1305 sealing + zero-width steganography + amount channel (tested) |
| `tools/zec_whisper.py` | phrase → hidden message → shielded Zcash testnet transaction (zingolib); read & decrypt memos |
| `tools/silent_pay.py` | the two-person dialogue hub: recognise → seal → Zcash → earbud; spoken-confirmation payment |
| `tools/live_recognize.py`, `tools/train_dtw.py` | personal recogniser (log-mel + DTW k-NN) and its leave-one-take-out evaluation |
| `tools/batch_take.py` | dataset collection inside the mouth: spoken prompt → beep → answer, auto-slicing |
| `tools/web/` | BLE hub + live signal lab UI (spectrogram, bands, comparison table) |
| `tools/analysis.py`, `tools/clean.py` | acoustic features; denoising / declick / tilt pipeline |
| `tools/ble_stream.py`, `tools/protocol.py`, `tools/wavio.py` | BLE stream receiver, packet assembly & loss detection, WAV I/O |
| `tests/` | unit tests (crypto/stego, packet loss, WAV) |
| `docs/` | research notes on whispered / silent speech, images |

Voice recordings and the trained templates are **not** in the repository: they are the author’s voice (personal data).

## 9. Roadmap (after the event)
1. **Phones instead of the laptop hub**, people linked by an offline mesh: **Bitchat** (BLE mesh), **802.15.4 Zigbee/Thread** (the nRF52840 radio supports it natively), or **LoRa** (868 MHz, km range — a phrase id is one byte).
2. **Multimodal fusion** (palate force sensors + IMU + bone-conduction VPU + microphone) for accuracy; tongue-only gestures for zero-sound input and a silent **SOS / duress** gesture.
3. **Watch-only UFVK** on the listening side, **ZIP 321** payment requests, Zcash Names (“send five dollars to Kanat”).
4. Secure element in the mouthguard as a hardware root of trust; bone-conduction earpiece.

*Built in Astana / on the road, December 2026.*
