"""
Notificaciones push con Firebase Cloud Messaging (API HTTP v1).

La credencial de servidor (el JSON de la cuenta de servicio de Firebase) va
completa en la variable de entorno FIREBASE_CREDENCIALES. Si la variable no
existe, el servicio funciona igual y no envía push (hallazgo H20).
"""
import json
import os
import threading
import time

import requests

ALCANCE = "https://www.googleapis.com/auth/firebase.messaging"
_bloqueo = threading.Lock()
_credenciales = None


def _leer_credenciales():
    texto = os.getenv("FIREBASE_CREDENCIALES", "").strip()
    if not texto:
        return None
    try:
        return json.loads(texto)
    except ValueError:
        print("FIREBASE_CREDENCIALES no es un JSON válido; no se envían notificaciones push.")
        return None


def configurado() -> bool:
    return _leer_credenciales() is not None


def _token_acceso():
    """Pide a Google el token OAuth2 para FCM y lo reutiliza mientras no venza."""
    global _credenciales
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    with _bloqueo:
        if _credenciales is None:
            _credenciales = service_account.Credentials.from_service_account_info(_leer_credenciales(), scopes=[ALCANCE])
        if not _credenciales.valid:
            _credenciales.refresh(Request())
        return _credenciales.token, _credenciales.project_id


def enviar(tokens: list, titulo: str, cuerpo: str, datos: dict) -> list:
    """Envía la notificación a cada celular. Devuelve los tokens que Firebase ya no reconoce."""
    if not tokens or not configurado():
        return []
    try:
        acceso, proyecto = _token_acceso()
    except Exception as error:  # credencial mala o sin red: el aviso por WebSocket ya salió
        print(f"No se pudo autenticar con Firebase: {error}")
        return []

    invalidos = []
    url = f"https://fcm.googleapis.com/v1/projects/{proyecto}/messages:send"
    for token in tokens:
        mensaje = {"message": {
            "token": token,
            "notification": {"title": titulo, "body": cuerpo},
            # Solo lo necesario para abrir la pantalla correcta: nada personal pasa por Google.
            "data": {k: str(v) for k, v in datos.items() if v is not None},
            "android": {"priority": "high", "notification": {"channel_id": "emergencias"}},
        }}
        for intento in range(2):
            try:
                r = requests.post(url, json=mensaje, headers={"Authorization": f"Bearer {acceso}"}, timeout=10)
            except requests.RequestException as error:
                print(f"FCM no respondió: {error}")
                break
            if r.status_code == 200:
                break
            if r.status_code in (400, 404) and ("UNREGISTERED" in r.text or "INVALID_ARGUMENT" in r.text):
                invalidos.append(token)
                break
            if r.status_code in (429, 500, 503) and intento == 0:
                time.sleep(1)
                continue
            print(f"FCM respondió {r.status_code}: {r.text[:200]}")
            break
    return invalidos
