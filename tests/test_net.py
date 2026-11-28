"""Modelo de red y línea de QEMU (SPEC tramo 8a §5-§8)."""

from __future__ import annotations

import socket
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from vvm import net


def test_parse_net_tres_modos():
    assert net.parse_net("nat") == net.NetAttachment(kind="nat")
    assert net.parse_net("lab:red1") == net.NetAttachment(
        kind="lab", segment="red1"
    )
    assert net.parse_net("bridge") == net.NetAttachment(kind="bridge")
    assert net.parse_net("bridge:br0") == net.NetAttachment(
        kind="bridge", bridge="br0"
    )


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (
            "vlan",
            "--net desconocido 'vlan': usa nat, lab:<segmento> o "
            "bridge[:<puente>]",
        ),
        (
            "lab:Red",
            "el segmento 'Red' no vale: minúsculas, dígitos, '-' y '_' "
            "(1–16)",
        ),
        (
            "lab:" + "x" * 17,
            "el segmento '" + "x" * 17 + "' no vale: minúsculas, dígitos, "
            "'-' y '_' (1–16)",
        ),
        (
            "bridge:br0,foo",
            "el puente 'br0,foo' no vale: letras, dígitos, '.', '-' y '_' "
            "(1–15)",
        ),
        (
            "bridge:" + "b" * 16,
            "el puente '" + "b" * 16 + "' no vale: letras, dígitos, '.', "
            "'-' y '_' (1–15)",
        ),
    ],
)
def test_parse_net_rechaza_con_mensaje_exacto(value: str, message: str):
    with pytest.raises(ValueError) as error:
        net.parse_net(value)
    assert str(error.value) == message


def test_parse_publish_formatos_y_defecto():
    assert net.parse_publish("8080:80") == net.Publish(
        host_port=8080, guest_port=80
    )
    assert net.parse_publish("udp:5353:53").protocol == "udp"
    assert net.parse_publish("0.0.0.0:8080:80").host_ip == "0.0.0.0"
    assert net.parse_publish("tcp:127.0.0.1:8080:80").host_ip == "127.0.0.1"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (
            "8080",
            "--publish '8080' no vale: [tcp:|udp:][ip:]puerto:puerto_guest",
        ),
        (
            "sctp:8080:80",
            "--publish 'sctp:8080:80' no vale: "
            "[tcp:|udp:][ip:]puerto:puerto_guest",
        ),
        (
            "a:b:c:d",
            "--publish 'a:b:c:d' no vale: "
            "[tcp:|udp:][ip:]puerto:puerto_guest",
        ),
        ("0:80", "el puerto 0 está fuera de 1–65535"),
        ("8080:70000", "el puerto 70000 está fuera de 1–65535"),
    ],
)
def test_parse_publish_rechaza_con_mensaje_exacto(value: str, message: str):
    with pytest.raises(ValueError) as error:
        net.parse_publish(value)
    assert str(error.value) == message


def test_parse_attachments_ordena_y_asigna_publicaciones_al_nat():
    nets = net.parse_attachments(
        ["lab:red1", "nat"], ["8080:80", "udp:5353:53"], no_uplink=True
    )

    assert [attachment.kind for attachment in nets] == ["lab", "nat"]
    nat = nets[1]
    assert nat.no_uplink is True
    assert [publish.host_port for publish in nat.publishes] == [8080, 5353]
    assert all(attachment.mac == net.DRY_RUN_MAC for attachment in nets)


def test_parse_attachments_dos_segmentos_distintos():
    nets = net.parse_attachments(["lab:red1", "lab:red2"])

    assert [attachment.segment for attachment in nets] == ["red1", "red2"]


