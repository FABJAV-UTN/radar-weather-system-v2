"""
Ecos fijos (clutter): máscara fija por variante de imagen.

La fase 6 no borra los ecos fijos: el GeoTIFF conserva todos los dBZ. Esta
máscara dice dónde están, y quien lo necesite (carrusel, dbz_max, Subsistema 2)
la aplica sobre el TIF con geolocalizar.mascara_de_geotiff().

La máscara sale del molde de días secos y se genera UNA vez, con
scripts/generar_mascara_clutter.py. Acá solo se define cómo se arma, se lee
y se corre junto con la imagen.
"""
from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage

logger = logging.getLogger(__name__)

# Parámetros elegidos mirando la comparación de umbrales (M2, 20/11/2026).
UMBRAL_FRECUENCIA: float = 0.20   # eco en al menos 1 de cada 5 cuadros secos
RADIO_CIERRE_PX: int = 3          # tapa los huecos del parpadeo
AREA_MIN_PX: int = 50             # descarta puntos sueltos


def nombre_mascara(alto: int, ancho: int) -> str:
    return f"mascara_clutter_{alto}x{ancho}.png"


def construir_mascara(
    frecuencia: np.ndarray,
    umbral: float = UMBRAL_FRECUENCIA,
    radio: int = RADIO_CIERRE_PX,
    area_min: int = AREA_MIN_PX,
) -> np.ndarray:
    """Mapa de frecuencia (0..1) → máscara bool: umbral, cierre y área mínima."""
    mascara = frecuencia >= umbral
    if radio > 0:
        y, x = np.ogrid[-radio:radio + 1, -radio:radio + 1]
        disco = x * x + y * y <= radio * radio
        # Se agranda la imagen repitiendo el borde antes del cierre: si no, la
        # erosión se come `radio` píxeles contra los bordes.
        ampliada = np.pad(mascara, radio, mode="edge")
        ampliada = ndimage.binary_closing(np.pad(ampliada, radio), structure=disco)
        mascara = ampliada[2 * radio:-2 * radio, 2 * radio:-2 * radio]
    etiquetas, _ = ndimage.label(mascara)
    areas = np.bincount(etiquetas.ravel())
    areas[0] = 0                                   # el fondo no es una mancha
    return areas[etiquetas] >= area_min


@lru_cache(maxsize=8)
def cargar_mascara(template_dir: str, alto: int, ancho: int) -> np.ndarray | None:
    """Máscara bool (alto, ancho) de la variante, o None si no tiene molde."""
    ruta = Path(template_dir) / nombre_mascara(alto, ancho)
    if not ruta.exists():
        logger.warning("Ecos fijos: no existe %s", ruta)
        return None
    mascara = np.array(Image.open(ruta).convert("L")) > 0
    if mascara.shape != (alto, ancho):
        raise ValueError(f"{ruta.name} mide {mascara.shape}, se esperaba {(alto, ancho)}")
    mascara.flags.writeable = False                # se comparte entre imágenes
    return mascara


def desplazar(mascara: np.ndarray, corrimiento: tuple[float, float]) -> np.ndarray:
    """Corre la máscara (columnas, filas) igual que la imagen. Lo que entra es False."""
    dc, dr = int(round(corrimiento[0])), int(round(corrimiento[1]))
    alto, ancho = mascara.shape
    salida = np.zeros_like(mascara)
    if abs(dc) < ancho and abs(dr) < alto:
        salida[max(dr, 0):alto + min(dr, 0), max(dc, 0):ancho + min(dc, 0)] = \
            mascara[max(-dr, 0):alto + min(-dr, 0), max(-dc, 0):ancho + min(-dc, 0)]
    return salida
