
"""Sincronizador Nivel 2 <-> Nivel 3, con diagnóstico automático.

Envía a la nube lotes de mediciones individuales cada 10 minutos.
No calcula promedios ni modifica el firmware del Arduino o ESP8266.
"""

import ipaddress
import json
import os
import sqlite3
import time
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import paho.mqtt.client as mqtt
import requests


# ============================================================
# 1. ARCHIVOS Y FRECUENCIAS
# ============================================================

BASE = Path(__file__).resolve().parent

DB = BASE / "agro_local.db"
CONFIG = BASE / "config_sincronizador.json"
ESTADO = BASE / "estado_sincronizacion.json"

# Frecuencias en segundos.
# El envío se revisa periódicamente, pero solo ocurre al cerrar
# una ventana completa de 10 minutos. No cambia el muestreo local.
DURACION_VENTANA = 600
CADA_REVISION_LOTES = 5
MAX_LECTURAS_LOTE = 1000
CADA_COMANDOS = 3
CADA_DIAGNOSTICO = 30


# ============================================================
# 2. CARGAR CONFIGURACIÓN
# ============================================================

if not DB.exists():
    raise SystemExit(
        "[ERROR][SQLITE] No existe agro_local.db. "
        "Iniciá basesdedatos.py."
    )

if not CONFIG.exists():
    raise SystemExit(
        "[ERROR][CONFIG] No existe config_sincronizador.json."
    )

cfg = json.loads(CONFIG.read_text(encoding="utf-8"))

URL = cfg["url_servidor"].rstrip("/")
TOKEN = cfg["token_api"]

# Validar dirección del servidor.
u = urlsplit(URL)

if u.scheme not in ("http", "https") or not u.hostname:
    raise SystemExit("[ERROR][CONFIG] url_servidor no válida.")

# HTTP sin cifrar solo en localhost o redes privadas.
if u.scheme == "http":
    try:
        ip = ipaddress.ip_address(u.hostname)
        local = ip.is_private or ip.is_loopback
    except ValueError:
        local = u.hostname.lower() == "localhost"

    if not local:
        raise SystemExit(
            "[ERROR][SEGURIDAD] Por internet se requiere HTTPS."
        )

if len(TOKEN) < 24:
    raise SystemExit(
        "[ERROR][CONFIG] token_api no configurado."
    )

# Leer contraseña MQTT desde la configuración existente.
SECRETS = BASE / ".streamlit" / "secrets.toml"

clave_secrets = None

if SECRETS.exists():
    try:
        datos = tomllib.loads(
            SECRETS.read_text(encoding="utf-8")
        )
        clave_secrets = datos.get("mqtt_password")

    except (OSError, ValueError) as exc:
        print("[AVISO][CONFIG] Error leyendo secrets.toml:", exc)

clave_mqtt = (
    cfg.get("mqtt_password")
    or clave_secrets
    or os.environ.get("MQTT_PASSWORD")
)

if not clave_mqtt:
    raise SystemExit(
        "[ERROR][MQTT] Falta mqtt_password."
    )

MQTT_HOST = cfg.get("mqtt_host", "127.0.0.1")
MQTT_USER = cfg.get("mqtt_usuario", "agro")
MQTT_PUERTO = int(cfg.get("mqtt_puerto", 1883))

# Crear sesión HTTP reutilizable.
sesion = requests.Session()

sesion.headers.update({
    "Authorization": "Bearer " + TOKEN
})


# ============================================================
# 3. COMUNICACIÓN CON SERVIDOR
# ============================================================

def api(metodo, ruta, **kwargs):
    """Realiza solicitudes HTTP al Nivel 3."""

    respuesta = sesion.request(
        metodo,
        URL + ruta,
        timeout=12,
        **kwargs
    )

    if not respuesta.ok:
        detalle = respuesta.text[:200].replace("\n", " ")

        raise RuntimeError(
            f"HTTP {respuesta.status_code} en {ruta}: {detalle}"
        )

    return respuesta.json()


# ============================================================
# 4. ESTADO DE SINCRONIZACIÓN
# ============================================================

def guardar_estado(estado):
    """Guarda el último registro enviado correctamente."""

    temporal = ESTADO.with_suffix(".tmp")

    temporal.write_text(
        json.dumps(estado, indent=2),
        encoding="utf-8"
    )

    temporal.replace(ESTADO)


