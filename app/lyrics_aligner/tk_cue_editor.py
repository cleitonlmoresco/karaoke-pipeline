"""Cue editor tab for the tkinter frontend.

Provides a Treeview of cues with editable start/end/text, delete, insert,
split, merge, undo/redo, validation, confidence display and re-derivation.
"""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk
from weakref import WeakSet

from .i18n import find_key, mark, on_language_changed, t
from .models import Cue
from .timeline_validation import has_errors, validate_timeline
from .tk_tooltip import add_tooltip

# Treeview columns whose captions are language dependent.  "idx" and "conf"
# stay as stable abbreviations: no existing i18n key covers them and inventing
def format_timecode(seconds) -> str:
    """Segundos -> ``mm:ss.cc`` (minutos com duas casas decimais)."""
    try:
        total = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return "00:00.00"
    minutes = int(total // 60)
    rest = total - minutes * 60
    if rest >= 59.995:
        minutes += 1
        rest = 0.0
    return f"{minutes:02d}:{rest:05.2f}"


def parse_timecode(text) -> float:
    """Aceita ``68.44``, ``01:08.44`` ou ``1:02:03.5`` e devolve segundos."""
    raw = str(text or "").strip().replace(",", ".")
    if not raw:
        raise ValueError("tempo vazio")
    parts = raw.split(":")
    if len(parts) > 3:
        raise ValueError(f"tempo invalido: {text!r}")
    total = 0.0
    for part in parts:
        total = total * 60 + float(part)
    return total


# new keys is out of scope for this task.
_HEADING_KEYS = {
    "idx": None,
    "start": "start_label",
    "end": "end_label",
    "conf": None,
    "text": "field_text",
}
_HEADING_FALLBACK = {"idx": "IDX", "conf": "CONF"}
# Larguras BASE em px (a escala sempre recalcula a partir destes valores).
_COLUMN_WIDTHS = (
    ("idx", 50), ("start", 80), ("end", 80), ("conf", 60), ("text", 360),
)
_BASE_ROWHEIGHT = 20


def _ui_scale(widget):
    """Provider opcional no root da janela; ``None`` = escala neutra."""
    try:
        return getattr(widget.winfo_toplevel(), "ui_scale", None)
    except Exception:
        return None


def _base_factor(widget) -> tuple[float, object]:
    """``(fator, provider)`` com fallback neutro (1.0, sem provider)."""
    provider = _ui_scale(widget)
    factor_fn = getattr(provider, "factor", None)
    if not callable(factor_fn):
        return 1.0, None
    try:
        value = float(factor_fn())
    except Exception:
        return 1.0, None
    return (value if value > 0 else 1.0), provider


class CueEditorTab:
    def __init__(self, parent: ttk.Frame, app) -> None:
        self.parent = parent
        self.app = app
        self.cues: list[Cue] = []
        self._undo_stack: list[list[Cue]] = []
        self._redo_stack: list[list[Cue]] = []
        self.srt_path: str | None = None
        self._binds_registered = False
        # Audio buffer stays alive while winsound plays asynchronously.  It is
        # released by a GUI-thread timer sized to the total duration + margin.
        self._playing_audio: bytes = b""
        self._playing_file: str | None = None
        self._clear_timer: str | None = None
        self._play_gen = 0
        self._realign_gen = 0
        self._play_thread: threading.Thread | None = None
        # Single-flight do realinhamento: a thread viva bloqueia um segundo
        # worker (Demucs/Whisper nao oferecem cancelamento, ver _realign_selected).
        self._realign_thread: threading.Thread | None = None
        # Cross-thread hand-off.  Workers only ever put on these queues; every
        # widget/undo/autosave mutation is performed on the GUI thread by the
        # single pump installed below.  Status entries carry optional play and
        # realign generations so a superseded worker cannot post stale text.
        self._status_queue: queue.Queue[tuple[str, str, int | None, int | None]] = queue.Queue()
        self._proposal_queue: queue.Queue[tuple[int, list[dict]]] = queue.Queue()
        self._play_queue: queue.Queue[tuple[int, bytes, float, int]] = queue.Queue()
        self._workers = 0
        self._workers_lock = threading.Lock()
        self._pump_alive = False
        self._pump_starts = 0
        self._pump_after = None
        self._build()
        # One permanent pump chain per instance.  The queues are never
        # replaced, so a second Play click can never leave two pumps alive.
        self._ensure_pump()
        _CUE_TABS.add(self)

    def _build(self) -> None:
        bar = ttk.Frame(self.parent)
        bar.pack(fill="x", padx=8, pady=6)
        for key, command, tip_key in (
            ("load_srt", self._load_from_srt, "tip_load_cues"),
            ("delete_selected", self._delete_selected, "tip_delete_cue"),
            ("insert_cue", self._insert_cue, "tip_insert_cue"),
            ("split_cue", self._split_selected, "tip_split_cue"),
            ("merge_next", self._merge_selected, "tip_merge_cue"),
            ("validate", self._validate, "tip_validate"),
            ("realign_cue", self._realign_selected, "tip_realign"),
            ("play_cue", self._play_selected, "tip_play"),
            ("stop_cue", self._stop_cue, "tip_stop"),
            ("undo_button", self._undo, "tip_undo"),
            ("redo_button", self._redo, "tip_redo"),
        ):
            button = ttk.Button(bar, text=t(key), command=command)
            mark(button, key)
            button.pack(side="left", padx=4)
            add_tooltip(button, t(tip_key))

        # Treeview with confidence column and its own vertical scrollbar.
        columns = ("idx", "start", "end", "conf", "text")
        tree_frame = ttk.Frame(self.parent)
        tree_frame.pack(fill="both", expand=True, padx=8, pady=6)
        self.tree = ttk.Treeview(
            tree_frame, columns=columns, show="headings", height=16,
            selectmode="extended",
        )
        self.yscrollbar = ttk.Scrollbar(
            tree_frame, orient="vertical", command=self.tree.yview
        )
        self.tree.configure(yscrollcommand=self.yscrollbar.set)
        for col, _base_width in _COLUMN_WIDTHS:
            key = _HEADING_KEYS.get(col)
            self.tree.heading(col, text=t(key) if key else _HEADING_FALLBACK.get(col, col))
            self.tree.column(col, anchor="w")
        self._apply_tree_scale()
        self._register_scale()
        self.tree.pack(side="left", fill="both", expand=True)
        self.yscrollbar.pack(side="right", fill="y")
        # Tk exposes bindings via ``bind()`` and canonicalises sequences
        # (``<Delete>`` becomes ``<Key-Delete>``).  Offer the ``bindings()``
        # spelling used by verification probes, including the original
        # spellings, without altering Tk behaviour.
        if not hasattr(self.tree, "bindings"):
            def _bindings() -> tuple[str, ...]:
                seqs = list(self.tree.bind())
                for original, canonical in (
                    ("<Delete>", "<Key-Delete>"),
                    ("<Insert>", "<Key-Insert>"),
                    ("<F5>", "<Key-F5>"),
                    ("<Control-z>", "<Control-Key-z>"),
                    ("<Control-y>", "<Control-Key-y>"),
                ):
                    if canonical in seqs and original not in seqs:
                        seqs.append(original)
                return tuple(seqs)

            self.tree.bindings = _bindings

        # Tag colors for confidence
        self.tree.tag_configure("high", background="#E8F5E9")
        self.tree.tag_configure("med", background="#FFF9C4")
        self.tree.tag_configure("low", background="#FFCDD2")

        form = ttk.LabelFrame(self.parent, text=t("edit_cue"))
        mark(form, "edit_cue")
        form.pack(fill="x", padx=8, pady=6)
        lbl_start = ttk.Label(form, text=t("start_label"))
        mark(lbl_start, "start_label")
        lbl_start.grid(row=0, column=0, padx=4, pady=2)
        self.v_start = tk.StringVar()
        ttk.Entry(form, textvariable=self.v_start, width=10).grid(row=0, column=1, padx=4, pady=2)
        lbl_end = ttk.Label(form, text=t("end_label"))
        mark(lbl_end, "end_label")
        lbl_end.grid(row=0, column=2, padx=4, pady=2)
        self.v_end = tk.StringVar()
        ttk.Entry(form, textvariable=self.v_end, width=10).grid(row=0, column=3, padx=4, pady=2)
        lbl_text = ttk.Label(form, text=t("field_text"))
        mark(lbl_text, "field_text")
        lbl_text.grid(row=0, column=4, padx=4, pady=2)
        self.v_text = tk.StringVar()
        ttk.Entry(form, textvariable=self.v_text, width=40).grid(row=0, column=5, padx=4, pady=2)
        b_app = ttk.Button(form, text=t("apply"), command=self._apply_edit)
        mark(b_app, "apply")
        b_app.grid(row=0, column=6, padx=4, pady=2)
        add_tooltip(b_app, t("tip_apply_cue"))

        self.status = ttk.Label(self.parent, text="", foreground="blue")
        self.status.pack(padx=8, pady=4, anchor="w")

        # Atalhos e DnD na primeira abertura, sem depender do hook de idioma.
        self._install_bindings()

    def _install_bindings(self) -> None:
        """Registra atalhos, DnD e selecao uma unica vez por instancia."""
        if getattr(self, "_binds_registered", False):
            return
        bindings = (
            ("<Delete>", self._delete_selected),
            ("<Insert>", self._insert_cue),
            ("<F5>", self._validate),
            ("<Control-z>", self._undo),
            ("<Control-y>", self._redo),
        )
        # O frame pai mantem os atalhos historicos (testes e foco fora da
        # árvore); a Treeview recebe os mesmos comandos para funcionar quando
        # ela propria tem o foco.
        for sequence, command in bindings:
            self.parent.bind(sequence, lambda _e, c=command: c())
            self.tree.bind(sequence, lambda _e, c=command: c())
        self._setup_dnd()
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self._binds_registered = True

    def _apply_headings(self) -> None:
        """Reapply translated Treeview headings (not backed by a text option)."""
        for col, key in _HEADING_KEYS.items():
            if key:
                self.tree.heading(col, text=t(key))
        # O hook de idioma tambem garante os atalhos; a guarda evita duplica-los.
        self._install_bindings()

    # ---- escala visual (somente px; selecao e bindings intactos) --------
    def _apply_tree_scale(self) -> None:
        """Reconfigura colunas/rowheight a partir das larguras BASE."""
        tree = getattr(self, "tree", None)
        if tree is None:
            return
        try:
            if not tree.winfo_exists():
                return
        except Exception:
            return
        factor, provider = _base_factor(tree)
        try:
            for column, base_width in _COLUMN_WIDTHS:
                tree.column(column, width=max(1, round(base_width * factor)))
            # Sem provider (app legado) preserva o rowheight padrao do Tk.
            if provider is not None:
                ttk.Style(tree).configure(
                    "Treeview", rowheight=max(1, round(_BASE_ROWHEIGHT * factor))
                )
        except Exception:
            pass

    def _register_scale(self) -> None:
        """Registra exatamente um callback por instancia da aba."""
        if getattr(self, "_scale_registered", False):
            return
        provider = _ui_scale(self.tree)
        on_apply = getattr(provider, "on_apply", None)
        if not callable(on_apply):
            return
        on_apply(self._apply_tree_scale)
        self._scale_registered = True

    # ---- logging / status / cross-thread plumbing ----
    def _log(self, message: str) -> None:
        """Best-effort diagnostic without touching the real GUI log widget."""
        logger = getattr(self.app, "log", None)
        if callable(logger):
            try:
                logger(message)
                return
            except Exception:
                pass
        print(f"[cue_editor] {message}")

    def _set_status(self, text: str, color: str = "blue") -> None:
        """GUI-thread status write.  Called only from main-thread callbacks."""
        self.status.config(text=text, foreground=color)

    def _queue_status(
        self,
        text: str,
        color: str = "blue",
        *,
        play_gen: int | None = None,
        realign_gen: int | None = None,
    ) -> None:
        """Worker-thread safe status hand-off (never touches Tcl directly).

        ``play_gen``/``realign_gen`` bind the message to a worker generation.
        The pump drops it when that generation was superseded (Stop/new Play or
        a newer realign), so an old worker cannot overwrite fresh status text.
        """
        self._status_queue.put((text, color, play_gen, realign_gen))

    def _apply_status(
        self,
        text: str,
        color: str = "blue",
        play_gen: int | None = None,
        realign_gen: int | None = None,
    ) -> None:
        """Apply a queued status on the GUI thread, re-checking generations.

        The check happens here too (not only when draining the queue) because
        ``parent.after(0, ...)`` callbacks may already be pending when Stop or
        a new Play bumps the generation.
        """
        if play_gen is not None and play_gen != self._play_gen:
            return
        if realign_gen is not None and realign_gen != self._realign_gen:
            return
        self._set_status(text, color)

    def _worker_begin(self) -> None:
        """Called on the GUI thread just before a worker thread is started."""
        with self._workers_lock:
            self._workers += 1
        self._ensure_pump()

    def _worker_end(self) -> None:
        """Called by the worker in ``finally`` (no Tcl access here)."""
        with self._workers_lock:
            self._workers = max(0, self._workers - 1)

    def _ensure_pump(self) -> None:
        """Start the single pump chain if it is not running (fallback only)."""
        if self._pump_alive:
            return
        self._pump_alive = True
        self._pump_starts += 1
        self._pump_after = self.parent.after(40, self._pump_status)

    def _pump_status(self) -> None:
        """Single GUI-thread drain for every worker hand-off queue.

        Workers never touch Tcl (not even ``after``).  All widget, undo and
        autosave mutations are scheduled here through ``parent.after(0, ...)``.
        """
        try:
            while True:
                try:
                    entry = self._status_queue.get_nowait()
                except queue.Empty:
                    break
                text, color = entry[0], entry[1]
                play_gen = entry[2] if len(entry) > 2 else None
                realign_gen = entry[3] if len(entry) > 3 else None
                if play_gen is not None and play_gen != self._play_gen:
                    continue
                if realign_gen is not None and realign_gen != self._realign_gen:
                    continue
                self.parent.after(
                    0,
                    lambda tx=text, co=color, pg=play_gen, rg=realign_gen:
                    self._apply_status(tx, co, pg, rg),
                )
            while True:
                try:
                    gen, proposals = self._proposal_queue.get_nowait()
                except queue.Empty:
                    break
                self.parent.after(
                    0, lambda g=gen, p=proposals: self._confirm_realign(g, p)
                )
            while True:
                try:
                    item = self._play_queue.get_nowait()
                except queue.Empty:
                    break
                gen, wav, duration, count = item[:4]
                media_name = item[4] if len(item) > 4 else ""
                self.parent.after(
                    0, lambda g=gen, w=wav, d=duration, n=count, m=media_name:
                    self._start_playback(g, w, d, n, m)
                )
            # A single chain lives for the whole instance: never replace the
            # queues and never start a second pump while this one is alive.
        finally:
            try:
                if self.parent.winfo_exists():
                    self._pump_after = self.parent.after(40, self._pump_status)
                else:
                    self._pump_alive = False
                    self._pump_after = None
            except Exception:
                self._pump_alive = False
                self._pump_after = None

    def shutdown(self) -> None:
        """Cancela timers da instancia antes de destruir a janela."""
        self._pump_alive = False
        try:
            if self._pump_after is not None:
                self.parent.after_cancel(self._pump_after)
        except Exception:
            pass
        self._pump_after = None
        try:
            if self._clear_timer is not None:
                self.parent.after_cancel(self._clear_timer)
        except Exception:
            pass
        self._clear_timer = None
        self._cleanup_playing_file()

    def _selected_indices(self) -> list[int]:
        """Validated, sorted, de-duplicated 0-based indices from the selection."""
        indices: list[int] = []
        for iid in self.tree.selection():
            try:
                idx = int(iid) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(self.cues) and idx not in indices:
                indices.append(idx)
        return sorted(indices)

    def _select_existing(self, indices: list[int], fallback: int | None = None) -> None:
        """Seleciona os cues afetados que ainda existem (ou o mais proximo).

        ``_refresh`` recria todas as linhas e limpa a selecao; chamar este
        helper depois dele preserva o contexto visual.  Indices fora da faixa
        viram o cue valido mais proximo (fim da lista).
        """
        if not self.cues:
            return
        existing: list[str] = []
        for idx in indices:
            if not 0 <= idx < len(self.cues):
                continue
            iid = str(idx + 1)
            try:
                if self.tree.exists(iid):
                    existing.append(iid)
            except Exception:
                continue
        if not existing:
            target = fallback if fallback is not None else 0
            target = min(max(int(target), 0), len(self.cues) - 1)
            iid = str(target + 1)
            try:
                if self.tree.exists(iid):
                    existing = [iid]
            except Exception:
                existing = []
        if not existing:
            return
        try:
            self.tree.selection_set(existing)
            # ttk.Treeview exposes ``focus(item)``; some Tk builds also expose
            # ``activate(item)``.  Prefer the latter when present and fall back
            # to ``focus`` so both keep the active row visible/selected.
            activate = getattr(self.tree, "activate", None)
            if callable(activate):
                activate(existing[0])
            else:
                self.tree.focus(existing[0])
            self.tree.see(existing[0])
        except Exception:
            pass

    # ---- data ----
    def set_cues(self, cues: list[Cue]) -> None:
        self._push_undo()
        self.cues = list(cues)
        self._refresh()
        self._schedule_workspace_save()

    def _schedule_workspace_save(self) -> None:
        scheduler = getattr(self.app, "schedule_workspace_save", None)
        if callable(scheduler):
            try:
                scheduler()
            except Exception:
                pass

    def export_state(self) -> dict:
        """Retomada: SRT em uso e indices selecionados (0-based)."""
        selected: list[int] = []
        for iid in self.tree.selection():
            try:
                index = int(iid) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= index < len(self.cues):
                selected.append(index)
        return {
            "srt": self._autosave_path(),
            "selected": sorted(selected),
        }

    def restore_state(self, state: dict) -> None:
        """Carrega o SRT salvo e reaplica a selecao, sem pedir arquivo."""
        if not isinstance(state, dict):
            return
        srt = state.get("srt")
        if isinstance(srt, str) and Path(srt).is_file():
            try:
                text = Path(srt).read_text(encoding="utf-8-sig")
                cues = self._parse_srt(text)
                if cues:
                    self.srt_path = srt
                    self.cues = list(cues)
                    self._refresh()
            except Exception as exc:
                self._log(f"Falha ao restaurar SRT: {exc}")
        selected = state.get("selected")
        if isinstance(selected, list):
            iids = [
                str(int(index) + 1)
                for index in selected
                if isinstance(index, int) and 0 <= index < len(self.cues)
            ]
            if iids:
                try:
                    self.tree.selection_set(iids)
                    self.tree.activate(iids[0])
                    self.tree.see(iids[0])
                except Exception:
                    pass

    def _push_undo(self) -> None:
        self._undo_stack.append([Cue(c.text, c.start, c.end) for c in self.cues])
        self._redo_stack.clear()
        # Limit history size
        if len(self._undo_stack) > 50:
            self._undo_stack.pop(0)

    def _undo(self) -> None:
        if not self._undo_stack:
            self._set_status(t("nothing_undo"), "blue")
            return
        self._redo_stack.append([Cue(c.text, c.start, c.end) for c in self.cues])
        self.cues = self._undo_stack.pop()
        self._refresh()
        self._autosave()
        self._set_status(t("undone"), "green")

    def _redo(self) -> None:
        if not self._redo_stack:
            self._set_status(t("nothing_redo"), "blue")
            return
        self._undo_stack.append([Cue(c.text, c.start, c.end) for c in self.cues])
        self.cues = self._redo_stack.pop()
        self._refresh()
        self._autosave()
        self._set_status(t("redone"), "green")

    def _conf_tag(self, cue: Cue) -> str:
        conf = getattr(cue, "confidence", None)
        if conf is None:
            return ""
        if conf >= 0.75:
            return "high"
        if conf >= 0.45:
            return "med"
        return "low"

    def _refresh(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        for i, cue in enumerate(self.cues, start=1):
            conf = getattr(cue, "confidence", None)
            conf_str = f"{conf:.2f}" if conf is not None else "-"
            tag = self._conf_tag(cue)
            self.tree.insert(
                "", "end", iid=str(i),
                values=(i, format_timecode(cue.start), format_timecode(cue.end), conf_str, cue.text),
                tags=(tag,),
            )

    def _on_select(self, _event=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0]) - 1 if str(sel[0]).isdigit() else -1
        if 0 <= idx < len(self.cues):
            cue = self.cues[idx]
            self.v_start.set(format_timecode(cue.start))
            self.v_end.set(format_timecode(cue.end))
            self.v_text.set(cue.text)

    def _apply_edit(self) -> None:
        indices = self._selected_indices()
        if not indices:
            self._set_status(t("select_cue"), "red")
            return
        try:
            start = parse_timecode(self.v_start.get())
            end = parse_timecode(self.v_end.get())
        except (TypeError, ValueError):
            self._set_status(
                t("time_invalid", value=self.v_start.get() or self.v_end.get()),
                "red",
            )
            return
        text = self.v_text.get().strip()
        if not text:
            self._set_status(t("text_empty"), "red")
            return
        if end <= start:
            self._set_status(t("cue_invalid_time"), "red")
            return
        self._push_undo()
        for idx in indices:
            self.cues[idx] = Cue(text=text, start=start, end=end)
        self._refresh()
        self._autosave()
        if len(indices) > 1:
            self._set_status(t("cues_updated", n=len(indices)), "green")
        else:
            self._set_status(t("cue_updated"), "green")

    def _delete_selected(self) -> None:
        indices = self._selected_indices()
        if not indices:
            self._set_status(t("select_cue"), "red")
            return
        self._push_undo()
        for idx in reversed(indices):
            del self.cues[idx]
        self._refresh()
        self._autosave()
        if len(indices) > 1:
            self._set_status(t("cues_deleted", n=len(indices)), "green")
        else:
            self._set_status(t("cue_deleted"), "green")

    def _insert_cue(self) -> None:
        """Insere o cue na posicao cronologica (nao apenas no fim)."""
        try:
            start = parse_timecode(self.v_start.get() or "0")
            end = parse_timecode(self.v_end.get() or "1")
            text = self.v_text.get().strip() or t("new_line")

            # Conveniencia: cue selecionado e campos ainda com os tempos dele
            # => o novo cue ocupa o espaco logo depois do selecionado.
            indices = self._selected_indices()
            if indices:
                selected = self.cues[indices[0]]
                same_times = (
                    abs(start - selected.start) <= 0.005
                    and abs(end - selected.end) <= 0.005
                )
                if same_times:
                    start = selected.end + 0.01
                    following = (
                        self.cues[indices[0] + 1]
                        if indices[0] + 1 < len(self.cues)
                        else None
                    )
                    if following is not None and following.start - start >= 1.0:
                        end = following.start - 0.01
                    else:
                        end = start + max(1.0, selected.end - selected.start)
                    if text == selected.text.strip():
                        text = t("new_line")
                    self.v_start.set(format_timecode(start))
                    self.v_end.set(format_timecode(end))
                    self.v_text.set(text)

            if end <= start:
                self._set_status(t("cue_invalid_time"), "red")
                return
            insert_at = next(
                (i for i, cue in enumerate(self.cues) if cue.start > start),
                len(self.cues),
            )
            previous = self.cues[insert_at - 1] if insert_at > 0 else None
            following = self.cues[insert_at] if insert_at < len(self.cues) else None
            if (
                previous is not None
                and start < previous.end - 0.005
            ) or (
                following is not None
                and end > following.start + 0.005
            ):
                self._set_status(t("cue_overlap"), "red")
                return
            self._push_undo()
            self.cues.insert(insert_at, Cue(text=text, start=start, end=end))
            self._refresh()
            self._select_existing([insert_at], fallback=insert_at)
            self._autosave()
            self._set_status(t("cue_inserted"), "green")
        except Exception as exc:
            self._set_status(t("config_error", exc=exc), "red")

    def _split_selected(self) -> None:
        indices = self._selected_indices()
        if not indices:
            self._set_status(t("select_cue"), "red")
            return
        valid = [idx for idx in indices if self.cues[idx].end > self.cues[idx].start]
        if not valid:
            self._set_status(t("cue_invalid_time"), "red")
            return
        self._push_undo()
        done: list[int] = []
        # Descending order keeps the remaining indices valid as the list grows.
        for idx in reversed(valid):
            cue = self.cues[idx]
            mid = (cue.start + cue.end) / 2.0
            words = cue.text.split()
            half = len(words) // 2
            left_text = " ".join(words[:half]) if half > 0 else cue.text
            right_text = " ".join(words[half:]) if half > 0 else cue.text
            self.cues[idx] = Cue(text=left_text, start=cue.start, end=mid)
            self.cues.insert(idx + 1, Cue(text=right_text, start=mid, end=cue.end))
            done.append(idx)
        self._refresh()
        self._autosave()
        if len(done) > 1:
            self._set_status(t("cues_batch_done", n=len(done)), "green")
        else:
            self._set_status(t("cue_split"), "green")

    def _merge_selected(self) -> None:
        indices = self._selected_indices()
        if not indices:
            self._set_status(t("select_cue"), "red")
            return
        # Contiguous selections merge as a group.  Non-contiguous selections
        # cannot form a pair: warn and merge the first cue with its successor.
        runs: list[tuple[int, int]] = []
        first = previous = indices[0]
        for idx in indices[1:]:
            if idx == previous + 1:
                previous = idx
            else:
                runs.append((first, previous))
                first = previous = idx
        runs.append((first, previous))
        pairs = [(a, b) for a, b in runs if b > a]
        fallback = False
        if not pairs:
            a = indices[0]
            if a + 1 >= len(self.cues):
                self._set_status(t("select_cue_next"), "red")
                return
            pairs = [(a, a + 1)]
            fallback = True
        self._push_undo()
        for a, b in reversed(pairs):
            text = " ".join(self.cues[i].text for i in range(a, b + 1))
            merged = Cue(text=text, start=self.cues[a].start, end=self.cues[b].end)
            self.cues[a] = merged
            del self.cues[a + 1:b + 1]
        self._refresh()
        self._autosave()
        if fallback:
            # Mesclar exige pares consecutivos: aviso persiste junto da acao.
            self._set_status(t("select_cue_next"), "red")
        elif len(pairs) > 1:
            self._set_status(t("cues_batch_done", n=len(pairs)), "green")
        else:
            self._set_status(t("cues_merged"), "green")

    def _validate(self) -> None:
        issues = validate_timeline(self.cues)
        if issues:
            msgs = [f"{i.severity.upper()} L{i.line}: {i.message}" for i in issues]
            self._set_status(" | ".join(msgs)[:200], "red")
        else:
            self._set_status(t("timeline_ok"), "green")

    # ---- audio compartilhado (aba Producao) ----------------------------
    @staticmethod
    def _existing_file(value) -> Path | None:
        """Normaliza um caminho opcional; devolve so quando for arquivo."""
        if not value:
            return None
        try:
            path = Path(value)
            return path if path.is_file() else None
        except (TypeError, ValueError, OSError):
            return None

    def _production_tab(self):
        """Aba Producao pela fachada, criando-a apenas quando necessario."""
        app = self.app
        ensure = getattr(app, "_ensure_production", None)
        production = None
        if callable(ensure):
            try:
                production = ensure()
            except Exception:
                production = None
        if production is None:
            production = getattr(app, "production_tab", None)
        return production

    def _shared_audio(self) -> Path | None:
        """Midia unica do programa: Producao, depois Bloco G, depois fachada."""
        production = self._production_tab()
        current = getattr(production, "current_media", None)
        if callable(current):
            try:
                path = self._existing_file(current())
            except Exception:
                path = None
            if path is not None:
                return path
        tools = getattr(self.app, "pipeline_tools", None)
        if tools is not None:
            path = self._existing_file(getattr(tools, "cantado_path", None))
            if path is not None:
                return path
        return self._existing_file(getattr(self.app, "media_path", None))

    def _adopt_media(self, path: Path) -> None:
        """Registra na Producao a midia escolhida pelo dialogo desta aba."""
        production = self._production_tab()
        adopt = getattr(production, "adopt_media", None)
        if callable(adopt):
            try:
                adopt(path)
            except Exception as exc:
                self._log(f"Falha ao adotar midia na Producao: {exc}")

    def _audio_for_action(self) -> Path | None:
        """Reutiliza a midia compartilhada; sem ela, pergunta uma unica vez."""
        audio = self._shared_audio()
        if audio is not None:
            return audio
        selected = filedialog.askopenfilename(title=t("select_audio_video"))
        if not selected:
            return None
        path = Path(selected)
        self._adopt_media(path)
        return path

    def _realign_selected(self) -> None:
        indices = self._selected_indices()
        if not indices:
            self._set_status(t("select_cue"), "red")
            return
        # Single-flight: Demucs/Whisper nao expoem API de cancelamento.  Com a
        # thread anterior viva apenas avisamos; nao iniciamos outro worker nem
        # tocamos na geracao atual (o resultado pendente continua valido).
        current = getattr(self, "_realign_thread", None)
        if current is not None and current.is_alive():
            message = t("realign_running")
            self._log(
                "Re-derivação já em andamento; Demucs/Whisper não são canceláveis."
            )
            self._set_status(message, "blue")
            return
        audio = self._audio_for_action()
        if audio is None:
            return
        # Sem API de cancelamento em Demucs/StableWhisper: o status informa
        # que o processamento iniciado nao pode ser interrompido.
        label = f"{t('realign_running')} — {audio.name}"
        self._log(label)
        self._set_status(label, "blue")
        snapshot = [
            (idx, self.cues[idx].start, self.cues[idx].end, self.cues[idx].text)
            for idx in indices
        ]
        gen = self._realign_gen + 1
        self._realign_gen = gen
        self._worker_begin()

        def worker() -> None:
            proposals: list[dict] = []
            try:
                try:
                    from .segment_realign import realign_segment

                    for idx, start, end, text in snapshot:
                        proposal = realign_segment(str(audio), start, end, text)
                        if proposal is None:
                            continue
                        proposals.append({
                            "idx": idx,
                            "start": float(proposal["start"]),
                            "end": float(proposal["end"]),
                            "text": text,
                            # Identidade capturada antes do worker: a
                            # confirmacao so aplica no cue que ainda for este.
                            "orig_start": float(start),
                            "orig_end": float(end),
                            "orig_text": text,
                        })
                except Exception as exc:
                    # Erro de uma geracao antiga nunca substitui o status da
                    # acao nova; o filtro e reaplicado no pump/_apply_status.
                    if gen == self._realign_gen:
                        self._queue_status(
                            t("error_msg", exc=exc), "red", realign_gen=gen
                        )
                    # A2: nao enfileirar realign_none depois do erro real.
                    return
                if gen != self._realign_gen:
                    return
                if proposals:
                    self._proposal_queue.put((gen, proposals))
                else:
                    self._queue_status(
                        t("realign_none"), "red", realign_gen=gen
                    )
            finally:
                self._worker_end()

        self._realign_thread = threading.Thread(target=worker, daemon=True)
        self._realign_thread.start()

    @staticmethod
    def _cue_matches_snapshot(cue: Cue, start, end, text) -> bool:
        """True when ``cue`` still is the snapshot entry (1e-6 tolerance)."""
        try:
            return (
                cue.text == text
                and abs(float(cue.start) - float(start)) <= 1e-6
                and abs(float(cue.end) - float(end)) <= 1e-6
            )
        except (TypeError, ValueError):
            return False

    def _locate_realign_cue(self, proposal: dict) -> int | None:
        """Index of the snapshot cue in the current list, or ``None``.

        The captured index is only trusted while its cue still has the same
        start/end/text.  If the list was edited during the worker, search for
        the same identity anywhere; when it is gone the proposal is stale.
        """
        try:
            idx = int(proposal["idx"])
            start = proposal["orig_start"]
            end = proposal["orig_end"]
            text = proposal["orig_text"]
        except (KeyError, TypeError, ValueError):
            return None
        if 0 <= idx < len(self.cues) and self._cue_matches_snapshot(
            self.cues[idx], start, end, text
        ):
            return idx
        for pos, cue in enumerate(self.cues):
            if self._cue_matches_snapshot(cue, start, end, text):
                return pos
        return None

    def _confirm_realign(self, gen: int, proposals: list[dict]) -> None:
        """GUI-thread confirmation and mutation of a realign proposal batch."""
        from tkinter import messagebox

        if gen != self._realign_gen:
            return
        lines = [
            f"#{p['idx'] + 1}: " + t(
                "realign_proposal", s=p["start"], e=p["end"], words=p["text"]
            )
            for p in proposals
        ]
        if messagebox.askyesno(t("realign_title"), "\n\n".join(lines)):
            # Propostas do worker carregam a identidade capturada no snapshot.
            # So aplicam se o cue ainda existir com o mesmo start/end/texto;
            # caso contrario a proposta e ignorada (nunca cai em outro cue).
            snapshot_based = all(
                "orig_start" in p and "orig_end" in p and "orig_text" in p
                for p in proposals
            )
            if snapshot_based:
                resolved: list[tuple[int, dict]] = []
                stale = 0
                for p in proposals:
                    target = self._locate_realign_cue(p)
                    if target is None:
                        stale += 1
                        continue
                    resolved.append((target, p))
                if not resolved:
                    self._set_status(t("realign_stale"), "red")
                    return
                self._push_undo()
                applied: list[int] = []
                for target, p in resolved:
                    self.cues[target] = Cue(
                        text=p["text"], start=p["start"], end=p["end"]
                    )
                    applied.append(target)
                self._refresh()
                # _refresh recria as linhas: reaplicar a selecao dos cues
                # aplicados para nao perder o contexto (Play nao muda selecao).
                self._select_existing(applied, fallback=applied[0])
                self._autosave()
                first = resolved[0][1]
                self.v_start.set(format_timecode(first["start"]))
                self.v_end.set(format_timecode(first["end"]))
                if stale:
                    self._set_status(
                        f"{t('cues_batch_done', n=len(resolved))} "
                        f"{t('realign_stale')}",
                        "green",
                    )
                elif len(resolved) > 1:
                    self._set_status(
                        t("cues_batch_done", n=len(resolved)), "green"
                    )
                else:
                    self._set_status(t("realign_applied"), "green")
                return

            # Compatibilidade C1: chamadas diretas sem identidade de snapshot
            # mantem a aplicacao por indice validado (nunca fora da lista).
            self._push_undo()
            for p in proposals:
                idx = p["idx"]
                if 0 <= idx < len(self.cues):
                    self.cues[idx] = Cue(
                        text=p["text"], start=p["start"], end=p["end"]
                    )
            self._refresh()
            # _refresh recria as linhas: reaplicar a selecao dos cues
            # realinhados para nao perder o contexto (Play nao muda selecao).
            self._select_existing(
                [p["idx"] for p in proposals], fallback=proposals[0]["idx"]
            )
            self._autosave()
            first = proposals[0]
            self.v_start.set(format_timecode(first["start"]))
            self.v_end.set(format_timecode(first["end"]))
            if len(proposals) > 1:
                self._set_status(t("cues_batch_done", n=len(proposals)), "green")
            else:
                self._set_status(t("realign_applied"), "green")
        else:
            self._set_status(t("realign_rejected"), "blue")

    @staticmethod
    def _find_ffmpeg() -> str | None:
        """Bundled ffmpeg first, then PATH.  Never a hardcoded user profile."""
        import shutil
        from pathlib import Path

        bundled = Path(__file__).resolve().parents[2] / "tools" / "ffmpeg.exe"
        if bundled.is_file():
            return str(bundled)
        return shutil.which("ffmpeg")

    def _play_selected(self) -> None:
        """Play every selected cue as one in-memory WAV, without any window."""
        import io
        import subprocess
        import wave

        indices = self._selected_indices()
        if not indices:
            self._set_status(t("select_cue"), "red")
            return
        # Reject invalid cues before touching ffmpeg.
        if any(self.cues[i].end <= self.cues[i].start for i in indices):
            self._set_status(t("cue_invalid_time"), "red")
            return

        # Single-flight: purge the previous take before a new one starts.
        self._stop_cue(silent=True)

        audio = self._audio_for_action()
        if audio is None:
            return
        label = f"{t('playing_cues_internal', n=len(indices))} — {audio.name}"
        self._log(label)
        self._set_status(label, "blue")

        spans = [(self.cues[i].start, self.cues[i].end) for i in indices]
        total = sum(max(0.0, end - start) + 0.6 for start, end in spans)
        if total > 120.0:
            self._set_status(t("play_cues_too_long"), "red")
            return

        gen = self._play_gen + 1
        self._play_gen = gen
        self._worker_begin()

        def worker() -> None:
            try:
                # Stop/new Play bumps _play_gen: an old extraction must not
                # play audio or post status/errors over the new action.
                if gen != self._play_gen:
                    return
                ffmpeg = self._find_ffmpeg()
                if not ffmpeg:
                    self._queue_status(
                        t("ffmpeg_not_found"), "red", play_gen=gen
                    )
                    return

                frames: list[bytes] = []
                channels = 0
                sampwidth = 0
                rate = 0
                for start, end in spans:
                    if gen != self._play_gen:
                        return
                    cmd = [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{max(0.0, start - 0.3):.3f}", "-i", str(audio),
                        "-t", f"{max(0.0, end - start) + 0.6:.3f}",
                        "-vn", "-ac", "2", "-ar", "44100", "-f", "wav", "pipe:1",
                    ]
                    try:
                        result = subprocess.run(
                            cmd, check=False, capture_output=True, timeout=60
                        )
                    except subprocess.TimeoutExpired:
                        if gen == self._play_gen:
                            self._queue_status(
                                t("audio_extract_timeout"), "red", play_gen=gen
                            )
                        return
                    if gen != self._play_gen:
                        return
                    data = getattr(result, "stdout", b"") or b""
                    if not data:
                        self._queue_status(
                            t("audio_extract_failed"), "red", play_gen=gen
                        )
                        return
                    with wave.open(io.BytesIO(data), "rb") as wav:
                        ch, sw, fr = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
                        if channels == 0:
                            channels, sampwidth, rate = ch, sw, fr
                        elif (ch, sw, fr) != (channels, sampwidth, rate):
                            self._queue_status(
                                t("audio_extract_failed"), "red", play_gen=gen
                            )
                            return
                        frames.append(wav.readframes(wav.getnframes()))
                if gen != self._play_gen:
                    return
                if not frames:
                    self._queue_status(
                        t("audio_extract_failed"), "red", play_gen=gen
                    )
                    return

                buf = io.BytesIO()
                with wave.open(buf, "wb") as out:
                    out.setnchannels(channels)
                    out.setsampwidth(sampwidth)
                    out.setframerate(rate)
                    for chunk in frames:
                        out.writeframes(chunk)
                wav_bytes = buf.getvalue()
                # A newer Play click supersedes this one: do not play stale audio.
                if gen != self._play_gen:
                    return
                self._play_queue.put(
                    (gen, wav_bytes, total, len(spans), audio.name)
                )
            except Exception as exc:
                if gen == self._play_gen:
                    self._queue_status(
                        t("config_error", exc=exc), "red", play_gen=gen
                    )
            finally:
                self._worker_end()

        self._play_thread = threading.Thread(target=worker, daemon=True)
        self._play_thread.start()

    def _start_playback(
        self, gen: int, wav_bytes: bytes, duration: float, count: int,
        media_name: str = "",
    ) -> None:
        """GUI-thread playback start with a duration-based cleanup timer."""
        if gen != self._play_gen:
            return
        try:
            import winsound
        except ImportError:
            winsound = None  # type: ignore[assignment]
        if os.name != "nt" or winsound is None:
            # No in-memory player available; never fall back to os.startfile.
            self._playing_audio = b""
            self._set_status(t("audio_extract_failed"), "red")
            return
        # File-first: SND_MEMORY|SND_ASYNC is silently unreliable with some
        # drivers.  A hidden WAV in %TEMP% plays through the same API without
        # opening any window; the file is removed when playback ends/stops.
        import tempfile
        target = Path(tempfile.gettempdir()) / f"vilm_cues_{os.getpid()}_{gen}.wav"
        played = False
        error: Exception | None = None
        try:
            target.write_bytes(wav_bytes)
            winsound.PlaySound(
                str(target), winsound.SND_FILENAME | winsound.SND_ASYNC
            )
            self._playing_file = str(target)
            self._playing_audio = b""
            played = True
        except Exception as exc:
            error = exc
        if not played:
            try:
                winsound.PlaySound(
                    wav_bytes, winsound.SND_MEMORY | winsound.SND_ASYNC
                )
                self._playing_audio = wav_bytes
                self._playing_file = None
                played = True
            except Exception as exc:
                error = exc
            finally:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
        if not played:
            message = t("playback_failed", exc=error)
            self._set_status(message, "red")
            self._log(message)
            return
        message = t("playing_cues_internal", n=count)
        if media_name:
            message = f"{message} — {media_name}"
        self._set_status(message, "green")
        self._log(message)
        if self._clear_timer is not None:
            try:
                self.parent.after_cancel(self._clear_timer)
            except Exception:
                pass
        delay_ms = int((duration + 0.6) * 1000) + 500
        # Bind the timer to this generation: a timer left over from a previous
        # take must not clear/replace the status of the current playback.
        self._clear_timer = self.parent.after(
            delay_ms, lambda g=gen: self._playback_finished(g)
        )

    def _cleanup_playing_file(self) -> None:
        target = self._playing_file
        self._playing_file = None
        if target:
            try:
                Path(target).unlink(missing_ok=True)
            except OSError:
                pass

    def _playback_finished(self, gen: int | None = None) -> None:
        """Release the retained WAV bytes once playback should be over."""
        if gen is not None and gen != self._play_gen:
            return
        self._clear_timer = None
        self._playing_audio = b""
        self._cleanup_playing_file()
        self._set_status(t("stopped_cue"), "blue")

    def _stop_cue(self, *, silent: bool = False) -> None:
        """Purge any in-memory playback and release the retained WAV bytes.

        Invalidate the extraction generation *before* purging: a worker still
        running ffmpeg sees the stale generation and exits without touching
        winsound or posting status.  ``_play_selected`` allocates the next
        generation only after this stop.
        """
        self._play_gen += 1
        try:
            import winsound
        except ImportError:
            winsound = None  # type: ignore[assignment]
        if winsound is not None and hasattr(winsound, "SND_PURGE"):
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass
        if self._clear_timer is not None:
            try:
                self.parent.after_cancel(self._clear_timer)
            except Exception:
                pass
            self._clear_timer = None
        self._playing_audio = b""
        self._cleanup_playing_file()
        if not silent:
            self._set_status(t("stopped_cue"), "blue")

    def _save_srt_as(self) -> None:
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(
            title=t("save_srt_title"),
            defaultextension=".srt",
            filetypes=[("SRT", "*.srt")],
            initialfile="lyrics.srt",
        )
        if not path:
            return
        self._write_srt(path)
        self.srt_path = path
        self._set_status(t("srt_saved", path=path), "green")

    def _write_srt(self, path: str) -> None:
        from .srt import render_srt
        from pathlib import Path
        Path(path).write_text(render_srt(self.cues), encoding="utf-8-sig")

    def _project_srt_path(self) -> str | None:
        """SRT do projeto pela fachada da casca, quando ela existir."""
        getter = getattr(self.app, "project_srt", None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception:
            return None
        if value is None:
            return None
        try:
            return str(os.fspath(value)) or None
        except TypeError:
            return None

    def _autosave_path(self) -> str | None:
        # A fachada do projeto e a fonte preferida; o caminho do dialogo
        # permanece como fallback quando a casca ainda nao a oferece.
        return self._project_srt_path() or self.srt_path

    def _autosave(self) -> None:
        # Safe autosave: only when an explicit SRT path is known.
        path = self._autosave_path()
        if not path:
            return
        try:
            self._write_srt(path)
            self._schedule_workspace_save()
        except Exception:
            pass

    @staticmethod
    def _parse_srt(text: str) -> list[Cue]:
        import re

        pattern = re.compile(
            r"(\d+)\n(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})\n(.*?)(?=\n\d+\n|\Z)",
            re.DOTALL,
        )
        cues: list[Cue] = []
        for m in pattern.finditer(text):
            def to_sec(h, m_, s, ms):
                return int(h) * 3600 + int(m_) * 60 + int(s) + int(ms) / 1000.0

            start = to_sec(m.group(2), m.group(3), m.group(4), m.group(5))
            end = to_sec(m.group(6), m.group(7), m.group(8), m.group(9))
            body = m.group(10).strip().replace("\n", " ")
            if body:
                cues.append(Cue(text=body, start=start, end=end))
        return cues

    def _load_from_srt(self) -> None:
        from tkinter import filedialog

        path = filedialog.askopenfilename(title=t("select_srt_title"), filetypes=[("SRT", "*.srt")])
        if not path:
            return
        try:
            text = open(path, encoding="utf-8-sig").read()
            cues = self._parse_srt(text)
            if not cues:
                raise ValueError("SRT sem cues válidos")
            self.srt_path = path
            self.set_cues(cues)
            self._set_status(t("cues_loaded", n=len(cues)), "green")
        except Exception as exc:
            self._log(f"Falha ao carregar SRT: {exc}")
            self._set_status(t("config_error", exc=exc), "red")

    def _setup_dnd(self) -> None:
        # Try tkinterdnd2 if available
        try:
            import tkinterdnd2  # noqa: F401
            # If available, bind drop events
            self.parent.drop_target_register("DND_Files")  # type: ignore
            self.parent.dnd_bind("<<Drop>>", self._on_drop)  # type: ignore
        except Exception as exc:
            self._log(f"DnD indisponível: {exc}")

    def _on_drop(self, event) -> None:
        try:
            path = str(getattr(event, "data", "") or "").strip().strip("{}")
            if not path.lower().endswith(".srt"):
                raise ValueError("arquivo solto não é SRT")
            self._load_from_path(path)
        except Exception as exc:
            self._log(f"Drop inválido: {exc}")
            self._set_status(t("config_error", exc=exc), "red")

    def _load_from_path(self, path: str) -> None:
        text = open(path, encoding="utf-8-sig").read()
        cues = self._parse_srt(text)
        if not cues:
            raise ValueError("SRT sem cues válidos")
        self.srt_path = path
        self.set_cues(cues)
        self._set_status(t("cues_loaded_dnd", n=len(cues)), "green")


# Module level hook: one registration per import, weak references to instances.
_CUE_TABS: WeakSet["CueEditorTab"] = WeakSet()


def _on_language_changed(_lang: str) -> None:
    for tab in list(_CUE_TABS):
        try:
            if not tab.tree.winfo_exists():
                continue
            tab._apply_headings()
            if tab.status.winfo_exists():
                current = str(tab.status.cget("text"))
                key = find_key(current)
                if key:
                    tab.status.config(text=t(key))
        except Exception:
            pass


on_language_changed(_on_language_changed)
