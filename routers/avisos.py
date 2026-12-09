"""Bandeja de avisos: los mismos avisos que llegan por correo y como notificación al celular, guardados por usuario.

/avisos los muestra (los de las últimas dos semanas) y los marca como leídos; /avisos/sin_leer da el número para la
campanita de la barra de la web. La app del celular abre /avisos desde su propia campanita.
"""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from database import db

router = APIRouter()

TZ = timezone(timedelta(hours=-5))  # Colombia
ROLES_CON_AVISOS = ("admin", "jefe_produccion", "inventario", "compras", "ventas", "seguimiento")


def asegurar_schema_avisos(c):
    c.execute("""CREATE TABLE IF NOT EXISTS avisos_app (
                     id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, titulo TEXT NOT NULL, texto TEXT,
                     ruta TEXT, creado TIMESTAMP DEFAULT NOW())""")
    c.execute("CREATE INDEX IF NOT EXISTS avisos_app_user ON avisos_app (user_id, id)")
    c.execute("ALTER TABLE avisos_app ADD COLUMN IF NOT EXISTS leido BOOLEAN NOT NULL DEFAULT FALSE")


def sin_leer(c, user_id) -> int:
    c.execute("""SELECT COUNT(*) FROM avisos_app
                 WHERE user_id = %s AND NOT leido AND creado > NOW() - INTERVAL '14 days'""", (user_id,))
    return c.fetchone()[0]


def _usuario(c, request: Request):
    username = request.session.get("username")
    if not username:
        return None
    c.execute("SELECT id FROM users WHERE username = %s", (username,))
    fila = c.fetchone()
    return fila[0] if fila else None


def _cuando(creado: datetime) -> str:
    """«Hoy 3:20 p. m.», «Ayer 9:05 a. m.» o «2 dic, 4:10 p. m.» (la base guarda UTC)."""
    local = creado.replace(tzinfo=timezone.utc).astimezone(TZ)
    hora = local.strftime("%I:%M").lstrip("0") + (" a. m." if local.hour < 12 else " p. m.")
    hoy = datetime.now(TZ).date()
    if local.date() == hoy:
        return f"Hoy {hora}"
    if local.date() == hoy - timedelta(days=1):
        return f"Ayer {hora}"
    meses = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
    return f"{local.day} {meses[local.month - 1]}, {hora}"


@router.get("/avisos")
def bandeja(request: Request):
    conn = db()
    try:
        c = conn.cursor()
        uid = _usuario(c, request)
        if uid is None:
            return RedirectResponse("/admin?next=avisos", status_code=303)
        c.execute("""SELECT id, titulo, COALESCE(texto, ''), COALESCE(ruta, ''), creado, leido FROM avisos_app
                     WHERE user_id = %s AND creado > NOW() - INTERVAL '14 days' ORDER BY id DESC LIMIT 100""", (uid,))
        avisos = [{"titulo": t, "texto": x, "ruta": r if r.startswith("/") else "", "cuando": _cuando(cr), "nuevo": not l}
                  for _, t, x, r, cr, l in c.fetchall()]
        # Al abrir la bandeja quedan leídos; en la página siguen resaltados los que eran nuevos
        c.execute("UPDATE avisos_app SET leido = TRUE WHERE user_id = %s AND NOT leido", (uid,))
        conn.commit()
    finally:
        conn.close()
    return request.app.state.templates.TemplateResponse(
        request=request, name="avisos.html", context={"avisos": avisos})


@router.get("/avisos/sin_leer")
def contar(request: Request):
    conn = db()
    try:
        c = conn.cursor()
        uid = _usuario(c, request)
        if uid is None:
            return JSONResponse({"n": 0})
        return {"n": sin_leer(c, uid)}
    finally:
        conn.close()
