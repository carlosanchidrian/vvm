"""Red de la sesión: modelo, línea de QEMU y hub del segmento (SPEC 8a §5-§7).

Este módulo es puro en todo lo que toca a la línea de QEMU: no abre interfaces,
no ejecuta `nmcli` y no inspecciona `/sys`. Solo lee el estado del hub para
arrancarlo bajo demanda. El setup del host vive en `vvm/net_host.py`.

Invariantes:
- Sin `nets`, `build_cmd()` no gana ni un token de red (`-nic none`).
- La primera NIC es `net0` y el orden de las flags se conserva.
- Cada NIC lleva su propia MAC aleatoria; el marcador de `--dry-run` es fijo.
- `lab` solo habla con el hub por un socket Unix: no abre ninguna interfaz.
"""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

MAX_NICS = 4
UNIX_SOCKET_MAX = 107
DRY_RUN_MAC = "52:54:00:00:00:00"
# Dirección del puente solo-host que crea `vvm net setup` (SPEC §14).
HOSTONLY_ADDRESS = "192.168.77.1/24"
_MAC_PREFIX = "52:54:00"
HUB_IDLE_SECONDS = 10.0
HUB_START_TIMEOUT = 2.0
PROBE_MAGIC = b"VVMHUB?\n"
PROBE_REPLY = b"VVMHUB!\n"

_SEGMENT = re.compile(r"^[a-z0-9_-]{1,16}$")
_BRIDGE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")
_MAC = re.compile(r"^52:54:00:[0-9a-f]{2}:[0-9a-f]{2}:[0-9a-f]{2}$")

NIC_MODELS = ("virtio", "e1000e")
_DEFAULT_NIC_MODEL = "virtio"

# Etiquetas de la línea de QEMU para el modelo de NIC.
_DEVICE_MODEL = {
    "virtio": "virtio-net-pci",
    "e1000e": "e1000e",
}


def new_mac() -> str:
    """MAC local de QEMU: `52:54:00` y tres octetos aleatorios."""
    suffix = secrets.randbits(24)
    return (
        f"{_MAC_PREFIX}:"
        f"{(suffix >> 16) & 0xFF:02x}:{(suffix >> 8) & 0xFF:02x}:{suffix & 0xFF:02x}"
    )


@dataclass(frozen=True)
class Publish:
    """Un puerto publicado de `nat` (`hostfwd`)."""

    host_port: int
    guest_port: int
    protocol: str = "tcp"
    host_ip: str = "127.0.0.1"

    def hostfwd(self) -> str:
        """Valor del `hostfwd` de slirp, sin el prefijo `hostfwd=`."""
        return (
            f"{self.protocol}:{self.host_ip}:{self.host_port}-:"
            f"{self.guest_port}"
        )

    def describe(self) -> str:
        prefix = "" if self.protocol == "tcp" else f"{self.protocol}:"
        return (
            f"{prefix}{self.host_ip}:{self.host_port}→{self.guest_port}"
        )


@dataclass(frozen=True)
class NetAttachment:
    """Una NIC de la sesión y lo que necesita la línea de QEMU."""

    kind: str
    segment: str | None = None
    bridge: str | None = None
    publishes: tuple[Publish, ...] = ()
    no_uplink: bool = False
    mac: str | None = None
    # Relleno del preflight de `bridge`: solo para describir el puente en el
    # informe (`solo-host` frente a `LAN por <puerto>`).
    bridge_class: str | None = None
    bridge_port: str | None = None

    @property
    def label(self) -> str:
        """Nombre corto para `vvm ps`, `live.json` y los mensajes."""
        if self.kind == "lab":
            return f"lab:{self.segment}"
        if self.kind == "bridge":
            return f"bridge:{self.bridge}" if self.bridge else "bridge"
        return "nat"

    def to_live(self) -> dict[str, Any]:
        """Entrada de `live.json`; sin secretos ni rutas del hub."""
        return {
            "kind": self.kind,
            "segment": self.segment,
            "bridge": self.bridge,
            "publishes": [
                {
                    "host_port": publish.host_port,
                    "guest_port": publish.guest_port,
                    "protocol": publish.protocol,
                    "host_ip": publish.host_ip,
                }
                for publish in self.publishes
            ],
            "no_uplink": self.no_uplink,
            "mac": self.mac,
        }


