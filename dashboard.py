"""Estación Agrícola IoT - Dashboard local con análisis metrológico.

Laboratorio Final Integrador, Instrumentación y Medidas Eléctricas (UTEC).
Usa el SQLite que llena basesdedatos.py y Mosquitto local para enviar comandos.

Requiere: streamlit, pandas, plotly, paho-mqtt.
Iniciar: python -m streamlit run dashboard.py
Credencial: .streamlit/secrets.toml -> mqtt_password = "..."

NOTA METROLÓGICA:
  * DS18B20 y HW-507: bandas de precisión de ficha, solo en su rango válido.
  * HW-103 y LDR: los históricos muestran cuantización IDEAL del ADC.
  * Los ensayos originales muestran dispersión experimental por condición.
  * Lecturas analógicas en cuentas ADC; no se interpretan como % de suelo o lux.
"""

import json
import math
import os
import sqlite3
import statistics
import uuid
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from threading import Event

import pandas as pd
import plotly.graph_objects as go
import paho.mqtt.client as mqtt
import streamlit as st


# ============================================================
# 1. CONFIGURACIÓN DEL PROYECTO EXISTENTE
# ============================================================
st.set_page_config(
    page_title="Estación Agrícola IoT | UTEC",
    page_icon="🌱",
    layout="wide",
    initial_sidebar_state="expanded",
)

CARPETA = Path(__file__).resolve().parent
DB = CARPETA / "agro_local.db"
BROKER = "172.20.10.9"  # Streamlit local y Mosquitto en la misma PC
PUERTO = 1883
USUARIO = "agro"
TOPICO_CONFIG = "agro/config/intervalos"
TOPICO_ACK = "agro/estado/intervalos"
TZ_UY = timezone(timedelta(hours=-3))

# Sensores físicos. El HW-507 produce dos variables.
SENSORES = {
    "Humedad del suelo · HW-103": 1,
    "Luminosidad · LDR de 2 patas": 2,
    "Temperatura del suelo · DS18B20": 3,
    "Ambiente · HW-507 (temperatura y humedad)": 4,
}

# La variable 'banda' es tolerancia instrumental de referencia, NO siempre
# incertidumbre total. Para los analógicos es solo cuantización ideal del ADC.
VARIABLES = {
    "temperatura_suelo": {
        "nombre": "Temperatura del suelo", "unidad": "°C",
        "banda": 0.5, "rango": (-10, 85), "origen": "DS18B20: exactitud de ficha",
        "color": "#f4a340", "decimales": 1,
    },
    "temperatura_aire": {
        "nombre": "Temperatura ambiente", "unidad": "°C",
        "banda": 2.0, "rango": (0, 50), "origen": "HW-507: exactitud de ficha",
        "color": "#40b6e8", "decimales": 0,
    },
    "humedad_aire": {
        "nombre": "Humedad relativa ambiente", "unidad": "%HR",
        "banda": 5.0, "rango": (20, 90), "origen": "HW-507: exactitud de ficha",
        "color": "#32c78a", "decimales": 0,
    },
    "humedad_suelo": {
        "nombre": "Humedad del suelo (señal eléctrica)", "unidad": "ADC",
        "banda": 0.5, "rango": (0, 1023), "origen": "Solo cuantización ideal ADC",
        "color": "#a58cf1", "decimales": 0,
    },
    "luminosidad": {
        "nombre": "Luminosidad (señal eléctrica)", "unidad": "ADC",
        "banda": 0.5, "rango": (0, 1023), "origen": "Solo cuantización ideal ADC",
        "color": "#f5cb52", "decimales": 0,
    },
}

FUENTES = {
    "DS18B20": "https://www.analog.com/media/en/technical-documentation/data-sheets/ds18b20.pdf",
    "HW-507": "https://www.szhwmake.com/prod_view.aspx?FId=t3%3A77%3A3&Id=412&TypeId=77",
    "HW-103 (ficha de referencia HW-103A)": "https://new.sitelec.org/themes/arduino/hw080_hw103/hw_103.pdf",
    "LDR (GL5528, modelo de referencia, no identificado)": "https://cdn.sparkfun.com/datasheets/Sensors/LightImaging/SEN-09088.pdf",
}


