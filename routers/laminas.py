"""
Corte láser y plegado de piezas de lámina (pedido de Paula y Nilton, 9/12/2026).

1. Catálogo: las piezas de lámina de cada máquina (material, calibre, cuántas lleva cada máquina, si se pliega).
   Se llena una vez, a mano o con la plantilla de Excel (que también sirve para cargar el conteo que ya hay).
2. Corte: cada lámina cortada en la láser (material, calibre, para qué máquinas salió). Paula anota después,
   con el reporte de la láser, qué piezas salieron y cuántas: suben en «cortadas».
3. Plegado: para qué máquina y qué piezas se plegaron: pasan de «cortadas» a «plegadas».
4. Ensamble: «se armaron N máquinas» descuenta las piezas que lleva cada una.
5. Qué falta: para N máquinas (por defecto, las órdenes abiertas) qué piezas faltan por cortar y por plegar.
6. Láminas por máquina: cuántas láminas de cada tipo gasta una máquina (del Excel «costos lámina x producto»).
7. Nesteos: los PDF de la láser (diseño, Andrés) por máquina y lámina. Llenan el catálogo de piezas y, al registrar un
   corte, muestran el dibujo de la lámina con las piezas que deben salir para anotar las que salieron.
   Cada corte reparte sus láminas entre las máquinas; así se sabe, sin catálogo de piezas, si ya está cortado
   todo el inoxidable de una máquina o cuántas láminas faltan. «Se armaron N máquinas» también las descuenta.
"""
import io
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response, StreamingResponse

from database import db
from routers.inventario import fmt

router = APIRouter()

TZ = ZoneInfo("America/Bogota")
ROLES_LAMINAS = ("admin", "jefe_produccion", "inventario", "supervisor")
MATERIALES = ["Acero inoxidable", "Acero carbón (cold rolled)", "Acero carbón (hot rolled)", "Galvanizado"]
TIPOS = {"corte": "Corte láser", "plegado": "Plegado", "ensamble": "Se armó la máquina", "ajuste": "Ajuste de conteo"}
COLUMNAS_EXCEL = ["Máquina", "Pieza", "Material", "Calibre", "Cantidad por máquina", "¿Se pliega? (Sí/No)",
                  "Cortadas sin plegar (hoy)", "Plegadas (hoy)", "Nota"]


