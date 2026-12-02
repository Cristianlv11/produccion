"""Producto terminado en planta: máquinas listas, bases, plataformas y otras partes ya fabricadas.

Lo sube producción (Paula, usuario admin) a medida que termina o saca cosas; ventas (Lina) e inventario (Carlos) lo consultan
para saber qué hay antes de comprometer una fecha con el cliente. Cada cambio queda en el historial con el motivo.
"""
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from database import db

router = APIRouter()

ROLES_EDITAR = ("admin",)
ROLES_VER = ("admin", "ventas", "inventario")
CATEGORIAS = ["Máquina completa", "Base o plataforma", "Otra parte"]
MOTIVOS_ENTRA = ["Terminado en producción", "Devuelto o sobrante", "Corrección del conteo"]
MOTIVOS_SALE = ["Despachado o vendido", "Usado en otra máquina", "Corrección del conteo"]


def asegurar_schema_terminados(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS terminados(
            id SERIAL PRIMARY KEY,
            nombre TEXT NOT NULL,
            categoria TEXT NOT NULL DEFAULT 'Máquina completa',
            cantidad INTEGER NOT NULL DEFAULT 0,
            nota TEXT,
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            actualizado TIMESTAMP DEFAULT NOW(),
            actualizado_por TEXT
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS terminados_movs(
            id SERIAL PRIMARY KEY,
            terminado_id INTEGER NOT NULL REFERENCES terminados(id) ON DELETE CASCADE,
            cambio INTEGER NOT NULL,
            queda INTEGER NOT NULL,
            motivo TEXT,
            nota TEXT,
            usuario TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")


def _rol(request: Request, roles):
    if not (request.session.get("username") and request.session.get("role") in roles):
        raise HTTPException(status_code=401, detail="Este usuario no puede hacer eso")
    return request.session.get("role")


def _texto(d, k, n=120):
    return (str(d.get(k) or "")).strip()[:n]


def _entero(valor, campo):
    try:
        n = int(str(valor).strip())
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"Escriba un número entero en {campo}")
    return n


@router.get("/terminados", response_class=HTMLResponse)
def ver_terminados(request: Request):
    rol = _rol(request, ROLES_VER)
    conn = db()
    c = conn.cursor()
    c.execute("""SELECT id, nombre, categoria, cantidad, nota, actualizado, actualizado_por
                 FROM terminados WHERE activo ORDER BY categoria, nombre""")
    items = [{"id": r[0], "nombre": r[1], "categoria": r[2], "cantidad": r[3], "nota": r[4] or "",
              "actualizado": r[5].strftime("%d/%m/%Y %I:%M %p").lower() if r[5] else "", "por": r[6] or ""} for r in c.fetchall()]
    c.execute("""SELECT m.creado, t.nombre, m.cambio, m.queda, m.motivo, m.nota, m.usuario
                 FROM terminados_movs m JOIN terminados t ON t.id = m.terminado_id ORDER BY m.creado DESC LIMIT 40""")
    historial = [{"cuando": r[0].strftime("%d/%m %I:%M %p").lower(), "nombre": r[1], "cambio": r[2], "queda": r[3],
                  "motivo": r[4] or "", "nota": r[5] or "", "usuario": r[6] or ""} for r in c.fetchall()]
    # Sugerencias para el nombre: las referencias de la lista de precios (lo mismo que se cotiza)
    try:
        c.execute("SELECT DISTINCT referencia || ' · ' || nombre FROM ventas_productos WHERE COALESCE(activo, TRUE) ORDER BY 1")
        sugerencias = [r[0] for r in c.fetchall()]
    except Exception:
        conn.rollback()
        sugerencias = []
    conn.close()
    grupos = [(cat, [i for i in items if i["categoria"] == cat]) for cat in CATEGORIAS]
    grupos += [(cat, [i for i in items if i["categoria"] == cat]) for cat in sorted({i["categoria"] for i in items} - set(CATEGORIAS))]
    return request.app.state.templates.TemplateResponse(request=request, name="terminados.html", context={
        "request": request, "grupos": [g for g in grupos if g[1]], "total": sum(i["cantidad"] for i in items), "hay": bool(items),
        "historial": historial, "puede_editar": rol in ROLES_EDITAR, "rol": rol, "categorias": CATEGORIAS,
        "motivos_entra": MOTIVOS_ENTRA, "motivos_sale": MOTIVOS_SALE, "sugerencias": sugerencias, "pestana": "terminados"})


@router.post("/terminados/guardar")
async def guardar_terminado(request: Request):
    """Crea un producto terminado (con su cantidad inicial) o cambia nombre, categoría y nota de uno existente."""
    _rol(request, ROLES_EDITAR)
    d = await request.json()
    nombre = _texto(d, "nombre")
    if not nombre:
        raise HTTPException(status_code=400, detail="Escriba qué es (ej.: Base carguero de oruga TCO-500)")
    categoria = d.get("categoria") if d.get("categoria") in CATEGORIAS else CATEGORIAS[0]
    nota = _texto(d, "nota", 300) or None
    usuario = request.session.get("username")
    conn = db()
    c = conn.cursor()
    if d.get("id"):
        c.execute("UPDATE terminados SET nombre=%s, categoria=%s, nota=%s, activo=%s, actualizado=NOW(), actualizado_por=%s WHERE id=%s",
                  (nombre, categoria, nota, not d.get("quitar"), usuario, int(d["id"])))
    else:
        c.execute("SELECT id FROM terminados WHERE activo AND lower(nombre) = lower(%s)", (nombre,))
        if c.fetchone():
            conn.close()
            raise HTTPException(status_code=400, detail="Ese producto ya está en la lista: use ＋ o − en su fila")
        cantidad = _entero(d.get("cantidad") or 0, "cantidad")
        if cantidad < 0:
            conn.close()
            raise HTTPException(status_code=400, detail="La cantidad no puede ser negativa")
        c.execute("""INSERT INTO terminados (nombre, categoria, cantidad, nota, actualizado_por) VALUES (%s,%s,%s,%s,%s) RETURNING id""",
                  (nombre, categoria, cantidad, nota, usuario))
        nuevo = c.fetchone()[0]
        if cantidad:
            c.execute("INSERT INTO terminados_movs (terminado_id, cambio, queda, motivo, usuario) VALUES (%s,%s,%s,%s,%s)",
                      (nuevo, cantidad, cantidad, "Conteo inicial", usuario))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/terminados/{tid}/mover")
async def mover_terminado(request: Request, tid: int):
    """Entra o sale producto terminado; queda en el historial con el motivo."""
    _rol(request, ROLES_EDITAR)
    d = await request.json()
    cambio = _entero(d.get("cambio"), "cantidad")
    if cambio == 0:
        raise HTTPException(status_code=400, detail="Escriba cuántas entran o salen")
    motivos = MOTIVOS_ENTRA if cambio > 0 else MOTIVOS_SALE
    motivo = d.get("motivo") if d.get("motivo") in motivos else motivos[0]
    conn = db()
    c = conn.cursor()
    c.execute("SELECT cantidad FROM terminados WHERE id = %s AND activo FOR UPDATE", (tid,))
    f = c.fetchone()
    if not f:
        conn.close()
        raise HTTPException(status_code=404, detail="No se encontró ese producto")
    queda = f[0] + cambio
    if queda < 0:
        conn.close()
        raise HTTPException(status_code=400, detail=f"Solo hay {f[0]} en planta: no pueden salir {-cambio}")
    usuario = request.session.get("username")
    c.execute("UPDATE terminados SET cantidad=%s, actualizado=NOW(), actualizado_por=%s WHERE id=%s", (queda, usuario, tid))
    c.execute("INSERT INTO terminados_movs (terminado_id, cambio, queda, motivo, nota, usuario) VALUES (%s,%s,%s,%s,%s,%s)",
              (tid, cambio, queda, motivo, _texto(d, "nota", 300) or None, usuario))
    conn.commit()
    conn.close()
    return {"ok": True, "queda": queda}
