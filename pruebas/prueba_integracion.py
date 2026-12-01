"""
Prueba de integración de los servicios de Identidad y Asistencia de SENTIR.

Corre igual contra local o contra producción. Se configura con variables de entorno:

    IDENTIDAD_URL      http://127.0.0.1:8001  o  https://...vercel.app
    ASISTENCIA_URL     http://127.0.0.1:8002  o  https://...vercel.app
    ADMIN_CORREO       correo del administrador inicial
    ADMIN_CONTRASENA   su contraseña
    CLAVE_SERVICIO     la misma que tiene configurada Asistencia
    PUERTO_EVENTOS     (opcional) puerto local donde escuchar los eventos que
                       Asistencia publica. Solo en local, con ALERTAS_URL apuntando ahí.
    EVIDENCIA          (opcional) archivo donde guardar la salida

Uso en PowerShell:
    $env:IDENTIDAD_URL="http://127.0.0.1:8001"; ...; python pruebas/prueba_integracion.py
"""
import json
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

# strip(): al pegar en PowerShell a veces se cuela un salto de línea o un espacio.
IDENTIDAD = os.environ["IDENTIDAD_URL"].strip().rstrip("/")
ASISTENCIA = os.environ["ASISTENCIA_URL"].strip().rstrip("/")
ADMIN_CORREO = os.environ["ADMIN_CORREO"].strip()
ADMIN_CONTRASENA = os.environ["ADMIN_CONTRASENA"].strip()
CLAVE_SERVICIO = os.environ["CLAVE_SERVICIO"].strip()
PERSONAS = (os.getenv("PERSONAS_URL", "").strip().rstrip("/")) or None
RECURSOS = (os.getenv("RECURSOS_URL", "").strip().rstrip("/")) or None
ALERTAS = (os.getenv("ALERTAS_URL", "").strip().rstrip("/")) or None
PUERTO_EVENTOS = os.getenv("PUERTO_EVENTOS", "").strip() or None

# Ids que crea esta corrida: en producción otros usuarios pueden generar eventos al mismo tiempo,
# así que los conteos de eventos solo miran los de esta corrida.
ids_corrida = set()
_post_original = requests.post


def _post_registrado(url, *args, **kwargs):
    r = _post_original(url, *args, **kwargs)
    if r.status_code == 201 and url in (f"{ASISTENCIA}/v1/solicitudes", f"{RECURSOS}/v1/solicitudes-apoyo"):
        ids_corrida.add(r.json()["id"])
    return r


requests.post = _post_registrado
EVIDENCIA = os.getenv("EVIDENCIA", "").strip() or None

lineas = []
fallas = 0
aprobadas = 0


def anotar(texto=""):
    print(texto)
    lineas.append(texto)


def verificar(descripcion, condicion, detalle=""):
    global fallas, aprobadas
    if condicion:
        aprobadas += 1
        anotar(f"  [OK]    {descripcion}")
    else:
        fallas += 1
        anotar(f"  [FALLA] {descripcion} {detalle}")


def ahora_iso(desplazamiento=timedelta()):
    return (datetime.now(timezone.utc) + desplazamiento).strftime("%Y-%m-%dT%H:%M:%SZ")


def auth(token):
    return {"Authorization": f"Bearer {token}"}


# --------------------------------------------------
# Receptor de eventos (hace de servicio de Alertas en local)
# --------------------------------------------------
eventos = []


class Receptor(BaseHTTPRequestHandler):
    def do_POST(self):
        cuerpo = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        eventos.append({"clave": self.headers.get("X-Clave-Servicio"), **json.loads(cuerpo)})
        self.send_response(202)
        self.end_headers()

    def log_message(self, *args):
        pass


if PUERTO_EVENTOS:
    servidor = HTTPServer(("127.0.0.1", int(PUERTO_EVENTOS)), Receptor)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()


# --------------------------------------------------
sufijo = uuid.uuid4().hex[:8]
anotar(f"Prueba de integración SENTIR - {ahora_iso()}")
anotar(f"Identidad:  {IDENTIDAD}")
anotar(f"Asistencia: {ASISTENCIA}")
anotar(f"Personas:   {PERSONAS or '(no se prueba)'}")
anotar(f"Recursos:   {RECURSOS or '(no se prueba)'}")
anotar(f"Alertas:    {ALERTAS or '(no se prueba)'}")
anotar(f"Ejecución:  {sufijo}")

anotar("\n1. Los servicios responden")
r = requests.get(f"{IDENTIDAD}/", timeout=30)
verificar("Identidad responde", r.status_code == 200 and r.json()["servicio"] == "identidad", r.text)
r = requests.get(f"{ASISTENCIA}/", timeout=30)
verificar("Asistencia responde", r.status_code == 200 and r.json()["servicio"] == "asistencia", r.text)

anotar("\n2. Administrador y operadores")
r = requests.post(f"{IDENTIDAD}/v1/sesiones", json={"identificador": ADMIN_CORREO, "contrasena": ADMIN_CONTRASENA})
verificar("El administrador inicia sesión", r.status_code == 200 and r.json()["usuario"]["rol"] == "administrador", r.text)
admin = r.json()["token"]

operadores = {}
for nombre in ("Diego Pacheco", "Laura Sanjuán"):
    correo = f"{nombre.split()[0].lower()}.{sufijo}@sentir.co"
    r = requests.post(f"{IDENTIDAD}/v1/operadores", headers=auth(admin),
                      json={"nombre_completo": nombre, "correo": correo, "contrasena_temporal": "Turno-Seguro-1"})
    verificar(f"Se registra al operador {nombre}", r.status_code == 201, r.text)
    r = requests.post(f"{IDENTIDAD}/v1/sesiones", json={"identificador": correo.upper(), "contrasena": "Turno-Seguro-1"})
    verificar(f"{nombre} inicia sesión (el correo no distingue mayúsculas)", r.status_code == 200, r.text)
    operadores[nombre] = {"token": r.json()["token"], "id": r.json()["usuario"]["id"], "correo": correo}
diego, laura = operadores["Diego Pacheco"], operadores["Laura Sanjuán"]

eventos_ws, estado_ws = [], {}
if ALERTAS:
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect
    url_ws = ALERTAS.replace("https://", "wss://").replace("http://", "ws://") + "/v1/canal"

    def escuchar():
        try:
            with connect(url_ws, open_timeout=90) as ws:
                ws.send(json.dumps({"tipo": "autenticar", "token": diego["token"]}))
                estado_ws["saludo"] = json.loads(ws.recv(timeout=30))
                while not estado_ws.get("fin"):
                    try:
                        mensaje = json.loads(ws.recv(timeout=1))
                    except TimeoutError:
                        continue
                    if mensaje.get("tipo") == "evento":
                        eventos_ws.append(mensaje)
        except Exception as error:
            estado_ws["error"] = repr(error)

    threading.Thread(target=escuchar, daemon=True).start()
    for _ in range(120):   # Render puede tardar en despertar
        if "saludo" in estado_ws or "error" in estado_ws:
            break
        time.sleep(1)
    verificar("Diego se conecta al canal en tiempo real", estado_ws.get("saludo") == {"tipo": "autenticado", "rol": "operador"}, estado_ws)

