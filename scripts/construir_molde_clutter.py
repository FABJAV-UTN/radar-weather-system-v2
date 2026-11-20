"""
construir_molde_clutter.py — M1: mapa de clutter (ecos fijos) a partir de días SECOS.

Capa A del diseño clutter + tracking (bitácora 20/11/2026). Solo lee: no toca
el pipeline, la base ni ningún GeoTIFF.

Idea
----
En un día sin lluvia, todo eco que aparece es clutter. Si apilamos muchos
cuadros secos, cada píxel nos dice:

    frecuencia   en qué fracción de los cuadros tuvo eco (0..1)
    dbz_mediana  el dBZ "típico" de ese píxel cuando aparece
    dbz_max      el dBZ más alto que se le vio

Cómo
----
Cada imagen pasa por LAS MISMAS fases 2-5 del pipeline (detectar_marco →
crop_imagen → clean_image → fill_gaps → classify_array), así que el molde
queda en la misma grilla y "ve" el mismo dBZ que recibe geolocalizar().

Imágenes repetidas (mismos bytes, distinto nombre) se cuentan UNA sola vez,
igual que hash_raw en la base: si no, inflarían la frecuencia.

Períodos: cada --entrada es un período (p. ej. "tarde 27/10", "noche 02/11").
La frecuencia se calcula POR PERÍODO y se combina con el MÁXIMO: un píxel es
clutter si lo es en cualquiera de los períodos. Así un período con muchos
cuadros no "diluye" el clutter de otro con pocos (bitácora 20/11, molde v2).

Memoria: no se apilan los cuadros. Por píxel se lleva un conteo de cuántas
veces apareció cada nivel dBZ (17 casilleros: sin eco + 16 niveles). De ese
conteo salen frecuencia, mediana y máximo. La memoria es fija (~15 MB por
período), lean 80 GIF o 20 000.

Las imágenes se agrupan además por tamaño post-crop (variante): se genera un
molde por variante.

Salidas (en --salida), por variante <alto>x<ancho>:
    molde_clutter_<alto>x<ancho>.npz
        frecuencia              (H, W) float32, máximo entre períodos
        frecuencia_por_periodo  (P, H, W) float32
        periodos, n_por_periodo nombres de carpeta y cuadros de cada una
        dbz_mediana, dbz_max    (H, W) uint8, sobre TODOS los cuadros con eco
        n_cuadros, fuentes
    frecuencia_<alto>x<ancho>.png      mapa de frecuencia combinada (negro = nunca, blanco = siempre)
    histograma_<alto>x<ancho>.csv      cuántos píxeles hay en cada tramo de frecuencia combinada

Uso (desde la raíz del repo):

    uv run python scripts/construir_molde_clutter.py \
        --entrada "$HOME/OneDrive/UNCUYO/PROYECTO CLIMA/seco_gif" \
        --entrada "$HOME/OneDrive/UNCUYO/PROYECTO CLIMA/seco noche/gif_20261102" \
        --salida  "$HOME/OneDrive/UNCUYO/PROYECTO CLIMA/molde_clutter"
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

import numpy as np
from PIL import Image

# Permite importar src/ al correr el script desde la raíz del repo.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.subsistema1.crop import crop_imagen  # noqa: E402
from src.subsistema1.detector_marco import detectar_marco  # noqa: E402
from src.subsistema1.limpiar import DBZ_COLOR_MAP, classify_array, clean_image  # noqa: E402
from src.subsistema1.rellenar import fill_gaps  # noqa: E402

EXTENSIONES = {".gif", ".png"}

# Casilleros del conteo: 0 = sin eco, después los 16 niveles de la paleta.
NIVELES = np.array([0, *sorted(DBZ_COLOR_MAP)], dtype=np.int32)
INDICE_NIVEL = np.zeros(256, dtype=np.int64)        # dBZ → casillero
INDICE_NIVEL[NIVELES] = np.arange(len(NIVELES))


# ── Paso 1: reunir imágenes sin repetidos, por período ──────────────────────

def listar_imagenes(carpetas: list[Path]) -> list[tuple[str, Path]]:
    """(período, ruta) de todas las imágenes, sin bytes repetidos (en ningún período)."""
    vistas: set[str] = set()
    unicas: list[tuple[str, Path]] = []
    repetidas = 0
    for carpeta in carpetas:
        for ruta in sorted(carpeta.iterdir()):
            if ruta.suffix.lower() not in EXTENSIONES:
                continue
            huella = hashlib.sha256(ruta.read_bytes()).hexdigest()
            if huella in vistas:
                repetidas += 1
                continue
            vistas.add(huella)
            unicas.append((carpeta.name, ruta))
    print(f"Imágenes únicas: {len(unicas)}  (repetidas descartadas: {repetidas})")
    return unicas


# ── Paso 2: misma cadena que el pipeline (fases 2-5) ─────────────────────────

def imagen_a_dbz(ruta: Path) -> np.ndarray:
    """dBZ post-relleno, idéntico al que recibe geolocalizar() en el pipeline."""
    imagen = Image.open(ruta)
    if detectar_marco(imagen):
        imagen = Image.fromarray(crop_imagen(imagen).astype(np.uint8), mode="RGB")
    clean_rgb, gap_mask, _ = clean_image(imagen)
    filled_rgb = fill_gaps(clean_rgb, gap_mask)
    return classify_array(filled_rgb)


# ── Paso 3: contar por nivel (en vez de apilar) ─────────────────────────────

def sumar_cuadro(conteo: np.ndarray, dbz: np.ndarray) -> None:
    """conteo: (niveles, H, W). Suma 1 en el casillero del nivel de cada píxel."""
    idx = INDICE_NIVEL[np.clip(dbz, 0, 255)]
    filas, cols = np.indices(dbz.shape)
    np.add.at(conteo, (idx, filas, cols), 1)


def frecuencia(conteo: np.ndarray) -> np.ndarray:
    n = conteo.sum(axis=0)
    return (1.0 - conteo[0] / np.maximum(n, 1)).astype(np.float32)


def mediana_y_maximo(conteo: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Mediana "lower" y máximo del dBZ, solo sobre los cuadros con eco."""
    con_eco = conteo[1:]                                   # sin el casillero 0
    n_eco = con_eco.sum(axis=0)
    acumulado = np.cumsum(con_eco, axis=0)
    # Mediana lower: el valor en la posición (n-1)//2 de la lista ordenada.
    k = (np.maximum(n_eco, 1) - 1) // 2
    pos_mediana = (acumulado <= k[np.newaxis]).sum(axis=0)
    niveles_eco = NIVELES[1:]
    mediana = np.where(n_eco > 0, niveles_eco[np.minimum(pos_mediana, len(niveles_eco) - 1)], 0)
    # Máximo: el casillero más alto con al menos una aparición.
    hay = con_eco > 0
    pos_max = len(niveles_eco) - 1 - np.argmax(hay[::-1], axis=0)
    maximo = np.where(n_eco > 0, niveles_eco[pos_max], 0)
    return mediana.astype(np.uint8), maximo.astype(np.uint8)


