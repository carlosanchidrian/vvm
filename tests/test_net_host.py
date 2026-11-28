"""Estado y setup de los puentes del host (SPEC tramo 8a §5, §14).

Todo corre con un `/sys` falso, un helper y un `bridge.conf` bajo `tmp_path`,
y un runner de `nmcli`/`chmod` que solo apunta llamadas: sin root y sin red.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from vvm import net_host


class FakeResult:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRunner:
    """Imita `nmcli` y `chmod`; `chmod` sí cambia el modo del helper falso."""

    def __init__(self, rows=()):
        self.rows = [tuple(row) for row in rows]
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        if argv[:3] == ["nmcli", "-g", "connection.interface-name"]:
            name = argv[-1]
            for row in self.rows:
                if row[0] == name:
                    value = row[3] if len(row) > 3 else ""
                    return FakeResult(stdout=f"{value}\n")
            return FakeResult(stdout="\n")
        if argv[-2:] == ["con", "show"]:
            out = "\n".join(":".join(row[:3]) for row in self.rows)
            return FakeResult(stdout=f"{out}\n" if out else "")
        if argv[:2] == ["nmcli", "con"] and len(argv) > 2:
            if argv[2] == "add":
                kind = argv[argv.index("type") + 1]
                ifname = argv[argv.index("ifname") + 1]
                name = argv[argv.index("con-name") + 1]
                self.rows.append((name, ifname, kind, ifname))
                return FakeResult()
            if argv[2] == "delete":
                self.rows = [row for row in self.rows if row[0] != argv[3]]
                return FakeResult()
        if argv[0] == "chmod":
            path = Path(argv[-1])
            os.chmod(path, os.stat(path).st_mode | stat.S_ISUID)
            return FakeResult()
        return FakeResult()


def fail_if_called(argv):  # pragma: no cover - solo si algo ejecuta de más
    raise AssertionError(f"no debía ejecutarse nada: {argv}")


def make_device(
    sys_dir: Path, name: str, *, up: bool = True, carrier: int = 1
) -> Path:
    base = sys_dir / name
    base.mkdir(parents=True, exist_ok=True)
    (base / "flags").write_text("0x1003" if up else "0x1002")
    (base / "carrier").write_text(str(carrier))
    return base


def make_bridge(
    sys_dir: Path,
    name: str,
    *,
    up: bool = True,
    ports=(),
    operstate: str = "down",
) -> Path:
    base = sys_dir / name
    (base / "bridge").mkdir(parents=True)
    (base / "flags").write_text("0x1003" if up else "0x1002")
    (base / "operstate").write_text(operstate)
    brif = base / "brif"
    brif.mkdir()
    for port in ports:
        (brif / port).mkdir()
    return base


def make_helper(tmp_path: Path, *, setuid: bool = False) -> Path:
    helper = tmp_path / "qemu-bridge-helper"
    helper.write_text("#!/bin/true\n")
    os.chmod(helper, 0o4755 if setuid else 0o755)
    return helper


# --- Clasificador ----------------------------------------------------------


def test_clasifica_brif_vacio_como_hostonly(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br0")
    status = net_host.classify_bridge("br0", sys_dir=sys_dir)
    assert status.kind == "hostonly"
    assert status.ports == ()


def test_clasifica_puerto_con_cable_como_lan(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br-lan", ports={"enp8s0"})
    make_device(sys_dir, "enp8s0", carrier=1)
    status = net_host.classify_bridge("br-lan", sys_dir=sys_dir)
    assert status.kind == "lan"
    assert status.port == "enp8s0"


def test_clasifica_puerto_sin_carrier_como_down(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br-lan", ports={"enp8s0"})
    make_device(sys_dir, "enp8s0", carrier=0)
    status = net_host.classify_bridge("br-lan", sys_dir=sys_dir)
    assert status.kind == "down"
    assert status.port == "enp8s0"


def test_clasifica_puerto_wifi_como_wifi(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br0", ports={"wlp9s0"})
    status = net_host.classify_bridge("br0", sys_dir=sys_dir)
    assert status.kind == "wifi"
    assert status.port == "wlp9s0"
    assert "wlp9s0" in status.detail


def test_clasifica_admin_down_aunque_el_puente_exista(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br0", up=False)
    assert net_host.classify_bridge("br0", sys_dir=sys_dir).kind == "admin-down"


def test_clasifica_inexistente_como_missing(tmp_path):
    status = net_host.classify_bridge("br9", sys_dir=tmp_path / "sys")
    assert status.kind == "missing"


def test_br0_real_admin_up_operstate_down_sin_puertos_es_hostonly(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br0", up=True, operstate="down")
    status = net_host.classify_bridge("br0", sys_dir=sys_dir)
    assert status.kind == "hostonly"


def test_un_tap_dentro_de_br0_no_lo_convierte_en_lan(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br0", ports={"tap0"})
    make_device(sys_dir, "tap0", carrier=1)

    status = net_host.classify_bridge("br0", sys_dir=sys_dir)

    assert status.kind == "hostonly"
    assert status.ports == ("tap0",)
    assert net_host.resolve_bridge(None, sys_dir=sys_dir).name == "br0"


# --- Resolución y mensajes exactos ----------------------------------------


def test_auto_elige_br_lan_con_cable(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br-lan", ports={"enp8s0"})
    make_device(sys_dir, "enp8s0", carrier=1)
    make_bridge(sys_dir, "br0")
    assert net_host.resolve_bridge(None, sys_dir=sys_dir).name == "br-lan"


def test_auto_cae_a_br0_sin_cable(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br-lan", ports={"enp8s0"})
    make_device(sys_dir, "enp8s0", carrier=0)
    make_bridge(sys_dir, "br0")
    assert net_host.resolve_bridge(None, sys_dir=sys_dir).name == "br0"


def test_auto_sin_puentes_falla_con_el_mensaje_del_spec(tmp_path):
    with pytest.raises(ValueError) as error:
        net_host.resolve_bridge(None, sys_dir=tmp_path / "sys")
    assert str(error.value) == (
        "--net bridge sin nombre: no encuentro 'br-lan' (LAN) ni 'br0' "
        "(solo-host); crea uno o pasa bridge:<puente>"
    )


def test_br_lan_explicito_sin_carrier_no_cae_a_br0(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br-lan", ports={"enp8s0"})
    make_device(sys_dir, "enp8s0", carrier=0)
    make_bridge(sys_dir, "br0")
    with pytest.raises(ValueError) as error:
        net_host.resolve_bridge("br-lan", sys_dir=sys_dir)
    assert str(error.value) == (
        "el puente 'br-lan' no tiene ningún puerto con carrier: "
        "¿cable desconectado?"
    )


@pytest.mark.parametrize(
    ("make", "expected"),
    [
        (
            lambda sys_dir: None,
            "el puente 'br9' no existe o no es un puente",
        ),
        (
            lambda sys_dir: make_bridge(sys_dir, "br9", ports={"wlp9s0"}),
            "el puente 'br9' tiene un puerto Wi-Fi (wlp9s0): "
            "un puente sobre Wi-Fi no funciona",
        ),
        (
            lambda sys_dir: make_bridge(sys_dir, "br9", up=False),
            "el puente 'br9' está abajo: ip link set br9 up (necesita root)",
        ),
        (
            lambda sys_dir: (
                make_bridge(sys_dir, "br9", ports={"enp8s0"}),
                make_device(sys_dir, "enp8s0", carrier=0),
            ),
            "el puente 'br9' no tiene ningún puerto con carrier: "
            "¿cable desconectado?",
        ),
    ],
)
def test_mensajes_exactos_de_resolucion(tmp_path, make, expected):
    sys_dir = tmp_path / "sys"
    make(sys_dir)
    with pytest.raises(ValueError) as error:
        net_host.resolve_bridge("br9", sys_dir=sys_dir)
    assert str(error.value) == expected


# --- Preflight del helper --------------------------------------------------


def test_helper_sin_setuid_falla_con_mensaje_exacto(tmp_path):
    helper = make_helper(tmp_path, setuid=False)
    with pytest.raises(ValueError) as error:
        net_host.check_bridge_helper(
            "br0", helper=helper, bridge_conf=tmp_path / "sin.conf", euid=1000
        )
    assert str(error.value) == (
        "qemu-bridge-helper no tiene permisos: "
        f"sudo chmod u+s {helper}"
    )


def test_helper_como_root_no_necesita_setuid(tmp_path):
    helper = make_helper(tmp_path, setuid=False)
    conf = tmp_path / "bridge.conf"
    conf.write_text("allow br0\n")
    net_host.check_bridge_helper(
        "br0", helper=helper, bridge_conf=conf, euid=0
    )


def test_helper_inexistente_dice_la_ruta(tmp_path):
    missing = tmp_path / "no-helper"
    with pytest.raises(ValueError) as error:
        net_host.check_bridge_helper(
            "br0", helper=missing, bridge_conf=tmp_path / "x", euid=0
        )
    assert str(missing) in str(error.value)


def test_bridge_conf_sin_allow_falla_con_mensaje_exacto(tmp_path):
    helper = make_helper(tmp_path, setuid=True)
    conf = tmp_path / "bridge.conf"
    conf.write_text("allow br-lan\n")
    with pytest.raises(ValueError) as error:
        net_host.check_bridge_helper(
            "br0", helper=helper, bridge_conf=conf, euid=1000
        )
    assert str(error.value) == (
        f"el puente 'br0' no está permitido en {conf}: añade 'allow br0'"
    )


def test_bridge_conf_allow_all_vale(tmp_path):
    helper = make_helper(tmp_path, setuid=True)
    conf = tmp_path / "bridge.conf"
    conf.write_text("allow all\n")
    net_host.check_bridge_helper(
        "cualquiera", helper=helper, bridge_conf=conf, euid=1000
    )


# --- status_data / format_status ------------------------------------------


def test_status_data_y_texto_con_host_falso(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br-lan", ports={"enp8s0"})
    make_device(sys_dir, "enp8s0", carrier=1)
    make_bridge(sys_dir, "br0")
    helper = make_helper(tmp_path, setuid=True)
    conf = tmp_path / "qemu" / "bridge.conf"
    conf.parent.mkdir()
    conf.write_text("allow br0\nallow br-lan\n")

    data = net_host.status_data(
        sys_dir=sys_dir, helper=helper, bridge_conf=conf, euid=1000
    )
    assert set(data) == {"bridges", "helper", "bridge_conf", "auto"}
    assert data["bridges"]["br-lan"]["kind"] == "lan"
    assert data["bridges"]["br0"]["kind"] == "hostonly"
    assert data["helper"]["ok"] is True
    assert data["bridge_conf"]["ok"] is True
    assert data["auto"]["bridge"] == "br-lan"
    json.dumps(data)  # serializable y estable

    text = net_host.format_status(data)
    assert "br-lan" in text
    assert "LAN por enp8s0" in text
    assert "solo-host" in text
    assert "Helper de QEMU: ok" in text
    assert "bridge.conf: ok" in text
    assert "--net bridge elegiría: br-lan" in text


def test_status_sin_nada_dice_que_no_hay_puente(tmp_path):
    sys_dir = tmp_path / "sys"
    sys_dir.mkdir()
    data = net_host.status_data(
        sys_dir=sys_dir,
        helper=tmp_path / "no-helper",
        bridge_conf=tmp_path / "qemu" / "bridge.conf",
        euid=1000,
    )
    assert data["auto"]["bridge"] is None
    assert data["auto"]["error"] == net_host.AUTO_BRIDGE_ERROR
    assert data["helper"]["ok"] is False
    assert data["bridge_conf"]["ok"] is False
    text = net_host.format_status(data)
    assert "--net bridge no encontraría puente" in text
    assert "Helper de QEMU: no" in text


# --- setup -----------------------------------------------------------------


def test_setup_dry_run_devuelve_argv_dorado_y_no_toca_nada(tmp_path):
    sys_dir = tmp_path / "sys"
    sys_dir.mkdir()
    helper = tmp_path / "qemu-bridge-helper"
    conf = tmp_path / "etc" / "qemu" / "bridge.conf"

    lines = net_host.setup(
        dry_run=True,
        interface="enp8s0",
        runner=fail_if_called,
        is_root=False,
        sys_dir=sys_dir,
        helper=helper,
        bridge_conf=conf,
    )

    assert lines == [
        "nmcli con add type bridge ifname br0 con-name br0 bridge.stp no "
        "ipv4.method manual ipv4.addresses 192.168.77.1/24 ipv6.method ignore",
        "nmcli con up br0",
        "nmcli con add type bridge ifname br-lan con-name br-lan bridge.stp "
        "no ipv4.method auto ipv6.method ignore",
        "nmcli con add type ethernet ifname enp8s0 con-name br-lan-port "
        "controller br-lan port-type bridge",
        "nmcli con mod br-lan ipv4.never-default yes",
        "nmcli con mod br-lan-port connection.autoconnect no",
        "nmcli con mod br-lan connection.autoconnect no",
        f"chmod u+s {helper}",
        f"mkdir -p {conf.parent}",
        f"printf '%s\\n' 'allow br0' 'allow br-lan' > {conf}",
    ]
    assert not helper.exists()
    assert not conf.parent.exists()


def test_setup_sube_el_puerto_aunque_la_interfaz_este_up(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br-lan")
    make_device(sys_dir, "enp8s0", up=True)

    lines = net_host.setup(
        dry_run=True,
        interface="enp8s0",
        runner=fail_if_called,
        is_root=False,
        sys_dir=sys_dir,
        helper=tmp_path / "helper",
        bridge_conf=tmp_path / "conf",
    )

    assert "nmcli con up br-lan-port" in lines


def test_old_profile_detecta_el_inactivo_por_interface_name():
    rows = [
        ("br0", "br0", "bridge", "br0"),
        ("netplan-enp8s0", "", "802-3-ethernet", "enp8s0"),
    ]

    assert net_host._old_profile(rows, "enp8s0") == "netplan-enp8s0"

def test_setup_sin_cable_no_activa_br_lan(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br-lan")
    make_device(sys_dir, "enp8s0", carrier=0)

    lines = net_host.setup(
        dry_run=True,
        interface="enp8s0",
        runner=fail_if_called,
        is_root=False,
        sys_dir=sys_dir,
        helper=tmp_path / "helper",
        bridge_conf=tmp_path / "conf",
    )

    assert "nmcli con mod br-lan ipv4.never-default yes" in lines
    assert "nmcli con mod br-lan connection.autoconnect no" in lines
    assert "nmcli con mod br-lan-port connection.autoconnect no" in lines
    assert "nmcli con down br-lan" in lines
    assert "nmcli con up br-lan" not in lines
    assert "nmcli con up br-lan-port" not in lines


def test_setup_con_cable_sube_el_puerto_y_deja_autoconnect(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br-lan")
    make_device(sys_dir, "enp8s0", carrier=1)

    lines = net_host.setup(
        dry_run=True,
        interface="enp8s0",
        runner=fail_if_called,
        is_root=False,
        sys_dir=sys_dir,
        helper=tmp_path / "helper",
        bridge_conf=tmp_path / "conf",
    )

    assert "nmcli con mod br-lan connection.autoconnect yes" in lines
    assert "nmcli con mod br-lan-port connection.autoconnect yes" in lines
    assert "nmcli con up br-lan-port" in lines


def test_old_profile_usa_el_nombre_netplan_si_no_hay_interface_name():
    rows = [("netplan-enp8s0", "", "802-3-ethernet", "")]

    assert net_host._old_profile(rows, "enp8s0") == "netplan-enp8s0"



def test_nmcli_connections_pregunta_interface_name_si_device_vacio():
    runner = FakeRunner(
        [("netplan-enp8s0", "", "802-3-ethernet", "enp8s0")]
    )

    rows = net_host._nmcli_connections(runner)

    assert rows == [
        ("netplan-enp8s0", "", "802-3-ethernet", "enp8s0")
    ]
    assert [
        "nmcli",
        "-g",
        "connection.interface-name",
        "con",
        "show",
        "netplan-enp8s0",
    ] in runner.calls



def test_setup_sin_root_falla_con_el_comando_exacto(tmp_path):
    with pytest.raises(ValueError) as error:
        net_host.setup(
            runner=fail_if_called,
            is_root=False,
            sys_dir=tmp_path / "sys",
            helper=tmp_path / "helper",
            bridge_conf=tmp_path / "conf",
        )
    assert str(error.value) == "vvm net setup necesita root: sudo vvm net setup"


def test_setup_real_es_idempotente(tmp_path):
    sys_dir = tmp_path / "sys"
    sys_dir.mkdir()
    helper = make_helper(tmp_path, setuid=False)
    conf = tmp_path / "etc" / "qemu" / "bridge.conf"
    runner = FakeRunner()

    first = net_host.setup(
        runner=runner,
        is_root=True,
        sys_dir=sys_dir,
        helper=helper,
        bridge_conf=conf,
    )
    assert any("con add" in line for line in first)
    assert any(line.startswith("chmod") for line in first)
    assert conf.exists()
    assert helper.stat().st_mode & stat.S_ISUID

    second = net_host.setup(
        runner=runner,
        is_root=True,
        sys_dir=sys_dir,
        helper=helper,
        bridge_conf=conf,
    )
    assert not any("con add" in line for line in second)
    assert not any(line.startswith("chmod") for line in second)
    assert not any(
        line.startswith(("printf", "mkdir", "cp")) for line in second
    )
    assert list(conf.parent.glob("bridge.conf.bak.*")) == []


def test_setup_conserva_bridge_conf_y_crea_bak(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br0")
    make_bridge(sys_dir, "br-lan")
    make_device(sys_dir, "enp8s0")
    helper = make_helper(tmp_path, setuid=True)
    conf = tmp_path / "qemu" / "bridge.conf"
    conf.parent.mkdir()
    original = "allow br0\n# comentario que se conserva\n"
    conf.write_text(original)
    rows = [
        ("br0", "br0", "bridge"),
        ("br-lan", "br-lan", "bridge"),
        ("br-lan-port", "enp8s0", "ethernet"),
    ]

    lines = net_host.setup(
        runner=FakeRunner(rows),
        is_root=True,
        sys_dir=sys_dir,
        helper=helper,
        bridge_conf=conf,
    )

    conf_lines = [
        line for line in lines if line.startswith(("cp ", "printf "))
    ]
    assert len(conf_lines) == 2
    assert conf_lines[0].startswith("cp -p ")
    assert conf_lines[1].startswith("printf ")
    backups = list(conf.parent.glob("bridge.conf.bak.*"))
    assert len(backups) == 1
    assert backups[0].read_text() == original
    assert conf.read_text() == original + "allow br-lan\n"
    assert stat.S_IMODE(conf.stat().st_mode) == 0o644


def test_setup_sin_helper_falla_y_no_ejecuta_nmcli(tmp_path):
    with pytest.raises(ValueError) as error:
        net_host.setup(
            runner=fail_if_called,
            is_root=True,
            sys_dir=tmp_path / "sys",
            helper=tmp_path / "no-helper",
            bridge_conf=tmp_path / "conf",
        )
    assert "no-helper" in str(error.value)
    assert "no encuentro el helper de QEMU" in str(error.value)


def test_setup_sin_nmcli_falla_sin_tocar_nada(tmp_path):
    helper = make_helper(tmp_path, setuid=True)

    def no_nmcli(argv):
        return FakeResult(returncode=1, stderr="Error: nmcli no está")

    with pytest.raises(RuntimeError) as error:
        net_host.setup(
            runner=no_nmcli,
            is_root=True,
            sys_dir=tmp_path / "sys",
            helper=helper,
            bridge_conf=tmp_path / "conf",
        )
    assert "no hay nmcli o NetworkManager no responde" in str(error.value)


# --- teardown --------------------------------------------------------------


def test_teardown_borra_en_orden_y_restaura_autoconnect(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br0")
    make_bridge(sys_dir, "br-lan")
    make_device(sys_dir, "enp8s0")
    rows = [
        ("br-lan-port", "enp8s0", "ethernet", "enp8s0"),
        ("br-lan", "br-lan", "bridge", "br-lan"),
        ("br0", "br0", "bridge", "br0"),
        ("netplan-enp8s0", "", "ethernet", "enp8s0"),
    ]
    runner = FakeRunner(rows)

    lines = net_host.teardown(
        runner=runner,
        is_root=True,
        sys_dir=sys_dir,
        interface="enp8s0",
    )

    assert lines[:-1] == [
        "nmcli con delete br-lan-port",
        "nmcli con delete br-lan",
        "nmcli con delete br0",
        "nmcli con mod netplan-enp8s0 connection.autoconnect yes",
    ]
    assert lines[-1] == f"# {net_host.HELPER_NOTE}"
    assert runner.calls[0] == [
        "nmcli", "-t", "-f", "NAME,DEVICE,TYPE", "con", "show",
    ]
    assert [
        "nmcli", "-g", "connection.interface-name", "con", "show",
        "netplan-enp8s0",
    ] in runner.calls


def test_teardown_dry_run_no_ejecuta(tmp_path):
    sys_dir = tmp_path / "sys"
    make_bridge(sys_dir, "br0")
    lines = net_host.teardown(
        dry_run=True,
        runner=fail_if_called,
        is_root=False,
        sys_dir=sys_dir,
    )
    assert lines == [
        "nmcli con delete br0",
        f"# {net_host.HELPER_NOTE}",
    ]


def test_teardown_sin_root_falla_con_el_comando_exacto(tmp_path):
    with pytest.raises(ValueError) as error:
        net_host.teardown(
            runner=fail_if_called,
            is_root=False,
            sys_dir=tmp_path / "sys",
        )
    assert str(error.value) == (
        "vvm net teardown necesita root: sudo vvm net teardown"
    )
