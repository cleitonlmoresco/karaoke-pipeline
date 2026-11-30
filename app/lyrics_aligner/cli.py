from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import settings as settings_module
from .karaoke import (
    KaraokeStyle,
    render_karaoke_ass,
    stanza_boundaries_from_lyrics,
)
from .karaoke_jobs import load_profiles, run_project
from .profiles_api import profile_settings as profile_settings_by_name
from .scene import load_scene
from .audiofx import analyze, apply_audio_fx
from .media import waveform_peaks
from .pipeline import align_to_srt, demo_to_srt
from .publish import default_output_dir, publish
from .srt import parse_srt
from .subtitles import AssStyle


# Defaults atuais dos comandos.  Alem de serem a ultima camada de precedencia,
# servem para detectar flags explicitas quando o resolvedor e chamado fora de
# ``main`` (sem a marcacao feita a partir de argv).
_ALIGNMENT_DEFAULTS: dict[str, Any] = {
    "max_chars": 30,
    "auto_segment": False,
    "language": "auto",
    "model": "small",
    "no_separate": False,
    "partial_range": False,
    "lead_ms": 600,
    "offset_seconds": 0.0,
    "range_start": 0.0,
    "range_end": None,
    "timeline_anchor": False,
    "end_pad_ms": 500,
    "min_duration_ms": 500,
    "max_duration_ms": 10000,
    "min_gap_ms": 80,
}

_STYLE_DEFAULTS: dict[str, Any] = {
    "font": None,
    "font_size": None,
    "primary_color": None,
    "outline_color": None,
    "back_color": None,
    "outline": None,
    "shadow": None,
    "alignment": None,
    "margin_h": None,
    "margin_v": None,
    "bold": False,
}

_KARAOKE_DEFAULTS: dict[str, Any] = {
    "stanza_mode": "time",
    "lines_per_slide": 3,
    "lines_before": 1,
    "lines_after": 1,
    "entry_lead_ms": 200,
    "active_font_size": 0,
    "scroll_pause_seconds": 2.0,
    "transition": "fade",
    "transition_ms": 400,
    "smooth_fill": None,
}

_BURN_DEFAULTS: dict[str, Any] = {
    "preset": "medium",
    "crf": 18,
}


def _add_alignment_options(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--max-chars", type=int, default=_ALIGNMENT_DEFAULTS["max_chars"]
    )
    command.add_argument(
        "--auto-segment",
        action="store_true",
        default=_ALIGNMENT_DEFAULTS["auto_segment"],
    )
    command.add_argument(
        "--language",
        default=_ALIGNMENT_DEFAULTS["language"],
        help="dominant spoken language code/name, or 'auto' (default)",
    )
    command.add_argument("--model", default=_ALIGNMENT_DEFAULTS["model"])
    command.add_argument(
        "--no-separate",
        action="store_true",
        default=_ALIGNMENT_DEFAULTS["no_separate"],
    )
    command.add_argument(
        "--partial-range",
        action="store_true",
        default=_ALIGNMENT_DEFAULTS["partial_range"],
        help="locate and align only the lyric span heard in this audio range",
    )
    command.add_argument(
        "--lead-ms", type=int, default=_ALIGNMENT_DEFAULTS["lead_ms"]
    )
    command.add_argument(
        "--offset-seconds", type=float, default=_ALIGNMENT_DEFAULTS["offset_seconds"]
    )
    command.add_argument(
        "--range-start", type=float, default=_ALIGNMENT_DEFAULTS["range_start"]
    )
    command.add_argument("--range-end", type=float, default=_ALIGNMENT_DEFAULTS["range_end"])
    command.add_argument(
        "--timeline-anchor",
        action="store_true",
        default=_ALIGNMENT_DEFAULTS["timeline_anchor"],
    )
    command.add_argument(
        "--end-pad-ms", type=int, default=_ALIGNMENT_DEFAULTS["end_pad_ms"]
    )
    command.add_argument(
        "--min-duration-ms", type=int, default=_ALIGNMENT_DEFAULTS["min_duration_ms"]
    )
    command.add_argument(
        "--max-duration-ms", type=int, default=_ALIGNMENT_DEFAULTS["max_duration_ms"]
    )
    command.add_argument(
        "--min-gap-ms", type=int, default=_ALIGNMENT_DEFAULTS["min_gap_ms"]
    )
    command.add_argument("--debug-json", type=Path)


