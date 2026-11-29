"""Tests de la TUI sin TTY: pantallas, teclas e invariantes del front-end."""

from __future__ import annotations

import asyncio
import os
import re
from contextlib import asynccontextmanager
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from pathlib import Path

import pytest

pytest.importorskip("textual")
pytest.importorskip("pyte")

from textual.containers import VerticalScroll  # noqa: E402
from textual.widgets import Button, Checkbox, DataTable, Input, Select, Static, Tabs  # noqa: E402

import vvm.tui.app as tui_app  # noqa: E402
from vvm import cli, host_check, net_host, profiles, vm  # noqa: E402
from vvm.console import ConsoleSnapshot, Span  # noqa: E402
from vvm.tui.app import VvmApp  # noqa: E402
from vvm.tui.screens import (
    ProfilePickerScreen,  # noqa: E402
    CloseAllScreen,
    ConfirmCloseVmScreen,
    DeleteProfileScreen,
    LaunchingScreen,
    MainScreen,
    PreCheckScreen,
    ProfileFormScreen,
    ProfilesScreen,
    ReportScreen,
)
from vvm.tui.widgets import (  # noqa: E402
    ConsoleView,
    SessionPanel,
)

SWAPS_HEADER = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def host_ok(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(host_check, "kvm_accessible", lambda: True)
    monkeypatch.setattr(
        host_check, "read_meminfo", lambda: {"MemAvailable": 16 * 1024 * 1024}
    )
    monkeypatch.setattr(host_check, "read_swaps", lambda: SWAPS_HEADER)
    monkeypatch.setattr(host_check, "read_power_state", lambda: "freeze mem\n")
    monkeypatch.setattr(host_check, "read_core_pattern", lambda: "core\n")
    monkeypatch.setattr(host_check, "read_ksm_run", lambda: "0\n")
    monkeypatch.setattr(host_check, "read_shmem_enabled", lambda: "[never] always\n")
    monkeypatch.setattr(host_check, "list_shm_entries", lambda: [])


class _FakeConsole:
    """Consola sin socket para que los tests de TUI no abran hilos."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.sent: list[bytes] = []
        self.bytes_received = 1
        self.stopped = False

    def send(self, data: bytes) -> bool:
        self.sent.append(data)
        return True

    def snapshot(self) -> ConsoleSnapshot:
        return ConsoleSnapshot(
            rows=((Span("~ # _"),),), cursor=(5, 0)
        )

    def stop(self) -> None:
        self.stopped = True


@pytest.fixture(autouse=True)
def fake_console(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(tui_app, "SerialConsole", _FakeConsole)
    # La latencia de la consola se prueba en test_console; aquí no hace falta
    # un repintado a 10 fps y solo añade ruido al bucle de mensajes.
    monkeypatch.setattr(tui_app.VvmApp, "CONSOLE_FPS", 0)


def _boot(tmp_path: Path) -> tuple[Path, Path]:
    kernel = tmp_path / "vmlinuz"
    initrd = tmp_path / "initramfs"
    kernel.write_bytes(b"kernel")
    initrd.write_bytes(b"initrd")
    return kernel, initrd


def _profiles_file(tmp_path: Path) -> Path:
    kernel, initrd = _boot(tmp_path)
    path = tmp_path / "profiles.toml"
    path.write_text(
        f"""
default = "min"

[profiles.min]
kernel = "{kernel}"
initrd = "{initrd}"
mem_mb = 256
disk_mb = 8
""",
        encoding="utf-8",
    )
    return path


def _two_profiles_file(tmp_path: Path) -> Path:
    kernel, initrd = _boot(tmp_path)
    path = tmp_path / "profiles.toml"
    path.write_text(
        f"""
default = "uno"

[profiles.uno]
kernel = "{kernel}"
initrd = "{initrd}"
mem_mb = 256
disk_mb = 8

[profiles.dos]
kernel = "{kernel}"
initrd = "{initrd}"
mem_mb = 256
disk_mb = 8
""",
        encoding="utf-8",
    )
    return path


def _fake_qemu(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-qemu"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o755)
    return script


def _looping_qemu(tmp_path: Path, marker: Path) -> Path:
    return _fake_qemu(
        tmp_path,
        (
            f"echo $$ >> {marker}\n"
            "trap 'exit 0' TERM\n"
            "i=0; while [ $i -lt 1000 ]; do sleep 0.05; i=$((i+1)); done\n"
        ),
    )


def _app(tmp_path: Path, qemu: str = "/bin/true", **kwargs) -> VvmApp:
    kwargs.setdefault("refresh_interval", 1.0)
    return VvmApp(
        profiles_path=_profiles_file(tmp_path),
        qemu=qemu,
        **kwargs,
    )


def _wait_for(path: Path, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"no apareció {path}")
        time.sleep(0.02)


def _wait_lines(path: Path, count: int, timeout: float = 5.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            lines = [
                int(line)
                for line in path.read_text(encoding="utf-8").split()
                if line.strip()
            ]
        except (OSError, ValueError):
            lines = []
        if len(lines) >= count:
            return lines
        time.sleep(0.02)
    raise AssertionError(f"no aparecieron {count} pids en {path}")


def _kill_marked_children(marker: Path) -> None:
    try:
        pids = [
            int(line)
            for line in marker.read_text(encoding="utf-8").split()
            if line.strip()
        ]
    except (OSError, ValueError):
        return
    for child in pids:
        try:
            os.kill(child, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _wait_sessions(pilot, app: VvmApp, count: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        ready = len(app.sessions) >= count
        if ready and app.main_screen is not None:
            ready = all(
                (tab := app.main_screen.tab_for(runtime_id)) is not None
                and tab.is_mounted
                and bool(tab.query(SessionPanel))
                for runtime_id in app.sessions
            )
        if ready:
            return
        if time.monotonic() > deadline:
            raise AssertionError(
                f"sesiones esperadas {count}, hay {len(app.sessions)}"
            )
        await pilot.pause(0.05)


async def _wait_finished(pilot, app: VvmApp, runtime_id: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        runtime = app.sessions.get(runtime_id)
        if runtime is not None and runtime.report is not None:
            break
        if time.monotonic() > deadline:
            raise AssertionError(f"la VM {runtime_id} no terminó")
        await pilot.pause(0.05)
    while app.workers:
        if time.monotonic() > deadline:
            raise AssertionError("quedaron workers de cierre")
        await asyncio.sleep(0.02)


async def _wait_tab(pilot, app: VvmApp, runtime_id: str, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while True:
        tab = app.main_screen.tab_for(runtime_id) if app.main_screen else None
        if tab is not None and tab.is_mounted:
            return tab
        if time.monotonic() > deadline:
            raise AssertionError(f"no apareció la pestaña de {runtime_id}")
        await pilot.pause(0.05)


async def _quit_profiles(pilot, app: VvmApp) -> None:
    if isinstance(app.screen, ProfilesScreen) and app.return_code is None:
        await pilot.press("q")
        deadline = time.monotonic() + 5
        while app.workers:
            if time.monotonic() > deadline:
                raise AssertionError("quedaron workers al salir")
            await asyncio.sleep(0.02)
        await pilot.pause(0.3)


@asynccontextmanager
async def _running_app(app: VvmApp, size=(100, 35)):
    """run_test que cierra la app aunque una aserción falle dentro."""
    async with app.run_test(size=size) as pilot:
        try:
            yield pilot
        finally:
            if app.return_code is None:
                app.exit(return_code=0)


async def _wait_state(
    pilot,
    predicate,
    message: str,
    timeout: float = 5.0,
) -> None:
    """Espera activa de un efecto de la UI, con deadline y estado en el error."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"{message} (estado actual: {predicate()!r})")
        await pilot.pause(0.05)


async def _confirm_close_vm(pilot) -> bool:
    """Acepta la confirmación de cierre si la VM estaba viva.

    El modal abre con Cancelar enfocado: hay que tabular al botón rojo.
    """
    if isinstance(pilot.app.screen, ConfirmCloseVmScreen):
        await pilot.press("tab")
        await pilot.press("enter")
        await pilot.pause()
        return True
    return False


async def _close_active_and_wait(pilot, app: VvmApp, timeout: float = 8.0) -> None:
    """Cierra la VM activa con q, saliendo antes de la captura si hace falta."""
    runtime_id = app.main_screen.active_runtime_id() if app.main_screen else None
    tab = app.main_screen.tab_for(runtime_id) if runtime_id else None
    if tab is not None:
        view = tab.query_one(ConsoleView)
        if view.capture:
            await pilot.press("ctrl+g")
            await pilot.pause()
    await pilot.press("q")
    await pilot.pause()
    await _confirm_close_vm(pilot)
    await pilot.pause(1.0)
    deadline = time.monotonic() + timeout
    while app.workers:
        if time.monotonic() > deadline:
            raise AssertionError("quedaron workers de cierre")
        await asyncio.sleep(0.02)


async def _start_first(pilot) -> None:
    await pilot.press("enter")
    await pilot.pause()
    assert isinstance(pilot.app.screen, PreCheckScreen)
    await pilot.press("enter")
    await pilot.pause(0.3)


async def _start_second(pilot) -> None:
    await pilot.press("n")
    await pilot.pause()
    assert isinstance(pilot.app.screen, ProfilePickerScreen)
    await pilot.press("up")
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()
    assert isinstance(pilot.app.screen, PreCheckScreen)
    await pilot.press("enter")
    await pilot.pause(0.3)


def test_carga_perfiles_entra_al_prechequeo_y_sale_con_q(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    app = _app(tmp_path)

    async def run() -> None:
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, ProfilesScreen)
            assert "min" in app.export_text()

            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, PreCheckScreen)

            await pilot.press("q")

    asyncio.run(run())
    assert app.return_code == 0


