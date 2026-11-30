"""KPIs operacionais dos lotes e publicacoes (P2)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .platform_paths import application_data_root


def load_metrics(filename: str = "batch_metrics.json",
                 path: str | Path | None = None) -> list[dict[str, Any]]:
    target = Path(path) if path is not None else application_data_root() / filename
    if not target.is_file():
        return []
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [entry for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []


def summarize_batches(entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Resume tempo, saidas, bytes, avisos e cache dos lotes registrados."""
    entries = load_metrics() if entries is None else entries
    batches = [e for e in entries if e.get("schema") == "vilm-batch-metrics/1"]
    items = [
        item
        for batch in batches
        for item in batch.get("items", [])
        if isinstance(item, dict) and item.get("status") == "ok"
    ]
    durations = [float(item.get("duration_s", 0) or 0) for item in items]
    cached = [item for item in items if int(item.get("cache_hits", 0) or 0) > 0]
    return {
        "batches": len(batches),
        "items": len(items),
        "avg_duration_s": round(sum(durations) / len(durations), 1) if durations else 0.0,
        "outputs": sum(int(item.get("outputs", 0) or 0) for item in items),
        "bytes": sum(int(item.get("bytes", 0) or 0) for item in items),
        "warnings": sum(int(item.get("warnings", 0) or 0) for item in items),
        "cache_hit_rate": round(100.0 * len(cached) / len(items), 1) if items else 0.0,
    }


def summarize_publish(entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    entries = load_metrics("publish_metrics.json") if entries is None else entries
    runs = [e for e in entries if e.get("schema") == "vilm-publish-metrics/1"]
    durations = [float(run.get("duration_s", 0) or 0) for run in runs]
    return {
        "runs": len(runs),
        "files": sum(int(run.get("files", 0) or 0) for run in runs),
        "bytes": sum(int(run.get("bytes", 0) or 0) for run in runs),
        "avg_duration_s": round(sum(durations) / len(durations), 1) if durations else 0.0,
    }