# chave resolvida -> flag da CLI.  Uma flag explicitamente presente vence o
# perfil; o perfil so preenche o que o chamador nao escolheu.
_ALIGNMENT_FLAGS: dict[str, str] = {
    "max_chars": "--max-chars",
    "auto_segment": "--auto-segment",
    "language": "--language",
    "model_name": "--model",
    "separate": "--no-separate",
    "partial_range": "--partial-range",
    "lead_ms": "--lead-ms",
    "offset_seconds": "--offset-seconds",
    "range_start_seconds": "--range-start",
    "range_end_seconds": "--range-end",
    "timeline_anchor": "--timeline-anchor",
    "end_pad_ms": "--end-pad-ms",
    "min_duration_ms": "--min-duration-ms",
    "max_duration_ms": "--max-duration-ms",
    "min_gap_ms": "--min-gap-ms",
}

_STYLE_FLAGS: dict[str, str] = {
    "font_name": "--font",
    "font_size": "--font-size",
    "primary_color": "--primary-color",
    "outline_color": "--outline-color",
    "back_color": "--back-color",
    "bold": "--bold",
    "outline": "--outline",
    "shadow": "--shadow",
    "alignment": "--alignment",
    "margin_h": "--margin-h",
    "margin_v": "--margin-v",
}

_KARAOKE_FLAGS: dict[str, str] = {
    "stanza_mode": "--stanza-mode",
    "lines_per_slide": "--lines-per-slide",
    "lines_before": "--lines-before",
    "lines_after": "--lines-after",
    "entry_lead_ms": "--entry-lead-ms",
    "active_font_size": "--active-font-size",
    "scroll_pause_seconds": "--scroll-pause-seconds",
    "transition": "--transition",
    "transition_ms": "--transition-ms",
    "smooth_fill": "--smooth-fill",
}

# Chaves que so podem vir do perfil (nao ha flag correspondente na CLI).
_PROFILE_ONLY_KEYS: tuple[str, ...] = ("active_color",)

# chave resolvida -> atributo do argparse, quando diferente da chave.
_ARG_ATTRS: dict[str, str] = {
    "font_name": "font",
    "model_name": "model",
}

# chave resolvida -> (secao do perfil, chave, conversor)
_PROFILE_KEY_SPECS: dict[str, tuple[str, str, Any]] = {
    # alinhamento
    "max_chars": ("alignment", "max_chars", int),
    "auto_segment": ("alignment", "mode", lambda value: str(value) != "manual"),
    "language": ("alignment", "language", str),
    "model_name": ("alignment", "model", str),
    "separate": ("alignment", "separate", bool),
    "lead_ms": ("alignment", "lead_ms", int),
    "offset_seconds": ("alignment", "offset_seconds", float),
    "range_start_seconds": ("alignment", "range_start", float),
    "range_end_seconds": (
        "alignment",
        "range_end",
        lambda value: None if value is None else float(value),
    ),
    "end_pad_ms": ("alignment", "end_pad_ms", int),
    "min_duration_ms": ("alignment", "min_duration_ms", int),
    "max_duration_ms": ("alignment", "max_duration_ms", int),
    "min_gap_ms": ("alignment", "min_gap_ms", int),
    # estilo / ASS (secao karaoke do perfil)
    "font_name": ("karaoke", "font_name", str),
    "font_size": ("karaoke", "font_size", int),
    "primary_color": ("karaoke", "normal_color", str),
    "active_color": ("karaoke", "active_color", str),
    "outline_color": ("karaoke", "outline_color", str),
    "back_color": ("karaoke", "back_color", str),
    "bold": ("karaoke", "bold", bool),
    "outline": ("karaoke", "outline", float),
    "shadow": ("karaoke", "shadow", float),
    "alignment": ("karaoke", "alignment", int),
    "margin_h": ("karaoke", "margin_h", int),
    "margin_v": ("karaoke", "margin_v", int),
    # karaoke
    "stanza_mode": ("karaoke", "stanza_mode", str),
    "lines_per_slide": ("karaoke", "lines_per_slide", int),
    "lines_before": ("karaoke", "lines_before", int),
    "lines_after": ("karaoke", "lines_after", int),
    "entry_lead_ms": ("karaoke", "entry_lead_ms", int),
    "active_font_size": ("karaoke", "active_font_size", int),
    "scroll_pause_seconds": ("karaoke", "scroll_pause_seconds", float),
    "transition": ("karaoke", "transition", str),
    "transition_ms": ("karaoke", "transition_ms", int),
    "smooth_fill": ("karaoke", "smooth_fill", bool),
    # saida
    "fps": ("output", "fps", int),
    # burn (publish)
    "preset": ("burn", "preset", str),
    "crf": ("burn", "crf", int),
}

