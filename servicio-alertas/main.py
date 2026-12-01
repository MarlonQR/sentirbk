import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Annotated, Literal

import jwt
from fastapi import BackgroundTasks, Depends, FastAPI, Path, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

import push
from con_db import transaccion
from seguridad import (
    ALGORITMO, ErrorApi, Usuario, clave_servicio, fecha_iso, llave_jwt, registrar_manejadores, requiere_rol,
)


app = FastAPI(
    title="SENTIR - Servicio de Alertas",
    description=(
        "Avisos en tiempo real a los operadores conectados por WebSocket, y notificaciones push "
        "con Firebase Cloud Messaging para quien tiene la app cerrada.\n\n"
        "Alertas no guarda eventos: los reparte al instante. Una app que estuvo desconectada "
        "recupera la lista completa con `GET /v1/solicitudes` en Asistencia al reconectarse.\n\n"
        "Se despliega en Render, porque Vercel no mantiene conexiones WebSocket abiertas."
    ),
    version="0.2.0",
    openapi_tags=[
        {"name": "Servicio", "description": "Verificación de que el servicio responde."},
        {"name": "Dispositivos", "description": "Registro del celular del operador para notificaciones push."},
        {"name": "Interno", "description": "Publicación de eventos. Solo Asistencia y Recursos, con X-Clave-Servicio."},
    ],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)
registrar_manejadores(app)


# ==================================================
# Reglas
# ==================================================

NOMBRES = ("solicitud.creada", "solicitud.estado_cambiado", "solicitud.severidad_cambiada",
           "apoyo.solicitado", "apoyo.actualizado")
SEGUNDOS_PARA_AUTENTICAR = 5
CIERRE_NO_AUTENTICADO = 4401
CIERRE_ROL_NO_PERMITIDO = 4403
SEVERIDADES_CON_PUSH = ("critico", "alto")
NOMBRE_SEVERIDAD = {"critico": "crítica", "alto": "alta", "medio": "media", "bajo": "baja"}


# ==================================================
# Conexiones abiertas (en memoria: Render corre un solo proceso)
# ==================================================

conexiones: dict = {}   # WebSocket -> Usuario


async def repartir(sobre: dict) -> int:
    """Envía el evento a todos los operadores conectados. Devuelve a cuántos llegó."""
    entregados = 0
    for ws in list(conexiones):
        try:
            await ws.send_json(sobre)
            entregados += 1
        except Exception:
            conexiones.pop(ws, None)   # la conexión se cayó: la app se reconecta y recarga la lista
    return entregados


async def rechazar(ws: WebSocket, cierre: int, codigo: str, mensaje: str):
    """Avisa el motivo con un mensaje normal y después cierra.
    El proxy de Render no reenvía el cierre que inicia el servidor; un mensaje de datos sí pasa.
    La app decide con el mensaje, y el código de cierre queda como respaldo."""
    try:
        await ws.send_json({"tipo": "error", "codigo": codigo, "mensaje": mensaje})
        await ws.close(code=cierre, reason=codigo)
    except Exception:
        pass


def usuario_de_token(token: str) -> Usuario:
    try:
        datos = jwt.decode(token, llave_jwt(), algorithms=[ALGORITMO], options={"require": ["sub", "rol", "exp"]})
    except jwt.InvalidTokenError:
        raise ErrorApi(401, "TOKEN_INVALIDO", "El token no es válido.")
    return Usuario(datos)


