"""
Conexión automática del número de WhatsApp con el botón oficial de Meta (Embedded Signup).

El dueño del negocio abre https://TU-AGENTE.onrender.com/conectar, pulsa
"Conectar WhatsApp", inicia sesión con Facebook y elige el número de la empresa.
Este módulo recibe el resultado, obtiene el token, registra el número,
suscribe el webhook y guarda todo sin que tengas que tocar Render.
"""

import json
import logging
import os
import secrets
import threading
from pathlib import Path

import requests
from flask import Blueprint, Response, jsonify, render_template_string, request

log = logging.getLogger("agente-ventas")

CARPETA = Path(__file__).resolve().parent
ARCHIVO_CONEXION = Path(os.getenv("ARCHIVO_CONEXION", str(CARPETA / "datos" / "conexion.json")))

META_APP_ID = os.getenv("META_APP_ID", "").strip()
META_APP_SECRET = os.getenv("META_APP_SECRET", "").strip()
META_CONFIG_ID = os.getenv("META_CONFIG_ID", "").strip()
GRAPH_API_VERSION = os.getenv("GRAPH_API_VERSION", "v23.0").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
# Opcional: para que Render guarde el ID y el token en Environment automáticamente
RENDER_API_KEY = os.getenv("RENDER_API_KEY", "").strip()
RENDER_SERVICE_ID = os.getenv("RENDER_SERVICE_ID", "").strip()

GRAPH = f"https://graph.facebook.com/{GRAPH_API_VERSION}"

# Datos de conexión activos. Empiezan con lo que hay en Environment / .env
_candado = threading.Lock()
_conexion = {
    "token": os.getenv("WHATSAPP_TOKEN", "").strip(),
    "phone_number_id": os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip(),
    "waba_id": os.getenv("WHATSAPP_WABA_ID", "").strip(),
    "numero": "",
    "nombre": "",
}