def leer_estado():
    """Recupera el punto donde quedó la sincronización."""

    if ESTADO.exists():
        estado = json.loads(
            ESTADO.read_text(encoding="utf-8")
        )
    else:
        estado = {}

    estado.setdefault("ultimo_id_subido", 0)
    estado.setdefault("ultima_ventana_epoch", 0)

    estado["ultimo_id_subido"] = int(estado["ultimo_id_subido"])
    estado["ultima_ventana_epoch"] = int(estado["ultima_ventana_epoch"])

    return estado


# ============================================================
# 5. BASE DE DATOS LOCAL
# ============================================================

def query(sql, args=()):
    """Consulta SQLite sin alterar sus registros."""

    with sqlite3.connect(DB, timeout=5) as db:

        db.row_factory = sqlite3.Row

        filas = db.execute(sql, args).fetchall()

        return [dict(f) for f in filas]


def ultima_lectura_local():
    """Obtiene el último ID y su fecha."""

    filas = query("""
        SELECT id, fecha
        FROM mediciones
        ORDER BY id DESC
        LIMIT 1
    """)

    return filas[0] if filas else None


# ============================================================
# 6. PREPARAR Y ENVIAR MEDICIONES INDIVIDUALES
# ============================================================

def convertir_lectura(fila):
    """Adapta una fila SQLite al formato que recibe la API."""

    try:
        intervalos = (
            json.loads(fila["intervalos"])
            if isinstance(fila["intervalos"], str)
            else fila["intervalos"]
        )
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"Intervalos inválidos en la medición local ID {fila['id']}."
        ) from exc

    if not isinstance(intervalos, list) or len(intervalos) != 4:
        raise ValueError(
            f"La medición local ID {fila['id']} no tiene cuatro intervalos válidos."
        )

    return {
        "origen_id": int(fila["id"]),
        "fecha_hora": fila["fecha"],
        "humedad_suelo_adc": fila["humedad_suelo"],
        "luminosidad_adc": fila["luminosidad"],
        "temperatura_suelo_c": fila["temperatura_suelo"],
        "temperatura_aire_c": fila["temperatura_aire"],
        "humedad_aire_pct": fila["humedad_aire"],
        "intervalos_s": intervalos
    }


def inicializar_ventana(estado):
    """Inicializa la primera ventana si todavía no existe un estado."""

    if estado["ultima_ventana_epoch"] > 0:
        return

    filas = query("""
        SELECT MIN(CAST(strftime('%s', fecha) AS INTEGER)) AS primera_epoch
        FROM mediciones
    """)

    primera = filas[0]["primera_epoch"] if filas else None

    if primera is None:
        inicio = int(time.time()) // DURACION_VENTANA * DURACION_VENTANA
    else:
        inicio = int(primera) // DURACION_VENTANA * DURACION_VENTANA

    estado["ultima_ventana_epoch"] = inicio
    guardar_estado(estado)

    print(
        "[ESTADO] Primera ventana de envío:",
        datetime.fromtimestamp(inicio, timezone.utc).isoformat()
    )


def enviar_lote_ventana(filas, estado):
    """Envía las lecturas originales de una ventana, sin promediarlas."""

    lecturas = [convertir_lectura(fila) for fila in filas]

    if not lecturas:
        return 0

    # La API admite hasta MAX_LECTURAS_LOTE por solicitud.
    # Si una ventana supera ese límite, se divide en varios paquetes,
    # manteniendo todas las mediciones individuales.
    for posicion in range(0, len(lecturas), MAX_LECTURAS_LOTE):
        paquete = lecturas[posicion:posicion + MAX_LECTURAS_LOTE]

        respuesta = api(
            "POST",
            "/api/lecturas/lote",
            json={"lecturas": paquete}
        )

        if respuesta.get("ok") is not True:
            raise RuntimeError(
                "El servidor no confirmó el lote de mediciones."
            )

        procesadas = int(respuesta.get("procesadas", -1))
        if procesadas != len(paquete):
            raise RuntimeError(
                f"La API confirmó {procesadas} lecturas, "
                f"pero se enviaron {len(paquete)}."
            )

        estado["ultimo_id_subido"] = max(
            estado["ultimo_id_subido"],
            max(lectura["origen_id"] for lectura in paquete)
        )

    return len(lecturas)