# ============================================================
# ENSAYOS REALIZADOS CON NANO: VALORES SIN FILTRAR, 1 Hz
# Registros transcritos de las pruebas del usuario.
# No es una calibración en % real de suelo ni en lux.
# ============================================================
ENSAYOS = {
    "HW-103": {
        "Tierra seca": [518, 518, 518, 519, 520, 520, 521, 521, 522, 522,
                        523, 524, 524, 525, 526, 526, 526, 527, 528, 528,
                        528, 529, 529, 529, 530, 531, 531, 532, 532, 533],
        "Tierra semihúmeda": [430, 432, 434, 435, 437, 438, 439, 440, 441, 442, 443],
        "Tierra muy húmeda": [262, 264, 264, 265, 266, 266, 268, 269, 270, 270],
        "Sonda al aire (saturada)": [1023] * 15,
    },
    "LDR": {
        "Linterna": [930, 914, 906, 915, 921, 919, 917, 917, 916, 916,
                     916, 916, 912, 910, 915, 911, 913, 913, 915, 917,
                     917, 914, 917, 913, 920, 920, 918, 921, 921, 921],
        "LDR tapada (mediciones 8 a 30)": [172, 182, 175, 175, 178, 176, 177, 179,
                                           175, 178, 180, 177, 180, 177, 176, 177,
                                           179, 178, 179, 179, 180, 182, 180],
        "Luz ambiental": [415, 429, 419, 430, 421, 423, 432, 432, 432, 432,
                          433, 432, 432, 432, 432, 432, 433, 433, 433, 433,
                          432, 432, 433, 433, 432, 432, 432, 432, 433, 432],
    },
}


def estadisticas_ensayo(valores):
    """Descriptivas observadas; uA preliminar si existen correlación/deriva."""
    n = len(valores)
    promedio = statistics.mean(valores)
    s = statistics.stdev(valores) if n > 1 else float('nan')
    return {
        "n": n, "media": promedio, "s": s,
        "minimo": min(valores), "maximo": max(valores),
        "rango": max(valores) - min(valores),
        "u_media": s / math.sqrt(n) if n > 1 else float('nan'),
        "deriva": valores[-1] - valores[0],
    }


def crear_tabla_ensayos():
    filas = []
    for sensor, condiciones in ENSAYOS.items():
        for condicion, serie in condiciones.items():
            e = estadisticas_ensayo(serie)
            filas.append({
                "Sensor": sensor,
                "Condición": condicion,
                "n": e["n"],
                "Media (ADC)": round(e["media"], 2),
                "s muestral (ADC)": round(e["s"], 2),
                "uA media preliminar (ADC)": round(e["u_media"], 2),
                "Mínimo": e["minimo"],
                "Máximo": e["maximo"],
                "Rango": e["rango"],
                "Cambio inicio-fin": e["deriva"],
            })
    return pd.DataFrame(filas)


def grafico_ensayo(sensor):
    """Curvas por condición, bandas ±s alrededor de su propia media."""
    fig = go.Figure()
    colores = ["#8b5cf6", "#22c55e", "#38bdf8", "#eab308"]
    for i, (condicion, serie) in enumerate(ENSAYOS[sensor].items()):
        # Al aire: datos saturados, se grafica el punto sin dar falsa precisión.
        x = list(range(1, len(serie)+1))
        e = estadisticas_ensayo(serie)
        color = colores[i % len(colores)]
        fig.add_trace(go.Scatter(
            x=x, y=serie, mode="lines+markers", name=condicion,
            line={"color": color, "width": 2}, marker={"size": 5},
            hovertemplate="Muestra %{x}<br>%{y} ADC<extra>%{fullData.name}</extra>"
        ))
        if not (sensor == "HW-103" and "aire" in condicion):
            # Banda de dispersión observada: no es límite de exactitud.
            fig.add_trace(go.Scatter(
                x=x, y=[e["media"]+e["s"]]*len(x), mode="lines",
                line={"width": 0}, showlegend=False, hoverinfo="skip",
                legendgroup=condicion,
            ))
            fig.add_trace(go.Scatter(
                x=x, y=[e["media"]-e["s"]]*len(x), mode="lines",
                line={"width": 0}, fill="tonexty", fillcolor=rgba(color, 0.11),
                showlegend=False, hoverinfo="skip", legendgroup=condicion,
            ))
    fig.update_layout(
        template="plotly_dark", height=400,
        margin={"l": 8, "r": 8, "t": 12, "b": 20},
        xaxis_title="Número de medición", yaxis_title="ADC (cuentas)",
        legend={"orientation": "h", "y": 1.24},
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        hovermode="closest",
    )
    st.plotly_chart(fig, use_container_width=True, config={"displaylogo": False})


# ============================================================
# 2. FUNCIONES DE DATOS / METROLOGÍA
# ============================================================
def consultar(sql, parametros=()):
    with closing(sqlite3.connect(DB, timeout=5)) as conexion:
        return pd.read_sql_query(sql, conexion, params=parametros)


