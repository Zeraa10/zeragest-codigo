-- 2026-10-01 — Medio de pago acordado en el pedido.
--
-- Cómo dijo el cliente que va a pagar el pedido (lo llena el bot de WhatsApp
-- o quien toma el pedido a mano). NO es el pago real: los pagos siguen en la
-- tabla `pago` con su propio metodo_pago_id.
--
-- Columna NULL: los pedidos existentes quedan sin medio de pago y no se
-- bloquea la tabla de forma apreciable. Idempotente (se puede correr dos veces).
-- Reversión: ALTER TABLE pedido DROP COLUMN metodo_pago_id;

BEGIN;

ALTER TABLE pedido
    ADD COLUMN IF NOT EXISTS metodo_pago_id INT
        REFERENCES metodo_pago(id) ON DELETE RESTRICT;

CREATE INDEX IF NOT EXISTS idx_pedido_metodo_pago ON pedido(metodo_pago_id);

COMMIT;