# ============================================================
# 7. ENVÍO CADA 10 MINUTOS
# ============================================================

def consolidar_y_subir(estado):
    """Agrupa las lecturas de cada ventana y las envía sin promediar."""

    inicializar_ventana(estado)

    # Solo se envían ventanas que ya terminaron.
    ultima_ventana_cerrada = (
        int(time.time()) // DURACION_VENTANA * DURACION_VENTANA
    )

    while (
        estado["ultima_ventana_epoch"] + DURACION_VENTANA
        <= ultima_ventana_cerrada
    ):
        inicio = estado["ultima_ventana_epoch"]
        fin = inicio + DURACION_VENTANA

        filas = query("""
            SELECT
                id,
                fecha,
                humedad_suelo,
                luminosidad,
                temperatura_suelo,
                temperatura_aire,
                humedad_aire,
                intervalos
            FROM mediciones
            WHERE id > ?
              AND CAST(strftime('%s', fecha) AS INTEGER) >= ?
              AND CAST(strftime('%s', fecha) AS INTEGER) < ?
            ORDER BY id ASC
        """, (estado["ultimo_id_subido"], inicio, fin))

        cantidad = enviar_lote_ventana(filas, estado)

        # La ventana avanza únicamente después de confirmar todos sus lotes.
        # Si falla una solicitud, se reintenta la ventana en el próximo ciclo.
        estado["ultima_ventana_epoch"] = fin
        guardar_estado(estado)

        inicio_texto = datetime.fromtimestamp(
            inicio, timezone.utc
        ).isoformat()
        fin_texto = datetime.fromtimestamp(
            fin, timezone.utc
        ).isoformat()

        if cantidad:
            print(
                f"[NIVEL 3] Ventana {inicio_texto} a {fin_texto}: "
                f"{cantidad} mediciones individuales enviadas."
            )
        else:
            print(
                f"[NIVEL 3] Ventana {inicio_texto} a {fin_texto}: "
                "sin mediciones para enviar."
            )


# ============================================================
# 8. COMANDOS MQTT Y CONFIRMACIONES
# ============================================================

def enviar_mqtt(sensor, segundos):
    """Envía un intervalo y espera la confirmación MQTT."""

    listo = Event()
    confirmado = Event()
    fallos = []

    cliente = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="agro-sync-" + uuid.uuid4().hex[:8]
    )

    cliente.username_pw_set(MQTT_USER, clave_mqtt)

    # Confirmación de conexión al broker.
    def conectado(cli, ud, flags, reason_code, properties):

        if reason_code.is_failure:

            fallos.append(
                f"Broker rechazó conexión: {reason_code}"
            )

            listo.set()

        else:

            codigo, _ = cli.subscribe(
                "agro/estado/intervalos",
                qos=1
            )

            if codigo != mqtt.MQTT_ERR_SUCCESS:

                fallos.append(
                    "No se pudo suscribir a las confirmaciones"
                )

                listo.set()

    # Confirmación de suscripción.
    def suscrito(cli, ud, mid, reason_codes, properties):

        if any(rc.is_failure for rc in reason_codes):
            fallos.append(
                "Broker rechazó la suscripción"
            )

        listo.set()

    # Mensaje de confirmación del ESP8266.
    def mensaje(cli, ud, msg):

        try:
            d = json.loads(
                msg.payload.decode("utf-8")
            )

            if (
                d.get("sensor") == sensor
                and d.get("segundos") == segundos
                and d.get("aplicado") is True
            ):
                confirmado.set()

        except (ValueError, TypeError, UnicodeDecodeError):
            pass

    cliente.on_connect = conectado
    cliente.on_subscribe = suscrito
    cliente.on_message = mensaje

    comienzo = time.monotonic()

    try:
        cliente.connect(
            MQTT_HOST,
            MQTT_PUERTO,
            30
        )

        cliente.loop_start()

        # Esperamos a estar suscritos antes de publicar.
        if not listo.wait(6) or fallos:

            return (
                "error",
                "; ".join(fallos)
                or "MQTT no confirmó la suscripción"
            )

        print(
            f"[MQTT] Enviando sensor {sensor} = {segundos} s"
        )

        envio = cliente.publish(
            "agro/config/intervalos",
            f"{sensor} {segundos}",
            qos=1,
            retain=False
        )

        envio.wait_for_publish(timeout=5)

        if not envio.is_published():

            return (
                "error",
                "MQTT no confirmó la publicación"
            )

        # Esperar hasta 15 segundos por confirmación.
        if confirmado.wait(15):

            demora = time.monotonic() - comienzo

            return (
                "confirmado",
                f"ACK recibido después de {demora:.1f} s"
            )

        return (
            "sin_confirmacion",
            "No llegó ACK MQTT del ESP8266 en 15 segundos"
        )

    except (OSError, RuntimeError, ValueError) as exc:

        return (
            "error",
            f"Fallo de MQTT: {exc}"
        )

    finally:

        try:
            cliente.disconnect()
            cliente.loop_stop()
        except Exception:
            pass