def texto_medida(valor, variable):
    if pd.isna(valor):
        return "Sin dato"
    especificacion = VARIABLES[variable]
    return f"{float(valor):.{especificacion['decimales']}f} {especificacion['unidad']}"


def leer_intervalos(fila):
    try:
        valores = json.loads(fila["intervalos"])
        if not isinstance(valores, list) or len(valores) != 4:
            return None
        valores = [int(x) for x in valores]
        if not all(1 <= x <= 60 for x in valores):
            return None
        return valores
    except (KeyError, ValueError, TypeError):
        return None


def rgba(hexadecimal, opacidad=0.16):
    color = hexadecimal.lstrip("#")
    r, g, b = (int(color[i:i + 2], 16) for i in (0, 2, 4))
    return f"rgba({r},{g},{b},{opacidad})"


def agregar_variable(figura, datos, campo):
    """Dibuja el valor más los límites ±a en el rango especificado."""
    esp = VARIABLES[campo]
    valores = pd.to_numeric(datos[campo], errors="coerce")
    valido = valores.between(*esp["rango"]) & valores.notna()
    inferior = (valores - esp["banda"]).where(valido)
    superior = (valores + esp["banda"]).where(valido)
    if campo == "humedad_aire":
        inferior = inferior.clip(lower=0)
        superior = superior.clip(upper=100)
    if campo in ("humedad_suelo", "luminosidad"):
        inferior = inferior.clip(lower=0)
        superior = superior.clip(upper=1023)

    tiempos = datos["fecha_local"]
    figura.add_trace(go.Scatter(
        x=tiempos, y=inferior, mode="lines", line={"width": 0},
        showlegend=False, hoverinfo="skip", legendgroup=campo,
        connectgaps=False,
    ))
    figura.add_trace(go.Scatter(
        x=tiempos, y=superior, mode="lines", line={"width": 0},
        fill="tonexty", fillcolor=rgba(esp["color"]),
        showlegend=False, hoverinfo="skip", legendgroup=campo,
        connectgaps=False,
    ))
    figura.add_trace(go.Scatter(
        x=tiempos, y=valores, mode="lines", connectgaps=False,
        name=esp["nombre"], legendgroup=campo,
        line={"color": esp["color"], "width": 2},
        hovertemplate="%{x|%d/%m %H:%M:%S}<br>%{y:.2f} " + esp["unidad"] + "<extra>%{fullData.name}</extra>",
    ))


def dibujar(datos, campos, unidad):
    fig = go.Figure()
    for campo in campos:
        agregar_variable(fig, datos, campo)
    fig.update_layout(
        template="plotly_dark",
        height=335,
        margin={"l": 8, "r": 8, "t": 12, "b": 12},
        hovermode="x unified",
        legend={"orientation": "h", "y": 1.12, "x": 0},
        yaxis={"title": unidad, "zeroline": False, "gridcolor": "rgba(148,163,184,0.14)"},
        xaxis={"tickformat": "%d/%m %H:%M", "gridcolor": "rgba(148,163,184,0.10)"},
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    st.plotly_chart(fig, use_container_width=True, config={"displaylogo": False})


# ============================================================
# 3. CONFIGURACIÓN MQTT - CONSERVA LA LÓGICA QUE YA FUNCIONA
# ============================================================
def enviar_intervalo(sensor, segundos):
    try:
        clave = st.secrets["mqtt_password"]
    except Exception:
        clave = os.environ.get("MQTT_PASSWORD")
    if not clave:
        return False, "Falta la clave mqtt_password en .streamlit/secrets.toml."

    suscripcion_lista = Event()
    confirmado = Event()
    fallos = []
    cliente = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="agro-streamlit-" + uuid.uuid4().hex[:8],
    )
    cliente.username_pw_set(USUARIO, clave)

    def al_conectar(cli, userdata, flags, codigo, properties):
        if codigo.is_failure:
            fallos.append(f"Conexión MQTT rechazada: {codigo}")
            suscripcion_lista.set()
            return
        resultado, _ = cli.subscribe(TOPICO_ACK, qos=1)
        if resultado != mqtt.MQTT_ERR_SUCCESS:
            fallos.append("No se pudo solicitar la suscripción.")
            suscripcion_lista.set()

    def al_suscribir(cli, userdata, mid, codigos, properties):
        if any(c.is_failure for c in codigos):
            fallos.append("El broker rechazó la suscripción.")
        suscripcion_lista.set()

    def al_recibir(cli, userdata, mensaje):
        try:
            respuesta = json.loads(mensaje.payload.decode("utf-8"))
            if (respuesta.get("sensor") == sensor
                    and respuesta.get("segundos") == segundos
                    and respuesta.get("aplicado") is True):
                confirmado.set()
        except (ValueError, TypeError, UnicodeDecodeError):
            return

    cliente.on_connect = al_conectar
    cliente.on_subscribe = al_suscribir
    cliente.on_message = al_recibir
    try:
        cliente.connect(BROKER, PUERTO, 30)
        cliente.loop_start()
        if not suscripcion_lista.wait(5):
            return False, "No se pudo confirmar la suscripción MQTT."
        if fallos:
            return False, fallos[0]
        envio = cliente.publish(TOPICO_CONFIG, f"{sensor} {segundos}", qos=1, retain=False)
        if envio.rc != mqtt.MQTT_ERR_SUCCESS:
            return False, "No se pudo enviar el comando."
        envio.wait_for_publish(timeout=4)
        if not envio.is_published():
            return False, "No se confirmó la publicación."
        if confirmado.wait(12):
            return True, f"Sensor {sensor}: intervalo de {segundos} s confirmado por el Nano."
        return False, "Se envió el comando, pero no llegó la confirmación del Nano."
    except (OSError, RuntimeError, ValueError) as error:
        return False, f"Error MQTT: {error}"
    finally:
        cliente.disconnect()
        cliente.loop_stop()


