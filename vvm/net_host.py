"""Estado y setup de los puentes del host para `--net bridge` (SPEC 8a §5, §14).

Solo lo usa `vvm net` (subcomando explícito): `run` no lo importa. La lectura
del host es `/sys/class/net`, la del helper y su `bridge.conf`; las escrituras
ocurren solo en `setup`/`teardown`, con root o con `--dry-run`.

Invariantes:
- Clasificar es solo lectura: se miran los flags administrativos
  (`flags & IFF_UP`), no `operstate`. `br0` sin puertos y `operstate=down` es
  `hostonly`, no `missing`.
- `bridge` sin nombre nunca cae en silencio: `br-lan` (LAN), luego `br0`
  (solo-host), luego error. `bridge:<if>` explícito no prueba otro puente.
- Ningún comando pasa por `shell=True`; `runner` es inyectable y los tests no
  tocan el host.
- `setup`/`teardown` sin root y sin `--dry-run` fallan con el comando exacto.
- `bridge.conf` nunca se sobrescribe: se añaden las líneas que falten y se
  guarda `.bak.<epoch>` antes de escribir.
"""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vvm import net

# Rutas y nombres de convención del tramo (§5, §14). Inyectables en los tests.
SYS_NET = Path("/sys/class/net")
HELPER = Path("/usr/lib/qemu/qemu-bridge-helper")
BRIDGE_CONF = Path("/etc/qemu/bridge.conf")

AUTO_BRIDGES = ("br-lan", "br0")
LAN = "br-lan"
HOSTONLY = "br0"
DEFAULT_INTERFACE = "enp8s0"

LAN_PORT = "br-lan-port"
HOSTONLY_ADDRESS = net.HOSTONLY_ADDRESS
IFF_UP = 0x1
WIFI_PREFIX = "wl"
VIRTUAL_PORT_PREFIXES = ("tap", "veth", "vnet")

ROOT_SETUP_ERROR = "vvm net setup necesita root: sudo vvm net setup"
ROOT_TEARDOWN_ERROR = "vvm net teardown necesita root: sudo vvm net teardown"
HELPER_NOTE = "el helper de QEMU no se toca: queda como estaba"

AUTO_BRIDGE_ERROR = (
    "--net bridge sin nombre: no encuentro 'br-lan' (LAN) ni 'br0' "
    "(solo-host); crea uno o pasa bridge:<puente>"
)

# Tipo del runner: `runner(argv)` -> objeto con `returncode`/`stdout`/`stderr`.
Runner = Callable[..., Any]


@dataclass(frozen=True)
class BridgeStatus:
    """Clasificación de un puente según `/sys/class/net/<br>`."""

    name: str
    kind: str
    ports: tuple[str, ...] = ()
    port: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class HelperStatus:
    """Estado del helper de QEMU (existencia y setuid). Solo lectura."""

    path: Path
    exists: bool
    setuid: bool
    root: bool
    ok: bool
    detail: str


@dataclass(frozen=True)
class BridgeConfStatus:
    """Estado de `bridge.conf` para los puentes de convención."""

    path: Path
    exists: bool
    allows: tuple[str, ...]
    ok: bool
    missing: tuple[str, ...]
    detail: str


# --- Lectura de /sys y de los ficheros del helper -------------------------


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _read_flags(path: Path) -> int | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        return int(text.strip(), 16)
    except ValueError:
        return None


def _carrier_up(path: Path) -> bool:
    text = _read_text(path / "carrier")
    return text is not None and text.strip() == "1"


def _bridge_ports(base: Path) -> tuple[str, ...]:
    """Puertos de `<sys>/<br>/brif` (sysfs real); tolera `bridge/brif`."""
    brif = base / "brif"
    if not brif.is_dir():
        brif = base / "bridge" / "brif"
    if not brif.is_dir():
        return ()
    try:
        return tuple(sorted(entry.name for entry in brif.iterdir()))
    except OSError:
        return ()


def _physical_ports(ports: Sequence[str]) -> tuple[str, ...]:
    """Puertos que no son interfaces virtuales de QEMU/contenedores.

    Un `tap` dentro del puente es una VM viva, no un cable: si se contara como
    `lan`, el auto de `bridge` dejaría de ver el `br0` solo-host en cuanto se
    arranca la primera VM.
    """
    return tuple(
        port
        for port in ports
        if not port.startswith(VIRTUAL_PORT_PREFIXES)
    )


