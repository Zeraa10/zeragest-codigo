-- 2026-11-03 — Medio de pago con que se pagó cada gasto.
--
-- Para el cierre de caja: los gastos en efectivo se restan de la caja y los
-- pagados por Nequi/Daviplata/transferencia se restan de ese medio, así se
-- sabe cuánto debe quedar en cada uno.
--
-- Columna NULL: los gastos existentes quedan «sin medio de pago» (no se
-- adivina) y no se bloquea la tabla de forma apreciable. Los gastos nuevos
-- siempre lo traen (lo exige el formulario). Idempotente (se puede correr
-- dos veces).
--
-- ORDEN: aplicar ANTES de desplegar el código que lo usa; si no, la lista de
-- gastos y el cierre de caja fallan con «no existe la columna metodo_pago_id».
-- Reversión: ALTER TABLE gasto DROP COLUMN metodo_pago_id;

BEGIN;

ALTER TABLE gasto
    ADD COLUMN IF NOT EXISTS metodo_pago_id INT
        REFERENCES metodo_pago(id) ON DELETE RESTRICT;

CREATE INDEX IF NOT EXISTS idx_gasto_metodo_pago ON gasto(metodo_pago_id);

COMMIT;
