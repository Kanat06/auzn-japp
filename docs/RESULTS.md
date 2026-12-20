# Results — personal in-mouth recogniser (measured, Dec 2026)

Model: log-mel (40 bands, 80–7600 Hz, CMVN) + DTW k-NN over the user's own in-mouth recordings (`tools/train_dtw.py`).
**Honest test = leave-one-take-out:** when a recording is tested, the whole 31-s take it came from is excluded.
All recordings were made with the mouthguard **inside the mouth**, audio written to the mouthguard's flash and uploaded with CRC.

| Vocabulary | Recordings | Honest accuracy | Chance | Live test (new takes) |
|---|---|---|---|---|
| Russian, 10 phrases (Dec 10) | 100 (10 × 10) | **37 %** | 10 % | 4/5 |
| English, 5 phrases (Dec 20) | 40 (5 × 8) | **52 %** | 20 % | 2/4, 2/4 |

English per phrase (honest): send five dollars 8/8 · good 5/8 · how are you 5/8 · yes 2/8 · hello 1/8.
Most confusions involve “hello”/“yes” (short words); long phrases are recognised best.
General-purpose ASR (a cloud Russian/Kazakh ASR and OpenAI Whisper small) recognised **nothing** from inside the mouth,
while recognising the same speaker with the mouthguard in hand — the in-mouth signal needs a personal model.

What this means: the signal carries word information well above chance from one microphone and a few minutes of
calibration. Payments are therefore gated by an explicit spoken “yes” after an earbud read-back, and the roadmap adds
palate-contact, motion and bone-conduction channels for accuracy.

![Signal lab with in-mouth recordings](img/lab_recordings.png)