def parse_net(value: str) -> NetAttachment:
    """Convierte `nat`, `lab:<seg>` o `bridge[:<if>]` en una NIC sin MAC."""
    if value == "nat":
        return NetAttachment(kind="nat")
    if value.startswith("lab:"):
        segment = value[len("lab:"):]
        if not _SEGMENT.match(segment):
            raise ValueError(
                f"el segmento {segment!r} no vale: minúsculas, dígitos, "
                "'-' y '_' (1–16)"
            )
        return NetAttachment(kind="lab", segment=segment)
    if value == "bridge":
        return NetAttachment(kind="bridge")
    if value.startswith("bridge:"):
        bridge = value[len("bridge:"):]
        if not bridge:
            raise ValueError(
                f"--net desconocido {value!r}: usa nat, lab:<segmento> "
                "o bridge[:<puente>]"
            )
        if not _BRIDGE_NAME.match(bridge):
            raise ValueError(
                f"el puente {bridge!r} no vale: letras, dígitos, '.', "
                "'-' y '_' (1–15)"
            )
        return NetAttachment(kind="bridge", bridge=bridge)
    raise ValueError(
        f"--net desconocido {value!r}: usa nat, lab:<segmento> "
        "o bridge[:<puente>]"
    )


def _parse_port(text: str, *, raw: str) -> int:
    try:
        port = int(text, 10)
    except ValueError:
        raise ValueError(
            f"--publish {raw!r} no vale: "
            "[tcp:|udp:][ip:]puerto:puerto_guest"
        ) from None
    if not 1 <= port <= 65535:
        raise ValueError(f"el puerto {port} está fuera de 1–65535")
    return port


def parse_publish(value: str) -> Publish:
    """`[tcp:|udp:][ip:]puerto:puerto_guest`, con 127.0.0.1 por defecto."""
    raw = value
    protocol = "tcp"
    rest = value
    if ":" in value:
        prefix, candidate = value.split(":", 1)
        if prefix in {"tcp", "udp"}:
            protocol = prefix
            rest = candidate

    parts = rest.split(":")
    if len(parts) == 2:
        host_ip = "127.0.0.1"
        host_text, guest_text = parts
    elif len(parts) == 3:
        host_ip, host_text, guest_text = parts
        try:
            ipaddress.IPv4Address(host_ip)
        except ValueError:
            raise ValueError(
                f"--publish {raw!r} no vale: "
                "[tcp:|udp:][ip:]puerto:puerto_guest"
            ) from None
    else:
        raise ValueError(
            f"--publish {raw!r} no vale: "
            "[tcp:|udp:][ip:]puerto:puerto_guest"
        )

    host_port = _parse_port(host_text, raw=raw)
    guest_port = _parse_port(guest_text, raw=raw)
    return Publish(
        host_port=host_port,
        guest_port=guest_port,
        protocol=protocol,
        host_ip=host_ip,
    )


def parse_attachments(
    net_values: Sequence[str] | None,
    publish_values: Sequence[str] | None = None,
    *,
    no_uplink: bool = False,
    mac: str | None = DRY_RUN_MAC,
) -> tuple[NetAttachment, ...]:
    """Construye la lista de NICs y valida las reglas de combinación del §5."""
    attachments = [parse_net(value) for value in (net_values or ())]
    publishes = [parse_publish(value) for value in (publish_values or ())]

    if len(attachments) > MAX_NICS:
        raise ValueError("no caben más de 4 NICs en una sesión")

    nat_indexes = [
        index for index, attachment in enumerate(attachments)
        if attachment.kind == "nat"
    ]
    if len(nat_indexes) > 1:
        raise ValueError("solo puede haber un --net nat por sesión")
    bridge_count = sum(
        1 for attachment in attachments if attachment.kind == "bridge"
    )
    if bridge_count > 1:
        raise ValueError("solo puede haber un --net bridge por sesión")
    if publishes and not nat_indexes:
        raise ValueError("--publish exige un --net nat")
    if no_uplink and not nat_indexes:
        raise ValueError("--no-uplink solo vale con --net nat")

    seen_hosts: set[tuple[str, int]] = set()
    for publish in publishes:
        key = (publish.host_ip, publish.host_port)
        if key in seen_hosts:
            raise ValueError(
                f"el puerto {publish.host_ip}:{publish.host_port} está "
                "repetido en --publish"
            )
        seen_hosts.add(key)

    segments: set[str] = set()
    for attachment in attachments:
        if attachment.kind != "lab":
            continue
        assert attachment.segment is not None
        if attachment.segment in segments:
            raise ValueError(
                f"el segmento {attachment.segment!r} está repetido "
                "en la misma sesión"
            )
        segments.add(attachment.segment)

    result: list[NetAttachment] = []
    for attachment in attachments:
        if attachment.kind == "nat":
            attachment = replace(
                attachment,
                publishes=tuple(publishes),
                no_uplink=bool(no_uplink),
            )
        attachment = replace(attachment, mac=mac)
        result.append(attachment)
    validate(result)
    return tuple(result)


