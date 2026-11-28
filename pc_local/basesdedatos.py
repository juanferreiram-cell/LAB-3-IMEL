import json
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from getpass import getpass
import paho.mqtt.client as mqtt

# Base de datos en la misma carpeta
ruta = Path(__file__).with_name("agro_local.db")
db = sqlite3.connect(ruta)

db.execute("""
CREATE TABLE IF NOT EXISTS mediciones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    humedad_suelo INTEGER,
    luminosidad INTEGER,
    temperatura_suelo REAL,
    temperatura_aire REAL,
    humedad_aire REAL,
    intervalos TEXT
)
""")
db.commit()

def conectado(client, userdata, flags, reason_code, properties):
    if reason_code == 0:
        print("MQTT conectado")
        client.subscribe("agro/mediciones")
    else:
        print("Error MQTT:", reason_code)

def recibir(client, userdata, msg):
    try:
        datos = json.loads(msg.payload.decode("utf-8"))

        db.execute("""
        INSERT INTO mediciones (
            fecha, humedad_suelo, luminosidad,
            temperatura_suelo, temperatura_aire,
            humedad_aire, intervalos
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            datetime.now(timezone.utc).isoformat(),
            datos.get("humedad_suelo_adc"),
            datos.get("luminosidad_adc"),
            datos.get("temperatura_suelo_c"),
            datos.get("temperatura_aire_c"),
            datos.get("humedad_aire_pct"),
            json.dumps(datos.get("intervalos_s"))
        ))

        db.commit()
        print("Medicion guardada:", datos)

    except (ValueError, TypeError, sqlite3.Error) as e:
        print("Error guardando medicion:", e)

cliente = mqtt.Client(
    mqtt.CallbackAPIVersion.VERSION2,
    client_id="agro-db-local"
)

clave = getpass("Contrasena MQTT: ")
cliente.username_pw_set("agro", clave)
cliente.on_connect = conectado
cliente.on_message = recibir

print("Conectando al broker...")
cliente.connect("172.20.10.9", 1883, 60)

try:
    cliente.loop_forever()
except KeyboardInterrupt:
    print("Finalizando...")
finally:
    cliente.disconnect()
    db.close()