def test_la_linea_de_la_tui_lleva_la_serie_a_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    app = _app(tmp_path)
    loaded = profiles.load_profiles(tmp_path / "profiles.toml")
    profile = loaded.get("min")

    config, results = app.precheck(profile)
    cmd = vm.build_cmd(
        config,
        "<fd>" if config.disk_mb > 0 else None,
        qemu=app.qemu,
    )

    assert config.serial_mode == "socket"
    assert config.serial_sock == "<socket>"
    assert config.serial_log is None
    assert cmd[cmd.index("-monitor") + 1] == "none"
    assert cmd[cmd.index("-serial") + 1] == "chardev:ser0"
    chardev = cmd[cmd.index("-chardev") + 1]
    assert chardev.startswith("socket,id=ser0,path=<socket>")
    assert chardev.endswith("server=on,wait=off")
    assert "mon:stdio" not in cmd
    assert "-qmp" not in cmd
    by_id = {result.id: result for result in results}
    assert by_id["P2"].status == "OK"
    assert by_id["P7"].status == "OK"
    assert by_id["P9"].status == "OK"


def test_qemu_true_termina_y_muestra_el_informe_sin_cerrar_la_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    app = _app(tmp_path)

    async def run() -> None:
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.pause()
            await _start_first(pilot)
            await _wait_sessions(pilot, app, 1)
            runtime_id = next(iter(app.sessions))
            await _wait_finished(pilot, app, runtime_id)
            assert isinstance(app.screen, MainScreen)
            assert app.return_code is None
            runtime = app.sessions[runtime_id]
            assert runtime.report is not None
            assert "Informe de sesión VVM" in runtime.report
            tab = app.main_screen.tab_for(runtime_id)
            assert tab is not None
            assert tab.symbol == "○"
            await pilot.pause()
            scroll = tab.query_one(".session-report", VerticalScroll)
            assert scroll.display is True
            assert scroll.max_scroll_y > 0
            assert "Informe de sesión VVM" in app.export_text()
            await _close_active_and_wait(pilot, app)
            assert isinstance(app.screen, ProfilesScreen)
            await pilot.press("q")
            await pilot.pause(0.2)

    asyncio.run(run())
    assert app.return_code == 0


