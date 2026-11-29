"""Widgets de la TUI, sin lógica de procesos ni de ficheros del sistema."""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass

from rich.text import Text
from textual.containers import Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import DataTable, Static

from vvm import audit, net, profiles
from vvm.console import ConsoleSnapshot, SerialConsole, key_to_bytes, span_style
from vvm.host_check import CheckResult
from vvm.session import IOStats, Session

_STATUS_STYLE = {"OK": "green", "WARN": "yellow", "FAIL": "bold red"}
_STATE_SYMBOL = {"viva": "●", "cerrando": "◐", "terminada": "○", "arrancando": "◌"}


def _format_kb(value: int) -> str:
    return f"{value} kB"


class CheckTable(DataTable):
    """Tabla P1-P10 con lo esencial; evidencia y remedio van al detalle."""

    def __init__(self) -> None:
        super().__init__(id="check-table", cursor_type="row", zebra_stripes=True)

    def load(self, results: Sequence[CheckResult]) -> None:
        self.clear(columns=True)
        self.add_columns("ID", "ESTADO", "COMPROBACIÓN")
        for result in results:
            self.add_row(
                result.id,
                result.status,
                result.vector,
                key=result.id,
            )


class SessionPanel(Static):
    """Panel de la sesión: estado, PID, I/O y memoria frente a la línea base."""

    can_focus = True

    def __init__(self, id: str = "session-panel") -> None:
        super().__init__(id=id, classes="session-panel")
        self.text = ""
        self.state = "arrancando"

    def update_state(self, state: str) -> None:
        self.state = state
        self.update(self.text)

    def show(
        self,
        session: Session,
        snapshot: audit.Snapshot | None,
        warnings: Sequence[CheckResult],
        *,
        wipe: bool,
        other_sessions: int = 0,
    ) -> None:
        """Compone el panel con la última muestra; nunca lee ficheros él mismo."""
        io: IOStats | None = session.io()
        lines: list[Text] = []
        if io is None:
            lines.append(Text("I/O: no disponible (el proceso ya no existe)."))
        else:
            write_style = "green" if io.write_bytes == 0 else "yellow"
            write = Text("write_bytes: ", style="bold")
            write.append(f"{io.write_bytes} B", style=write_style)
            lines.append(write)
            if io.write_bytes > 0 and session.config.image:
                if session.config.disk_mb == 0:
                    lines.append(
                        Text(
                            "  I/O del anfitrión con GUI — QEMU no tiene ningún "
                            "dispositivo de bloque abierto",
                            style="yellow",
                        )
                    )
                else:
                    lines.append(
                        Text(
                            "  I/O con GUI y disco de datos: no se puede "
                            "atribuir solo al anfitrión",
                            style="yellow",
                        )
                    )
            lines.append(
                Text(f"wchar: {io.wchar} B    rchar: {io.rchar} B")
            )
            lines.append(Text(f"read_bytes: {io.read_bytes} B"))

        if snapshot is not None and session.before is not None:
            shmem = snapshot.shmem_kb - session.before.shmem_kb
            mem = snapshot.mem_available_kb - session.before.mem_available_kb
            lines.append(Text(f"ΔShmem: {shmem:+d} kB    ΔMemAvailable: {mem:+d} kB"))
            new_entries = sorted(
                set(snapshot.shm_entries) - set(session.before.shm_entries)
            )
            lines.append(
                Text(
                    "Entradas nuevas en /dev/shm: "
                    + (", ".join(new_entries) if new_entries else "ninguna")
                )
            )
            if snapshot.memfds is None or session.before.memfds is None:
                lines.append(Text("Memfds del guest: no medidos"))
            else:
                new_memfds = {
                    name
                    for name in (
                        set(snapshot.memfds) - set(session.before.memfds)
                    )
                    if not audit.is_host_stack_memfd(name)
                }
                lines.append(
                    Text(
                        "Memfds del guest: "
                        + (
                            ", ".join(sorted(new_memfds))
                            if new_memfds
                            else "ninguno"
                        )
                    )
                )
        else:
            lines.append(Text("Memoria: medida no disponible."))

        if warnings:
            names = ", ".join(check.vector for check in warnings)
            lines.append(Text(f"Avisos del pre-chequeo: {names}"))
        if other_sessions > 0:
            lines.append(
                Text(
                    f"Otras sesiones vivas: {other_sessions} "
                    "(su actividad entra en el delta de Shmem)",
                    style="yellow",
                )
            )
        lines.append(Text(f"Wipe: {'sí' if wipe else 'no'}"))
        self.text = "\n".join(line.plain for line in lines)
        self.update(Text("\n").join(lines))


