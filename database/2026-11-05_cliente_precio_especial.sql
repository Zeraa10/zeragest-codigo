-- 2026-11-05 — El precio acordado queda como precio especial opcional.
--
-- El acuerdo general es un descuento (tiene_acuerdo). precio_menu_acordado vuelve a
-- usarse, pero solo para quien paga MENOS que el descuento general, y queda fijo
-- aunque suba el menú.
--
-- Quien tiene exactamente $12.000 solo tenía el acuerdo general (menú de $14.000
-- menos $2.000): se le vacía el campo para que su precio siga subiendo con el menú.
-- Cualquier otro valor se conserva como precio especial.
--
-- ORDEN: después de 2026-11-05_cliente_tiene_acuerdo.sql y ANTES de arrancar el
-- código nuevo.
--
-- CORRERLO UNA SOLA VEZ: si más adelante se le pone $12.000 a alguien como precio
-- especial, correrlo otra vez se lo borraría.
-- Reversión: UPDATE cliente SET precio_menu_acordado = 12000
--            WHERE tiene_acuerdo AND precio_menu_acordado IS NULL;

BEGIN;

UPDATE cliente
SET precio_menu_acordado = NULL
WHERE tiene_acuerdo
  AND precio_menu_acordado = 12000;

COMMIT;