@pytest.mark.parametrize(
    ("values", "publishes", "no_uplink", "message"),
    [
        (["nat", "nat"], (), False, "solo puede haber un --net nat por sesión"),
        (
            ["bridge:br0", "bridge:br-lan"],
            (),
            False,
            "solo puede haber un --net bridge por sesión",
        ),
        (
            ["lab:red1", "lab:red1"],
            (),
            False,
            "el segmento 'red1' está repetido en la misma sesión",
        ),
        (["lab:red1"], ["8080:80"], False, "--publish exige un --net nat"),
        (
            ["nat"],
            ["8080:80", "8080:81"],
            False,
            "el puerto 127.0.0.1:8080 está repetido en --publish",
        ),
        (["bridge"], (), True, "--no-uplink solo vale con --net nat"),
        (
            ["nat", "nat", "bridge", "lab:red1", "lab:red2"],
            (),
            False,
            "no caben más de 4 NICs en una sesión",
        ),
    ],
)
def test_parse_attachments_reglas(
    values, publishes, no_uplink, message
):
    with pytest.raises(ValueError) as error:
        net.parse_attachments(values, publishes, no_uplink=no_uplink)
    assert str(error.value) == message


def test_new_mac_es_local_y_distinta():
    first = net.new_mac()
    second = net.new_mac()

    assert first.startswith("52:54:00:")
    assert len(first) == len("52:54:00:aa:bb:cc")
    assert first != second


def test_assign_macs_usa_el_generador_inyectado():
    nets = net.parse_attachments(["nat", "lab:red1"])

    assigned = net.assign_macs(nets, generator=lambda: "52:54:00:aa:bb:01")

    assert [attachment.mac for attachment in assigned] == [
        "52:54:00:aa:bb:01",
        "52:54:00:aa:bb:01",
    ]


def test_build_args_nat_exacto():
    nets = net.parse_attachments(["nat"], ["8080:80", "udp:5353:53"])

    args = net.build_args(nets)

    assert args == [
        "-netdev",
        "user,id=net0,hostfwd=tcp:127.0.0.1:8080-:80,"
        "hostfwd=udp:127.0.0.1:5353-:53",
        "-device",
        "virtio-net-pci,netdev=net0,mac=52:54:00:00:00:00",
    ]


def test_build_args_nat_restrict_solo_con_no_uplink():
    without = net.build_args(net.parse_attachments(["nat"]))
    with_restrict = net.build_args(
        net.parse_attachments(["nat"], no_uplink=True)
    )

    assert "restrict=on" not in without[1]
    assert "user,id=net0,restrict=on" == with_restrict[1]


def test_build_args_lab_exacto():
    nets = net.parse_attachments(["lab:red1"])

    args = net.build_args(nets)

    assert args == [
        "-netdev",
        "stream,id=net0,addr.type=unix,addr.path="
        f"{net.hub_socket_path('red1')}",
        "-device",
        "virtio-net-pci,netdev=net0,mac=52:54:00:00:00:00",
    ]


def test_build_args_bridge_y_e1000e():
    nets = net.parse_attachments(["bridge:br0"])
    nets = tuple(
        replace(attachment, mac="52:54:00:aa:bb:03")
        for attachment in nets
    )

    args = net.build_args(nets, "e1000e")

    assert args == [
        "-netdev",
        "bridge,id=net0,br=br0",
        "-device",
        "e1000e,netdev=net0,mac=52:54:00:aa:bb:03",
    ]


def test_build_args_bridge_sin_resolver_falla():
    nets = (net.NetAttachment(kind="bridge", mac=net.DRY_RUN_MAC),)

    with pytest.raises(ValueError, match="no está resuelto"):
        net.build_args(nets)


def test_build_args_dos_nics_en_orden():
    args = net.build_args(net.parse_attachments(["lab:red1", "nat"]))

    assert "stream,id=net0" in args[1]
    assert "user,id=net1" in args[5]


def test_validate_nic_model_invalido():
    with pytest.raises(ValueError) as error:
        net.validate((), nic_model="rtl8139")
    assert str(error.value) == "--nic-model 'rtl8139' no vale: virtio o e1000e"


def test_validate_guest_ip_con_imagen():
    with pytest.raises(ValueError) as error:
        net.validate((), guest_ip="dhcp", image=True)
    assert str(error.value) == (
        "--guest-ip solo vale en modo kernel: el live se configura solo "
        "(DHCP)"
    )


def test_validate_guest_ip_sin_red():
    with pytest.raises(ValueError) as error:
        net.validate((), guest_ip="dhcp")
    assert str(error.value) == "--guest-ip exige al menos un --net"