def classify_bridge(name: str, *, sys_dir: Path = SYS_NET) -> BridgeStatus:
    """Clasifica un puente en `missing`, `admin-down`, `wifi`, `lan`, `down`
    o `hostonly`. Solo lee; no ejecuta nada.

    `missing` cubre lo que no existe o no tiene el subdirectorio `bridge/`.
    Un puente admin-up sin puertos es `hostonly` aunque su `operstate` sea
    `down`: así es `br0` hasta que una VM le enchufa un tap.
    """
    base = Path(sys_dir) / name
    if not base.is_dir() or not (base / "bridge").is_dir():
        return BridgeStatus(
            name, "missing", detail="no existe o no es un puente"
        )

    flags = _read_flags(base / "flags")
    if flags is None or not flags & IFF_UP:
        return BridgeStatus(name, "admin-down", detail="abajo (flags sin IFF_UP)")

    ports = _bridge_ports(base)
    physical = _physical_ports(ports)
    wifi = next(
        (port for port in physical if port.startswith(WIFI_PREFIX)), None
    )
    if wifi is not None:
        return BridgeStatus(
            name,
            "wifi",
            ports=ports,
            port=wifi,
            detail=f"puerto Wi-Fi {wifi}",
        )

    for port in physical:
        if _carrier_up(Path(sys_dir) / port):
            return BridgeStatus(
                name,
                "lan",
                ports=ports,
                port=port,
                detail=f"LAN por {port}",
            )

    if physical:
        return BridgeStatus(
            name,
            "down",
            ports=ports,
            port=physical[0],
            detail=f"cable desconectado ({', '.join(physical)})",
        )

    return BridgeStatus(name, "hostonly", ports=ports, detail="solo-host: sin puerto")


def resolve_bridge(
    name: str | None = None,
    *,
    sys_dir: Path = SYS_NET,
) -> BridgeStatus:
    """Devuelve el puente ya clasificado o lanza `ValueError`.

    Con `name=None` aplica la regla del auto: `br-lan` si es `lan`; si no,
    `br0` si es `hostonly`; si no, el error del §5. Con un nombre explícito
    no se prueba otro puente: un `br-lan` sin carrier falla aunque `br0`
    exista.
    """
    if name is None:
        lan = classify_bridge(LAN, sys_dir=sys_dir)
        if lan.kind == "lan":
            return lan
        hostonly = classify_bridge(HOSTONLY, sys_dir=sys_dir)
        if hostonly.kind == "hostonly":
            return hostonly
        raise ValueError(AUTO_BRIDGE_ERROR)

    status = classify_bridge(name, sys_dir=sys_dir)
    if status.kind == "missing":
        raise ValueError(f"el puente {name!r} no existe o no es un puente")
    if status.kind == "wifi":
        port = status.port or "?"
        raise ValueError(
            f"el puente {name!r} tiene un puerto Wi-Fi ({port}): "
            "un puente sobre Wi-Fi no funciona"
        )
    if status.kind == "admin-down":
        raise ValueError(
            f"el puente {name!r} está abajo: ip link set {name} up "
            "(necesita root)"
        )
    if status.kind == "down":
        raise ValueError(
            f"el puente {name!r} no tiene ningún puerto con carrier: "
            "¿cable desconectado?"
        )
    return status


# --- Preflight del helper --------------------------------------------------


def inspect_helper(
    *,
    helper: Path = HELPER,
    euid: int | None = None,
) -> HelperStatus:
    """Existencia y setuid del helper; root también cuenta como permiso."""
    path = Path(helper)
    root = (os.geteuid() if euid is None else euid) == 0
    try:
        info = path.stat()
    except OSError:
        return HelperStatus(
            path, False, False, root, False, f"falta ({path})"
        )
    setuid = bool(info.st_mode & stat.S_ISUID)
    ok = setuid or root
    if root:
        detail = "ok (root)"
    elif setuid:
        detail = "ok (setuid)"
    else:
        detail = "sin setuid"
    return HelperStatus(path, True, setuid, root, ok, detail)