r = requests.post(f"{IDENTIDAD}/v1/operadores", headers=auth(admin),
                  json={"nombre_completo": "Repetido", "correo": diego["correo"], "contrasena_temporal": "Turno-Seguro-1"})
verificar("Un correo repetido da 409 CORREO_YA_REGISTRADO", r.status_code == 409 and r.json()["error"]["codigo"] == "CORREO_YA_REGISTRADO", r.text)
r = requests.post(f"{IDENTIDAD}/v1/operadores", headers=auth(diego["token"]),
                  json={"nombre_completo": "Intruso", "correo": f"x.{sufijo}@sentir.co", "contrasena_temporal": "Turno-Seguro-1"})
verificar("Un operador no puede crear operadores (403)", r.status_code == 403 and r.json()["error"]["codigo"] == "ROL_NO_PERMITIDO", r.text)
r = requests.get(f"{IDENTIDAD}/v1/operadores", headers=auth(admin))
verificar("El administrador lista operadores", r.status_code == 200 and r.json()["total"] >= 2, r.text)

anotar("\n3. Ciudadanos (lo que hará el simulador)")
ciudadanos = {}
for i, nombre in enumerate(("Yeimy Carrascal", "Andrés Ropero", "Natalia Ascanio", "Camilo Quintero")):
    documento = f"{int(sufijo, 16) % 10**8:08d}{i}"
    r = requests.post(f"{IDENTIDAD}/v1/ciudadanos",
                      json={"nombre_completo": nombre, "tipo_documento": "CC", "numero_documento": documento, "contrasena": "Ciudadano-2026"})
    verificar(f"Se registra {nombre} y recibe token", r.status_code == 201 and r.json()["token"], r.text)
    ciudadanos[nombre] = {"token": r.json()["token"], "id": r.json()["usuario"]["id"], "documento": documento}
yeimy, andres, natalia, camilo = (ciudadanos[n] for n in ("Yeimy Carrascal", "Andrés Ropero", "Natalia Ascanio", "Camilo Quintero"))

r = requests.post(f"{IDENTIDAD}/v1/ciudadanos",
                  json={"nombre_completo": "Otra", "tipo_documento": "CC", "numero_documento": yeimy["documento"], "contrasena": "Ciudadano-2026"})
verificar("Un documento repetido da 409 DOCUMENTO_YA_REGISTRADO", r.status_code == 409 and r.json()["error"]["codigo"] == "DOCUMENTO_YA_REGISTRADO", r.text)
r = requests.post(f"{IDENTIDAD}/v1/sesiones", json={"identificador": yeimy["documento"], "contrasena": "Ciudadano-2026"})
verificar("El ciudadano inicia sesión con su documento", r.status_code == 200 and r.json()["usuario"]["rol"] == "ciudadano", r.text)
r = requests.get(f"{IDENTIDAD}/v1/usuarios/yo", headers=auth(yeimy["token"]))
verificar("GET /v1/usuarios/yo devuelve al dueño del token", r.status_code == 200 and r.json()["id"] == yeimy["id"], r.text)
r = requests.get(f"{IDENTIDAD}/v1/usuarios/yo")
verificar("Sin token: 401 TOKEN_AUSENTE", r.status_code == 401 and r.json()["error"]["codigo"] == "TOKEN_AUSENTE", r.text)
r = requests.get(f"{IDENTIDAD}/v1/usuarios/yo", headers=auth(yeimy["token"][:-3] + "abc"))
verificar("Token alterado: 401 TOKEN_INVALIDO", r.status_code == 401 and r.json()["error"]["codigo"] == "TOKEN_INVALIDO", r.text)

anotar("\n4. Catálogo y validaciones de la solicitud")
r = requests.get(f"{ASISTENCIA}/v1/tipos-emergencia", headers=auth(yeimy["token"]))
codigos = [t["codigo"] for t in r.json()] if r.status_code == 200 else []
verificar("El catálogo tiene los 6 tipos acordados", codigos == ["terremoto", "tsunami", "incendio", "derrumbe", "inundacion", "otro"], r.text)

ubicacion = {"latitud": 7.893912, "longitud": -72.507834, "precision_metros": 15, "direccion": "Calle 10 # 4-32, barrio La Cabrera, Cúcuta"}


def solicitud(tipo="derrumbe", **extra):
    base = {"id": str(uuid.uuid4()), "codigo_tipo": tipo, "descripcion": "Se cayó parte de la casa vecina. Hay dos personas atrapadas.",
            "ubicacion": ubicacion, "fecha_hora_dispositivo": ahora_iso()}
    base.update(extra)
    return base


r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(andres["token"]), json=solicitud(ubicacion={"precision_metros": 5}))
verificar("Sin coordenadas ni dirección: 422", r.status_code == 422 and r.json()["error"]["codigo"] == "DATOS_INVALIDOS", r.text)
r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(andres["token"]), json=solicitud(ubicacion={"latitud": 7.89}))
verificar("Latitud sin longitud: 422", r.status_code == 422, r.text)
r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(andres["token"]), json=solicitud(tipo="otro", descripcion="Ayuda"))
verificar("Tipo otro con descripción corta: 422", r.status_code == 422 and "otro" in r.text, r.text)
r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(andres["token"]), json=solicitud(tipo="volcan"))
verificar("Tipo inexistente: 422", r.status_code == 422, r.text)
r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(diego["token"]), json=solicitud())
verificar("Un operador no crea solicitudes: 403", r.status_code == 403, r.text)

anotar("\n5. Registro sin duplicados (H10)")
cuerpo = solicitud()
r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(yeimy["token"]), json=cuerpo)
verificar("Yeimy registra una solicitud: 201", r.status_code == 201, r.text)
sol = r.json()
verificar("Queda pendiente, con código SEN y severidad del tipo (alto)",
          sol.get("estado") == "pendiente" and sol.get("codigo", "").startswith("SEN-") and sol.get("severidad") == "alto", r.text)
verificar("El ciudadano y su nombre salen del token", sol.get("ciudadano", {}).get("nombre_completo") == "Yeimy Carrascal", r.text)
r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(yeimy["token"]), json=cuerpo)
verificar("Reenviar el mismo id: 200 con la misma solicitud", r.status_code == 200 and r.json()["codigo"] == sol["codigo"], r.text)
r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(andres["token"]), json=cuerpo)
verificar("Otro ciudadano con ese id: 409 ID_EN_USO", r.status_code == 409 and r.json()["error"]["codigo"] == "ID_EN_USO", r.text)