def validate(
    nets: Sequence[NetAttachment],
    *,
    nic_model: str | None = None,
    guest_ip: str | None = None,
    image: bool = False,
) -> None:
    """Reglas que debe cumplir cualquier `VmConfig`, venga del CLI o del TOML."""
    model = _DEFAULT_NIC_MODEL if nic_model is None else nic_model
    if model not in NIC_MODELS:
        raise ValueError(f"--nic-model {model!r} no vale: virtio o e1000e")
    if len(nets) > MAX_NICS:
        raise ValueError("no caben más de 4 NICs en una sesión")

    nat_count = sum(1 for attachment in nets if attachment.kind == "nat")
    if nat_count > 1:
        raise ValueError("solo puede haber un --net nat por sesión")
    bridge_count = sum(
        1 for attachment in nets if attachment.kind == "bridge"
    )
    if bridge_count > 1:
        raise ValueError("solo puede haber un --net bridge por sesión")

    segments: set[str] = set()
    for attachment in nets:
        if attachment.kind not in {"nat", "lab", "bridge"}:
            raise ValueError(
                f"--net desconocido {attachment.kind!r}: usa nat, "
                "lab:<segmento> o bridge[:<puente>]"
            )
        if attachment.mac is not None and not _MAC.match(attachment.mac):
            raise ValueError(f"MAC no válida para la NIC: {attachment.mac!r}")
        if attachment.kind == "nat":
            continue
        if attachment.kind == "lab":
            segment = attachment.segment or ""
            if not _SEGMENT.match(segment):
                raise ValueError(
                    f"el segmento {segment!r} no vale: minúsculas, dígitos, "
                    "'-' y '_' (1–16)"
                )
            path = hub_socket_path(segment)
            length = len(str(path))
            if length > UNIX_SOCKET_MAX:
                raise ValueError(
                    "el socket del segmento no cabe en un socket Unix "
                    f"({length} caracteres, máximo {UNIX_SOCKET_MAX})"
                )
            if segment in segments:
                raise ValueError(
                    f"el segmento {segment!r} está repetido en la misma sesión"
                )
            segments.add(segment)
            continue
        if attachment.bridge is not None and not attachment.bridge:
            raise ValueError(
                "--net desconocido 'bridge:': usa nat, lab:<segmento> "
                "o bridge[:<puente>]"
            )
        if attachment.bridge is not None and not _BRIDGE_NAME.match(
            attachment.bridge
        ):
            raise ValueError(
                f"el puente {attachment.bridge!r} no vale: letras, dígitos, "
                "'.', '-' y '_' (1–15)"
            )

    if not guest_ip:
        return
    if image:
        raise ValueError(
            "--guest-ip solo vale en modo kernel: el live se configura solo "
            "(DHCP)"
        )
    if not nets:
        raise ValueError("--guest-ip exige al menos un --net")
    parse_guest_ip(guest_ip)


def assign_macs(
    nets: Iterable[NetAttachment],
    *,
    generator: Callable[[], str] = new_mac,
) -> tuple[NetAttachment, ...]:
    """Fija una MAC nueva a cada NIC (la sesión las cambia en cada arranque)."""
    return tuple(replace(attachment, mac=generator()) for attachment in nets)