def test_s_para_el_fake_y_deja_el_informe_en_la_pestana(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = _app(tmp_path, qemu=str(qemu))
    try:

        async def run() -> None:
            async with app.run_test(size=(100, 35)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                pids = _wait_lines(marker, 1)
                runtime_id = next(iter(app.sessions))
                await pilot.press("s")
                await _wait_finished(pilot, app, runtime_id)
                assert isinstance(app.screen, MainScreen)
                assert app.sessions[runtime_id].report is not None
                assert app.main_screen.tab_for(runtime_id).symbol == "○"
                assert not _alive(pids[0])
                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_el_informe_de_una_vm_terminada_no_roba_el_foco_cada_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    """Regresión: con una VM terminada, el refresco de métricas repinta pero no
    devuelve el foco ni la pestaña activa a su informe."""
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=_two_profiles_file(tmp_path),
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                await _start_second(pilot)
                await _wait_sessions(pilot, app, 2)
                first_id, second_id = app.main_screen.pane_order

                app.main_screen.activate_runtime(first_id)
                await pilot.pause()
                await pilot.press("s")
                await _wait_finished(pilot, app, first_id)
                await pilot.pause()

                app.main_screen.activate_runtime(second_id)
                await pilot.pause()
                assert app.main_screen.active_runtime_id() == second_id

                for _ in range(3):
                    app._refresh_sessions()
                    await pilot.pause(0.3)
                    assert app.main_screen.active_runtime_id() == second_id

                first_tab = app.main_screen.tab_for(first_id)
                informe = first_tab.query_one(".session-report", VerticalScroll)
                assert app.focused is not informe

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_dos_vms_pestanas_y_cierre_granular(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=_two_profiles_file(tmp_path),
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with app.run_test(size=(110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                await _start_second(pilot)
                await _wait_sessions(pilot, app, 2)
                assert isinstance(app.screen, MainScreen)

                first_id, second_id = app.main_screen.pane_order
                assert first_id != second_id
                pids = _wait_lines(marker, 2)
                first_session = app.sessions[first_id].session
                second_session = app.sessions[second_id].session
                assert first_session.running and second_session.running
                for runtime_id in (first_id, second_id):
                    tab = app.main_screen.tab_for(runtime_id)
                    assert tab is not None and tab.symbol == "●"

                await pilot.press("q")
                await pilot.pause()
                await _confirm_close_vm(pilot)
                await pilot.pause(0.6)

                assert isinstance(app.screen, MainScreen)
                assert app.main_screen.active_runtime_id() == first_id
                assert list(app.sessions) == [first_id]
                assert first_session.running
                assert second_session.poll() is not None
                assert not _alive(pids[1])

                await _close_active_and_wait(pilot, app)
                assert isinstance(app.screen, ProfilesScreen)
                assert not app.sessions
                assert not _alive(pids[0])
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_q_sin_captura_cierra_solo_la_vm_activa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=_two_profiles_file(tmp_path),
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with app.run_test(size=(110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                await _start_second(pilot)
                await _wait_sessions(pilot, app, 2)
                first_id, second_id = app.main_screen.pane_order
                first_session = app.sessions[first_id].session
                second_session = app.sessions[second_id].session

                await pilot.press("q")
                await pilot.pause()
                await _confirm_close_vm(pilot)
                await pilot.pause(0.6)

                assert isinstance(app.screen, MainScreen)
                assert list(app.sessions) == [first_id]
                assert first_session.running
                assert second_session.poll() is not None

                await _close_active_and_wait(pilot, app)
                assert isinstance(app.screen, ProfilesScreen)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_el_arranque_con_imagen_no_congela_la_tui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    """Copiar el ISO a RAM va en un hilo: la TUI sigue pintando y acepta esc."""
    iso = tmp_path / "live.iso"
    iso.write_bytes(b"\0" * 1024)
    path = tmp_path / "profiles.toml"
    path.write_text(
        f'default = "live"\n\n[profiles.live]\nimage = "{iso}"\nmem_mb = 256\n',
        encoding="utf-8",
    )
    ticks: list[int] = []

    def slow_image_fd(path, *, should_stop=None, progress=None):
        fd = os.memfd_create("fake-iso")
        for step in range(1, 21):
            if should_stop is not None and should_stop():
                os.close(fd)
                raise InterruptedError("copia abortada")
            if progress is not None:
                progress(step * 512, 10 * 1024)
            time.sleep(0.05)
        return fd

    monkeypatch.setattr(
        "vvm.session.images.create_image_fd", slow_image_fd
    )
    app = VvmApp(
        profiles_path=path,
        qemu=str(_fake_qemu(tmp_path, "trap 'exit 0' TERM\nwhile :; do sleep 0.05; done\n")),
        refresh_interval=0.2,
    )

    async def run() -> None:
        async with _running_app(app) as pilot:
            app.set_interval(0.02, lambda: ticks.append(1))
            await pilot.pause()
            await pilot.press("enter")  # pre-chequeo
            await pilot.pause()
            await pilot.press("enter")  # arrancar: copia lenta en un hilo
            await _wait_state(
                pilot,
                lambda: isinstance(app.screen, LaunchingScreen),
                "no apareció la pantalla de arranque",
            )
            ticks_al_arrancar = len(ticks)
            await pilot.pause(0.2)
            # La interfaz sigue viva y el avance se pinta mientras copia.
            assert len(ticks) > ticks_al_arrancar
            status = str(
                app.screen.query_one("#launch-status").render()
            )
            assert "Copiando" in status and "%" in status
            await _wait_sessions(pilot, app, 1)
            await _wait_state(
                pilot,
                lambda: isinstance(app.screen, MainScreen),
                "el centro de control no sustituyó al pre-chequeo",
            )

    asyncio.run(run())


def test_la_copia_del_iso_se_puede_cancelar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    iso = tmp_path / "live.iso"
    iso.write_bytes(b"\0" * 1024)
    path = tmp_path / "profiles.toml"
    path.write_text(
        f'default = "live"\n\n[profiles.live]\nimage = "{iso}"\nmem_mb = 256\n',
        encoding="utf-8",
    )
    avisos: list[str] = []

    def slow_image_fd(path, *, should_stop=None, progress=None):
        fd = os.memfd_create("fake-iso")
        for step in range(100):
            if should_stop is not None and should_stop():
                os.close(fd)
                raise InterruptedError("copia abortada a propósito")
            time.sleep(0.02)
        return fd

    monkeypatch.setattr(
        "vvm.session.images.create_image_fd", slow_image_fd
    )
    app = VvmApp(
        profiles_path=path,
        qemu=str(_fake_qemu(tmp_path, "trap 'exit 0' TERM\nwhile :; do sleep 0.05; done\n")),
        refresh_interval=0.2,
    )
    original = app.notify
    app.notify = lambda message, **kwargs: avisos.append(str(message)) or original(message, **kwargs)  # type: ignore[method-assign]

    async def run() -> None:
        async with _running_app(app) as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(0.1)
            assert isinstance(app.screen, LaunchingScreen)
            await pilot.press("escape")
            deadline = time.monotonic() + 8
            while app.workers and time.monotonic() < deadline:
                await pilot.pause(0.05)
            assert not app.sessions
            assert isinstance(app.screen, PreCheckScreen)
            assert any("interrumpido" in aviso.lower() for aviso in avisos)

    asyncio.run(run())


def test_cerrar_una_vm_viva_pide_confirmacion_y_una_terminada_no(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = _app(tmp_path, qemu=str(qemu))
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                runtime_id = next(iter(app.sessions))

                # Cancelar deja la VM viva y la pestaña en su sitio.
                await pilot.press("q")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, ConfirmCloseVmScreen),
                    "q no pidió confirmación con la VM viva",
                )
                await pilot.press("escape")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, MainScreen),
                    "escape no canceló el cierre",
                )
                assert runtime_id in app.sessions
                assert app.sessions[runtime_id].session.running

                # Enter con Cancelar enfocado tampoco cierra: el foco decide.
                await pilot.press("q")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, ConfirmCloseVmScreen),
                    "q no volvió a pedir confirmación",
                )
                await pilot.press("enter")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, MainScreen),
                    "enter con Cancelar enfocado cerró la VM",
                )
                assert runtime_id in app.sessions
                assert app.sessions[runtime_id].session.running

                # Tabular al botón rojo y confirmar sí cierra.
                await pilot.press("q")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, ConfirmCloseVmScreen),
                    "q no pidió confirmación por tercera vez",
                )
                await pilot.press("tab")
                await pilot.press("enter")
                await _wait_state(
                    pilot,
                    lambda: not app.sessions,
                    "el cierre confirmado no retiró la VM",
                )

                # Una VM terminada se cierra sin preguntar.
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                second = next(iter(app.sessions))
                await pilot.press("s")
                await _wait_finished(pilot, app, second)
                assert isinstance(app.screen, MainScreen)
                await pilot.press("q")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, ProfilesScreen),
                    "la pestaña terminada no se cerró sin confirmación",
                )

                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_r_alterna_consola_e_informe_y_el_tiempo_se_congela(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = _app(tmp_path, qemu=str(qemu))
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                runtime_id = next(iter(app.sessions))
                tab = await _wait_tab(pilot, app, runtime_id)
                await pilot.press("s")
                await _wait_finished(pilot, app, runtime_id)

                console = tab.query_one(ConsoleView)
                scroll = tab.query_one(".session-report", VerticalScroll)
                assert console.display is False and scroll.display is True

                header = tab.query_one(f"#session-header-{runtime_id}", Static)
                primero = str(header.render())
                await pilot.pause(1.2)
                segundo = str(header.render())
                assert "terminada" in primero and "PID —" in primero
                # El tiempo no sigue corriendo con la VM parada.
                assert re.search(r"\d+\.\d s", primero).group() == re.search(
                    r"\d+\.\d s", segundo
                ).group()

                await pilot.press("r")
                await pilot.pause()
                assert console.display is True and scroll.display is False
                await pilot.press("r")
                await pilot.pause()
                assert console.display is False and scroll.display is True

                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_una_vm_que_muere_sola_avisa_con_el_codigo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _fake_qemu(tmp_path, "echo $$ >> %s\nexit 7\n" % marker)
    app = _app(tmp_path, qemu=str(qemu))
    avisos: list[str] = []
    original = app.notify
    app.notify = lambda message, **kwargs: avisos.append(str(message)) or original(message, **kwargs)  # type: ignore[method-assign]
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                runtime_id = next(iter(app.sessions))
                await _wait_finished(pilot, app, runtime_id)
                assert any(
                    "terminó con código 7" in aviso for aviso in avisos
                )
                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_las_pestanas_se_distinguen_y_la_terminada_se_atenua(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=_two_profiles_file(tmp_path),
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                # Otra VM del MISMO perfil (el selector abre en el default).
                await pilot.press("n")
                await pilot.pause()
                assert isinstance(app.screen, ProfilePickerScreen)
                await pilot.press("enter")
                await pilot.pause()
                assert isinstance(app.screen, PreCheckScreen)
                await pilot.press("enter")
                await _wait_sessions(pilot, app, 2)

                labels = [
                    str(
                        app.main_screen.query_one(f"#tabbtn-{rid}", Button).label
                    )
                    for rid in app.main_screen.pane_order
                ]
                assert len(set(labels)) == 2
                assert all(label.startswith("uno · ") for label in labels), labels

                active = app.main_screen.active_runtime_id()
                await pilot.press("s")
                await _wait_finished(pilot, app, active)
                button = app.main_screen.query_one(
                    f"#tabbtn-{active}", Button
                )
                assert button.has_class("finished")

                await _close_active_and_wait(pilot, app)
                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_el_perfil_por_defecto_se_ve_y_se_cambia_desde_el_formulario(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    target = _two_profiles_file(tmp_path)  # default = "uno"
    app = VvmApp(
        profiles_path=target, qemu="/bin/true", refresh_interval=0.5
    )

    async def run() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, ProfilesScreen)
            assert "★" in app.export_text()
            assert "★ por defecto: uno" in app.export_text()

            # el cursor está en «uno»; subimos a «dos» y lo editamos
            await pilot.press("up")
            await pilot.pause()
            await pilot.press("e")
            await pilot.pause()
            assert isinstance(app.screen, ProfileFormScreen)
            casilla = app.screen.query_one("#profile-default", Checkbox)
            assert casilla.value is False
            casilla.value = True
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert isinstance(app.screen, ProfilesScreen)
            assert "★ por defecto: dos" in app.export_text()
            await pilot.press("q")

    asyncio.run(run())
    assert profiles.load_profiles(target).default == "dos"


def test_el_formulario_atenua_los_campos_que_no_aplican(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    app = VvmApp(
        profiles_path=_profiles_file(tmp_path),
        qemu="/bin/true",
        refresh_interval=0.5,
    )

    async def run() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, ProfileFormScreen)
            kernel = app.screen.query_one("#profile-kernel", Input)
            image = app.screen.query_one("#profile-image", Input)
            # La fuente por defecto es ISO: kernel/initrd no aplican.
            assert image.disabled is False
            assert kernel.disabled is True
            app.screen.query_one("#profile-source", Select).value = "kernel"
            await pilot.pause()
            assert image.disabled is True
            assert kernel.disabled is False
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("q")

    asyncio.run(run())


def test_el_selector_marca_los_perfiles_en_marcha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = _app(tmp_path, qemu=str(qemu))
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                await pilot.press("n")
                await pilot.pause()
                assert isinstance(app.screen, ProfilePickerScreen)
                texto = app.screen.query_one("#picker-sub").render()
                assert "min ya tiene 1 en marcha" in str(texto)
                tabla = app.screen.query_one("#picker-table", DataTable)
                columnas = [str(col.label) for col in tabla.columns.values()]
                assert "EN MARCHA" in columnas
                await pilot.press("escape")
                await pilot.pause()
                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_ctrl_g_alterna_la_captura_y_las_teclas_actuan_sobre_la_vm_activa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    """Ctrl-G ya no abre un menú: entra y sale de la consola; s/w/r la gobiernan."""
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = _app(tmp_path, qemu=str(qemu))
    try:

        async def run() -> None:
            async with _running_app(app) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                runtime_id = next(iter(app.sessions))
                tab = await _wait_tab(pilot, app, runtime_id)
                view = tab.query_one(ConsoleView)
                assert view.capture is False

                await pilot.press("ctrl+g")
                await _wait_state(
                    pilot, lambda: view.capture, "Ctrl-G no activó la captura"
                )
                assert view.border_title == "CAPTURA — Ctrl-G salir"

                await pilot.press("ctrl+g")
                await _wait_state(
                    pilot, lambda: not view.capture, "Ctrl-G no salió de la captura"
                )
                assert view.border_title == "Consola serie"

                # Sin captura, w cambia el wipe de la VM activa y s la para.
                assert app.sessions[runtime_id].wipe is False
                await pilot.press("w")
                await pilot.pause()
                assert app.sessions[runtime_id].wipe is True

                await pilot.press("s")
                await _wait_finished(pilot, app, runtime_id)
                assert tab.symbol == "○"
                assert app.sessions[runtime_id].report is not None

                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_captura_envia_teclas_al_guest_y_ctrl_q_sigue_disponible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    created: list[object] = []
    copiado: list[str] = []
    monkeypatch.setattr(
        "vvm.clipboard.copy", lambda text: copiado.append(text) or "wl-copy"
    )

    class FakeConsole:
        def __init__(self, path: str) -> None:
            self.path = path
            self.sent: list[bytes] = []
            self.bytes_received = 0
            self.stopped = False

        def send(self, data: bytes) -> bool:
            self.sent.append(data)
            return True

        def snapshot(self) -> ConsoleSnapshot:
            return ConsoleSnapshot(
                rows=((Span("~ # "),),), cursor=(4, 0)
            )

        def stop(self) -> None:
            self.stopped = True

    monkeypatch.setattr(
        tui_app,
        "SerialConsole",
        lambda path: created.append(FakeConsole(path)) or created[-1],
    )
    app = _app(tmp_path, qemu=str(qemu))
    try:

        async def run() -> None:
            async with _running_app(app) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                runtime_id = next(iter(app.sessions))
                tab = await _wait_tab(pilot, app, runtime_id)
                panel = tab.query_one(SessionPanel)
                panel.focus()
                await _wait_state(
                    pilot, lambda: app.focused is panel, "el panel no recibió el foco"
                )
                await pilot.press("enter")
                view = app.main_screen.tab_for(runtime_id).query_one(ConsoleView)
                await _wait_state(
                    pilot,
                    lambda: view.capture,
                    f"la captura no se activó (foco={app.focused!r})",
                )
                assert view.has_class("capturing")

                await pilot.press("q")
                await pilot.pause()
                assert isinstance(app.screen, MainScreen)
                assert runtime_id in app.sessions

                await pilot.press("ctrl+c")
                await pilot.pause()
                assert isinstance(app.screen, MainScreen)

                await pilot.press("s")
                await pilot.pause()
                assert isinstance(app.screen, MainScreen)

                fake = created[0]
                assert fake.sent == [b"q", b"\x03", b"s"]
                # Ctrl-C con captura es del guest: no toca el portapapeles.
                assert copiado == []

                await pilot.press("ctrl+q")
                await pilot.pause()
                assert isinstance(app.screen, CloseAllScreen)
                await pilot.press("escape")
                await pilot.pause()
                assert isinstance(app.screen, MainScreen)
                assert runtime_id in app.sessions

                await _close_active_and_wait(pilot, app)
                assert isinstance(app.screen, ProfilesScreen)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_cierre_total_pide_confirmacion_y_no_cierra_al_abrirla(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=_two_profiles_file(tmp_path),
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    sessions_seen = []
    try:

        async def run() -> None:
            async with app.run_test(size=(110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                await _start_second(pilot)
                await _wait_sessions(pilot, app, 2)
                pids = _wait_lines(marker, 2)
                sessions_seen.extend(
                    app.sessions[key].session for key in app.sessions
                )

                await pilot.click("#close-all")
                await pilot.pause()
                assert isinstance(app.screen, CloseAllScreen)
                assert all(session.running for session in sessions_seen)
                assert all(
                    runtime.report is None for runtime in app.sessions.values()
                )

                # Enter con Cancelar enfocado cancela: el foco decide.
                await pilot.press("enter")
                await pilot.pause(0.5)
                assert isinstance(app.screen, MainScreen)
                assert all(session.running for session in sessions_seen)

                # Tabular al botón rojo y confirmar sí cierra todo.
                await pilot.click("#close-all")
                await pilot.pause()
                assert isinstance(app.screen, CloseAllScreen)
                await pilot.press("tab")
                await pilot.press("enter")
                await pilot.pause(1.0)
                assert app.return_code == 0

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)

    assert len(sessions_seen) == 2
    assert all("Wipe: 8 MiB" in (report or "") for report in app.last_reports.values())
    assert not any(_alive(pid) for pid in _wait_lines(marker, 2))


def test_escape_no_para_ninguna_vm_en_la_confirmacion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = _app(tmp_path, qemu=str(qemu))
    try:

        async def run() -> None:
            async with _running_app(app) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                runtime_id = next(iter(app.sessions))
                session = app.sessions[runtime_id].session

                await pilot.press("ctrl+q")
                await pilot.pause()
                assert isinstance(app.screen, CloseAllScreen)
                await pilot.press("escape")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, MainScreen),
                    "escape no volvió al centro de control",
                )
                await _wait_state(
                    pilot,
                    lambda: session.running,
                    "escape paró la VM en vez de cancelar el modal",
                )
                assert runtime_id in app.sessions

                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_sigterm_cierra_todas_las_vms_y_sale_con_143(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = _app(tmp_path, qemu=str(qemu))
    runtime_id = ""
    try:

        async def run() -> None:
            nonlocal runtime_id
            async with app.run_test(size=(100, 35)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                runtime_id = next(iter(app.sessions))
                pids = _wait_lines(marker, 1)
                assert app.group.installed is True

                os.kill(os.getpid(), signal.SIGTERM)
                deadline = time.monotonic() + 5
                while app.return_code is None:
                    if time.monotonic() > deadline:
                        raise AssertionError("la app no salió tras SIGTERM")
                    await pilot.pause(0.1)

                assert app.return_code == 143
                report = app.sessions[runtime_id].report
                assert report is not None
                assert "Wipe: 8 MiB" in report
                assert not _alive(pids[0])

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_home_y_cierre_total_en_la_barra_superior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=_two_profiles_file(tmp_path),
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                await _start_second(pilot)
                await _wait_sessions(pilot, app, 2)
                _wait_lines(marker, 2)
                sessions = [runtime.session for runtime in app.sessions.values()]

                texto = app.export_text()
                assert "⌂" in texto
                assert "✖" in texto
                assert "palette" not in texto
                assert app.main_screen.query_one("#close-all", Button).label == "✖"
                assert "Arrancar una VM" not in texto

                await pilot.click("#home")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, ProfilePickerScreen),
                    "home no abrió el selector de perfiles",
                )
                assert len(app.sessions) == 2
                assert all(session.running for session in sessions)
                for runtime_id in app.sessions:
                    assert app.main_screen.tab_for(runtime_id).symbol == "●"

                await pilot.press("escape")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, MainScreen),
                    "escape no volvió al centro de control",
                )
                assert all(session.running for session in sessions)

                await pilot.click("#close-all")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, CloseAllScreen),
                    "el botón de cierre no abrió la confirmación",
                )
                assert all(session.running for session in sessions)

                await pilot.press("escape")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, MainScreen),
                    "escape no canceló el cierre total",
                )
                assert all(session.running for session in sessions)

                await pilot.press("ctrl+q")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, CloseAllScreen),
                    "Ctrl-Q no abrió la confirmación",
                )
                await pilot.press("tab")
                await pilot.press("enter")
                await _wait_state(
                    pilot,
                    lambda: app.return_code is not None,
                    "el cierre total no terminó",
                )

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_el_boton_de_cierre_total_esta_anclado_a_la_derecha():
    css = (ROOT / "vvm" / "tui" / "app.tcss").read_text(encoding="utf-8")
    assert "#topbar #close-all {" in css
    block = css.split("#topbar #close-all {", 1)[1].split("}", 1)[0]
    assert "dock: right" in block
    assert "#topbar #home {" in css
    home = css.split("#topbar #home {", 1)[1].split("}", 1)[0]
    assert "dock: left" in home
    assert "#3b82f6" not in home
    assert "$foreground" in home
    assert "width: 5" in home
    assert "$error-darken-1" in block
    strip = css.split("#tabstrip {", 1)[1].split("}", 1)[0]
    assert "margin-top: 1" in strip
    assert "HeaderIcon {" in css
    icon = css.split("HeaderIcon {", 1)[1].split("}", 1)[0]
    assert "display: none" in icon