# ============================================================
# 4. BARRA LATERAL: FECHAS Y CONFIGURACIÓN
# ============================================================
st.sidebar.title("🌱 Estación agrícola")
st.sidebar.caption("Laboratorio IoT · UTEC")
st.sidebar.info("Visualización actualizada cada 5 segundos")

limite = st.sidebar.selectbox(
    "Registros máximos en las gráficas", [100, 250, 500, 1000, 3000, 5000], index=2,
)

hoy = datetime.now(TZ_UY).date()
primera_fecha = hoy
ultima_fecha = hoy

if DB.exists():
    try:
        fechas = consultar("SELECT MIN(fecha) AS primera, MAX(fecha) AS ultima FROM mediciones")
        if not fechas.empty:
            primera = pd.to_datetime(fechas.iloc[0]["primera"], utc=True, errors="coerce")
            ultima = pd.to_datetime(fechas.iloc[0]["ultima"], utc=True, errors="coerce")
            if pd.notna(primera) and pd.notna(ultima):
                primera_fecha = primera.tz_convert(TZ_UY).date()
                ultima_fecha = max(hoy, ultima.tz_convert(TZ_UY).date())
    except (sqlite3.Error, pd.errors.DatabaseError):
        pass

st.sidebar.divider()
st.sidebar.subheader("Consulta histórica")
fecha_desde = st.sidebar.date_input(
    "Desde", value=max(primera_fecha, ultima_fecha - timedelta(days=6)),
    min_value=primera_fecha, max_value=ultima_fecha,
)
fecha_hasta = st.sidebar.date_input(
    "Hasta", value=ultima_fecha, min_value=primera_fecha, max_value=ultima_fecha,
)
if fecha_desde > fecha_hasta:
    st.sidebar.error("La fecha inicial es posterior a la final.")
    st.stop()

inicio_utc = datetime.combine(fecha_desde, time.min, TZ_UY).astimezone(timezone.utc)
fin_utc = datetime.combine(fecha_hasta + timedelta(days=1), time.min, TZ_UY).astimezone(timezone.utc)

st.sidebar.divider()
st.sidebar.subheader("Configuración remota")
st.sidebar.caption("PC → Mosquitto → ESP8266 → Nano")
with st.sidebar.form("configuracion_remota"):
    sensor_elegido = st.selectbox("Sensor", list(SENSORES))
    segundos_elegidos = st.number_input(
        "Nuevo intervalo (segundos)", min_value=1, max_value=60, value=5, step=1,
    )
    aplicar = st.form_submit_button("Aplicar configuración", use_container_width=True)

if aplicar:
    numero = SENSORES[sensor_elegido]
    if numero == 4 and segundos_elegidos < 3:
        st.sidebar.error("El HW-507 necesita un intervalo mínimo de 3 s en nuestro programa.")
    else:
        with st.sidebar:
            with st.spinner("Esperando confirmación desde el Arduino..."):
                ok, resultado = enviar_intervalo(numero, int(segundos_elegidos))
        st.session_state["resultado_config"] = (ok, resultado, datetime.now(TZ_UY))

