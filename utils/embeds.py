"""Ayudas para no superar los límites de Discord en los paneles.

Si la descripción de un embed pasa de 4096 caracteres, Discord rechaza la edición
ENTERA y el panel se queda congelado con datos viejos.
"""

from __future__ import annotations

from collections.abc import Callable

# Límite real: 4096. Se deja margen para cabeceras y saltos de línea.
DESC_LIMIT = 4000


def text_len(lines: list[str]) -> int:
    """Longitud de las líneas unidas con saltos."""
    return sum(len(line) + 1 for line in lines)


def clip_lines(lines: list[str], limit: int, more: Callable[[int], str]) -> list[str]:
    """Devuelve las líneas que caben en ``limit`` caracteres.

    Si sobra alguna, la última línea es ``more(n)`` con cuántas se han omitido.
    """
    if text_len(lines) <= limit:
        return lines
    budget = limit - len(more(len(lines))) - 1
    kept: list[str] = []
    for line in lines:
        budget -= len(line) + 1
        if budget < 0:
            break
        kept.append(line)
    return [*kept, more(len(lines) - len(kept))]