def test_el_boton_de_inicio_no_se_confunde_con_la_barra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    """El glifo era azul sobre azul (1,23:1) y de 3 celdas: se mide, no se mira."""
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = _app(tmp_path, qemu=str(qemu))
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                bar = app.main_screen.query_one("#topbar")
                home = app.main_screen.query_one("#home", Button)
                assert home.size.width == 5
                assert home.styles.background != bar.styles.background

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_el_header_de_perfiles_no_pinta_el_icono_muerto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    app = _app(tmp_path)

    async def run() -> None:
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, ProfilesScreen)
            icon = app.screen.query_one("HeaderIcon")
            assert icon.disabled is True
            assert icon.display is False

    asyncio.run(run())


def test_tui_sin_tty_sale_2(
    monkeypatch: pytest.MonkeyPatch, capsys
):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    assert cli.main(["tui"]) == 2

    err = capsys.readouterr().err
    assert "terminal interactivo" in err
    assert "vvm run --profile NOMBRE" in err


def test_tui_sin_textual_sale_2(
    monkeypatch: pytest.MonkeyPatch, capsys
):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_textual_available", lambda: False)

    assert cli.main(["tui"]) == 2

    err = capsys.readouterr().err
    assert "falta el extra de la TUI" in err
    assert "pip install -e '.[tui]'" in err