def _parse_allows(text: str) -> tuple[str, ...]:
    allows: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "allow":
            allows.append(parts[1])
    return tuple(allows)


def inspect_bridge_conf(
    *,
    bridge_conf: Path = BRIDGE_CONF,
    bridges: Sequence[str] = AUTO_BRIDGES,
) -> BridgeConfStatus:
    """Lee `allow` de `bridge.conf`; `allow all` vale para cualquier puente."""
    path = Path(bridge_conf)
    text = _read_text(path)
    exists = text is not None
    allows = _parse_allows(text or "")
    missing = tuple(
        bridge
        for bridge in bridges
        if "all" not in allows and bridge not in allows
    )
    ok = not missing
    if not exists:
        detail = "falta (se creará con allow " + ", allow ".join(bridges) + ")"
    elif missing:
        detail = "faltan: " + ", ".join(f"allow {bridge}" for bridge in missing)
    else:
        detail = "allow " + ", allow ".join(allows)
    return BridgeConfStatus(path, exists, allows, ok, missing, detail)


def check_bridge_helper(
    bridge: str,
    *,
    helper: Path = HELPER,
    bridge_conf: Path = BRIDGE_CONF,
    euid: int | None = None,
) -> None:
    """Preflight de solo lectura para `run`: helper y `allow` del puente.

    Lanza `ValueError` con el mensaje exacto del §5; no cambia permisos ni
    escribe `bridge.conf`. Lo que falte se arregla con `sudo vvm net setup`.
    """
    state = inspect_helper(helper=helper, euid=euid)
    if not state.exists:
        raise ValueError(
            f"no encuentro el helper de QEMU en {state.path}: "
            "instala qemu-system-common o revisa la ruta"
        )
    if not state.ok:
        raise ValueError(
            "qemu-bridge-helper no tiene permisos: "
            f"sudo chmod u+s {state.path}"
        )
    conf = inspect_bridge_conf(bridge_conf=bridge_conf, bridges=(bridge,))
    if not conf.ok:
        raise ValueError(
            f"el puente {bridge!r} no está permitido en {conf.path}: "
            f"añade 'allow {bridge}'"
        )


# --- Estado (`vvm net status`) --------------------------------------------


def _bridge_dict(status: BridgeStatus) -> dict[str, Any]:
    return {
        "name": status.name,
        "kind": status.kind,
        "ports": list(status.ports),
        "port": status.port,
        "detail": status.detail,
    }


def status_data(
    *,
    sys_dir: Path = SYS_NET,
    helper: Path = HELPER,
    bridge_conf: Path = BRIDGE_CONF,
    euid: int | None = None,
) -> dict[str, Any]:
    """Estado del host como diccionario estable y serializable (`--json`)."""
    bridges = {
        name: _bridge_dict(classify_bridge(name, sys_dir=sys_dir))
        for name in AUTO_BRIDGES
    }
    helper_state = inspect_helper(helper=helper, euid=euid)
    conf_state = inspect_bridge_conf(bridge_conf=bridge_conf)

    try:
        chosen = resolve_bridge(None, sys_dir=sys_dir)
        auto: dict[str, Any] = {
            "bridge": chosen.name,
            "kind": chosen.kind,
            "detail": chosen.detail,
            "error": None,
        }
    except ValueError as exc:
        auto = {
            "bridge": None,
            "kind": None,
            "detail": "ninguno",
            "error": str(exc),
        }

    return {
        "bridges": bridges,
        "helper": {
            "path": str(helper_state.path),
            "exists": helper_state.exists,
            "setuid": helper_state.setuid,
            "root": helper_state.root,
            "ok": helper_state.ok,
            "detail": helper_state.detail,
        },
        "bridge_conf": {
            "path": str(conf_state.path),
            "exists": conf_state.exists,
            "allows": list(conf_state.allows),
            "ok": conf_state.ok,
            "missing": list(conf_state.missing),
            "detail": conf_state.detail,
        },
        "auto": auto,
    }