r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(andres["token"]),
                  json=solicitud(tipo="incendio", severidad="critico", fecha_hora_dispositivo=ahora_iso(timedelta(minutes=-20))))
verificar("Solicitud enviada 20 minutos tarde queda diferida, con la severidad enviada",
          r.status_code == 201 and r.json()["diferida"] is True and r.json()["severidad"] == "critico", r.text)
diferida = r.json()

anotar("\n6. Bandeja del operador")
r = requests.get(f"{ASISTENCIA}/v1/solicitudes", headers=auth(diego["token"]), params={"limite": 100})
ids = [e["id"] for e in r.json().get("elementos", [])]
verificar("La bandeja incluye las solicitudes nuevas", r.status_code == 200 and sol["id"] in ids and diferida["id"] in ids, r.text)
verificar("La crítica va antes que la alta", sol["id"] in ids and diferida["id"] in ids and ids.index(diferida["id"]) < ids.index(sol["id"]))
verificar("El resumen no trae datos del ciudadano", "ciudadano" not in r.json()["elementos"][0])
r = requests.get(f"{ASISTENCIA}/v1/solicitudes", headers=auth(diego["token"]), params={"severidad": "critico"})
verificar("Filtro por severidad", r.status_code == 200 and all(e["severidad"] == "critico" for e in r.json()["elementos"]), r.text)
r = requests.get(f"{ASISTENCIA}/v1/solicitudes", headers=auth(diego["token"]), params={"estado": "archivado"})
verificar("Estado archivado ya no existe: 422", r.status_code == 422, r.text)
r = requests.get(f"{ASISTENCIA}/v1/solicitudes", headers=auth(yeimy["token"]))
verificar("Un ciudadano no ve la bandeja: 403", r.status_code == 403, r.text)
r = requests.get(f"{ASISTENCIA}/v1/solicitudes/mias", headers=auth(yeimy["token"]))
verificar("El ciudadano ve las suyas", r.status_code == 200 and [e["id"] for e in r.json()["elementos"]] == [sol["id"]], r.text)
r = requests.get(f"{ASISTENCIA}/v1/solicitudes/{sol['id']}", headers=auth(andres["token"]))
verificar("Un ciudadano no ve solicitudes ajenas: 404", r.status_code == 404, r.text)

anotar("\n7. Dos operadores toman la misma solicitud a la vez (H9)")


def tomar(op):
    return requests.patch(f"{ASISTENCIA}/v1/solicitudes/{sol['id']}/estado", headers=auth(op["token"]), json={"estado": "en_atencion"})


with ThreadPoolExecutor(max_workers=2) as pool:
    resultados = list(pool.map(tomar, (diego, laura)))
estados_http = sorted(r.status_code for r in resultados)
verificar("Una toma gana (200) y la otra recibe 409", estados_http == [200, 409], [r.text for r in resultados])
ganador = diego if resultados[0].status_code == 200 else laura
perdedor = laura if ganador is diego else diego
perdida = resultados[1] if ganador is diego else resultados[0]
verificar("El 409 es SOLICITUD_YA_TOMADA con el responsable",
          perdida.json()["error"]["codigo"] == "SOLICITUD_YA_TOMADA" and perdida.json()["error"]["detalles"]["responsable"]["id"] == ganador["id"], perdida.text)

anotar("\n8. Cierre, severidad y observaciones")
r = requests.patch(f"{ASISTENCIA}/v1/solicitudes/{sol['id']}/estado", headers=auth(perdedor["token"]), json={"estado": "atendido"})
verificar("Quien no es responsable no la cierra: 403 NO_ES_RESPONSABLE", r.status_code == 403 and r.json()["error"]["codigo"] == "NO_ES_RESPONSABLE", r.text)
r = requests.patch(f"{ASISTENCIA}/v1/solicitudes/{sol['id']}/severidad", headers=auth(perdedor["token"]), json={"severidad": "critico"})
verificar("Cualquier operador reclasifica la severidad", r.status_code == 200 and r.json()["severidad"] == "critico", r.text)
r = requests.post(f"{ASISTENCIA}/v1/solicitudes/{sol['id']}/observaciones", headers=auth(ganador["token"]), json={"texto": "Paciente ubicada y colaborativa."})
verificar("El operador registra una observación: 201", r.status_code == 201 and r.json()["autor"]["id"] == ganador["id"], r.text)
r = requests.get(f"{ASISTENCIA}/v1/interno/ciudadanos/{yeimy['id']}/solicitud-activa")
verificar("Ruta interna sin clave: 401", r.status_code == 401, r.text)
r = requests.get(f"{ASISTENCIA}/v1/interno/ciudadanos/{yeimy['id']}/solicitud-activa", headers={"X-Clave-Servicio": CLAVE_SERVICIO})
verificar("Con clave: Yeimy tiene una solicitud activa", r.status_code == 200 and r.json() == {"activa": True, "solicitud_id": sol["id"], "estado": "en_atencion"}, r.text)
r = requests.get(f"{ASISTENCIA}/v1/interno/operadores/{ganador['id']}/solicitud-activa", headers={"X-Clave-Servicio": CLAVE_SERVICIO})
verificar("Ruta interna: qué emergencia atiende el operador (su ubicación)",
          r.status_code == 200 and r.json()["activa"] and r.json()["solicitud_id"] == sol["id"] and r.json()["ubicacion"]["latitud"], r.text)
r = requests.get(f"{ASISTENCIA}/v1/interno/solicitudes/{sol['id']}", headers={"X-Clave-Servicio": CLAVE_SERVICIO})
verificar("Ruta interna para Recursos: estado y responsable", r.status_code == 200 and r.json()["responsable_id"] == ganador["id"], r.text)
r = requests.patch(f"{ASISTENCIA}/v1/solicitudes/{sol['id']}/estado", headers=auth(ganador["token"]), json={"estado": "atendido"})
verificar("El responsable la marca atendida", r.status_code == 200 and r.json()["estado"] == "atendido", r.text)
detalle = r.json()
verificar("El historial guarda pendiente, en_atencion y atendido con el operador",
          [h["estado"] for h in detalle["historial"]] == ["pendiente", "en_atencion", "atendido"]
          and detalle["historial"][-1]["operador"]["id"] == ganador["id"], detalle.get("historial"))
