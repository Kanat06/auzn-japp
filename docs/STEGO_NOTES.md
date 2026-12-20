# Stego and amount channel: who can see what

Notes on `tools/stego.py` and `tools/zec_whisper.py`, written during the event.
The open questions at the end are for the team; nothing here changes the code.

## What is sealed

`seal()` encrypts `phrase id (1 byte) + flags (1 byte) + unix time (4 bytes)` with
ChaCha20-Poly1305: 12-byte random nonce + 6 bytes + 16-byte tag = 34 bytes.
`to_zw()` writes them as 136 zero-width characters (4 symbols = 2 bits each,
3 bytes per character in UTF-8). `hide()` inserts them after the first word of
the cover text.

## Who can see what

| Who | Hidden block exists | Phrase id | Phrase text |
|---|---|---|---|
| Chain observer, no keys | no | no | no |
| Holder of the recipient's viewing key, no pair key | yes (raw memo bytes) | yes (the amount) | no |
| Holder of the pair key | yes | yes | yes |

Two consequences:

1. **The stego layer hides the existence of the secret only from someone who
   reads the memo as text** (wallet UI, screenshot, printed `messages` output).
   Anyone who inspects the bytes sees a run of 136 characters drawn from four
   code points; that is easy to detect and to strip. The content stays
   protected either way: an altered character is rejected with `InvalidTag`,
   a cut block is rejected, a fully stripped memo reads as plain text
   (`tests/test_stego.py`).
2. **The amount is a second copy of the phrase id, readable without the pair
   key.** In a shielded pool the note value is hidden from the chain, but it is
   plaintext to the recipient's viewing key. The planned watch-only UFVK hub
   (README §3) would learn every phrase id from the amounts alone.

## Decoder

`phrase_from_amount()` accepts only the values `amount_for()` emits:
`10 000 + id`, and `10 100 + id` for the two SOS phrases. Any other amount
(a third-party transfer, a payment converted at the market price) returns `None`.

## Open questions

- Keep the amount channel (the id survives if the pair key is lost or the
  block is stripped) or drop it (a viewing-key holder learns less)?
- `ts` is authenticated but never checked for age on the receiving side. A
  replay can only come from someone who already sees the memo bytes.
- Memo encryption is classical, not post-quantum (README §7).
