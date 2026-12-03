-- 2026-11-04 — Precio acordado de menú por cliente.
--
-- Algunos apartamentos con cuenta acumulada tienen un acuerdo: sus menús
-- numerados (Menú 1, Menú 2…) valen menos que el precio normal. Especiales,
-- comidas rápidas, desayunos, adicionales y «Sopa sola» siguen a su precio.
--
-- Columna NULL: los clientes existentes quedan sin acuerdo (precio normal) y
-- no se bloquea la tabla de forma apreciable. Idempotente (se puede correr dos
-- veces).
--
-- ORDEN: aplicar ANTES de desplegar el código que lo usa; si no, las pantallas
-- de clientes y pedidos fallan con «no existe la columna precio_menu_acordado».
-- Reversión: ALTER TABLE cliente DROP COLUMN precio_menu_acordado;

BEGIN;

ALTER TABLE cliente
    ADD COLUMN IF NOT EXISTS precio_menu_acordado NUMERIC(12,2)
        CHECK (precio_menu_acordado IS NULL OR precio_menu_acordado > 0);

COMMIT;