_EXPLICIT_FLAGS_ATTR = "_cli_explicit_flags"
_MISSING = object()
_ALIASES: dict[str, str] = {"--no-smooth-fill": "--smooth-fill"}
_EXTRA_KEYS: tuple[str, ...] = (
    "partial_range",
    "timeline_anchor",
    "debug_json",
    "fps",
)


def _all_cli_flags() -> set[str]:
    flags = set(_ALIGNMENT_FLAGS.values()) | set(_STYLE_FLAGS.values())
    flags |= set(_KARAOKE_FLAGS.values())
    flags |= set(_ALIASES)
    flags.update(("--fps", "--profile", "--preset", "--crf"))
    return flags


def _mark_explicit_flags(args: argparse.Namespace, argv: list[str]) -> None:
    """Registra em ``args`` quais flags vieram da linha de comando.

    Alem das flags literais (inclusive ``--flag=valor``), reconhece as
    abreviacoes aceitas pelo argparse: um token ``--xxx`` que nao seja uma flag
    exata e seja prefixo de uma unica flag conhecida marca essa flag canonica.
    Prefixos ambiguos sao ignorados (o proprio argparse os rejeitaria).
    """
    known = _all_cli_flags()
    explicit: set[str] = set()
    for raw in {str(token) for token in argv}:
        if not raw.startswith("--"):
            continue
        name = raw.split("=", 1)[0]
        if name in known:
            explicit.add(name)
            continue
        matches = [flag for flag in known if flag.startswith(name)]
        if len(matches) == 1:
            explicit.add(matches[0])
    setattr(args, _EXPLICIT_FLAGS_ATTR, explicit)


def _default_for(args: argparse.Namespace, attr: str) -> Any:
    command = getattr(args, "command", None)
    if command in ("align", "publish"):
        value = _ALIGNMENT_DEFAULTS.get(attr, _STYLE_DEFAULTS.get(attr))
        return _BURN_DEFAULTS.get(attr, value) if command == "publish" else value
    if command == "karaoke":
        return _KARAOKE_DEFAULTS.get(attr, _STYLE_DEFAULTS.get(attr))
    for table in (_ALIGNMENT_DEFAULTS, _KARAOKE_DEFAULTS, _STYLE_DEFAULTS):
        if attr in table:
            return table[attr]
    return None


def _flag_explicit(args: argparse.Namespace, key: str, flag: str) -> bool:
    marked = getattr(args, _EXPLICIT_FLAGS_ATTR, None)
    if isinstance(marked, (set, frozenset, list, tuple)):
        return flag in marked or any(
            alias == flag and original in marked
            for original, alias in _ALIASES.items()
        )
    attr = _ARG_ATTRS.get(key, key)
    # ``--no-separate`` e a flag canonica de ``separate``; o namespace guarda o
    # valor invertido em ``no_separate`` (sem atributo ``separate``).
    if key == "separate" and getattr(args, "no_separate", False) is True:
        return True
    current = getattr(args, attr, _MISSING)
    return current is not _MISSING and current != _default_for(args, attr)


def _active_profile_name() -> str | None:
    """Perfil ativo: settings.json.profile, senao profiles.json.active."""
    try:
        name = settings_module.get_setting("profile", None)
    except (OSError, ValueError):
        name = None
    if isinstance(name, str) and name.strip():
        return name.strip()
    try:
        active = load_profiles().get("active")
    except (OSError, ValueError):
        active = None
    if isinstance(active, str) and active.strip():
        return active.strip()
    return None


