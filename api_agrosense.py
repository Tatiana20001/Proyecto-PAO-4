import json
import math
import os
import random
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

import psycopg2
from flask import Flask, jsonify, request
from flask_cors import CORS
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
CORS(app)

DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
UMBRAL_ROSTRO = 0.46

GMAIL_USER = (os.environ.get("GMAIL_USER") or "").strip()
GMAIL_APP_PASSWORD = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
CODIGOS_RECUPERACION = {}
TIEMPO_EXPIRACION_SEGUNDOS = 600

TELEGRAM_BOT_TOKEN = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()


def obtener_conexion():
    if not DATABASE_URL:
        raise RuntimeError("Falta configurar la variable de entorno DATABASE_URL.")
    return psycopg2.connect(DATABASE_URL)


def parsear_descriptor(valor):
    if not valor:
        return None
    try:
        data = json.loads(valor) if isinstance(valor, str) else valor
        if not isinstance(data, list) or len(data) != 128:
            return None
        return [float(x) for x in data]
    except Exception:
        return None


def distancia_euclidiana(vec_a, vec_b):
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 999.0
    suma = sum((a - b) ** 2 for a, b in zip(vec_a, vec_b))
    return math.sqrt(suma)


def limpiar_codigos_expirados():
    ahora = time.time()
    expirados = [k for k, v in CODIGOS_RECUPERACION.items() if ahora > v.get("expira_en", 0)]
    for k in expirados:
        CODIGOS_RECUPERACION.pop(k, None)


def construir_respuesta_usuario(cursor, id_usuario, nombre, correo, rol, tiene_rostro=False):
    rol_limpio = (rol or "visualizador").strip().lower()
    if rol_limpio == "administrador":
        invernaderos_permitidos = [1, 2, 3]
    else:
        cursor.execute(
            """
            SELECT id_invernadero
            FROM usuario_invernadero
            WHERE id_usuario = %s
            ORDER BY id_invernadero
            """,
            (id_usuario,),
        )
        invernaderos_permitidos = [r[0] for r in cursor.fetchall()]

    return {
        "id_usuario": id_usuario,
        "nombre": nombre,
        "correo": correo,
        "rol": rol_limpio,
        "invernaderos_permitidos": invernaderos_permitidos,
        "tiene_rostro": tiene_rostro,
    }


def enviar_correo_recuperacion(correo_destino, nombre_usuario, codigo):
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        raise RuntimeError(
            "Configura GMAIL_USER y GMAIL_APP_PASSWORD en el entorno antes de enviar correos."
        )

    msg = EmailMessage()
    msg["Subject"] = "AgroSense - Código para recuperar contraseña"
    msg["From"] = GMAIL_USER
    msg["To"] = correo_destino
    msg.set_content(
        f"Hola {nombre_usuario},\n\n"
        f"Solicitaste restablecer tu contraseña en AgroSense.\n"
        f"Tu código de verificación es: {codigo}\n\n"
        f"Este código vence en 10 minutos. Si no solicitaste este cambio, ignora este correo."
    )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
        smtp.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        smtp.send_message(msg)


