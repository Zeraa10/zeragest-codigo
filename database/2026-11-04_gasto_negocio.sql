-- 2026-11-04 — A qué negocio pertenece cada gasto.
--
-- Las comidas rápidas de viernes a domingo y festivos llevan cuentas aparte:
-- cada gasto dice si es del restaurante o de comidas rápidas. Los gastos que ya
-- existen quedan del restaurante. Idempotente (se puede correr dos veces).
--
-- ORDEN: aplicar ANTES de desplegar el código que lo usa; si no, la lista de
-- gastos, el cierre de caja y los reportes fallan con «no existe la columna negocio».
-- Reversión: ALTER TABLE gasto DROP COLUMN negocio;

BEGIN;

ALTER TABLE gasto
    ADD COLUMN IF NOT EXISTS negocio VARCHAR(20) NOT NULL DEFAULT 'restaurante';

ALTER TABLE gasto DROP CONSTRAINT IF EXISTS gasto_negocio_valido;
ALTER TABLE gasto
    ADD CONSTRAINT gasto_negocio_valido CHECK (negocio IN ('restaurante', 'rapidas'));

COMMIT;