if "resultado_config" in st.session_state:
    ok, resultado, momento = st.session_state["resultado_config"]
    if ok:
        st.sidebar.success(resultado)
        st.sidebar.caption("Última confirmación observada: " + momento.strftime("%d/%m/%Y %H:%M:%S"))
    else:
        st.sidebar.warning(resultado)


# ============================================================
# 5. DASHBOARD: VISTA ACTUAL, HISTÓRICOS, METROLOGÍA
# ============================================================
st.title("🌱 Estación Agrícola IoT")
st.caption("Arduino Nano → ESP8266 (I2C) → Mosquitto → SQLite → Streamlit")
st.caption("Vista LOCAL del laboratorio. La publicación y control desde la nube son una etapa pendiente.")


@st.fragment(run_every="5s")
def panel():
    if not DB.exists():
        st.error("No existe agro_local.db junto a dashboard.py. Ejecutá basesdedatos.py.")
        return
    try:
        recientes = consultar("SELECT * FROM mediciones ORDER BY id DESC LIMIT 1")
        historicos = consultar(
            """SELECT * FROM mediciones
               WHERE julianday(fecha) >= julianday(?)
                 AND julianday(fecha) < julianday(?)
               ORDER BY id DESC LIMIT ?""",
            (inicio_utc.isoformat(), fin_utc.isoformat(), limite),
        )
        cantidad = consultar(
            """SELECT COUNT(*) AS total FROM mediciones
               WHERE julianday(fecha) >= julianday(?)
                 AND julianday(fecha) < julianday(?)""",
            (inicio_utc.isoformat(), fin_utc.isoformat()),
        )
    except (sqlite3.Error, pd.errors.DatabaseError) as exc:
        st.error(f"No se pudo consultar la base SQLite: {exc}")
        return

    if recientes.empty:
        st.warning("Todavía no hay datos guardados. Verificá basesdedatos.py.")
        return

    reciente = recientes.iloc[0]
    instante = pd.to_datetime(reciente["fecha"], utc=True, errors="coerce")
    intervalos = leer_intervalos(reciente)

    tab_inicio, tab_historico, tab_metro, tab_ensayos = st.tabs(
        ["📡 Monitor actual", "📈 Históricos", "📏 Metrología", "🔬 Ensayos HW-103 y LDR"]
    )

    with tab_inicio:
        st.subheader("Mediciones actuales")
        columnas = st.columns(5)
        canales = [
            ("HW-103 · Suelo", "humedad_suelo"),
            ("LDR · Luz", "luminosidad"),
            ("DS18B20 · Suelo", "temperatura_suelo"),
            ("HW-507 · Temp.", "temperatura_aire"),
            ("HW-507 · HR", "humedad_aire"),
        ]
        for col, (nombre, key) in zip(columnas, canales):
            col.metric(nombre, texto_medida(reciente[key], key))

        if pd.notna(instante):
            instante_local = instante.tz_convert(TZ_UY)
            antiguedad = (datetime.now(timezone.utc) - instante.to_pydatetime()).total_seconds()
            st.caption("Último registro guardado: " + instante_local.strftime("%d/%m/%Y %H:%M:%S") + " (Uruguay)")
            if antiguedad > 20:
                st.warning("No se guardaron datos durante los últimos 20 segundos. Revisá basesdedatos.py, Mosquitto o el ESP8266.")
            else:
                st.success("Registro local actualizado recientemente.")
        else:
            st.warning("La fecha del último registro no se puede interpretar.")

        st.divider()
        st.subheader("Intervalos configurados en el Nano")
        if intervalos:
            nombres = ["HW-103", "LDR", "DS18B20", "HW-507"]
            for col, nombre, t in zip(st.columns(4), nombres, intervalos):
                col.metric(nombre, f"{t} s")
        else:
            st.warning("No se pudieron leer los cuatro intervalos del último registro.")
        st.caption("El HW-507 mide temperatura y humedad con el mismo intervalo.")
        st.info("El ESP8266 publica cada ~3 s, pero cada sensor se mide según su propio intervalo. Los registros repetidos no son mediciones físicas independientes.")

    with tab_historico:
        st.subheader("Histórico con bandas de error")
        st.caption(f"Filtro: {fecha_desde:%d/%m/%Y} a {fecha_hasta:%d/%m/%Y} · "
                   f"{len(historicos)} registros mostrados de {int(cantidad.iloc[0]['total'])} del período")
        if historicos.empty:
            st.info("No hay mediciones en el período seleccionado.")
        else:
            datos = historicos.sort_values("id").copy()
            datos["fecha_local"] = (
                pd.to_datetime(datos["fecha"], errors="coerce", utc=True)
                .dt.tz_convert(TZ_UY).dt.tz_localize(None)
            )
            datos = datos.dropna(subset=["fecha_local"])
            izquierda, derecha = st.columns(2)
            with izquierda:
                st.markdown("**Temperaturas (°C)**")
                dibujar(datos, ["temperatura_suelo", "temperatura_aire"], "°C")
                st.markdown("**Humedad del suelo · HW-103 (ADC)**")
                dibujar(datos, ["humedad_suelo"], "ADC")
            with derecha:
                st.markdown("**Humedad ambiental · HW-507 (%HR)**")
                dibujar(datos, ["humedad_aire"], "%HR")
                st.markdown("**Luminosidad · LDR (ADC)**")
                dibujar(datos, ["luminosidad"], "ADC")

            st.caption(
                "Bandas: DS18B20 ±0,5 °C; HW-507 ±2 °C y ±5 puntos %HR "
                "(solo dentro de sus rangos especificados). HW-103 y LDR ±0,5 ADC: "
                "cuantización ideal, NO exactitud del sensor. No se convierten valores a % de suelo ni lux."
            )
            st.divider()
            st.markdown("**Registros del período seleccionado**")
            st.dataframe(
                datos.sort_values("fecha_local", ascending=False).drop(columns=["fecha_local"]),
                use_container_width=True, hide_index=True,
            )
            st.download_button(
                "Descargar período filtrado (CSV)",
                data=datos.to_csv(index=False).encode("utf-8-sig"),
                file_name="agro_mediciones_filtradas.csv", mime="text/csv",
            )

    with tab_metro:
        st.subheader("Especificaciones e incertidumbre instrumental")
        st.caption("Una tolerancia ±a no es lo mismo que la incertidumbre estándar. "
                   "Para ilustrarla se asume distribución rectangular: u = a / √3.")
        filas = [
            ["DS18B20", "Temperatura suelo", "0,0625 °C interna; 0,1 °C transmitida", "±0,5 °C", "0,289 °C", "−10 a 85 °C", "Ficha del sensor"],
            ["HW-507", "Temperatura aire", "1 °C", "±2 °C", "1,155 °C", "0 a 50 °C", "Ficha del módulo"],
            ["HW-507", "Humedad aire", "1 punto %HR", "±5 puntos %HR", "2,887 puntos %HR", "20 a 90 %HR", "Ficha del módulo"],
            ["HW-103 + ADC", "Señal de suelo", "1 cuenta ADC", "±0,5 cuenta", "0,289 cuenta", "0 a 1023", "Solo ADC; sin exactitud de suelo"],
            ["LDR + ADC", "Señal lumínica", "1 cuenta ADC", "±0,5 cuenta", "0,289 cuenta", "0 a 1023", "Solo ADC; sin exactitud en lux"],
        ]
        st.dataframe(pd.DataFrame(filas, columns=[
            "Sensor", "Variable", "Resolución", "Banda ±a", "u rectangular", "Rango válido", "Alcance de banda"
        ]), use_container_width=True, hide_index=True)
        st.markdown("**Cálculo a partir de las especificaciones del DS18B20 y HW-507**")
        st.code(
            "DS18B20 (−10 a 85 °C): ±0,5 °C → u = 0,5 / √3 = 0,289 °C\n"
            "HW-507 temperatura (0 a 50 °C): ±2 °C → u = 2 / √3 = 1,155 °C\n"
            "HW-507 humedad (20–90 %HR): ±5 %HR → u = 5 / √3 = 2,887 puntos %HR\n"
            "Hipótesis: incertidumbre estándar tipo B con distribución rectangular.\n"
            "La banda en los gráficos es ±a de ficha; NO es ±u ni cobertura del 95%.",
            language="text",
        )
        st.caption(
            "DS18B20: resolución programada de 12 bits = 0,0625 °C; el firmware envía décimas de °C. "
            "La tolerancia ±0,5 °C del fabricante contempla la conversión interna. "
            "HW-507: resolución indicada 1 °C y 1 punto %HR. "
            "No añadimos esas resoluciones como errores independientes sin justificación."
        )
        st.warning(
            "HW-103 y LDR: ±0,5 ADC es únicamente el error de cuantización ideal del conversor. "
            "No incluye ruido, alimentación/referencia, tolerancia de la resistencia de 10 kΩ, "
            "variaciones del suelo ni características no lineales del LDR. Requieren caracterización para una incertidumbre total."
        )
        st.markdown("**Ejemplo de propagación: diferencia de temperaturas**")
        st.caption(
            "Magnitud derivada ΔT = T_suelo − T_aire. Su incertidumbre es una ESTIMACIÓN "
            "con las dos tolerancias de ficha y suponiendo errores independientes."
        )
        t_suelo = reciente.get("temperatura_suelo")
        t_aire = reciente.get("temperatura_aire")
        u_suelo = 0.5 / math.sqrt(3)
        u_aire = 2.0 / math.sqrt(3)
        u_delta = math.sqrt(u_suelo ** 2 + u_aire ** 2)
        if pd.notna(t_suelo) and pd.notna(t_aire):
            delta = float(t_suelo) - float(t_aire)
            c1, c2, c3 = st.columns(3)
            c1.metric("ΔT actual (°C)", f"{delta:+.1f}")
            c2.metric("u(ΔT) estándar (°C)", f"{u_delta:.2f}")
            c3.metric("U ≈ 2u (°C)", f"{2*u_delta:.2f}")
        else:
            st.info("ΔT no disponible: falta alguna temperatura válida.")
        st.code(
            "ΔT = T_suelo − T_aire\n"
            "u(ΔT) = √[u(T_suelo)² + u(T_aire)²]\n"
            "u(ΔT) = √[(0,5/√3)² + (2/√3)²] = 1,190 °C\n"
            "U(ΔT) ≈ 2 × 1,190 = 2,380 °C (k=2, aproximado)",
            language="text",
        )
        st.markdown("**ADC del Arduino Nano (10 bits)**")
        st.code(
            "Niveles = 2^10 = 1024\n"
            "q = Vref / 1024\n"
            "Si Vref nominal = 5 V: q = 4,883 mV/cuenta\n"
            "a_ADC = ±0,5 cuenta = ±2,441 mV (ideal)\n"
            "u_ADC = 0,5 / sqrt(3) = 0,289 cuenta",
            language="text",
        )

        st.markdown("**Ejemplo de propagación de errores: ADC → voltaje**")
        st.caption("Este cálculo es de la tensión de entrada, NO convierte el HW-103 a humedad real ni la LDR a lux.")
        col_a, col_b = st.columns(2)
        with col_a:
            vref = st.number_input("Vref de cálculo (V)", min_value=0.1, max_value=5.5, value=5.0, step=0.01, format="%.2f", key="vref_metrologia")
        with col_b:
            u_vref = st.number_input("Incertidumbre estándar de Vref (V)", min_value=0.0, max_value=1.0, value=0.0, step=0.001, format="%.3f", key="uvref_metrologia")
        muestras = []
        for campo, nombre in [("humedad_suelo", "HW-103"), ("luminosidad", "LDR")]:
            numero = reciente.get(campo)
            if pd.notna(numero):
                numero = float(numero)
                tension = numero * vref / 1024
                u_adc = 0.5 / math.sqrt(3)
                u_tension = math.sqrt((vref / 1024 * u_adc)**2 + (numero / 1024 * u_vref)**2)
                muestras.append({"Canal": nombre, "N (ADC)": round(numero, 1),
                                 "Tensión estimada (V)": round(tension, 4),
                                 "u(V) estimada (V)": round(u_tension, 5)})
        st.dataframe(pd.DataFrame(muestras), use_container_width=True, hide_index=True)
        st.code(
            "V = N · Vref / 1024\n"
            "u(V) = sqrt((Vref/1024 · u(N))² + (N/1024 · u(Vref))²)", language="text"
        )
        if u_vref == 0:
            st.caption("u(Vref)=0 es una hipótesis ideal, NO una medición: la incertidumbre total real será mayor o igual que la estimación por cuantización.")
        else:
            st.caption("El valor de u(Vref) debe justificarse con mediciones o especificaciones, no elegirse arbitrariamente para el informe.")

        st.markdown("**Nyquist y representatividad del muestreo**")
        if intervalos:
            n_filas = []
            for nombre, periodo in zip(["HW-103", "LDR", "DS18B20", "HW-507"], intervalos):
                n_filas.append({
                    "Sensor": nombre, "T (s)": periodo,
                    "fs (Hz)": round(1 / periodo, 5),
                    "f_Nyquist (Hz)": round(1 / (2 * periodo), 5),
                    "Muestras teóricas / 10 min": round(600 / periodo, 1),
                })
            st.dataframe(pd.DataFrame(n_filas), use_container_width=True, hide_index=True)
        st.caption("fs = 1/T y f_Nyquist = fs/2, solo como referencia teórica para señales limitadas en frecuencia. "
                   "N≈600/T supone funcionamiento continuo: el histórico MQTT de 3 s puede repetir valores y no demuestra N muestras independientes. "
                   "La representatividad debe justificarse con ensayos de repetibilidad y el tiempo de respuesta de cada sensor.")

        with st.expander("Fuentes y limitaciones de las especificaciones"):
            for nombre, url in FUENTES.items():
                st.markdown(f"- [{nombre}]({url})")
            st.markdown(
                "- **LDR:** la GL5528 es una referencia documental de una LDR de 2 patas, "
                "NO una identificación demostrada de la unidad usada. Sus datos de catálogo "
                "no establecen exactitud en lux para el montaje real.\n"
                "- **HW-103:** la ficha HW-103A es una referencia de funcionamiento del módulo resistivo, "
                "no una garantía de exactitud de humedad. El PDF de CAP-XX sobre supercondensadores HW103 **no aplica**.\n"
                "- **DS18B20:** el ±0,5 °C describe el elemento sensor en su rango especificado; "
                "el encapsulado y la instalación pueden añadir efectos.\n"
                "- **HW-507:** la resolución documentada es 1 °C y 1 %HR, aunque la salida del sistema "
                "esté formateada con decimales."
            )

    with tab_ensayos:
        st.subheader("Repetibilidad experimental: HW-103 y LDR")
        st.caption(
            "Datos reales medidos con un programa de ensayo de Arduino Nano: ADC directo, "
            "una lectura por segundo y sin filtrado EMA. "
            "Estas series NO son las mediciones históricas filtradas que envía el firmware IoT."
        )
        st.dataframe(crear_tabla_ensayos(), use_container_width=True, hide_index=True)
        st.warning(
            "ATENCIÓN: varios ensayos muestran deriva o adaptación (por ejemplo, tierra seca: 518→533 ADC). "
            "La desviación estándar s representa la dispersión total observada, no el error absoluto "
            "ni una precisión válida para todo el rango. uA=s/√n es PRELIMINAR si hay correlación. "
            "1023 ADC al aire indica saturación: s=0 no significa incertidumbre nula."
        )
        a, b = st.columns(2)
        with a:
            st.markdown("**HW-103 · Suelo**")
            grafico_ensayo("HW-103")
            st.caption(
                "Seca: n=30, media 525,33, s=4,65 ADC. Semihúmeda: "
                "n=11, media 437,36, s=4,20 ADC. Muy húmeda: n=10, "
                "media 266,40, s=2,76 ADC. Sonda al aire: 15 valores 1023 (saturación)."
            )
        with b:
            st.markdown("**LDR de dos patas · Luz**")
            grafico_ensayo("LDR")
            st.caption(
                "Linterna: n=30, media 916,37, s=4,38 ADC. "
                "Tapada: n=23 (solo muestras 8 a 30), media 177,87, s=2,40 ADC. "
                "Ambiental: n=30, media 430,43, s=4,58 ADC."
            )
        st.caption(
            "Franjas en esta pestaña = media experimental ± una desviación estándar muestral (s) "
            "de cada condición. No son bandas de precisión de catálogo ni intervalos de confianza."
        )
        st.markdown("**Relación entre ensayos, cuantización e incertidumbre**")
        st.code(
            "Media: x̄ = (x1 + ... + xn) / n\n"
            "Desviación muestral: s = √[Σ(xi − x̄)² / (n − 1)]\n"
            "uA de la media ≈ s / √n (solo si las lecturas son independientes y estacionarias)\n"
            "IMPORTANTE: s ya contiene la cuantización observada. No sumar uADC otra vez sin modelarlo.",
            language="text"
        )
        st.info(
            "No calculamos humedad de suelo en % ni luz en lux: no hay patrones de calibración "
            "que permitan convertir estas series ADC a unidades físicas con exactitud conocida. "
            "La tierra seca, semihúmeda y muy húmeda fueron condiciones cualitativas."
        )
        filas_raw = []
        for sensor, condiciones in ENSAYOS.items():
            for condicion, serie in condiciones.items():
                inicio_muestra = 8 if sensor == "LDR" and condicion.startswith("LDR tapada") else 1
                for indice, lectura in enumerate(serie, inicio_muestra):
                    filas_raw.append({
                        "sensor": sensor, "condicion": condicion,
                        "numero_medicion": indice, "adc": lectura,
                    })
        st.download_button(
            "Descargar ensayos experimentales (CSV)",
            data=pd.DataFrame(filas_raw).to_csv(index=False).encode("utf-8-sig"),
            file_name="ensayos_hw103_ldr.csv", mime="text/csv",
        )


panel()