def format_status(data: dict[str, Any]) -> str:
    """Texto en español para `vvm net status` a partir de `status_data()`."""
    lines = ["Puentes del host:"]
    for status in data["bridges"].values():
        lines.append(
            f"  {status['name']:<7} {status['kind']}: {status['detail']}"
        )

    helper = data["helper"]
    helper_state = "ok" if helper["ok"] else "no"
    lines.append(
        f"Helper de QEMU: {helper_state} — {helper['detail']} "
        f"({helper['path']})"
    )

    conf = data["bridge_conf"]
    conf_state = "ok" if conf["ok"] else "no"
    lines.append(
        f"bridge.conf: {conf_state} — {conf['detail']} ({conf['path']})"
    )

    auto = data["auto"]
    if auto["bridge"]:
        lines.append(
            f"--net bridge elegiría: {auto['bridge']} ({auto['detail']})"
        )
    else:
        lines.append(f"--net bridge no encontraría puente: {auto['error']}")
    return "\n".join(lines)


# --- Planificación y ejecución de setup/teardown --------------------------


def _default_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, text=True, capture_output=True)


def _run_checked(runner: Runner, argv: list[str]) -> None:
    result = runner(list(argv))
    code = getattr(result, "returncode", 0)
    if code:
        raw = getattr(result, "stderr", "") or getattr(result, "stdout", "")
        raw = (raw or "").strip()
        raise RuntimeError(f"falló {shlex.join(argv)}: {raw}".rstrip(": "))


def _nmcli_interface_name(runner: Runner, name: str) -> str:
    """`connection.interface-name` de un perfil.

    No vale como campo de `nmcli con show -f`: solo se puede pedir con `-g`.
    """
    argv = [
        "nmcli", "-g", "connection.interface-name", "con", "show", name,
    ]
    result = runner(argv)
    if getattr(result, "returncode", 0):
        return ""
    return (getattr(result, "stdout", "") or "").strip()


def _nmcli_connections(runner: Runner) -> list[tuple[str, str, str, str]]:
    """Perfiles de NetworkManager con la interfaz a la que pertenecen.

    `DEVICE` solo aparece en el perfil activo; para el inactivo se consulta
    `connection.interface-name` perfil a perfil (`-g`), que es la única forma
    que acepta `nmcli` para un campo de setting.
    """
    argv = ["nmcli", "-t", "-f", "NAME,DEVICE,TYPE", "con", "show"]
    result = runner(argv)
    if getattr(result, "returncode", 0):
        raw = getattr(result, "stderr", "") or getattr(result, "stdout", "")
        raw = (raw or "").strip()
        raise RuntimeError(
            f"no hay nmcli o NetworkManager no responde: {raw}".rstrip(": ")
        )
    rows: list[tuple[str, str, str, str]] = []
    for line in (getattr(result, "stdout", "") or "").splitlines():
        if not line.strip():
            continue
        parts = line.split(":")
        if len(parts) < 3:
            continue
        name, device, kind = parts[0], parts[1], parts[2]
        interface_name = device
        if not interface_name:
            interface_name = _nmcli_interface_name(runner, name)
        rows.append((name, device, kind, interface_name))
    return rows


def _admin_up(name: str, sys_dir: Path) -> bool:
    flags = _read_flags(Path(sys_dir) / name / "flags")
    return flags is not None and bool(flags & IFF_UP)


def _old_profile(
    rows: Sequence[tuple[str, str, str, str]], interface: str
) -> str | None:
    """Perfil previo de la interfaz, esté activo o inactivo.

    `DEVICE` solo aparece en el perfil activo; el inactivo (`netplan-enp8s0`)
    conserva la interfaz en `connection.interface-name`.
    """
    for name, device, _kind, interface_name in rows:
        if name in {LAN, LAN_PORT}:
            continue
        if (
            device == interface
            or interface_name == interface
            or name == f"netplan-{interface}"
        ):
            return name
    return None


def _is_root(is_root: bool | None) -> bool:
    return os.geteuid() == 0 if is_root is None else is_root


def _add_bridge(name: str, *, hostonly: bool) -> list[str]:
    argv = [
        "nmcli", "con", "add", "type", "bridge",
        "ifname", name, "con-name", name,
        "bridge.stp", "no",
    ]
    if hostonly:
        argv += [
            "ipv4.method", "manual",
            "ipv4.addresses", HOSTONLY_ADDRESS,
        ]
    else:
        argv += ["ipv4.method", "auto"]
    return argv + ["ipv6.method", "ignore"]


