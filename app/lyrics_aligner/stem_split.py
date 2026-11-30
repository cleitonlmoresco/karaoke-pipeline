"""Two-pass lead/backing vocal separation with UVR-MDX-NET Karaoke 2.

Pass 1 (full mix) -> Vocals + Instrumental
Pass 2 (Vocals)   -> Lead vocals + Backing vocals

The implementation runs the ``audio-separator`` CLI from the same Python
environment, keeps the model cache under the app data folder and never calls
Tk from the worker: callers hand progress/output through their own queues.
"""

from __future__ import annotations

import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .platform_paths import application_data_root
from .process_runner import JobCancelled, run_job

MODEL_FILENAME = "UVR_MDXNET_KARA_2.onnx"
_PROGRESS_RE = re.compile(r"(\d+)%\|[^\r\n]*(?:it/s|s/it)")


def estimate_split_seconds(duration: float, *, gpu: bool = False) -> float:
    """Conservative wall-clock estimate for the two passes."""
    factor = 1.2 if gpu else 3.6
    return max(30.0, max(0.0, float(duration)) * factor + 20.0)


@dataclass(frozen=True)
class SplitResult:
    lead: Path
    backing: Path
    instrumental: Path


def separator_executable() -> Path:
    candidate = Path(sys.executable).resolve().parent / "Scripts" / "audio-separator.exe"
    if candidate.is_file():
        return candidate
    found = shutil.which("audio-separator")
    if found:
        return Path(found)
    script = Path(sys.executable).resolve().parent / "Scripts" / "audio-separator"
    if script.is_file():
        return script
    raise FileNotFoundError(
        "audio-separator não encontrado. Instale com: "
        'python -m pip install "audio-separator[cpu]"'
    )


def model_cache_dir() -> Path:
    target = application_data_root() / "separator-models"
    target.mkdir(parents=True, exist_ok=True)
    return target


def _run_pass(
    audio: Path,
    output_dir: Path,
    *,
    progress: Callable[[str], None] | None,
    percent: Callable[[int], None] | None,
    base_percent: int,
    span_percent: int,
    cancel: Callable[[], bool] | None,
) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    command = [
        str(separator_executable()),
        str(audio),
        "-m", MODEL_FILENAME,
        "--output_dir", str(output_dir),
        "--output_format", "WAV",
        "--model_file_dir", str(model_cache_dir()),
    ]

    def on_line(line: str) -> None:
        if progress is not None:
            progress(line)
        if percent is None:
            return
        match = _PROGRESS_RE.search(line)
        if match:
            value = int(match.group(1))
            percent(
                max(
                    0,
                    min(
                        100,
                        base_percent
                        + int(round(value * span_percent / 100.0)),
                    ),
                )
            )

    if percent is not None:
        percent(base_percent)
    result = run_job(
        command,
        cancel_requested=cancel,
        on_output=on_line,
    )
    if result.returncode != 0:
        detail = (result.output or "").strip()[-2000:]
        raise RuntimeError(detail or "audio-separator falhou.")
    vocals = next(
        (path for path in output_dir.iterdir()
         if path.is_file() and "(Vocals)" in path.name),
        None,
    )
    instrumental = next(
        (path for path in output_dir.iterdir()
         if path.is_file() and "(Instrumental)" in path.name),
        None,
    )
    if vocals is None or instrumental is None:
        raise RuntimeError(
            "audio-separator não gerou os stems esperados (Vocals/Instrumental)."
        )
    return {"vocals": vocals, "instrumental": instrumental}


def separate_lead_backing(
    media: str | Path,
    output_dir: str | Path,
    *,
    progress: Callable[[str], None] | None = None,
    percent: Callable[[int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> SplitResult:
    """Run the two passes and publish the three canonical stems."""
    source = Path(media)
    if not source.is_file():
        raise FileNotFoundError(f"Mídia não encontrada: {source}")
    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="vilm-kara2-", dir=str(target.parent)))
    state = {"percent": 0}

    def emit_percent(value: int) -> None:
        """Monotonic: tqdm bars from both passes may arrive out of order."""
        clamped = max(state["percent"], min(100, int(value)))
        state["percent"] = clamped
        if percent is not None:
            percent(clamped)

    try:
        if progress:
            progress("Separando vocal e instrumental (passada 1/2)…")
        first = _run_pass(
            source, work / "pass1", progress=progress, percent=emit_percent,
            base_percent=0, span_percent=50, cancel=cancel,
        )
        if cancel and cancel():
            raise JobCancelled()
        if progress:
            progress("Separando voz principal e backing (passada 2/2)…")
        second = _run_pass(
            first["vocals"], work / "pass2", progress=progress,
            percent=emit_percent, base_percent=50, span_percent=50, cancel=cancel,
        )
        if cancel and cancel():
            raise JobCancelled()
        lead = target / "voz-principal.wav"
        backing = target / "backing-vocals.wav"
        instrumental = target / "instrumental.wav"
        shutil.copy2(second["vocals"], lead)
        shutil.copy2(second["instrumental"], backing)
        shutil.copy2(first["instrumental"], instrumental)
        emit_percent(100)
        return SplitResult(lead=lead, backing=backing, instrumental=instrumental)
    finally:
        shutil.rmtree(work, ignore_errors=True)
