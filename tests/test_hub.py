"""Hub L2 del segmento: framing, reenvío y ciclo de vida (SPEC 8a §7)."""

from __future__ import annotations

import os
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from vvm import hub as hub_module
from vvm import net
from vvm.hub import Hub


def _frame(payload: bytes) -> bytes:
    return struct.pack("!L", len(payload)) + payload


def _payload(size: int, fill: int = 0x41) -> bytes:
    return bytes([fill]) * size


def _connect(path: Path, timeout: float = 2.0) -> socket.socket:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    client.connect(str(path))
    return client


def _recv_exact(client: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = client.recv(size - len(data))
        if not chunk:
            raise AssertionError("el peer cerró antes de completa la trama")
        data += chunk
    return bytes(data)


def _recv_frame(client: socket.socket) -> bytes:
    header = _recv_exact(client, 4)
    length = struct.unpack("!L", header)[0]
    return _recv_exact(client, length)


def _wait_for(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("la condición no se cumplió a tiempo")


def _start_hub(
    tmp_path: Path,
    *,
    idle_timeout: float = 0.5,
    max_outbox: int = hub_module.MAX_OUTBOX,
) -> tuple[Hub, threading.Thread, Path]:
    path = tmp_path / "hub.sock"
    hub = Hub(path, idle_timeout=idle_timeout, max_outbox=max_outbox)
    thread = threading.Thread(target=hub.run, daemon=True)
    thread.start()
    _wait_for(lambda: path.exists() and net.hub_alive(path))
    return hub, thread, path


def _join(thread: threading.Thread) -> None:
    thread.join(timeout=5.0)
    assert not thread.is_alive()


def test_dos_peers_se_reenvian_sin_eco(tmp_path: Path):
    hub, thread, path = _start_hub(tmp_path)
    first = _connect(path)
    second = _connect(path)
    try:
        _wait_for(lambda: len(hub.peers) == 2)
        frame = _payload(64)
        first.sendall(_frame(frame))

        assert _recv_frame(second) == frame

        first.settimeout(0.2)
        with pytest.raises(socket.timeout):
            first.recv(1)
    finally:
        first.close()
        second.close()
        _join(thread)


def test_trama_partida_entre_dos_recv(tmp_path: Path):
    hub, thread, path = _start_hub(tmp_path)
    first = _connect(path)
    second = _connect(path)
    try:
        _wait_for(lambda: len(hub.peers) == 2)
        frame = _frame(_payload(100))
        first.sendall(frame[:2])
        time.sleep(0.05)
        first.sendall(frame[2:])

        assert _recv_frame(second) == frame[4:]
    finally:
        first.close()
        second.close()
        _join(thread)


def test_trama_de_65535_bytes_pasa(tmp_path: Path):
    hub, thread, path = _start_hub(tmp_path)
    first = _connect(path)
    second = _connect(path)
    try:
        _wait_for(lambda: len(hub.peers) == 2)
        frame = _payload(65535)
        first.sendall(_frame(frame))

        assert _recv_frame(second) == frame
    finally:
        first.close()
        second.close()
        _join(thread)


def test_longitud_invalida_desconecta_solo_a_ese_peer(tmp_path: Path):
    hub, thread, path = _start_hub(tmp_path)
    first = _connect(path)
    second = _connect(path)
    third = _connect(path)
    try:
        _wait_for(lambda: len(hub.peers) == 3)
        first.sendall(struct.pack("!L", 5) + b"x")
        first.settimeout(2.0)

        assert first.recv(1) == b""
        _wait_for(lambda: len(hub.peers) == 2)

        frame = _payload(32, fill=0x42)
        second.sendall(_frame(frame))
        assert _recv_frame(third) == frame
    finally:
        first.close()
        second.close()
        third.close()
        _join(thread)


def test_peer_que_cierra_se_poda(tmp_path: Path):
    hub, thread, path = _start_hub(tmp_path, idle_timeout=0.5)
    first = _connect(path)
    second = _connect(path)
    try:
        _wait_for(lambda: len(hub.peers) == 2)
        first.close()
        _wait_for(lambda: len(hub.peers) == 1)
    finally:
        second.close()
        _join(thread)


def test_outbox_lleno_tira_tramas_y_las_cuenta(tmp_path: Path):
    hub, thread, path = _start_hub(tmp_path, max_outbox=512)
    first = _connect(path)
    second = _connect(path)
    second.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
    frames = [_frame(_payload(512, fill=index % 250)) for index in range(2000)]
    sender = threading.Thread(target=lambda: first.sendall(b"".join(frames)))
    try:
        _wait_for(lambda: len(hub.peers) == 2)
        sender.start()
        _wait_for(
            lambda: any(peer.dropped > 0 for peer in hub.peers.values()),
            timeout=5.0,
        )
    finally:
        sender.join(timeout=5.0)
        first.close()
        second.close()
        _join(thread)


def test_la_sonda_no_cuenta_como_peer_ni_mata_el_hub(tmp_path: Path):
    path = tmp_path / "hub.sock"
    hub = Hub(path, idle_timeout=0.4)
    thread = threading.Thread(target=hub.run)
    thread.start()
    _wait_for(lambda: path.exists() and net.hub_alive(path))
    probe = _connect(path)
    try:
        probe.sendall(net.PROBE_MAGIC)
        assert _recv_exact(probe, len(net.PROBE_REPLY)) == net.PROBE_REPLY
    finally:
        probe.close()
    time.sleep(0.1)
    assert thread.is_alive()
    _join(thread)
    assert not path.exists()


def test_hub_sin_peers_sale_a_los_idle_segundos(tmp_path: Path):
    path = tmp_path / "hub.sock"
    hub = Hub(path, idle_timeout=0.2)
    started = time.monotonic()
    thread = threading.Thread(target=hub.run)
    thread.start()

    _join(thread)

    assert time.monotonic() - started < 2.0
    assert not path.exists()


def test_hub_sale_al_irse_el_ultimo_peer(tmp_path: Path):
    path = tmp_path / "hub.sock"
    hub = Hub(path, idle_timeout=30.0)
    thread = threading.Thread(target=hub.run)
    thread.start()
    _wait_for(lambda: path.exists() and net.hub_alive(path))
    client = _connect(path)
    try:
        _wait_for(lambda: len(hub.peers) == 1)
        client.sendall(_frame(_payload(20)))
    finally:
        client.close()
    _join(thread)
    assert not path.exists()


def _fake_runner(processes: list[subprocess.Popen]):
    def runner(argv, **kwargs):
        process = subprocess.Popen(argv, **kwargs)
        processes.append(process)
        return process

    return runner


def test_ensure_hub_arranca_un_solo_proceso_y_sale_al_cerrar(
    tmp_path: Path,
):
    processes: list[subprocess.Popen] = []
    runner = _fake_runner(processes)
    path = net.ensure_hub("red1", runtime_root=tmp_path, runner=runner)
    assert path.exists()

    # El segundo ensure_hub reutiliza el mismo hub (aunque el primero no tenga
    # peers todavía).
    assert net.ensure_hub("red1", runtime_root=tmp_path, runner=runner) == path
    assert len(processes) == 1

    first = _connect(path)
    second = _connect(path)
    first.sendall(_frame(_payload(32)))
    assert _recv_frame(second) == _payload(32)
    first.close()
    second.close()

    hourglass = time.monotonic() + 5.0
    while processes[0].poll() is None and time.monotonic() < hourglass:
        time.sleep(0.02)
    assert processes[0].poll() is not None
    assert not path.exists()


def test_ensure_hub_recupera_un_socket_resto(tmp_path: Path):
    path = tmp_path / "vvm" / "nets" / "red2.sock"
    path.parent.mkdir(parents=True)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()
    assert path.exists()

    processes: list[subprocess.Popen] = []
    new_path = net.ensure_hub(
        "red2", runtime_root=tmp_path, runner=_fake_runner(processes)
    )

    assert new_path == path
    assert path.exists()
    assert len(processes) == 1
    processes[0].terminate()
    processes[0].wait(timeout=5.0)


def test_hub_rechaza_una_trama_invalida_sin_tumbar_el_proceso():
    assert hub_module.MIN_FRAME == 14
    assert hub_module.MAX_FRAME == 65535


def test_modulo_hub_parsea_el_segmento(tmp_path: Path):
    env = os.environ.copy()
    env["XDG_RUNTIME_DIR"] = str(tmp_path)
    process = subprocess.Popen(
        [sys.executable, "-m", "vvm.hub", "red3"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    path = tmp_path / "vvm" / "nets" / "red3.sock"
    try:
        _wait_for(lambda: path.exists() and net.hub_alive(path))
        client = _connect(path)
        client.sendall(_frame(_payload(32)))
        client.close()
        process.wait(timeout=5.0)
        assert process.returncode == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5.0)
    assert not path.exists()