def _add_port(interface: str) -> list[str]:
    return [
        "nmcli", "con", "add", "type", "ethernet",
        "ifname", interface, "con-name", LAN_PORT,
        "controller", LAN, "port-type", "bridge",
    ]


def _con_up(name: str) -> list[str]:
    return ["nmcli", "con", "up", name]


def _con_down(name: str) -> list[str]:
    return ["nmcli", "con", "down", name]


def _con_delete(name: str) -> list[str]:
    return ["nmcli", "con", "delete", name]


def _helper_plan(helper: Path, *, dry_run: bool) -> list[list[str]]:
    """Chmod del helper si no es setuid; error claro si falta (salvo dry-run)."""
    path = Path(helper)
    try:
        info = path.stat()
    except OSError:
        if not dry_run:
            raise ValueError(
                f"no encuentro el helper de QEMU en {path}: "
                "instala qemu-system-common o revisa la ruta"
            ) from None
        return [["chmod", "u+s", str(path)]]
    if info.st_mode & stat.S_ISUID:
        return []
    return [["chmod", "u+s", str(path)]]


def _printf_line(
    path: Path, allows: Sequence[str], *, append: bool
) -> str:
    values = " ".join(shlex.quote(f"allow {name}") for name in allows)
    operator = ">>" if append else ">"
    return f"printf '%s\\n' {values} {operator} {shlex.quote(str(path))}"


def _bridge_conf_plan(
    bridge_conf: Path, *, dry_run: bool
) -> tuple[list[str], Callable[[], None] | None]:
    """Líneas a mostrar y escritor diferido (o `None` en dry-run)."""
    path = Path(bridge_conf)
    # Orden del setup del §14: primero `allow br0`, luego `allow br-lan`.
    status = inspect_bridge_conf(bridge_conf=path, bridges=(HOSTONLY, LAN))
    if not status.missing:
        return [], None

    parent = path.parent
    lines: list[str] = []
    if not parent.exists():
        lines.append(shlex.join(["mkdir", "-p", str(parent)]))

    existed = path.exists()
    backup = Path(f"{path}.bak.{int(time.time())}")
    if existed:
        lines.append(shlex.join(["cp", "-p", str(path), str(backup)]))
    lines.append(_printf_line(path, status.missing, append=existed))

    if dry_run:
        return lines, None

    def writer() -> None:
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
            try:
                parent.chmod(0o755)
            except OSError:
                pass
        if existed:
            shutil.copy2(path, backup)
            text = path.read_text(encoding="utf-8", errors="replace")
        else:
            text = ""
        if text and not text.endswith("\n"):
            text += "\n"
        text += "".join(f"allow {name}\n" for name in status.missing)
        path.write_text(text, encoding="utf-8")
        try:
            path.chmod(0o644)
        except OSError:
            pass
        try:
            os.chown(path, 0, 0)
        except OSError:
            pass

    return lines, writer