def _resolve_profile_name(args: argparse.Namespace) -> tuple[str | None, bool]:
    """Retorna (nome do perfil, veio de --profile)."""
    explicit = getattr(args, "profile", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip(), True
    return _active_profile_name(), False


def resolve_profile_settings(
    args: argparse.Namespace, *, explicit_flags: dict[str, str]
) -> dict[str, Any]:
    """Resolver opcoes efetivas com precedencia uniforme.

    Ordem: (a) flag explicitamente presente na CLI; (b) ``--profile NOME``;
    (c) perfil ativo de settings.json (com fallback a profiles.json.active);
    (d) defaults atuais do comando.  Nenhum arquivo e gravado.
    """
    resolved: dict[str, Any] = {
        key: getattr(args, _ARG_ATTRS.get(key, key), None)
        for key in _PROFILE_KEY_SPECS
    }
    for key in _EXTRA_KEYS:
        if hasattr(args, key):
            resolved[key] = getattr(args, key)
    if hasattr(args, "no_separate"):
        resolved["separate"] = not args.no_separate
    if resolved.get("active_color") is None:
        resolved["active_color"] = resolved.get("primary_color")

    profile_name, explicit = _resolve_profile_name(args)
    resolved["_profile_name"] = profile_name
    if not profile_name:
        return resolved
    try:
        settings_data = profile_settings_by_name(profile_name)
    except ValueError:
        if explicit:
            raise
        print(
            f"AVISO: perfil ativo '{profile_name}' nao encontrado; "
            "usando os valores padrao do comando.",
            file=sys.stderr,
        )
        resolved["_profile_name"] = None
        return resolved

    sections: dict[str, Mapping[str, Any]] = {
        "alignment": settings_data.get("alignment") or {},
        "karaoke": settings_data.get("karaoke") or {},
        "output": settings_data.get("output") or {},
        "burn": settings_data.get("burn") or {},
    }
    keys = list(dict.fromkeys([*explicit_flags, *_PROFILE_ONLY_KEYS]))
    for key in keys:
        flag = explicit_flags.get(key)
        if flag and _flag_explicit(args, key, flag):
            continue
        spec = _PROFILE_KEY_SPECS.get(key)
        if spec is None:
            continue
        section, profile_key, convert = spec
        values = sections.get(section) or {}
        if profile_key not in values or values[profile_key] is None:
            continue
        try:
            resolved[key] = convert(values[profile_key])
        except (TypeError, ValueError):
            print(
                f"AVISO: valor invalido para {section}.{profile_key} no perfil "
                f"'{profile_name}'; mantenho o valor anterior.",
                file=sys.stderr,
            )
    return resolved


def _resolved_value(resolved: Mapping[str, Any], key: str, default: Any) -> Any:
    value = resolved.get(key)
    return default if value is None else value


def _alignment_kwargs(
    args: argparse.Namespace, argv: list[str] | None = None
) -> dict[str, Any]:
    """Kwargs de ``align_to_srt``, com perfil como base e CLI por cima."""
    # Sem argv nao ha como saber quais flags foram dadas: marcar uma lista vazia
    # apagaria o fallback de _flag_explicit e o estado ja resolvido em args.
    if argv is not None and not hasattr(args, _EXPLICIT_FLAGS_ATTR):
        _mark_explicit_flags(args, argv)
    resolved = resolve_profile_settings(args, explicit_flags=_ALIGNMENT_FLAGS)
    keys = (
        "max_chars",
        "auto_segment",
        "language",
        "separate",
        "partial_range",
        "model_name",
        "lead_ms",
        "offset_seconds",
        "range_start_seconds",
        "range_end_seconds",
        "timeline_anchor",
        "end_pad_ms",
        "min_duration_ms",
        "max_duration_ms",
        "min_gap_ms",
    )
    kwargs = {key: resolved[key] for key in keys}
    kwargs["debug_json"] = resolved.get("debug_json")
    return kwargs


def _add_ass_style_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--font", help="font family for ASS and burned lyrics")
    command.add_argument("--font-size", type=int, help="font size at 1080p")
    command.add_argument("--primary-color", help="text color as #RRGGBB")
    command.add_argument("--outline-color", help="outline color as #RRGGBB")
    command.add_argument("--back-color", help="shadow color as #RRGGBB or #RRGGBBAA")
    command.add_argument("--outline", type=float, help="outline thickness")
    command.add_argument("--shadow", type=float, help="shadow offset")
    command.add_argument(
        "--alignment",
        type=int,
        choices=range(1, 10),
        help="ASS numpad alignment (2 = bottom center)",
    )
    command.add_argument("--margin-h", type=int, help="left/right margin")
    command.add_argument("--margin-v", type=int, help="vertical margin")
    command.add_argument("--bold", action="store_true")


def _fps_arg(value: str) -> int:
    """``argparse`` converter for ``--fps``: inteiro em 1..120 (default: perfil)."""
    try:
        fps = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            f"FPS invalido: {value!r}. Use um inteiro entre 1 e 120."
        ) from exc
    if not 1 <= fps <= 120:
        raise argparse.ArgumentTypeError(
            f"FPS deve estar entre 1 e 120 (recebido: {fps})."
        )
    return fps