class ReportView(Static):
    """Informe completo, seleccionable y desplazable."""

    def __init__(
        self, report: str, *, id: str | None = None
    ) -> None:
        super().__init__(id=id or "report-view", markup=False, expand=True)
        self.report = report
        self.update(report)


@dataclass
class SessionRuntime:
    """Una VM de la TUI: sesión, consola, perfil y estado de la pestaña."""

    id: str
    label: str
    profile: profiles.Profile
    session: Session
    warnings: tuple[CheckResult, ...]
    console: SerialConsole
    wipe: bool = False
    report: str | None = None
    state: str = "viva"
    finishing: bool = False
    removing: bool = False
    pending_remove: bool = False
    stopped_at: float | None = None

    @property
    def display_label(self) -> str:
        """Etiqueta corta y única para la pestaña: perfil y cola del id."""
        tail = self.id.rsplit("-", 1)[-1]
        return f"{self.label} · {tail}" if tail != self.id else self.label


class ConsoleView(Static):
    """Pantalla VT100 de una sesión y captura de teclado hacia el guest."""

    can_focus = True

    def __init__(self, console: SerialConsole, *, id: str | None = None) -> None:
        super().__init__(id=id, markup=False, expand=True)
        self.console = console
        self.capture = False

    def enter_capture(self) -> None:
        self.capture = True
        self.add_class("capturing")
        self.border_title = "CAPTURA — Ctrl-G salir"
        self.focus()

    def leave_capture(self) -> None:
        self.capture = False
        self.remove_class("capturing")
        self.border_title = "Consola serie"

    def _render_rows(self) -> Text:
        snapshot: ConsoleSnapshot = self.console.snapshot()
        cursor_x, cursor_y = snapshot.cursor
        text = Text()
        for y, row in enumerate(snapshot.rows):
            x = 0
            for span in row:
                style = span_style(span)
                if (
                    snapshot.cursor_visible
                    and y == cursor_y
                    and x <= cursor_x < x + len(span.text)
                ):
                    offset = cursor_x - x
                    before = span.text[:offset]
                    cursor = span.text[offset : offset + 1]
                    after = span.text[offset + 1 :]
                    if before:
                        text.append(before, style=style)
                    text.append(cursor, style=(style + " reverse").strip())
                    if after:
                        text.append(after, style=style)
                else:
                    text.append(span.text, style=style)
                x += len(span.text)
            if y < len(snapshot.rows) - 1:
                text.append("\n")
        return text

    def render(self) -> Text:
        return self._render_rows()

    def refresh_view(self) -> None:
        if getattr(self.console, "paged", False):
            self.border_title = "HISTORIAL — rueda abajo para volver"
        elif self.capture:
            self.border_title = "CAPTURA — Ctrl-G salir"
        else:
            self.border_title = "Consola serie"
        self.refresh()

    def send(self, data: bytes) -> bool:
        """Envía al guest y repinta ya, sin esperar al timer de la consola."""
        sent = self.console.send(data)
        self.refresh_view()
        return sent

    def on_key(self, event) -> None:
        if not self.capture:
            return
        data = key_to_bytes(event.key, getattr(event, "character", None))
        if data:
            self.send(data)
        event.stop()
        event.prevent_default()

    def on_paste(self, event) -> None:
        """Pega en el guest solo con la consola en captura."""
        if not self.capture:
            return
        text = event.text.replace("\r\n", "\r").replace("\n", "\r")
        if text:
            self.send(text.encode("utf-8"))
        event.stop()
        event.prevent_default()

    def on_mouse_scroll_up(self, event) -> None:
        self.console.page_up()
        self.refresh_view()
        event.stop()

    def on_mouse_scroll_down(self, event) -> None:
        self.console.page_down()
        self.refresh_view()
        event.stop()


