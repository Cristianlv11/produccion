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
    try:
        cursor.execute("""SELECT DISTINCT correo FROM users
                          WHERE COALESCE(activo, TRUE) AND COALESCE(correo, '') <> ''
                            AND (role = ANY(%s) OR username = ANY(%s)) AND username IS DISTINCT FROM %s""",
                       (list(roles or []), list(usuarios or []), excepto))
        destinos = [r[0] for r in cursor.fetchall()]
    except Exception as e:  # noqa: BLE001 — un aviso nunca debe tumbar la operación
        print("No se pudo enviar el aviso:", e)
        return
    texto = mensaje.replace("*", "")
    asunto = texto.split("\n", 1)[0][:120]
    for destino in destinos:
        threading.Thread(target=enviar_correo_background, args=(destino, asunto, texto), daemon=True).start()
