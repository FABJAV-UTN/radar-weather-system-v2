"""U11 — Ecos fijos: la fase 6 no borra ningún dBZ y la máscara se recupera del TIF."""
import io
from pathlib import Path

import numpy as np
import pytest
import rasterio
from PIL import Image

from src.api.vista_dbz import geotiff_a_vista
from src.subsistema1 import clutter
from src.subsistema1 import geolocalizar as geo

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
ALTO, ANCHO = 741, 560


@pytest.fixture
def molde() -> np.ndarray:
    m = clutter.cargar_mascara(str(TEMPLATES), ALTO, ANCHO)
    assert m is not None, "falta correr scripts/generar_mascara_clutter.py"
    return m


@pytest.fixture
def geolocalizar_nativo(monkeypatch):
    """geolocalizar() en la grilla de entrada y con el corrimiento que se pida."""
    monkeypatch.setattr(geo.settings, "template_dir", str(TEMPLATES))

    def correr(dbz, corr=(0.0, 0.0), crs_salida=None):
        monkeypatch.setattr(geo, "estimar_corrimiento",
                            lambda *a, **k: ("nominal_consistente", corr, 0.3, 35))
        return geo.geolocalizar(np.zeros((*dbz.shape, 3), np.uint8), dbz, crs_salida=crs_salida)

    return correr


def test_no_borra_ningun_dbz_y_sigue_con_1_banda(molde, geolocalizar_nativo):
    dbz = np.full((ALTO, ANCHO), 60, np.int32)          # eco fuerte en todos lados
    r = geolocalizar_nativo(dbz)
    assert np.array_equal(r.clutter_mask, molde)        # la usa dbz_max
    with rasterio.open(io.BytesIO(r.geotiff_bytes)) as src:
        assert src.count == 1                           # 2 bandas rompen la paleta en QGIS
        assert (src.read(1) == 60).all()
        assert src.colormap(1)[35][:3] == geo.DBZ_COLOR_MAP[35]
        assert src.tags()["ECOS_FIJOS"] == "conservados (molde)"


def test_la_mascara_se_corre_con_la_imagen(molde, geolocalizar_nativo):
    r = geolocalizar_nativo(np.full((ALTO, ANCHO), 20, np.int32), corr=(7.0, -4.0))
    assert np.array_equal(r.clutter_mask[:-4, 7:], molde[4:, :-7])


@pytest.mark.parametrize("corr", [(0.0, 0.0), (7.3, -4.6)])
@pytest.mark.parametrize("crs", ["EPSG:3857", None])
def test_la_mascara_recuperada_calza_con_el_tif(molde, geolocalizar_nativo, corr, crs):
    """Eco justo donde está el molde: la máscara rearmada tiene la misma forma."""
    dbz = np.where(clutter.desplazar(molde, corr), 45, 0).astype(np.int32)
    r = geolocalizar_nativo(dbz, corr=corr, crs_salida=crs)
    with rasterio.open(io.BytesIO(r.geotiff_bytes)) as src:
        assert np.array_equal(src.read(1) > 0, geo.mascara_de_geotiff(src))


def test_vista_marca_los_ecos_fijos_con_128(molde, geolocalizar_nativo):
    dbz = np.full((ALTO, ANCHO), 45, np.int32)
    dbz[:, :100] = 0                                    # sin eco: queda en 0 aunque haya molde
    vista = geotiff_a_vista(geolocalizar_nativo(dbz).geotiff_bytes)
    png = np.array(Image.open(io.BytesIO(vista.png)))
    assert vista.tiene_ecos_fijos
    assert np.array_equal(png, np.where(dbz == 0, 0, np.where(molde, 45 + 128, 45)))


def test_tif_sin_variante_no_tiene_mascara():
    crudo = geo.dbz_array_to_geotiff_bytes(
        np.zeros((5, 5), np.uint8), geo.Affine(1, 0, 10, 0, -1, 10), "EPSG:3857")
    with rasterio.open(io.BytesIO(crudo)) as src:
        assert geo.mascara_de_geotiff(src) is None


def test_sin_molde_marca_los_templates(monkeypatch, geolocalizar_nativo):
    monkeypatch.setattr(geo, "cargar_mascara", lambda *a: None)
    r = geolocalizar_nativo(np.full((ALTO, ANCHO), 60, np.int32))
    assert (r.dbz_array == 60).all() and r.clutter_mask.any()


def test_construir_llega_al_borde_y_saca_puntos_sueltos():
    f = np.zeros((60, 60))
    f[10:30, 0:20] = 0.5       # mancha pegada al borde izquierdo
    f[45, 45] = 1.0            # punto suelto
    f[15, 5] = 0.0             # hueco del parpadeo
    m = clutter.construir_mascara(f)
    assert m[12:28, 0].all() and m[15, 5]
    assert not m[45, 45]


@pytest.mark.parametrize("corr", [(0, 0), (3, 1), (-5, 2), (4, -6), (999, 0)])
def test_desplazar(corr):
    m = np.zeros((40, 30), bool)
    m[20, 15] = True
    s = clutter.desplazar(m, corr)
    if abs(corr[0]) < 15:
        assert s[20 + corr[1], 15 + corr[0]] and s.sum() == 1
    else:
        assert not s.any()