# ============================================================
# 9. CONSULTAR COMANDOS DEL SERVIDOR
# ============================================================

def procesar_comandos():
    """Busca comandos pendientes en el Nivel 3."""

    pendientes = api(
        "GET",
        "/api/comandos/pendientes"
    )

    # La API devuelve un objeto con la propiedad "comando".
    # Si no hay comandos pendientes, esa propiedad viene como null.
    comando = pendientes.get("comando") if isinstance(pendientes, dict) else None

    if not comando:
        return

    sensor = comando["sensor"]
    segundos = comando["segundos"]

    print(
        f"[NUBE] Comando pendiente: "
        f"sensor {sensor} = {segundos} s"
    )

    resultado, detalle = enviar_mqtt(
        sensor,
        segundos
    )

    # Informar resultado al Nivel 3.
    api(
        "POST",
        f"/api/comandos/{comando['id']}/resultado",
        json={
            "estado": resultado,
            "detalle": detalle
        }
    )

    print(
        f"[NUBE] Resultado: {resultado} ({detalle})"
    )


# ============================================================
# 10. DIAGNÓSTICO DE MOSQUITTO
# ============================================================

def comprobar_mqtt():
    """Comprueba si el broker acepta la conexión.

    No modifica los intervalos ni publica comandos.
    """

    conectado = Event()
    resultado = ["Sin respuesta"]

    cliente = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="agro-diag-" + uuid.uuid4().hex[:8]
    )

    cliente.username_pw_set(
        MQTT_USER,
        clave_mqtt
    )

    def al_conectar(cli, ud, flags, reason_code, properties):

        if not reason_code.is_failure:
            resultado[0] = "OK"
        else:
            resultado[0] = (
                f"RECHAZADO: {reason_code}"
            )

        conectado.set()

    cliente.on_connect = al_conectar

    try:
        cliente.connect(
            MQTT_HOST,
            MQTT_PUERTO,
            5
        )

        cliente.loop_start()

        conectado.wait(3)

        return resultado[0]

    except (OSError, ValueError, RuntimeError) as exc:

        return f"ERROR: {exc}"

    finally:

        try:
            cliente.disconnect()
            cliente.loop_stop()
        except Exception:
            pass


# ============================================================
# 11. DIAGNÓSTICO GENERAL DEL SISTEMA
# ============================================================

