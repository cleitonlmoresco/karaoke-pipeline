"""Ferramentas de audio extraidas de ``desktop.py`` (F3-I3).

O modulo e dono dos widgets de audio e do job de audio.  Todas as dependencias
de outros blocos passam pela fachada ``app`` (``selected_batch_item``,
``media_path``, ``project_root_for``, ``set_status``, ``emit``, ``busy_any`` e
``production_busy``): nenhum widget alheio e acessado diretamente.

A traducao e aplicada na criacao com ``t()`` + ``mark()`` e reaplicada por
``refresh_language()``, registrada como hook global via WeakSet (o mesmo padrao dos
demais modulos de aba).  O modulo nunca altera o idioma global e nunca grava
preferencias.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import weakref
from pathlib import Path
from tkinter import (
    END, BOTH, LEFT, RIGHT, X, Y, BooleanVar, StringVar, Text,
    filedialog, messagebox,
)
from tkinter import ttk
from weakref import WeakSet

from .audio_mix import ROLES, Stem, mix_stems
from .i18n import mark, on_language_changed, t
from .media import media_duration
from .process_runner import JobCancelled, console_python, run_job
from .project import read_project_meta, update_project_meta
from .stem_split import estimate_split_seconds, separate_lead_backing

APP_NAME = "Vilm Lyrics Aligner"
# Raiz de ``app``: fica um nivel acima de lyrics_aligner, como em desktop.py.
VILM_APP_PATH = Path(__file__).resolve().parents[2] / "app"

_MIX_ROLE_KEYS = {
    "voz1": "mix_role_voz1",
    "voz2": "mix_role_voz2",
    "coro": "mix_role_coro",
    "instrumental": "mix_role_instrumental",
    "outro": "mix_role_outro",
}
_MIX_AUDIO_EXTS = {
    ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma",
}


def _infer_mix_role(path: Path) -> str:
    name = path.stem.casefold()
    if "voz2" in name or "voz 2" in name or "2ª voz" in name or "2a voz" in name:
        return "voz2"
    if "voz1" in name or "voz 1" in name or "1ª voz" in name or "1a voz" in name:
        return "voz1"
    if "coro" in name or "backing" in name or "back" in name or "harmonia" in name:
        return "coro"
    if "instrumental" in name or "playback" in name or "base" in name:
        return "instrumental"
    # "voz-principal", "lead vocal", "vocal principal" e "voz" generico.
    if "principal" in name or "lead" in name or "voz" in name or "vocal" in name:
        return "voz1"
    return "outro"


def _ui_scale(widget):
    """Provider opcional no root da janela; ``None`` = escala neutra."""
    try:
        return getattr(widget.winfo_toplevel(), "ui_scale", None)
    except Exception:
        return None


def _scaled_font(widget, family, size, *styles):
    """Fonte escalada pelo provider, ou a fonte original se ele nao existir."""
    provider = _ui_scale(widget)
    font_fn = getattr(provider, "font", None)
    if callable(font_fn):
        try:
            return tuple(font_fn(family, size, *styles))
        except Exception:
            pass
    return (family, size, *styles)


def _job_python() -> str:
    """Interprete de console usado pelo job de audio (nunca pythonw)."""
    return str(console_python(sys.executable))


def _audio_defaults() -> dict[str, object]:
    """Defaults de audio em codigo: NUNCA gravados em profiles.json."""
    return {
        "denoise": 8,
        "voice_gain": 1.6,
        "music_gain": 1.0,
        "lufs": -16.0,
        "enhance_preset": "voz",
        "normalize": True,
    }


class AudioTab:
    """Secao de audio da aba de producao (Karaoke)."""

    def __init__(self, app, parent) -> None:
        self.app = app
        self.parent = parent
        self.audio_worker: threading.Thread | None = None
        self.audio_cancel_event = threading.Event()
        self._audio_pending_playback: Path | None = None
        self._audio_pending_output: Path | None = None
        self._audio_pending_scan = False
        self._mix_split_source: Path | None = None
        self._mix_preview_file: Path | None = None
        self._mix_preview_cancel = threading.Event()
        self.mix_rows: list[dict] = []
        self.mix_worker: threading.Thread | None = None
        self.mix_cancel_event = threading.Event()
        self.split_worker: threading.Thread | None = None
        self.split_cancel_event = threading.Event()
        self._mix_selected: int | None = None
        self._language_widgets: list[tuple[object, str]] = []
        self.build(parent)
        _AUDIO_TABS.add(self)

    # ---- construcao -----------------------------------------------------
    def _register_text(self, widget, key: str):
        """Cria/marca um rotulo traduzivel e o guarda para refresh_language."""
        mark(widget, key)
        self._language_widgets.append((widget, key))
        return widget

    def _label(self, parent, key: str, **kwargs):
        return self._register_text(ttk.Label(parent, text=t(key), **kwargs), key)

    def _button(self, parent, key: str, command, **kwargs):
        return self._register_text(ttk.Button(parent, text=t(key), command=command, **kwargs), key)

    def build(self, parent) -> None:
        """Monta o LabelFrame de audio dentro do parent fornecido por DesktopApp."""
        audio_frame = ttk.LabelFrame(parent, text=t("audio_prep_title"), padding=8)
        self._register_text(audio_frame, "audio_prep_title")
        self.audio_frame = audio_frame
        audio_frame.pack(fill=X, pady=(10, 0))

        arow = ttk.Frame(audio_frame)
        arow.pack(fill=X)
        self.audio_media_label = self._label(arow, "audio_media_label")
        self.audio_media_label.pack(side=LEFT)
        self.audio_media = StringVar()
        ttk.Entry(arow, textvariable=self.audio_media, width=70).pack(side=LEFT, padx=4)
        self._button(arow, "use_selected", self._audio_use_selected).pack(side=LEFT)
        self._button(arow, "analyze_button", self._audio_analyze).pack(
            side=LEFT, padx=(8, 0))

        arow2 = ttk.Frame(audio_frame)
        arow2.pack(fill=X, pady=(6, 0))
        self._button(arow2, "instrumental_button", self._audio_instrumental).pack(side=LEFT)
        self._button(arow2, "split_voices_button", self._mix_split).pack(
            side=LEFT, padx=4)
        self._button(arow2, "reduce_noise", self._audio_denoise).pack(side=LEFT, padx=4)
        self._button(arow2, "normalize_enhance", self._audio_enhance).pack(side=LEFT)
        self._register_text(
            ttk.Label(arow2, text=t("audio_prep_hint")), "audio_prep_hint"
        ).pack(side=LEFT, padx=(14, 0))
        voices_hint = ttk.Label(
            audio_frame, text=t("audio_prep_voices_hint"),
            wraplength=900, justify="left",
        )
        self._register_text(voices_hint, "audio_prep_voices_hint")
        voices_hint.pack(anchor="w", pady=(4, 0))

        # Campos editaveis: valores padrao ficam em _audio_defaults() e nunca
        # sao gravados em profiles.json.
        defaults_audio = _audio_defaults()
        arow3 = ttk.Frame(audio_frame)
        arow3.pack(fill=X, pady=(6, 0))
        # Ganhos de voz/musica continuam existindo apenas como defaults das
        # ferramentas antigas; o ajuste por faixa agora e na mixagem abaixo.
        self.audio_voice_gain_var = StringVar(
            value=str(defaults_audio["voice_gain"]))
        self.audio_music_gain_var = StringVar(
            value=str(defaults_audio["music_gain"]))
        fields = (
            ("audio_denoise", "audio_denoise_var", "denoise", 6),
            ("audio_lufs", "audio_lufs_var", "lufs", 7),
        )
        for key, attr, default_key, width in fields:
            label = self._label(arow3, key)
            label.pack(side=LEFT)
            setattr(self, key + "_label", label)
            setattr(self, attr, StringVar(value=str(defaults_audio[default_key])))
            ttk.Entry(arow3, textvariable=getattr(self, attr), width=width).pack(
                side=LEFT, padx=(4, 12))

        self.audio_enhance_preset_label = self._label(arow3, "audio_enhance_preset")
        self.audio_enhance_preset_label.pack(side=LEFT)
        self.audio_enhance_preset_var = StringVar(
            value=str(defaults_audio["enhance_preset"]))
        ttk.Combobox(arow3, state="readonly", width=8,
                     textvariable=self.audio_enhance_preset_var,
                     values=["voz", "musica"]).pack(side=LEFT, padx=4)
        self.audio_normalize_var = BooleanVar(value=bool(defaults_audio["normalize"]))
        self.audio_normalize_label = self._register_text(
            ttk.Checkbutton(arow3, text=t("audio_normalize"),
                            variable=self.audio_normalize_var),
            "audio_normalize",
        )
        self.audio_normalize_label.pack(side=LEFT, padx=(12, 0))

        # Botao de cancelamento e progresso aparecem somente durante um job.
        self.audio_cancel_button = self._button(
            arow2, "cancel", self._audio_cancel)
        self.audio_progress = ttk.Progressbar(audio_frame, mode="indeterminate")
        self.audio_log = Text(
            audio_frame, height=4, wrap="word",
            font=_scaled_font(audio_frame, "Consolas", 9),
        )
        self.audio_log.pack(fill=X, pady=(6, 0))
        self._build_mix(parent)
        self._register_scale()

    # ---- mixagem multipista --------------------------------------------
    def _build_mix(self, parent) -> None:
        frame = ttk.LabelFrame(parent, text=t("mix_group"))
        self._register_text(frame, "mix_group")
        self.mix_frame = frame
        frame.pack(fill=X, pady=(10, 0))

        table = ttk.Frame(frame)
        table.pack(fill=X)
        columns = ("file", "role", "gain", "mute", "solo", "norm")
        headings = {
            "file": "mix_file", "role": "mix_role", "gain": "mix_gain",
            "mute": "mix_mute", "solo": "mix_solo", "norm": "mix_normalize",
        }
        widths = {"file": 280, "role": 130, "gain": 70,
                  "mute": 48, "solo": 48, "norm": 78}
        self.mix_tree = ttk.Treeview(
            table, columns=columns, show="headings", height=6,
            selectmode="browse",
        )
        for column in columns:
            self.mix_tree.heading(column, text=t(headings[column]))
            self.mix_tree.column(column, width=widths[column], anchor="w")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.mix_tree.yview)
        self.mix_tree.configure(yscrollcommand=scroll.set)
        self.mix_tree.pack(side=LEFT, fill=BOTH, expand=True)
        scroll.pack(side=RIGHT, fill=Y)
        self.mix_tree.bind("<<TreeviewSelect>>", self._mix_on_select)
        self.mix_tree.bind("<Double-1>", self._mix_double_click)

        edit = ttk.Frame(frame)
        edit.pack(fill=X, pady=(6, 0))
        self.mix_role_label = self._label(edit, "mix_role")
        self.mix_role_label.pack(side=LEFT)
        self.mix_role_var = StringVar(value=self._mix_role_display("outro"))
        self.mix_role_box = ttk.Combobox(
            edit, state="readonly", width=18, textvariable=self.mix_role_var,
            values=[self._mix_role_display(role) for role in ROLES],
        )
        self.mix_role_box.pack(side=LEFT, padx=4)
        self.mix_gain_label = self._label(edit, "mix_gain")
        self.mix_gain_label.pack(side=LEFT, padx=(10, 0))
        self.mix_gain_var = StringVar(value="0.0")
        ttk.Entry(edit, textvariable=self.mix_gain_var, width=6).pack(
            side=LEFT, padx=4)
        self.mix_mute_var = BooleanVar(value=False)
        self.mix_solo_var = BooleanVar(value=False)
        self.mix_normalize_var = BooleanVar(value=False)
        for key, var in (
            ("mix_mute", self.mix_mute_var),
            ("mix_solo", self.mix_solo_var),
            ("mix_normalize", self.mix_normalize_var),
        ):
            self._register_text(
                ttk.Checkbutton(edit, text=t(key), variable=var), key
            ).pack(side=LEFT, padx=(8, 0))
        self._button(edit, "mix_apply", self._mix_apply).pack(side=LEFT, padx=(10, 0))
        self._button(
            edit, "mix_gain_minus", lambda: self._mix_nudge(-0.5)
        ).pack(side=LEFT, padx=(6, 0))
        self._button(
            edit, "mix_gain_plus", lambda: self._mix_nudge(0.5)
        ).pack(side=LEFT, padx=(2, 0))

        actions = ttk.Frame(frame)
        actions.pack(fill=X, pady=(6, 0))
        self._button(actions, "mix_add", self._mix_add).pack(side=LEFT)
        self._button(actions, "mix_detect", self._mix_detect).pack(side=LEFT, padx=4)
        self._button(actions, "mix_remove", self._mix_remove).pack(side=LEFT)
        self._button(actions, "mix_save", self._mix_save).pack(side=LEFT, padx=(12, 0))
        self.mix_export_button = self._button(
            actions, "mix_export", self._mix_export
        )
        self.mix_export_button.pack(side=LEFT, padx=(12, 0))
        self.mix_split_button = self._button(
            actions, "mix_split", self._mix_split
        )
        self.mix_split_button.pack(side=LEFT, padx=(12, 0))
        self.mix_cancel_button = self._button(
            actions, "mix_cancel", self._mix_cancel
        )

        tone = ttk.Frame(frame)
        tone.pack(fill=X, pady=(6, 0))
        self.mix_pitch_label = self._label(tone, "mix_pitch")
        self.mix_pitch_label.pack(side=LEFT)
        self.mix_pitch_var = StringVar(value="0")
        ttk.Spinbox(
            tone, from_=-12, to=12, increment=1, width=5,
            textvariable=self.mix_pitch_var,
        ).pack(side=LEFT, padx=4)
        self.mix_format_label = self._label(tone, "mix_format")
        self.mix_format_label.pack(side=LEFT, padx=(14, 0))
        self.mix_format_var = StringVar(value="wav")
        ttk.Combobox(
            tone, state="readonly", width=6, values=("wav", "mp3"),
            textvariable=self.mix_format_var,
        ).pack(side=LEFT, padx=4)
        self._register_text(
            ttk.Label(tone, text=t("mix_hint")), "mix_hint"
        ).pack(side=LEFT, padx=(14, 0))

        preview_row = ttk.Frame(frame)
        preview_row.pack(fill=X, pady=(6, 0))
        self.mix_preview_button = self._button(
            preview_row, "mix_preview", self._mix_preview
        )
        self.mix_preview_button.pack(side=LEFT)
        self.mix_stop_button = self._button(
            preview_row, "mix_preview_stop", self._mix_stop_preview
        )
        self.mix_progress = ttk.Progressbar(
            frame, mode="determinate", maximum=100, length=260,
        )
        self.mix_progress_label = ttk.Label(frame, text="")
        self._mix_refresh()

    def _mix_role_display(self, role: str) -> str:
        return t(_MIX_ROLE_KEYS.get(role, "mix_role_outro"))

    def _mix_role_code(self, display: str) -> str:
        for code, key in _MIX_ROLE_KEYS.items():
            if t(key) == display:
                return code
        return "outro"

    def _mix_refresh(self, select: int | None = None) -> None:
        if not hasattr(self, "mix_tree"):
            return
        self.mix_tree.delete(*self.mix_tree.get_children())
        for index, row in enumerate(self.mix_rows):
            self.mix_tree.insert(
                "", "end", iid=str(index),
                values=(
                    Path(row["file"]).name,
                    self._mix_role_display(str(row.get("role") or "outro")),
                    f"{float(row.get('gain_db') or 0):.1f}",
                    "✓" if row.get("mute") else "",
                    "✓" if row.get("solo") else "",
                    "✓" if row.get("normalize") else "",
                ),
            )
        if select is not None and 0 <= select < len(self.mix_rows):
            iid = str(select)
            self.mix_tree.selection_set(iid)
            self.mix_tree.see(iid)

    def _mix_on_select(self, _event=None) -> None:
        selection = self.mix_tree.selection()
        if not selection:
            return
        try:
            index = int(selection[0])
        except ValueError:
            return
        if not 0 <= index < len(self.mix_rows):
            return
        row = self.mix_rows[index]
        self._mix_selected = index
        self.mix_role_var.set(self._mix_role_display(str(row.get("role") or "outro")))
        self.mix_gain_var.set(f"{float(row.get('gain_db') or 0):.1f}")
        self.mix_mute_var.set(bool(row.get("mute")))
        self.mix_solo_var.set(bool(row.get("solo")))
        self.mix_normalize_var.set(bool(row.get("normalize")))

    def _mix_apply(self) -> None:
        if self._mix_selected is None or not 0 <= self._mix_selected < len(self.mix_rows):
            self._audio_notify(t("mix_select"))
            return
        row = self.mix_rows[self._mix_selected]
        row["role"] = self._mix_role_code(self.mix_role_var.get())
        try:
            gain = float(self.mix_gain_var.get().replace(",", "."))
        except ValueError:
            self._audio_notify(t("mix_invalid_gain"))
            return
        if not -60.0 <= gain <= 12.0:
            self._audio_notify(t("mix_invalid_gain"))
            return
        row["gain_db"] = gain
        row["mute"] = bool(self.mix_mute_var.get())
        row["solo"] = bool(self.mix_solo_var.get())
        row["normalize"] = bool(self.mix_normalize_var.get())
        self._mix_refresh(self._mix_selected)

    def _add_mix_file(self, path: Path, role: str | None = None) -> bool:
        """Adiciona um arquivo ao mixer, sem duplicar."""
        try:
            key = str(Path(path).resolve())
        except OSError:
            key = str(path)
        for row in self.mix_rows:
            try:
                if str(Path(row["file"]).resolve()) == key:
                    return False
            except OSError:
                pass
        self.mix_rows.append({
            "file": str(path),
            "role": role or _infer_mix_role(Path(path)),
            "gain_db": 0.0,
            "mute": False,
            "solo": False,
            "normalize": False,
        })
        self._mix_refresh(len(self.mix_rows) - 1)
        self._mix_save(silent=True)
        return True

    def _mix_nudge(self, delta: float) -> None:
        if self._mix_selected is None or not 0 <= self._mix_selected < len(self.mix_rows):
            self._audio_notify(t("mix_select"))
            return
        row = self.mix_rows[self._mix_selected]
        gain = max(-60.0, min(12.0, float(row.get("gain_db") or 0.0) + delta))
        row["gain_db"] = gain
        self.mix_gain_var.set(f"{gain:.1f}")
        self._mix_refresh(self._mix_selected)
        self._mix_save(silent=True)

    def _mix_double_click(self, event) -> None:
        if self.mix_tree.identify_region(event.x, event.y) != "cell":
            return
        if self.mix_tree.identify_column(event.x) != "#3":
            return
        iid = self.mix_tree.identify_row(event.y)
        if not iid:
            return
        try:
            index = int(iid)
            row = self.mix_rows[index]
        except (ValueError, IndexError):
            return
        import tkinter.simpledialog as sd
        value = sd.askstring(
            t("mix_gain"),
            t("mix_gain"),
            initialvalue=f"{float(row.get('gain_db') or 0):.1f}",
            parent=self.parent,
        )
        if value is None:
            return
        try:
            gain = float(str(value).replace(",", "."))
        except ValueError:
            self._audio_notify(t("mix_invalid_gain"))
            return
        if not -60.0 <= gain <= 12.0:
            self._audio_notify(t("mix_invalid_gain"))
            return
        row["gain_db"] = gain
        self._mix_refresh(index)
        self._mix_save(silent=True)

    def _mix_preview(self) -> None:
        if not self.mix_rows:
            self._audio_notify(t("mix_no_tracks"))
            return
        if self.mix_worker is not None and self.mix_worker.is_alive():
            self._audio_notify(t("mix_processing"))
            return
        try:
            semitones = int(float(self.mix_pitch_var.get().replace(",", ".")))
        except ValueError:
            semitones = 0
        rows = [dict(row) for row in self.mix_rows]
        output = Path(tempfile.gettempdir()) / "vilm_mix_preview.wav"
        self._mix_preview_cancel.clear()
        self.mix_preview_button.configure(state="disabled")
        self._audio_notify(t("mix_processing"))
        self.mix_worker = threading.Thread(
            target=self._mix_preview_worker,
            args=(rows, output, semitones),
            daemon=True,
        )
        self.mix_worker.start()

    def _mix_preview_worker(self, rows: list[dict], output: Path, semitones: int) -> None:
        stems = [
            Stem(
                path=Path(row["file"]),
                role=str(row.get("role") or "outro"),
                gain_db=float(row.get("gain_db") or 0.0),
                mute=bool(row.get("mute")),
                solo=bool(row.get("solo")),
                normalize=bool(row.get("normalize")),
            )
            for row in rows
        ]
        try:
            result = mix_stems(
                stems, output, semitones=semitones,
                progress=lambda line: self.app.emit("audio_log", line),
                cancel=self._mix_preview_cancel.is_set,
            )
        except JobCancelled:
            self.app.emit("mix_preview_done", (None, None))
        except Exception as exc:
            self.app.emit("mix_preview_done", (None, str(exc)))
        else:
            self.app.emit("mix_preview_done", (str(result), None))

    def _on_mix_preview_done(self, payload) -> None:
        try:
            path, error = payload
        except (TypeError, ValueError):
            path, error = None, "resultado inválido"
        try:
            self.mix_preview_button.configure(state="normal")
        except Exception:
            pass
        if error is not None:
            self._audio_notify(t("mix_preview_failed", exc=error))
            return
        if path is None:
            self._audio_notify(t("cancelled"))
            return
        self._mix_stop_preview()
        try:
            import winsound
        except ImportError:
            self._audio_notify(t("mix_preview_failed", exc="winsound indisponível"))
            return
        try:
            winsound.PlaySound(
                path, winsound.SND_FILENAME | winsound.SND_ASYNC
            )
        except Exception as exc:
            self._audio_notify(t("mix_preview_failed", exc=exc))
            return
        self._mix_preview_file = Path(path)
        self.mix_stop_button.pack(side=LEFT, padx=(6, 0))
        self._audio_notify(t("mix_previewing"))

    def _mix_stop_preview(self) -> None:
        try:
            import winsound
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass
        self._mix_preview_cancel.set()
        pending = self._mix_preview_file
        self._mix_preview_file = None
        if pending is not None:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            self.mix_stop_button.pack_forget()
        except Exception:
            pass

    def _mix_add(self) -> None:
        files = filedialog.askopenfilenames(
            title=t("mix_add"),
            filetypes=[(t("audio_media_label"), "*.wav *.mp3 *.m4a *.aac *.flac *.ogg *.opus *.wma"),
                       (t("all_files_filetype"), "*.*")],
        )
        existing = {str(Path(row["file"]).resolve()) for row in self.mix_rows}
        for name in files:
            path = Path(name)
            try:
                key = str(path.resolve())
            except OSError:
                key = str(path)
            if key in existing:
                continue
            self.mix_rows.append({
                "file": str(path),
                "role": _infer_mix_role(path),
                "gain_db": 0.0,
                "mute": False,
                "solo": False,
                "normalize": False,
            })
            existing.add(key)
        self._mix_refresh(len(self.mix_rows) - 1 if self.mix_rows else None)

    @staticmethod
    def _mix_file_key(path: Path) -> str:
        try:
            return str(path.resolve())
        except OSError:
            return str(path)

    @staticmethod
    def _mix_audio_files(folder: Path) -> list[Path]:
        if not folder.is_dir():
            return []
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            return []
        return [
            path for path in entries
            if path.is_file() and path.suffix.casefold() in _MIX_AUDIO_EXTS
        ]

    def _mix_scan_candidates(self, project: Path, *,
                             wide: bool = False) -> list[Path]:
        """Faixas disponiveis no projeto.

        Pastas dedicadas de stems tem prioridade. Fora delas, so entram
        arquivos com cara de pista separada (voz, coro, instrumental):
        versoes completas (analise, limpo, melhorado) dobrariam o audio.
        ``wide`` inclui a raiz/midia apenas na deteccao explicita.
        """
        dedicated: list[Path] = []
        for folder in (project / "midia" / "stems", project / "stems"):
            dedicated.extend(self._mix_audio_files(folder))
        if dedicated:
            return dedicated
        folders = [project / "audio", project / "trabalho" / "audio"]
        if wide:
            folders.extend((project / "midia", project))
        found: list[Path] = []
        for folder in folders:
            found.extend(
                path for path in self._mix_audio_files(folder)
                if _infer_mix_role(path) != "outro"
            )
        return found

    def _mix_autoload(self, project: Path | None = None, *,
                      notify: bool = False, wide: bool = False) -> int:
        """Adiciona ao mixer as faixas que ainda nao estao na tabela."""
        project = project or self._mix_project_dir()
        if project is None:
            if notify:
                self._audio_notify(t("mix_no_project"))
            return 0
        existing = {self._mix_file_key(Path(row["file"]))
                    for row in self.mix_rows}
        added = 0
        for path in self._mix_scan_candidates(project, wide=wide):
            key = self._mix_file_key(path)
            if key in existing:
                continue
            self.mix_rows.append({
                "file": str(path),
                "role": _infer_mix_role(path),
                "gain_db": 0.0,
                "mute": False,
                "solo": False,
                "normalize": False,
            })
            existing.add(key)
            added += 1
        if added:
            self._mix_refresh(len(self.mix_rows) - 1)
            self._mix_save(silent=True)
        if notify:
            if added:
                self._audio_notify(t("mix_detected", n=added))
            elif self.mix_rows:
                self._audio_notify(
                    t("mix_detected_none", n=len(self.mix_rows))
                )
            else:
                self._audio_notify(t("mix_detected_empty"))
        return added

    def _mix_reveal(self) -> None:
        """Rola a aba Audio ate a tabela para o resultado ficar visivel."""
        scroll = getattr(self.app, "audio_scroll", None)
        frame = getattr(self, "mix_frame", None)
        if scroll is None or frame is None:
            return
        try:
            self.parent.after_idle(lambda: scroll.scroll_to_widget(frame))
        except Exception:
            pass

    def _mix_detect(self) -> None:
        self._mix_autoload(notify=True, wide=True)

    def _mix_remove(self) -> None:
        selection = self.mix_tree.selection()
        if not selection:
            self._audio_notify(t("mix_select"))
            return
        try:
            index = int(selection[0])
        except ValueError:
            return
        if 0 <= index < len(self.mix_rows):
            del self.mix_rows[index]
            self._mix_selected = None
            self._mix_refresh()

    def _mix_project_dir(self) -> Path | None:
        context = getattr(self.app, "project_context", None)
        active = getattr(context, "active_dir", None)
        if active is not None:
            return Path(active)
        media = self._audio_path()
        if media is not None:
            root = getattr(self.app, "project_root_for", None)
            if callable(root):
                try:
                    project = root(media)
                except Exception:
                    project = None
                if project is not None:
                    return Path(project)
        return None

    def _mix_save(self, *, silent: bool = False) -> None:
        project = self._mix_project_dir()
        if project is None:
            if not silent:
                self._audio_notify(t("mix_no_project"))
            return
        rows: list[dict] = []
        for row in self.mix_rows:
            path = Path(row["file"])
            try:
                stored = str(path.resolve().relative_to(project.resolve()))
            except (OSError, ValueError):
                stored = str(path)
            rows.append({
                "file": stored,
                "role": str(row.get("role") or "outro"),
                "gain_db": float(row.get("gain_db") or 0.0),
                "mute": bool(row.get("mute")),
                "solo": bool(row.get("solo")),
                "normalize": bool(row.get("normalize")),
            })
        meta = project / "projeto.json"
        try:
            try:
                pitch = int(float(self.mix_pitch_var.get().replace(",", ".")))
            except ValueError:
                pitch = 0
            update_project_meta(
                meta, stems=rows, stems_pitch=pitch,
                stems_format=self.mix_format_var.get() or "wav",
            )
            if not silent:
                self._audio_notify(t("mix_saved"))
        except (OSError, ValueError) as exc:
            self._audio_notify(t("mix_failed", exc=exc))

    def load_project_stems(self, project_dir) -> None:
        project = Path(project_dir)
        meta_path = project / "projeto.json"
        try:
            meta = read_project_meta(meta_path) if meta_path.is_file() else {}
        except (OSError, ValueError):
            meta = {}
        raw = meta.get("stems")
        rows: list[dict] = []
        if isinstance(raw, dict):
            raw = [{"file": value, "role": role} for role, value in raw.items()]
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                name = item.get("file")
                if not name:
                    continue
                path = Path(str(name))
                if not path.is_absolute():
                    path = project / path
                if not path.is_file():
                    continue
                rows.append({
                    "file": str(path),
                    "role": str(item.get("role") or _infer_mix_role(path)),
                    "gain_db": float(item.get("gain_db") or 0.0),
                    "mute": bool(item.get("mute")),
                    "solo": bool(item.get("solo")),
                    "normalize": bool(item.get("normalize")),
                })
        self.mix_rows = rows
        self._mix_selected = None
        try:
            self.mix_pitch_var.set(str(int(meta.get("stems_pitch", 0) or 0)))
        except (TypeError, ValueError):
            self.mix_pitch_var.set("0")
        self.mix_format_var.set(str(meta.get("stems_format") or "wav"))
        self._mix_refresh()
        if not self.mix_rows:
            # Mapa ausente ou so com caminhos mortos: aproveita stems que
            # existam na pasta do projeto (ex.: separados fora do app).
            self._mix_autoload(project, notify=False)

    def _mix_export(self) -> None:
        if not self.mix_rows:
            self._audio_notify(t("mix_no_tracks"))
            return
        project = self._mix_project_dir()
        extension = ".mp3" if self.mix_format_var.get() == "mp3" else ".wav"
        if project is not None:
            initial_dir = project / "saida"
            initial_name = f"{project.name} - mix{extension}"
        else:
            initial_dir = Path.home() / "Documents"
            initial_name = f"mix{extension}"
        initial_dir.mkdir(parents=True, exist_ok=True)
        path = filedialog.asksaveasfilename(
            title=t("mix_export"),
            initialdir=str(initial_dir),
            initialfile=initial_name,
            defaultextension=extension,
            filetypes=[("WAV", "*.wav"), ("MP3", "*.mp3")],
        )
        if not path:
            return
        try:
            semitones = int(float(self.mix_pitch_var.get().replace(",", ".")))
        except ValueError:
            semitones = 0
        rows = [dict(row) for row in self.mix_rows]
        self._mix_save(silent=True)
        self.mix_export_button.configure(state="disabled")
        self.mix_cancel_button.pack(side=LEFT, padx=(6, 0))
        self.mix_cancel_event.clear()
        self._audio_notify(t("mix_processing"))
        self.mix_worker = threading.Thread(
            target=self._mix_worker,
            args=(rows, Path(path), semitones),
            daemon=True,
        )
        self.mix_worker.start()

    def _mix_split(self) -> None:
        """Separa voz principal/backing (2 passadas do Karaoke 2)."""
        media = self._audio_path()
        if media is None:
            self._audio_notify(t("need_media"))
            return
        project = self._mix_project_dir()
        output_dir = (project / "midia" / "stems") if project else (
            media.parent / "stems"
        )
        duration = 0.0
        try:
            duration = media_duration(media)
        except Exception:
            duration = 0.0
        gpu = str(getattr(self.app, "backend", "cpu")).casefold() in (
            "cuda", "gpu", "mps",
        )
        estimate = estimate_split_seconds(duration, gpu=gpu)
        minutes = max(1, int(round(estimate / 60.0)))
        duration_text = (
            f"{int(duration // 60):02d}:{duration % 60:04.1f}"
            if duration > 0 else "-"
        )
        if not messagebox.askyesno(
            t("mix_split"),
            t(
                "mix_split_confirm",
                path=output_dir,
                duration=duration_text,
                minutes=minutes,
            ),
        ):
            return
        self._mix_split_source = media
        self.mix_split_button.configure(state="disabled")
        self.mix_cancel_button.pack(side=LEFT, padx=(6, 0))
        self.split_cancel_event.clear()
        self.mix_progress.configure(value=0)
        self.mix_progress_label.configure(text=t("mix_split_percent", percent=0))
        self.mix_progress.pack(fill=X, pady=(6, 0))
        self.mix_progress_label.pack(anchor="w")
        self._audio_notify(t("mix_split_running", minutes=minutes))
        self.split_worker = threading.Thread(
            target=self._mix_split_worker,
            args=(media, output_dir),
            daemon=True,
        )
        self.split_worker.start()

    def _mix_split_worker(self, media: Path, output_dir: Path) -> None:
        try:
            result = separate_lead_backing(
                media, output_dir,
                progress=lambda line: self.app.emit("audio_log", line),
                percent=lambda value: self.app.emit("mix_split_progress", value),
                cancel=self.split_cancel_event.is_set,
            )
        except JobCancelled:
            self.app.emit("mix_split_done", (None, None))
        except Exception as exc:
            self.app.emit("mix_split_done", (None, str(exc)))
        else:
            self.app.emit("mix_split_done", (
                (str(result.lead), str(result.backing), str(result.instrumental)),
                None,
            ))

    def _on_mix_split_progress(self, payload) -> None:
        try:
            value = max(0, min(100, int(payload)))
        except (TypeError, ValueError):
            return
        try:
            self.mix_progress.configure(value=value)
            self.mix_progress_label.configure(
                text=t("mix_split_percent", percent=value)
            )
        except Exception:
            pass

    def _mix_progress_hide(self) -> None:
        try:
            self.mix_progress.pack_forget()
            self.mix_progress_label.pack_forget()
        except Exception:
            pass

    def _on_mix_split_done(self, payload) -> None:
        source = self._mix_split_source
        self._mix_split_source = None
        try:
            paths, error = payload
        except (TypeError, ValueError):
            paths, error = None, "resultado inválido"
        try:
            self.mix_split_button.configure(state="normal")
        except Exception:
            pass
        self.mix_cancel_button.pack_forget()
        if error is not None:
            self._mix_progress_hide()
            self._audio_notify(t("mix_failed", exc=error))
            return
        if paths is None:
            self._mix_progress_hide()
            self._audio_notify(t("cancelled"))
            return
        self.mix_progress.configure(value=100)
        self.mix_progress_label.configure(text=t("mix_split_percent", percent=100))
        self.parent.after(2000, self._mix_progress_hide)
        lead, backing, instrumental = (Path(path) for path in paths)
        for role, path in (
            ("voz1", lead), ("coro", backing), ("instrumental", instrumental),
        ):
            existing = next(
                (row for row in self.mix_rows
                 if Path(row["file"]).resolve() == path.resolve()),
                None,
            )
            if existing is None:
                self.mix_rows.append({
                    "file": str(path),
                    "role": role,
                    "gain_db": 0.0,
                    "mute": False,
                    "solo": False,
                    "normalize": False,
                })
            else:
                existing["role"] = role
        # A midia completa que foi separada deixa de tocar junto com as
        # pistas (evita audio dobrado); so remove se ainda for "outro".
        replaced = False
        if source is not None:
            source_key = self._mix_file_key(source)
            kept: list[dict] = []
            for row in self.mix_rows:
                row_key = self._mix_file_key(Path(row["file"]))
                if (
                    row_key == source_key
                    and str(row.get("role") or "outro") == "outro"
                ):
                    replaced = True
                    continue
                kept.append(row)
            self.mix_rows = kept
        self._mix_refresh()
        self._mix_save(silent=True)
        self._audio_notify(
            t("mix_split_done_replaced") if replaced else t("mix_split_done")
        )

    def _mix_worker(self, rows: list[dict], output: Path, semitones: int) -> None:
        stems = [
            Stem(
                path=Path(row["file"]),
                role=str(row.get("role") or "outro"),
                gain_db=float(row.get("gain_db") or 0.0),
                mute=bool(row.get("mute")),
                solo=bool(row.get("solo")),
                normalize=bool(row.get("normalize")),
            )
            for row in rows
        ]
        try:
            result = mix_stems(
                stems, output, semitones=semitones,
                progress=lambda line: self.app.emit("audio_log", line),
                cancel=self.mix_cancel_event.is_set,
            )
        except JobCancelled:
            self.app.emit("mix_done", (None, None))
        except Exception as exc:
            self.app.emit("mix_done", (None, str(exc)))
        else:
            self.app.emit("mix_done", (str(result), None))

    def _on_mix_done(self, payload) -> None:
        """Evento entregue na thread da GUI pelo pump da casca."""
        try:
            output, error = payload
        except (TypeError, ValueError):
            output, error = None, "resultado inválido"
        self._mix_finished(
            Path(output) if output else None,
            error,
        )

    def _mix_finished(self, output: Path | None, error) -> None:
        self.mix_cancel_button.pack_forget()
        try:
            self.mix_export_button.configure(state="normal")
        except Exception:
            pass
        if error is not None:
            self._audio_notify(t("mix_failed", exc=error))
        elif output is None:
            self._audio_notify(t("cancelled"))
        else:
            self._audio_notify(t("mix_done", path=output))

    def _mix_cancel(self) -> None:
        self.mix_cancel_event.set()
        self.split_cancel_event.set()
        self._audio_notify(t("cancelled"))

    # ---- escala visual (somente a fonte do log) -------------------------
    def _apply_audio_font(self) -> None:
        """Reaplica a fonte BASE escalada; widget destruido e ignorado."""
        log = getattr(self, "audio_log", None)
        if log is None:
            return
        try:
            if not log.winfo_exists():
                return
            log.configure(font=_scaled_font(log, "Consolas", 9))
        except Exception:
            pass

    def _register_scale(self) -> None:
        """Um callback por instancia, sem segurar a aba viva (weakref)."""
        if getattr(self, "_scale_registered", False):
            return
        provider = _ui_scale(self.audio_log)
        on_apply = getattr(provider, "on_apply", None)
        if not callable(on_apply):
            return
        tab_ref = weakref.ref(self)

        def _reapply():
            tab = tab_ref()
            if tab is not None:
                tab._apply_audio_font()

        on_apply(_reapply)
        self._scale_registered = True

    def refresh_language(self, _lang: str | None = None) -> None:
        """Reaplica os rotulos de audio sem alterar valores digitados."""
        for widget, key in list(self._language_widgets):
            try:
                if widget is None or not widget.winfo_exists():
                    continue
                widget.configure(text=t(key))
            except Exception:
                pass
        if hasattr(self, "mix_tree"):
            try:
                headings = {
                    "file": "mix_file", "role": "mix_role", "gain": "mix_gain",
                    "mute": "mix_mute", "solo": "mix_solo", "norm": "mix_normalize",
                }
                for column, key in headings.items():
                    self.mix_tree.heading(column, text=t(key))
                self.mix_role_box.configure(
                    values=[self._mix_role_display(role) for role in ROLES]
                )
                self._mix_refresh(self._mix_selected)
            except Exception:
                pass

    # ---- ferramentas de audio ------------------------------------------
    def _audio_notify(self, text: str) -> None:
        """Status + log pela fachada, sem exigir metodos opcionais do app."""
        setter = getattr(self.app, "set_status", None)
        if callable(setter):
            try:
                setter(str(text))
            except Exception:
                pass
        try:
            self._audio_append_log(str(text))
        except Exception:
            pass

    def _audio_use_selected(self) -> None:
        # A aba Producao pode ainda nao ter sido construida (abinas lazy).
        ensure = getattr(self.app, "_ensure_production", None)
        if callable(ensure):
            try:
                ensure()
            except Exception as exc:
                self._audio_notify(t("error_msg", exc=exc))
                return
        item = self.app.selected_batch_item()
        if item:
            self.audio_media.set(str(item))
            return
        media = self.app.media_path
        if media:
            self.audio_media.set(str(media))
            return
        # Sem midia selecionada: aviso explicito, sem preencher o campo com "".
        message = t("audio_no_media")
        messagebox.showinfo(APP_NAME, message)
        self._audio_notify(message)

    def _audio_path(self) -> Path | None:
        value = self.audio_media.get().strip()
        path = Path(value) if value else None
        if path is None or not path.is_file():
            messagebox.showinfo(APP_NAME, t("audio_no_media"))
            return None
        return path

    def _audio_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(VILM_APP_PATH)
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def _audio_command(self, args: list[str]) -> list[str]:
        # pythonw.exe nao tem saida redirecionavel; usar sempre o console.
        return [_job_python(), "-m", "lyrics_aligner", "audio", *args]

    def _audio_start(self, command: list[str]) -> None:
        """Dispara o job em thread separada e retorna imediatamente para a UI."""
        if self.audio_worker and self.audio_worker.is_alive():
            return
        self.audio_cancel_event.clear()
        self.audio_log.configure(state="normal")
        self.audio_log.delete("1.0", END)
        self.audio_log.insert(END, t("audio_processing") + "\n")
        self.audio_log.configure(state="disabled")
        self.audio_cancel_button.pack(side=LEFT, padx=(4, 0))
        self.audio_progress.pack(fill=X, pady=(6, 0))
        self.audio_progress.start(12)
        self.app.set_status(t("processing"))
        self.audio_worker = threading.Thread(
            target=self._audio_job, args=(command,), daemon=True
        )
        self.audio_worker.start()

    def _audio_job(self, command: list[str]) -> None:
        collected: list[str] = []
        try:
            result = run_job(
                command,
                env=self._audio_env(),
                cancel_requested=self.audio_cancel_event.is_set,
                on_output=lambda line: self.app.emit("audio_log", line),
            )
            collected.append(result.output)
        except JobCancelled:
            # Cancelamento explicito nao e erro: sem messagebox.
            self._audio_pending_playback = None
            self._audio_pending_output = None
            self._audio_pending_scan = False
            self.app.emit("audio_cancelled", None)
            return
        except Exception as exc:
            self._audio_pending_playback = None
            self._audio_pending_output = None
            self._audio_pending_scan = False
            collected.append(str(exc))
        self.app.emit("audio_done", "".join(collected)[-4000:])

    def _audio_finish(self, status: str | None = None) -> None:
        """Encerra o job de audio.

        Por padrao (``status=None``) restaura "Pronto", como nos fluxos
        complete/failed. O ramo de cancelamento passa o texto de "Cancelado"
        para que ele nao seja sobrescrito por "Pronto" aqui.
        """
        self.audio_progress.stop()
        self.audio_progress.pack_forget()
        self.audio_cancel_button.pack_forget()
        generated = self._audio_pending_output
        self._audio_pending_output = None
        if generated is not None and Path(generated).is_file():
            self._add_mix_file(Path(generated))
        pending = self._audio_pending_playback
        self._audio_pending_playback = None
        if pending is not None and Path(pending).is_file():
            try:
                ensure = getattr(self.app, "_ensure_production", None)
                production = ensure() if callable(ensure) else getattr(
                    self.app, "production_tab", None
                )
                if production is not None:
                    production.set_playback(Path(pending))
                    self._audio_append_log(
                        f"Playback atualizado: {Path(pending).name}"
                    )
            except Exception:
                pass
        if not self.app.busy_any() and not self.app.production_busy():
            self.app.set_status(t("ready") if status is None else status)
        scan = self._audio_pending_scan
        self._audio_pending_scan = False
        if scan:
            self._after_analysis()

    def _after_analysis(self) -> None:
        """Depois de analisar: mostra as faixas existentes no mixer."""
        added = self._mix_autoload(notify=False)
        if added:
            self._audio_notify(t("audio_analyzed_tracks", n=added))
            self._mix_reveal()
            return
        if self.mix_rows:
            self._audio_notify(
                t("audio_analyzed_existing", n=len(self.mix_rows))
            )
            return
        # Sem stems no projeto: deixa a midia analisada como faixa unica,
        # para a tabela nao ficar vazia e o ganho ja poder ser ajustado.
        value = self.audio_media.get().strip()
        media = Path(value) if value else None
        if media is not None and media.is_file() and self._add_mix_file(media):
            self._audio_notify(t("audio_analyzed_single"))
            self._mix_reveal()
            return
        self._audio_notify(t("audio_analyzed_none"))

    def _audio_cancel(self) -> None:
        self.audio_cancel_event.set()
        self.app.set_status(f"{t('cancelled')}…")

    def _audio_append_log(self, text: str) -> None:
        self.audio_log.configure(state="normal")
        self.audio_log.insert(END, text + "\n")
        self.audio_log.see(END)
        self.audio_log.configure(state="disabled")

    def _audio_fields(self) -> dict[str, object]:
        """Valores editaveis da secao de audio (defaults em codigo)."""
        defaults = _audio_defaults()
        fields = dict(defaults)
        for key, attr in (
            ("denoise", "audio_denoise_var"),
            ("voice_gain", "audio_voice_gain_var"),
            ("music_gain", "audio_music_gain_var"),
            ("lufs", "audio_lufs_var"),
            ("enhance_preset", "audio_enhance_preset_var"),
            ("normalize", "audio_normalize_var"),
        ):
            var = getattr(self, attr, None)
            if var is None:
                continue
            if key == "normalize":
                fields[key] = bool(var.get())
                continue
            value = str(var.get()).strip()
            if not value:
                continue
            if key == "enhance_preset":
                fields[key] = value if value in {"voz", "musica"} else defaults[key]
            else:
                fields[key] = value
        return fields

    def _audio_field_args(self) -> list[str]:
        """Flags comuns montadas a partir dos campos editaveis de audio."""
        fields = self._audio_fields()
        args = [
            "--denoise", str(fields["denoise"]),
            "--voice-gain", str(fields["voice_gain"]),
            "--lufs", str(fields["lufs"]),
            "--enhance", str(fields["enhance_preset"]),
            "--music-gain", str(fields["music_gain"]),
        ]
        if fields["normalize"]:
            args.append("--normalize")
        return args

    def _audio_output_paths(self, media: Path, suffix: str | None
                            ) -> tuple[Path, Path | None]:
        """Destino do audio: dentro do projeto quando existe, senao o legado.

        A entrada pode ser um ``.wav``: nesse caso o nome de saida e sempre
        diferente para nao sobrescrever a propria midia analisada.
        """
        root = self.app.project_root_for(media)
        tail = " - " + suffix if suffix else " - analise"
        if root is not None:
            audio_dir = root / "trabalho" / "audio"
            audio_dir.mkdir(parents=True, exist_ok=True)
            output = audio_dir / (media.stem + tail + ".wav")
            if output.name == media.name and output.parent == media.parent:
                output = audio_dir / (media.stem + tail + " - saida.wav")
            return output, audio_dir / "_work"
        output = media.with_name(media.stem + tail + ".wav")
        if output.name == media.name:
            output = media.with_name(media.stem + tail + " - saida.wav")
        return output, media.parent / "trabalho" / "audio"

    def _audio_run(
        self, args: list[str] | None = None, suffix: str = "audio",
        *, adopt_playback: bool = False,
    ) -> None:
        media = self._audio_path()
        if media is None:
            return
        output, work = self._audio_output_paths(media, suffix)
        flags = list(args) if args is not None else self._audio_field_args()
        command = [str(media), "-o", str(output)]
        if work is not None:
            command.extend(("--work", str(work)))
        self._audio_pending_playback = output if adopt_playback else None
        self._audio_pending_output = output
        self._audio_start(self._audio_command([*command, *flags]))

    def _audio_analyze(self) -> None:
        media = self._audio_path()
        if media is None:
            return
        output, work = self._audio_output_paths(media, None)
        flags = [*self._audio_field_args(), "--analyze"]
        command = [str(media), "-o", str(output)]
        if work is not None:
            command.extend(("--work", str(work)))
        # O CLI com --analyze so imprime o JSON (nao grava WAV). Ao terminar,
        # carregamos no mixer as pistas que o projeto ja tiver.
        self._audio_pending_scan = True
        self._audio_start(self._audio_command([*command, *flags]))

    def _audio_instrumental(self) -> None:
        # O instrumental gerado vira o playback da Producao automaticamente.
        self._audio_run(["--mode", "instrumental"], "instrumental", adopt_playback=True)

    def _audio_voice(self, gain: float) -> None:
        fields = self._audio_fields()
        args = ["--mode", "mix", "--voice-gain", str(gain),
                "--music-gain", str(fields["music_gain"]),
                "--lufs", str(fields["lufs"])]
        if fields["normalize"]:
            args.append("--normalize")
        self._audio_run(args, "voz")

    def _audio_denoise(self) -> None:
        fields = self._audio_fields()
        args = ["--denoise", str(fields["denoise"])]
        if fields["normalize"]:
            args.append("--normalize")
        self._audio_run(args, "limpo")

    def _audio_enhance(self) -> None:
        self._audio_run(suffix="melhorado")


# Mesmo padrao dos demais tab modules: instancias fracas e hook unico, com
# try/except para nunca quebrar a retraducao por causa de uma aba fechada.
_AUDIO_TABS: WeakSet["AudioTab"] = WeakSet()


def _on_language_changed(lang: str) -> None:
    for tab in list(_AUDIO_TABS):
        try:
            tab.refresh_language(lang)
        except Exception:
            pass


on_language_changed(_on_language_changed)