def build_args(
    nets: Sequence[NetAttachment],
    nic_model: str = _DEFAULT_NIC_MODEL,
) -> list[str]:
    """Argumentos `-netdev`/`-device` en el orden en que se pasaron las NICs."""
    if nic_model not in NIC_MODELS:
        raise ValueError(f"--nic-model {nic_model!r} no vale: virtio o e1000e")
    device_model = _DEVICE_MODEL[nic_model]
    args: list[str] = []
    for index, attachment in enumerate(nets):
        assert attachment.mac is not None, "la NIC debe tener MAC antes de QEMU"
        if attachment.kind == "nat":
            spec = f"user,id=net{index}"
            if attachment.no_uplink:
                spec += ",restrict=on"
            for publish in attachment.publishes:
                spec += f",hostfwd={publish.hostfwd()}"
            netdev = spec
        elif attachment.kind == "lab":
            assert attachment.segment is not None
            path = hub_socket_path(attachment.segment)
            netdev = (
                f"stream,id=net{index},addr.type=unix,addr.path={path}"
            )
        elif attachment.kind == "bridge":
            if attachment.bridge is None:
                raise ValueError(
                    "el puente de la NIC no está resuelto: el preflight de "
                    "`bridge` debe ejecutarse antes de construir la línea"
                )
            netdev = f"bridge,id=net{index},br={attachment.bridge}"
        else:  # pragma: no cover - `validate()` ya lo impide
            raise ValueError(f"modo de red desconocido: {attachment.kind!r}")
        args += [
            "-netdev",
            netdev,
            "-device",
            f"{device_model},netdev=net{index},mac={attachment.mac}",
        ]
    return args


def describe(attachment: NetAttachment) -> str:
    """Descripción ya renderizada para el informe y el arranque."""
    if attachment.kind == "nat":
        if attachment.no_uplink:
            if attachment.publishes:
                ports = ", ".join(
                    publish.describe() for publish in attachment.publishes
                )
                return (
                    f"nat (puertos {ports}; sin salida: solo puertos "
                    "publicados)"
                )
            return "nat (sin salida: solo puertos publicados)"
        if attachment.publishes:
            ports = ", ".join(
                publish.describe() for publish in attachment.publishes
            )
            return f"nat (puertos {ports}; salida permitida)"
        return "nat (salida permitida; sin puertos publicados)"
    if attachment.kind == "lab":
        return (
            f"lab:{attachment.segment} (segmento aislado; hub local, las "
            "tramas no salen del anfitrión)"
        )
    label = f"bridge:{attachment.bridge}"
    if attachment.bridge_class == "hostonly":
        return (
            f"{label} (solo-host: sin puerto; tap, MAC y DHCP fuera de esta "
            "máquina)"
        )
    if attachment.bridge_class == "lan":
        port = attachment.bridge_port or "?"
        return (
            f"{label} (LAN por {port}; tap, MAC y lease DHCP en la red)"
        )
    return f"{label} (tap, MAC y DHCP fuera de esta máquina)"


def parse_guest_ip(value: str) -> str:
    """Valida `dhcp` o `IP/prefijo[,gateway]` y devuelve la forma canónica."""
    text = value.strip()
    if text == "dhcp":
        return text
    body, _, gateway = text.partition(",")
    address, sep, prefix_text = body.partition("/")
    try:
        ipaddress.IPv4Address(address)
        prefix = int(prefix_text, 10)
    except (ValueError, TypeError):
        raise ValueError(
            f"--guest-ip {value!r} no vale: dhcp o IP/prefijo[,gateway]"
        ) from None
    if not sep or not 0 <= prefix <= 32:
        raise ValueError(
            f"--guest-ip {value!r} no vale: dhcp o IP/prefijo[,gateway]"
        )
    if gateway:
        try:
            ipaddress.IPv4Address(gateway)
        except ValueError:
            raise ValueError(
                f"--guest-ip {value!r} no vale: dhcp o IP/prefijo[,gateway]"
            ) from None
    elif "," in text:
        raise ValueError(
            f"--guest-ip {value!r} no vale: dhcp o IP/prefijo[,gateway]"
        )
    return f"{address}/{prefix}" + (f",{gateway}" if gateway else "")