def diagnostico(estado):
    """Muestra el estado incluso cuando no hay datos nuevos."""

    hora = datetime.now().astimezone().strftime(
        "%H:%M:%S"
    )

    print(f"\n[DIAG] Chequeo de las {hora}")

    # --------------------------------------------------------
    # Comprobar SQLite
    # --------------------------------------------------------

    try:

        ultima = ultima_lectura_local()

        if ultima is None:

            print(
                "[DIAG][SQLITE] No hay registros."
            )

        else:

            ultimo_id = int(ultima["id"])

            enviado = int(
                estado["ultimo_id_subido"]
            )

            pendientes = max(
                0,
                ultimo_id - enviado
            )

            print(
                f"[DIAG][SQLITE] "
                f"último ID local={ultimo_id}, "
                f"último enviado={enviado}, "
                f"pendientes={pendientes}"
            )

            if enviado > ultimo_id:

                print(
                    "[AVISO][ESTADO] El ID enviado supera "
                    "al ID local. ¿Se recreó agro_local.db?"
                )

            # Revisar antigüedad de la última medición.
            try:

                fecha = datetime.fromisoformat(
                    str(ultima["fecha"]).replace(
                        "Z",
                        "+00:00"
                    )
                )

                if fecha.tzinfo is None:
                    fecha = fecha.replace(
                        tzinfo=timezone.utc
                    )

                antiguedad = (
                    datetime.now(timezone.utc) - fecha
                ).total_seconds()

                if antiguedad > 30:

                    print(
                        f"[AVISO][ORIGEN] Última medición "
                        f"local de hace {int(antiguedad)} s."
                    )

                    print(
                        "[AVISO][ORIGEN] Revisá "
                        "basesdedatos.py, MQTT y ESP8266."
                    )

            except ValueError:

                print(
                    "[AVISO][SQLITE] Fecha de medición "
                    "no reconocida."
                )

    except (sqlite3.Error, OSError) as exc:

        print(
            "[ERROR][SQLITE] No pude consultar SQLite:",
            exc
        )

    # --------------------------------------------------------
    # Comprobar servidor HTTP
    # --------------------------------------------------------

    try:

        respuesta = sesion.get(
            URL + "/api/health",
            timeout=4
        )

        if respuesta.status_code == 200:

            print(
                "[DIAG][SERVIDOR] OK: responde /health"
            )

        else:

            print(
                f"[ERROR][SERVIDOR] HTTP "
                f"{respuesta.status_code}"
            )

    except requests.RequestException as exc:

        print(
            "[ERROR][SERVIDOR] No responde:",
            exc
        )

    # --------------------------------------------------------
    # Comprobar Mosquitto
    # --------------------------------------------------------

    estado_mqtt = comprobar_mqtt()

    print(
        f"[DIAG][MQTT] {estado_mqtt}"
    )

    if estado_mqtt != "OK":

        print(
            "[AVISO][MQTT] Revisá Mosquitto antes "
            "de configurar sensores."
        )

    print("-" * 58)


# ============================================================
# 12. EJECUTAR TAREAS CON MANEJO DE ERRORES
# ============================================================

def ejecutar(etiqueta, funcion, *args):
    """Evita que un fallo temporal cierre el sincronizador."""

    try:

        funcion(*args)

    except (
        requests.RequestException,
        sqlite3.Error,
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError
    ) as exc:

        print(
            f"[ERROR][{etiqueta}] "
            f"{type(exc).__name__}: {exc}"
        )

        print(
            f"[DIAG] Se reintentará {etiqueta} "
            f"en el próximo ciclo."
        )


# ============================================================
# 13. PROGRAMA PRINCIPAL
# ============================================================

def main():

    print(
        "Estación agrícola - "
        "Sincronizador con diagnóstico automático"
    )

    print(
        "Servidor:",
        URL,
        "| Broker local:",
        MQTT_HOST
    )

    print(
        "Envío de mediciones individuales en lotes cada 10 minutos.\n"
        "Diagnóstico automático cada 30 segundos."
    )

    # Recuperar estado anterior.
    estado = leer_estado()

    # Comprobar todo al iniciar.
    diagnostico(estado)

    # El proceso revisa si se cerró una ventana de diez minutos.
    # La revisión frecuente no provoca envíos antes de tiempo.
    t_lotes = 0.0
    t_poll = 0.0

    # Próximo diagnóstico en 30 segundos.
    t_diag = time.monotonic()

    while True:

        ahora = time.monotonic()

        # Enviar todas las lecturas individuales de la ventana cerrada.
        if ahora - t_lotes >= CADA_REVISION_LOTES:

            t_lotes = ahora

            ejecutar(
                "LOTE 10 MIN",
                consolidar_y_subir,
                estado
            )

        # Consultar configuraciones pendientes.
        if ahora - t_poll >= CADA_COMANDOS:

            t_poll = ahora

            ejecutar(
                "COMANDOS",
                procesar_comandos
            )

        # Mostrar estado general.
        if ahora - t_diag >= CADA_DIAGNOSTICO:

            t_diag = ahora

            diagnostico(estado)

        time.sleep(1)


# ============================================================
# 14. INICIO
# ============================================================

if __name__ == "__main__":

    try:
        main()

    except KeyboardInterrupt:

        print(
            "\nSincronización detenida por el usuario."
        )
