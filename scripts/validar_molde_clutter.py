"""
validar_molde_clutter.py — M5: ¿el molde sirve en días que NO se usaron para armarlo?

Solo lee: no toca la base, el pipeline ni la máscara.

Cada --entrada es una carpeta con los GIF de un período. Cada imagen pasa por
las mismas fases 2-5 del pipeline y por la misma máscara de la fase 6 (molde +
corrimiento). Por período se informa, como mediana entre cuadros:

    eco          píxeles con eco
    cubierto     qué parte de ese eco cae dentro de la máscara
    fuera        píxeles de eco que quedan afuera
    mancha       tamaño de la mancha más grande que queda afuera
    dbz_max      dBZ más alto que queda afuera (mediana y peor cuadro)

y además:

    fijo_fuera   píxeles fuera de la máscara con eco en >= 20 % de los cuadros.
                 En un período seco son ecos fijos que al molde le faltan.

Salidas (en --salida): resumen.csv, cuadros.csv (una fila por imagen) y un
mapa_<período>.png con gris = máscara, rojo = fijo_fuera.

Uso (desde la raíz del repo):

    uv run python scripts/validar_molde_clutter.py \
        --entrada "<carpeta con GIF>" --entrada "<otra>" --salida "<carpeta>"
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ), str(RAIZ / "scripts")]
# settings los exige al importar geolocalizar, pero acá no se usa la base.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://sin:uso@localhost/sin_uso")
os.environ.setdefault("SECRET_KEY", "sin-uso-" * 8)

from construir_molde_clutter import imagen_a_dbz, listar_imagenes  # noqa: E402

from src.subsistema1 import geolocalizar as geo  # noqa: E402
from src.subsistema1.clutter import UMBRAL_FRECUENCIA, cargar_mascara, desplazar  # noqa: E402

TEMPLATES = RAIZ / "templates"
OCHO_VECINOS = np.ones((3, 3), dtype=int)


def medir(dbz: np.ndarray, mascara: np.ndarray) -> dict[str, float]:
    eco = dbz > 0
    fuera = eco & ~mascara
    etiquetas, n = ndimage.label(fuera, structure=OCHO_VECINOS)
    return {
        "eco": int(eco.sum()),
        "cubierto_pct": round(100 * float((eco & mascara).sum()) / max(int(eco.sum()), 1), 1),
        "fuera": int(fuera.sum()),
        "mancha": int(np.bincount(etiquetas.ravel())[1:].max()) if n else 0,
        "dbz_max": int(dbz[fuera].max()) if n else 0,
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--entrada", type=Path, action="append", required=True)
    p.add_argument("--salida", type=Path, required=True)
    args = p.parse_args()

    geometrias = geo.cargar_geometrias(TEMPLATES / geo.NOMBRE_GEOMETRIAS)
    templates = geo.cargar_templates(TEMPLATES)
    cuadros: list[dict] = []
    frecuencia: dict[str, np.ndarray] = {}      # cuántas veces hubo eco fuera de la máscara
    moldes: dict[str, np.ndarray] = {}

    for periodo, ruta in listar_imagenes(args.entrada):
        try:
            dbz = imagen_a_dbz(ruta)
        except Exception as exc:  # una imagen rota no frena el resto
            print(f"  ✗ {ruta.name}: {exc}")
            continue
        molde = cargar_mascara(str(TEMPLATES), *dbz.shape)
        geometria = geo.elegir_geometria(dbz.shape, geometrias)
        if molde is None or geometria is None:
            print(f"  ✗ {ruta.name}: tamaño {dbz.shape} sin molde, salteada")
            continue
        _, corr, _, _ = geo.estimar_corrimiento(dbz, templates, geometria)
        mascara = desplazar(molde, corr)
        cuadros.append({"periodo": periodo, "imagen": ruta.name, **medir(dbz, mascara)})
        moldes[periodo] = molde
        frecuencia.setdefault(periodo, np.zeros(dbz.shape, dtype=np.int32))
        frecuencia[periodo] += (dbz > 0) & ~mascara

    if not cuadros:
        sys.exit("No se pudo medir ninguna imagen.")

    args.salida.mkdir(parents=True, exist_ok=True)
    resumen = []
    for periodo, veces in frecuencia.items():
        filas = [c for c in cuadros if c["periodo"] == periodo]
        mediana = {k: float(np.median([f[k] for f in filas]))
                   for k in ("eco", "cubierto_pct", "fuera", "mancha", "dbz_max")}
        fijo_fuera = veces >= UMBRAL_FRECUENCIA * len(filas)
        resumen.append({"periodo": periodo, "cuadros": len(filas), **mediana,
                        "dbz_max_peor": max(f["dbz_max"] for f in filas),
                        "fijo_fuera": int(fijo_fuera.sum())})
        mapa = np.full((*veces.shape, 3), 255, dtype=np.uint8)
        mapa[moldes[periodo]] = (190, 190, 190)
        mapa[fijo_fuera] = (220, 0, 0)
        Image.fromarray(mapa).save(args.salida / f"mapa_{periodo}.png")

    for nombre, filas in (("resumen.csv", resumen), ("cuadros.csv", cuadros)):
        with open(args.salida / nombre, "w", newline="", encoding="utf-8") as fh:
            escritor = csv.DictWriter(fh, fieldnames=list(filas[0]))
            escritor.writeheader()
            escritor.writerows(filas)

    print(f"\n{'período':<22}{'cuadros':>8}{'eco':>8}{'cubierto':>10}{'fuera':>7}"
          f"{'mancha':>8}{'dbz_max':>9}{'peor':>6}{'fijo_fuera':>12}")
    for r in resumen:
        print(f"{r['periodo']:<22}{r['cuadros']:>8}{r['eco']:>8.0f}{r['cubierto_pct']:>9.1f}%"
              f"{r['fuera']:>7.0f}{r['mancha']:>8.0f}{r['dbz_max']:>9.0f}{r['dbz_max_peor']:>6}"
              f"{r['fijo_fuera']:>12}")
    print(f"→ {args.salida}")


if __name__ == "__main__":
    main()