def setup(
    *,
    dry_run: bool = False,
    interface: str = DEFAULT_INTERFACE,
    runner: Runner = _default_runner,
    is_root: bool | None = None,
    sys_dir: Path = SYS_NET,
    helper: Path = HELPER,
    bridge_conf: Path = BRIDGE_CONF,
) -> list[str]:
    """Crea `br0` y `br-lan`, deja el helper y `bridge.conf` listos.

    Devuelve las líneas (shell-quoted) de lo hecho o, con `dry_run`, de lo que
    se haría. Es idempotente: una segunda pasada no repite `con add`, `chmod`
    ni reescribe `bridge.conf` si ya está. Sin root y sin `dry_run` falla con
    `sudo vvm net setup`.
    """
    if not dry_run and not _is_root(is_root):
        raise ValueError(ROOT_SETUP_ERROR)
    if not dry_run:
        helper_plan = _helper_plan(helper, dry_run=False)
        rows = _nmcli_connections(runner)
    else:
        helper_plan = _helper_plan(helper, dry_run=True)
        rows = []

    if dry_run:
        profiles = {
            name for name in AUTO_BRIDGES if (Path(sys_dir) / name).is_dir()
        }
        if (Path(sys_dir) / interface).is_dir():
            profiles.add(LAN_PORT)
    else:
        profiles = {row[0] for row in rows}

    plan: list[list[str]] = []

    def add(argv: list[str]) -> None:
        plan.append(argv)

    carrier = _carrier_up(Path(sys_dir) / interface)

    # br0: solo-host.
    if HOSTONLY not in profiles:
        add(_add_bridge(HOSTONLY, hostonly=True))
    if not _admin_up(HOSTONLY, sys_dir):
        add(_con_up(HOSTONLY))

    # br-lan: puente a la LAN por cable.
    if LAN not in profiles:
        add(_add_bridge(LAN, hostonly=False))
    if LAN_PORT not in profiles:
        add(_add_port(interface))
    if not dry_run:
        old = _old_profile(rows, interface)
        if old is not None:
            add(["nmcli", "con", "mod", old, "connection.autoconnect", "no"])

    # El puente nunca debe quitarle la ruta por defecto a la Wi-Fi.
    add(["nmcli", "con", "mod", LAN, "ipv4.never-default", "yes"])

    if carrier:
        add(["nmcli", "con", "mod", LAN, "connection.autoconnect", "yes"])
        add(["nmcli", "con", "mod", LAN_PORT, "connection.autoconnect", "yes"])
        if not _admin_up(LAN, sys_dir):
            add(_con_up(LAN))
        lan_ports = _bridge_ports(Path(sys_dir) / LAN)
        if (
            LAN_PORT not in profiles
            or interface not in lan_ports
            or not _admin_up(interface, sys_dir)
        ):
            add(_con_up(LAN_PORT))
    else:
        # Sin cable no se activa: un puente «cableado» sin carrier deja a NM
        # en «obteniendo IP», sin ruta, y confunde la conexión principal.
        add(["nmcli", "con", "mod", LAN_PORT, "connection.autoconnect", "no"])
        add(["nmcli", "con", "mod", LAN, "connection.autoconnect", "no"])
        if _admin_up(LAN, sys_dir):
            add(_con_down(LAN))

    plan.extend(helper_plan)
    conf_lines, conf_writer = _bridge_conf_plan(bridge_conf, dry_run=dry_run)

    if not dry_run:
        for argv in plan:
            _run_checked(runner, argv)
        if conf_writer is not None:
            conf_writer()

    return [shlex.join(argv) for argv in plan] + conf_lines


def teardown(
    *,
    dry_run: bool = False,
    runner: Runner = _default_runner,
    is_root: bool | None = None,
    sys_dir: Path = SYS_NET,
    interface: str = DEFAULT_INTERFACE,
) -> list[str]:
    """Borra los perfiles de los puentes y devuelve el autoconnect del cable.

    Orden: `br-lan-port`, `br-lan`, `br0` y, al final, el perfil viejo a
    `connection.autoconnect yes`. El helper no se toca; la última línea avisa.
    Sin root y sin `dry_run` falla con `sudo vvm net teardown`.
    """
    if not dry_run and not _is_root(is_root):
        raise ValueError(ROOT_TEARDOWN_ERROR)

    if dry_run:
        rows: list[tuple[str, str, str, str]] = []
        profiles = {
            name for name in AUTO_BRIDGES if (Path(sys_dir) / name).is_dir()
        }
        if (Path(sys_dir) / interface).is_dir():
            profiles.add(LAN_PORT)
        old = None
    else:
        rows = _nmcli_connections(runner)
        profiles = {row[0] for row in rows}
        old = _old_profile(rows, interface)

    existing = {
        name
        for name in (LAN_PORT, LAN, HOSTONLY)
        if (Path(sys_dir) / name).is_dir()
    }
    targets = [
        name for name in (LAN_PORT, LAN, HOSTONLY)
        if name in profiles or name in existing
    ]

    plan = [_con_delete(name) for name in targets]
    if old is not None:
        plan.append(["nmcli", "con", "mod", old, "connection.autoconnect", "yes"])

    if not dry_run:
        for argv in plan:
            _run_checked(runner, argv)

    return [shlex.join(argv) for argv in plan] + [f"# {HELPER_NOTE}"]
