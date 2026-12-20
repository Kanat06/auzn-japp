"""Сборка клипа из BLE-пакетов и проверка целостности (см. docs/PROTOCOL.md)."""
import zlib
from dataclasses import dataclass, field


@dataclass
class ClipHeader:
    clip_id: int
    rate: int
    samples: int
    crc32: int
    dur_us: int

    @classmethod
    def parse(cls, line: str) -> "ClipHeader":
        parts = line.split()
        if len(parts) != 6 or parts[0] != "CLIP":
            raise ValueError(f"не заголовок клипа: {line!r}")
        return cls(int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4], 16), int(parts[5]))


@dataclass
class ClipAssembler:
    header: ClipHeader
    packets: dict = field(default_factory=dict)
    duplicates: int = 0

    def add(self, pkt: bytes) -> None:
        seq = pkt[0] | (pkt[1] << 8)
        if seq in self.packets:
            self.duplicates += 1
        self.packets[seq] = pkt[2:]

    def finish(self, sent_packets: int) -> tuple[bytes, list[str]]:
        """Возвращает (pcm, проблемы). Пустой список проблем = клип целый."""
        problems = []
        missing = [s for s in range(sent_packets) if s not in self.packets]
        if missing:
            problems.append(f"потеряно пакетов: {len(missing)} (первые {missing[:5]})")
        extra = [s for s in self.packets if s >= sent_packets]
        if extra:
            problems.append(f"лишние seq: {extra[:5]}")
        pcm = b"".join(self.packets[s] for s in sorted(self.packets) if s < sent_packets)
        if len(pcm) != self.header.samples * 2:
            problems.append(f"длина {len(pcm)} байт, ожидали {self.header.samples * 2}")
        elif zlib.crc32(pcm) != self.header.crc32:
            problems.append("CRC32 не совпал")
        return pcm, problems