def test_validate_socket_demasiado_largo(monkeypatch, tmp_path: Path):
    deep = tmp_path / ("x" * 90)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(deep))

    with pytest.raises(ValueError) as error:
        net.validate(net.parse_attachments(["lab:red1"]))

    message = str(error.value)
    assert message.startswith(
        "el socket del segmento no cabe en un socket Unix ("
    )
    assert "máximo 107)" in message


def test_describe_lab_nat_y_bridge():
    nat = net.parse_attachments(["nat"], ["8080:80"])[0]
    lab = net.parse_attachments(["lab:red1"])[0]
    hostonly = net.NetAttachment(
        kind="bridge",
        bridge="br0",
        mac=net.DRY_RUN_MAC,
        bridge_class="hostonly",
    )
    lan = net.NetAttachment(
        kind="bridge",
        bridge="br-lan",
        mac=net.DRY_RUN_MAC,
        bridge_class="lan",
        bridge_port="enp8s0",
    )

    assert net.describe(nat) == (
        "nat (puertos 127.0.0.1:8080→80; salida permitida)"
    )
    assert net.describe(lab) == (
        "lab:red1 (segmento aislado; hub local, las tramas no salen del "
        "anfitrión)"
    )
    assert net.describe(hostonly) == (
        "bridge:br0 (solo-host: sin puerto; tap, MAC y DHCP fuera de esta "
        "máquina)"
    )
    assert net.describe(lan) == (
        "bridge:br-lan (LAN por enp8s0; tap, MAC y lease DHCP en la red)"
    )


def test_describe_nat_sin_salida():
    nat = net.parse_attachments(["nat"], no_uplink=True)[0]
    assert net.describe(nat) == (
        "nat (sin salida: solo puertos publicados)"
    )


def test_guest_ip_append_dhcp_y_estatica():
    assert net.guest_ip_append("dhcp") == "ip=dhcp"
    assert net.guest_ip_append("10.9.9.10/24") == (
        "ip=10.9.9.10:::255.255.255.0::eth0:off"
    )
    assert net.guest_ip_append("10.9.9.10/24,10.9.9.1") == (
        "ip=10.9.9.10::10.9.9.1:255.255.255.0::eth0:off"
    )
    assert net.guest_ip_append("10.9.9.10/16") == (
        "ip=10.9.9.10:::255.255.0.0::eth0:off"
    )
    assert net.guest_ip_append(None) is None


def test_guest_ip_description():
    assert net.guest_ip_description("dhcp") == "ip=dhcp"
    assert net.guest_ip_description("10.9.9.10/24") == (
        "estática 10.9.9.10/24"
    )
    assert net.guest_ip_description(None) is None


def test_hostonly_guest_hint_sale_de_la_direccion_del_puente():
    assert net.HOSTONLY_ADDRESS == "192.168.77.1/24"
    assert net.hostonly_guest_hint() == "192.168.77.10/24"


@pytest.mark.parametrize(
    "value",
    ["10.9.9.10", "10.9.9.10/33", "10.9.9.10/24,", "dhcp,10.9.9.1", "x"],
)
def test_guest_ip_invalida(value: str):
    with pytest.raises(ValueError) as error:
        net.parse_guest_ip(value)
    assert str(error.value) == (
        f"--guest-ip {value!r} no vale: dhcp o IP/prefijo[,gateway]"
    )


def test_network_label():
    assert net.network_label([]) == "none"
    assert net.network_label(
        [{"kind": "lab", "segment": "red1"}, {"kind": "nat"}]
    ) == "lab:red1+nat"
    assert net.network_label([{"kind": "bridge", "bridge": "br0"}]) == (
        "bridge:br0"
    )


def test_ensure_hub_reutiliza_un_socket_que_acepta(tmp_path: Path):
    path = tmp_path / "vvm" / "nets" / "red1.sock"
    path.parent.mkdir(parents=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)

    def answer_probe() -> None:
        conn, _ = server.accept()
        try:
            conn.recv(len(net.PROBE_MAGIC))
            conn.sendall(net.PROBE_REPLY)
        finally:
            conn.close()

    thread = threading.Thread(target=answer_probe)
    thread.start()
    try:
        assert net.ensure_hub("red1", runtime_root=tmp_path) == path
    finally:
        thread.join(timeout=2.0)
        server.close()
