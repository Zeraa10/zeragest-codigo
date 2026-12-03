-- 2026-11-05 — El acuerdo pasa de un precio por cliente a un descuento general.
--
-- Antes cada cliente guardaba su precio (precio_menu_acordado = 12000) y había
-- que cambiarlo a mano cuando subía el menú. Ahora solo se guarda SI tiene
-- acuerdo; el descuento es uno solo (DESCUENTO_ACUERDO en apps/pedidos/services.py)
-- y se resta del precio de Productos, así que sube solo con el menú.
--
-- Quien tenía un precio acordado queda con acuerdo. La columna vieja NO se borra:
-- deja de usarse y conserva el dato anterior.
--
-- Solo actúa si la columna aún no existe: correrlo otra vez no vuelve a marcar a
-- un cliente al que después se le quitó el acuerdo.
--
-- ORDEN: aplicar ANTES de desplegar el código que lo usa; si no, las pantallas
-- de clientes y pedidos fallan con «no existe la columna tiene_acuerdo».
-- Reversión: ALTER TABLE cliente DROP COLUMN tiene_acuerdo;

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'cliente'
          AND column_name = 'tiene_acuerdo'
    ) THEN
        ALTER TABLE cliente ADD COLUMN tiene_acuerdo BOOLEAN NOT NULL DEFAULT FALSE;
        UPDATE cliente SET tiene_acuerdo = TRUE WHERE precio_menu_acordado IS NOT NULL;
    END IF;
END $$;

COMMIT;
