"""CLI de red: flags, dry-run, errores y `vvm net` (SPEC 8a §5, §11)."""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

from vvm import cli, net, net_host


def _write_profiles(tmp_path: Path, text: str) -> Path:
    directory = tmp_path / "config" / "vvm"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "profiles.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def _boot(tmp_path: Path) -> tuple[Path, Path]:
    kernel = tmp_path / "vmlinuz"
    initrd = tmp_path / "initramfs"
    kernel.write_bytes(b"kernel")
    initrd.write_bytes(b"initrd")
    return kernel, initrd


def _dry_run(
    tmp_path: Path, *extra: str, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    kernel, initrd = _boot(tmp_path)
    code = cli.main(
        [
            "run",
            "--kernel",
            str(kernel),
            "--initrd",
            str(initrd),
            "--dry-run",
            *extra,
        ]
    )
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_dry_run_nat_linea_exacta(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    code, out, err = _dry_run(
        tmp_path,
        "--net",
        "nat",
        "--publish",
        "8080:80",
        capsys=capsys,
    )

    assert code == 0
    assert err == ""
    tokens = shlex.split(out)
    assert "-netdev" in tokens
    assert (
        "user,id=net0,hostfwd=tcp:127.0.0.1:8080-:80" in tokens
    )
    assert "virtio-net-pci,netdev=net0,mac=52:54:00:00:00:00" in tokens
    assert "-nic" not in tokens


def test_dry_run_lab_no_arranca_el_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    def fail(_segment: str):
        raise AssertionError("--dry-run no debe arrancar el hub")

    monkeypatch.setattr(net, "ensure_hub", fail)
    code, out, err = _dry_run(
        tmp_path, "--net", "lab:red1", capsys=capsys
    )

    assert code == 0
    assert err == ""
    tokens = shlex.split(out)
    assert (
        f"stream,id=net0,addr.type=unix,addr.path="
        f"{net.hub_socket_path('red1')}" in tokens
    )


def test_dry_run_bridge_resuelve_e_inyecta_el_puente(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    monkeypatch.setattr(
        net_host,
        "resolve_bridge",
        lambda name=None: net_host.BridgeStatus(
            name="br0", kind="hostonly"
        ),
    )
    monkeypatch.setattr(net_host, "check_bridge_helper", lambda _name: None)

    code, out, _err = _dry_run(
        tmp_path, "--net", "bridge", capsys=capsys
    )

    assert code == 0
    assert "bridge,id=net0,br=br0" in shlex.split(out)


def test_dry_run_bridge_no_exige_el_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    monkeypatch.setattr(
        net_host,
        "resolve_bridge",
        lambda name=None: net_host.BridgeStatus(
            name="br0", kind="hostonly"
        ),
    )

    def fail(_name: str) -> None:
        raise ValueError("falta el helper")

    monkeypatch.setattr(net_host, "check_bridge_helper", fail)

    code, out, err = _dry_run(
        tmp_path, "--net", "bridge", capsys=capsys
    )

    assert code == 0
    assert err == ""
    assert "bridge,id=net0,br=br0" in shlex.split(out)


def test_dry_run_guest_ip_y_nic_model(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    code, out, _err = _dry_run(
        tmp_path,
        "--net",
        "nat",
        "--guest-ip",
        "10.9.9.10/24,10.9.9.1",
        "--nic-model",
        "e1000e",
        capsys=capsys,
    )

    assert code == 0
    tokens = shlex.split(out)
    assert "console=ttyS0 ip=10.9.9.10::10.9.9.1:255.255.255.0::eth0:off" in tokens
    assert "e1000e,netdev=net0,mac=52:54:00:00:00:00" in tokens


def test_sin_net_la_linea_conserva_nic_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    code, out, _err = _dry_run(tmp_path, capsys=capsys)

    assert code == 0
    tokens = shlex.split(out)
    assert tokens[tokens.index("-nic") + 1] == "none"
    assert "-netdev" not in tokens


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--net", "vlan"], "--net desconocido 'vlan'"),
        (["--net", "lab:Red"], "el segmento 'Red' no vale"),
        (["--publish", "8080:80"], "--publish exige un --net nat"),
        (["--no-uplink"], "--no-uplink solo vale con --net nat"),
        (
            ["--net", "nat", "--net", "nat"],
            "solo puede haber un --net nat por sesión",
        ),
        (
            ["--net", "lab:red1", "--net", "lab:red1"],
            "el segmento 'red1' está repetido",
        ),
        (
            ["--net", "nat", "--net", "nat", "--net", "bridge",
             "--net", "lab:red1", "--net", "lab:red2"],
            "no caben más de 4 NICs",
        ),
        (["--net", "nat", "--nic-model", "rtl8139"], "--nic-model 'rtl8139'"),
        (
            ["--net", "nat", "--guest-ip", "10.9.9.10"],
            "--guest-ip '10.9.9.10' no vale",
        ),
        (
            ["--guest-ip", "dhcp"],
            "--guest-ip exige al menos un --net",
        ),
    ],
)
def test_errores_de_red_salen_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    message: str | None,
):
    code, out, err = _dry_run(tmp_path, *extra, capsys=capsys)

    assert code == 2
    assert out == ""
    if message is not None:
        assert message in err


def test_guest_ip_con_imagen_sale_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    image = tmp_path / "live.iso"
    image.write_bytes(b"iso")

    code = cli.main(
        ["run", "--image", str(image), "--guest-ip", "dhcp", "--dry-run"]
    )
    captured = capsys.readouterr()

    assert code == 2
    assert "--guest-ip solo vale en modo kernel" in captured.err


def test_perfil_y_flags_producen_la_misma_linea(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    _env(monkeypatch, tmp_path)
    kernel, initrd = _boot(tmp_path)
    _write_profiles(
        tmp_path,
        f"""
[profiles.kali]
kernel = "{kernel}"
initrd = "{initrd}"
net = ["lab:red1", "nat"]
publish = ["8080:80"]
guest_ip = "dhcp"
nic_model = "e1000e"
""",
    )

    assert cli.main(["run", "--profile", "kali", "--dry-run"]) == 0
    profile_line = capsys.readouterr().out

    assert (
        cli.main(
            [
                "run",
                "--kernel",
                str(kernel),
                "--initrd",
                str(initrd),
                "--net",
                "lab:red1",
                "--net",
                "nat",
                "--publish",
                "8080:80",
                "--guest-ip",
                "dhcp",
                "--nic-model",
                "e1000e",
                "--dry-run",
            ]
        )
        == 0
    )
    flag_line = capsys.readouterr().out

    assert profile_line == flag_line


def test_net_explicito_sustituye_la_red_del_perfil(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    _env(monkeypatch, tmp_path)
    kernel, initrd = _boot(tmp_path)
    _write_profiles(
        tmp_path,
        f"""
[profiles.kali]
kernel = "{kernel}"
initrd = "{initrd}"
net = ["nat"]
publish = ["8080:80"]
no_uplink = true
""",
    )

    assert (
        cli.main(
            ["run", "--profile", "kali", "--net", "lab:red1", "--dry-run"]
        )
        == 0
    )
    tokens = shlex.split(capsys.readouterr().out)
    assert any(token.startswith("stream,id=net0") for token in tokens)
    assert not any(token.startswith("user,id=") for token in tokens)
    assert not any(token.startswith("hostfwd=") for token in tokens)


def test_net_status_json_y_texto(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    data = {
        "bridges": {
            "br-lan": {"name": "br-lan", "kind": "lan", "detail": "LAN"},
            "br0": {"name": "br0", "kind": "hostonly", "detail": "sin puerto"},
        },
        "helper": {"ok": True, "detail": "setuid", "path": "/h"},
        "bridge_conf": {"ok": True, "detail": "allow br0", "path": "/c"},
        "auto": {"bridge": "br-lan", "detail": "LAN", "error": None},
    }
    monkeypatch.setattr(net_host, "status_data", lambda: data)

    assert cli.main(["net", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == data

    assert cli.main(["net", "status"]) == 0
    assert "br-lan" in capsys.readouterr().out


def test_net_setup_y_teardown_imprimen_las_lineas(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    calls: list[tuple[str, bool]] = []

    def fake_setup(*, dry_run: bool, interface: str):
        calls.append(("setup", dry_run))
        assert interface == "enp8s0"
        return ["nmcli con up br0"]

    def fake_teardown(*, dry_run: bool, interface: str):
        calls.append(("teardown", dry_run))
        assert interface == "enp8s0"
        return ["nmcli con delete br0"]

    monkeypatch.setattr(net_host, "setup", fake_setup)
    monkeypatch.setattr(net_host, "teardown", fake_teardown)

    assert cli.main(["net", "setup", "--dry-run"]) == 0
    assert capsys.readouterr().out.strip() == "nmcli con up br0"
    assert cli.main(["net", "teardown", "--dry-run"]) == 0
    assert capsys.readouterr().out.strip() == "nmcli con delete br0"
    assert calls == [("setup", True), ("teardown", True)]


def test_net_setup_sin_root_sale_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    def fail(**_kwargs):
        raise ValueError("vvm net setup necesita root: sudo vvm net setup")

    monkeypatch.setattr(net_host, "setup", fail)

    assert cli.main(["net", "setup"]) == 2
    assert "sudo vvm net setup" in capsys.readouterr().err


def test_net_sin_subcomando_sale_2(capsys: pytest.CaptureFixture[str]):
    assert cli.main(["net"]) == 2
    assert "vvm net status" in capsys.readouterr().err