r = requests.patch(f"{ASISTENCIA}/v1/solicitudes/{sol['id']}/estado", headers=auth(ganador["token"]), json={"estado": "en_atencion"})
verificar("Atendida no vuelve a en_atencion: 409 TRANSICION_INVALIDA", r.status_code == 409 and r.json()["error"]["codigo"] == "TRANSICION_INVALIDA", r.text)
r = requests.patch(f"{ASISTENCIA}/v1/solicitudes/{sol['id']}/severidad", headers=auth(ganador["token"]), json={"severidad": "bajo"})
verificar("Cerrada ya no se reclasifica: 409", r.status_code == 409, r.text)
r = requests.get(f"{ASISTENCIA}/v1/interno/ciudadanos/{yeimy['id']}/solicitud-activa", headers={"X-Clave-Servicio": CLAVE_SERVICIO})
verificar("Después de atendida, Yeimy no tiene solicitud activa", r.json() == {"activa": False}, r.text)
r = requests.get(f"{ASISTENCIA}/v1/solicitudes", headers=auth(diego["token"]), params={"estado": "atendido,descartado", "limite": 100})
verificar("La vista Historial la muestra", sol["id"] in [e["id"] for e in r.json()["elementos"]], r.text)

r = requests.patch(f"{ASISTENCIA}/v1/solicitudes/{diferida['id']}/estado", headers=auth(diego["token"]), json={"estado": "descartado"})
verificar("Descartar sin motivo: 422", r.status_code == 422, r.text)
r = requests.patch(f"{ASISTENCIA}/v1/solicitudes/{diferida['id']}/estado", headers=auth(diego["token"]),
                   json={"estado": "descartado", "motivo": "Falsa alarma confirmada por llamada al ciudadano."})
verificar("Descartar desde pendiente con motivo", r.status_code == 200 and r.json()["historial"][-1]["motivo"], r.text)

anotar("\n9. Límite de solicitudes por ciudadano")
respuestas = [requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(natalia["token"]), json=solicitud(tipo="inundacion")) for _ in range(4)]
verificar("Las 3 primeras pasan y la cuarta recibe 429 con Retry-After",
          [r.status_code for r in respuestas] == [201, 201, 201, 429] and "Retry-After" in respuestas[3].headers,
          [r.status_code for r in respuestas])

anotar("\n10. Cuentas desactivadas e intentos fallidos")
r = requests.patch(f"{IDENTIDAD}/v1/usuarios/{laura['id']}", headers=auth(admin), json={"activo": False})
verificar("El administrador desactiva a Laura", r.status_code == 200 and r.json()["activo"] is False, r.text)
r = requests.post(f"{IDENTIDAD}/v1/sesiones", json={"identificador": laura["correo"], "contrasena": "Turno-Seguro-1"})
verificar("Laura ya no puede iniciar sesión: 403 USUARIO_INACTIVO", r.status_code == 403 and r.json()["error"]["codigo"] == "USUARIO_INACTIVO", r.text)
r = requests.post(f"{IDENTIDAD}/v1/sesiones", json={"identificador": f"no.existe.{sufijo}@sentir.co", "contrasena": "x"})
r2 = requests.post(f"{IDENTIDAD}/v1/sesiones", json={"identificador": camilo["documento"], "contrasena": "equivocada"})
verificar("Cuenta inexistente y contraseña errada dan el mismo 401",
          r.status_code == r2.status_code == 401 and r.json()["error"]["mensaje"] == r2.json()["error"]["mensaje"], r.text + r2.text)
for _ in range(4):
    requests.post(f"{IDENTIDAD}/v1/sesiones", json={"identificador": camilo["documento"], "contrasena": "equivocada"})
r = requests.post(f"{IDENTIDAD}/v1/sesiones", json={"identificador": camilo["documento"], "contrasena": "Ciudadano-2026"})
verificar("Tras 5 intentos fallidos, hasta la contraseña correcta recibe 429", r.status_code == 429 and "Retry-After" in r.headers, r.text)

anotar("\n11. Registro de inicios de sesión")
r = requests.get(f"{IDENTIDAD}/v1/usuarios/{diego['id']}/inicios-sesion", headers=auth(admin))
verificar("El administrador ve los inicios de sesión de Diego",
          r.status_code == 200 and r.json()["total"] >= 1 and r.json()["elementos"][0]["resultado"] == "exitoso", r.text)
r = requests.get(f"{IDENTIDAD}/v1/usuarios/{laura['id']}/inicios-sesion", headers=auth(admin))
verificar("El intento de Laura con la cuenta desactivada queda registrado",
          r.status_code == 200 and any(e["resultado"] == "cuenta_inactiva" for e in r.json()["elementos"]), r.text)
r = requests.get(f"{IDENTIDAD}/v1/usuarios/{diego['id']}/inicios-sesion", headers=auth(diego["token"]))
verificar("Un operador no ve el registro: 403", r.status_code == 403, r.text)

