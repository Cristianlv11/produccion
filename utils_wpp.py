import os
import requests
import threading

def enviar_whatsapp_background(telefono: str, mensaje: str):
    if not telefono: return
    # Limpiar teléfono
    telefono = telefono.replace("+", "").replace(" ", "").strip()
    if not telefono: return
    
    # Proveedor 1: UltraMsg
    ULTRAMSG_TOKEN = os.getenv("ULTRAMSG_TOKEN", "")
    ULTRAMSG_INSTANCE = os.getenv("ULTRAMSG_INSTANCE", "")
    
    # Proveedor 2: CallMeBot
    # Soporte para múltiples jefes: Busca primero la llave específica del teléfono, si no, usa la global.
    CALLMEBOT_APIKEY = os.getenv(f"CALLMEBOT_APIKEY_{telefono}") or os.getenv("CALLMEBOT_APIKEY", "")
    
    try:
        if ULTRAMSG_TOKEN and ULTRAMSG_INSTANCE:
            url = f"https://api.ultramsg.com/{ULTRAMSG_INSTANCE}/messages/chat"
            payload = {
                "token": ULTRAMSG_TOKEN,
                "to": telefono,
                "body": mensaje
            }
            requests.post(url, data=payload, timeout=10)
        elif CALLMEBOT_APIKEY:
            url = f"https://api.callmebot.com/whatsapp.php"
            params = {
                "phone": telefono,
                "text": mensaje,
                "apikey": CALLMEBOT_APIKEY
            }
            requests.get(url, params=params, timeout=10)
        else:
            print(f"WHATSAPP MOCK (Falta configurar API en variables de entorno): To {telefono} -> {mensaje}")
    except Exception as e:
        print(f"Error enviando WhatsApp a {telefono}: {e}")

def notificar_ticket_asignado(telefono: str, consecutivo: str, titulo: str):
    msg = f"Hola, se te ha asignado un nuevo ticket en el Sistema de Produccion.\n\n*Ticket:* {consecutivo}\n*Titulo:* {titulo}\n\nPor favor, ingresa al sistema para revisar los detalles."
    threading.Thread(target=enviar_whatsapp_background, args=(telefono, msg)).start()


URL_APP = os.getenv("APP_URL", "https://web-production-4c68d.up.railway.app")