@app.websocket("/v1/canal")
async def canal(ws: WebSocket):
    await ws.accept()
    # 1. El primer mensaje, en menos de 5 segundos, trae el token (nunca en la URL).
    try:
        texto = await asyncio.wait_for(ws.receive_text(), timeout=SEGUNDOS_PARA_AUTENTICAR)
        mensaje = json.loads(texto)
        if mensaje.get("tipo") != "autenticar" or not mensaje.get("token"):
            raise ValueError("primer mensaje inválido")
        usuario = usuario_de_token(mensaje["token"])
    except asyncio.TimeoutError:
        await rechazar(ws, CIERRE_NO_AUTENTICADO, "NO_AUTENTICADO",
                       "No llegó el token en los primeros 5 segundos.")
        return
    except (ValueError, ErrorApi, AttributeError):
        await rechazar(ws, CIERRE_NO_AUTENTICADO, "NO_AUTENTICADO",
                       "Se esperaba {\"tipo\": \"autenticar\", \"token\": ...} con un token válido.")
        return
    except WebSocketDisconnect:
        return
    # 2. Solo los operadores reciben avisos (H12): por aquí viajan ubicaciones de emergencias (H3).
    if usuario.rol != "operador":
        await rechazar(ws, CIERRE_ROL_NO_PERMITIDO, "ROL_NO_PERMITIDO", "El canal es solo para operadores.")
        return

    conexiones[ws] = usuario
    await ws.send_json({"tipo": "autenticado", "rol": usuario.rol})
    try:
        while True:
            texto = await ws.receive_text()
            try:
                mensaje = json.loads(texto)
            except ValueError:
                continue
            if isinstance(mensaje, dict) and mensaje.get("tipo") == "ping":
                await ws.send_json({"tipo": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        conexiones.pop(ws, None)


# ==================================================
# Notificaciones push
# ==================================================

def contenido_push(nombre: str, datos: dict):
    """Devuelve (título, cuerpo, datos, operador_excluido) o None si el evento no lleva push."""
    if nombre == "solicitud.creada" and datos.get("severidad") in SEVERIDADES_CON_PUSH:
        tipo = (datos.get("tipo") or {}).get("nombre", "Emergencia")
        return (f"Emergencia {NOMBRE_SEVERIDAD[datos['severidad']]}: {tipo}",
                f"Reporte {datos.get('codigo')} sin atender",
                {"evento": nombre, "solicitud_id": datos.get("id"), "codigo": datos.get("codigo"),
                 "severidad": datos.get("severidad")},
                None)
    if nombre == "apoyo.solicitado":
        return (f"Piden apoyo en {datos.get('codigo_solicitud')}",
                f"Faltan {datos.get('faltan', datos.get('personal_adicional'))} personas",
                {"evento": nombre, "apoyo_id": datos.get("id"), "solicitud_id": datos.get("solicitud_id"),
                 "prioridad": datos.get("prioridad")},
                (datos.get("solicitante") or {}).get("id"))
    return None


def enviar_push(nombre: str, datos: dict):
    """Corre en segundo plano, después de responder a quien publicó el evento."""
    contenido = contenido_push(nombre, datos)
    if contenido is None or not push.configurado():
        return
    titulo, cuerpo, datos_push, excluido = contenido
    try:
        with transaccion() as cur:
            cur.execute("SELECT token_fcm FROM alertas.dispositivos WHERE operador_id::text IS DISTINCT FROM %s",
                        (excluido,))
            tokens = [f[0] for f in cur.fetchall()]
        invalidos = push.enviar(tokens, titulo, cuerpo, datos_push)
        if invalidos:
            with transaccion() as cur:
                cur.execute("DELETE FROM alertas.dispositivos WHERE token_fcm = ANY(%s)", (invalidos,))
    except Exception as error:   # un push fallido nunca tumba el servicio
        print(f"No se pudieron enviar las notificaciones de {nombre}: {error}")


# ==================================================
# Modelos y rutas
# ==================================================

class Evento(BaseModel):
    nombre: Literal[NOMBRES]
    datos: dict


class Dispositivo(BaseModel):
    token_fcm: str = Field(min_length=20, max_length=4096)
    plataforma: Literal["android"] = "android"


Operador = Annotated[Usuario, Depends(requiere_rol("operador"))]


@app.get("/", tags=["Servicio"], summary="Estado del servicio")
def estado():
    return {"servicio": "alertas", "estado": "activo", "version": app.version,
            "operadores_conectados": len(conexiones), "push_configurado": push.configurado()}


@app.post("/v1/interno/eventos", status_code=202, tags=["Interno"], dependencies=[Depends(clave_servicio)],
          summary="Publicar un evento para los operadores conectados")
async def publicar(evento: Evento, tareas: BackgroundTasks):
    sobre = {
        "tipo": "evento",
        "id_evento": str(uuid.uuid4()),
        "nombre": evento.nombre,
        "version": 1,
        "fecha": fecha_iso(datetime.now(timezone.utc)),
        "datos": evento.datos,
    }
    entregados = await repartir(sobre)
    tareas.add_task(enviar_push, evento.nombre, evento.datos)
    return {"id_evento": sobre["id_evento"], "entregado_a": entregados}


@app.post("/v1/dispositivos", status_code=201, tags=["Dispositivos"], summary="Registrar el celular para push")
def registrar_dispositivo(datos: Dispositivo, operador: Operador):
    with transaccion() as cur:
        # Si el celular cambia de operador (otra sesión en el mismo equipo), el token pasa al nuevo.
        cur.execute(
            """INSERT INTO alertas.dispositivos (token_fcm, operador_id, plataforma) VALUES (%s, %s, %s)
               ON CONFLICT (token_fcm) DO UPDATE SET operador_id = EXCLUDED.operador_id, actualizado_en = now()
               RETURNING registrado_en""",
            (datos.token_fcm, operador.id, datos.plataforma),
        )
        registrado = cur.fetchone()[0]
    return {"token_fcm": datos.token_fcm, "plataforma": datos.plataforma, "registrado_en": fecha_iso(registrado)}


@app.delete("/v1/dispositivos/{token_fcm}", status_code=204, tags=["Dispositivos"], summary="Borrar el celular al cerrar sesión")
def borrar_dispositivo(token_fcm: Annotated[str, Path(min_length=20, max_length=4096)], operador: Operador):
    with transaccion() as cur:
        cur.execute("DELETE FROM alertas.dispositivos WHERE token_fcm = %s AND operador_id = %s RETURNING 1",
                    (token_fcm, operador.id))
        if cur.fetchone() is None:
            raise ErrorApi(404, "NO_ENCONTRADO", "Ese celular no está registrado a su nombre.")
    return Response(status_code=204)