creadas_extra = 0
if PERSONAS:
    anotar("\n12. Personas: autorización, perfil cifrado y acceso del operador")
    r = requests.get(f"{PERSONAS}/", timeout=30)
    verificar("Personas responde", r.status_code == 200 and r.json()["servicio"] == "personas", r.text)

    nacimiento = "1992-03-14"
    hoy = datetime.now(timezone(timedelta(hours=-5))).date()
    edad_esperada = hoy.year - 1992 - ((hoy.month, hoy.day) < (3, 14))
    perfil = {
        "nombre_completo": "Natalia Ascanio", "tipo_documento": "CC", "numero_documento": natalia["documento"],
        "fecha_nacimiento": nacimiento, "telefono": "+573154567890", "tipo_sangre": "O+",
        "alergias": ["Penicilina", "Polvo"], "condiciones_cronicas": ["Asma bronquial"], "medicamentos": ["Salbutamol"],
        "contactos_emergencia": [{"nombre_completo": "Andrés Ropero", "telefono": "+573209876543", "parentesco": "Hermano"}],
    }

    r = requests.put(f"{PERSONAS}/v1/perfiles/yo", headers=auth(natalia["token"]), json=perfil)
    verificar("Sin autorización no se guarda el perfil: 403 AUTORIZACION_PENDIENTE",
              r.status_code == 403 and r.json()["error"]["codigo"] == "AUTORIZACION_PENDIENTE", r.text)
    r = requests.post(f"{PERSONAS}/v1/autorizaciones", headers=auth(natalia["token"]), json={"version_texto": "2026-11-v1", "acepta": False})
    verificar("acepta=false no cuenta como autorización: 422", r.status_code == 422, r.text)
    r = requests.post(f"{PERSONAS}/v1/autorizaciones", headers=auth(natalia["token"]), json={"version_texto": "2026-11-v1", "acepta": True})
    verificar("Natalia acepta la autorización: 201", r.status_code == 201 and r.json()["version_texto"] == "2026-11-v1", r.text)
    r = requests.post(f"{PERSONAS}/v1/autorizaciones", headers=auth(natalia["token"]), json={"version_texto": "2026-11-v1", "acepta": True})
    verificar("Aceptar otra vez la misma versión: 200, sin duplicar", r.status_code == 200, r.text)

    r = requests.put(f"{PERSONAS}/v1/perfiles/yo", headers=auth(natalia["token"]),
                     json={**perfil, "contactos_emergencia": perfil["contactos_emergencia"] * 4})
    verificar("Más de 3 contactos: 422", r.status_code == 422, r.text)
    r = requests.put(f"{PERSONAS}/v1/perfiles/yo", headers=auth(natalia["token"]), json={**perfil, "tipo_sangre": "Z+"})
    verificar("Tipo de sangre inválido: 422", r.status_code == 422, r.text)
    r = requests.put(f"{PERSONAS}/v1/perfiles/yo", headers=auth(natalia["token"]), json={**perfil, "fecha_nacimiento": "2999-01-01"})
    verificar("Fecha de nacimiento futura: 422", r.status_code == 422, r.text)

    r = requests.put(f"{PERSONAS}/v1/perfiles/yo", headers=auth(natalia["token"]), json=perfil)
    verificar("Natalia guarda su perfil: 200 con la edad calculada",
              r.status_code == 200 and r.json()["edad"] == edad_esperada and r.json()["alergias"] == ["Penicilina", "Polvo"], r.text)
    verificar("La respuesta lleva Cache-Control: no-store", r.headers.get("Cache-Control") == "no-store", dict(r.headers))
    r = requests.get(f"{PERSONAS}/v1/perfiles/yo", headers=auth(natalia["token"]))
    verificar("Natalia ve su propio perfil", r.status_code == 200 and r.json()["contactos_emergencia"][0]["parentesco"] == "Hermano", r.text)

    r = requests.get(f"{PERSONAS}/v1/perfiles/{natalia['id']}", headers=auth(diego["token"]))
    activas_natalia = [x.json()["id"] for x in respuestas[:3]]
    verificar("El operador ve el perfil de Natalia, que tiene solicitudes activas",
              r.status_code == 200 and r.json()["tipo_sangre"] == "O+" and r.json()["solicitud_id"] in activas_natalia, r.text)
    r = requests.get(f"{PERSONAS}/v1/perfiles/{natalia['id']}", headers=auth(andres["token"]))
    verificar("Un ciudadano no ve perfiles ajenos: 403", r.status_code == 403 and r.json()["error"]["codigo"] == "ROL_NO_PERMITIDO", r.text)
    r = requests.get(f"{PERSONAS}/v1/perfiles/{camilo['id']}", headers=auth(diego["token"]))
    verificar("Sin solicitud activa no hay perfil: 403 SIN_SOLICITUD_ACTIVA",
              r.status_code == 403 and r.json()["error"]["codigo"] == "SIN_SOLICITUD_ACTIVA", r.text)

    r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(andres["token"]), json=solicitud(tipo="terremoto"))
    creadas_extra = 1 if r.status_code == 201 else 0
    r = requests.get(f"{PERSONAS}/v1/perfiles/{andres['id']}", headers=auth(diego["token"]))
    verificar("Con solicitud activa pero sin perfil: 404 PERFIL_NO_REGISTRADO",
              r.status_code == 404 and r.json()["error"]["codigo"] == "PERFIL_NO_REGISTRADO", r.text)

    r = requests.get(f"{PERSONAS}/v1/perfiles/{natalia['id']}/accesos", headers=auth(admin))
    verificar("El administrador ve quién consultó el perfil de Natalia",
              r.status_code == 200 and r.json()["total"] == 1 and r.json()["elementos"][0]["operador"]["id"] == diego["id"], r.text)
    r = requests.get(f"{PERSONAS}/v1/perfiles/{natalia['id']}/accesos", headers=auth(diego["token"]))
    verificar("Un operador no ve la auditoría: 403", r.status_code == 403, r.text)

    r = requests.delete(f"{PERSONAS}/v1/autorizaciones/actual", headers=auth(natalia["token"]))
    verificar("Natalia retira la autorización: 204", r.status_code == 204, r.text)
    r = requests.get(f"{PERSONAS}/v1/perfiles/yo", headers=auth(natalia["token"]))
    verificar("Al retirarla, su perfil se borra", r.status_code == 404, r.text)
    r = requests.get(f"{PERSONAS}/v1/perfiles/{natalia['id']}", headers=auth(diego["token"]))
    verificar("El operador ya no lo ve: 404", r.status_code == 404, r.text)
    r = requests.delete(f"{PERSONAS}/v1/autorizaciones/actual", headers=auth(natalia["token"]))
    verificar("Retirar otra vez: 404", r.status_code == 404, r.text)