def test_tui_con_perfil_explicito_y_sin_fichero_sale_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "vacio"))

    assert cli.main(["tui", "--profile", "kali"]) == 2

    err = capsys.readouterr().err
    assert "no existe el fichero de perfiles" in err
    assert str(tmp_path / "vacio" / "vvm" / "profiles.toml") in err


def test_tui_sin_toml_abre_lista_vacia_y_crea_el_primer_perfil(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    target = tmp_path / "config" / "vvm" / "profiles.toml"
    kernel, initrd = _boot(tmp_path)
    app = VvmApp(
        profiles_path=target,
        qemu="/bin/true",
        refresh_interval=0.5,
    )

    async def run() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, ProfilesScreen)
            assert "No hay perfiles" in app.export_text()

            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, ProfileFormScreen)

            app.screen.query_one("#profile-name", Input).value = "min"
            app.screen.query_one("#profile-source", Select).value = "kernel"
            app.screen.query_one("#profile-kernel", Input).value = str(kernel)
            app.screen.query_one("#profile-initrd", Input).value = str(initrd)
            app.screen.query_one("#profile-mem", Input).value = "256"
            app.screen.query_one("#profile-disk", Input).value = "0"
            app.screen.query_one("#profile-cpus", Input).value = "1"
            await pilot.click("#save")
            await pilot.pause()

            assert isinstance(app.screen, ProfilesScreen)
            assert "min" in app.export_text()
            await pilot.press("q")

    asyncio.run(run())

    loaded = profiles.load_profiles(target)
    assert loaded.default == "min"
    assert loaded.get("min").kernel == str(kernel)
    assert loaded.get("min").initrd == str(initrd)
    assert loaded.get("min").disk_mb == 0


