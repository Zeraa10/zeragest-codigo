-- 2026-11-06 — Gastos repartidos entre varios días y origen de la plata.
--
-- origen:        de dónde salió la plata. «utilidad» (por defecto) se paga por
--                fuera de la caja; «base» sale del efectivo de la caja.
-- cubre_desde/cubre_hasta: si tienen valor, la compra se reparte entre esos días.
-- gasto_porcion: lo que le toca a cada día de una compra repartida. La compra
--                sigue siendo una sola fila en `gasto`.
-- vista_gasto_por_dia: el gasto de cada día (los diarios completos y las
--                porciones). Es la fuente de cierres y reportes, para no contar
--                una compra repartida dos veces.
--
-- Los gastos que ya existen quedan como diarios y de «utilidad». Idempotente.
--
-- Ejecutar con el MISMO usuario que usa la aplicación: es quien queda como dueño
-- de la tabla y la vista nuevas.
-- ORDEN: aplicar ANTES de desplegar el código que lo usa; si no, gastos, cierre
-- de caja y reportes fallan con «no existe la columna origen».
-- Reversión:
--   DROP VIEW vista_gasto_por_dia; DROP TABLE gasto_porcion;
--   ALTER TABLE gasto DROP COLUMN origen, DROP COLUMN cubre_desde, DROP COLUMN cubre_hasta;

BEGIN;

ALTER TABLE gasto
    ADD COLUMN IF NOT EXISTS origen VARCHAR(20) NOT NULL DEFAULT 'utilidad',
    ADD COLUMN IF NOT EXISTS cubre_desde DATE,
    ADD COLUMN IF NOT EXISTS cubre_hasta DATE;

ALTER TABLE gasto DROP CONSTRAINT IF EXISTS gasto_origen_valido;
ALTER TABLE gasto
    ADD CONSTRAINT gasto_origen_valido CHECK (origen IN ('utilidad', 'base'));

ALTER TABLE gasto DROP CONSTRAINT IF EXISTS gasto_rango_valido;
ALTER TABLE gasto
    ADD CONSTRAINT gasto_rango_valido CHECK (
        (cubre_desde IS NULL AND cubre_hasta IS NULL)
        OR (cubre_desde IS NOT NULL AND cubre_hasta IS NOT NULL AND cubre_hasta >= cubre_desde)
    );

CREATE TABLE IF NOT EXISTS gasto_porcion (
    id BIGSERIAL PRIMARY KEY,
    gasto_id INT NOT NULL REFERENCES gasto(id) ON DELETE CASCADE,
    fecha DATE NOT NULL,
    valor NUMERIC(12,2) NOT NULL CHECK (valor > 0),
    CONSTRAINT gasto_porcion_una_por_dia UNIQUE (gasto_id, fecha)
);

CREATE INDEX IF NOT EXISTS idx_gasto_porcion_fecha ON gasto_porcion(fecha);

CREATE OR REPLACE VIEW vista_gasto_por_dia AS
SELECT 'g' || g.id AS id,
       g.id AS gasto_id,
       g.fecha::date AS dia,
       g.valor,
       g.categoria_gasto_id,
       g.negocio,
       g.metodo_pago_id,
       g.origen
FROM gasto g
WHERE g.cubre_desde IS NULL
UNION ALL
SELECT 'p' || p.id,
       g.id,
       p.fecha,
       p.valor,
       g.categoria_gasto_id,
       g.negocio,
       g.metodo_pago_id,
       g.origen
FROM gasto_porcion p
JOIN gasto g ON g.id = p.gasto_id;

COMMIT;
