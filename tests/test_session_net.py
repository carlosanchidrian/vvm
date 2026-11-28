"""Sesión con red: hub, MACs, live.json e informe (SPEC 8a §7-§9)."""

from __future__ import annotations

from pathlib import Path

import pytest

from vvm import audit, net, supervisor
from vvm.session import Session
from vvm.vm import VmConfig


def _snapshot(taken_at: str = "2026-11-28T10:00:00Z", **overrides) -> audit.Snapshot:
    values = {
        "shmem_kb": 1000,
        "mem_available_kb": 4_000_000,
        "shm_entries": (),
        "qemu_pids": (),
        "taken_at": taken_at,
        "memfds": (),
    }
    values.update(overrides)
    return audit.Snapshot(**values)


def _boot(tmp_path: Path) -> tuple[Path, Path]:
    kernel = tmp_path / "vmlinuz"
    initrd = tmp_path / "initramfs"
    kernel.write_bytes(b"kernel")
    initrd.write_bytes(b"initrd")
    return kernel, initrd


def _session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    nets=(),
    guest_ip: str | None = None,
) -> Session:
    kernel, initrd = _boot(tmp_path)
    monkeypatch.setattr(audit, "take_snapshot", lambda: _snapshot())
    return Session(
        VmConfig(
            kernel=str(kernel),
            initrd=str(initrd),
            mem_mb=256,
            disk_mb=0,
            nets=tuple(nets),
            guest_ip=guest_ip,
        ),
        qemu="/bin/true",
        checks=(),
        label="red",
        install_signals=False,
    )


def test_sesion_lab_arranca_hub_y_fija_macs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    calls: list[str] = []

    def fake_hub(segment: str):
        calls.append(segment)
        return tmp_path / f"{segment}.sock"

    monkeypatch.setattr("vvm.session.net.ensure_hub", fake_hub)
    nets = net.parse_attachments(["lab:red1", "nat"], ["8080:80"])
    current = _session(tmp_path, monkeypatch, nets=nets)

    current.start()
    current.wait()
    try:
        assert calls == ["red1"]
        macs = [attachment.mac for attachment in current.config.nets]
        assert all(mac != net.DRY_RUN_MAC for mac in macs)
        assert len(set(macs)) == 2

        path = supervisor.runtime_root() / str(current.session_id) / "live.json"
        live = supervisor.read_live(path)
        assert live is not None
        assert [entry["kind"] for entry in live.nets] == ["lab", "nat"]
        assert live.nets[0]["segment"] == "red1"
        assert live.nets[1]["publishes"][0]["host_port"] == 8080

        report = current.finish(wipe=False)
        assert "- Red de la sesión: lab:red1" in report
        assert "- Red de la sesión: nat (puertos 127.0.0.1:8080→80;" in report
        assert (
            "- El tráfico de red del guest no se audita: es un canal de "
            "salida declarado."
        ) in report
    finally:
        current.close()


def test_sesion_sin_red_no_arranca_hub_ni_toca_el_informe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def fail(_segment: str):
        raise AssertionError("sin red no se arranca ningún hub")

    monkeypatch.setattr("vvm.session.net.ensure_hub", fail)
    current = _session(tmp_path, monkeypatch)

    current.start()
    current.wait()
    try:
        assert current.config.nets == ()
        report = current.finish(wipe=False)
        assert "Red de la sesión" not in report
        assert "El tráfico de red" not in report
    finally:
        current.close()


def test_sesion_guest_ip_va_al_informe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    current = _session(
        tmp_path,
        monkeypatch,
        nets=net.parse_attachments(["lab:red1"]),
        guest_ip="10.9.9.10/24",
    )
    monkeypatch.setattr("vvm.session.net.ensure_hub", lambda _segment: tmp_path)

    current.start()
    current.wait()
    try:
        report = current.finish(wipe=False)
        assert "- IP del guest: estática 10.9.9.10/24" in report
    finally:
        current.close()


def test_fallo_del_hub_aborta_antes_de_qemu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def fail(_segment: str):
        raise RuntimeError("hub roto")

    monkeypatch.setattr("vvm.session.net.ensure_hub", fail)
    current = _session(
        tmp_path, monkeypatch, nets=net.parse_attachments(["lab:red1"])
    )

    with pytest.raises(RuntimeError, match="hub roto"):
        current.start()

    assert current.started is False
    assert current.session_id is not None
    path = supervisor.runtime_root() / str(current.session_id) / "live.json"
    assert not path.exists()