def test_el_formulario_anade_un_perfil_a_un_toml_existente(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    target = _profiles_file(tmp_path)
    iso = tmp_path / "live.iso"
    iso.write_bytes(b"ISO" * 1024)
    app = VvmApp(
        profiles_path=target,
        qemu="/bin/true",
        refresh_interval=0.5,
    )

    async def run() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, ProfileFormScreen)

            app.screen.query_one("#profile-name", Input).value = "live"
            app.screen.query_one("#profile-image", Input).value = str(iso)
            app.screen.query_one("#profile-mem", Input).value = "2048"
            app.screen.query_one("#profile-disk", Input).value = "0"
            await pilot.click("#save")
            await pilot.pause()

            assert isinstance(app.screen, ProfilesScreen)
            assert "live" in app.export_text()
            await pilot.press("q")

    asyncio.run(run())

    loaded = profiles.load_profiles(target)
    assert loaded.default == "min"
    assert set(loaded.profiles) == {"live", "min"}
    assert loaded.get("live").image == str(iso)


def test_el_formulario_guarda_red_y_publicar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    target = _profiles_file(tmp_path)
    kernel, initrd = _boot(tmp_path)
    app = VvmApp(
        profiles_path=target,
        qemu="/bin/true",
        refresh_interval=0.5,
    )

    async def run() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, ProfileFormScreen)

            app.screen.query_one("#profile-name", Input).value = "red"
            app.screen.query_one("#profile-source", Select).value = "kernel"
            app.screen.query_one("#profile-kernel", Input).value = str(kernel)
            app.screen.query_one("#profile-initrd", Input).value = str(initrd)
            app.screen.query_one("#profile-mem", Input).value = "256"
            app.screen.query_one("#profile-disk", Input).value = "0"
            app.screen.query_one("#profile-net", Input).value = (
                "lab:red1, nat"
            )
            app.screen.query_one("#profile-publish", Input).value = "8080:80"
            app.screen.query_one("#profile-guest-ip", Input).value = (
                "10.9.9.10/24"
            )
            await pilot.click("#save")
            await pilot.pause()

            assert isinstance(app.screen, ProfilesScreen)
            await pilot.press("q")

    asyncio.run(run())

    loaded = profiles.load_profiles(target)
    profile = loaded.get("red")
    assert profile.net == ("lab:red1", "nat")
    assert profile.publish == ("8080:80",)
    assert profile.guest_ip == "10.9.9.10/24"
    text = target.read_text(encoding="utf-8")
    assert 'net = ["lab:red1", "nat"]' in text
    assert 'publish = ["8080:80"]' in text


