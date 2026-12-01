-- ==================================================
-- SENTIR - Servicio de Alertas
-- Alertas no guarda eventos: los reparte al instante a los operadores
-- conectados. Lo único que guarda son los celulares registrados para
-- recibir notificaciones push (token de Firebase Cloud Messaging).
-- Se puede ejecutar varias veces sin romper nada.
-- ==================================================

CREATE SCHEMA IF NOT EXISTS alertas;

CREATE TABLE IF NOT EXISTS alertas.dispositivos (
    token_fcm       TEXT PRIMARY KEY CHECK (length(token_fcm) BETWEEN 20 AND 4096),
    operador_id     UUID NOT NULL,
    plataforma      TEXT NOT NULL DEFAULT 'android' CHECK (plataforma IN ('android')),
    registrado_en   TIMESTAMPTZ NOT NULL DEFAULT now(),
    actualizado_en  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_dispositivos_operador ON alertas.dispositivos (operador_id);

ALTER TABLE alertas.dispositivos ENABLE ROW LEVEL SECURITY;
