-- =========================================================
-- ZeraGest - PostgreSQL (script final v3 unificado)
-- 13 entidades + 4 vistas + restricciones completas
-- =========================================================

BEGIN;

CREATE TABLE usuario (
    id SERIAL PRIMARY KEY,
    nombre VARCHAR(120) NOT NULL,
    correo VARCHAR(150) NOT NULL UNIQUE,
    contrasena_hash VARCHAR(255) NOT NULL,
    rol VARCHAR(30) NOT NULL CHECK (rol IN ('administrador','encargado_pedidos','cocinero')),
    estado VARCHAR(20) NOT NULL DEFAULT 'activo' CHECK (estado IN ('activo','inactivo')),
    fecha_creacion TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE cliente (
    id SERIAL PRIMARY KEY,
    nombre_o_referencia VARCHAR(150) NOT NULL,
    telefono VARCHAR(30),
    cuenta_acumulada_activa BOOLEAN NOT NULL DEFAULT FALSE,
    saldo_pendiente NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (saldo_pendiente >= 0),
    fecha_registro TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    estado VARCHAR(20) NOT NULL DEFAULT 'activo' CHECK (estado IN ('activo','inactivo')),
    observaciones TEXT
);

CREATE TABLE categoria (
    id SERIAL PRIMARY KEY,
    nombre VARCHAR(80) NOT NULL UNIQUE,
    descripcion TEXT,
    estado VARCHAR(20) NOT NULL DEFAULT 'activa' CHECK (estado IN ('activa','inactiva'))
);

CREATE TABLE producto (
    id SERIAL PRIMARY KEY,
    categoria_id INT NOT NULL REFERENCES categoria(id) ON DELETE RESTRICT,
    nombre VARCHAR(120) NOT NULL,
    precio NUMERIC(10,2) NOT NULL CHECK (precio >= 0),
    disponible BOOLEAN NOT NULL DEFAULT TRUE,
    estado VARCHAR(20) NOT NULL DEFAULT 'activo' CHECK (estado IN ('activo','inactivo')),
    descripcion TEXT,
    fecha_creacion TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE pedido (
    id SERIAL PRIMARY KEY,
    cliente_id INT NOT NULL REFERENCES cliente(id) ON DELETE RESTRICT,
    usuario_id INT REFERENCES usuario(id) ON DELETE SET NULL,
    fecha TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    estado VARCHAR(30) NOT NULL DEFAULT 'recibido'
        CHECK (estado IN ('recibido','en_preparacion','listo','entregado','cancelado')),
    total NUMERIC(12,2) NOT NULL DEFAULT 0 CHECK (total >= 0),
    observaciones TEXT,
    origen VARCHAR(20) NOT NULL DEFAULT 'presencial'
        CHECK (origen IN ('whatsapp','presencial'))
);

CREATE TABLE detalle_pedido (
    id SERIAL PRIMARY KEY,
    pedido_id INT NOT NULL REFERENCES pedido(id) ON DELETE CASCADE,
    producto_id INT NOT NULL REFERENCES producto(id) ON DELETE RESTRICT,
    cantidad INT NOT NULL CHECK (cantidad > 0),
    precio_unitario NUMERIC(10,2) NOT NULL CHECK (precio_unitario >= 0),
    subtotal NUMERIC(12,2) NOT NULL CHECK (subtotal >= 0),
    observaciones TEXT
);

CREATE TABLE metodo_pago (
    id SERIAL PRIMARY KEY,
    nombre VARCHAR(50) NOT NULL UNIQUE,
    estado VARCHAR(20) NOT NULL DEFAULT 'activo' CHECK (estado IN ('activo','inactivo'))
);

CREATE TABLE pago (
    id SERIAL PRIMARY KEY,
    pedido_id INT REFERENCES pedido(id) ON DELETE SET NULL,
    cliente_id INT NOT NULL REFERENCES cliente(id) ON DELETE RESTRICT,
    metodo_pago_id INT NOT NULL REFERENCES metodo_pago(id) ON DELETE RESTRICT,
    valor NUMERIC(12,2) NOT NULL CHECK (valor > 0),
    fecha TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    tipo VARCHAR(30) NOT NULL CHECK (tipo IN ('pago_pedido','abono_cuenta')),
    observaciones TEXT,
    CONSTRAINT chk_pago_tipo_pedido CHECK (
        (tipo = 'pago_pedido'  AND pedido_id IS NOT NULL) OR
        (tipo = 'abono_cuenta' AND pedido_id IS NULL)
    )
);

CREATE TABLE movimiento_cuenta (
    id SERIAL PRIMARY KEY,
    cliente_id INT NOT NULL REFERENCES cliente(id) ON DELETE RESTRICT,
    pedido_id INT REFERENCES pedido(id) ON DELETE SET NULL,
    pago_id INT REFERENCES pago(id) ON DELETE SET NULL,
    tipo_movimiento VARCHAR(20) NOT NULL CHECK (tipo_movimiento IN ('cargo','abono')),
    valor NUMERIC(12,2) NOT NULL CHECK (valor > 0),
    fecha TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    saldo_resultante NUMERIC(12,2) NOT NULL CHECK (saldo_resultante >= 0),
    observaciones TEXT
);

CREATE TABLE categoria_gasto (
    id SERIAL PRIMARY KEY,
    nombre VARCHAR(80) NOT NULL UNIQUE,
    descripcion TEXT
);

CREATE TABLE gasto (
    id SERIAL PRIMARY KEY,
    categoria_gasto_id INT NOT NULL REFERENCES categoria_gasto(id) ON DELETE RESTRICT,
    usuario_id INT REFERENCES usuario(id) ON DELETE SET NULL,
    concepto VARCHAR(150) NOT NULL,
    valor NUMERIC(12,2) NOT NULL CHECK (valor > 0),
    fecha TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    observaciones TEXT
);

CREATE TABLE mensaje_whatsapp (
    id SERIAL PRIMARY KEY,
    cliente_id INT REFERENCES cliente(id) ON DELETE SET NULL,
    numero_telefono VARCHAR(30) NOT NULL,
    mensaje TEXT NOT NULL,
    fecha TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    tipo VARCHAR(20) NOT NULL CHECK (tipo IN ('entrante','saliente','automatico')),
    estado_atencion VARCHAR(20) NOT NULL DEFAULT 'pendiente'
        CHECK (estado_atencion IN ('pendiente','atendido','error')),
    pedido_id INT REFERENCES pedido(id) ON DELETE SET NULL
);

CREATE TABLE notificacion (
    id SERIAL PRIMARY KEY,
    usuario_id INT REFERENCES usuario(id) ON DELETE SET NULL,
    pedido_id INT REFERENCES pedido(id) ON DELETE SET NULL,
    mensaje VARCHAR(255) NOT NULL,
    tipo VARCHAR(30) NOT NULL
        CHECK (tipo IN ('nuevo_pedido','cambio_estado','saldo_pendiente','otro')),
    fecha TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    leida BOOLEAN NOT NULL DEFAULT FALSE
);

-- =========================================================
-- INDICES
-- =========================================================

CREATE INDEX idx_pedido_cliente ON pedido(cliente_id);
CREATE INDEX idx_pedido_usuario ON pedido(usuario_id);
CREATE INDEX idx_pedido_estado ON pedido(estado);
CREATE INDEX idx_pedido_fecha ON pedido(fecha);
CREATE INDEX idx_pedido_origen ON pedido(origen);

CREATE INDEX idx_detalle_pedido_pedido ON detalle_pedido(pedido_id);
CREATE INDEX idx_detalle_pedido_producto ON detalle_pedido(producto_id);
-- Se permiten varias líneas del mismo producto en un pedido
-- cuando tienen precio_unitario u observaciones diferentes.
-- Django agrupa únicamente líneas idénticas:
-- mismo pedido + producto + precio_unitario + observaciones.

CREATE INDEX idx_pago_cliente ON pago(cliente_id);
CREATE INDEX idx_pago_pedido ON pago(pedido_id);
CREATE INDEX idx_pago_metodo ON pago(metodo_pago_id);
CREATE INDEX idx_pago_fecha ON pago(fecha);

CREATE INDEX idx_movimiento_cuenta_cliente ON movimiento_cuenta(cliente_id);
CREATE INDEX idx_movimiento_cuenta_pedido ON movimiento_cuenta(pedido_id);
CREATE INDEX idx_movimiento_cuenta_pago ON movimiento_cuenta(pago_id);
CREATE INDEX idx_movimiento_cuenta_fecha ON movimiento_cuenta(fecha);

CREATE INDEX idx_gasto_categoria ON gasto(categoria_gasto_id);
CREATE INDEX idx_gasto_usuario ON gasto(usuario_id);
CREATE INDEX idx_gasto_fecha ON gasto(fecha);

CREATE INDEX idx_mensaje_whatsapp_cliente ON mensaje_whatsapp(cliente_id);
CREATE INDEX idx_mensaje_whatsapp_pedido ON mensaje_whatsapp(pedido_id);
CREATE INDEX idx_mensaje_whatsapp_fecha ON mensaje_whatsapp(fecha);

CREATE INDEX idx_notificacion_usuario ON notificacion(usuario_id);
CREATE INDEX idx_notificacion_pedido ON notificacion(pedido_id);
CREATE INDEX idx_notificacion_fecha ON notificacion(fecha);
CREATE INDEX idx_notificacion_no_leida ON notificacion(usuario_id, leida) WHERE leida = FALSE;

-- =========================================================
-- CATALOGOS INICIALES
-- =========================================================

INSERT INTO metodo_pago (nombre) VALUES
('Efectivo'), ('Nequi'), ('Daviplata'), ('Transferencia'), ('Otro');

INSERT INTO categoria (nombre) VALUES
('Desayunos'), ('Almuerzos'), ('Comidas rápidas'), ('Postres'), ('Otros');

INSERT INTO categoria_gasto (nombre) VALUES
('Insumos'), ('Servicios'), ('Arriendo'), ('Mantenimiento'), ('Transporte'), ('Otros');

-- =========================================================
-- VISTAS DE REPORTE (4 vistas completas)
-- =========================================================

CREATE VIEW vista_ventas_pedidos AS
SELECT p.id AS pedido_id, p.fecha, p.cliente_id,
       c.nombre_o_referencia AS cliente, p.estado, p.origen, p.total
FROM pedido p
JOIN cliente c ON c.id = p.cliente_id
WHERE p.estado = 'entregado';

CREATE VIEW vista_ingresos_metodo_pago AS
SELECT mp.id AS metodo_pago_id, mp.nombre AS metodo_pago,
       COUNT(pa.id) AS cantidad_pagos,
       COALESCE(SUM(pa.valor),0) AS total_ingresos
FROM metodo_pago mp
LEFT JOIN pago pa ON pa.metodo_pago_id = mp.id
GROUP BY mp.id, mp.nombre;

CREATE VIEW vista_clientes_saldo_pendiente AS
SELECT id AS cliente_id, nombre_o_referencia, telefono,
       saldo_pendiente, cuenta_acumulada_activa
FROM cliente
WHERE saldo_pendiente > 0 AND estado = 'activo';

CREATE VIEW vista_gastos_por_categoria AS
SELECT cg.id AS categoria_gasto_id, cg.nombre AS categoria_gasto,
       COUNT(g.id) AS cantidad_gastos,
       COALESCE(SUM(g.valor), 0) AS total_gastos
FROM categoria_gasto cg
LEFT JOIN gasto g ON g.categoria_gasto_id = cg.id
GROUP BY cg.id, cg.nombre;

COMMIT;

-- =========================================================
-- NOTAS FINALES:
-- 1. Django debe guardar contrasena_hash usando su sistema de hashing.
-- 2. No borrar fisicamente usuarios/clientes/productos con historial; usar estado.
-- 3. pedido.total debe coincidir con SUM(detalle_pedido.subtotal); validar desde Django.
-- 4. cliente.saldo_pendiente es el saldo actual; movimiento_cuenta conserva el historial.
-- 5. Los reportes se generan mediante las 4 vistas; no se necesita tabla REPORTE.
-- 6. chk_pago_tipo_pedido garantiza coherencia entre tipo de pago y pedido_id.
-- =========================================================
