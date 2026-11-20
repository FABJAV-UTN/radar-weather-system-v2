"""
comparar_umbrales_molde.py — M2: elegir el umbral del molde de clutter MIRANDO.

Toma el molde que generó construir_molde_clutter.py (.npz) y un GIF de fondo,
y arma una imagen con varios paneles (uno por umbral) donde la máscara final
se pinta en rojo semitransparente sobre el GIF recortado.

Solo lee: no toca el pipeline, la base ni el molde.

Máscara final, para cada umbral:
    1. umbral       frecuencia >= U                       (píxeles que suelen tener eco)
    2. cierre       dilatar y después erosionar (radio R)  (tapa los agujeros del parpadeo)
    3. limpieza     sacar manchas de menos de A píxeles    (puntos sueltos ≠ clutter fijo)

Uso (desde la raíz del repo):

    uv run python scripts/comparar_umbrales_molde.py \
        --molde "$HOME/OneDrive/UNCUYO/PROYECTO CLIMA/molde_clutter/molde_clutter_741x560.npz" \
        --fondo "$HOME/OneDrive/UNCUYO/PROYECTO CLIMA/seco_gif/radar_4060_20261027_183200.gif" \
        --salida "$HOME/OneDrive/UNCUYO/PROYECTO CLIMA/molde_clutter/comparacion_umbrales.png"

Opcionales: --umbrales 0.1 0.2 0.3   --radio 3   --area-min 50
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.subsistema1.crop import crop_imagen  # noqa: E402
from src.subsistema1.detector_marco import detectar_marco  # noqa: E402

ROJO = np.array([255, 0, 0], dtype=np.float32)
OPACIDAD = 0.55


# ── Máscara: umbral → cierre → limpieza ──────────────────────────────────────

def disco(radio: int) -> np.ndarray:
    """Elemento estructurante circular de radio `radio` px."""
    y, x = np.ogrid[-radio:radio + 1, -radio:radio + 1]
    return x * x + y * y <= radio * radio


def mascara_final(frecuencia: np.ndarray, umbral: float,
                  radio: int, area_min: int) -> np.ndarray:
    mascara = frecuencia >= umbral                                       # 1. umbral
    if radio > 0:
        mascara = ndimage.binary_closing(mascara, structure=disco(radio))  # 2. cierre
    etiquetas, n = ndimage.label(mascara)                                # 3. limpieza
    if n:
        areas = ndimage.sum(mascara, etiquetas, index=np.arange(1, n + 1))
        grandes = np.flatnonzero(areas >= area_min) + 1
        mascara = np.isin(etiquetas, grandes)
    return mascara


# ── Fondo y paneles ──────────────────────────────────────────────────────────

def fondo_recortado(ruta: Path) -> np.ndarray:
    """GIF en la misma grilla que el molde (mismo recorte que el pipeline)."""
    imagen = Image.open(ruta)
    if detectar_marco(imagen):
        return crop_imagen(imagen).astype(np.uint8)
    return np.array(imagen.convert("RGB"), dtype=np.uint8)


def pintar(fondo: np.ndarray, mascara: np.ndarray, titulo: str) -> Image.Image:
    rgb = fondo.astype(np.float32)
    rgb[mascara] = (1 - OPACIDAD) * rgb[mascara] + OPACIDAD * ROJO
    panel = Image.fromarray(rgb.round().astype(np.uint8))
    dibujo = ImageDraw.Draw(panel)
    dibujo.rectangle([0, 0, panel.width, 18], fill=(0, 0, 0))
    dibujo.text((4, 3), titulo, fill=(255, 255, 255))
    return panel


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--molde", type=Path, required=True)
    p.add_argument("--fondo", type=Path, required=True, help="GIF de fondo (misma variante).")
    p.add_argument("--salida", type=Path, required=True, help="PNG de salida.")
    p.add_argument("--umbrales", type=float, nargs="+", default=[0.1, 0.2, 0.3])
    p.add_argument("--radio", type=int, default=3, help="Radio del cierre en px (0 = sin cierre).")
    p.add_argument("--area-min", type=int, default=50, help="Área mínima de una mancha en px.")
    args = p.parse_args()

    frecuencia = np.load(args.molde)["frecuencia"]
    fondo = fondo_recortado(args.fondo)
    if fondo.shape[:2] != frecuencia.shape:
        sys.exit(f"El fondo {fondo.shape[:2]} no es de la misma variante que el molde {frecuencia.shape}.")

    paneles = []
    print(f"cierre radio={args.radio} px, área mínima={args.area_min} px")
    for u in args.umbrales:
        m = mascara_final(frecuencia, u, args.radio, args.area_min)
        _, n_manchas = ndimage.label(m)
        print(f"  umbral {u:.0%}: {int(m.sum())} px en {n_manchas} manchas")
        paneles.append(pintar(fondo, m, f"umbral {u:.0%} | {int(m.sum())} px | {n_manchas} manchas"))

    ancho, alto = paneles[0].size
    hoja = Image.new("RGB", (ancho * len(paneles), alto))
    for i, panel in enumerate(paneles):
        hoja.paste(panel, (i * ancho, 0))
    args.salida.parent.mkdir(parents=True, exist_ok=True)
    hoja.save(args.salida)
    print(f"  → {args.salida}")


if __name__ == "__main__":
    main()
