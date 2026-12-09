"""
generar_mascara_clutter.py — M3: molde de días secos (.npz) → máscara fija del pipeline.

Se corre una vez por variante, o cada vez que se rehace el molde. La salida es
un PNG en blanco y negro (blanco = eco fijo) que lee la fase 6.

Uso (desde la raíz del repo):

    uv run python scripts/generar_mascara_clutter.py \
        --molde "$HOME/OneDrive/UNCUYO/PROYECTO CLIMA/molde_clutter_v2/molde_clutter_741x560.npz"
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.subsistema1.clutter import construir_mascara, nombre_mascara  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--molde", type=Path, required=True)
    p.add_argument("--salida", type=Path, default=Path("templates"))
    args = p.parse_args()

    mascara = construir_mascara(np.load(args.molde)["frecuencia"])
    destino = args.salida / nombre_mascara(*mascara.shape)
    Image.fromarray(mascara.astype(np.uint8) * 255).save(destino)
    print(f"{int(mascara.sum())} px de eco fijo ({mascara.mean():.1%} de la imagen) → {destino}")


if __name__ == "__main__":
    main()