# ── Paso 4: guardar ──────────────────────────────────────────────────────────

def guardar(salida: Path, variante: str, conteos: dict[str, np.ndarray],
            fuentes: list[str]) -> None:
    salida.mkdir(parents=True, exist_ok=True)
    periodos = list(conteos)
    n_por_periodo = np.array([int(c[:, 0, 0].sum()) for c in conteos.values()], dtype=np.int32)

    frec_periodo = np.stack([frecuencia(c) for c in conteos.values()])
    frec = frec_periodo.max(axis=0)                       # clutter en cualquier período
    total = sum(c.astype(np.uint32) for c in conteos.values())
    dbz_mediana, dbz_max = mediana_y_maximo(total)

    np.savez_compressed(
        salida / f"molde_clutter_{variante}.npz",
        frecuencia=frec,
        frecuencia_por_periodo=frec_periodo,
        periodos=np.array(periodos),
        n_por_periodo=n_por_periodo,
        dbz_mediana=dbz_mediana,
        dbz_max=dbz_max,
        n_cuadros=np.int32(n_por_periodo.sum()),
        fuentes=np.array(fuentes),
    )

    gris = (frec * 255).round().astype(np.uint8)
    Image.fromarray(gris, mode="L").save(salida / f"frecuencia_{variante}.png")

    # Histograma solo de píxeles que tuvieron eco alguna vez (el resto es fondo).
    f = frec[frec > 0]
    bordes = np.linspace(0, 1, 21)  # tramos de 5 %
    cuentas, _ = np.histogram(f, bins=bordes)
    with open(salida / f"histograma_{variante}.csv", "w", encoding="utf-8") as fh:
        fh.write("desde_pct,hasta_pct,pixeles\n")
        for a, b, c in zip(bordes[:-1], bordes[1:], cuentas):
            fh.write(f"{a * 100:.0f},{b * 100:.0f},{c}\n")

    print(f"\n[{variante}] {int(n_por_periodo.sum())} cuadros")
    for nombre, n, fp in zip(periodos, n_por_periodo, frec_periodo):
        print(f"  período {nombre}: {n} cuadros, {int(np.count_nonzero(fp >= 0.2))} px con frecuencia >= 20%")
    print(f"  combinado (máximo) — píxeles con eco alguna vez: {f.size}")
    for umbral in (0.1, 0.3, 0.5, 0.8):
        print(f"  frecuencia >= {umbral:.0%}: {int(np.count_nonzero(f >= umbral))} px")
    print(f"  → {salida}")


# ── Principal ────────────────────────────────────────────────────────────────

def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--entrada", type=Path, action="append", required=True,
                   help="Carpeta con GIF/PNG de un período seco (se puede repetir).")
    p.add_argument("--salida", type=Path, required=True,
                   help="Carpeta donde se guardan los moldes.")
    args = p.parse_args()

    # conteos[variante][período] = (niveles, H, W) uint16
    conteos: dict[tuple[int, int], dict[str, np.ndarray]] = {}
    fuentes: dict[tuple[int, int], list[str]] = {}

    for periodo, ruta in listar_imagenes(args.entrada):
        try:
            dbz = imagen_a_dbz(ruta)
        except Exception as exc:  # una imagen rota no frena el resto
            print(f"  ✗ {ruta.name}: {exc}")
            continue
        por_periodo = conteos.setdefault(dbz.shape, {})
        if periodo not in por_periodo:
            por_periodo[periodo] = np.zeros((len(NIVELES), *dbz.shape), dtype=np.uint16)
        sumar_cuadro(por_periodo[periodo], dbz)
        fuentes.setdefault(dbz.shape, []).append(f"{periodo}/{ruta.name}")

    if not conteos:
        sys.exit("No se pudo procesar ninguna imagen.")

    for (alto, ancho), por_periodo in sorted(conteos.items()):
        guardar(args.salida, f"{alto}x{ancho}", por_periodo, fuentes[(alto, ancho)])


if __name__ == "__main__":
    main()