def guest_ip_append(value: str | None) -> str | None:
    """Token que se añade a `-append` en modo kernel; `None` si no se pidió."""
    if value is None:
        return None
    canonical = parse_guest_ip(value)
    if canonical == "dhcp":
        return "ip=dhcp"
    body, _, gateway = canonical.partition(",")
    address, _, prefix_text = body.partition("/")
    netmask = ipaddress.IPv4Network(
        f"0.0.0.0/{int(prefix_text)}"
    ).netmask
    return f"ip={address}::{gateway}:{netmask}::eth0:off"


def guest_ip_description(value: str | None) -> str | None:
    """Texto del informe para la IP del guest: `ip=dhcp` o `estática …`."""
    if value is None:
        return None
    canonical = parse_guest_ip(value)
    if canonical == "dhcp":
        return "ip=dhcp"
    body, _, _gateway = canonical.partition(",")
    return f"estática {body}"


def hostonly_guest_hint() -> str:
    """IP de ejemplo para un guest en `br0`, derivada de HOSTONLY_ADDRESS."""
    address, _, prefix = HOSTONLY_ADDRESS.partition("/")
    base = address.rsplit(".", 1)[0]
    return f"{base}.10/{prefix}"


def nic_model_or_default(value: str | None) -> str:
    """Normaliza `--nic-model`; el defecto es virtio."""
    model = _DEFAULT_NIC_MODEL if value is None else value
    if model not in NIC_MODELS:
        raise ValueError(f"--nic-model {model!r} no vale: virtio o e1000e")
    return model


def runtime_net_dir() -> Path:
    """`$XDG_RUNTIME_DIR/vvm/nets` (o el temporal si XDG no está definido)."""
    base = os.environ.get("XDG_RUNTIME_DIR", "")
    root = Path(base) if base else Path(tempfile.gettempdir())
    return root / "vvm" / "nets"


def hub_socket_path(segment: str) -> Path:
    """Ruta del socket del segmento, sin crear nada."""
    return runtime_net_dir() / f"{segment}.sock"


def hub_alive(path: Path) -> bool:
    """True si hay un hub escuchando en `path` y responde a la sonda.

    La sonda es un handshake mínimo que el hub contesta y descarta: no cuenta
    como peer ni retrasa el cierre del hub.
    """
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.3)
    try:
        probe.connect(str(path))
        probe.sendall(PROBE_MAGIC)
        return probe.recv(len(PROBE_REPLY)) == PROBE_REPLY
    except OSError:
        return False
    finally:
        probe.close()


def ensure_hub(
    segment: str,
    *,
    runtime_root: Path | None = None,
    runner: Callable[..., subprocess.Popen] = subprocess.Popen,
    timeout: float = HUB_START_TIMEOUT,
) -> Path:
    """Arranca el hub del segmento si no hay uno escuchando. Idempotente.

    Un socket que existe pero rechaza la conexión es un resto de un hub muerto:
    se borra y se arranca otro. Si el socket acepta, se reutiliza tal cual.
    `runtime_root` sustituye a `$XDG_RUNTIME_DIR` (tests y rutas cortas).
    """
    if runtime_root is not None:
        path = Path(runtime_root) / "vvm" / "nets" / f"{segment}.sock"
    else:
        path = hub_socket_path(segment)
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass

    if path.exists():
        if hub_alive(path):
            return path
        try:
            path.unlink()
        except OSError as exc:
            raise RuntimeError(
                f"no se pudo borrar el socket viejo del segmento "
                f"{segment!r}: {exc}"
            ) from exc

    env = None
    if runtime_root is not None:
        env = os.environ.copy()
        env["XDG_RUNTIME_DIR"] = str(runtime_root)
    runner(
        [sys.executable, "-m", "vvm.hub", segment],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and hub_alive(path):
            return path
        time.sleep(0.02)
    raise RuntimeError(
        f"no se pudo arrancar el hub del segmento {segment!r} en {path}"
    )


def network_label(nets: Sequence[dict[str, Any]]) -> str:
    """Etiqueta de la columna `RED` de `ps` a partir de `live.json`."""
    labels: list[str] = []
    for entry in nets:
        kind = entry.get("kind")
        if kind == "nat":
            labels.append("nat")
        elif kind == "lab":
            labels.append(f"lab:{entry.get('segment')}")
        elif kind == "bridge":
            labels.append(f"bridge:{entry.get('bridge')}")
    return "+".join(labels) if labels else "none"
