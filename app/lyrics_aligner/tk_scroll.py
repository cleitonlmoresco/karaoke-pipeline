"""Area rolavel reutilizavel para abas densas do tkinter.

O ``Canvas`` hospeda um unico ``ttk.Frame`` interno.  A barra vertical fica
sempre visivel; a horizontal e opcional (``horizontal=True``) e usada apenas
nas abas cujo conteudo pode ficar mais largo que a janela.  A roda do mouse so
e inscrita enquanto o ponteiro esta sobre a area, para nao interferir nas
demais abas.

Combobox/Spinbox recebem um binding de instancia que consome a roda antes do
binding de classe do Tk (o valor nao muda).  Treeview/Text/Listbox continuam
rolando o proprio conteudo: o handler da pagina reconhece esses alvos e nao
rola o canvas.  Nada aqui grava em disco nem depende de ``ui_scale``: o frame
interno continua no mesmo toplevel, entao os providers de escala das abas
seguem funcionando.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

# Sequencias de roda por plataforma.  No Windows/macOS e ``<MouseWheel>``;
# no X11 (Linux) chegam como ``<Button-4>``/``<Button-5>``.
_WHEEL_SEQUENCES = ("<MouseWheel>", "<Button-4>", "<Button-5>")

# Alvos que nunca devem rolar a pagina.  Treeview/Text/Listbox/TScale/
# TScrollbar tem rolagem propria (ou significado proprio para a roda) e
# Combobox/Spinbox precisam manter o valor selecionado.
_WHEEL_OWNED_CLASSES = frozenset({
    "TCombobox", "TSpinbox", "Treeview", "Text", "Listbox", "TScale",
    "TScrollbar", "Combobox", "Spinbox", "Scale", "Scrollbar",
})

# Subconjunto que recebe um binding de instancia com ``return "break"``.
# O binding de instancia roda antes do binding de classe do Tk, que de outro
# modo trocaria o valor do Combobox/Spinbox ao girar a roda.
_WHEEL_VALUE_CLASSES = frozenset({
    "TCombobox", "TSpinbox", "Combobox", "Spinbox",
})

# Marcador no proprio widget: evita duplicar o guard em cada <Enter>/<Configure>.
_GUARD_ATTRIBUTE = "_vilm_scroll_wheel_guard"


class ScrollableFrame(ttk.Frame):
    """Frame com canvas + barras e um ``inner`` para o conteudo.

    API publica::

        host = ScrollableFrame(parent)
        host.pack(fill="both", expand=True)
        ttk.Label(host.inner, text="...").pack()

    ``horizontal=True`` acrescenta a barra horizontal e deixa o ``inner``
    usar a largura natural do conteudo (que pode ultrapassar o canvas), em
    vez de forcar a largura visivel.  A barra vertical continua sempre
    visivel; a horizontal tambem (esconder por ``bbox`` poderia realimentar
    o layout).

    ``scroll_to_widget`` rola o canvas nos dois eixos quando o host e
    horizontal; retorna True somente se o widget ficou inteiramente visivel.
    Nao altera o widget nem o conteudo, e pode ser chamado depois de qualquer
    mudanca de layout.

    Atalhos e DnD continuam ligados ao frame pai (``inner``), como antes: os
    filhos seguem descendentes e herdam o mesmo binding.  O canvas nao entra
    na cadeia de foco por padrao (``takefocus`` vazio), portanto o host nao
    rouba ``<Delete>``/``<F5>``.  Ressalva: se algum codigo focar o canvas
    manualmente, esses atalhos nao sao repassados ao inner.
    """

    # Apenas um host mantem a roda global por vez (duas abas nunca disputam
    # a mesma sequencia).  A troca desarma o anterior e preserva os binds
    # globais que ja existiam.
    _active_wheel_host: "ScrollableFrame | None" = None

    def __init__(
        self, master: tk.Misc, horizontal: bool = False, **kwargs
    ) -> None:
        super().__init__(master, **kwargs)
        self.horizontal = bool(horizontal)
        # O canvas aparece nas sobras do inner (conteudo menor que a area):
        # usa o fundo do TFrame para nao abrir uma faixa branca no tema.
        self.canvas = tk.Canvas(
            self,
            highlightthickness=0,
            borderwidth=0,
            background=self._theme_background(self),
        )
        self.scrollbar = ttk.Scrollbar(
            self, orient="vertical", command=self.canvas.yview
        )
        self.hscrollbar: ttk.Scrollbar | None = None
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        if self.horizontal:
            self.hscrollbar = ttk.Scrollbar(
                self, orient="horizontal", command=self.canvas.xview
            )
            self.canvas.configure(xscrollcommand=self.hscrollbar.set)

        self.inner = ttk.Frame(self.canvas)
        self._window_id = self.canvas.create_window(
            (0, 0), window=self.inner, anchor="nw"
        )

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.scrollbar.grid(row=0, column=1, sticky="ns")
        if self.hscrollbar is not None:
            self.hscrollbar.grid(row=1, column=0, sticky="ew")

        self.inner.bind("<Configure>", self._on_inner_configure, add="+")
        self.canvas.bind("<Configure>", self._on_canvas_configure, add="+")

        # Ativacao da roda enquanto o ponteiro esta sobre a area.  O <Leave>
        # de um filho nao desativa o scroll se o ponteiro apenas mudou de
        # widget dentro do proprio host (ver _maybe_disarm_wheel).
        self._wheel_armed = False
        self._saved_all: dict[str, str] = {}
        self._wheel_crossing_widgets: set[tk.Misc] = set()
        # widget -> [(sequencia, funcid)] dos guards de instancia.
        self._wheel_guards: dict[tk.Misc, list[tuple[str, str]]] = {}
        self._bind_wheel_crossings()
        self.bind("<Destroy>", self._on_destroy, add="+")

    # ---- tema -----------------------------------------------------------
    @staticmethod
    def _theme_background(master: tk.Misc | None = None) -> str | None:
        """Fundo atual do ``TFrame``, usado para o canvas nao destoar."""
        try:
            return ttk.Style(master).lookup("TFrame", "background") or None
        except tk.TclError:
            return None

    def apply_theme(self) -> None:
        """Reaplica no canvas o fundo atual do ``TFrame`` (claro ou escuro)."""
        background = self._theme_background(self)
        if not background:
            return
        try:
            self.canvas.configure(background=background)
        except tk.TclError:
            pass

    # ---- geometria ------------------------------------------------------
    def _on_inner_configure(self, _event=None) -> None:
        """Atualiza a regiao rolavel quando o conteudo muda de tamanho."""
        try:
            self._bind_wheel_crossings()
            self._refresh_scrollregion()
        except tk.TclError:
            pass

    def _on_canvas_configure(self, event) -> None:
        """Faz o frame interno acompanhar a largura visivel do canvas.

        No modo horizontal a largura natural do conteudo e preservada: a
        barra inferior permite alcancar o que ultrapassa o canvas.
        """
        try:
            if not self.horizontal:
                width = max(1, int(event.width))
                self.inner.configure(width=width)
                self.canvas.itemconfigure(self._window_id, width=width)
            self._refresh_scrollregion()
        except tk.TclError:
            pass

    def _refresh_scrollregion(self) -> None:
        try:
            region = self.canvas.bbox("all")
            if region:
                self.canvas.configure(scrollregion=region)
        except tk.TclError:
            pass

    # ---- roda do mouse --------------------------------------------------
    def _bind_wheel_crossings(self) -> None:
        """Inscreve <Enter>/<Leave> em todos os descendentes ja criados.

        Assim a roda arma mesmo quando o ponteiro entra direto sobre um
        Treeview/Text fundo, sem depender de o Tk repassar o cruzamento aos
        frames ancestrais.  Widgets novos sao apanhados no proximo
        <Configure> do inner.  O mesmo passe instala os guards de valor em
        Combobox/Spinbox.
        """
        stack = [self]
        while stack:
            widget = stack.pop()
            if widget not in self._wheel_crossing_widgets:
                self._wheel_crossing_widgets.add(widget)
                try:
                    widget.bind("<Enter>", self._arm_wheel, add="+")
                    widget.bind("<Leave>", self._maybe_disarm_wheel, add="+")
                except tk.TclError:
                    pass
            self._guard_wheel_value_widget(widget)
            try:
                stack.extend(widget.winfo_children())
            except tk.TclError:
                continue

    def _guard_wheel_value_widget(self, widget: tk.Misc) -> None:
        """Consome a roda em Combobox/Spinbox antes do binding de classe.

        O binding de instancia (tag do widget) roda antes da classe; o
        ``return "break"`` impede que o Tk troque o valor selecionado.  O
        marcador por widget evita duplicar o guard a cada <Enter>/<Configure>.
        """
        try:
            if widget.winfo_class() not in _WHEEL_VALUE_CLASSES:
                return
        except tk.TclError:
            return
        if getattr(widget, _GUARD_ATTRIBUTE, False):
            return
        records: list[tuple[str, str]] = []
        try:
            for sequence in _WHEEL_SEQUENCES:
                funcid = widget.bind(sequence, self._block_wheel, add="+")
                if funcid:
                    records.append((sequence, funcid))
            setattr(widget, _GUARD_ATTRIBUTE, True)
        except tk.TclError:
            for sequence, funcid in records:
                try:
                    widget.unbind(sequence, funcid)
                except tk.TclError:
                    pass
            return
        if records:
            self._wheel_guards[widget] = records

    def _block_wheel(self, _event=None):
        """Binding de instancia: a roda nao altera o valor do widget."""
        return "break"

    def _install_wheel_guards(self) -> None:
        """Percorre a arvore e garante os guards de Combobox/Spinbox."""
        stack = [self]
        while stack:
            widget = stack.pop()
            self._guard_wheel_value_widget(widget)
            try:
                stack.extend(widget.winfo_children())
            except tk.TclError:
                continue

    def _is_descendant(self, widget: tk.Misc | None) -> bool:
        """True se ``widget`` e este host ou esta dentro dele."""
        while widget is not None:
            if widget is self:
                return True
            widget = getattr(widget, "master", None)
        return False

    @staticmethod
    def _owns_wheel(widget: tk.Misc | None) -> bool:
        """True se o alvo (ou um ancestral) rola/consome a roda sozinho."""
        current = widget
        while current is not None:
            try:
                if current.winfo_class() in _WHEEL_OWNED_CLASSES:
                    return True
            except tk.TclError:
                return False
            current = getattr(current, "master", None)
        return False

    def _pointer_inside(self) -> bool:
        """True se o ponteiro esta sobre este host ou qualquer descendente."""
        try:
            x, y = self.winfo_pointerxy()
            widget = self.winfo_containing(x, y)
        except tk.TclError:
            return False
        return self._is_descendant(widget)

    def _arm_wheel(self, _event=None) -> None:
        """Inscreve a roda globalmente enquanto o ponteiro esta na area."""
        self._install_wheel_guards()
        if self._wheel_armed:
            return
        active = ScrollableFrame._active_wheel_host
        if active is not None and active is not self:
            try:
                active._disarm_wheel()
            except tk.TclError:
                pass
        ScrollableFrame._active_wheel_host = self
        self._wheel_armed = True
        for sequence in _WHEEL_SEQUENCES:
            try:
                previous = self.bind_all(sequence)
                self._saved_all[sequence] = previous
                self.bind_all(sequence, self._on_mousewheel, add="+")
            except tk.TclError:
                self._saved_all.pop(sequence, None)

    def _disarm_wheel(self, _event=None) -> None:
        """Remove as inscricoes globais e devolve as que existiam antes."""
        if not self._wheel_armed:
            return
        self._wheel_armed = False
        if ScrollableFrame._active_wheel_host is self:
            ScrollableFrame._active_wheel_host = None
        for sequence, previous in self._saved_all.items():
            try:
                if previous:
                    self.bind_all(sequence, previous)
                else:
                    self.unbind_all(sequence)
            except tk.TclError:
                pass
        self._saved_all.clear()

    def _maybe_disarm_wheel(self, _event=None) -> None:
        """So desativa quando o ponteiro realmente saiu da area."""
        if not self._wheel_armed:
            return
        if self._pointer_inside():
            return
        self._disarm_wheel()

    @staticmethod
    def _shift_pressed(event) -> bool:
        try:
            return bool(int(getattr(event, "state", 0) or 0) & 0x0001)
        except (TypeError, ValueError):
            return False

    def _on_mousewheel(self, event):
        # A inscricao e global apenas enquanto o ponteiro esta na area; ainda
        # assim confere o alvo para nunca rolar outra aba por engano.
        if not self._is_descendant(getattr(event, "widget", None)):
            return None
        # Treeview/Text/Listbox rolam o proprio conteudo; Combobox/Spinbox e
        # barras/escala tem a roda reservada ao widget.  Nao rolar a pagina.
        if self._owns_wheel(getattr(event, "widget", None)):
            return "break"
        try:
            # Em eventos <MouseWheel> o campo ``num`` chega como "??";
            # apenas Button-4/5 do X11 trazem um numero inteiro.
            try:
                number = int(getattr(event, "num", 0) or 0)
            except (TypeError, ValueError):
                number = 0
            if number == 4:
                steps = -1
            elif number == 5:
                steps = 1
            else:
                try:
                    delta = int(getattr(event, "delta", 0) or 0)
                except (TypeError, ValueError):
                    return "break"
                if delta == 0:
                    return "break"
                steps = max(1, abs(delta) // 120) * (-1 if delta > 0 else 1)
            if self.horizontal and self._shift_pressed(event):
                self.canvas.xview_scroll(steps, "units")
            else:
                self.canvas.yview_scroll(steps, "units")
        except tk.TclError:
            self._disarm_wheel()
        return "break"

    # ---- foco visivel ---------------------------------------------------
    def _content_offset(self, widget: tk.Misc) -> tuple[int, int] | None:
        """Deslocamento (x, y) do widget em relacao ao canto do inner."""
        offset_x = 0
        offset_y = 0
        current = widget
        while current is not None and current is not self.inner:
            offset_x += int(current.winfo_x())
            offset_y += int(current.winfo_y())
            current = getattr(current, "master", None)
        if current is not self.inner:
            return None
        return offset_x, offset_y

    def scroll_to_widget(self, widget: tk.Misc) -> bool:
        """Rola o canvas para deixar ``widget`` visivel em X e Y.

        Retorna True somente quando o widget ficou inteiramente dentro da
        area visivel (com tolerancia de 1 px para arredondamento do Tk).
        """
        try:
            if widget is None or not widget.winfo_exists():
                return False
            self.update_idletasks()
            offsets = self._content_offset(widget)
            if offsets is None:
                return False
            offset_x, offset_y = offsets
            region = self.canvas.bbox("all")
            if not region:
                return False
            left, top, right, bottom = (int(value) for value in region)
            total_w = max(1, right - left)
            total_h = max(1, bottom - top)
            visible_w = max(1, int(self.canvas.winfo_width()))
            visible_h = max(1, int(self.canvas.winfo_height()))
            width = max(1, int(widget.winfo_width()))
            height = max(1, int(widget.winfo_height()))

            target_x = offset_x - max(0, (visible_w - width) // 2)
            target_x = max(left, min(target_x, max(left, right - visible_w)))
            target_y = offset_y - max(0, (visible_h - height) // 2)
            target_y = max(top, min(target_y, max(top, bottom - visible_h)))

            if self.horizontal:
                self.canvas.xview_moveto((target_x - left) / total_w)
            self.canvas.yview_moveto((target_y - top) / total_h)
            self.update_idletasks()

            view_left = self.canvas.canvasx(0)
            view_top = self.canvas.canvasy(0)
            view_right = view_left + self.canvas.winfo_width()
            view_bottom = view_top + self.canvas.winfo_height()
            x_ok = offset_x >= view_left - 1 and offset_x + width <= view_right + 1
            y_ok = offset_y >= view_top - 1 and offset_y + height <= view_bottom + 1
            return bool(x_ok and y_ok)
        except (tk.TclError, TypeError, ValueError):
            return False

    # ---- limpeza --------------------------------------------------------
    def _on_destroy(self, event) -> None:
        """Desarma a roda global e remove os guards/marcadores do host."""
        if getattr(event, "widget", None) is not self:
            return
        try:
            self._disarm_wheel()
        except tk.TclError:
            pass
        for widget, records in list(self._wheel_guards.items()):
            for sequence, funcid in records:
                try:
                    widget.unbind(sequence, funcid)
                except tk.TclError:
                    pass
            try:
                delattr(widget, _GUARD_ATTRIBUTE)
            except AttributeError:
                pass
        self._wheel_guards.clear()
        self._wheel_crossing_widgets.clear()