def enviar_aviso_telegram(mensaje):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or TELEGRAM_BOT_TOKEN or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or TELEGRAM_CHAT_ID or "").strip()

    if not token or not chat_id:
        print("Telegram omitido: falta TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": mensaje,
        "parse_mode": "HTML",
    }).encode("utf-8")

    try:
        req = urllib.request.Request(url, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            resultado = json.loads(resp.read().decode("utf-8"))
            ok = bool(resultado.get("ok"))
            if not ok:
                print("Telegram respondió ok=False:", resultado)
            return ok
    except urllib.error.HTTPError as e:
        detalle = e.read().decode("utf-8", errors="replace")
        print(f"Error HTTP Telegram ({e.code}): {detalle}")
        return False
    except Exception as e:
        print("Error enviando aviso a Telegram:", e)
        return False


def es_actuador_bomba(nombre, tipo):
    tipo_limpio = (tipo or "").strip().lower()
    nombre_limpio = (nombre or "").strip().lower()
    if "ventil" in tipo_limpio or "ventil" in nombre_limpio or "extractor" in nombre_limpio:
        return False
    return "riego" in tipo_limpio or "bomba" in nombre_limpio


def evaluar_alerta_lectura(nombre_sensor, tipo_variable, unidad, valor_num):
    texto_ref = f"{nombre_sensor or ''} {tipo_variable or ''} {unidad or ''}".lower()
    if "temp" in texto_ref or "°c" in texto_ref or "c" == (unidad or "").strip().lower():
        if valor_num >= 32.0:
            return ("TEMP_ALTA", "ALTA", f"Temperatura elevada ({valor_num:.1f} {unidad or '°C'})")
        if valor_num <= 10.0:
            return ("TEMP_BAJA", "MEDIA", f"Temperatura baja ({valor_num:.1f} {unidad or '°C'})")
    elif "suelo" in texto_ref and ("hum" in texto_ref or "%" in texto_ref):
        if valor_num <= 25.0:
            return ("HUM_SUELO_BAJA", "ALTA", f"Humedad de suelo baja ({valor_num:.0f} {unidad or '%'})")
    elif "uv" in texto_ref:
        if valor_num >= 8.0:
            return ("UV_ALTO", "ALTA", f"Radiación UV alta ({valor_num:.1f} {unidad or 'UV'})")
    elif "ph" in texto_ref:
        if valor_num < 5.5 or valor_num > 7.5:
            return ("PH_FUERA_RANGO", "MEDIA", f"pH de suelo fuera de rango ({valor_num:.2f})")
    return None


@app.route("/api/estado", methods=["GET"])
def estado_api():
    conn = None
    try:
        conn = obtener_conexion()
        return jsonify({"ok": True, "mensaje": "API conectada a Neon (PROYECTO_PAO_4)"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/recuperar/solicitar", methods=["POST"])
def solicitar_codigo_recuperacion():
    limpiar_codigos_expirados()
    data = request.get_json(silent=True) or {}
    identificador = (data.get("usuario") or data.get("correo") or "").strip()

    if not identificador:
        return jsonify({"ok": False, "error": "Ingresa tu correo electrónico o usuario."}), 400

    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id_usuario, nombre, correo, estado
            FROM usuario
            WHERE LOWER(correo) = %s OR LOWER(nombre) = %s
            LIMIT 1
            """,
            (identificador.lower(), identificador.lower()),
        )
        row = cursor.fetchone()
        if not row:
            return jsonify({"ok": False, "error": "No existe una cuenta con ese correo o usuario."}), 404

        id_usuario, nombre, correo, estado = row
        if estado and str(estado).strip().upper() in ("INACTIVO", "BLOQUEADO", "SUSPENDIDO"):
            return jsonify({"ok": False, "error": "La cuenta está inactiva."}), 403

        if not correo or "@" not in correo:
            return jsonify({"ok": False, "error": "El usuario no tiene un correo válido registrado."}), 400

        codigo = f"{random.randint(100000, 999999)}"
        clave_sesion = correo.strip().lower()
        CODIGOS_RECUPERACION[clave_sesion] = {
            "id_usuario": int(id_usuario),
            "codigo": codigo,
            "expira_en": time.time() + TIEMPO_EXPIRACION_SEGUNDOS,
        }

        enviar_correo_recuperacion(correo.strip(), nombre, codigo)
        return jsonify({
            "ok": True,
            "correo": correo.strip(),
            "mensaje": f"Se envió un código de 6 dígitos a {correo.strip()}.",
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/recuperar/restablecer", methods=["POST"])
def restablecer_contrasena():
    limpiar_codigos_expirados()
    data = request.get_json(silent=True) or {}
    identificador = (data.get("usuario") or data.get("correo") or "").strip().lower()
    codigo = (data.get("codigo") or "").strip()
    nueva_password = data.get("nueva_password") or data.get("password") or ""

    if not identificador or not codigo or not nueva_password:
        return jsonify({"ok": False, "error": "Completa correo/usuario, código y nueva contraseña."}), 400

    if len(nueva_password) < 4:
        return jsonify({"ok": False, "error": "La nueva contraseña debe tener al menos 4 caracteres."}), 400

    registro_codigo = CODIGOS_RECUPERACION.get(identificador)
    if not registro_codigo:
        for correo_key, info in CODIGOS_RECUPERACION.items():
            if info.get("codigo") == codigo:
                registro_codigo = info
                identificador = correo_key
                break

    if not registro_codigo:
        return jsonify({"ok": False, "error": "Solicita primero un código de recuperación."}), 400

    if time.time() > registro_codigo.get("expira_en", 0):
        CODIGOS_RECUPERACION.pop(identificador, None)
        return jsonify({"ok": False, "error": "El código venció. Solicita uno nuevo."}), 400

    if registro_codigo.get("codigo") != codigo:
        return jsonify({"ok": False, "error": "El código ingresado no es correcto."}), 400

    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()
        nuevo_hash = generate_password_hash(nueva_password)
        cursor.execute(
            """
            UPDATE usuario
            SET contrasena_hash = %s
            WHERE id_usuario = %s
            """,
            (nuevo_hash, registro_codigo["id_usuario"]),
        )
        conn.commit()
        CODIGOS_RECUPERACION.pop(identificador, None)
        return jsonify({"ok": True, "mensaje": "Contraseña actualizada. Ya puedes iniciar sesión."})
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/registro", methods=["POST"])
def registrar_usuario():
    data = request.get_json(silent=True) or {}
    nombre = (data.get("nombre") or "").strip()
    correo = (data.get("correo") or "").strip().lower()
    password = data.get("password") or data.get("contrasena") or ""
    descriptor = parsear_descriptor(data.get("descriptor"))

    if not nombre or not correo or not password:
        return jsonify({"ok": False, "error": "Completa nombre, correo y contraseña."}), 400

    if len(password) < 4:
        return jsonify({"ok": False, "error": "La contraseña debe tener al menos 4 caracteres."}), 400

    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT id_usuario
            FROM usuario
            WHERE LOWER(correo) = %s OR LOWER(nombre) = %s
            """,
            (correo, nombre.lower()),
        )
        if cursor.fetchone():
            return jsonify({"ok": False, "error": "Ese correo o usuario ya está registrado."}), 409

        password_hash = generate_password_hash(password)
        rostro_json = json.dumps(descriptor) if descriptor else None

        cursor.execute(
            """
            INSERT INTO usuario (nombre, correo, contrasena_hash, rol, estado, fecha_registro, rostro_descriptor)
            VALUES (%s, %s, %s, 'visualizador', 'ACTIVO', (NOW() AT TIME ZONE 'America/Guayaquil'), %s)
            RETURNING id_usuario
            """,
            (nombre, correo, password_hash, rostro_json),
        )
        nuevo_id_usuario = cursor.fetchone()[0]

        cursor.execute(
            """
            INSERT INTO usuario_invernadero (id_usuario, id_invernadero)
            VALUES (%s, 1)
            ON CONFLICT (id_usuario, id_invernadero) DO NOTHING
            """,
            (nuevo_id_usuario,),
        )

        conn.commit()
        return jsonify({
            "ok": True,
            "id_usuario": nuevo_id_usuario,
            "rol": "visualizador",
            "invernaderos_permitidos": [1],
            "tiene_rostro": descriptor is not None,
            "mensaje": (
                "Cuenta creada con rostro biométrico y acceso al Invernadero Piloto #1."
                if descriptor
                else "Cuenta creada con rol visualizador y acceso al Invernadero Piloto #1."
            ),
        }), 201
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/login", methods=["POST"])
def iniciar_sesion_usuario():
    data = request.get_json(silent=True) or {}
    identificador = (data.get("usuario") or data.get("correo") or "").strip()
    password = data.get("password") or data.get("contrasena") or ""

    if not identificador or not password:
        return jsonify({"ok": False, "error": "Ingresa tu usuario o correo y contraseña."}), 400

    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id_usuario, nombre, correo, contrasena_hash, rol, estado, rostro_descriptor
            FROM usuario
            WHERE LOWER(correo) = %s OR LOWER(nombre) = %s
            LIMIT 1
            """,
            (identificador.lower(), identificador.lower()),
        )
        row = cursor.fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Usuario o contraseña incorrectos."}), 401

        id_usuario, nombre, correo, pass_guardada, rol, estado, rostro_guardado = row
        if estado and str(estado).strip().upper() in ("INACTIVO", "BLOQUEADO", "SUSPENDIDO"):
            return jsonify({"ok": False, "error": "Tu usuario está inactivo."}), 403

        valido = False
        if pass_guardada:
            try:
                valido = check_password_hash(pass_guardada, password)
            except Exception:
                valido = False
            if not valido:
                valido = (pass_guardada == password)

        if not valido:
            return jsonify({"ok": False, "error": "Usuario o contraseña incorrectos."}), 401

        tiene_rostro = parsear_descriptor(rostro_guardado) is not None
        usuario_payload = construir_respuesta_usuario(
            cursor, id_usuario, nombre, correo, rol, tiene_rostro=tiene_rostro
        )
        return jsonify({"ok": True, "usuario": usuario_payload})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/biometria/validar", methods=["POST"])
def validar_biometria_facial():
    data = request.get_json(silent=True) or {}
    identificador = (data.get("usuario") or data.get("correo") or "").strip()
    descriptor_actual = parsear_descriptor(data.get("descriptor"))

    if not identificador:
        return jsonify({"ok": False, "error": "Ingresa tu usuario o correo primero."}), 400
    if not descriptor_actual:
        return jsonify({"ok": False, "error": "No se detectó un rostro claro en la cámara."}), 400

    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id_usuario, nombre, correo, rol, estado, rostro_descriptor
            FROM usuario
            WHERE LOWER(correo) = %s OR LOWER(nombre) = %s
            LIMIT 1
            """,
            (identificador.lower(), identificador.lower()),
        )
        row = cursor.fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Ese usuario o correo no existe."}), 404

        id_usuario, nombre, correo, rol, estado, rostro_guardado = row
        if estado and str(estado).strip().upper() in ("INACTIVO", "BLOQUEADO", "SUSPENDIDO"):
            return jsonify({"ok": False, "error": "Tu usuario está inactivo."}), 403

        descriptor_guardado = parsear_descriptor(rostro_guardado)
        if not descriptor_guardado:
            return jsonify({
                "ok": False,
                "error": "Este usuario no tiene un rostro registrado.",
            }), 400

        distancia = distancia_euclidiana(descriptor_actual, descriptor_guardado)
        if distancia > UMBRAL_ROSTRO:
            return jsonify({
                "ok": False,
                "distancia": round(distancia, 4),
                "error": f"El rostro no coincide con {nombre} (distancia {distancia:.2f}). Intenta de nuevo.",
            }), 401

        usuario_payload = construir_respuesta_usuario(
            cursor, id_usuario, nombre, correo, rol, tiene_rostro=True
        )
        return jsonify({
            "ok": True,
            "distancia": round(distancia, 4),
            "usuario": usuario_payload,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/permisos-invernaderos", methods=["GET"])
def listar_permisos_invernaderos():
    rol = (request.args.get("rol") or "").strip().lower()
    if rol != "administrador":
        return jsonify({"ok": False, "error": "Solo los administradores pueden consultar permisos."}), 403

    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT id_usuario, nombre, correo, rol, estado
            FROM usuario
            WHERE LOWER(TRIM(rol)) = 'visualizador'
            ORDER BY id_usuario
            """
        )
        usuarios = cursor.fetchall()

        cursor.execute(
            """
            SELECT id_usuario, id_invernadero
            FROM usuario_invernadero
            ORDER BY id_usuario, id_invernadero
            """
        )
        asignaciones = cursor.fetchall()

        mapa_permisos = {}
        for id_u, id_inv in asignaciones:
            mapa_permisos.setdefault(int(id_u), []).append(int(id_inv))

        resultado = []
        for row in usuarios:
            id_u = int(row[0])
            resultado.append({
                "id_usuario": id_u,
                "nombre": row[1],
                "correo": row[2],
                "rol": (row[3] or "visualizador").strip().lower(),
                "estado": row[4] or "ACTIVO",
                "invernaderos": sorted(mapa_permisos.get(id_u, [])),
            })

        return jsonify({"ok": True, "usuarios": resultado})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/permisos-invernaderos", methods=["POST"])
def guardar_permisos_invernaderos():
    data = request.get_json(silent=True) or {}
    rol = (data.get("rol") or "").strip().lower()
    if rol != "administrador":
        return jsonify({"ok": False, "error": "Solo los administradores pueden asignar invernaderos."}), 403

    id_usuario = data.get("id_usuario")
    invernaderos = data.get("invernaderos")

    if id_usuario is None or not isinstance(invernaderos, list):
        return jsonify({"ok": False, "error": "Datos inválidos para guardar permisos."}), 400

    ids_validos = []
    for item in invernaderos:
        try:
            num = int(item)
            if num in (1, 2, 3) and num not in ids_validos:
                ids_validos.append(num)
        except (TypeError, ValueError):
            continue

    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT id_usuario, rol
            FROM usuario
            WHERE id_usuario = %s
            """,
            (int(id_usuario),),
        )
        usuario_row = cursor.fetchone()
        if not usuario_row:
            return jsonify({"ok": False, "error": "El usuario seleccionado no existe."}), 404

        cursor.execute(
            "DELETE FROM usuario_invernadero WHERE id_usuario = %s",
            (int(id_usuario),),
        )

        for id_inv in sorted(ids_validos):
            cursor.execute(
                """
                INSERT INTO usuario_invernadero (id_usuario, id_invernadero)
                VALUES (%s, %s)
                """,
                (int(id_usuario), id_inv),
            )

        conn.commit()
        return jsonify({
            "ok": True,
            "id_usuario": int(id_usuario),
            "invernaderos": sorted(ids_validos),
            "mensaje": "Permisos de invernaderos actualizados.",
        })
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/lecturas", methods=["GET"])
def obtener_lecturas():
    invernadero_id = request.args.get("invernadero", default=1, type=int)
    limite = request.args.get("limite", default=500, type=int)
    fecha = (request.args.get("fecha") or "").strip()

    limite = max(1, min(limite or 500, 2000))

    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT DISTINCT ON (s.id_sensor)
                   s.id_sensor, s.nombre, s.tipo_variable, s.unidad_medida,
                   l.valor, l.fecha_hora
            FROM sensor s
            LEFT JOIN lectura_sensor l ON l.id_sensor = s.id_sensor
            WHERE s.id_invernadero = %s
            ORDER BY s.id_sensor, l.fecha_hora DESC NULLS LAST, l.id_lectura DESC NULLS LAST
            """,
            (invernadero_id,),
        )
        ultimas = []
        for row in cursor.fetchall():
            ultimas.append({
                "id_sensor": row[0],
                "nombre": row[1],
                "tipo_variable": row[2],
                "unidad_medida": row[3],
                "valor": float(row[4]) if row[4] is not None else None,
                "fecha": row[5].strftime("%Y-%m-%d") if row[5] is not None else "",
                "fecha_hora": row[5].strftime("%Y-%m-%d %H:%M") if row[5] is not None else "--:--",
            })

        if fecha:
            cursor.execute(
                """
                SELECT l.id_lectura, s.nombre, l.valor, s.unidad_medida, l.fecha_hora
                FROM lectura_sensor l
                INNER JOIN sensor s ON l.id_sensor = s.id_sensor
                WHERE s.id_invernadero = %s
                  AND l.fecha_hora::date = %s::date
                ORDER BY l.fecha_hora DESC, l.id_lectura DESC
                LIMIT %s
                """,
                (invernadero_id, fecha, limite),
            )
        else:
            cursor.execute(
                """
                SELECT l.id_lectura, s.nombre, l.valor, s.unidad_medida, l.fecha_hora
                FROM lectura_sensor l
                INNER JOIN sensor s ON l.id_sensor = s.id_sensor
                WHERE s.id_invernadero = %s
                ORDER BY l.fecha_hora DESC, l.id_lectura DESC
                LIMIT %s
                """,
                (invernadero_id, limite),
            )

        historial = []
        for row in cursor.fetchall():
            fecha_str = row[4].strftime("%Y-%m-%d") if row[4] is not None else ""
            hora_str = row[4].strftime("%H:%M") if row[4] is not None else "--:--"
            historial.append({
                "id_lectura": row[0],
                "sensor": row[1],
                "valor": float(row[2]) if row[2] is not None else 0,
                "unidad": row[3],
                "fecha": fecha_str,
                "hora": hora_str,
                "fecha_hora": f"{fecha_str} {hora_str}".strip() if fecha_str else hora_str,
            })

        return jsonify({"ok": True, "ultimas": ultimas, "historial": historial})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/lecturas", methods=["POST"])
def guardar_lectura():
    data = request.get_json(silent=True) or {}
    id_sensor = data.get("id_sensor")
    valor = data.get("valor")
    if id_sensor is None or valor is None:
        return jsonify({"ok": False, "error": "Faltan id_sensor o valor"}), 400

    try:
        id_sensor_int = int(id_sensor)
        valor_float = float(valor)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "id_sensor o valor inválidos"}), 400

    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT nombre, tipo_variable, unidad_medida, id_invernadero
            FROM sensor
            WHERE id_sensor = %s
            """,
            (id_sensor_int,),
        )
        sensor_row = cursor.fetchone()

        cursor.execute(
            """
            INSERT INTO lectura_sensor (id_sensor, valor, fecha_hora)
            VALUES (%s, %s, (NOW() AT TIME ZONE 'America/Guayaquil'))
            """,
            (id_sensor_int, valor_float),
        )
        conn.commit()

        if sensor_row:
            nom_s, tipo_v, uni_m, id_inv = sensor_row
            resultado_alerta = evaluar_alerta_lectura(nom_s, tipo_v, uni_m, valor_float)
            if resultado_alerta:
                tipo_alerta, severidad, detalle_alerta = resultado_alerta
                cursor.execute(
                    """
                    SELECT 1
                    FROM alerta
                    WHERE id_invernadero = %s
                      AND id_sensor = %s
                      AND tipo = %s
                      AND leida = FALSE
                      AND fecha_hora >= (NOW() AT TIME ZONE 'America/Guayaquil') - INTERVAL '10 minutes'
                    LIMIT 1
                    """,
                    (id_inv, id_sensor_int, tipo_alerta),
                )
                if not cursor.fetchone():
                    cursor.execute(
                        """
                        INSERT INTO alerta
                            (id_invernadero, id_sensor, tipo, mensaje, valor_lectura, severidad, fecha_hora, leida)
                        VALUES (%s, %s, %s, %s, %s, %s, (NOW() AT TIME ZONE 'America/Guayaquil'), FALSE)
                        """,
                        (id_inv, id_sensor_int, tipo_alerta, detalle_alerta, valor_float, severidad),
                    )
                    conn.commit()

                enviar_aviso_telegram(
                    f"⚠️ <b>AgroSense — Alerta de Riego / Sensor</b>\n"
                    f"• <b>Invernadero:</b> #{id_inv}\n"
                    f"• <b>Sensor:</b> {nom_s} (#{id_sensor_int})\n"
                    f"• <b>Detalle:</b> {detalle_alerta}"
                )

        return jsonify({"ok": True, "mensaje": "Lectura guardada"}), 201
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/alertas", methods=["GET"])
def obtener_alertas():
    invernadero_id = request.args.get("invernadero", default=1, type=int)
    fecha = (request.args.get("fecha") or "").strip()
    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()
        if fecha:
            cursor.execute(
                """
                SELECT id_alerta, id_sensor, tipo, mensaje, valor_lectura, severidad, fecha_hora, leida
                FROM alerta
                WHERE id_invernadero = %s
                  AND fecha_hora::date = %s::date
                ORDER BY fecha_hora DESC, id_alerta DESC
                LIMIT 50
                """,
                (invernadero_id, fecha),
            )
        else:
            cursor.execute(
                """
                SELECT id_alerta, id_sensor, tipo, mensaje, valor_lectura, severidad, fecha_hora, leida
                FROM alerta
                WHERE id_invernadero = %s
                ORDER BY fecha_hora DESC, id_alerta DESC
                LIMIT 20
                """,
                (invernadero_id,),
            )
        alertas = [
            {
                "id_alerta": r[0],
                "id_sensor": r[1],
                "tipo": r[2],
                "mensaje": r[3],
                "valor_lectura": float(r[4]) if r[4] is not None else None,
                "severidad": r[5],
                "fecha": r[6].strftime("%Y-%m-%d") if r[6] else "",
                "hora": r[6].strftime("%H:%M") if r[6] else "",
                "fecha_hora": r[6].strftime("%Y-%m-%d %H:%M") if r[6] else "",
                "leida": bool(r[7]),
            }
            for r in cursor.fetchall()
        ]
        no_leidas = sum(1 for a in alertas if not a["leida"])
        return jsonify({"ok": True, "no_leidas": no_leidas, "alertas": alertas})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/alertas/<int:id_alerta>/leer", methods=["POST"])
def marcar_alerta_leida(id_alerta):
    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE alerta
            SET leida = TRUE
            WHERE id_alerta = %s
            """,
            (id_alerta,),
        )
        if cursor.rowcount == 0:
            return jsonify({"ok": False, "error": "Alerta no encontrada"}), 404
        conn.commit()
        return jsonify({"ok": True, "id_alerta": id_alerta, "leida": True})
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/actuadores", methods=["GET"])
def obtener_actuadores():
    invernadero_id = request.args.get("invernadero", default=1, type=int)
    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id_actuador, nombre, tipo, estado
            FROM actuador
            WHERE id_invernadero = %s
              AND LOWER(TRIM(tipo)) IN ('riego', 'bomba_riego')
            ORDER BY id_actuador
            """,
            (invernadero_id,),
        )
        actuadores = [
            {"id_actuador": r[0], "nombre": r[1], "tipo": r[2], "estado": r[3]}
            for r in cursor.fetchall()
        ]
        return jsonify({"ok": True, "actuadores": actuadores})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@app.route("/api/actuadores", methods=["POST"])