class SessionTab(Vertical):
    """Pestaña de una VM: cabecera, panel, consola y, al cerrar, informe."""

    def __init__(self, runtime: SessionRuntime) -> None:
        super().__init__(id=f"session-tab-{runtime.id}")
        self.runtime = runtime
        self._report_view: ReportView | None = None
        self._report_scroll: VerticalScroll | None = None
        self._showing_report = False

    def compose(self):
        suffix = self.runtime.id
        yield Static("", id=f"session-header-{suffix}", classes="session-header")
        yield Static("", id=f"session-meta-{suffix}", classes="session-meta")
        yield SessionPanel(id=f"session-panel-{suffix}")
        yield ConsoleView(
            self.runtime.console, id=f"console-{suffix}"
        )
        with VerticalScroll(classes="session-report"):
            yield ReportView("", id=f"report-view-{suffix}")
        yield Static("", id=f"console-hint-{suffix}", classes="console-hint")

    def on_mount(self) -> None:
        scroll = self.query_one(".session-report", VerticalScroll)
        scroll.display = False
        self._report_scroll = scroll
        self._report_view = self.query_one(ReportView)
        self._report_view.display = False
        self.query_one(SessionPanel).focus()
        self.refresh_view(None)
        self.refresh_console()

    # -- estado -----------------------------------------------------------

    @property
    def symbol(self) -> str:
        return _STATE_SYMBOL.get(self.runtime.state, "●")

    def _state(self) -> str:
        if self.runtime.report is not None:
            return "terminada"
        if self.runtime.finishing:
            return "cerrando"
        if not self.runtime.session.started:
            return "arrancando"
        if self.runtime.session.poll() is not None:
            return "terminada"
        return "viva"

    def _uptime(self) -> float:
        if self.runtime.session.started_at is None:
            return 0.0
        # Al terminar, el tiempo se congela: una VM parada no sigue sumando.
        end = self.runtime.stopped_at or time.monotonic()
        return max(0.0, end - self.runtime.session.started_at)

    def _header(self) -> str:
        session = self.runtime.session
        network = " + ".join(
            attachment.label for attachment in session.config.nets
        )
        return (
            f"{self.runtime.id} · {self.runtime.label} · "
            f"{self.runtime.state} · {self._uptime():.1f} s · "
            f"{session.config.mem_mb} MB · PID "
            f"{session.pid if session.running else '—'}\n"
            f"red: {network or 'none'}"
        )

    def _meta(self) -> str:
        console = self.runtime.console
        if console.bytes_received:
            console_state = "consola con salida"
        elif self.runtime.session.config.image:
            console_state = "consola sin datos"
        else:
            console_state = (
                "consola sin datos (el guest no tiene getty en ttyS0)"
            )
        parts = [console_state]
        if self.runtime.session.config.image:
            parts.append("ventana GTK")
        elif self.runtime.session.config.guest_ip:
            parts.append(f"ip={self.runtime.session.config.guest_ip}")
        else:
            kinds = {
                attachment.kind
                for attachment in self.runtime.session.config.nets
            }
            has_dhcp = "nat" in kinds or any(
                attachment.kind == "bridge"
                and attachment.bridge_class != "hostonly"
                for attachment in self.runtime.session.config.nets
            )
            if has_dhcp:
                parts.append(
                    "sin ip=: el guest pide DHCP (ip=dhcp o ip addr add …)"
                )
            elif "lab" in kinds:
                parts.append(
                    "sin ip=: ip link set eth0 up; "
                    "ip addr add 10.9.9.10/24 dev eth0"
                )
            elif any(
                attachment.kind == "bridge"
                and attachment.bridge_class == "hostonly"
                for attachment in self.runtime.session.config.nets
            ):
                parts.append(
                    "sin ip=: ip link set eth0 up; "
                    f"ip addr add {net.hostonly_guest_hint()} dev eth0"
                )
            else:
                parts.append("sin red")
        return " · ".join(parts)

    def refresh_view(self, snapshot: audit.Snapshot | None) -> None:
        self.runtime.state = self._state()
        try:
            panel = self.query_one(SessionPanel)
        except NoMatches:
            # El timer puede adelantar al montaje de los hijos de la pestaña.
            return
        panel.state = self.runtime.state
        panel.show(
            self.runtime.session,
            snapshot,
            self.runtime.warnings,
            wipe=self.runtime.wipe,
            other_sessions=max(0, self._other_sessions()),
        )
        try:
            self.query_one(f"#session-header-{self.runtime.id}", Static).update(
                self._header()
            )
            self.query_one(f"#session-meta-{self.runtime.id}", Static).update(
                self._meta()
            )
            hint = self.query_one(f"#console-hint-{self.runtime.id}", Static)
            if self.runtime.report is not None:
                pass  # lo gobierna `_apply_view` con el estado consola/informe
            elif self._console_view().capture:
                # Con captura el borde verde y su título ya lo dicen todo.
                hint.display = False
            else:
                hint.display = True
                hint.update("enter o Ctrl-G: consola · rueda: historial")
        except NoMatches:
            return
        if self.runtime.report is not None:
            self._apply_view(focus=False)

    def _other_sessions(self) -> int:
        app = self.app
        sessions = getattr(app, "sessions", {})
        return len(
            [
                key
                for key, runtime in sessions.items()
                if key != self.runtime.id and runtime.session.running
            ]
        )

    def _console_view(self) -> ConsoleView:
        return self.query_one(ConsoleView)

    def refresh_console(self) -> None:
        if self.runtime.report is not None and self._showing_report:
            return
        try:
            self._console_view().refresh_view()
        except NoMatches:
            return

    def mark_finishing(self) -> None:
        self.runtime.finishing = True
        self.runtime.state = "cerrando"
        try:
            self.query_one(f"#session-header-{self.runtime.id}", Static).update(
                self._header()
            )
            self.query_one(SessionPanel).update_state("cerrando")
        except NoMatches:
            return

    def show_report(self, report: str) -> None:
        self.runtime.finishing = False
        self.runtime.report = report
        self.runtime.state = "terminada"
        self._showing_report = True
        try:
            if self._report_view is None:
                self._report_view = self.query_one(ReportView)
            scroll = self._report_scroll
            if scroll is None:
                scroll = self.query_one(
                    ".session-report", VerticalScroll
                )
                self._report_scroll = scroll
            self._report_view.update(report)
            self._apply_view()
            self.query_one(f"#session-header-{self.runtime.id}", Static).update(
                self._header()
            )
            self.query_one(SessionPanel).update_state("terminada")
        except NoMatches:
            # La pestaña aún se está montando: `on_mount` pintará el informe.
            return

    def toggle_report(self) -> bool:
        """Alterna informe y consola; devuelve True si se ve el informe."""
        if self.runtime.report is None:
            return False
        self._showing_report = not self._showing_report
        self._apply_view()
        return self._showing_report

    def _apply_view(self, *, focus: bool = True) -> None:
        """Pinta consola o informe (y su pista) según `_showing_report`.

        `focus=False` repinta sin mover el foco: lo usa el refresco periódico de
        métricas, que si no devuelve el foco al informe de una VM terminada cada
        segundo y la pestaña activa vuelve a la suya sola.
        """
        if self.runtime.report is None:
            return
        scroll = self._report_scroll
        view = self._report_view
        if scroll is None or view is None:
            return
        try:
            console = self._console_view()
            hint = self.query_one(f"#console-hint-{self.runtime.id}", Static)
        except NoMatches:
            return
        showing = self._showing_report
        view.display = showing
        scroll.display = showing
        console.display = not showing
        hint.display = True
        if showing:
            hint.update("informe · r: consola · q cierra la pestaña")
            if focus:
                scroll.focus()
        else:
            hint.update("consola · r: informe · q cierra la pestaña")
            console.refresh_view()
            if focus:
                console.focus()

    def toggle_wipe(self) -> bool:
        self.runtime.wipe = not self.runtime.wipe
        self.refresh_view(None)
        return self.runtime.wipe

    def enter_capture(self) -> None:
        if self.runtime.report is not None:
            return
        self._console_view().enter_capture()

    def leave_capture(self) -> None:
        self._console_view().leave_capture()

    def on_key(self, event) -> None:
        if event.key == "enter" and not self._console_view().capture:
            self.enter_capture()
            event.stop()
            event.prevent_default()
