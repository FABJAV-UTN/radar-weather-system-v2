-- corregir_fechas_ocr.sql — Corrige el DÍA de las imágenes que el OCR leyó mal (5 ↔ 8).
--
-- Solo toca imágenes bajadas por el scheduler cuya hora, puesta en el día de la
-- descarga, queda a menos de 2 horas de ella. No toca las que tienen mal la hora
-- ni las que caerían en un lugar ya ocupado. No reprocesa nada: cambia fecha_hora.
-- Las fechas anteriores quedan en radar.respaldo_fechas_ocr.
--
-- El archivo NO cierra la transacción a propósito. Desde la raíz del repo:
--   Prueba (no deja cambios):
--     (cat scripts/corregir_fechas_ocr.sql; echo 'ROLLBACK;') | docker compose exec -T db psql -U radar -d radar_db
--   En serio:
--     (cat scripts/corregir_fechas_ocr.sql; echo 'COMMIT;')   | docker compose exec -T db psql -U radar -d radar_db
--   Volver atrás:
--     UPDATE radar.imagenes_radar i SET fecha_hora = r.antes
--     FROM radar.respaldo_fechas_ocr r WHERE i.id = r.id;

\set ON_ERROR_STOP on
BEGIN;
CREATE TABLE radar.respaldo_fechas_ocr AS
WITH x AS (
  SELECT id, fecha_hora AS antes, created_at - interval '3 hours' AS bajada,
         (created_at - interval '3 hours')::date + fecha_hora::time AS c
  FROM radar.imagenes_radar
  WHERE origen = 'url' AND fecha_hora >= '2026-10-13'
), y AS (
  SELECT id, antes, bajada, CASE WHEN c > bajada + interval '10 minutes'
         THEN c - interval '1 day' ELSE c END AS despues FROM x
), z AS (
  SELECT y.*, count(*) OVER (PARTITION BY despues) AS repetidas
  FROM y WHERE despues <> antes AND bajada - despues <= interval '2 hours'
)
SELECT id, antes, despues FROM z
WHERE repetidas = 1
  AND NOT EXISTS (SELECT 1 FROM radar.imagenes_radar o
                  WHERE o.origen = 'url' AND o.id <> z.id AND o.fecha_hora = z.despues);
UPDATE radar.imagenes_radar i SET fecha_hora = r.despues
FROM radar.respaldo_fechas_ocr r WHERE i.id = r.id;
SELECT antes::date AS dia_guardado, despues::date AS dia_corregido, count(*) AS imagenes
FROM radar.respaldo_fechas_ocr GROUP BY 1, 2 ORDER BY 2, 1;