def enviar_correo_background(destino: str, asunto: str, texto: str):
    """Correo por SMTP (Gmail de la empresa con clave de aplicación). Variables: SMTP_USER, SMTP_PASSWORD y,
    opcionales, SMTP_HOST (smtp.gmail.com), SMTP_PORT (587) y SMTP_FROM."""
    import html
    import re
    import smtplib
    from email.message import EmailMessage
    # Google muestra la clave de aplicación en grupos con espacios: se quitan por si se pegó así
    usuario, clave = os.getenv("SMTP_USER", "").strip(), "".join(os.getenv("SMTP_PASSWORD", "").split())
    if not (usuario and clave) and not os.getenv("CORREO_SCRIPT_URL", "").strip():
        print(f"CORREO SIN CONFIGURAR (faltan CORREO_SCRIPT_URL o SMTP_USER/SMTP_PASSWORD): a {destino} -> {asunto}".encode("ascii", "replace").decode())
        return
    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = f"Sistema de Producción Total Agro <{os.getenv('SMTP_FROM') or usuario}>"
    msg["To"] = destino
    msg.set_content(texto)
    cuerpo = html.escape(texto)
    cuerpo = re.sub(r"(https?://\S+)", r'<a href="\1" style="display:inline-block;margin-top:10px;padding:10px 16px;'
                    r'background:#2d6a2e;color:#fff;border-radius:8px;text-decoration:none;font-weight:bold">Abrir en el sistema</a>', cuerpo)
    msg.add_alternative(f'<div style="font-family:Arial,sans-serif;font-size:15px;color:#1c2b1a;line-height:1.5">'
                        f'{cuerpo.replace(chr(10), "<br>")}<p style="color:#888;font-size:12px;margin-top:24px">'
                        f'Aviso automático del Sistema de Producción · Total Agro</p></div>', subtype="html")
    # Railway (plan Hobby) bloquea SMTP: si hay un Apps Script de la cuenta de avisos, se envía por HTTPS a través de él
    script = os.getenv("CORREO_SCRIPT_URL", "").strip()
    if script:
        import json
        import urllib.request
        try:
            datos = json.dumps({"clave": os.getenv("CORREO_SCRIPT_CLAVE", "").strip(), "destino": destino, "asunto": asunto,
                                "texto": texto, "html": msg.get_body(("html",)).get_content(),
                                "nombre": "Sistema de Producción Total Agro"}).encode("utf-8")
            pet = urllib.request.Request(script, data=datos, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(pet, timeout=30) as r:
                respuesta = r.read().decode("utf-8", "replace")
            if '"ok":true' not in respuesta.replace(" ", ""):
                print(f"Error enviando correo a {destino} (Apps Script): {respuesta[:200]}")
        except Exception as e:  # noqa: BLE001
            print(f"Error enviando correo a {destino} (Apps Script): {e}")
        return
    try:
        with smtplib.SMTP(os.getenv("SMTP_HOST", "smtp.gmail.com"), int(os.getenv("SMTP_PORT", "587")), timeout=20) as s:
            s.starttls()
            s.login(usuario, clave)
            s.send_message(msg)
    except Exception as e:  # noqa: BLE001
        print(f"Error enviando correo a {destino}: {e}")


def avisar_roles(cursor, roles, mensaje: str, excepto: str = None, usuarios=None):
    """Aviso por correo a los usuarios activos de esos roles (y/o a esos usuarios) que tengan correo. Nunca falla:
    si no hay correo o el servicio no responde, solo queda en el registro del servidor.
    El mensaje usa *negrita* de WhatsApp; la primera línea es el asunto."""
    roles = list(roles or [])
    if "admin" in roles:
        roles.append("jefe_produccion")  # los avisos de producción le llegan también a la jefa de producción
    try:
        cursor.execute("""SELECT id, correo, telefono FROM users
                          WHERE COALESCE(activo, TRUE)
                            AND (role = ANY(%s) OR username = ANY(%s)) AND username IS DISTINCT FROM %s""",
                       (list(roles or []), list(usuarios or []), excepto))
        filas = cursor.fetchall()
    except Exception as e:  # noqa: BLE001 — un aviso nunca debe tumbar la operación
        print("No se pudo enviar el aviso:", e)
        return
    destinos = sorted({r[1].strip() for r in filas if (r[1] or "").strip()})
    texto = mensaje.replace("*", "")
    asunto = texto.split("\n", 1)[0][:120]
    guardar_avisos_app([r[0] for r in filas], texto)
    for destino in destinos:
        threading.Thread(target=enviar_correo_background, args=(destino, asunto, texto), daemon=True).start()
    numeros = {numero_whatsapp(r[2]) for r in filas}
    # Por WhatsApp también: la jefatura (rol seguimiento) se entera de todo, y las copias de WHATSAPP_COPIAS por rol
    try:
        cursor.execute("""SELECT telefono FROM users WHERE COALESCE(activo, TRUE) AND role = 'seguimiento'
                          AND username IS DISTINCT FROM %s""", (excepto,))
        numeros |= {numero_whatsapp(r[0]) for r in cursor.fetchall()}
    except Exception as e:  # noqa: BLE001
        print("No se pudo leer la jefatura para WhatsApp:", e)
    for rol in roles or []:
        numeros |= {numero_whatsapp(n) for n in WHATSAPP_COPIAS.get(rol, [])}
    for numero in sorted(n for n in numeros if n):
        threading.Thread(target=enviar_aviso_whatsapp, args=(numero, texto), daemon=True).start()


# Personas sin usuario propio para ese rol que igual reciben sus avisos por WhatsApp
WHATSAPP_COPIAS = {
    "admin": ["573182173106"],   # Paula, supervisora de producción (los avisos de producción van al rol admin)
    "ventas": ["573125455834"],  # Mauricio, ventas (sin usuario)
}


def numero_whatsapp(telefono) -> str:
    """Celular en formato internacional sin «+» (573001234567); los de 10 dígitos se toman como de Colombia."""
    digitos = "".join(ch for ch in str(telefono or "") if ch.isdigit())
    if len(digitos) == 10 and digitos.startswith("3"):
        digitos = "57" + digitos
    return digitos if len(digitos) >= 11 else ""


def texto_para_plantilla(texto: str) -> str:
    """WhatsApp no acepta saltos de línea ni muchos espacios dentro de una variable de plantilla: las líneas van
    separadas por « · » y sin los enlaces (el mensaje ya dice que se vea en la app)."""
    import re
    lineas = [l.strip() for l in texto.replace("*", "").split("\n")]
    lineas = [re.sub(r"\s+", " ", l) for l in lineas if l and not re.fullmatch(r"https?://\S+", l)]
    return " · ".join(lineas)[:900] or "Tienes un aviso nuevo."


def enviar_aviso_whatsapp(numero: str, texto: str):
    """Aviso por la API de WhatsApp de Meta con la plantilla aprobada (número de Total Agro Avisos).
    Variables: WHATSAPP_TOKEN y, opcionales, WHATSAPP_PHONE_ID, WHATSAPP_PLANTILLA y WHATSAPP_IDIOMA. Nunca falla."""
    token = os.getenv("WHATSAPP_TOKEN", "").strip()
    if not token:
        return
    phone_id = os.getenv("WHATSAPP_PHONE_ID", "1501086203094137").strip()
    cuerpo = {"messaging_product": "whatsapp", "to": numero, "type": "template",
              "template": {"name": os.getenv("WHATSAPP_PLANTILLA", "aviso_sistema").strip(),
                           "language": {"code": os.getenv("WHATSAPP_IDIOMA", "es").strip()},
                           "components": [{"type": "body", "parameters": [
                               {"type": "text", "text": texto_para_plantilla(texto)}]}]}}
    try:
        r = requests.post(f"https://graph.facebook.com/v23.0/{phone_id}/messages", json=cuerpo,
                          headers={"Authorization": f"Bearer {token}"}, timeout=20)
        if r.status_code >= 300:
            print(f"Error enviando WhatsApp a ...{numero[-4:]}: {r.status_code} {r.text[:300]}")
    except Exception as e:  # noqa: BLE001
        print(f"Error enviando WhatsApp a ...{numero[-4:]}: {e}")


_tabla_avisos_lista = False


def guardar_avisos_app(user_ids, texto: str):
    """Deja el aviso para la app del celular de cada usuario: la app los consulta y los muestra como notificación.
    Va en su propia conexión para no mezclarse con la transacción de quien avisa. Nunca falla."""
    global _tabla_avisos_lista
    if not user_ids:
        return
    import re
    from database import db
    lineas = texto.strip().split("\n")
    url = next((m.group(1) for m in (re.search(r"(https?://\S+)", l) for l in lineas) if m), "")
    cuerpo = "\n".join(l for l in lineas[1:] if not re.fullmatch(r"\s*https?://\S+\s*", l)).strip()
    ruta = re.sub(r"^https?://[^/]+", "", url)
    titulo = lineas[0]
    if not cuerpo:  # aviso de una sola línea: en el celular se corta el título, mejor como texto
        titulo, cuerpo = "Total Agro", lineas[0]
    try:
        conn = db()
        try:
            c = conn.cursor()
            if not _tabla_avisos_lista:
                c.execute("""CREATE TABLE IF NOT EXISTS avisos_app (
                                 id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, titulo TEXT NOT NULL, texto TEXT,
                                 ruta TEXT, creado TIMESTAMP DEFAULT NOW())""")
                c.execute("CREATE INDEX IF NOT EXISTS avisos_app_user ON avisos_app (user_id, id)")
                _tabla_avisos_lista = True
            for uid in set(user_ids):
                c.execute("INSERT INTO avisos_app (user_id, titulo, texto, ruta) VALUES (%s,%s,%s,%s)",
                          (uid, titulo[:200], cuerpo[:1000], ruta[:300] or None))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        print("No se pudo guardar el aviso para la app:", e)
