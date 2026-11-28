"""Portapapeles del sistema, opcional y sin dependencias de Python.

Textual escribe el portapapeles con OSC 52, que muchos terminales ignoran. Si
hay `wl-copy`, `xclip` o `xsel`, se usa la herramienta del sistema; si no, el
llamador puede caer a OSC 52 y decirlo con honestidad. Las herramientas se
quedan en segundo plano sirviendo la selección: no se espera a que terminen.
"""

from __future__ import annotations

import os
import shutil
import subprocess


def copy(text: str) -> str | None:
    """Copia `text` y devuelve el nombre del backend, o `None` si no hay."""
    candidates: list[tuple[str, list[str]]] = []
    if os.environ.get("WAYLAND_DISPLAY"):
        candidates.append(("wl-copy", ["wl-copy"]))
    candidates.extend(
        [
            ("xclip", ["xclip", "-selection", "clipboard"]),
            ("xsel", ["xsel", "--clipboard", "--input"]),
        ]
    )

    for name, argv in candidates:
        if shutil.which(argv[0]) is None:
            continue
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
        except OSError:
            continue
        assert proc.stdin is not None
        try:
            proc.stdin.write(text)
            proc.stdin.close()
        except OSError:
            continue
        try:
            code = proc.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            # Sigue vivo sirviendo la selección: es lo normal en xclip/xsel.
            return name
        if code == 0:
            return name
    return None