def test_editar_un_perfil_conserva_su_red(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    target = _profiles_file(tmp_path)
    text = target.read_text(encoding="utf-8")
    text = text.replace(
        'disk_mb = 8\n',
        'disk_mb = 8\nnet = ["lab:red1", "nat"]\npublish = ["8080:80"]\n',
    )
    target.write_text(text, encoding="utf-8")
    app = VvmApp(
        profiles_path=target,
        qemu="/bin/true",
        refresh_interval=0.5,
    )

    async def run() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            await pilot.press("e")
            await pilot.pause()
            assert isinstance(app.screen, ProfileFormScreen)
            assert (
                app.screen.query_one("#profile-net", Input).value
                == "lab:red1, nat"
            )
            app.screen.query_one("#profile-mem", Input).value = "512"
            await pilot.click("#save")
            await pilot.pause()
            await pilot.press("q")

    asyncio.run(run())

    profile = profiles.load_profiles(target).get("min")
    assert profile.mem_mb == 512
    assert profile.net == ("lab:red1", "nat")
    assert profile.publish == ("8080:80",)


def test_la_pestana_muestra_la_red_de_la_sesion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    kernel, initrd = _boot(tmp_path)
    target = tmp_path / "profiles.toml"
    target.write_text(
        f"""
[profiles.red]
kernel = "{kernel}"
initrd = "{initrd}"
mem_mb = 256
disk_mb = 0
net = ["lab:red1", "nat"]
guest_ip = "10.9.9.10/24"
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "vvm.session.net.ensure_hub",
        lambda segment: tmp_path / f"{segment}.sock",
    )
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=target,
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with app.run_test(size=(110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                assert "red: lab:red1 + nat" in app.export_text()
                assert "ip=10.9.9.10/24" in app.export_text()
                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_la_pestana_sin_guest_ip_sugiere_dhcp_en_nat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    kernel, initrd = _boot(tmp_path)
    target = tmp_path / "profiles.toml"
    target.write_text(
        f"""
[profiles.nat]
kernel = "{kernel}"
initrd = "{initrd}"
mem_mb = 256
disk_mb = 0
net = ["nat"]
""",
        encoding="utf-8",
    )
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=target,
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with app.run_test(size=(110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                assert "el guest pide DHCP" in app.export_text()
                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_la_pestana_sin_guest_ip_sugiere_la_red_de_br0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    kernel, initrd = _boot(tmp_path)
    target = tmp_path / "profiles.toml"
    target.write_text(
        f"""
[profiles.br0]
kernel = "{kernel}"
initrd = "{initrd}"
mem_mb = 256
disk_mb = 0
net = ["bridge:br0"]
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        net_host,
        "resolve_bridge",
        lambda name=None: net_host.BridgeStatus(
            name="br0", kind="hostonly", detail="solo-host: sin puerto"
        ),
    )
    monkeypatch.setattr(net_host, "check_bridge_helper", lambda _name: None)
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=target,
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with app.run_test(size=(110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                assert "192.168.77.10/24" in app.export_text()
                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_el_formulario_rechaza_un_nombre_duplicado(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    target = _profiles_file(tmp_path)
    original = target.read_text(encoding="utf-8")
    app = VvmApp(
        profiles_path=target,
        qemu="/bin/true",
        refresh_interval=0.5,
    )

    async def run() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            app.screen.query_one("#profile-name", Input).value = "min"
            app.screen.query_one("#profile-kernel", Input).value = "/k"
            app.screen.query_one("#profile-initrd", Input).value = "/i"
            await pilot.click("#save")
            await pilot.pause()

            assert isinstance(app.screen, ProfileFormScreen)
            assert "Ya existe" in app.export_text()
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, ProfilesScreen)
            await pilot.press("q")

    asyncio.run(run())

    assert target.read_text(encoding="utf-8") == original


def test_importar_el_paquete_tui_no_importa_textual():
    code = "import sys, vvm.tui; print('textual' in sys.modules)"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == "False"


def test_invariante_sin_qemu_system_en_la_tui():
    for path in (ROOT / "vvm" / "tui").rglob("*"):
        if path.is_file():
            assert "qemu-system" not in path.read_text(
                encoding="utf-8", errors="replace"
            )


def test_invariante_sin_rutas_proc_en_la_tui():
    for path in (ROOT / "vvm" / "tui").rglob("*"):
        if path.is_file():
            assert "/proc/" not in path.read_text(
                encoding="utf-8", errors="replace"
            )


def test_invariante_sin_subprocess_en_la_tui():
    for path in (ROOT / "vvm" / "tui").rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            assert "subprocess" not in text
            assert "Popen" not in text


def test_editar_un_perfil_existente_conserva_el_resto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    target = _profiles_file(tmp_path)
    iso = tmp_path / "live.iso"
    iso.write_bytes(b"ISO" * 1024)
    profiles.add_profile(
        target,
        profiles.Profile(
            name="live",
            image=str(iso),
            mem_mb=2048,
            disk_mb=0,
        ),
    )
    app = VvmApp(
        profiles_path=target,
        qemu="/bin/true",
        refresh_interval=0.5,
    )

    async def run() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            await pilot.press("e")
            await pilot.pause()
            assert isinstance(app.screen, ProfileFormScreen)
            assert app.screen.editing is not None
            assert app.screen.editing.name == "min"
            assert app.screen.query_one("#profile-name", Input).disabled is True
            app.screen.query_one("#profile-mem", Input).value = "1024"
            app.screen.query_one("#profile-disk", Input).value = "0"
            await pilot.click("#save")
            await pilot.pause()
            assert isinstance(app.screen, ProfilesScreen)
            await pilot.press("q")

    asyncio.run(run())

    loaded = profiles.load_profiles(target)
    assert set(loaded.profiles) == {"live", "min"}
    assert loaded.default == "min"
    assert loaded.get("min").mem_mb == 1024
    assert loaded.get("min").disk_mb == 0
    assert loaded.get("live").mem_mb == 2048


def test_cancelar_el_borrado_no_toca_el_fichero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    target = _profiles_file(tmp_path)
    original = target.read_text(encoding="utf-8")
    app = VvmApp(
        profiles_path=target,
        qemu="/bin/true",
        refresh_interval=0.5,
    )

    async def run() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
            assert isinstance(app.screen, DeleteProfileScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, ProfilesScreen)
            await pilot.press("q")

    asyncio.run(run())
    assert target.read_text(encoding="utf-8") == original


def test_borrar_el_default_reasigna_el_siguiente(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    target = _profiles_file(tmp_path)
    iso = tmp_path / "live.iso"
    iso.write_bytes(b"ISO" * 1024)
    profiles.add_profile(
        target,
        profiles.Profile(
            name="live",
            image=str(iso),
            mem_mb=2048,
            disk_mb=0,
        ),
    )
    app = VvmApp(
        profiles_path=target,
        qemu="/bin/true",
        refresh_interval=0.5,
    )

    async def run() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
            assert isinstance(app.screen, DeleteProfileScreen)
            await pilot.click("#delete-yes")
            await pilot.pause()
            assert isinstance(app.screen, ProfilesScreen)
            assert "min" not in app.export_text()
            await pilot.press("q")

    asyncio.run(run())

    loaded = profiles.load_profiles(target)
    assert set(loaded.profiles) == {"live"}
    assert loaded.default == "live"


def test_la_sesion_respeta_el_wipe_del_perfil(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    target = _profiles_file(tmp_path)
    kernel, initrd = _boot(tmp_path)
    profiles.update_profile(
        target,
        profiles.Profile(
            name="min",
            kernel=str(kernel),
            initrd=str(initrd),
            mem_mb=256,
            disk_mb=8,
            wipe=True,
        ),
    )
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=target,
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with app.run_test(size=(110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                runtime_id = next(iter(app.sessions))
                await pilot.press("s")
                await _wait_finished(pilot, app, runtime_id)
                assert app.sessions[runtime_id].wipe is True
                assert "Wipe: 8 MiB" in app.last_report
                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)

def test_el_selector_arranca_otra_vm_sin_cerrar_las_vivas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=_two_profiles_file(tmp_path),
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                primera = next(iter(app.sessions.values())).session

                await pilot.click("#home")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, ProfilePickerScreen),
                    "home no abrió el selector",
                )
                tabla = app.screen.query_one(DataTable)
                assert tabla.row_count == 2

                # el cursor está en el perfil por defecto: se baja al otro
                await pilot.press("down")
                await pilot.press("enter")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, PreCheckScreen),
                    "enter en el selector no llevó al pre-chequeo",
                )
                assert primera.running
                assert len(app.sessions) == 1

                await pilot.press("escape")
                await _wait_state(
                    pilot,
                    lambda: isinstance(app.screen, MainScreen),
                    "escape en el pre-chequeo no volvió al centro de control",
                )
                assert primera.running
                assert "⌂" in app.export_text()

                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)

def test_la_pista_de_teclas_no_repite_el_footer_y_se_oculta_al_capturar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    monkeypatch.setattr(tui_app.VvmApp, "CONSOLE_FPS", 0)
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=_profiles_file(tmp_path),
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with _running_app(app, (100, 32)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                app._refresh_sessions()
                await pilot.pause()

                tab = app.main_screen.active_tab()
                pista = tab.query_one(".console-hint")
                assert pista.display is True
                assert "enter o Ctrl-G: consola" in str(pista.render())
                # ni el `q` ni el cierre total se repiten: los lleva el footer
                assert "cerrar" not in str(pista.render()).lower()

                view = tab.query_one(ConsoleView)
                view.enter_capture()
                app._refresh_sessions()
                await pilot.pause()
                assert view.capture is True
                assert pista.display is False

                view.leave_capture()
                app._refresh_sessions()
                await pilot.pause()
                assert pista.display is True

                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)

def test_cada_pestana_tiene_su_x_y_cierra_solo_esa_vm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    monkeypatch.setattr(tui_app.VvmApp, "CONSOLE_FPS", 0)
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = VvmApp(
        profiles_path=_two_profiles_file(tmp_path),
        qemu=str(qemu),
        refresh_interval=0.2,
    )
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                await _start_second(pilot)
                await _wait_sessions(pilot, app, 2)

                # la tira propia sustituye a la barra de pestañas de Textual
                assert app.main_screen.query_one(Tabs).display is False
                for runtime_id in app.sessions:
                    assert app.main_screen.query_one(f"#tabbtn-{runtime_id}")
                    assert app.main_screen.query_one(f"#tabclose-{runtime_id}")
                # la cabecera ya no repite el símbolo de estado
                cabecera = app.main_screen.active_tab().query_one(
                    ".session-header"
                ).render()
                assert not str(cabecera).lstrip().startswith("●")

                primero, segundo = list(app.sessions)
                assert app.main_screen.active_runtime_id() == segundo

                # la etiqueta activa cambia de pestaña y se marca
                await pilot.click(f"#tabbtn-{primero}")
                await pilot.pause()
                assert app.main_screen.active_runtime_id() == primero
                assert app.main_screen.query_one(
                    f"#tabbtn-{primero}"
                ).has_class("active-tab")

                # la ✕ de la pestaña NO activa se lleva solo esa VM
                await pilot.click(f"#tabclose-{segundo}")
                await pilot.pause()
                await _confirm_close_vm(pilot)
                await _wait_state(
                    pilot,
                    lambda: segundo not in app.sessions,
                    "la ✕ no retiró la pestaña cerrada",
                )
                assert primero in app.sessions
                await _wait_state(
                    pilot,
                    lambda: not app.main_screen.query(f"#tabitem-{segundo}"),
                    "la tira se quedó con la pestaña cerrada",
                )
                assert app.main_screen.active_runtime_id() == primero

                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)

