from __future__ import annotations

# src/subsistema1/orquestador.py
"""
Orquestador del pipeline de 7 fases del Subsistema 1.

Coordina todas las fases en orden:
1. Adquisición (ingestor)
2. Detección de marco (detector_marco)
3. Recorte condicional (crop)
4. Limpieza (limpiar)
5. Relleno de huecos (rellenar)
6. Geolocalización (geolocalizar)
7. Persistencia (repository)

No escribe nada a disco. Todo se mantiene en memoria (numpy arrays, BytesIO).
Las métricas de calidad se devuelven al llamador para persistencia.

Lógica de timestamp (local y URL, igual):
- Con marco DACC → OCR del marco (UTC) y offset UTC-3.
- Sin marco → nombre del archivo (hora local, sin offset); sin OCR posible.

IMPORTANTE: El GeoTIFF final tiene 1 banda dBZ (uint8), no 3 bandas RGB.
"""

import asyncio
import hashlib
import io
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.connection import AsyncSessionLocal
from src.db.repository import (
    ImagenRadarRepository,
    IntentoDescargaRepository,
    MetricaProcesamientoRepository,
    ProcesamentoPasoRepository,
)
from src.subsistema1.crop import crop_imagen
from src.subsistema1.detector_marco import detectar_marco
from src.subsistema1.geolocalizar import GeoResultado, geolocalizar
from src.subsistema1.ingestor import (
    DescargaIncompletaError,
    IngestaResultado,
    ingestar_local,
    ingestar_url,
)
from src.subsistema1.limpiar import classify_array, clean_image
from src.subsistema1.ocr import extract_timestamp
from src.subsistema1.rellenar import fill_gaps

logger = logging.getLogger(__name__)

# Cuánto puede adelantar el reloj del radar al nuestro (ver ajustar_fecha_a_descarga)
TOLERANCIA_RELOJ = timedelta(minutes=10)
# El día se corrige solo si, con esa hora, la imagen queda así de cerca de la descarga
MAX_DIFERENCIA_DIA = timedelta(hours=2)


@dataclass
class MetricasPipeline:
    """Métricas de calidad del pipeline (para persistencia y logging)."""

    pixeles_originales: int = 0
    pixeles_limpios: int = 0
    pixeles_rellenados: int = 0
    pixeles_perdidos: int = 0
    error_relleno_pct: float = 0.0
    tiene_marco: bool = False
    score_match: float = 0.0
    geo: GeoResultado | None = None
    dbz_max: float | None = None


@dataclass
class ResultadoPipeline:
    """Resultado completo del pipeline para una imagen."""

    imagen_id: int
    metricas: MetricasPipeline
    exito: bool
    mensaje_error: str = ""


class PipelineCanceladoError(Exception):
    """Se lanza cuando el cliente cancela la petición durante el pipeline."""
    pass


