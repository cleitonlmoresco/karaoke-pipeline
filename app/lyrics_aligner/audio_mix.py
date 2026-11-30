"""Multitrack stem mixing for the Vilm desktop audio tab.

The mixer is a thin, testable layer over ffmpeg: each stem becomes one input,
gains/mute/solo are resolved before building the filter graph, normalization
is per stem, and an optional pitch shift is applied to the final mix with
``rubberband`` (tempo preserved).
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

from .process_runner import JobCancelled, run_job

SEMITONE_MIN, SEMITONE_MAX = -12, 12
GAIN_MIN, GAIN_MAX = -60.0, 12.0
SAMPLE_RATE = 48_000
ROLES = ("voz1", "voz2", "coro", "instrumental", "outro")


def pitch_ratio(semitones: int | float) -> float:
    """Frequency ratio for a pitch shift in semitones."""
    return 2.0 ** (float(semitones) / 12.0)


@dataclass(frozen=True)
class Stem:
    path: Path
    role: str = "outro"
    gain_db: float = 0.0
    mute: bool = False
    solo: bool = False
    normalize: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", Path(self.path))
        object.__setattr__(self, "role", str(self.role or "outro"))
        object.__setattr__(self, "gain_db", float(self.gain_db))
        object.__setattr__(self, "mute", bool(self.mute))
        object.__setattr__(self, "solo", bool(self.solo))
        object.__setattr__(self, "normalize", bool(self.normalize))


def active_stems(stems: Iterable[Stem]) -> list[Stem]:
    """Apply mute/solo: any solo wins; otherwise every unmuted stem."""
    rows = list(stems)
    solos = [stem for stem in rows if stem.solo and not stem.mute]
    if solos:
        return solos
    return [stem for stem in rows if not stem.mute]


def validate(stems: Iterable[Stem], semitones: int = 0) -> list[Stem]:
    rows = list(stems)
    if not rows:
        raise ValueError("Adicione pelo menos uma faixa para mixar.")
    for stem in rows:
        if not stem.path.is_file():
            raise FileNotFoundError(f"Faixa não encontrada: {stem.path}")
        if not GAIN_MIN <= stem.gain_db <= GAIN_MAX:
            raise ValueError(
                f"Ganho fora da faixa ({stem.gain_db:g} dB). "
                f"Use {GAIN_MIN:g} a {GAIN_MAX:g} dB."
            )
    if not SEMITONE_MIN <= int(semitones) <= SEMITONE_MAX:
        raise ValueError(
            f"Tonalidade fora da faixa ({semitones}). "
            f"Use {SEMITONE_MIN} a {SEMITONE_MAX} semitons."
        )
    if not active_stems(rows):
        raise ValueError("Todas as faixas estão mudas ou em solo inválido.")
    return rows


def build_mix_command(
    ffmpeg: str | Path,
    stems: Iterable[Stem],
    output: str | Path,
    *,
    semitones: int = 0,
) -> list[str]:
    """Build the ffmpeg command for the resolved stems."""
    rows = active_stems(validate(stems, semitones))
    command: list[str] = [
        str(ffmpeg), "-y", "-hide_banner", "-loglevel", "error",
    ]
    for stem in rows:
        command.extend(["-i", str(stem.path)])

    graph: list[str] = []
    labels: list[str] = []
    for index, stem in enumerate(rows):
        chain = [
            f"[{index}:a]aresample={SAMPLE_RATE}",
            "aformat=sample_fmts=fltp:channel_layouts=stereo",
        ]
        if stem.normalize:
            chain.append("loudnorm=I=-16:TP=-1.5:LRA=11")
            chain.append(f"aresample={SAMPLE_RATE}")
        chain.append(f"volume={stem.gain_db:.2f}dB")
        label = f"[s{index}]"
        labels.append(label)
        graph.append(",".join(chain) + label)

    mix = (
        f"{''.join(labels)}amix=inputs={len(rows)}:"
        "normalize=0:dropout_transition=0"
    )
    if int(semitones):
        mix += f",rubberband=pitch={pitch_ratio(semitones):.6f}"
    mix += ",alimiter=limit=0.95[aout]"
    graph.append(mix)

    command.extend(["-filter_complex", ";".join(graph), "-map", "[aout]"])
    suffix = Path(output).suffix.lower()
    if suffix == ".mp3":
        command.extend(["-c:a", "libmp3lame", "-b:a", "320k"])
    else:
        command.extend(["-c:a", "pcm_s16le"])
    command.extend(["-ar", str(SAMPLE_RATE), "-ac", "2", str(output)])
    return command


def find_ffmpeg(explicit: str | Path | None = None) -> str:
    if explicit is not None and Path(explicit).is_file():
        return str(explicit)
    bundled = Path(__file__).resolve().parents[2] / "tools" / "ffmpeg.exe"
    if bundled.is_file():
        return str(bundled)
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise FileNotFoundError("ffmpeg não encontrado (tools/ffmpeg.exe ou PATH).")


def mix_stems(
    stems: Iterable[Stem],
    output: str | Path,
    *,
    semitones: int = 0,
    ffmpeg: str | Path | None = None,
    progress: Callable[[str], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> Path:
    """Render the mix to ``output`` (WAV or MP3) and return the path."""
    rows = validate(stems, semitones)
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    command = build_mix_command(find_ffmpeg(ffmpeg), rows, target, semitones=semitones)
    try:
        result = run_job(
            command,
            cancel_requested=cancel,
            on_output=progress,
        )
    except JobCancelled:
        target.unlink(missing_ok=True)
        raise
    if result.returncode != 0:
        target.unlink(missing_ok=True)
        detail = (result.output or "").strip()[-2000:]
        raise RuntimeError(detail or "ffmpeg falhou ao mixar as faixas.")
    if not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError("O ffmpeg não gerou o arquivo de mixagem.")
    return target


def stems_from_state(rows: Iterable[Mapping[str, object]]) -> list[Stem]:
    """Convert project/workspace rows to ``Stem`` objects."""
    result: list[Stem] = []
    for row in rows:
        try:
            result.append(
                Stem(
                    path=Path(str(row["file"])),
                    role=str(row.get("role") or "outro"),
                    gain_db=float(row.get("gain_db") or 0.0),
                    mute=bool(row.get("mute")),
                    solo=bool(row.get("solo")),
                    normalize=bool(row.get("normalize")),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return result
