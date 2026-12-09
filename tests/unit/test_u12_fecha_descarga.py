"""U12 — La fecha leída por OCR se contrasta con el momento de la descarga."""
from datetime import datetime as dt

import pytest

from src.subsistema1.orquestador import ajustar_fecha_a_descarga


@pytest.mark.parametrize("ocr, ahora, esperada", [
    # normal: no cambia nada
    (dt(2026, 12, 9, 16, 46), dt(2026, 12, 9, 16, 49), dt(2026, 12, 9, 16, 46)),
    # casos reales de la base: 5 leído como 8, y el año 2035
    (dt(2026, 11, 8, 12, 2), dt(2026, 11, 5, 12, 4), dt(2026, 11, 5, 12, 2)),
    (dt(2035, 10, 20, 23, 59), dt(2026, 10, 20, 23, 55), dt(2026, 10, 20, 23, 59)),
    # medianoche: la imagen es de ayer y se bajó hoy
    (dt(2026, 12, 8, 23, 58), dt(2026, 12, 9, 0, 1), dt(2026, 12, 8, 23, 58)),
    # el DACC dejó de actualizar hace horas: la imagen vieja conserva su hora
    (dt(2026, 12, 9, 8, 56), dt(2026, 12, 9, 13, 0), dt(2026, 12, 9, 8, 56)),
    (dt(2026, 12, 8, 20, 0), dt(2026, 12, 9, 6, 0), dt(2026, 12, 8, 20, 0)),
    # hora mal leída: no se puede arreglar cambiando el día, queda como estaba
    (dt(2026, 12, 9, 10, 40), dt(2026, 12, 9, 10, 2), dt(2026, 12, 9, 10, 40)),
    (dt(2026, 11, 2, 5, 42), dt(2026, 11, 2, 2, 45), dt(2026, 11, 2, 5, 42)),
])
def test_ajustar_fecha(ocr, ahora, esperada):
    assert ajustar_fecha_a_descarga(ocr, ahora) == esperada