apoyos_publicados = 0
actualizaciones = 0
if RECURSOS:
    anotar("\n13. Recursos: inventario, unidades cercanas, asignaciones y apoyo")
    r = requests.get(f"{RECURSOS}/", timeout=30)
    verificar("Recursos responde", r.status_code == 200 and r.json()["servicio"] == "recursos", r.text)

    # Unidades propias de esta ejecución, cerca y lejos del punto de la emergencia.
    def nueva_unidad(nombre, categoria, especialidades, lat, lon):
        return requests.post(f"{RECURSOS}/v1/unidades", headers=auth(admin), json={
            "nombre": f"[Prueba {sufijo}] {nombre}", "categoria": categoria, "especialidades": especialidades,
            "personal": 4, "base": {"latitud": lat, "longitud": lon, "direccion": "Cúcuta"}})

    r = nueva_unidad("Brigada cercana", "brigada", ["rescate_busqueda"], 7.8950, -72.5080)
    verificar("El administrador registra una unidad: 201 disponible", r.status_code == 201 and r.json()["estado"] == "disponible", r.text)
    cerca = r.json()
    lejos = nueva_unidad("Ambulancia lejana", "vehiculo_socorro", ["atencion_medica", "rescate_busqueda"], 7.9400, -72.4700).json()
    taller = nueva_unidad("Máquina en taller", "vehiculo_socorro", ["control_incendio"], 7.8960, -72.5090).json()
    r = nueva_unidad("Brigada cercana", "brigada", [], 7.8, -72.5)
    verificar("Nombre repetido: 409 NOMBRE_YA_REGISTRADO", r.status_code == 409 and r.json()["error"]["codigo"] == "NOMBRE_YA_REGISTRADO", r.text)
    r = requests.post(f"{RECURSOS}/v1/unidades", headers=auth(diego["token"]), json={"nombre": "Intrusa", "categoria": "brigada"})
    verificar("Un operador no registra unidades: 403", r.status_code == 403, r.text)
    r = requests.patch(f"{RECURSOS}/v1/unidades/{taller['id']}", headers=auth(admin), json={"estado": "mantenimiento"})
    verificar("El administrador pasa una unidad a mantenimiento", r.status_code == 200 and r.json()["estado"] == "mantenimiento", r.text)
    r = requests.patch(f"{RECURSOS}/v1/unidades/{taller['id']}", headers=auth(admin), json={"estado": "ocupada"})
    verificar("Ocupada no se pone a mano: 422", r.status_code == 422, r.text)

    r = requests.get(f"{RECURSOS}/v1/inventario", headers=auth(diego["token"]))
    inv = r.json()
    verificar("El inventario cuadra: estados y categorías suman el total",
              r.status_code == 200 and sum(inv["por_estado"].values()) == inv["total_unidades"]
              and sum(c["total"] for c in inv["por_categoria"]) == inv["total_unidades"]
              and inv["operativas"] == inv["por_estado"]["disponible"] + inv["por_estado"]["ocupada"], r.text)

    # Emergencia de Camilo, tomada por Diego.
    sol_r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(camilo["token"]),
                          json=solicitud(tipo="derrumbe", ubicacion=ubicacion))
    pendiente_r = requests.post(f"{ASISTENCIA}/v1/solicitudes", headers=auth(camilo["token"]),
                                json=solicitud(tipo="inundacion", ubicacion={"latitud": 7.910000, "longitud": -72.490000}))
    creadas_extra += (sol_r.status_code == 201) + (pendiente_r.status_code == 201)
    emergencia, pendiente_sol = sol_r.json(), pendiente_r.json()
    requests.patch(f"{ASISTENCIA}/v1/solicitudes/{emergencia['id']}/estado", headers=auth(diego["token"]), json={"estado": "en_atencion"})

    r = requests.get(f"{RECURSOS}/v1/unidades", headers=auth(diego["token"]),
                     params={"cerca_de": emergencia["id"], "especialidad": "rescate_busqueda", "limite": 100})
    nombres = [u["nombre"] for u in r.json().get("elementos", [])]
    verificar("Unidades cercanas ordenadas por distancia, con tiempo estimado",
              r.status_code == 200 and nombres.index(cerca["nombre"]) < nombres.index(lejos["nombre"])
              and r.json()["elementos"][0]["distancia_km"] is not None and r.json()["elementos"][0]["tiempo_estimado_min"] >= 1, r.text[:300])

    r = requests.post(f"{IDENTIDAD}/v1/operadores", headers=auth(admin), json={
        "nombre_completo": "Camilo Pacheco", "correo": f"camilo.{sufijo}@sentir.co", "contrasena_temporal": "Turno-Seguro-1"})
    otro = {"id": r.json()["id"], "token": requests.post(f"{IDENTIDAD}/v1/sesiones", json={
        "identificador": f"camilo.{sufijo}@sentir.co", "contrasena": "Turno-Seguro-1"}).json()["token"]}

    r = requests.post(f"{RECURSOS}/v1/asignaciones", headers=auth(otro["token"]), json={"solicitud_id": emergencia["id"], "unidad_ids": [cerca["id"]]})
    verificar("Quien no es responsable no asigna: 403 NO_ES_RESPONSABLE", r.status_code == 403 and r.json()["error"]["codigo"] == "NO_ES_RESPONSABLE", r.text)
    r = requests.post(f"{RECURSOS}/v1/asignaciones", headers=auth(diego["token"]), json={"solicitud_id": pendiente_sol["id"], "unidad_ids": [cerca["id"]]})
    verificar("A una solicitud pendiente no se le asigna: 409 SOLICITUD_NO_EN_ATENCION",
              r.status_code == 409 and r.json()["error"]["codigo"] == "SOLICITUD_NO_EN_ATENCION", r.text)
    r = requests.post(f"{RECURSOS}/v1/asignaciones", headers=auth(diego["token"]), json={"solicitud_id": emergencia["id"], "unidad_ids": [cerca["id"], taller["id"]]})
    verificar("Una unidad en taller frena toda la asignación: 409 UNIDAD_NO_DISPONIBLE",
              r.status_code == 409 and r.json()["error"]["detalles"]["no_disponibles"][0]["estado"] == "mantenimiento", r.text)
    r = requests.get(f"{RECURSOS}/v1/unidades", headers=auth(diego["token"]), params={"estado": "disponible", "limite": 100})
    verificar("Todo o nada: la unidad cercana sigue disponible", cerca["id"] in [u["id"] for u in r.json()["elementos"]], r.text[:200])

    r = requests.post(f"{RECURSOS}/v1/asignaciones", headers=auth(diego["token"]), json={"solicitud_id": emergencia["id"], "unidad_ids": [cerca["id"]]})
    verificar("El responsable asigna la unidad cercana: 201", r.status_code == 201 and r.json()["unidades"][0]["estado"] == "ocupada", r.text)
    asignacion = r.json()
    r = requests.post(f"{RECURSOS}/v1/asignaciones", headers=auth(diego["token"]), json={"solicitud_id": emergencia["id"], "unidad_ids": [cerca["id"]]})
    verificar("La misma unidad no se asigna dos veces: 409", r.status_code == 409, r.text)
    r = requests.patch(f"{RECURSOS}/v1/unidades/{cerca['id']}", headers=auth(admin), json={"estado": "mantenimiento"})
    verificar("Una unidad ocupada no pasa a mantenimiento: 409 UNIDAD_OCUPADA", r.status_code == 409 and r.json()["error"]["codigo"] == "UNIDAD_OCUPADA", r.text)

    anotar("    Apoyo entre compañeros, por cupos")
    r = requests.post(f"{IDENTIDAD}/v1/operadores", headers=auth(admin), json={
        "nombre_completo": "Natalia Ropero", "correo": f"natalia.{sufijo}@sentir.co", "contrasena_temporal": "Turno-Seguro-1"})
    tercero = {"id": r.json()["id"], "token": requests.post(f"{IDENTIDAD}/v1/sesiones", json={
        "identificador": f"natalia.{sufijo}@sentir.co", "contrasena": "Turno-Seguro-1"}).json()["token"]}
    url_apoyo = f"{RECURSOS}/v1/solicitudes-apoyo"

    r = requests.post(url_apoyo, headers=auth(diego["token"]), json={
        "solicitud_id": emergencia["id"], "tipos_apoyo": ["rescate_busqueda"], "personal_adicional": 3, "prioridad": "alta"})
    verificar("La prioridad usa la escala de severidad: 'alta' da 422", r.status_code == 422, r.text)
    r = requests.post(url_apoyo, headers=auth(diego["token"]), json={
        "solicitud_id": emergencia["id"], "tipos_apoyo": ["rescate_busqueda"], "personal_adicional": 0, "prioridad": "alto"})
    verificar("Un pedido sin personas no tiene cupos: 422", r.status_code == 422, r.text)
    r = requests.post(url_apoyo, headers=auth(diego["token"]), json={
        "solicitud_id": emergencia["id"], "tipos_apoyo": ["rescate_busqueda", "atencion_medica"], "personal_adicional": 3,
        "prioridad": "alto", "mensaje": "Se necesita equipo con herramientas de corte, hay dos personas atrapadas."})
    apoyo = r.json()
    verificar("Diego pide 3 personas: abierta, faltan 3", r.status_code == 201 and apoyo["estado"] == "abierta" and apoyo["faltan"] == 3, r.text)
    verificar("El pedido trae la ubicación de la emergencia, sin que nadie la escriba",
              apoyo.get("ubicacion", {}).get("latitud") == 7.893912 and apoyo["ubicacion"]["direccion"] == ubicacion["direccion"], r.text)
    apoyos_publicados += 1
    r = requests.get(url_apoyo, headers=auth(otro["token"]), params={"limite": 100})
    visto = next((a for a in r.json()["elementos"] if a["id"] == apoyo["id"]), None)
    verificar("Los demás operadores ven el pedido abierto", visto is not None and visto["aceptado_por_mi"] is False, r.text[:200])
    verificar("Camilo no atiende ninguna emergencia: el pedido sale sin distancia",
              visto is not None and visto["distancia_km"] is None and r.json()["referencia"] is None, r.text[:200])
    requests.patch(f"{ASISTENCIA}/v1/solicitudes/{pendiente_sol['id']}/estado", headers=auth(tercero["token"]), json={"estado": "en_atencion"})
    r = requests.get(url_apoyo, headers=auth(tercero["token"]), params={"orden": "distancia", "limite": 100})
    visto = next((a for a in r.json()["elementos"] if a["id"] == apoyo["id"]), None)
    verificar("Natalia atiende otra emergencia a unos 3 km: el pedido muestra esa distancia",
              visto is not None and 2 < (visto["distancia_km"] or 0) < 4 and r.json()["referencia"]["codigo"] == pendiente_sol["codigo"], r.text[:300])
    r = requests.get(f"{url_apoyo}/{apoyo['id']}", headers=auth(diego["token"]))
    verificar("Para Diego, que atiende la misma emergencia, la distancia es 0", r.status_code == 200 and r.json()["distancia_km"] == 0.0, r.text[:200])

    r = requests.post(f"{url_apoyo}/{apoyo['id']}/aceptaciones", headers=auth(diego["token"]), json={})
    verificar("Quien pidió el apoyo no ocupa sus propios cupos: 403", r.status_code == 403 and r.json()["error"]["codigo"] == "ES_EL_SOLICITANTE", r.text)
    r = requests.post(f"{url_apoyo}/{apoyo['id']}/aceptaciones", headers=auth(otro["token"]), json={})
    verificar("Camilo se suma solo (1 persona): sigue abierta y faltan 2",
              r.status_code == 201 and r.json()["estado"] == "abierta" and r.json()["faltan"] == 2 and r.json()["aceptado_por_mi"], r.text)
    actualizaciones = 1
    r = requests.post(f"{url_apoyo}/{apoyo['id']}/aceptaciones", headers=auth(otro["token"]), json={})
    verificar("Camilo no acepta dos veces: 409 YA_ACEPTADO", r.status_code == 409 and r.json()["error"]["codigo"] == "YA_ACEPTADO", r.text)
    r = requests.post(f"{url_apoyo}/{apoyo['id']}/aceptaciones", headers=auth(tercero["token"]), json={"personas": 2, "unidad_ids": [lejos["id"]]})
    verificar("Natalia se suma con 2 personas y una ambulancia de 4: cuentan 2 y queda cubierta",
              r.status_code == 201 and r.json()["estado"] == "cubierta" and r.json()["faltan"] == 0
              and r.json()["personal_asignado"] == 3 and r.json()["asignacion"]["solicitud_id"] == emergencia["id"], r.text)
    actualizaciones += 1
    verificar("El pedido guarda quiénes aceptaron y con cuántas personas",
              [(x["operador"]["id"], x["personas"]) for x in r.json()["aceptaciones"]] == [(otro["id"], 1), (tercero["id"], 2)], r.text)
    r = requests.post(f"{url_apoyo}/{apoyo['id']}/aceptaciones", headers=auth(ganador["token"] if ganador is not diego else perdedor["token"]), json={})
    verificar("Cubierto, nadie más se suma: 409 con el mensaje acordado",
              r.status_code == 409 and r.json()["error"]["codigo"] == "APOYO_CUBIERTO"
              and r.json()["error"]["mensaje"] == "Esta solicitud de apoyo ya está cubierta en su totalidad.", r.text)
    r = requests.patch(f"{url_apoyo}/{apoyo['id']}", headers=auth(diego["token"]), json={"estado": "cancelada"})
    verificar("Un pedido cubierto ya no se cancela: 409", r.status_code == 409, r.text)

    r = requests.post(url_apoyo, headers=auth(diego["token"]), json={
        "solicitud_id": emergencia["id"], "tipos_apoyo": ["logistica_traslado"], "personal_adicional": 2, "prioridad": "medio"})
    apoyos_publicados += r.status_code == 201
    segundo = r.json()
    r = requests.post(f"{url_apoyo}/{segundo['id']}/aceptaciones", headers=auth(otro["token"]), json={"personas": 1})
    actualizaciones += r.status_code == 201
    r = requests.patch(f"{url_apoyo}/{segundo['id']}", headers=auth(otro["token"]), json={"estado": "cancelada"})
    verificar("Solo quien lo pidió lo cancela: 403 NO_ES_SOLICITANTE", r.status_code == 403 and r.json()["error"]["codigo"] == "NO_ES_SOLICITANTE", r.text)
    r = requests.patch(f"{url_apoyo}/{segundo['id']}", headers=auth(diego["token"]), json={"estado": "cancelada"})
    verificar("Diego cancela su segundo pedido a medio cubrir; la aceptación de Camilo se conserva",
              r.status_code == 200 and r.json()["estado"] == "cancelada" and len(r.json()["aceptaciones"]) == 1, r.text)
    actualizaciones += 1
    r = requests.post(f"{url_apoyo}/{segundo['id']}/aceptaciones", headers=auth(tercero["token"]), json={})
    verificar("A un pedido cancelado nadie se suma: 409 APOYO_CANCELADO", r.status_code == 409 and r.json()["error"]["codigo"] == "APOYO_CANCELADO", r.text)

    anotar("    Cierre: liberar unidades")
    r = requests.get(f"{RECURSOS}/v1/asignaciones", headers=auth(diego["token"]), params={"solicitud_id": emergencia["id"], "estado": "activa"})
    activas = r.json()["elementos"]
    verificar("La emergencia tiene 2 asignaciones activas (la propia y la del apoyo)", r.status_code == 200 and len(activas) == 2, r.text[:300])
    requests.patch(f"{ASISTENCIA}/v1/solicitudes/{emergencia['id']}/estado", headers=auth(diego["token"]), json={"estado": "atendido"})
    for a in activas:
        r = requests.patch(f"{RECURSOS}/v1/asignaciones/{a['id']}", headers=auth(diego["token"]), json={"estado": "finalizada"})
    verificar("Al finalizar, las unidades vuelven a disponible",
              r.status_code == 200 and all(u["estado"] == "disponible" for u in r.json()["unidades"]), r.text)
    r = requests.patch(f"{RECURSOS}/v1/asignaciones/{asignacion['id']}", headers=auth(diego["token"]), json={"estado": "finalizada"})
    verificar("Finalizar otra vez: 409 ASIGNACION_FINALIZADA", r.status_code == 409, r.text)
    r = requests.post(f"{RECURSOS}/v1/asignaciones", headers=auth(diego["token"]), json={"solicitud_id": emergencia["id"], "unidad_ids": [cerca["id"]]})
    verificar("Con la emergencia atendida ya no se asigna: 409", r.status_code == 409 and r.json()["error"]["codigo"] == "SOLICITUD_NO_EN_ATENCION", r.text)

    # Las unidades de prueba quedan fuera de servicio para no confundirse con las reales.
    for u in (cerca, lejos, taller):
        requests.patch(f"{RECURSOS}/v1/unidades/{u['id']}", headers=auth(admin), json={"estado": "fuera_servicio"})