def _add_fps_option(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--fps",
        type=_fps_arg,
        default=None,
        help="output frames per second, 1-120 (default: profile/settings, 30)",
    )


def _settings_fps(args: argparse.Namespace, fallback: int = 30) -> int:
    """FPS efetivo: a CLI quando informada, senao o do perfil ativo/settings."""
    if getattr(args, "fps", None) is not None:
        return int(args.fps)
    profile_name, _ = _resolve_profile_name(args)
    if profile_name:
        try:
            return int(
                profile_settings_by_name(profile_name).get("output", {}).get("fps", fallback)
            )
        except (ValueError, TypeError, KeyError):
            pass
    return fallback


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lyrics-aligner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    waveform = subparsers.add_parser("waveform")
    waveform.add_argument("media", type=Path)
    waveform.add_argument("--bins", type=int, default=850)

    profiles_command = subparsers.add_parser(
        "profiles", help="list saved karaoke profiles (pre-sets)"
    )
    profiles_command.add_argument(
        "name", nargs="?", help="show the full JSON of one profile"
    )

    kpis_command = subparsers.add_parser(
        "kpis", help="show batch and publish KPIs collected by the desktop app"
    )
    kpis_command.add_argument("--json", action="store_true",
                              help="print the raw JSON")

    audio_command = subparsers.add_parser(
        "audio", help="audio tools: instrumental, voice volume, denoise, enhance"
    )
    audio_command.add_argument("media", type=Path)
    audio_command.add_argument("-o", "--output", type=Path, required=True)
    audio_command.add_argument("--work", type=Path)
    audio_command.add_argument("--mode", choices=("mix", "instrumental", "voice"),
                               default="mix")
    audio_command.add_argument("--voice-gain", type=float, default=1.0)
    audio_command.add_argument("--music-gain", type=float, default=1.0)
    audio_command.add_argument("--denoise", type=float, default=0.0)
    audio_command.add_argument("--enhance", choices=("voz", "musica"))
    audio_command.add_argument("--normalize", action="store_true")
    audio_command.add_argument("--analyze", action="store_true",
                               help="only print audio metrics")
    audio_command.add_argument(
        "--lufs", type=float, default=-16.0,
        help="target loudness (LUFS) for --normalize/--enhance (default: -16.0)",
    )

    make_command = subparsers.add_parser(
        "make", help="generate a full karaoke MP4 using a saved profile"
    )
    make_command.add_argument("media", type=Path)
    make_command.add_argument("lyrics", type=Path)
    make_command.add_argument("-o", "--output", type=Path, required=True)
    make_command.add_argument("--profile", required=True, help="profile name")
    make_command.add_argument("--playback", type=Path)
    make_command.add_argument("--title-image", type=Path)
    make_command.add_argument("--logo", type=Path)
    make_command.add_argument("--background", type=Path)
    make_command.add_argument("--work", type=Path, help="work directory (default: beside output)")
    make_command.add_argument(
        "--srt", type=Path,
        help="SRT editado (Editor de cues) usado no lugar do alinhamento",
    )
    make_command.add_argument("--realign", action="store_true")
    make_command.add_argument("--scene", type=Path, help="JSON scene with image/text layers")
    make_command.add_argument("--transition", choices=("fade", "dissolve", "wipeleft",
                                                       "slideright", "smoothup"),
                              help="xfade transition between intro/karaoke/logo")
    make_command.add_argument("--transition-duration", type=float, default=0.4)
    make_command.add_argument("--make-playback", action="store_true",
                              help="derive instrumental playback with Demucs")
    make_command.add_argument("--no-cache", action="store_true",
                              help="ignore the render cache and rebuild everything")
    _add_fps_option(make_command)

    for name in ("align", "demo"):
        command = subparsers.add_parser(name)
        command.add_argument("audio", type=Path)
        command.add_argument("lyrics", type=Path)
        command.add_argument("-o", "--output", type=Path, required=True)
        if name == "demo":
            command.add_argument("--max-chars", type=int, default=30)

    align = subparsers.choices["align"]
    _add_alignment_options(align)
    align.add_argument(
        "--profile",
        help="apply the alignment settings of a saved karaoke profile",
    )
    align.add_argument(
        "--work-dir",
        type=Path,
        help="caller-owned temporary directory (removed by the caller)",
    )

    publish_command = subparsers.add_parser(
        "publish",
        help="align lyrics and create an editor-ready SRT/ASS package",
    )
    publish_command.add_argument("media", type=Path)
    publish_command.add_argument("lyrics", type=Path)
    publish_command.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        help="package folder (default: <media>_lyrics beside the source)",
    )
    publish_command.add_argument(
        "--profile",
        help="aplicar as configuracoes de um perfil salvo (default: perfil ativo)",
    )
    _add_alignment_options(publish_command)
    publish_command.add_argument("--title", help="title stored in the ASS and manifest")
    _add_ass_style_options(publish_command)
    publish_command.add_argument(
        "--burn",
        action="store_true",
        help="also render video_with_lyrics.mp4 with FFmpeg",
    )
    publish_command.add_argument(
        "--ffmpeg",
        type=Path,
        help="FFmpeg executable path (auto-detected when omitted)",
    )
    publish_command.add_argument(
        "--preset",
        default="medium",
        choices=(
            "ultrafast",
            "superfast",
            "veryfast",
            "faster",
            "fast",
            "medium",
            "slow",
            "slower",
            "veryslow",
        ),
        help="x264 preset used by --burn (default: medium)",
    )
    publish_command.add_argument(
        "--crf",
        type=int,
        default=18,
        help="x264 quality from 0 (best) to 51 (smallest), default: 18",
    )
    _add_fps_option(publish_command)

    karaoke_command = subparsers.add_parser(
        "karaoke",
        help="render a progressive karaoke ASS from an SRT and the source lyrics",
    )
    karaoke_command.add_argument("srt", type=Path, help="aligned lyrics SRT")
    karaoke_command.add_argument("lyrics", type=Path, help="original lyrics (with blank-line stanzas)")
    karaoke_command.add_argument("-o", "--output", type=Path, required=True)
    karaoke_command.add_argument(
        "--profile",
        help="aplicar um perfil salvo (default: perfil ativo de settings.json)",
    )
    karaoke_command.add_argument(
        "--stanza-mode",
        choices=("time", "stanzas"),
        default=_KARAOKE_DEFAULTS["stanza_mode"],
        help=(
            "time: verses up to 6 s apart share a slide; "
            "stanzas: blank lines in the lyrics split stanzas (6 s still applies)"
        ),
    )
    karaoke_command.add_argument(
        "--lines-per-slide", type=int, default=_KARAOKE_DEFAULTS["lines_per_slide"]
    )
    karaoke_command.add_argument(
        "--lines-before", type=int, default=_KARAOKE_DEFAULTS["lines_before"]
    )
    karaoke_command.add_argument(
        "--lines-after", type=int, default=_KARAOKE_DEFAULTS["lines_after"]
    )
    karaoke_command.add_argument(
        "--entry-lead-ms", type=int, default=_KARAOKE_DEFAULTS["entry_lead_ms"]
    )
    karaoke_command.add_argument(
        "--active-font-size", type=int, default=_KARAOKE_DEFAULTS["active_font_size"]
    )
    karaoke_command.add_argument(
        "--scroll-pause-seconds",
        type=float,
        default=_KARAOKE_DEFAULTS["scroll_pause_seconds"],
    )
    karaoke_command.add_argument(
        "--transition",
        default=_KARAOKE_DEFAULTS["transition"],
        choices=("none", "scroll", "fade", "up", "down"),
    )
    karaoke_command.add_argument(
        "--transition-ms", type=int, default=_KARAOKE_DEFAULTS["transition_ms"]
    )
    karaoke_command.add_argument(
        "--smooth-fill/--no-smooth-fill",
        action=argparse.BooleanOptionalAction,
        dest="smooth_fill",
        default=_KARAOKE_DEFAULTS["smooth_fill"],
        help="preenchimento gradual da silaba ativa (default: perfil)",
    )
    _add_ass_style_options(karaoke_command)
    return parser