class DuplicadoError(ValueError):
    """Imagen descartada por duplicada. Hereda de ValueError: el scheduler la
    sigue tratando como "ciclo saltado".

    categoria: "duplicado_hora" (ya hay una imagen con esa hora) o
               "duplicado_contenido" (mismos bytes: el DACC no actualizó el GIF).
    """

    def __init__(self, categoria: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.categoria = categoria


# ── Auditoría de descargas (radar.intentos_descarga) ─────────────────────────
#
# Cada intento de descarga desde la URL del DACC (scheduler o botón "procesar
# URL") queda registrado con: fecha y hora del intento, si fue positivo o
# negativo y, si fue negativo, el motivo como "<categoria>: <detalle>".
#
# Se graba con una sesión PROPIA y su propio commit. Antes se grababa en la
# sesión del pipeline y, cuando el intento se descartaba (duplicado, OCR,
# error), el rollback se lo llevaba: solo quedaban los positivos y los huecos
# no tenían explicación (madrugada del 13/10/2026).
#
# Categorías de motivo:
#   descarga             el DACC no respondió, devolvió error, o el GIF llegó
#                        incompleto incluso después de reintentar
#   ocr                  no se pudo determinar la fecha/hora de la imagen
#   duplicado_hora       ya existe una imagen con esa hora
#   duplicado_contenido  mismos bytes que una imagen ya guardada
#   pipeline             falló una fase posterior (la imagen queda en 'error')
#   cancelado            el cliente canceló o se interrumpió el proceso
#
# En los rechazos por GIF incompleto y por OCR se guardan además los bytes
# descargados (columna archivo), para poder mirarlos. Duplicados no: ese
# contenido ya está en la base. Limpieza: src/scripts/limpiar_intentos.py.

async def _registrar_intento(
    url: str,
    exitoso: bool,
    motivo: str | None,
    fecha_intento: datetime,
    session_factory=None,
    archivo: bytes | None = None,
) -> None:
    """Graba el intento en su propia transacción. Nunca rompe el pipeline:
    si la auditoría falla, se loguea y se sigue."""
    factory = session_factory or AsyncSessionLocal
    try:
        async with factory() as sesion:
            await IntentoDescargaRepository(sesion).registrar(
                url, exitoso=exitoso, motivo_fallo=motivo, fecha_intento=fecha_intento,
                archivo=archivo,
            )
            await sesion.commit()
    except Exception:
        logger.exception("Auditoría: no se pudo registrar el intento de descarga (%s)", url)


def _calcular_metricas(
    clean_rgb: np.ndarray,
    filled_rgb: np.ndarray,
    dbz_map: np.ndarray,
    clutter_mask: np.ndarray | None = None,
) -> dict[str, int | float | None]:
    """
    Calcula métricas de calidad comparando imagen limpia vs rellenada.

    Args:
        clean_rgb: Array (H, W, 3) uint8. Imagen limpia post-fase 4.
        filled_rgb: Array (H, W, 3) uint8. Imagen rellenada post-fase 5.
        dbz_map: Array (H, W) int32. Valor dBZ por píxel (0 = no tormenta).
        clutter_mask: Array booleano (H, W). True donde hay ecos fijos
                      (montañas, terreno). Si se provee, esos píxeles se
                      excluyen del cálculo de dbz_max para no inflar el valor.
    """
    originales = int(np.count_nonzero(dbz_map))
    limpios = int(np.count_nonzero(np.any(clean_rgb > 0, axis=2)))
    rellenos_mask = np.any(filled_rgb > 0, axis=2) & ~np.any(clean_rgb > 0, axis=2)
    rellenados = int(np.count_nonzero(rellenos_mask))
    perdidos = max(0, originales - limpios)
    error_pct = round((perdidos / originales * 100) if originales > 0 else 0.0, 2)

    # ── dBZ máximo excluyendo ecos fijos ──────────────────────────────────────
    if clutter_mask is not None and clutter_mask.shape == dbz_map.shape:
        dbz_sin_clutter = dbz_map.copy()
        dbz_sin_clutter[clutter_mask] = 0
    else:
        dbz_sin_clutter = dbz_map

    dbz_max = float(np.max(dbz_sin_clutter)) if np.any(dbz_sin_clutter > 0) else None

    return {
        "pixeles_originales": originales,
        "pixeles_limpios": limpios,
        "pixeles_rellenados": rellenados,
        "pixeles_perdidos": perdidos,
        "error_relleno_pct": error_pct,
        "dbz_max": dbz_max,
    }


def _array_to_png_bytes(arr: np.ndarray) -> bytes:
    """Convierte un array (H, W, 3) uint8 a bytes PNG en memoria."""
    buf = io.BytesIO()
    Image.fromarray(arr.astype(np.uint8), mode="RGB").save(buf, format="PNG")
    buf.seek(0)
    return buf.read()


async def _verificar_cancelacion(request=None):
    """Verifica si el cliente canceló la petición."""
    if request is not None and await request.is_disconnected():
        raise PipelineCanceladoError("El cliente canceló la petición")


async def _resolver_timestamp(
    pil_image: Image.Image,
    fecha_hora_archivo: datetime | None,
    etiqueta: str,
) -> datetime:
    """
    Define fecha/hora antes de persistir (local y URL).

    1. Detectar marco.
    2. Con marco → OCR (UTC en imagen) + offset UTC-3.
    3. Sin marco (o OCR fallido) → timestamp del nombre de archivo (sin offset).
    """
    tiene_marco = await asyncio.to_thread(detectar_marco, pil_image)

    if tiene_marco:
        fecha_ocr = await asyncio.to_thread(extract_timestamp, pil_image)
        if fecha_ocr is not None:
            logger.info(
                "[pre][%s] Timestamp via OCR (marco, UTC→local): %s",
                etiqueta,
                fecha_ocr,
            )
            return fecha_ocr
        logger.warning(
            "[pre][%s] Marco detectado pero OCR falló; usando nombre de archivo",
            etiqueta,
        )

    if fecha_hora_archivo is not None:
        logger.info(
            "[pre][%s] Timestamp via nombre de archivo (sin offset): %s",
            etiqueta,
            fecha_hora_archivo,
        )
        return fecha_hora_archivo

    raise ValueError(
        f"No se pudo determinar fecha/hora ({etiqueta}): "
        "sin marco legible por OCR y el nombre del archivo no incluye timestamp válido."
    )


def ajustar_fecha_a_descarga(fecha: datetime, ahora: datetime) -> datetime:
    """
    Corrige el DÍA leído por OCR cuando no coincide con el de la descarga.

    Solo para latest.gif, que muestra la imagen del momento. La hora del OCR se
    respeta; el día se toma de la última vez que el reloj marcó esa hora. Caso
    real: el 05/11/2026 el OCR leyó 08/11 durante todo el día (confunde 5 y 8).

    Args:
        fecha: fecha y hora leídas por OCR, en hora local.
        ahora: momento de la descarga, en hora local.
    """
    corregida = datetime.combine(ahora.date(), fecha.time())
    if corregida > ahora + TOLERANCIA_RELOJ:     # p. ej. 23:58 bajada a las 00:01
        corregida -= timedelta(days=1)
    if abs(ahora - corregida) > MAX_DIFERENCIA_DIA:
        return fecha     # no es solo el día (hora mal leída o radar detenido): no tocar
    if corregida != fecha:
        logger.warning("Fecha OCR corregida con la de descarga: %s → %s", fecha, corregida)
    return corregida


def calcular_hash_raw(raw_bytes: bytes) -> str:
    """MD5 de los bytes originales. Mismo hash = mismo archivo físico."""
    return hashlib.md5(raw_bytes).hexdigest()


async def _rechazar_si_contenido_duplicado(
    img_repo: ImagenRadarRepository,
    hash_raw: str,
    nombre: str,
    fecha_hora: datetime,
) -> None:
    """
    Cortafuegos: si ya existe una imagen con exactamente los mismos bytes,
    se rechaza aunque tenga otro nombre u otra hora. Pasa cuando la fuente
    guarda dos veces seguidas el mismo latest.gif (el radar no se actualizó).
    Se conserva la primera que entró; como los lotes se procesan ordenados,
    es la de hora más temprana.
    """
    existente = await img_repo.obtener_por_hash(hash_raw)
    if existente is not None:
        mensaje = (
            f"Duplicado de contenido: '{nombre}' timestamp={fecha_hora.strftime('%Y-%m-%d %H:%M:%S')} "
            f"es idéntico a imagen id={existente.id} "
            f"timestamp={existente.fecha_hora.strftime('%Y-%m-%d %H:%M:%S')} (md5={hash_raw[:10]})"
        )
        logger.warning(mensaje)
        raise DuplicadoError("duplicado_contenido", mensaje)


async def ejecutar_pipeline_local(
    file_path: Path,
    session: AsyncSession,
    request=None,
) -> ResultadoPipeline:
    """
    Ejecuta el pipeline completo para un archivo local (Ruta A).

    Timestamp: marco → OCR (UTC-3); sin marco → nombre del archivo (hora local).
    """
    img_repo = ImagenRadarRepository(session)
    paso_repo = ProcesamentoPasoRepository(session)
    metrica_repo = MetricaProcesamientoRepository(session)

    # ── Fase 1: Adquisición ───────────────────────────────────────────────────
    ingesta: IngestaResultado = await ingestar_local(file_path)
    await _verificar_cancelacion(request)

    fecha_hora_final = await _resolver_timestamp(
        ingesta.imagen_pil,
        ingesta.fecha_hora,
        "local",
    )

    # Verificar duplicado con el timestamp correcto
    imagen_existente = await img_repo.obtener_por_fecha_hora(fecha_hora_final, "local")
    if imagen_existente is not None:
        mensaje = (
            f"Duplicado: archivo '{file_path.name}' timestamp={fecha_hora_final.strftime('%Y-%m-%d %H:%M:%S')}; "
            f"ya existe imagen id={imagen_existente.id} origen=local "
            f"timestamp={imagen_existente.fecha_hora.strftime('%Y-%m-%d %H:%M:%S')}"
        )
        logger.warning("Duplicado detectado: %s local", fecha_hora_final)
        raise DuplicadoError("duplicado_hora", mensaje)

    hash_raw = calcular_hash_raw(ingesta.raw_bytes)
    await _rechazar_si_contenido_duplicado(img_repo, hash_raw, file_path.name, fecha_hora_final)

    imagen = await img_repo.crear(fecha_hora_final, "local", ingesta.raw_bytes, hash_raw=hash_raw)
    imagen_id = imagen.id
    await img_repo.actualizar_estado(imagen_id, "procesando")
    await _verificar_cancelacion(request)

    return await _ejecutar_fases_comunes(
        imagen_id=imagen_id,
        pil_image=ingesta.imagen_pil,
        raw_bytes=ingesta.raw_bytes,
        img_repo=img_repo,
        paso_repo=paso_repo,
        metrica_repo=metrica_repo,
        request=request,
    )


async def ejecutar_pipeline_url(
    session: AsyncSession,
    url: str | None = None,
    request=None,
) -> ResultadoPipeline:
    """
    Ejecuta el pipeline completo para la descarga desde URL DACC (Ruta B).

    Timestamp: marco → OCR (UTC-3); sin marco → nombre en la URL si aplica.

    Auditoría: cada llamada deja UNA fila en radar.intentos_descarga (fecha y
    hora del intento, positivo/negativo y motivo), con commit propio, aunque el
    intento se descarte. Ver _registrar_intento.
    """
    img_repo = ImagenRadarRepository(session)
    paso_repo = ProcesamentoPasoRepository(session)
    metrica_repo = MetricaProcesamientoRepository(session)

    from src.config import settings
    target_url = url or settings.radar_url

    # Auditoría: se registra SIEMPRE al salir (finally), con commit propio.
    fecha_intento = datetime.now(UTC).replace(tzinfo=None)
    etapa = "descarga"
    exitoso = False
    motivo: str | None = None
    archivo_rechazado: bytes | None = None

    try:
        ingesta = await ingestar_url(target_url)
        await _verificar_cancelacion(request)

        etapa = "ocr"
        try:
            fecha_hora_final = await _resolver_timestamp(
                ingesta.imagen_pil,
                ingesta.fecha_hora,
                "url",
            )
            if target_url == settings.radar_url:
                ahora = fecha_intento + timedelta(hours=settings.radar_timezone_offset_hours)
                fecha_hora_final = ajustar_fecha_a_descarga(fecha_hora_final, ahora)
        except Exception:
            archivo_rechazado = ingesta.raw_bytes
            raise

        etapa = "pipeline"
        imagen_existente = await img_repo.obtener_por_fecha_hora(fecha_hora_final, "url")
        if imagen_existente is not None:
            mensaje = (
                f"Duplicado: URL '{target_url}' timestamp={fecha_hora_final.strftime('%Y-%m-%d %H:%M:%S')}; "
                f"ya existe imagen id={imagen_existente.id} origen=url "
                f"timestamp={imagen_existente.fecha_hora.strftime('%Y-%m-%d %H:%M:%S')}"
            )
            logger.warning("Duplicado URL detectado: %s", fecha_hora_final)
            raise DuplicadoError("duplicado_hora", mensaje)

        hash_raw = calcular_hash_raw(ingesta.raw_bytes)
        await _rechazar_si_contenido_duplicado(img_repo, hash_raw, target_url, fecha_hora_final)

        imagen = await img_repo.crear(fecha_hora_final, "url", ingesta.raw_bytes, hash_raw=hash_raw)
        imagen_id = imagen.id
        await img_repo.actualizar_estado(imagen_id, "procesando")
        await _verificar_cancelacion(request)

        resultado = await _ejecutar_fases_comunes(
            imagen_id=imagen_id,
            pil_image=ingesta.imagen_pil,
            raw_bytes=ingesta.raw_bytes,
            img_repo=img_repo,
            paso_repo=paso_repo,
            metrica_repo=metrica_repo,
            request=request,
        )
        if resultado.exito:
            exitoso = True
        else:
            motivo = f"pipeline: {resultado.mensaje_error}"
        return resultado

    except DuplicadoError as exc:
        motivo = f"{exc.categoria}: {exc}"
        raise
    except DescargaIncompletaError as exc:
        motivo = f"descarga: {exc}"
        archivo_rechazado = exc.raw_bytes or None
        raise
    except PipelineCanceladoError as exc:
        motivo = f"cancelado: {exc}"
        raise
    except Exception as exc:
        motivo = f"{etapa}: {type(exc).__name__}: {exc}"
        raise
    finally:
        if not exitoso and motivo is None:
            motivo = "cancelado: proceso interrumpido"
        await _registrar_intento(target_url, exitoso, motivo, fecha_intento,
                                 archivo=archivo_rechazado)


async def reprocesar_imagen(imagen_id: int, session: AsyncSession) -> ResultadoPipeline:
    """
    Vuelve a correr las fases 2-7 sobre una imagen ya guardada, desde su raw_data.

    Conserva id, fecha_hora, origen y raw_data; reemplaza GeoTIFF, imágenes
    intermedias y métricas con el resultado del código actual. Sirve para
    regenerar el histórico cuando cambia el pipeline (p. ej. la corrección del
    export dBZ del 19/10/2026).

    Raises:
        ValueError: si la imagen no existe o no tiene raw_data.
    """
    img_repo = ImagenRadarRepository(session)
    paso_repo = ProcesamentoPasoRepository(session)
    metrica_repo = MetricaProcesamientoRepository(session)

    imagen = await img_repo.obtener_por_id(imagen_id)
    if imagen is None or not imagen.raw_data:
        raise ValueError(f"Imagen id={imagen_id} inexistente o sin raw_data")

    await metrica_repo.eliminar_por_imagen(imagen_id)
    await img_repo.actualizar_estado(imagen_id, "procesando")
    return await _ejecutar_fases_comunes(
        imagen_id=imagen_id,
        pil_image=Image.open(io.BytesIO(imagen.raw_data)),
        raw_bytes=imagen.raw_data,
        img_repo=img_repo,
        paso_repo=paso_repo,
        metrica_repo=metrica_repo,
    )


async def _ejecutar_fases_comunes(
    imagen_id: int,
    pil_image: Image.Image,
    raw_bytes: bytes,
    img_repo: ImagenRadarRepository,
    paso_repo: ProcesamentoPasoRepository,
    metrica_repo: MetricaProcesamientoRepository,
    request=None,
) -> ResultadoPipeline:
    """
    Fases 2-7 comunes a ambas rutas de ingesta.

    IMPORTANTE: Ahora la fase 6 (geolocalización) recibe dbz_map para generar
    un GeoTIFF con 1 banda dBZ en vez de 3 bandas RGB.
    """
    metricas = MetricasPipeline()
    cropped_png_bytes: bytes | None = None
    dbz_map: np.ndarray | None = None  # NUEVO: guardar para pasar a geolocalizar

    try:
        # ── Fase 2: Detección de marco ────────────────────────────────────────
        tiene_marco = await asyncio.to_thread(detectar_marco, pil_image)
        metricas.tiene_marco = tiene_marco
        logger.info("[img=%d] Fase 2 — tiene_marco=%s", imagen_id, tiene_marco)
        await paso_repo.registrar(imagen_id, "deteccion_marco")
        await _verificar_cancelacion(request)

        # ── Fase 3: Recorte condicional ───────────────────────────────────────
        if tiene_marco:
            cropped_arr = await asyncio.to_thread(crop_imagen, pil_image)
            current_image = Image.fromarray(cropped_arr.astype(np.uint8), mode="RGB")
            cropped_png_bytes = await asyncio.to_thread(_array_to_png_bytes, cropped_arr)
            logger.info("[img=%d] Fase 3 — crop aplicado: %s", imagen_id, cropped_arr.shape)
        else:
            current_image = pil_image
            logger.info("[img=%d] Fase 3 — sin marco, crop omitido", imagen_id)
        await paso_repo.registrar(imagen_id, "crop")
        await _verificar_cancelacion(request)

        # ── Fase 4: Limpieza ──────────────────────────────────────────────────
        clean_rgb, gap_mask, dbz_map = await asyncio.to_thread(clean_image, current_image)
        clean_png_bytes = await asyncio.to_thread(_array_to_png_bytes, clean_rgb)
        logger.info("[img=%d] Fase 4 — limpieza ok, storm_pixels=%d", imagen_id, int(np.count_nonzero(dbz_map)))
        await paso_repo.registrar(imagen_id, "limpieza")
        await _verificar_cancelacion(request)

        # ── Fase 5: Relleno ───────────────────────────────────────────────────
        filled_rgb = await asyncio.to_thread(fill_gaps, clean_rgb, gap_mask)
        filled_png_bytes = await asyncio.to_thread(_array_to_png_bytes, filled_rgb)
        # El GeoTIFF se arma con el dBZ POST-relleno: el relleno solo copia
        # colores de la escala, así que reclasificar da los mismos niveles más
        # los huecos cubiertos (líneas de límites, rótulos, marca de agua).
        dbz_relleno = await asyncio.to_thread(classify_array, filled_rgb)
        logger.info("[img=%d] Fase 5 — relleno ok", imagen_id)
        await paso_repo.registrar(imagen_id, "relleno")
        await _verificar_cancelacion(request)

        # ── Fase 6: Geolocalización ───────────────────────────────────────────
        # Se pasa el dBZ post-relleno para generar el GeoTIFF de 1 banda dBZ.
        # El GeoTIFF final tiene valores uint8: 0=NoData, 10-80=dBZ.
        geo = await asyncio.to_thread(geolocalizar, filled_rgb, dbz_relleno)
        metricas.geo = geo
        metricas.score_match = geo.score_match
        logger.info("[img=%d] Fase 6 — geo ok, estado=%s, variante=%s, corrimiento=%s, "
                    "score=%.4f, clutter_px=%d",
                    imagen_id, geo.estado_geo, geo.variante, geo.corrimiento_px,
                    geo.score_match,
                    int(np.count_nonzero(geo.clutter_mask)) if geo.clutter_mask is not None else 0)
        if geo.estado_geo == "legado_sin_calibrar":
            logger.warning("[img=%d] Geo por método legado (tamaño sin variante calibrada): "
                           "revisar antes de usar en Subsistema 2", imagen_id)
        await paso_repo.registrar(imagen_id, "geolocalizacion")
        await _verificar_cancelacion(request)

        # ── Calcular métricas de calidad (con clutter_mask de la geo) ─────────
        # Se calcula DESPUÉS de la geo para poder excluir ecos fijos del dbz_max.
        stats = _calcular_metricas(clean_rgb, filled_rgb, dbz_map, clutter_mask=geo.clutter_mask)
        metricas.pixeles_originales = stats["pixeles_originales"]
        metricas.pixeles_limpios = stats["pixeles_limpios"]
        metricas.pixeles_rellenados = stats["pixeles_rellenados"]
        metricas.pixeles_perdidos = stats["pixeles_perdidos"]
        metricas.error_relleno_pct = stats["error_relleno_pct"]
        metricas.dbz_max = stats["dbz_max"]
        logger.info("[img=%d] dbz_max (sin ecos fijos)=%.1f", imagen_id, metricas.dbz_max or 0)

        # ── Fase 7: Persistencia ──────────────────────────────────────────────
        await img_repo.actualizar_completado(
            imagen_id,
            geotiff_data=geo.geotiff_bytes,
            clean_data=clean_png_bytes,
            filled_data=filled_png_bytes,
            cropped_data=cropped_png_bytes,
            transform_affine=geo.transform_affine,
            crs=geo.crs_str,
            score_match=geo.score_match,
            tiene_marco=tiene_marco,
        )
        await metrica_repo.guardar(
            imagen_id=imagen_id,
            pixeles_originales=metricas.pixeles_originales,
            pixeles_limpios=metricas.pixeles_limpios,
            pixeles_rellenados=metricas.pixeles_rellenados,
            pixeles_perdidos=metricas.pixeles_perdidos,
            error_relleno_pct=metricas.error_relleno_pct,
            dbz_max=metricas.dbz_max,
        )
        logger.info("[img=%d] Fase 7 — persistido con éxito (GeoTIFF 1 banda dBZ)", imagen_id)

        return ResultadoPipeline(imagen_id=imagen_id, metricas=metricas, exito=True)

    except PipelineCanceladoError:
        logger.warning("[img=%d] Pipeline cancelado por el cliente", imagen_id)
        await img_repo.marcar_error(imagen_id)
        await paso_repo.registrar(
            imagen_id, "limpieza", exitoso=False, mensaje_error="Cancelado por el cliente"
        )
        raise

    except Exception as exc:
        logger.exception("[img=%d] Error en pipeline: %s", imagen_id, exc)
        await img_repo.marcar_error(imagen_id)
        await paso_repo.registrar(
            imagen_id, "limpieza", exitoso=False, mensaje_error=str(exc)[:500]
        )
        return ResultadoPipeline(
            imagen_id=imagen_id,
            metricas=metricas,
            exito=False,
            mensaje_error=str(exc),
        )
    
'''
este orquestador primero detecta el marco, luego recorta la imagen si es necesario, limpia la imagen, rellena los huecos, geolocaliza y finalmente persiste los resultados. Además, calcula métricas de calidad y maneja cancelaciones y errores durante el proceso.
pero detecta marco antes de hacer ocr no? porque si detecta marco y luego hace ocr, 
si el ocr falla, no recorta la imagen y sigue con el pipeline. entonces el ocr debería ir antes de recortar la imagen, 
pero efectivamente en este codigo se hace ocr antes de recortar la imagen, 
ya que el OCR se realiza en la función `_resolver_timestamp`, que se llama antes de ejecutar las fases comunes del pipeline. 
Esto asegura que si hay un marco presente, se intente extraer el timestamp mediante OCR antes de decidir si se recorta la imagen o no. 
Si el OCR falla, se utiliza el timestamp del nombre del archivo como respaldo.

en cuanto a si detecta primero el marco antes de hacer OCR, sí, el flujo es: primero se detecta si hay un marco en la imagen (`detectar_marco`), 
y si hay un marco, se intenta extraer el timestamp mediante OCR (`extract_timestamp`). 
Si no hay marco o el OCR falla, se recurre al timestamp del nombre del archivo.
así 
'''
'''
la manera en que orquestador.py controla limpiar.py y rellenar.py es mediante llamadas a funciones asíncronas que ejecutan las fases del pipeline en orden.
1. Primero, se llama a la función `clean_image` de limpiar.py para limpiar la imagen, eliminando ruido y preparando la imagen para el siguiente paso.
2. Luego, se llama a la función `fill_gaps` de rellena.py para rellenar los huecos en la imagen limpia, asegurando que la imagen final esté completa y lista para la geolocalización. 
un algoritmo en pseudocódigo de cómo orquestador.py controla limpiar.py y rellenar.py, detallado, sería:
FUNCION ejecutar_pipeline(imagen):
    // Fase 4: Limpieza
    clean_rgb, gap_mask, dbz_map ← clean_image(imagen)
    // Fase 5: Relleno
    filled_rgb ← fill_gaps(clean_rgb, gap_mask)
    // Continuar con las siguientes fases del pipeline
FIN FUNCION

'''