def test_la_barra_no_tiene_estado_vacio_ni_pistas_falsas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    marker = tmp_path / "qemu.pid"
    qemu = _looping_qemu(tmp_path, marker)
    app = _app(tmp_path, qemu=str(qemu))
    try:

        async def run() -> None:
            async with _running_app(app, (110, 40)) as pilot:
                await pilot.pause()
                await _start_first(pilot)
                await _wait_sessions(pilot, app, 1)
                home = app.main_screen.query_one("#home", Button)
                assert "Elegir perfil para arrancar otra VM" in str(
                    home.tooltip
                )
                # el estado «sin VMs» era inalcanzable: ya no existe
                assert not app.main_screen.query("#empty-state")
                # el informe guardado no pisa al anterior
                nombre = app.report_path().name
                assert nombre.startswith("last-report-") and nombre.endswith(
                    ".txt"
                )
                assert nombre != "last-report.txt"
                await _close_active_and_wait(pilot, app)
                await _quit_profiles(pilot, app)

        asyncio.run(run())
    finally:
        _kill_marked_children(marker)


def test_sin_paleta_de_comandos():
    """La paleta de Textual solo ofrece tema/salir/teclas/captura: no va en VVM."""
    assert VvmApp.ENABLE_COMMAND_PALETTE is False

def test_la_rueda_de_la_consola_pagina_el_historial():
    class FakeConsole:
        def __init__(self):
            self.calls = []

        def page_up(self):
            self.calls.append("up")

        def page_down(self):
            self.calls.append("down")

    console = FakeConsole()
    view = ConsoleView(console)  # type: ignore[arg-type]
    view.refresh_view = lambda: None

    view.on_mouse_scroll_up(SimpleNamespace(stop=lambda: None))
    view.on_mouse_scroll_down(SimpleNamespace(stop=lambda: None))

    assert console.calls == ["up", "down"]



def test_console_view_pega_en_el_guest_solo_en_captura():
    class FakeConsole:
        def __init__(self):
            self.sent = []

        def send(self, data):
            self.sent.append(data)
            return True

    console = FakeConsole()
    view = ConsoleView(console)  # type: ignore[arg-type]
    view.refresh_view = lambda: None
    event = SimpleNamespace(
        text="echo hola\n", stop=lambda: None, prevent_default=lambda: None
    )

    view.on_paste(event)
    assert console.sent == []

    view.capture = True
    view.on_paste(event)
    assert console.sent == [b"echo hola\r"]


def test_copy_to_clipboard_prefiere_wl_copy_y_lo_dice(monkeypatch):
    app = VvmApp(profiles_path=Path("/no/existe/profiles.toml"))
    mensajes: list[str] = []
    app.notify = lambda message, **kwargs: mensajes.append(message)  # type: ignore[method-assign]

    monkeypatch.setattr("vvm.clipboard.copy", lambda text: "wl-copy")
    app.copy_to_clipboard("hola")
    assert app.clipboard == "hola"
    assert mensajes[-1] == "Copiado al portapapeles (wl-copy)"

    monkeypatch.setattr("vvm.clipboard.copy", lambda text: None)
    app.copy_to_clipboard("adiós")
    assert app.clipboard == "adiós"
    assert "OSC 52" in mensajes[-1]


def test_ctrl_c_copia_la_seleccion_en_cualquier_pantalla(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ok
):
    """Antes el Ctrl-C de la app tapaba el copiar de Textual fuera de MainScreen."""
    copiado: list[str] = []
    monkeypatch.setattr(
        "vvm.clipboard.copy", lambda text: copiado.append(text) or "wl-copy"
    )
    app = _app(tmp_path)

    async def run() -> None:
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.pause()
            await app.push_screen(ReportScreen("INFORME\nlinea 2\n"))
            await pilot.pause()
            assert isinstance(app.screen, ReportScreen)
            app.screen.get_selected_text = lambda: "linea 2"  # type: ignore[method-assign]
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert copiado == ["linea 2"]

    asyncio.run(run())