def _ass_style(
    args: argparse.Namespace, resolved: Mapping[str, Any] | None = None
) -> AssStyle:
    """Estilo ASS efetivo; ``resolved`` (quando dado) vem do resolvedor."""
    values = resolved or {}
    defaults = AssStyle()

    def pick(key: str, attr: str, fallback: Any) -> Any:
        return _resolved_value(values, key, getattr(args, attr, fallback))

    return AssStyle(
        font_name=pick("font_name", "font", defaults.font_name),
        font_size=pick("font_size", "font_size", defaults.font_size),
        primary_color=pick("primary_color", "primary_color", defaults.primary_color),
        outline_color=pick("outline_color", "outline_color", defaults.outline_color),
        back_color=pick("back_color", "back_color", defaults.back_color),
        bold=pick("bold", "bold", defaults.bold),
        outline=pick("outline", "outline", defaults.outline),
        shadow=pick("shadow", "shadow", defaults.shadow),
        alignment=pick("alignment", "alignment", defaults.alignment),
        margin_l=pick("margin_h", "margin_h", defaults.margin_l),
        margin_r=pick("margin_h", "margin_h", defaults.margin_r),
        margin_v=pick("margin_v", "margin_v", defaults.margin_v),
    )


def _run_publish(args: argparse.Namespace, argv: list[str] | None = None) -> int:
    if argv is not None:
        _mark_explicit_flags(args, argv)
    flags = {
        **_ALIGNMENT_FLAGS,
        **_STYLE_FLAGS,
        "fps": "--fps",
        "preset": "--preset",
        "crf": "--crf",
    }
    resolved = resolve_profile_settings(args, explicit_flags=flags)
    lyrics_text = args.lyrics.read_text(encoding="utf-8-sig")
    output_dir = args.output_dir or default_output_dir(args.media)
    messages: list[str] = []
    result = publish(
        args.media,
        lyrics_text,
        output_dir,
        lyrics_path=args.lyrics,
        title=args.title,
        style=_ass_style(args, resolved),
        burn=args.burn,
        ffmpeg=args.ffmpeg,
        preset=_resolved_value(resolved, "preset", args.preset),
        crf=_resolved_value(resolved, "crf", args.crf),
        fps=resolved.get("fps"),
        align_options={
            **_alignment_kwargs(args, argv),
            "messages": messages,
        },
        progress=lambda message: print(message, flush=True),
    )
    for message in messages:
        print(f"Note: {message}")
    print(f"Aligned {len(result.cues)} cues.")
    print(f"  SRT: {result.srt_path}")
    print(f"  ASS: {result.ass_path}")
    print(f"  Manifest: {result.manifest_path}")
    if result.video_path is not None:
        print(f"  Video: {result.video_path}")
    return 0