if ALERTAS:
    anotar("\n14. Alertas: canal, dispositivos y publicación")
    r = requests.get(f"{ALERTAS}/", timeout=90)
    verificar("Alertas responde", r.status_code == 200 and r.json()["servicio"] == "alertas", r.text)

    def rechazo(primer_mensaje):
        """Devuelve el código del mensaje de error del canal (o el código de cierre si solo llega eso)."""
        with connect(url_ws, open_timeout=60) as ws:
            if primer_mensaje is not None:
                ws.send(primer_mensaje)
            try:
                mensaje = json.loads(ws.recv(timeout=15))
                return mensaje.get("codigo") if mensaje.get("tipo") == "error" else mensaje
            except ConnectionClosed as cierre:
                return cierre.rcvd.code if cierre.rcvd else None
            except TimeoutError:
                return "sin respuesta"

    verificar("Token falso: error NO_AUTENTICADO", rechazo(json.dumps({"tipo": "autenticar", "token": "a.b.c"})) in ("NO_AUTENTICADO", 4401))
    verificar("Mensaje que no es JSON: NO_AUTENTICADO", rechazo("hola") in ("NO_AUTENTICADO", 4401))
    verificar("Un ciudadano no entra al canal: ROL_NO_PERMITIDO", rechazo(json.dumps({"tipo": "autenticar", "token": yeimy["token"]})) in ("ROL_NO_PERMITIDO", 4403))
    verificar("Sin mensaje en 5 segundos: NO_AUTENTICADO", rechazo(None) in ("NO_AUTENTICADO", 4401))
    with connect(url_ws, open_timeout=60) as ws:
        ws.send(json.dumps({"tipo": "autenticar", "token": diego["token"]}))
        ws.recv(timeout=15)
        ws.send(json.dumps({"tipo": "ping"}))
        verificar("ping recibe pong", json.loads(ws.recv(timeout=15)) == {"tipo": "pong"})

    token_fcm = f"prueba-{sufijo}-" + "x" * 40
    r = requests.post(f"{ALERTAS}/v1/dispositivos", headers=auth(diego["token"]), json={"token_fcm": token_fcm, "plataforma": "android"})
    verificar("El operador registra su celular para push: 201", r.status_code == 201, r.text)
    r = requests.post(f"{ALERTAS}/v1/dispositivos", headers=auth(yeimy["token"]), json={"token_fcm": token_fcm})
    verificar("Un ciudadano no registra celulares: 403", r.status_code == 403, r.text)
    r = requests.delete(f"{ALERTAS}/v1/dispositivos/{token_fcm}", headers=auth(diego["token"]))
    verificar("Al cerrar sesión borra su celular: 204", r.status_code == 204, r.text)
    r = requests.delete(f"{ALERTAS}/v1/dispositivos/{token_fcm}", headers=auth(diego["token"]))
    verificar("Borrarlo otra vez: 404", r.status_code == 404, r.text)
    r = requests.post(f"{ALERTAS}/v1/interno/eventos", json={"nombre": "solicitud.creada", "datos": {}})
    verificar("Publicar sin clave de servicio: 401", r.status_code == 401, r.text)
    r = requests.post(f"{ALERTAS}/v1/interno/eventos", headers={"X-Clave-Servicio": CLAVE_SERVICIO}, json={"nombre": "inventado", "datos": {}})
    verificar("Un evento que no está en el contrato: 422", r.status_code == 422, r.text)