def cambiar_actuador():
    data = request.get_json(silent=True) or {}
    id_actuador = data.get("id_actuador")
    estado = (data.get("estado") or "").strip().upper()
    modo = (data.get("modo_activacion") or "MANUAL").strip().upper()
    rol = (data.get("rol") or "administrador").strip().lower()

    if rol != "administrador":
        return jsonify({"ok": False, "error": "Solo los administradores pueden controlar la bomba."}), 403

    if id_actuador is None or estado not in ("ENCENDIDO", "APAGADO"):
        return jsonify({"ok": False, "error": "Datos inválidos"}), 400

    conn = None
    try:
        conn = obtener_conexion()
        cursor = conn.cursor()

        id_act_int = int(id_actuador)
        cursor.execute(
            "SELECT nombre, tipo, id_invernadero FROM actuador WHERE id_actuador = %s",
            (id_act_int,),
        )
        fila_act = cursor.fetchone()
        if not fila_act:
            return jsonify({"ok": False, "error": "Actuador no encontrado."}), 404

        nombre_actuador = str(fila_act[0] or f"Bomba #{id_act_int}").strip()
        tipo_actuador = str(fila_act[1] or "").strip()
        id_invernadero = fila_act[2]

        if not es_actuador_bomba(nombre_actuador, tipo_actuador):
            return jsonify({
                "ok": False,
                "error": "Solo se permite controlar la bomba de agua (riego).",
            }), 400

        invernadero_req = data.get("id_invernadero") or data.get("invernadero")
        if invernadero_req is not None:
            try:
                id_invernadero = int(invernadero_req)
            except (TypeError, ValueError):
                pass

        cursor.execute(
            """
            UPDATE actuador
            SET estado = %s,
                ultima_actualizacion = (NOW() AT TIME ZONE 'America/Guayaquil')
            WHERE id_actuador = %s
            """,
            (estado, id_act_int),
        )
        conn.commit()

        return jsonify({
            "ok": True,
            "id_actuador": id_act_int,
            "id_invernadero": id_invernadero,
            "nombre": nombre_actuador,
            "estado": estado,
            "modo_activacion": modo,
        })
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


if __name__ == "__main__":
    puerto = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=puerto, debug=False)
