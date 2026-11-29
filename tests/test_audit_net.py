"""Informe con red declarada (SPEC 8a §8, §11.11).

El informe no depende de `vvm.net`: recibe las descripciones ya renderizadas.
Sin NICs, el informe debe quedar byte a byte como antes de este tramo.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from vvm import audit, cli

JOURNALD = "   - journald y page cache: pendiente."
TRAFFIC = (
    "   - El tráfico de red del guest no se audita: es un canal de salida "
    "declarado."
)
TOOL = "   - la propia herramienta (VVM): no se audita a sí misma."


def _snapshot(taken_at: str = "2026-11-28T10:00:00Z") -> audit.Snapshot:
    return audit.Snapshot(
        shmem_kb=100_000,
        mem_available_kb=4_000_000,
        shm_entries=(),
        qemu_pids=(),
        taken_at=taken_at,
        memfds=(),
    )


def _report(extras: audit.SessionExtras | None = None) -> str:
    return audit.build_report(_snapshot(), _snapshot(), extras=extras)


def _section7(report: str) -> list[str]:
    """Líneas de la sección 7 del informe, sin el encabezado."""
    lines = report.splitlines()
    start = lines.index("7. Fuera del alcance de este informe")
    end = lines.index("8. Veredicto")
    while lines[end - 1] == "":
        end -= 1
    return lines[start + 1 : end]


def _net_line(description: str) -> str:
    return f"   - Red de la sesión: {description}"


def test_sin_red_el_informe_es_byte_a_byte_el_de_siempre():
    plain = _report()
    con_extras_vacios = _report(audit.SessionExtras())

    assert con_extras_vacios == plain
    assert "Red de la sesión" not in plain
    assert "El tráfico de red del guest" not in plain
    assert "IP del guest" not in plain
    assert _section7(plain) == [
        "   - root y ptrace sobre el proceso: no se comprueban.",
        "   - volcado de memoria en vivo (LiME/AVML): no se comprueba.",
        "   - DMA y Thunderbolt: no se comprueban.",
        "   - cold boot: no se comprueba.",
        JOURNALD,
        TOOL,
    ]


def test_informe_con_una_nic_pinta_la_linea_y_el_aviso():
    description = "lab:red1 (segmento aislado; hub local, las tramas no salen del anfitrión)"

    report = _report(audit.SessionExtras(nets=(description,)))

    assert _net_line(description) in report.splitlines()
    assert TRAFFIC in report.splitlines()
    assert _section7(report) == [
        "   - root y ptrace sobre el proceso: no se comprueban.",
        "   - volcado de memoria en vivo (LiME/AVML): no se comprueba.",
        "   - DMA y Thunderbolt: no se comprueban.",
        "   - cold boot: no se comprueba.",
        JOURNALD,
        _net_line(description),
        TRAFFIC,
        TOOL,
    ]


def test_informe_con_varias_nics_conserva_el_orden():
    first = "lab:red1 (segmento aislado; hub local, las tramas no salen del anfitrión)"
    second = "nat (puertos 127.0.0.1:8080→80; salida permitida)"

    report = _report(audit.SessionExtras(nets=(first, second)))
    section = _section7(report)

    assert section[5:] == [
        _net_line(first),
        _net_line(second),
        TRAFFIC,
        TOOL,
    ]


def test_informe_con_guest_ip_dhcp():
    report = _report(
        audit.SessionExtras(nets=("nat (salida permitida; sin puertos publicados)",), guest_ip="ip=dhcp")
    )
    section = _section7(report)

    assert "   - IP del guest: ip=dhcp" in section
    assert section.index("   - IP del guest: ip=dhcp") == section.index(TRAFFIC) + 1
    assert section[-1] == TOOL


def test_informe_con_guest_ip_estatica():
    report = _report(
        audit.SessionExtras(
            nets=("lab:red1 (segmento aislado; hub local, las tramas no salen del anfitrión)",),
            guest_ip="estática 10.9.9.10/24",
        )
    )

    assert "   - IP del guest: estática 10.9.9.10/24" in report.splitlines()


def test_informe_con_red_sin_guest_ip_no_pinta_la_linea():
    report = _report(audit.SessionExtras(nets=("nat (salida permitida; sin puertos publicados)",)))

    assert "IP del guest" not in report


def test_orden_journald_redes_trafico_ip_y_herramienta():
    report = _report(
        audit.SessionExtras(nets=("nat (salida permitida; sin puertos publicados)",), guest_ip="ip=dhcp")
    )
    section = _section7(report)

    assert section == [
        "   - root y ptrace sobre el proceso: no se comprueban.",
        "   - volcado de memoria en vivo (LiME/AVML): no se comprueba.",
        "   - DMA y Thunderbolt: no se comprueban.",
        "   - cold boot: no se comprueba.",
        JOURNALD,
        _net_line("nat (salida permitida; sin puertos publicados)"),
        TRAFFIC,
        "   - IP del guest: ip=dhcp",
        TOOL,
    ]


def test_save_load_roundtrip_con_red(tmp_path: Path):
    path = tmp_path / "sesion.json"
    extras = audit.SessionExtras(
        closure="normal",
        nets=(
            "lab:red1 (segmento aislado; hub local, las tramas no salen del anfitrión)",
            "nat (puertos 127.0.0.1:8080→80; salida permitida)",
        ),
        guest_ip="estática 10.9.9.10/24",
    )

    audit.save_session(path, _snapshot(), _snapshot("2026-11-28T10:05:00Z"), extras=extras)

    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["extras"]["nets"] == list(extras.nets)
    assert document["extras"]["guest_ip"] == extras.guest_ip
    loaded = audit.load_session_full(path)
    assert loaded.extras == extras
    assert loaded.extras.nets == extras.nets
    assert _report(loaded.extras) == _report(extras)


def test_json_antiguo_sin_nets_ni_guest_ip_carga_vacio(tmp_path: Path):
    path = tmp_path / "antigua.json"
    audit.save_session(path, _snapshot(), _snapshot())
    document = json.loads(path.read_text(encoding="utf-8"))
    del document["extras"]["nets"]
    del document["extras"]["guest_ip"]
    path.write_text(json.dumps(document), encoding="utf-8")

    loaded = audit.load_session_full(path)

    assert loaded.extras.nets == ()
    assert loaded.extras.guest_ip is None
    report = audit.build_report(
        loaded.before, loaded.after, extras=loaded.extras
    )
    assert "Red de la sesión" not in report
    assert "IP del guest" not in report


def _write_extras(path: Path, **overrides) -> None:
    document = {
        "before": asdict(_snapshot()),
        "after": asdict(_snapshot()),
        "forced": False,
        "extras": _extras_document(**overrides),
    }
    path.write_text(json.dumps(document), encoding="utf-8")


def _extras_document(**overrides) -> dict[str, object]:
    extras = asdict(audit.SessionExtras())
    extras.update(overrides)
    return extras


@pytest.mark.parametrize(
    ("nets", "guest_ip"),
    [
        ("nat (salida permitida)", None),
        (["ok", 7], None),
        (["ok", ""], None),
        ([], ""),
        ([], 7),
    ],
)
def test_extras_mal_formados_son_value_error(
    tmp_path: Path, nets: object, guest_ip: object
):
    path = tmp_path / "roto.json"
    _write_extras(path, nets=nets, guest_ip=guest_ip)

    with pytest.raises(ValueError) as excinfo:
        audit.load_session_full(path)

    assert str(path) in str(excinfo.value)


def test_error_de_nets_menciona_el_campo(tmp_path: Path):
    path = tmp_path / "roto.json"
    _write_extras(path, nets="nat (salida permitida)")

    with pytest.raises(ValueError, match="'nets'"):
        audit.load_session_full(path)


def test_audit_reproduce_el_informe_con_red(
    capsys: pytest.CaptureFixture[str],
):
    session_id = "alpine-0a1b"
    extras = audit.SessionExtras(
        closure="normal",
        nets=(
            "lab:red1 (segmento aislado; hub local, las tramas no salen del anfitrión)",
            "nat (puertos 127.0.0.1:8080→80; salida permitida)",
        ),
        guest_ip="ip=dhcp",
    )
    audit.save_session(
        audit.session_path_for(session_id),
        _snapshot(),
        _snapshot("2026-11-28T10:05:00Z"),
        extras=extras,
    )
    expected = audit.build_report(
        _snapshot(), _snapshot("2026-11-28T10:05:00Z"), extras=extras
    )

    assert cli.main(["audit", session_id]) == 0
    captured = capsys.readouterr()

    assert captured.out == expected
    assert _net_line(extras.nets[0]) in captured.out
    assert "   - IP del guest: ip=dhcp" in captured.out