if ALERTAS or PUERTO_EVENTOS:
    anotar("\n15. Eventos de esta corrida")
    time.sleep(2)
    estado_ws["fin"] = True
    origen = eventos_ws if ALERTAS else eventos
    eventos = [e for e in origen if (e.get("datos") or {}).get("id") in ids_corrida]
    nombres = [e["nombre"] for e in eventos]
    if ALERTAS:
        verificar("Los eventos llegaron por WebSocket, cada uno con su id_evento",
                  eventos and all(e["tipo"] == "evento" for e in eventos) and len({e["id_evento"] for e in eventos}) == len(eventos))
    else:
        verificar("Llegaron eventos con la clave de servicio", eventos and all(e["clave"] == CLAVE_SERVICIO for e in eventos))
    creadas = [e for e in eventos if e["nombre"] == "solicitud.creada"]
    esperadas = 5 + creadas_extra
    verificar(f"Un solicitud.creada por cada solicitud nueva ({esperadas}), sin repetir el reenvío", len(creadas) == esperadas, nombres)
    verificar("El evento no lleva datos personales", all("ciudadano" not in e["datos"] and "descripcion" not in e["datos"] for e in creadas))
    cambios = [e["datos"]["estado_nuevo"] for e in eventos if e["nombre"] == "solicitud.estado_cambiado"]
    esperados = ["en_atencion", "atendido", "descartado"] + (["en_atencion", "en_atencion", "atendido"] if RECURSOS else [])
    verificar("Cambios de estado publicados, en orden", cambios == esperados, cambios)
    verificar("Severidad reclasificada publicada", nombres.count("solicitud.severidad_cambiada") == 1, nombres)
    if RECURSOS:
        verificar(f"Recursos publica apoyo.solicitado ({apoyos_publicados})", nombres.count("apoyo.solicitado") == apoyos_publicados, nombres)
        verificar(f"Recursos publica apoyo.actualizado ({actualizaciones})", nombres.count("apoyo.actualizado") == actualizaciones, nombres)

anotar(f"\nResultado: {aprobadas} verificaciones aprobadas, {fallas} fallidas.")
if EVIDENCIA:
    with open(EVIDENCIA, "w", encoding="utf-8") as archivo:
        archivo.write("\n".join(lineas) + "\n")
sys.exit(1 if fallas else 0)