def _run_karaoke(args: argparse.Namespace, argv: list[str] | None = None) -> int:
    if argv is not None:
        _mark_explicit_flags(args, argv)
    resolved = resolve_profile_settings(
        args, explicit_flags={**_STYLE_FLAGS, **_KARAOKE_FLAGS}
    )
    cues = parse_srt(args.srt.read_text(encoding="utf-8-sig"))
    if not cues:
        raise ValueError("O SRT não contém legendas.")
    lyrics_text = args.lyrics.read_text(encoding="utf-8-sig")

    base = _ass_style(args)
    stanza_mode = _resolved_value(resolved, "stanza_mode", args.stanza_mode)
    boundaries = (
        stanza_boundaries_from_lyrics(lyrics_text, cues)
        if stanza_mode == "stanzas"
        else frozenset()
    )
    style = KaraokeStyle(
        font_name=_resolved_value(resolved, "font_name", base.font_name),
        font_size=_resolved_value(resolved, "font_size", base.font_size),
        normal_color=_resolved_value(resolved, "primary_color", base.primary_color),
        active_color=_resolved_value(resolved, "active_color", base.primary_color),
        outline_color=_resolved_value(resolved, "outline_color", base.outline_color),
        back_color=_resolved_value(resolved, "back_color", base.back_color),
        bold=_resolved_value(resolved, "bold", base.bold),
        outline=_resolved_value(resolved, "outline", base.outline),
        shadow=_resolved_value(resolved, "shadow", base.shadow),
        alignment=_resolved_value(resolved, "alignment", base.alignment),
        margin_l=_resolved_value(resolved, "margin_h", base.margin_l),
        margin_r=_resolved_value(resolved, "margin_h", base.margin_r),
        margin_v=_resolved_value(resolved, "margin_v", base.margin_v),
        lines_per_slide=_resolved_value(
            resolved, "lines_per_slide", args.lines_per_slide
        ),
        lines_before=_resolved_value(resolved, "lines_before", args.lines_before),
        lines_after=_resolved_value(resolved, "lines_after", args.lines_after),
        entry_lead_ms=_resolved_value(
            resolved, "entry_lead_ms", args.entry_lead_ms
        ),
        active_font_size=_resolved_value(
            resolved, "active_font_size", args.active_font_size
        ),
        scroll_pause_seconds=_resolved_value(
            resolved, "scroll_pause_seconds", args.scroll_pause_seconds
        ),
        transition=_resolved_value(resolved, "transition", args.transition),
        transition_ms=_resolved_value(resolved, "transition_ms", args.transition_ms),
        smooth_fill=_resolved_value(
            resolved,
            "smooth_fill",
            True if getattr(args, "smooth_fill", None) is None else args.smooth_fill,
        ),
        stanza_boundaries=boundaries,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        render_karaoke_ass(cues, title=args.srt.stem, style=style),
        encoding="utf-8",
    )
    profile_name = resolved.get("_profile_name")
    if profile_name:
        display = (
            (load_profiles().get("profiles", {}).get(profile_name) or {}).get("name")
            or profile_name
        )
        print(f"Perfil: {display}")
    print(f"Karaoke ASS: {args.output}")
    print(f"Modo de estrofes: {stanza_mode} ({len(boundaries)} quebra(s))")
    return 0


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(effective_argv)
    _mark_explicit_flags(args, effective_argv)
    try:
        if args.command == "karaoke":
            return _run_karaoke(args, effective_argv)
        if args.command == "audio":
            if args.analyze:
                print(json.dumps(analyze(args.media), ensure_ascii=False, indent=2))
                return 0
            work = args.work or (args.output.parent / "trabalho" / "audio")
            fx: dict[str, Any] = {
                "voice_gain": args.voice_gain,
                "music_gain": args.music_gain,
                "instrumental": args.mode == "instrumental",
                "lufs": args.lufs,
            }
            if args.denoise > 0:
                fx["denoise"] = args.denoise
            if args.enhance:
                fx["enhance"] = True
                fx["enhance_preset"] = args.enhance
            if args.normalize:
                fx["normalize"] = True
            result = apply_audio_fx(args.media, args.output, fx, work,
                                    progress=lambda m: print(m, flush=True))
            print(json.dumps({"output": str(result), "analysis": analyze(result)},
                             ensure_ascii=False, indent=2))
            return 0
        if args.command == "kpis":
            from .kpi import summarize_batches, summarize_publish

            payload = {
                "batches": summarize_batches(),
                "publish": summarize_publish(),
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                for group, values in payload.items():
                    print(group)
                    for key, value in values.items():
                        print(f"  {key}: {value}")
            return 0
        if args.command == "make":
            work = args.work or (args.output.parent / "trabalho" / "cli")
            scene = load_scene(args.scene) if args.scene else None
            report = run_project(
                media=args.media, lyrics_path=args.lyrics, output=args.output,
                work=work, profile_name=args.profile, playback=args.playback,
                title_image=args.title_image, logo_image=args.logo,
                background_image=args.background,
                progress=lambda message: print(message, flush=True),
                reuse_alignment=not args.realign,
                transition=args.transition,
                transition_duration=args.transition_duration,
                make_playback_from_media=args.make_playback,
                fps=args.fps,
                srt_override=args.srt,
                scene=scene,
                reuse_cache=not args.no_cache,
            )
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        if args.command == "profiles":
            payload = load_profiles()
            if args.name:
                profile = payload.get("profiles", {}).get(args.name)
                if profile is None:
                    raise ValueError(f"Perfil '{args.name}' nao encontrado.")
                print(json.dumps(profile, ensure_ascii=False, indent=2))
                return 0
            print("Perfis de karaoke (pre-sets):")
            for name, profile in payload.get("profiles", {}).items():
                marker = " *" if name == payload.get("active") else ""
                print(f"  {name}{marker} - {profile.get('name', name)}")
                print(f"      {profile.get('description', '')}")
            return 0
        if args.command == "waveform":
            duration, peaks = waveform_peaks(args.media, bins=args.bins)
            print(json.dumps({"duration": duration, "peaks": peaks}, separators=(",", ":")))
            return 0
        if args.command == "publish":
            return _run_publish(args, effective_argv)
        lyrics_text = args.lyrics.read_text(encoding="utf-8-sig")
        messages: list[str] = []
        if args.command == "demo":
            cues = demo_to_srt(
                args.audio,
                lyrics_text,
                args.output,
                max_chars=args.max_chars,
            )
        else:
            cues = align_to_srt(
                args.audio,
                lyrics_text,
                args.output,
                **_alignment_kwargs(args, effective_argv),
                messages=messages,
                progress=lambda message: print(message, flush=True),
                work_dir=args.work_dir,
            )
            for message in messages:
                print(f"Note: {message}")
    except Exception as exc:
        print(f"lyrics-aligner: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {len(cues)} cues to {args.output}")
    return 0