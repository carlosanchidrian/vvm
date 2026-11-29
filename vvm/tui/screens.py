"""Pantallas de la TUI: perfiles, pre-chequeo, sesión e informe."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Select,
    Static,
    TabbedContent,
    TabPane,
)

from vvm import audit, profiles, vm
from vvm.host_check import CheckResult
from vvm.session import Session

from .widgets import (
    CheckTable,
    ReportView,
    SessionPanel,
    SessionRuntime,
    SessionTab,
)


def _blocking(results: Sequence[CheckResult]) -> list[CheckResult]:
    return [
        result
        for result in results
        if result.status == "FAIL" and result.blocking
    ]


def _warnings(results: Sequence[CheckResult]) -> list[CheckResult]:
    return [result for result in results if result.status != "OK"]


def _split_values(text: str) -> tuple[str, ...]:
    """Separa la lista escrita en el formulario: comas o espacios."""
    return tuple(part for part in text.replace(",", " ").split() if part)


def fill_profile_table(
    table: DataTable,
    profiles_file: profiles.Profiles,
    *,
    running: Mapping[str, int] | None = None,
) -> list[str]:
    """Rellena la tabla de perfiles y devuelve los nombres en el orden de filas.

    La usan la pantalla completa de perfiles y el selector en superposición, para
    que las dos enseñen las mismas columnas y el mismo orden. El perfil por
    defecto se marca con ★ en el nombre; `running` añade la columna EN MARCHA
    (solo el selector, que puede abrirse con VMs vivas).
    """
    names = sorted(profiles_file.profiles)
    columns = ["NOMBRE", "FUENTE", "RAM", "DISCO", "WIPE"]
    if running is not None:
        columns.append("EN MARCHA")
    table.add_columns(*columns)
    for name in names:
        profile = profiles_file.profiles[name]
        row = [
            f"{profile.name} ★" if profiles_file.default == name else profile.name,
            profile.source,
            f"{profile.mem_mb} MB",
            f"{profile.disk_mb} MB",
            "sí" if profile.wipe else "no",
        ]
        if running is not None:
            count = running.get(name, 0)
            row.append(str(count) if count else "")
        table.add_row(*row, key=name)
    return names


class ProfilesScreen(Screen):
    """Lista de perfiles con la fuente, RAM, disco y wipe de cada uno."""

    BINDINGS = [
        ("enter", "start", "Arrancar"),
        ("c", "check", "Pre-chequeo"),
        ("n", "new", "Nuevo perfil"),
        ("e", "edit", "Editar"),
        ("d", "delete", "Eliminar"),
        ("a", "last_report", "Último informe"),
        ("escape", "quit", "Volver/Salir"),
        Binding("q", "quit", "Salir", show=False),
    ]

    def __init__(
        self,
        profiles_file: profiles.Profiles,
        *,
        selected: str | None = None,
        warning: str | None = None,
    ) -> None:
        super().__init__()
        self.profiles_file = profiles_file
        self.selected = selected
        self.warning = warning
        self.names = sorted(profiles_file.profiles)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("Perfiles de escenario", id="profiles-title")
        yield DataTable(id="profile-table", cursor_type="row", zebra_stripes=True)
        yield Static("", id="profiles-path")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#profile-table", DataTable)
        self.names = fill_profile_table(table, self.profiles_file)
        if self.selected in self.names:
            table.move_cursor(row=self.names.index(self.selected))
        if self.names:
            table.focus()

        message = f"Fichero: {self.profiles_file.path}"
        if self.profiles_file.default in self.names:
            message += f" · ★ por defecto: {self.profiles_file.default}"
        if not self.names:
            message += "\nNo hay perfiles todavía. Pulsa n para crear el primero."
        if self.warning:
            message += f"\nAviso: {self.warning}"
            self.app.notify(self.warning, severity="warning")
        self.query_one("#profiles-path", Static).update(message)

    def _current_name(self) -> str | None:
        if not self.names:
            return None
        table = self.query_one("#profile-table", DataTable)
        row = table.cursor_row
        if row is None or not (0 <= row < len(self.names)):
            return None
        return self.names[row]

    def _current_profile(self) -> profiles.Profile | None:
        name = self._current_name()
        return self.profiles_file.profiles.get(name) if name else None

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "profile-table":
            event.stop()
            self.action_start()

    def action_start(self) -> None:
        profile = self._current_profile()
        if profile is None:
            self.app.notify("No hay ningún perfil seleccionado", severity="warning")
            return
        self.app.open_precheck(profile, check_only=False)

    def action_check(self) -> None:
        profile = self._current_profile()
        if profile is None:
            self.app.notify("No hay ningún perfil seleccionado", severity="warning")
            return
        self.app.open_precheck(profile, check_only=True)

    def action_last_report(self) -> None:
        self.app.show_last_report()

    def action_new(self) -> None:
        self.app.open_profile_form()

    def action_edit(self) -> None:
        profile = self._current_profile()
        if profile is None:
            self.app.notify("No hay ningún perfil seleccionado", severity="warning")
            return
        self.app.open_profile_form(profile)

    def action_delete(self) -> None:
        profile = self._current_profile()
        if profile is None:
            self.app.notify("No hay ningún perfil seleccionado", severity="warning")
            return
        self.app.confirm_delete(profile)

    def action_quit(self) -> None:
        self.app.quit_or_return()


class ProfileFormScreen(Screen):
    """Formulario para crear o editar un perfil y guardarlo en el TOML."""

    BINDINGS = [
        ("ctrl+s", "save", "Guardar"),
        ("escape", "cancel", "Cancelar"),
        ("q", "cancel", "Cancelar"),
    ]

    def __init__(
        self,
        profiles_file: profiles.Profiles,
        *,
        profile: profiles.Profile | None = None,
    ) -> None:
        super().__init__()
        self.profiles_file = profiles_file
        self.editing = profile

    def compose(self) -> ComposeResult:
        editing = self.editing
        yield Header(show_clock=True)
        yield Static(
            f"Editar perfil {editing.name}" if editing else "Nuevo perfil",
            id="form-title",
        )
        with VerticalScroll(id="form-scroll"):
            yield Label("Nombre")
            yield Input(
                value=editing.name if editing else "",
                placeholder="kali",
                id="profile-name",
                disabled=editing is not None,
            )
            yield Label("Fuente de arranque")
            yield Select(
                [("ISO (live)", "iso"), ("kernel + initrd", "kernel")],
                value="iso" if editing is None or editing.image else "kernel",
                id="profile-source",
                allow_blank=False,
            )
            yield Label("Imagen ISO")
            yield Input(
                value=editing.image or "" if editing else "",
                placeholder="~/isos/live.iso",
                id="profile-image",
            )
            yield Label("Kernel")
            yield Input(
                value=editing.kernel or "" if editing else "",
                placeholder="~/vmlinuz",
                id="profile-kernel",
            )
            yield Label("Initrd")
            yield Input(
                value=editing.initrd or "" if editing else "",
                placeholder="~/initramfs",
                id="profile-initrd",
            )
            yield Label("RAM (MB)")
            yield Input(
                value=str(editing.mem_mb if editing else 512),
                id="profile-mem",
            )
            yield Label("Disco (MB)")
            yield Input(
                value=str(editing.disk_mb if editing else 256),
                id="profile-disk",
            )
            yield Label("CPUs")
            yield Input(
                value=str(editing.cpus if editing else 1),
                id="profile-cpus",
            )
            yield Label("Red (nat, lab:<segmento>, bridge[:<puente>])")
            yield Input(
                value=", ".join(editing.net) if editing else "",
                placeholder="lab:red1, nat",
                id="profile-net",
            )
            yield Label("Publicar (solo nat)")
            yield Input(
                value=", ".join(editing.publish) if editing else "",
                placeholder="8080:80",
                id="profile-publish",
            )
            yield Label("IP del guest (solo kernel)")
            yield Input(
                value=(editing.guest_ip or "") if editing else "",
                placeholder="dhcp o 10.9.9.10/24",
                id="profile-guest-ip",
            )
            yield Label("Log serie (solo CLI; la TUI no lo usa)")
            yield Input(
                value=editing.serial_log or "" if editing else "",
                placeholder="~/vvm-logs/serie.log",
                id="profile-log",
            )
            yield Checkbox(
                "Headless (solo kernel)",
                value=bool(editing.headless) if editing else False,
                id="profile-headless",
            )
            yield Checkbox(
                "Wipe al cerrar",
                value=bool(editing.wipe) if editing else False,
                id="profile-wipe",
            )
            yield Checkbox(
                "Perfil por defecto (el que abre el selector)",
                value=(
                    (editing is not None and self.profiles_file.default == editing.name)
                    or (editing is None and self.profiles_file.default is None)
                ),
                id="profile-default",
            )
        yield Static("", id="form-error")
        with Horizontal(id="form-buttons"):
            yield Button("Guardar", id="save", variant="primary")
            yield Button("Cancelar", id="cancel")
        yield Footer()

    def _apply_source(self) -> None:
        """Atenúa los campos que no aplican a la fuente elegida."""
        iso = str(self.query_one("#profile-source", Select).value) == "iso"
        for selector in (
            "#profile-kernel",
            "#profile-initrd",
            "#profile-guest-ip",
            "#profile-headless",
        ):
            self.query_one(selector).disabled = iso
        self.query_one("#profile-image", Input).disabled = not iso

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "profile-source":
            self._apply_source()

    def on_mount(self) -> None:
        self._apply_source()
        name = self.query_one("#profile-name", Input)
        if name.disabled:
            self.query_one("#profile-source", Select).focus()
        else:
            name.focus()

    def _int_field(self, selector: str, label: str) -> int:
        raw = self.query_one(selector, Input).value.strip()
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{label} debe ser un número entero: {raw!r}") from None
        if value < 0 or (value == 0 and selector != "#profile-disk"):
            raise ValueError(f"{label} debe ser mayor que cero: {value}")
        return value

    def _build_profile(self) -> profiles.Profile:
        name = self.query_one("#profile-name", Input).value.strip()
        if not name:
            raise ValueError("El nombre del perfil no puede estar vacío")
        if self.editing is not None:
            name = self.editing.name
        elif name in self.profiles_file.profiles:
            raise ValueError(
                f"Ya existe un perfil {name!r}; elige otro nombre"
            )

        source = str(self.query_one("#profile-source", Select).value)
        image = self.query_one("#profile-image", Input).value.strip()
        kernel = self.query_one("#profile-kernel", Input).value.strip()
        initrd = self.query_one("#profile-initrd", Input).value.strip()
        serial_log = self.query_one("#profile-log", Input).value.strip()
        headless = self.query_one("#profile-headless", Checkbox).value
        wipe = self.query_one("#profile-wipe", Checkbox).value
        net_values = _split_values(
            self.query_one("#profile-net", Input).value
        )
        publish_values = _split_values(
            self.query_one("#profile-publish", Input).value
        )
        guest_ip = self.query_one("#profile-guest-ip", Input).value.strip()
        if source == "iso":
            guest_ip = ""

        if source == "iso":
            if not image:
                raise ValueError("La fuente ISO necesita una ruta de imagen")
            kernel = ""
            initrd = ""
            if headless:
                raise ValueError("El modo ISO no admite headless")
        else:
            if not kernel or not initrd:
                raise ValueError("La fuente kernel necesita kernel e initrd")
            image = ""
            if headless and not serial_log:
                raise ValueError("Headless necesita un log serie")

        profile = profiles.Profile(
            name=name,
            image=image or None,
            kernel=kernel or None,
            initrd=initrd or None,
            mem_mb=self._int_field("#profile-mem", "La RAM"),
            disk_mb=self._int_field("#profile-disk", "El disco"),
            cpus=self._int_field("#profile-cpus", "Las CPUs"),
            headless=headless,
            serial_log=serial_log or None,
            wipe=wipe,
            net=net_values,
            publish=publish_values,
            no_uplink=(
                self.editing.no_uplink
                if self.editing is not None and "nat" in net_values
                else False
            ),
            nic_model=(
                self.editing.nic_model
                if self.editing is not None
                else "virtio"
            ),
            guest_ip=guest_ip or None,
        )
        vm._validate_config(profile.to_config())
        return profile

    def _show_error(self, message: str) -> None:
        self.query_one("#form-error", Static).update(f"Error: {message}")

    def action_save(self) -> None:
        want_default = self.query_one("#profile-default", Checkbox).value
        try:
            profile = self._build_profile()
            if self.editing is None:
                saved = profiles.add_profile(self.profiles_file.path, profile)
            else:
                saved = profiles.update_profile(
                    self.profiles_file.path, profile
                )
        except (ValueError, OSError, profiles.ProfilesError) as exc:
            self._show_error(str(exc))
            return
        try:
            if want_default and saved.default != profile.name:
                saved = profiles.set_default(saved.path, profile.name)
            elif not want_default and saved.default == profile.name:
                saved = profiles.set_default(saved.path, None)
        except (OSError, profiles.ProfilesError) as exc:
            self._show_error(str(exc))
            return
        self.app.show_profiles(profiles_file=saved, selected=profile.name)

    def action_cancel(self) -> None:
        self.app.pop_screen()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self.action_save()
        elif event.button.id == "cancel":
            self.action_cancel()


class DeleteProfileScreen(Screen):
    """Confirmación antes de borrar un perfil del TOML."""

    BINDINGS = [
        ("escape", "cancel", "Cancelar"),
    ]

    def __init__(
        self,
        profile: profiles.Profile,
        profiles_file: profiles.Profiles,
    ) -> None:
        super().__init__()
        self.profile = profile
        self.profiles_file = profiles_file

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Vertical(id="delete-box"):
            yield Static(
                f"¿Eliminar el perfil {self.profile.name!r}?",
                id="delete-title",
            )
            yield Static(
                f"Se borrará de {self.profiles_file.path}. "
                "Esta acción no se puede deshacer.",
                id="delete-text",
            )
            yield Static("", id="delete-error")
            with Horizontal(id="delete-buttons"):
                yield Button(
                    "Sí, eliminar", id="delete-yes", variant="error"
                )
                yield Button("Cancelar", id="delete-no")
        yield Footer()

    def on_mount(self) -> None:
        # Cancelar con el foco: borrar exige tabular al botón rojo y pulsar enter.
        self.query_one("#delete-no", Button).focus()

    def action_confirm(self) -> None:
        previous_default = self.profiles_file.default
        try:
            saved = profiles.delete_profile(
                self.profiles_file.path, self.profile.name
            )
        except (OSError, profiles.ProfilesError) as exc:
            self.query_one("#delete-error", Static).update(f"Error: {exc}")
            return
        if previous_default == self.profile.name:
            if saved.default is None:
                self.app.notify("No queda ningún perfil por defecto")
            else:
                self.app.notify(
                    f"El perfil por defecto pasa a ser {saved.default!r}"
                )
        self.app.show_profiles(profiles_file=saved)

    def action_cancel(self) -> None:
        self.app.pop_screen()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "delete-yes":
            self.action_confirm()
        elif event.button.id == "delete-no":
            self.action_cancel()


@dataclass(frozen=True)
class PickedProfile:
    """Resultado del selector: arrancar un perfil o ir a gestionarlos."""

    name: str | None = None
    manage: bool = False


class ProfilePickerScreen(ModalScreen["PickedProfile | None"]):
    """Selector de perfil en superposición: las pestañas siguen a la vista.

    Es el botón «casa» de la barra superior. Arranca otra VM sin salir del centro
    de control, así que las sesiones vivas no desaparecen de la pantalla.
    """

    BINDINGS = [
        ("enter", "pick", "Arrancar"),
        ("p", "manage", "Gestionar perfiles"),
        ("escape", "cancel", "Volver"),
        ("q", "cancel", "Volver"),
    ]

    def __init__(
        self,
        profiles_file: profiles.Profiles,
        *,
        selected: str | None = None,
        running: Mapping[str, int] | None = None,
    ) -> None:
        super().__init__()
        self.profiles_file = profiles_file
        self.selected = selected
        self.running: Mapping[str, int] = running or {}
        self.names: list[str] = []
        total = sum(self.running.values())
        subtitle = (
            f"{total} VM(s) en marcha, siguen a la vista"
            if total
            else "No hay VMs vivas"
        )
        if selected and self.running.get(selected):
            subtitle += (
                f" · {selected} ya tiene {self.running[selected]} en marcha"
            )
        self.subtitle = subtitle

    def compose(self) -> ComposeResult:
        with Vertical(id="picker-box"):
            yield Static("Arrancar una VM", id="picker-title")
            yield Static(self.subtitle, id="picker-sub")
            yield DataTable(id="picker-table", cursor_type="row", zebra_stripes=True)
            yield Static(
                "enter: arrancar · p: gestionar perfiles · esc: volver · "
                "★ perfil por defecto",
                id="picker-hint",
            )

    def on_mount(self) -> None:
        table = self.query_one("#picker-table", DataTable)
        self.names = fill_profile_table(
            table, self.profiles_file, running=self.running
        )
        if self.selected in self.names:
            table.move_cursor(row=self.names.index(self.selected))
        if self.names:
            table.focus()

    def _current_name(self) -> str | None:
        if not self.names:
            return None
        table = self.query_one("#picker-table", DataTable)
        row = table.cursor_row
        if row is None or not (0 <= row < len(self.names)):
            return None
        return self.names[row]

    def action_pick(self) -> None:
        name = self._current_name()
        if name is None:
            self.app.notify("No hay ningún perfil seleccionado", severity="warning")
            return
        self.dismiss(PickedProfile(name=name))

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """`enter` sobre la tabla lo consume DataTable: arrancar desde su evento."""
        event.stop()
        name = str(event.row_key.value) if event.row_key.value else None
        if name:
            self.dismiss(PickedProfile(name=name))
        else:  # pragma: no cover - la tabla siempre lleva key=nombre
            self.action_pick()

    def action_manage(self) -> None:
        self.dismiss(PickedProfile(manage=True))

    def action_cancel(self) -> None:
        self.dismiss(None)


class PreCheckScreen(Screen):
    """P1-P10 del perfil, con la opción de seguir o forzar."""

    BINDINGS = [
        ("enter", "continue", "Seguir"),
        ("f", "force", "Forzar"),
        ("r", "repeat", "Repetir"),
        ("escape", "back", "Volver"),
        ("q", "quit", "Salir"),
    ]

    def __init__(
        self,
        profile: profiles.Profile,
        *,
        check_only: bool = False,
    ) -> None:
        super().__init__()
        self.profile = profile
        self.check_only = check_only
        self.results: tuple[CheckResult, ...] = ()
        self.config: vm.VmConfig | None = None
        self.error: str | None = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("", id="precheck-title")
        yield CheckTable()
        yield Static("", id="check-detail")
        yield Static("", id="precheck-verdict")
        yield Footer()

    def on_mount(self) -> None:
        self.reload()

    def _by_id(self) -> dict[str, CheckResult]:
        return {result.id: result for result in self.results}

    def _show_detail(self, check_id: str | None) -> None:
        """Evidencia y remedio completos del check seleccionado."""
        detail = self.query_one("#check-detail", Static)
        result = self._by_id().get(check_id or "")
        if result is None:
            detail.update("")
            return
        handle = f"{result.id} · {result.vector}"
        lines = [handle, f"Evidencia: {result.evidence}"]
        if result.status != "OK" and result.remediation:
            lines.append(f"Remedio: {result.remediation}")
        detail.update("\n".join(lines))

    def on_data_table_row_highlighted(
        self, event: DataTable.RowHighlighted
    ) -> None:
        if event.data_table.id == "check-table":
            value = event.row_key.value
            self._show_detail(str(value) if value else None)

    def reload(self) -> None:
        self.query_one("#precheck-title", Static).update(
            f"Pre-chequeo del perfil {self.profile.name}"
        )
        try:
            config, results = self.app.precheck(self.profile)
        except (OSError, ValueError, RuntimeError) as exc:
            self.error = str(exc)
            self.results = ()
            self.config = None
            self.query_one(CheckTable).load([])
            self.query_one("#check-detail", Static).update("")
            self.query_one("#precheck-verdict", Static).update(f"Error: {exc}")
            self.refresh_bindings()
            return

        self.error = None
        self.config = config
        self.results = tuple(results)
        table = self.query_one(CheckTable)
        table.load(results)
        self._show_detail(None)
        if results:
            first_bad = next(
                (i for i, result in enumerate(results) if result.status != "OK"),
                0,
            )
            table.move_cursor(row=first_bad)

        blocking = _blocking(results)
        warnings = _warnings(results)
        if blocking:
            detail = "; ".join(
                f"{result.id} · {result.vector}: {result.evidence}"
                for result in blocking[:2]
            )
            if len(blocking) > 2:
                detail += f"; +{len(blocking) - 2} más"
            base = (
                f"NO apto: {len(blocking)} fallo(s) bloqueante(s). {detail}."
            )
            hint = " Pulsa f para forzar y arrancar."
        elif warnings:
            base = f"Apto para arrancar, con {len(warnings)} aviso(s)."
            hint = " Pulsa enter para seguir."
        else:
            base = "Apto para arrancar."
            hint = " Pulsa enter para seguir."
        if self.check_only:
            verdict = f"Solo consulta. {base} Enter vuelve a la lista."
        else:
            verdict = base + hint
        self.query_one("#precheck-verdict", Static).update(verdict)
        self.refresh_bindings()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "check-table":
            event.stop()
            self.action_continue()

    def check_action(
        self, action: str, parameters: tuple[object, ...]
    ) -> bool | None:
        """«Forzar» solo tiene sentido si hay algo bloqueante y se va a arrancar."""
        if action == "force" and (
            self.check_only or not _blocking(self.results)
        ):
            return False
        return True

    def action_continue(self) -> None:
        if self.check_only:
            self.app.pop_screen()
            return
        if self.config is None or not self.results:
            self.app.notify("No hay un pre-chequeo válido", severity="warning")
            return
        if _blocking(self.results):
            self.app.notify(
                "Hay fallos bloqueantes: pulsa f para forzar", severity="warning"
            )
            return
        self.app.start_session(self.profile, self.config, self.results, forced=False)

    def action_force(self) -> None:
        if self.check_only:
            self.app.notify(
                "Este pre-chequeo no arranca la VM; vuelve y pulsa enter",
                severity="warning",
            )
            return
        if self.config is None:
            self.app.notify("No hay un pre-chequeo válido", severity="warning")
            return
        if not _blocking(self.results):
            # Sin fallos no hay nada que forzar: es un «seguir» normal.
            self.action_continue()
            return
        self.app.start_session(self.profile, self.config, self.results, forced=True)

    def action_repeat(self) -> None:
        self.reload()

    def action_back(self) -> None:
        self.app.pop_screen()

    def action_quit(self) -> None:
        self.app.quit_or_return()


class MainScreen(Screen):
    """Centro de control multi-VM: barra superior, pestañas y cierre total."""

    BINDINGS = [
        ("q", "close_active", "Cerrar VM"),
        ("n", "new_vm", "Nueva VM"),
        ("p", "manage_profiles", "Perfiles"),
        ("s", "stop_vm", "Parar"),
        ("w", "toggle_wipe", "Wipe"),
        ("r", "report", "Informe"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.tabs_by_id: dict[str, SessionTab] = {}
        self.pane_order: list[str] = []

    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Button(
                "⌂",
                id="home",
                tooltip="Menú de VMs (perfiles)",
            )
            yield Static("VVM · 0 VMs", id="topbar-title")
            yield Button(
                "✖",
                id="close-all",
                variant="error",
                tooltip="Cerrar todas las VM y hacer wipe (Ctrl-Q)",
            )
        yield Static("sin VMs · n abre perfiles", id="empty-state")
        yield HorizontalScroll(id="tabstrip")
        yield TabbedContent(id="session-tabs")
        yield Footer()

    def on_mount(self) -> None:
        self._update_empty()

    @property
    def is_ready(self) -> bool:
        """True cuando la barra superior y las pestañas ya están compuestas."""
        try:
            self.query_one("#topbar-title", Static)
            self.query_one("#tabstrip", HorizontalScroll)
            self.query_one(TabbedContent)
        except NoMatches:
            return False
        return True

    # -- pestañas ---------------------------------------------------------

    def _pane_id(self, runtime_id: str) -> str:
        return f"pane-{runtime_id}"

    async def add_session(self, runtime: SessionRuntime) -> None:
        tabs = self.query_one(TabbedContent)
        pane = TabPane(
            runtime.display_label,
            SessionTab(runtime),
            id=self._pane_id(runtime.id),
        )
        await tabs.add_pane(pane)
        tab = pane.query_one(SessionTab)
        self.tabs_by_id[runtime.id] = tab
        self.pane_order.append(runtime.id)
        tabs.active = self._pane_id(runtime.id)
        await self._add_tab_buttons(runtime, tab)
        self._focus_tab(runtime.id)
        self.call_after_refresh(self._focus_tab, runtime.id)
        self._update_empty()

    async def remove_session(self, runtime_id: str) -> None:
        pane_id = self._pane_id(runtime_id)
        self.tabs_by_id.pop(runtime_id, None)
        if runtime_id in self.pane_order:
            self.pane_order.remove(runtime_id)
        if pane_id in [pane.id for pane in self.query(TabPane)]:
            await self.query_one(TabbedContent).remove_pane(pane_id)
        item = self._tab_item(runtime_id)
        if item is not None:
            await item.remove()
        if self.pane_order:
            active = self.active_runtime_id() or self.pane_order[0]
            self._focus_tab(active)
        self._update_empty()

    def tab_for(self, runtime_id: str) -> SessionTab | None:
        return self.tabs_by_id.get(runtime_id)

    def _tab_item(self, runtime_id: str) -> Horizontal | None:
        try:
            return self.query_one(f"#tabitem-{runtime_id}", Horizontal)
        except NoMatches:
            return None

    async def _add_tab_buttons(self, runtime: SessionRuntime, tab: SessionTab) -> None:
        """Pestaña con forma de navegador: etiqueta que activa y ✕ que cierra."""
        strip: Horizontal | None = None
        for _ in range(100):
            try:
                strip = self.query_one("#tabstrip", HorizontalScroll)
                break
            except NoMatches:
                if not self.is_mounted:
                    return
                await asyncio.sleep(0.01)
        if strip is None:  # pragma: no cover - pantalla desmontada
            return
        item = Horizontal(
            Button(
                runtime.display_label,
                id=f"tabbtn-{runtime.id}",
                classes="tabbtn",
                tooltip=f"{runtime.id} · {runtime.state}",
            ),
            Button(
                "✕",
                id=f"tabclose-{runtime.id}",
                classes="tabclose",
                tooltip=f"Cerrar {runtime.label} (igual que q)",
            ),
            id=f"tabitem-{runtime.id}",
            classes="tabitem",
        )
        await strip.mount(item)
        self._mark_active_tab()
        self.call_after_refresh(self._mark_active_tab)

    def _mark_active_tab(self) -> None:
        active = self.active_runtime_id()
        for runtime_id in self.tabs_by_id:
            for widget_id in (f"#tabbtn-{runtime_id}", f"#tabclose-{runtime_id}"):
                try:
                    widget = self.query_one(widget_id, Button)
                except NoMatches:
                    continue
                widget.set_class(runtime_id == active, "active-tab")

    def activate_runtime(self, runtime_id: str) -> None:
        if runtime_id not in self.tabs_by_id:
            return
        self.query_one(TabbedContent).active = self._pane_id(runtime_id)
        self._mark_active_tab()
        self._focus_tab(runtime_id)
        self.call_after_refresh(self._focus_tab, runtime_id)

    def active_tab(self) -> SessionTab | None:
        runtime_id = self.active_runtime_id()
        return self.tabs_by_id.get(runtime_id) if runtime_id else None

    def active_runtime_id(self) -> str | None:
        tabs = self.query_one(TabbedContent)
        active = tabs.active
        if not active:
            return None
        runtime_id = active.removeprefix("pane-")
        return runtime_id if runtime_id in self.tabs_by_id else None

    def _focus_tab(self, runtime_id: str) -> None:
        """El foco debe caer en la pestaña visible, no en una oculta."""
        tab = self.tabs_by_id.get(runtime_id)
        if tab is None or not tab.is_mounted:
            return
        try:
            tab.query_one(SessionPanel).focus()
        except NoMatches:
            self.call_after_refresh(self._focus_tab, runtime_id)

    def _focus_active(self) -> None:
        runtime_id = self.active_runtime_id()
        if runtime_id is not None:
            self._focus_tab(runtime_id)

    def on_tabbed_content_tab_activated(
        self, event: TabbedContent.TabActivated
    ) -> None:
        """Al activar una pestaña, el foco va a su panel aunque llegue tarde."""
        self._mark_active_tab()
        self.call_after_refresh(self._focus_active)

    def update_tab_label(self, runtime_id: str) -> None:
        tab = self.tabs_by_id.get(runtime_id)
        if tab is None:
            return
        try:
            content_tab = self.query_one(TabbedContent).get_tab(
                self._pane_id(runtime_id)
            )
            content_tab.label = tab.runtime.display_label
        except (ValueError, NoMatches):
            pass
        try:
            button = self.query_one(f"#tabbtn-{runtime_id}", Button)
            button.label = tab.runtime.display_label
            button.tooltip = f"{tab.runtime.id} · {tab.runtime.state}"
            finished = tab.runtime.state != "viva"
            button.set_class(finished, "finished")
        except NoMatches:
            pass
        self._mark_active_tab()

    def refresh_all(self, snapshot: audit.Snapshot | None) -> None:
        if not self.is_ready:
            return
        for runtime_id, tab in list(self.tabs_by_id.items()):
            tab.refresh_view(snapshot)
            self.update_tab_label(runtime_id)
        self._update_title()

    def _update_title(self) -> None:
        try:
            self.query_one("#topbar-title", Static).update(
                f"VVM · {len(self.pane_order)} VM(s)"
            )
        except NoMatches:
            return

    def _update_empty(self) -> None:
        empty = len(self.pane_order) == 0
        try:
            self.query_one("#empty-state", Static).display = empty
            self.query_one("#session-tabs", TabbedContent).display = not empty
            self.query_one("#tabstrip", HorizontalScroll).display = not empty
        except NoMatches:
            return
        self._update_title()

    # -- acciones ---------------------------------------------------------

    def action_close_active(self) -> None:
        runtime_id = self.active_runtime_id()
        if runtime_id is None:
            return
        self.app.request_close_session(runtime_id)

    def action_new_vm(self) -> None:
        self.app.open_vm_picker()

    def action_manage_profiles(self) -> None:
        self.app.open_new_vm()

    def action_stop_vm(self) -> None:
        """Para la VM activa sin retirar su pestaña: deja el informe a la vista."""
        runtime_id = self.active_runtime_id()
        if runtime_id is not None:
            self.app.stop_session(runtime_id)

    def action_toggle_wipe(self) -> None:
        runtime_id = self.active_runtime_id()
        if runtime_id is not None:
            self.app.toggle_wipe(runtime_id)

    def action_report(self) -> None:
        runtime_id = self.active_runtime_id()
        if runtime_id is not None:
            self.app.toggle_report(runtime_id)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id == "home":
            self.app.open_vm_picker()
        elif button_id == "close-all":
            self.app.confirm_close_all()
        elif button_id.startswith("tabbtn-"):
            self.activate_runtime(button_id.removeprefix("tabbtn-"))
        elif button_id.startswith("tabclose-"):
            self.app.request_close_session(button_id.removeprefix("tabclose-"))


class ConfirmCloseVmScreen(ModalScreen[bool]):
    """Confirmación de una tecla antes de cerrar una VM que sigue viva."""

    BINDINGS = [
        Binding("enter", "confirm", "Confirmar", priority=True),
        ("escape", "cancel", "Cancelar"),
    ]

    def __init__(self, runtime_id: str, label: str) -> None:
        super().__init__()
        self.runtime_id = runtime_id
        self.label = label

    def compose(self) -> ComposeResult:
        with Vertical(id="close-vm-box"):
            yield Static(
                f"¿Cerrar la VM «{self.label}»?", id="close-vm-title"
            )
            yield Static(
                "Se parará y se quitará su pestaña. El informe se genera antes "
                "de cerrar y queda como último informe (a).",
                id="close-vm-text",
            )
            with Horizontal(id="close-vm-buttons"):
                yield Button("Cancelar", id="cancel-vm")
                yield Button(
                    "Cerrar VM", id="confirm-vm", variant="error"
                )

    def on_mount(self) -> None:
        self.query_one("#cancel-vm", Button).focus()

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "confirm-vm":
            self.dismiss(True)
        elif event.button.id == "cancel-vm":
            self.dismiss(False)


class LaunchingScreen(ModalScreen[None]):
    """Aviso de arranque con avance: copiar un ISO a RAM ya no congela la TUI."""

    BINDINGS = [("escape", "cancel", "Cancelar")]

    def __init__(
        self,
        label: str,
        image: str,
        size: int,
        cancel: Callable[[], None],
    ) -> None:
        super().__init__()
        self.label = label
        self.image = Path(image).name
        self.image_size = size
        self.cancelled = False
        self._cancel = cancel

    def compose(self) -> ComposeResult:
        with Vertical(id="launch-box"):
            yield Static(f"Arrancando {self.label}", id="launch-title")
            yield Static(self._message(0, self.image_size), id="launch-status")
            yield Static(
                "Copiando la imagen a la RAM del anfitrión · esc: cancelar",
                id="launch-hint",
            )

    def _message(self, done: int, total: int) -> str:
        if total <= 0:
            return f"Copiando {self.image} a RAM…"
        return (
            f"Copiando {self.image} a RAM… "
            f"{done / 1e9:.1f} de {total / 1e9:.1f} GB "
            f"({done * 100 // total} %)"
        )

    def update_progress(self, done: int, total: int) -> None:
        if self.cancelled:
            return
        try:
            self.query_one("#launch-status", Static).update(
                self._message(done, total)
            )
        except NoMatches:  # pragma: no cover - pantalla ya cerrada
            return

    def action_cancel(self) -> None:
        if self.cancelled:
            return
        self.cancelled = True
        self._cancel()
        try:
            self.query_one("#launch-status", Static).update(
                "Cancelando la copia de la imagen…"
            )
        except NoMatches:  # pragma: no cover - pantalla ya cerrada
            return


class CloseAllScreen(ModalScreen[bool]):
    """Confirmación de una tecla para cerrar todas las VM con wipe."""

    BINDINGS = [
        Binding("enter", "confirm", "Confirmar", priority=True),
        ("escape", "cancel", "Cancelar"),
    ]

    def __init__(self, count: int) -> None:
        super().__init__()
        self.count = count

    def compose(self) -> ComposeResult:
        with Vertical(id="close-all-box"):
            yield Static(
                f"¿Cerrar {self.count} VM(s)?", id="close-all-title"
            )
            yield Static(
                "Se pondrá a cero el disco de cada una. "
                "Enter confirma; Esc cancela.",
                id="close-all-text",
            )
            with Horizontal(id="close-all-buttons"):
                yield Button("Cancelar", id="cancel-all")
                yield Button(
                    "Cerrar todo + wipe",
                    id="confirm-all",
                    variant="error",
                )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#cancel-all", Button).focus()

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "confirm-all":
            self.dismiss(True)
        elif event.button.id == "cancel-all":
            self.dismiss(False)


class ReportScreen(Screen):
    """Informe completo con desplazamiento y guardado."""

    BINDINGS = [
        ("g", "save", "Guardar"),
        ("y", "copy", "Copiar informe"),
        ("escape", "back", "Volver"),
        ("q", "quit", "Salir"),
    ]

    def __init__(self, report: str, *, session: Session | None = None) -> None:
        super().__init__()
        self.report = report
        self.session = session

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("Informe de la sesión", id="report-title")
        with VerticalScroll(id="report-scroll"):
            yield ReportView(self.report)
        yield Static("", id="report-path")
        yield Footer()

    def action_save(self) -> None:
        path = self.app.report_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self.report, encoding="utf-8")
        except OSError as exc:
            self.app.notify(f"No se pudo guardar: {exc}", severity="error")
            return
        self.query_one("#report-path", Static).update(f"Informe guardado en {path}")
        self.app.notify(f"Informe guardado en {path}")

    def action_copy(self) -> None:
        self.app.copy_to_clipboard(self.report)

    def action_back(self) -> None:
        self.app.show_profiles()

    def action_quit(self) -> None:
        self.app.quit_or_return()