def _cargar_archivo() -> None:
    """Si ya se conectó un número con el botón, usa esos datos."""
    try:
        datos = json.loads(ARCHIVO_CONEXION.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as e:
        log.warning("No se pudo leer %s: %s", ARCHIVO_CONEXION, e)
        return
    if datos.get("token") and datos.get("phone_number_id"):
        _conexion.update(datos)
        log.info("Usando el número conectado con el botón (%s).", datos.get("numero") or datos["phone_number_id"])


_cargar_archivo()


def token() -> str:
    with _candado:
        return _conexion["token"]


def phone_number_id() -> str:
    with _candado:
        return _conexion["phone_number_id"]


def _guardar(nuevos: dict) -> list[str]:
    """Guarda la conexión en memoria, en archivo y (si se puede) en Render. Devuelve avisos."""
    avisos = []
    with _candado:
        _conexion.update(nuevos)
        copia = dict(_conexion)

    try:
        ARCHIVO_CONEXION.parent.mkdir(parents=True, exist_ok=True)
        ARCHIVO_CONEXION.write_text(json.dumps(copia, indent=2), encoding="utf-8")
    except OSError as e:
        log.warning("No se pudo guardar %s: %s", ARCHIVO_CONEXION, e)

    if RENDER_API_KEY and RENDER_SERVICE_ID:
        for clave, valor in (
            ("WHATSAPP_TOKEN", copia["token"]),
            ("WHATSAPP_PHONE_NUMBER_ID", copia["phone_number_id"]),
            ("WHATSAPP_WABA_ID", copia["waba_id"]),
        ):
            try:
                r = requests.put(
                    f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/env-vars/{clave}",
                    json={"value": valor},
                    headers={"Authorization": f"Bearer {RENDER_API_KEY}", "Accept": "application/json"},
                    timeout=20,
                )
                if r.status_code >= 300:
                    avisos.append(f"Render no guardó {clave} ({r.status_code}).")
                    log.error("Render env-var %s: %s %s", clave, r.status_code, r.text)
            except requests.RequestException as e:
                avisos.append(f"Render no guardó {clave}: {e}")
    else:
        avisos.append(
            "Render no se actualizó solo (faltan RENDER_API_KEY y RENDER_SERVICE_ID). "
            "El bot ya funciona con el número nuevo, pero si Render se reinicia volverá al anterior: "
            "copia los valores de abajo en Environment."
        )
    return avisos


def _graph(metodo: str, ruta: str, tok: str, **kwargs) -> dict:
    r = requests.request(
        metodo, f"{GRAPH}/{ruta}", headers={"Authorization": f"Bearer {tok}"}, timeout=30, **kwargs
    )
    try:
        datos = r.json()
    except ValueError:
        datos = {"error": {"message": r.text}}
    if r.status_code >= 300:
        mensaje = (datos.get("error") or {}).get("message", r.text)
        raise RuntimeError(f"{ruta}: {mensaje}")
    return datos


def _pedir_clave() -> Response | None:
    """Protege /conectar con usuario 'admin' y la clave ADMIN_PASSWORD."""
    if not ADMIN_PASSWORD:
        return Response("Falta configurar ADMIN_PASSWORD en Environment.", 503)
    auth = request.authorization
    if auth and secrets.compare_digest(auth.password or "", ADMIN_PASSWORD):
        return None
    return Response(
        "Clave requerida", 401, {"WWW-Authenticate": 'Basic realm="Conectar WhatsApp"'}
    )


bp = Blueprint("conexion", __name__)


@bp.get("/conectar")
def pagina_conectar():
    bloqueo = _pedir_clave()
    if bloqueo:
        return bloqueo
    faltan = [n for n, v in (("META_APP_ID", META_APP_ID), ("META_APP_SECRET", META_APP_SECRET),
                             ("META_CONFIG_ID", META_CONFIG_ID)) if not v]
    with _candado:
        actual = dict(_conexion)
    return render_template_string(
        PAGINA, app_id=META_APP_ID, config_id=META_CONFIG_ID, version=GRAPH_API_VERSION,
        faltan=faltan, actual=actual,
    )


@bp.post("/conectar/guardar")
def guardar_conexion():
    bloqueo = _pedir_clave()
    if bloqueo:
        return bloqueo

    datos = request.get_json(silent=True) or {}
    codigo = (datos.get("code") or "").strip()
    phone_id = (datos.get("phone_number_id") or "").strip()
    waba_id = (datos.get("waba_id") or "").strip()
    coexistencia = bool(datos.get("coexistencia"))
    pin = (datos.get("pin") or "").strip()

    if not codigo or not phone_id or not waba_id:
        return jsonify(ok=False, error="Meta no devolvió todos los datos. Vuelve a intentarlo."), 400
    if not coexistencia and (len(pin) != 6 or not pin.isdigit()):
        return jsonify(ok=False, error="El PIN debe tener 6 números."), 400

    try:
        # 1. Cambiar el código por un token de la empresa (no vence a las 24 h)
        r = requests.get(
            f"{GRAPH}/oauth/access_token",
            params={"client_id": META_APP_ID, "client_secret": META_APP_SECRET, "code": codigo},
            timeout=30,
        )
        respuesta = r.json() if r.content else {}
        tok = respuesta.get("access_token")
        if not tok:
            raise RuntimeError("No se obtuvo el token: " + str((respuesta.get("error") or {}).get("message", r.text)))

        # 2. Suscribir esta app a la cuenta de WhatsApp para recibir los mensajes en /webhook
        _graph("POST", f"{waba_id}/subscribed_apps", tok)

        # 3. Registrar el número en la API (no hace falta si sigue en la app WhatsApp Business)
        if not coexistencia:
            try:
                _graph("POST", f"{phone_id}/register", tok,
                       json={"messaging_product": "whatsapp", "pin": pin})
            except RuntimeError as e:
                if "already registered" not in str(e).lower():
                    raise

        # 4. Datos del número para mostrarlos
        info = _graph("GET", phone_id, tok, params={"fields": "display_phone_number,verified_name"})
    except (RuntimeError, requests.RequestException, ValueError) as e:
        log.error("Error conectando el número: %s", e)
        return jsonify(ok=False, error=str(e)), 502

    avisos = _guardar({
        "token": tok,
        "phone_number_id": phone_id,
        "waba_id": waba_id,
        "numero": info.get("display_phone_number", ""),
        "nombre": info.get("verified_name", ""),
    })
    log.info("Número conectado: %s (%s)", info.get("display_phone_number"), phone_id)
    return jsonify(
        ok=True, numero=info.get("display_phone_number", ""), nombre=info.get("verified_name", ""),
        phone_number_id=phone_id, waba_id=waba_id, avisos=avisos,
        # El token solo se muestra si Render no se pudo actualizar solo
        token=tok if avisos else "",
    )


PAGINA = """<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Conectar WhatsApp</title>
<style>
 body{font-family:system-ui,sans-serif;background:#f3f5f4;margin:0;color:#1c2421}
 main{max-width:560px;margin:40px auto;background:#fff;border-radius:14px;padding:28px;box-shadow:0 2px 12px #0001}
 h1{font-size:22px;margin:0 0 6px} p{line-height:1.5}
 .actual{background:#eef7f1;border-radius:10px;padding:12px 14px;margin:16px 0;font-size:14px}
 label{display:block;margin:14px 0 6px;font-weight:600}
 input[type=password],input[type=text]{width:100%;box-sizing:border-box;padding:10px;border:1px solid #ccd;border-radius:8px;font-size:16px}
 .check{display:flex;gap:8px;align-items:flex-start;font-weight:400}
 button{margin-top:20px;width:100%;padding:14px;border:0;border-radius:10px;background:#1877f2;color:#fff;font-size:17px;font-weight:600;cursor:pointer}
 button:disabled{opacity:.5;cursor:wait}
 .error{background:#fdecec;color:#8a1c1c;border-radius:10px;padding:12px;margin-top:16px}
 .ok{background:#e7f6ec;color:#14532d;border-radius:10px;padding:12px;margin-top:16px}
 code{background:#f1f1f1;padding:2px 5px;border-radius:4px;word-break:break-all}
 small{color:#566}
</style></head><body><main>
<h1>Conectar el WhatsApp de la empresa</h1>
<p>Pulsa el botón, inicia sesión con Facebook y elige el número del negocio. Al terminar, el agente empezará a responder desde ese número.</p>

{% if actual.phone_number_id %}
<div class="actual">Conectado ahora: <b>{{ actual.numero or 'número' }}</b> {{ actual.nombre }}<br>
<small>ID: {{ actual.phone_number_id }}</small></div>
{% endif %}

{% if faltan %}
<div class="error">Falta configurar en Environment: <b>{{ faltan|join(', ') }}</b>. Revisa el LEEME.</div>
{% else %}
<label class="check"><input type="checkbox" id="coex">
 <span>Seguir usando la app <b>WhatsApp Business</b> en el teléfono con este mismo número<br>
 <small>Márcalo si el número ya está en WhatsApp Business y no quieres perder la app ni los chats.</small></span></label>

<div id="cajaPin">
<label for="pin">Crea un PIN de 6 números</label>
<input type="password" id="pin" inputmode="numeric" maxlength="6" placeholder="123456">
<small>Protege el número. Anótalo: Meta lo pide si algún día lo cambias de servidor.</small>
</div>

<button id="boton">Conectar WhatsApp</button>
{% endif %}
<div id="resultado"></div>
</main>

<script>
const coex = document.getElementById('coex');
const cajaPin = document.getElementById('cajaPin');
const boton = document.getElementById('boton');
const resultado = document.getElementById('resultado');
let datosNumero = null;

if (coex) coex.onchange = () => { cajaPin.style.display = coex.checked ? 'none' : 'block'; };

function mostrar(clase, html) { resultado.innerHTML = '<div class="' + clase + '">' + html + '</div>'; }
function esc(t) { const d = document.createElement('div'); d.textContent = t || ''; return d.innerHTML; }

// Meta envía aquí el número y la cuenta elegidos
window.addEventListener('message', (ev) => {
  if (!/(^|\\.)facebook\\.com$/.test(new URL(ev.origin).hostname)) return;
  let d; try { d = JSON.parse(ev.data); } catch (e) { return; }
  if (d.type !== 'WA_EMBEDDED_SIGNUP') return;
  if (d.event === 'CANCEL') { mostrar('error', 'Se canceló en el paso: ' + esc((d.data||{}).current_step)); boton.disabled = false; return; }
  if (d.data && d.data.phone_number_id) datosNumero = d.data;
});

window.fbAsyncInit = function () {
  FB.init({ appId: '{{ app_id }}', autoLogAppEvents: true, xfbml: false, version: '{{ version }}' });
};

if (boton) boton.onclick = () => {
  const pin = document.getElementById('pin').value.trim();
  if (!coex.checked && !/^\\d{6}$/.test(pin)) { mostrar('error', 'Escribe un PIN de 6 números.'); return; }
  boton.disabled = true; datosNumero = null;
  mostrar('actual', 'Sigue los pasos en la ventana de Facebook…');
  const extras = { setup: {}, sessionInfoVersion: '3' };
  if (coex.checked) extras.featureType = 'whatsapp_business_app_onboarding';
  FB.login(async (resp) => {
    const code = resp.authResponse && resp.authResponse.code;
    if (!code) { mostrar('error', 'No se completó la conexión. Vuelve a intentarlo.'); boton.disabled = false; return; }
    // El mensaje con el número puede llegar justo después del login
    for (let i = 0; i < 20 && !datosNumero; i++) await new Promise(r => setTimeout(r, 250));
    if (!datosNumero) { mostrar('error', 'Meta no indicó qué número elegiste. Vuelve a intentarlo.'); boton.disabled = false; return; }
    mostrar('actual', 'Conectando el número…');
    try {
      const r = await fetch('/conectar/guardar', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code, phone_number_id: datosNumero.phone_number_id, waba_id: datosNumero.waba_id,
                               coexistencia: coex.checked, pin }) });
      const j = await r.json();
      if (!j.ok) throw new Error(j.error);
      let html = '<b>¡Listo!</b> El agente ya responde desde <b>' + esc(j.numero) + '</b> ' + esc(j.nombre) + '.';
      if (j.avisos && j.avisos.length) {
        html += '<p>' + j.avisos.map(esc).join('<br>') + '</p>' +
          '<p>WHATSAPP_PHONE_NUMBER_ID = <code>' + esc(j.phone_number_id) + '</code><br>' +
          'WHATSAPP_WABA_ID = <code>' + esc(j.waba_id) + '</code><br>' +
          'WHATSAPP_TOKEN = <code>' + esc(j.token) + '</code></p>';
      }
      mostrar('ok', html);
    } catch (e) { mostrar('error', 'Error: ' + esc(e.message)); }
    boton.disabled = false;
  }, { config_id: '{{ config_id }}', response_type: 'code', override_default_response_type: true, extras });
};
</script>
<script async defer crossorigin="anonymous" src="https://connect.facebook.net/es_LA/sdk.js"></script>
</body></html>
"""