def asegurar_schema_laminas(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lam_piezas(
            id SERIAL PRIMARY KEY,
            maquina_id INTEGER NOT NULL REFERENCES maquinas(id) ON DELETE CASCADE,
            nombre TEXT NOT NULL,
            material TEXT,
            calibre TEXT,
            por_maquina NUMERIC NOT NULL DEFAULT 1,
            se_pliega BOOLEAN NOT NULL DEFAULT TRUE,
            cortadas NUMERIC NOT NULL DEFAULT 0,
            plegadas NUMERIC NOT NULL DEFAULT 0,
            nota TEXT,
            activo BOOLEAN DEFAULT TRUE,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lam_cortes(
            id SERIAL PRIMARY KEY,
            fecha DATE NOT NULL DEFAULT CURRENT_DATE,
            material TEXT,
            calibre TEXT,
            laminas NUMERIC,
            maquina_ids INTEGER[] DEFAULT '{}',
            operario TEXT,
            nota TEXT,
            detallado BOOLEAN DEFAULT FALSE,
            usuario TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lam_movs(
            id SERIAL PRIMARY KEY,
            pieza_id INTEGER NOT NULL REFERENCES lam_piezas(id) ON DELETE CASCADE,
            tipo TEXT NOT NULL,
            cantidad NUMERIC NOT NULL,
            corte_id INTEGER REFERENCES lam_cortes(id) ON DELETE SET NULL,
            operario TEXT,
            nota TEXT,
            fecha DATE NOT NULL DEFAULT CURRENT_DATE,
            usuario TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lam_tipos(
            id SERIAL PRIMARY KEY,
            nombre TEXT NOT NULL UNIQUE,
            precio NUMERIC,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lam_consumo(
            id SERIAL PRIMARY KEY,
            maquina_id INTEGER NOT NULL REFERENCES maquinas(id) ON DELETE CASCADE,
            tipo_id INTEGER NOT NULL REFERENCES lam_tipos(id) ON DELETE CASCADE,
            por_maquina NUMERIC NOT NULL,
            origen TEXT,
            UNIQUE (maquina_id, tipo_id)
        )""")
    # Láminas cortadas para cada máquina: + al cortar, − al armar (el saldo es lo que ya está cortado y no se ha usado)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lam_movs_laminas(
            id SERIAL PRIMARY KEY,
            maquina_id INTEGER NOT NULL REFERENCES maquinas(id) ON DELETE CASCADE,
            tipo_id INTEGER NOT NULL REFERENCES lam_tipos(id) ON DELETE CASCADE,
            laminas NUMERIC NOT NULL,
            tipo TEXT NOT NULL,
            corte_id INTEGER REFERENCES lam_cortes(id) ON DELETE CASCADE,
            nota TEXT,
            fecha DATE NOT NULL DEFAULT CURRENT_DATE,
            usuario TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("ALTER TABLE lam_cortes ADD COLUMN IF NOT EXISTS tipo_id INTEGER REFERENCES lam_tipos(id) ON DELETE SET NULL")
    # Nesteos de la láser (PDF de Andrés): cada nesteo es un archivo para una máquina y un tipo de lámina; trae sus hojas
    # (láminas con dibujo) y cuántas piezas salen de cada una. De ahí sale el catálogo de piezas por máquina.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lam_nesteos(
            id SERIAL PRIMARY KEY,
            maquina_id INTEGER NOT NULL REFERENCES maquinas(id) ON DELETE CASCADE,
            nombre TEXT NOT NULL,
            grupo TEXT,
            material TEXT,
            tipo_id INTEGER REFERENCES lam_tipos(id) ON DELETE SET NULL,
            maquinas_base NUMERIC,
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            usuario TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lam_hojas(
            id SERIAL PRIMARY KEY,
            nesteo_id INTEGER NOT NULL REFERENCES lam_nesteos(id) ON DELETE CASCADE,
            orden INTEGER NOT NULL,
            veces INTEGER NOT NULL DEFAULT 1,
            medida TEXT,
            imagen BYTEA
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lam_hoja_piezas(
            hoja_id INTEGER NOT NULL REFERENCES lam_hojas(id) ON DELETE CASCADE,
            pieza_id INTEGER NOT NULL REFERENCES lam_piezas(id) ON DELETE CASCADE,
            cantidad NUMERIC NOT NULL,
            PRIMARY KEY (hoja_id, pieza_id)
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lam_nesteo_piezas(
            nesteo_id INTEGER NOT NULL REFERENCES lam_nesteos(id) ON DELETE CASCADE,
            pieza_id INTEGER NOT NULL REFERENCES lam_piezas(id) ON DELETE CASCADE,
            total NUMERIC NOT NULL,
            PRIMARY KEY (nesteo_id, pieza_id)
        )""")
    cursor.execute("ALTER TABLE lam_piezas ADD COLUMN IF NOT EXISTS miniatura BYTEA")
    cursor.execute("ALTER TABLE lam_piezas ADD COLUMN IF NOT EXISTS medida TEXT")
    cursor.execute("ALTER TABLE lam_cortes ADD COLUMN IF NOT EXISTS hoja_id INTEGER REFERENCES lam_hojas(id) ON DELETE SET NULL")
    # «Otra»: cortes para algo que no es una máquina del catálogo (ej.: proyecto de Yuca), con su nombre y sus láminas
    cursor.execute("ALTER TABLE lam_cortes ADD COLUMN IF NOT EXISTS otro TEXT")
    cursor.execute("ALTER TABLE lam_cortes ADD COLUMN IF NOT EXISTS otro_laminas NUMERIC")


def nombre_tipo(texto) -> str:
    """«lamina 4,5 mm HR» → «Lámina 4.5 mm HR»: un solo nombre para la misma lámina."""
    t = re.sub(r"\s+", " ", str(texto or "")).strip()
    t = re.sub(r"(\d),(\d)", r"\1.\2", t)
    t = re.sub(r"(?i)^l[aá]mina\b", "Lámina", t)
    t = re.sub(r"(?i)(\d)\s*mm\b", r"\1 mm", t)
    t = re.sub(r"(?i)\b(hr|cr)\b", lambda m: m.group(1).upper(), t)
    return t[:1].upper() + t[1:120]


def _tipo_id(c, nombre, precio=None):
    nombre = nombre_tipo(nombre)
    if not nombre:
        raise HTTPException(status_code=400, detail="Escriba el tipo de lámina")
    c.execute("SELECT id FROM lam_tipos WHERE LOWER(nombre) = LOWER(%s)", (nombre,))
    f = c.fetchone()
    if f:
        if precio is not None:
            c.execute("UPDATE lam_tipos SET precio = %s WHERE id = %s", (precio, f[0]))
        return f[0]
    c.execute("INSERT INTO lam_tipos (nombre, precio) VALUES (%s, %s) RETURNING id", (nombre, precio))
    return c.fetchone()[0]


def _consumo(c):
    """Láminas por máquina con lo que ya hay cortado para cada una."""
    c.execute("""SELECT k.maquina_id, t.id, t.nombre, k.por_maquina,
                        COALESCE((SELECT SUM(v.laminas) FROM lam_movs_laminas v WHERE v.maquina_id = k.maquina_id AND v.tipo_id = t.id), 0)
                 FROM lam_consumo k JOIN lam_tipos t ON t.id = k.tipo_id ORDER BY k.maquina_id, t.nombre""")
    salida = [{"maquina_id": r[0], "tipo_id": r[1], "tipo": r[2], "por_maquina": float(r[3]), "cortadas": float(r[4])} for r in c.fetchall()]
    # Láminas cortadas para una máquina que no están en su consumo (para que no se pierdan de vista)
    c.execute("""SELECT v.maquina_id, t.id, t.nombre, SUM(v.laminas) FROM lam_movs_laminas v JOIN lam_tipos t ON t.id = v.tipo_id
                 WHERE NOT EXISTS (SELECT 1 FROM lam_consumo k WHERE k.maquina_id = v.maquina_id AND k.tipo_id = v.tipo_id)
                 GROUP BY v.maquina_id, t.id, t.nombre HAVING SUM(v.laminas) <> 0""")
    salida += [{"maquina_id": r[0], "tipo_id": r[1], "tipo": r[2], "por_maquina": 0, "cortadas": float(r[3])} for r in c.fetchall()]
    return salida


def _tipos(c):
    c.execute("SELECT id, nombre, precio FROM lam_tipos ORDER BY nombre")
    return [{"id": r[0], "nombre": r[1], "precio": float(r[2]) if r[2] is not None else None} for r in c.fetchall()]


def _permitido(request: Request):
    if not (request.session.get("username") and request.session.get("role") in ROLES_LAMINAS):
        raise HTTPException(status_code=401, detail="Debe iniciar sesión con un usuario de producción o inventario")


def _conn():
    conn = db()
    c = conn.cursor()
    asegurar_schema_laminas(c)
    return conn, c


def _num(valor, campo="cantidad", positivo=True, cero=False) -> Decimal:
    try:
        n = Decimal(str(valor).replace(",", ".").strip())
    except (InvalidOperation, AttributeError):
        raise HTTPException(status_code=400, detail=f"Escriba un número en {campo}")
    if not n.is_finite() or (positivo and (n < 0 or (n == 0 and not cero))):
        raise HTTPException(status_code=400, detail=f"{campo.capitalize()} debe ser mayor que cero")
    return n


def _fecha(valor) -> date:
    if not valor:
        return datetime.now(TZ).date()
    try:
        return date.fromisoformat(str(valor)[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha no válida")


def _texto(d, k, n=120):
    return (str(d.get(k) or "")).strip()[:n] or None


def _clave(texto) -> str:
    """Para comparar nombres sin tildes, mayúsculas ni espacios de más."""
    t = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9/.,]+", " ", t)).strip()


def _maquinas(c):
    c.execute("SELECT id, nombre FROM maquinas ORDER BY nombre")
    return [{"id": r[0], "nombre": r[1] or f"Máquina {r[0]}"} for r in c.fetchall()]


def _piezas(c):
    c.execute("""SELECT p.id, p.maquina_id, m.nombre, p.nombre, p.material, p.calibre, p.por_maquina, p.se_pliega,
                        p.cortadas, p.plegadas, p.nota, p.medida, p.miniatura IS NOT NULL
                 FROM lam_piezas p JOIN maquinas m ON m.id = p.maquina_id
                 WHERE COALESCE(p.activo, TRUE) ORDER BY m.nombre, p.material NULLS LAST, p.calibre NULLS LAST, p.nombre""")
    return [{"id": r[0], "maquina_id": r[1], "maquina": r[2], "nombre": r[3], "material": r[4] or "", "calibre": r[5] or "",
             "por_maquina": float(r[6]), "se_pliega": r[7], "cortadas": float(r[8]), "plegadas": float(r[9]), "nota": r[10] or "",
             "medida": r[11] or "", "mini": r[12]}
            for r in c.fetchall()]


def _ordenes_abiertas(c):
    c.execute("SELECT maquina_id, COALESCE(SUM(cantidad), 0) FROM ordenes WHERE estado = 'ABIERTA' GROUP BY maquina_id")
    return {r[0]: int(r[1]) for r in c.fetchall() if r[0]}


def _cortes(c, limite=60):
    c.execute("""SELECT k.id, k.fecha, k.material, k.calibre, k.laminas, k.maquina_ids, k.operario, k.nota, k.detallado,
                        (SELECT COALESCE(SUM(cantidad), 0) FROM lam_movs WHERE corte_id = k.id), t.nombre, k.hoja_id,
                        n.nombre, h.orden, (SELECT COUNT(*) FROM lam_hojas WHERE nesteo_id = n.id), k.otro, k.otro_laminas
                 FROM lam_cortes k LEFT JOIN lam_tipos t ON t.id = k.tipo_id
                 LEFT JOIN lam_hojas h ON h.id = k.hoja_id LEFT JOIN lam_nesteos n ON n.id = h.nesteo_id
                 ORDER BY k.detallado, k.fecha DESC, k.id DESC LIMIT %s""", (limite,))
    cortes = [{"id": r[0], "fecha": r[1].isoformat(), "fecha_txt": r[1].strftime("%d/%m/%Y"), "material": r[2] or "",
               "calibre": r[3] or "", "laminas": float(r[4]) if r[4] is not None else None, "maquina_ids": list(r[5] or []),
               "operario": r[6] or "", "nota": r[7] or "", "detallado": r[8], "piezas": float(r[9]), "tipo": r[10] or "",
               "reparto": {}, "hoja_id": r[11], "otro": r[15] or "", "otro_laminas": float(r[16]) if r[16] is not None else None,
               "hoja": (f"{r[12]} · hoja {r[13]} de {r[14]}" if r[14] and r[14] > 1 else r[12]) if r[11] else ""} for r in c.fetchall()]
    if cortes:
        c.execute("SELECT corte_id, maquina_id, SUM(laminas) FROM lam_movs_laminas WHERE corte_id = ANY(%s) GROUP BY 1, 2",
                  ([k["id"] for k in cortes],))
        por_id = {k["id"]: k for k in cortes}
        for corte_id, maquina_id, laminas in c.fetchall():
            por_id[corte_id]["reparto"][maquina_id] = float(laminas)
    return cortes


def _movs(c, limite=300):
    """Historial de piezas y de láminas juntos, lo más reciente primero."""
    c.execute("""SELECT v.fecha, m.nombre, p.nombre, v.tipo, v.cantidad, v.operario, v.nota, v.usuario, p.material, p.calibre, v.creado
                 FROM lam_movs v JOIN lam_piezas p ON p.id = v.pieza_id JOIN maquinas m ON m.id = p.maquina_id
                 ORDER BY v.creado DESC, v.id DESC LIMIT %s""", (limite,))
    filas = [{"fecha": r[0].strftime("%d/%m/%Y"), "maquina": r[1], "pieza": r[2], "tipo": TIPOS.get(r[3], r[3]),
              "cantidad": r[4], "operario": r[5] or "", "nota": r[6] or "", "usuario": r[7] or "",
              "lamina": " · ".join(x for x in (r[8], r[9] and f"cal. {r[9]}") if x), "orden": r[10]} for r in c.fetchall()]
    c.execute("""SELECT v.fecha, m.nombre, t.nombre, v.tipo, v.laminas, k.operario, v.nota, v.usuario, v.creado
                 FROM lam_movs_laminas v JOIN lam_tipos t ON t.id = v.tipo_id JOIN maquinas m ON m.id = v.maquina_id
                 LEFT JOIN lam_cortes k ON k.id = v.corte_id ORDER BY v.creado DESC, v.id DESC LIMIT %s""", (limite,))
    filas += [{"fecha": r[0].strftime("%d/%m/%Y"), "maquina": r[1], "pieza": f"{r[2]} (láminas)", "tipo": TIPOS.get(r[3], r[3]),
               "cantidad": r[4], "operario": r[5] or "", "nota": r[6] or "", "usuario": r[7] or "", "lamina": "", "orden": r[8]}
              for r in c.fetchall()]
    return sorted(filas, key=lambda x: x["orden"], reverse=True)[:limite]


def _plantilla(request: Request, contexto: dict):
    contexto = {"request": request, "fmt": fmt, "materiales": MATERIALES, **contexto}
    return request.app.state.templates.TemplateResponse(request=request, name="laminas.html", context=contexto)


def _mover(c, pieza_id, tipo, cantidad, usuario, fecha, operario=None, nota=None, corte_id=None):
    """Aplica un movimiento al conteo de la pieza y lo deja en el historial."""
    c.execute("SELECT se_pliega FROM lam_piezas WHERE id = %s FOR UPDATE", (pieza_id,))
    f = c.fetchone()
    if not f:
        raise HTTPException(status_code=404, detail="Pieza no encontrada")
    if tipo == "corte":
        c.execute("UPDATE lam_piezas SET cortadas = cortadas + %s WHERE id = %s", (cantidad, pieza_id))
    elif tipo == "plegado":
        c.execute("UPDATE lam_piezas SET cortadas = cortadas - %s, plegadas = plegadas + %s WHERE id = %s",
                  (cantidad, cantidad, pieza_id))
    elif tipo == "ensamble":
        col = "plegadas" if f[0] else "cortadas"
        c.execute(f"UPDATE lam_piezas SET {col} = {col} - %s WHERE id = %s", (cantidad, pieza_id))
    c.execute("""INSERT INTO lam_movs (pieza_id, tipo, cantidad, corte_id, operario, nota, fecha, usuario)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", (pieza_id, tipo, cantidad, corte_id, operario, nota, fecha, usuario))


# ===================== Páginas =====================

def _pagina(request: Request, vista: str):
    _permitido(request)
    conn, c = _conn()
    contexto = {"vista": vista, "maquinas": _maquinas(c), "piezas": _piezas(c), "ordenes": _ordenes_abiertas(c),
                "consumo": _consumo(c), "tipos": _tipos(c), "nesteos": _nesteos(c) if vista in ("corte", "nesteos") else [],
                "cortes": _cortes(c) if vista in ("corte", "historial") else [], "movs": _movs(c) if vista == "historial" else [],
                "hoy": datetime.now(TZ).date().isoformat()}
    conn.commit()
    conn.close()
    return _plantilla(request, contexto)


@router.get("/laminas", response_class=HTMLResponse)
def inicio_laminas(request: Request):
    """Inicio de láminas: lo de todos los días en tarjetas grandes y lo pendiente."""
    _permitido(request)
    conn, c = _conn()
    cortes = _cortes(c)
    ordenes = _ordenes_abiertas(c)
    nesteos = _nesteos(c)
    conn.commit()
    conn.close()
    cuenta = {"sin_detalle": sum(1 for k in cortes if not k["detallado"]), "maquinas_orden": sum(ordenes.values()),
              "nesteos": sum(1 for x in nesteos if x.get("activo")),
              "nesteos_sin_base": sum(1 for x in nesteos if x.get("activo") and not x.get("maquinas_base"))}
    return request.app.state.templates.TemplateResponse(request=request, name="laminas_inicio.html",
                                                        context={"request": request, "cuenta": cuenta, "vista": "inicio"})


@router.get("/laminas/falta", response_class=HTMLResponse)
def ver_faltantes(request: Request):
    return _pagina(request, "falta")


@router.get("/laminas/corte", response_class=HTMLResponse)
def ver_corte(request: Request):
    return _pagina(request, "corte")


@router.get("/laminas/plegado", response_class=HTMLResponse)
def ver_plegado(request: Request):
    return _pagina(request, "plegado")


@router.get("/laminas/piezas", response_class=HTMLResponse)
def ver_piezas(request: Request):
    return _pagina(request, "piezas")


@router.get("/laminas/consumo", response_class=HTMLResponse)
def ver_consumo(request: Request):
    return _pagina(request, "consumo")


@router.get("/laminas/nesteos", response_class=HTMLResponse)
def ver_nesteos(request: Request):
    return _pagina(request, "nesteos")


@router.get("/laminas/historial", response_class=HTMLResponse)
def ver_historial(request: Request):
    return _pagina(request, "historial")


# ===================== Catálogo =====================

@router.post("/laminas/pieza")
async def guardar_pieza(request: Request):
    _permitido(request)
    d = await request.json()
    nombre = _texto(d, "nombre", 120)
    if not nombre:
        raise HTTPException(status_code=400, detail="Escriba el nombre de la pieza")
    maquina_id = int(d["maquina_id"]) if str(d.get("maquina_id") or "").isdigit() else None
    if not maquina_id:
        raise HTTPException(status_code=400, detail="Escoja la máquina")
    por = _num(d.get("por_maquina") or 1, "cantidad por máquina")
    valores = (maquina_id, nombre, _texto(d, "material", 60), _texto(d, "calibre", 30), por, bool(d.get("se_pliega")), _texto(d, "nota", 200))
    conn, c = _conn()
    if d.get("id"):
        pid = int(d["id"])
        c.execute("""UPDATE lam_piezas SET maquina_id=%s, nombre=%s, material=%s, calibre=%s, por_maquina=%s, se_pliega=%s, nota=%s,
                     activo=%s WHERE id=%s""", valores + (not d.get("quitar"), pid))
    else:
        c.execute("""INSERT INTO lam_piezas (maquina_id, nombre, material, calibre, por_maquina, se_pliega, nota)
                     VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""", valores)
        pid = c.fetchone()[0]
    conn.commit()
    conn.close()
    return {"ok": True, "id": pid}


@router.post("/laminas/pieza/{pieza_id}/conteo")
async def ajustar_conteo(request: Request, pieza_id: int):
    """Conteo físico: deja las cortadas y plegadas en lo que hay de verdad (queda en el historial como ajuste)."""
    _permitido(request)
    d = await request.json()
    conn, c = _conn()
    c.execute("SELECT cortadas, plegadas FROM lam_piezas WHERE id = %s FOR UPDATE", (pieza_id,))
    f = c.fetchone()
    if not f:
        conn.close()
        raise HTTPException(status_code=404, detail="Pieza no encontrada")
    nuevas = {}
    for col, actual in (("cortadas", f[0]), ("plegadas", f[1])):
        v = d.get(col)
        nuevas[col] = _num(v, col, cero=True) if str(v if v is not None else "").strip() != "" else actual
    _ajustar(c, pieza_id, f, nuevas, request.session.get("username"), _texto(d, "nota", 200) or "Conteo físico")
    conn.commit()
    conn.close()
    return {"ok": True}


def _ajustar(c, pieza_id, actuales, nuevas, usuario, nota):
    cambio = (nuevas["cortadas"] - actuales[0]) + (nuevas["plegadas"] - actuales[1])
    if nuevas["cortadas"] == actuales[0] and nuevas["plegadas"] == actuales[1]:
        return
    c.execute("UPDATE lam_piezas SET cortadas = %s, plegadas = %s WHERE id = %s", (nuevas["cortadas"], nuevas["plegadas"], pieza_id))
    detalle = f"{nota} · cortadas {fmt(actuales[0])}→{fmt(nuevas['cortadas'])}, plegadas {fmt(actuales[1])}→{fmt(nuevas['plegadas'])}"
    c.execute("""INSERT INTO lam_movs (pieza_id, tipo, cantidad, nota, fecha, usuario) VALUES (%s,'ajuste',%s,%s,%s,%s)""",
              (pieza_id, cambio, detalle[:200], datetime.now(TZ).date(), usuario))


# ===================== Corte, plegado y ensamble =====================

def _lineas(d):
    """[(pieza_id, cantidad)] de las líneas con cantidad."""
    salida = []
    for l in d.get("piezas") or []:
        if str(l.get("cantidad") or "").strip() in ("", "0"):
            continue
        salida.append((int(l["pieza_id"]), _num(l["cantidad"], "cantidad")))
    return salida


@router.post("/laminas/corte")
async def guardar_corte(request: Request):
    """Una lámina (o varias iguales) cortada en la láser; las piezas se pueden anotar ahora o después."""
    _permitido(request)
    d = await request.json()
    ids = sorted({int(x) for x in d.get("maquina_ids") or [] if str(x).isdigit()})
    otro = _texto(d, "otro", 80) or None
    otro_laminas = _num(d.get("otro_laminas"), "láminas") if otro and str(d.get("otro_laminas") or "").strip() not in ("", "0") else None
    if not ids and not otro:
        raise HTTPException(status_code=400, detail="Marque para qué máquinas salió el corte (o «Otra» y escriba cuál)")
    reparto = {}
    for mid, v in (d.get("reparto") or {}).items():
        if str(mid).isdigit() and int(mid) in ids and str(v or "").strip() not in ("", "0"):
            reparto[int(mid)] = _num(v, "láminas")
    laminas = (sum(reparto.values(), Decimal(0)) + (otro_laminas or 0)) or (_num(d.get("laminas"), "láminas") if str(d.get("laminas") or "").strip() else None)
    piezas = _lineas(d)
    fecha = _fecha(d.get("fecha"))
    usuario = request.session.get("username")
    conn, c = _conn()
    tipo_id = _tipo_id(c, d.get("tipo")) if str(d.get("tipo") or "").strip() else None
    if (reparto or otro_laminas) and not tipo_id:
        conn.close()
        raise HTTPException(status_code=400, detail="Escriba qué lámina se cortó (ej.: Lámina 0.85 mm inox 430)")
    if tipo_id and not d.get("material"):
        c.execute("SELECT nombre FROM lam_tipos WHERE id = %s", (tipo_id,))
        d["material"] = c.fetchone()[0]
    hoja_id = int(d["hoja_id"]) if str(d.get("hoja_id") or "").isdigit() else None
    if d.get("id"):
        corte_id = int(d["id"])
        c.execute("""UPDATE lam_cortes SET fecha=%s, material=%s, calibre=%s, laminas=%s, maquina_ids=%s, operario=%s, nota=%s,
                     tipo_id=%s, hoja_id=COALESCE(%s, hoja_id), otro=%s, otro_laminas=%s WHERE id=%s RETURNING detallado""",
                  (fecha, _texto(d, "material", 120), _texto(d, "calibre", 30), laminas, ids, _texto(d, "operario", 60),
                   _texto(d, "nota", 200), tipo_id, hoja_id, otro, otro_laminas, corte_id))
        if not c.fetchone():
            conn.close()
            raise HTTPException(status_code=404, detail="Corte no encontrado")
    else:
        c.execute("""INSERT INTO lam_cortes (fecha, material, calibre, laminas, maquina_ids, operario, nota, usuario, tipo_id, hoja_id, otro, otro_laminas)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                  (fecha, _texto(d, "material", 120), _texto(d, "calibre", 30), laminas, ids, _texto(d, "operario", 60),
                   _texto(d, "nota", 200), usuario, tipo_id, hoja_id, otro, otro_laminas))
        corte_id = c.fetchone()[0]
    # El reparto de láminas por máquina se reemplaza entero (al corregir el corte no se duplica)
    c.execute("DELETE FROM lam_movs_laminas WHERE corte_id = %s", (corte_id,))
    for maquina_id, n in reparto.items():
        c.execute("""INSERT INTO lam_movs_laminas (maquina_id, tipo_id, laminas, tipo, corte_id, fecha, usuario)
                     VALUES (%s,%s,%s,'corte',%s,%s,%s)""", (maquina_id, tipo_id, n, corte_id, fecha, usuario))
    for pieza_id, cant in piezas:
        _mover(c, pieza_id, "corte", cant, usuario, fecha, _texto(d, "operario", 60), None, corte_id)
    if piezas or reparto or otro_laminas:
        c.execute("UPDATE lam_cortes SET detallado = TRUE WHERE id = %s", (corte_id,))
    conn.commit()
    conn.close()
    return {"ok": True, "id": corte_id}


@router.post("/laminas/corte/{corte_id}/borrar")
def borrar_corte(request: Request, corte_id: int):
    """Solo si todavía no tiene piezas anotadas (si las tiene, se corrige con «Ajustar conteo»)."""
    _permitido(request)
    conn, c = _conn()
    c.execute("SELECT COUNT(*) FROM lam_movs WHERE corte_id = %s", (corte_id,))
    if c.fetchone()[0]:
        conn.close()
        raise HTTPException(status_code=400, detail="Este corte ya tiene piezas anotadas: corrija el conteo de la pieza en «Piezas»")
    c.execute("DELETE FROM lam_cortes WHERE id = %s", (corte_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/laminas/plegado")
async def guardar_plegado(request: Request):
    _permitido(request)
    d = await request.json()
    piezas = _lineas(d)
    if not piezas:
        raise HTTPException(status_code=400, detail="Escriba cuántas se plegaron de al menos una pieza")
    fecha = _fecha(d.get("fecha"))
    conn, c = _conn()
    for pieza_id, cant in piezas:
        _mover(c, pieza_id, "plegado", cant, request.session.get("username"), fecha, _texto(d, "operario", 60), _texto(d, "nota", 200))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/laminas/ensamble")
async def guardar_ensamble(request: Request):
    """Se armaron N máquinas: salen del conteo las piezas que lleva cada una."""
    _permitido(request)
    d = await request.json()
    maquina_id = int(d.get("maquina_id") or 0)
    n = _num(d.get("cantidad"), "cantidad de máquinas")
    conn, c = _conn()
    c.execute("SELECT id, por_maquina FROM lam_piezas WHERE maquina_id = %s AND COALESCE(activo, TRUE)", (maquina_id,))
    filas = c.fetchall()
    c.execute("SELECT tipo_id, por_maquina FROM lam_consumo WHERE maquina_id = %s", (maquina_id,))
    laminas = c.fetchall()
    if not filas and not laminas:
        conn.close()
        raise HTTPException(status_code=400, detail="Esa máquina no tiene piezas ni láminas registradas")
    fecha, usuario, nota = _fecha(d.get("fecha")), request.session.get("username"), f"{fmt(n)} máquina(s) armada(s)"
    for pieza_id, por in filas:
        _mover(c, pieza_id, "ensamble", por * n, usuario, fecha, None, nota)
    for tipo_id, por in laminas:
        # Solo se descuenta lo que había registrado como cortado (si no se registró el corte, no queda en negativo)
        c.execute("SELECT COALESCE(SUM(laminas), 0) FROM lam_movs_laminas WHERE maquina_id = %s AND tipo_id = %s", (maquina_id, tipo_id))
        sale = min(por * n, max(c.fetchone()[0], Decimal(0)))
        if sale > 0:
            c.execute("""INSERT INTO lam_movs_laminas (maquina_id, tipo_id, laminas, tipo, nota, fecha, usuario)
                         VALUES (%s,%s,%s,'ensamble',%s,%s,%s)""", (maquina_id, tipo_id, -sale, nota, fecha, usuario))
    conn.commit()
    conn.close()
    return {"ok": True}


# ===================== Excel =====================

@router.get("/laminas/plantilla.xlsx")
def descargar_plantilla(request: Request):
    """Plantilla para llenar el catálogo (y el conteo de hoy). Si ya hay piezas, vienen llenas para corregirlas."""
    _permitido(request)
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    conn, c = _conn()
    maquinas = _maquinas(c)
    piezas = _piezas(c)
    conn.close()
    wb = Workbook()
    ws = wb.active
    ws.title = "Piezas"
    ws.append(COLUMNAS_EXCEL)
    for celda in ws[1]:
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill("solid", fgColor="2E7D32")
        celda.alignment = Alignment(wrap_text=True, vertical="center")
    for p in piezas:
        ws.append([p["maquina"], p["nombre"], p["material"], p["calibre"], p["por_maquina"], "Sí" if p["se_pliega"] else "No",
                   p["cortadas"], p["plegadas"], p["nota"]])
    for col, ancho in zip("ABCDEFGHI", (30, 34, 26, 10, 12, 12, 14, 12, 30)):
        ws.column_dimensions[col].width = ancho
    ws.row_dimensions[1].height = 34
    ws.freeze_panes = "A2"
    lista = wb.create_sheet("Listas")
    for i, m in enumerate(maquinas, start=1):
        lista.cell(row=i, column=1, value=m["nombre"])
    for i, m in enumerate(MATERIALES, start=1):
        lista.cell(row=i, column=2, value=m)
    lista.sheet_state = "hidden"
    hasta = 2000
    dv_maq = DataValidation(type="list", formula1=f"=Listas!$A$1:$A${max(len(maquinas), 1)}", allow_blank=True)
    dv_mat = DataValidation(type="list", formula1=f"=Listas!$B$1:$B${len(MATERIALES)}", allow_blank=True)
    dv_mat.showErrorMessage = False  # se puede escribir otro material
    dv_si = DataValidation(type="list", formula1='"Sí,No"', allow_blank=True)
    for dv, col in ((dv_maq, "A"), (dv_mat, "C"), (dv_si, "F")):
        ws.add_data_validation(dv)
        dv.add(f"{col}2:{col}{hasta}")
    ayuda = wb.create_sheet("Cómo llenarla")
    for fila in [
        ["Cómo llenar la plantilla de piezas de lámina"],
        [""],
        ["• Una fila por pieza de lámina de cada máquina. Si la misma pieza va en dos máquinas, va en dos filas."],
        ["• Máquina: escójala de la lista (son los productos de producción de la app)."],
        ["• Calibre: como lo dicen en planta (ej.: 16, 14, 1/8)."],
        ["• Cantidad por máquina: cuántas de esa pieza lleva UNA máquina."],
        ["• ¿Se pliega?: Sí si después del corte pasa por la plegadora; No si queda lista al salir de la láser."],
        ["• Cortadas sin plegar / Plegadas (hoy): lo que hay contado hoy (el conteo con don Carlos). Si se deja vacío, no se cambia."],
        ["• Al subirla, las piezas que ya existen (misma máquina y mismo nombre) se actualizan; las nuevas se crean."],
    ]:
        ayuda.append(fila)
    ayuda["A1"].font = Font(bold=True, size=14)
    ayuda.column_dimensions["A"].width = 120
    salida = io.BytesIO()
    wb.save(salida)
    salida.seek(0)
    return StreamingResponse(salida, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": 'attachment; filename="piezas-de-lamina.xlsx"'})


def _si_no(valor) -> bool:
    return _clave(valor) not in ("no", "n", "0", "false", "")


@router.post("/laminas/importar")
async def importar(request: Request, archivo: UploadFile = File(...)):
    _permitido(request)
    from openpyxl import load_workbook
    try:
        wb = load_workbook(io.BytesIO(await archivo.read()), data_only=True, read_only=True)
    except Exception:  # noqa: BLE001 — cualquier archivo que no sea un Excel válido
        raise HTTPException(status_code=400, detail="No se pudo leer el archivo: súbalo en formato Excel (.xlsx)")
    ws = wb["Piezas"] if "Piezas" in wb.sheetnames else wb.worksheets[0]
    filas = list(ws.iter_rows(values_only=True))
    if not filas:
        raise HTTPException(status_code=400, detail="El archivo está vacío")
    encabezado = [_clave(x) for x in filas[0]]

    def col(*nombres):
        for n in nombres:
            for i, e in enumerate(encabezado):
                if e.startswith(n):
                    return i
        return None
    i_maq, i_pie, i_mat, i_cal = col("maquina"), col("pieza"), col("material"), col("calibre")
    i_por, i_ple, i_cor, i_pgs, i_not = col("cantidad"), col("se pliega", "pliega"), col("cortadas"), col("plegadas"), col("nota")
    if i_maq is None or i_pie is None:
        raise HTTPException(status_code=400, detail="No encontré las columnas «Máquina» y «Pieza»: use la plantilla de la app")
    usuario = request.session.get("username")
    conn, c = _conn()
    maquinas = {_clave(m["nombre"]): m["id"] for m in _maquinas(c)}
    creadas = actualizadas = 0
    errores = []

    def val(fila, i):
        return fila[i] if i is not None and i < len(fila) else None
    for n, fila in enumerate(filas[1:], start=2):
        nombre = str(val(fila, i_pie) or "").strip()
        maq = str(val(fila, i_maq) or "").strip()
        if not nombre and not maq:
            continue
        maquina_id = maquinas.get(_clave(maq))
        if not maquina_id:
            errores.append(f"Fila {n}: no existe la máquina «{maq}»")
            continue
        if not nombre:
            errores.append(f"Fila {n}: falta el nombre de la pieza")
            continue
        try:
            por = _num(val(fila, i_por) or 1, "cantidad por máquina")
            cortadas = _num(val(fila, i_cor), "cortadas", cero=True) if str(val(fila, i_cor) or "").strip() != "" else None
            plegadas = _num(val(fila, i_pgs), "plegadas", cero=True) if str(val(fila, i_pgs) or "").strip() != "" else None
        except HTTPException as e:
            errores.append(f"Fila {n}: {e.detail}")
            continue
        material = str(val(fila, i_mat) or "").strip()[:60] or None
        calibre = str(val(fila, i_cal) or "").strip()[:30] or None
        if calibre and calibre.endswith(".0"):
            calibre = calibre[:-2]
        se_pliega = _si_no(val(fila, i_ple)) if i_ple is not None and val(fila, i_ple) is not None else True
        nota = str(val(fila, i_not) or "").strip()[:200] or None
        c.execute("""SELECT id, cortadas, plegadas FROM lam_piezas WHERE maquina_id = %s AND LOWER(nombre) = LOWER(%s)
                     ORDER BY COALESCE(activo, TRUE) DESC, id LIMIT 1""", (maquina_id, nombre[:120]))
        f = c.fetchone()
        if f:
            c.execute("""UPDATE lam_piezas SET material=%s, calibre=%s, por_maquina=%s, se_pliega=%s, nota=COALESCE(%s, nota), activo=TRUE
                         WHERE id=%s""", (material, calibre, por, se_pliega, nota, f[0]))
            pid, actuales = f[0], (f[1], f[2])
            actualizadas += 1
        else:
            c.execute("""INSERT INTO lam_piezas (maquina_id, nombre, material, calibre, por_maquina, se_pliega, nota)
                         VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""", (maquina_id, nombre[:120], material, calibre, por, se_pliega, nota))
            pid, actuales = c.fetchone()[0], (Decimal(0), Decimal(0))
            creadas += 1
        if cortadas is not None or plegadas is not None:
            _ajustar(c, pid, actuales, {"cortadas": cortadas if cortadas is not None else actuales[0],
                                        "plegadas": plegadas if plegadas is not None else actuales[1]}, usuario, "Conteo del Excel")
    conn.commit()
    conn.close()
    return {"ok": True, "creadas": creadas, "actualizadas": actualizadas, "errores": errores[:30]}


# ===================== Láminas por máquina =====================

@router.post("/laminas/consumo")
async def guardar_consumo(request: Request):
    """Cuántas láminas de un tipo gasta una máquina (0 o vacío la quita)."""
    _permitido(request)
    d = await request.json()
    maquina_id = int(d.get("maquina_id") or 0)
    conn, c = _conn()
    tipo_id = _tipo_id(c, d.get("tipo"))
    if str(d.get("por_maquina") or "").strip() in ("", "0"):
        c.execute("DELETE FROM lam_consumo WHERE maquina_id = %s AND tipo_id = %s", (maquina_id, tipo_id))
    else:
        c.execute("""INSERT INTO lam_consumo (maquina_id, tipo_id, por_maquina, origen) VALUES (%s,%s,%s,'manual')
                     ON CONFLICT (maquina_id, tipo_id) DO UPDATE SET por_maquina = EXCLUDED.por_maquina""",
                  (maquina_id, tipo_id, _num(d.get("por_maquina"), "láminas por máquina")))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/laminas/consumo/{maquina_id}/conteo")
async def ajustar_laminas(request: Request, maquina_id: int):
    """Conteo físico de lo que ya hay cortado para una máquina, por tipo de lámina (en láminas)."""
    _permitido(request)
    d = await request.json()
    tipo_id = int(d.get("tipo_id") or 0)
    nuevo = _num(d.get("cortadas"), "cortadas", cero=True)
    conn, c = _conn()
    c.execute("SELECT COALESCE(SUM(laminas), 0) FROM lam_movs_laminas WHERE maquina_id = %s AND tipo_id = %s", (maquina_id, tipo_id))
    diferencia = nuevo - c.fetchone()[0]
    if diferencia:
        c.execute("""INSERT INTO lam_movs_laminas (maquina_id, tipo_id, laminas, tipo, nota, fecha, usuario)
                     VALUES (%s,%s,%s,'ajuste','Conteo físico',%s,%s)""",
                  (maquina_id, tipo_id, diferencia, datetime.now(TZ).date(), request.session.get("username")))
    conn.commit()
    conn.close()
    return {"ok": True}


def _clave_maquina(texto) -> str:
    t = _clave(texto).replace("semi integrado", "semintegrado").replace("semi-integrado", "semintegrado")
    t = re.sub(r"\b2 y media\b|\b2 x 1/2\b|\b2 1/2\b", "2.5", t)
    t = re.sub(r"\b3 y media\b|\b3 x 1/2\b|\b3 1/2\b", "3.5", t)
    return t


def maquina_de_hoja(titulo, maquinas):
    """La máquina cuya palabras están todas en el nombre de la hoja (la más específica)."""
    hoja = set(_clave_maquina(titulo).split())
    mejores = [(len(set(_clave_maquina(m["nombre"]).split())), m) for m in maquinas
               if set(_clave_maquina(m["nombre"]).split()) and set(_clave_maquina(m["nombre"]).split()) <= hoja]
    return max(mejores, key=lambda x: x[0])[1] if mejores else None


def leer_costos(wb, maquinas):
    """Excel «costos lámina x producto»: una hoja por máquina. El primer bloque «Referencia de lámina» trae los precios;
    el segundo, cuántas láminas gasta un lote y cuántas por unidad (3.ª columna)."""
    resultado, errores, precios = [], [], {}
    for ws in wb.worksheets:
        filas = [r for r in ws.iter_rows(values_only=True) if any(v is not None for v in r)]
        bloques = [i for i, r in enumerate(filas) if _clave(r[0]).startswith("referencia de lamina")]
        if _clave(ws.title).startswith("precio"):
            for r in filas[1:]:
                if r[0] and isinstance(r[1], (int, float)):
                    precios[nombre_tipo(r[0])] = r[1]
            continue
        if len(bloques) < 2:
            continue
        maquina = maquina_de_hoja(ws.title, maquinas)
        if not maquina:
            errores.append(f"Hoja «{ws.title}»: no encontré esa máquina en la app")
            continue
        propios = []
        for r in filas[bloques[0] + 1:bloques[1]]:
            if r[0]:
                propios.append(nombre_tipo(r[0]))
                if len(r) > 2 and isinstance(r[2], (int, float)):
                    precios.setdefault(nombre_tipo(r[0]), r[2])
        consumo = {}
        for r in filas[bloques[1] + 1:]:
            if not r[0] or _clave(r[0]).startswith(("tiempo", "referencia", "capacidad", "jornada", "eficiencia")):
                break
            por = r[2] if len(r) > 2 and isinstance(r[2], (int, float)) else None
            if not por:
                continue
            nombre = nombre_tipo(r[0])
            # «Lámina 6 mm» sin material: se toma el de la lista de precios de la misma hoja si hay uno solo que encaje
            if nombre not in propios:
                encajan = sorted({p for p in propios if p.lower().startswith(nombre.lower() + " ")})
                if len(encajan) == 1:
                    nombre = encajan[0]
            consumo[nombre] = consumo.get(nombre, 0) + por
        resultado.append({"maquina": maquina, "consumo": consumo})
    return resultado, errores, precios


@router.post("/laminas/consumo/importar")
async def importar_costos(request: Request, archivo: UploadFile = File(...)):
    _permitido(request)
    from openpyxl import load_workbook
    try:
        wb = load_workbook(io.BytesIO(await archivo.read()), data_only=True, read_only=True)
    except Exception:  # noqa: BLE001 — cualquier archivo que no sea un Excel válido
        raise HTTPException(status_code=400, detail="No se pudo leer el archivo: súbalo en formato Excel (.xlsx)")
    conn, c = _conn()
    resultado, errores, precios = leer_costos(wb, _maquinas(c))
    if not resultado:
        conn.close()
        raise HTTPException(status_code=400, detail="No encontré hojas de máquinas con el bloque «Referencia de lámina»"
                                                    + ("; " + "; ".join(errores) if errores else ""))
    lineas = 0
    for x in resultado:
        # Lo que vino de un Excel anterior se reemplaza; lo puesto a mano se respeta
        c.execute("DELETE FROM lam_consumo WHERE maquina_id = %s AND origen = 'excel'", (x["maquina"]["id"],))
        for nombre, por in x["consumo"].items():
            tipo_id = _tipo_id(c, nombre, precios.get(nombre))
            c.execute("""INSERT INTO lam_consumo (maquina_id, tipo_id, por_maquina, origen) VALUES (%s,%s,%s,'excel')
                         ON CONFLICT (maquina_id, tipo_id) DO UPDATE SET por_maquina = EXCLUDED.por_maquina""",
                      (x["maquina"]["id"], tipo_id, round(Decimal(str(por)), 4)))
            lineas += 1
    for nombre, precio in precios.items():
        _tipo_id(c, nombre, precio)
    conn.commit()
    conn.close()
    return {"ok": True, "maquinas": [x["maquina"]["nombre"] for x in resultado], "lineas": lineas, "errores": errores}


# ===================== Nesteos de la láser =====================

def tipo_de_material(material: str) -> str:
    """«3 mm HR» → «Lámina 3 mm HR»; «CALIBRE 18 CR» → «Lámina 1.2 mm CR»; «SS430 CALIBRE 20 SATINADO» → «Lámina 0.85 mm inox 430»."""
    m = str(material or "").upper().replace(",", ".")
    esp = re.search(r"(\d+(?:\.\d+)?)\s*MM", m)
    calibres = {"16": "1.5", "18": "1.2", "20": "0.85", "22": "0.7"}
    cal = re.search(r"CALIBRE\s*(\d+)", m)
    grosor = esp.group(1) if esp else calibres.get(cal.group(1)) if cal else None
    if "304" in m or "430" in m or "INOX" in m or re.search(r"\bSS\b", m):
        aleacion = "304" if "304" in m else "430"
        return f"Lámina {grosor or '0.85'} mm inox {aleacion}"
    acabado = "CR" if re.search(r"\bCR\b", m) else "HR" if re.search(r"\bHR\b", m) else ""
    return nombre_tipo(" ".join(x for x in ("Lámina", f"{grosor} mm" if grosor else m.title(), acabado) if x))


def _tipo_existente(c, nombre):
    """El tipo de lámina que ya está en la app con ese nombre (o sin «HR», como «Lámina 9 mm»); si no, se crea."""
    for candidato in (nombre, re.sub(r"\s+HR$", "", nombre)):
        c.execute("SELECT id FROM lam_tipos WHERE LOWER(nombre) = LOWER(%s)", (nombre_tipo(candidato),))
        f = c.fetchone()
        if f:
            return f[0]
    return _tipo_id(c, nombre)


def recalcular_piezas(c, pieza_ids=None, maquina_id=None):
    """Cada pieza de nesteo lleva por máquina la suma de (total del nesteo / para cuántas máquinas es) de sus nesteos activos.
    Los nesteos sin número de máquinas no suman (quedan «por confirmar»)."""
    if pieza_ids is None:
        c.execute("""SELECT DISTINCT np.pieza_id FROM lam_nesteo_piezas np JOIN lam_nesteos n ON n.id = np.nesteo_id
                     WHERE n.maquina_id = %s""", (maquina_id,))
        pieza_ids = [r[0] for r in c.fetchall()]
    for pid in pieza_ids:
        c.execute("""SELECT COUNT(*) FILTER (WHERE n.activo),
                            COALESCE(SUM(np.total / n.maquinas_base) FILTER (WHERE n.activo AND n.maquinas_base > 0), 0)
                     FROM lam_nesteo_piezas np JOIN lam_nesteos n ON n.id = np.nesteo_id WHERE np.pieza_id = %s""", (pid,))
        activos, por = c.fetchone()
        c.execute("UPDATE lam_piezas SET por_maquina = %s, activo = %s WHERE id = %s", (round(por, 4), activos > 0, pid))


def importar_nesteo(c, maquina_id, datos_pdf, nombre, grupo=None, maquinas_base=None, tipo=None, usuario=None, activo=True):
    """Carga (o reemplaza, si ya hay uno con el mismo nombre en esa máquina) un PDF de nesteo."""
    from nesteo_pdf import base_sugerida, clave_pieza, leer_nesteo
    try:
        r = leer_nesteo(datos_pdf)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if maquinas_base is None:
        maquinas_base = base_sugerida(r["partes"])
    tipo_id = _tipo_existente(c, tipo or tipo_de_material(r["material"]))
    c.execute("SELECT nombre FROM lam_tipos WHERE id = %s", (tipo_id,))
    material = c.fetchone()[0]
    c.execute("SELECT id FROM lam_nesteos WHERE maquina_id = %s AND LOWER(nombre) = LOWER(%s)", (maquina_id, nombre))
    previos = [f[0] for f in c.fetchall()]
    afectadas = set()
    if previos:
        c.execute("SELECT pieza_id FROM lam_nesteo_piezas WHERE nesteo_id = ANY(%s)", (previos,))
        afectadas |= {f[0] for f in c.fetchall()}
        c.execute("DELETE FROM lam_nesteos WHERE id = ANY(%s)", (previos,))
    c.execute("""INSERT INTO lam_nesteos (maquina_id, nombre, grupo, material, tipo_id, maquinas_base, activo, usuario)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
              (maquina_id, nombre[:160], grupo, r["material"], tipo_id, maquinas_base, activo, usuario))
    nesteo_id = c.fetchone()[0]
    # Las piezas de la máquina se reconocen por el nombre (sin espacios ni signos), así se reusan entre nesteos
    c.execute("SELECT id, nombre FROM lam_piezas WHERE maquina_id = %s ORDER BY COALESCE(activo, TRUE) DESC, id", (maquina_id,))
    existentes = {}
    for pid, pnombre in c.fetchall():
        existentes.setdefault(clave_pieza(pnombre), pid)
    ids = {}
    for k, p in r["partes"].items():
        pid = existentes.get(k)
        if pid:
            c.execute("""UPDATE lam_piezas SET material = %s, medida = COALESCE(%s, medida), miniatura = COALESCE(%s, miniatura)
                         WHERE id = %s""", (material, p["medida"] or None, p["miniatura"], pid))
        else:
            c.execute("""INSERT INTO lam_piezas (maquina_id, nombre, material, medida, miniatura, por_maquina, nota)
                         VALUES (%s,%s,%s,%s,%s,0,%s) RETURNING id""",
                      (maquina_id, p["nombre"][:120], material, p["medida"] or None, p["miniatura"], f"Nesteo: {nombre}"[:200]))
            pid = c.fetchone()[0]
            existentes[k] = pid
        ids[k] = pid
        c.execute("""INSERT INTO lam_nesteo_piezas (nesteo_id, pieza_id, total) VALUES (%s,%s,%s)
                     ON CONFLICT (nesteo_id, pieza_id) DO UPDATE SET total = lam_nesteo_piezas.total + EXCLUDED.total""",
                  (nesteo_id, pid, p["total"]))
    for h in r["hojas"]:
        c.execute("INSERT INTO lam_hojas (nesteo_id, orden, veces, medida, imagen) VALUES (%s,%s,%s,%s,%s) RETURNING id",
                  (nesteo_id, h["orden"], h["veces"], h["medida"] or None, h["imagen"]))
        hoja_id = c.fetchone()[0]
        for k, cant in h["piezas"].items():
            c.execute("""INSERT INTO lam_hoja_piezas (hoja_id, pieza_id, cantidad) VALUES (%s,%s,%s)
                         ON CONFLICT (hoja_id, pieza_id) DO UPDATE SET cantidad = lam_hoja_piezas.cantidad + EXCLUDED.cantidad""",
                      (hoja_id, ids[k], cant))
    recalcular_piezas(c, sorted(afectadas | set(ids.values())))
    return {"id": nesteo_id, "piezas": len(ids), "hojas": len(r["hojas"]), "laminas": sum(h["veces"] for h in r["hojas"]),
            "tipo": material, "material_pdf": r["material"], "maquinas_base": maquinas_base}


def _nesteos(c):
    c.execute("""SELECT n.id, n.maquina_id, n.nombre, n.grupo, n.material, t.nombre, n.maquinas_base, n.activo
                 FROM lam_nesteos n LEFT JOIN lam_tipos t ON t.id = n.tipo_id ORDER BY n.maquina_id, n.grupo NULLS FIRST, t.nombre, n.nombre""")
    nesteos = [{"id": r[0], "maquina_id": r[1], "nombre": r[2], "grupo": r[3] or "", "material_pdf": r[4] or "", "tipo": r[5] or "",
                "maquinas_base": float(r[6]) if r[6] is not None else None, "activo": r[7], "hojas": []} for r in c.fetchall()]
    if not nesteos:
        return []
    por_id = {n["id"]: n for n in nesteos}
    c.execute("SELECT id, nesteo_id, orden, veces, medida FROM lam_hojas WHERE nesteo_id = ANY(%s) ORDER BY nesteo_id, orden",
              (list(por_id),))
    hojas = {}
    for hid, nid, orden, veces, medida in c.fetchall():
        h = {"id": hid, "orden": orden, "veces": veces, "medida": medida or "", "piezas": []}
        hojas[hid] = h
        por_id[nid]["hojas"].append(h)
    if hojas:
        c.execute("""SELECT hp.hoja_id, p.id, p.nombre, p.medida, hp.cantidad, p.miniatura IS NOT NULL
                     FROM lam_hoja_piezas hp JOIN lam_piezas p ON p.id = hp.pieza_id WHERE hp.hoja_id = ANY(%s)
                     ORDER BY hp.hoja_id, hp.cantidad DESC, p.nombre""", (list(hojas),))
        for hid, pid, pnombre, medida, cant, mini in c.fetchall():
            hojas[hid]["piezas"].append({"pieza_id": pid, "nombre": pnombre, "medida": medida or "", "cantidad": float(cant), "mini": mini})
    return nesteos


def _numero_opcional(valor, campo):
    if str(valor if valor is not None else "").strip() == "":
        return None
    return _num(valor, campo)


@router.post("/laminas/nesteo")
async def subir_nesteo(request: Request, archivo: UploadFile = File(...)):
    _permitido(request)
    form = await request.form()
    maquina_id = int(form.get("maquina_id") or 0)
    if not maquina_id:
        raise HTTPException(status_code=400, detail="Escoja la máquina")
    datos = await archivo.read()
    if len(datos) > 40 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="El PDF pesa más de 40 MB")
    nombre = re.sub(r"\.pdf$", "", (archivo.filename or "Nesteo").rsplit("/", 1)[-1].rsplit("\\", 1)[-1], flags=re.I).strip() or "Nesteo"
    conn, c = _conn()
    c.execute("SELECT 1 FROM maquinas WHERE id = %s", (maquina_id,))
    if not c.fetchone():
        conn.close()
        raise HTTPException(status_code=400, detail="Esa máquina no existe")
    try:
        res = importar_nesteo(c, maquina_id, datos, nombre, (str(form.get("grupo") or "").strip()[:60] or None),
                              _numero_opcional(form.get("maquinas_base"), "para cuántas máquinas"),
                              (str(form.get("tipo") or "").strip() or None), request.session.get("username"))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, **res}


@router.post("/laminas/nesteo/{nesteo_id}")
async def editar_nesteo(request: Request, nesteo_id: int):
    """Para cuántas máquinas es, qué lámina, grupo (ej.: 2027) y si se usa."""
    _permitido(request)
    d = await request.json()
    conn, c = _conn()
    c.execute("SELECT maquina_id FROM lam_nesteos WHERE id = %s", (nesteo_id,))
    f = c.fetchone()
    if not f:
        conn.close()
        raise HTTPException(status_code=404, detail="Nesteo no encontrado")
    tipo_id = _tipo_id(c, d.get("tipo")) if str(d.get("tipo") or "").strip() else None
    c.execute("""UPDATE lam_nesteos SET maquinas_base = %s, tipo_id = COALESCE(%s, tipo_id), grupo = %s, activo = %s WHERE id = %s""",
              (_numero_opcional(d.get("maquinas_base"), "para cuántas máquinas"), tipo_id, _texto(d, "grupo", 60), bool(d.get("activo")), nesteo_id))
    if tipo_id:
        c.execute("""UPDATE lam_piezas SET material = (SELECT nombre FROM lam_tipos WHERE id = %s)
                     WHERE id IN (SELECT pieza_id FROM lam_nesteo_piezas WHERE nesteo_id = %s)""", (tipo_id, nesteo_id))
    recalcular_piezas(c, maquina_id=f[0])
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/laminas/nesteo/{nesteo_id}/borrar")
def borrar_nesteo(request: Request, nesteo_id: int):
    """Quita el nesteo; sus piezas se quedan con su conteo (y salen del catálogo si ya no están en otro nesteo)."""
    _permitido(request)
    conn, c = _conn()
    c.execute("SELECT pieza_id FROM lam_nesteo_piezas WHERE nesteo_id = %s", (nesteo_id,))
    piezas = [f[0] for f in c.fetchall()]
    c.execute("DELETE FROM lam_nesteos WHERE id = %s", (nesteo_id,))
    recalcular_piezas(c, piezas)
    conn.commit()
    conn.close()
    return {"ok": True}


def _png(datos):
    if not datos:
        raise HTTPException(status_code=404, detail="Sin imagen")
    return Response(content=bytes(datos), media_type="image/png", headers={"Cache-Control": "private, max-age=604800"})


@router.get("/laminas/hoja/{hoja_id}.png")
def imagen_hoja(request: Request, hoja_id: int):
    _permitido(request)
    conn, c = _conn()
    c.execute("SELECT imagen FROM lam_hojas WHERE id = %s", (hoja_id,))
    f = c.fetchone()
    conn.close()
    return _png(f and f[0])


@router.get("/laminas/pieza/{pieza_id}/miniatura.png")
def miniatura_pieza(request: Request, pieza_id: int):
    _permitido(request)
    conn, c = _conn()
    c.execute("SELECT miniatura FROM lam_piezas WHERE id = %s", (pieza_id,))
    f = c.fetchone()
    conn.close()
    return _png(f and f[0])
