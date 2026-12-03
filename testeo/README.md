# Testeo de ZeraGest

Pruebas para revisar cómo va la app completa. Hay dos niveles:

| Qué | Comando (con el venv activo, desde `C:\zeragest`) | Base de datos |
|---|---|---|
| Pruebas unitarias de todas las apps (420) | `python manage.py test apps.clientes.tests apps.gastos.tests apps.legal.tests apps.notificaciones.tests apps.pagos.tests apps.pedidos.tests apps.preferencias.tests apps.productos.tests apps.reportes.tests apps.usuarios.tests apps.whatsapp.tests apps.whatsapp_bot.tests` | BD temporal de pruebas (se crea y se destruye sola) |
| Solo las del bot de WhatsApp | `python manage.py test apps.whatsapp_bot.tests` | BD temporal de pruebas |
| Prueba de sistema de toda la app | `python testeo/sistema.py` | BD de **desarrollo**; borra lo que crea al terminar |
| Ver cuántas filas tiene cada tabla | `python testeo/inventario.py` | Solo lectura |

> `python manage.py test` sin nada más corre **0 pruebas**: `apps/` no es un paquete
> (no tiene `__init__.py`) y el descubrimiento automático no entra. Hay que indicar el
> módulo, como en la tabla.

## `sistema.py`: la prueba de sistema

Recorre la app como lo haría una persona, por HTTP con el `Client` de Django, y
comprueba las reglas de negocio con los servicios:

1. **Autenticación y permisos**: login/logout, clave incorrecta, usuario inactivo, alta,
   edición y cambio de clave de usuarios, validadores de contraseña, y una matriz de 51
   combinaciones rol × pantalla (admin / encargado / cocinero).
2. **Productos y categorías**: crear, editar precio, disponibilidad, desactivar (solo admin)
   y reactivar.
3. **Clientes**: con y sin cuenta acumulada, editar, desactivar (solo admin).
4. **Pedidos**: alta por formset, agrupación de líneas, `subtotal = cantidad × precio`,
   `total = Σ subtotales`, estados en orden (sin saltos), protección contra redirecciones a
   sitios externos (`next`), cancelación (solo admin) y rechazo de productos no vendibles o
   clientes inactivos.
5. **Pagos**: pago parcial, sobrepago rechazado, faltante a cuenta, abono (sin pedido), abono
   mayor al saldo rechazado, reverso al cancelar, e invariante
   `saldo = Σcargos − Σabonos = último saldo_resultante`.
6. **Gastos**: registrar, fecha pasada, fecha futura y valor 0 rechazados, edición (solo admin).
7. **Notificaciones**: destinatarios, campana, marcar leída/todas, no tocar las de otro usuario.
8. **Reportes**: los totales del día suben exactamente lo que se registró, cartera (vista
   PostgreSQL), top productos y Excel (.xlsx válido, 7 hojas).
9. **Preferencias**: idioma inglés, tema y restablecer.
10. **WhatsApp**: franja y menú de hoy (validación al publicar, precio único con Productos),
    webhook firmado (firma inválida → 403, duplicados, bot apagado → 404), bot (saludo, menú,
    pedido con IA simulada → apartamento → confirmación → pedido real, pago reportado →
    verificación, traspaso a humano), panel de conversaciones y cola de envíos.
11. **Auditoría de 41 rutas**: ninguna pantalla con error 500.
12. **Interfaz por rol**: el cocinero no ve enlaces que le darían 403, «Cancelar pedido» solo
    para el admin, páginas 403/404 propias y dinero formateado en las notificaciones.
13. **Operación diaria**: pantalla de cocina (tablero, parcial auto-actualizable, avanzar),
    cierre de caja (efectivo, ingresos y por cobrar cuadran con los pagos), cliente rápido
    desde «Nuevo pedido», Excel de clientes/pagos/gastos y recordatorio de saldos por
    WhatsApp (encola al número correcto y no repite antes de los días mínimos).

### Seguridad de los datos

- Todo lo que crea lleva el prefijo `ZZTEST`.
- Antes de empezar toma una "foto" de la BD: el id máximo de cada tabla y una huella md5 de
  las filas que ya existían.
- Al final (bloque `finally`, aunque algo falle) borra todo lo creado después de esa foto, en
  orden de claves foráneas, y comprueba que:
  - el número de filas de **todas** las tablas es igual al de antes, y
  - la huella de las filas previas no cambió (no se modificó nada real).
- No sale nada a internet: el envío por WAHA y la IA se sustituyen por funciones falsas.
- Si hay eventos o envíos de WhatsApp reales pendientes, no se ejecuta.
- Efecto que no se puede evitar: los contadores de id (secuencias) de PostgreSQL avanzan.

### Resultado de la última corrida (29 sep 2026)

**Todas las verificaciones OK** · 158/158 pruebas unitarias del bot OK · BD igual que antes.

La primera corrida encontró tres hallazgos, ya corregidos y convertidos en verificaciones:

1. **Reactivar un producto no lo volvía a dejar disponible.** Ahora `reactivar_producto`
   también enciende `disponible`, y el producto vuelve a aparecer en "Nuevo pedido".
2. **Un pedido nuevo no avisaba al cocinero.** `ROLES_NUEVO_PEDIDO` ahora incluye al cocinero.
3. **El bot respondía con el menú a mensajes que eran pedidos** ("quiero 2 almuerzos"). Ahora,
   con la IA encendida, un mensaje de "menú" que trae una cantidad
   (`intenciones.menciona_cantidad`) lo interpreta primero la IA. Si la IA no ve un pedido ni un
   pago, o falla, se responde el menú como antes. Sin IA, nada cambia.
