"""
Corte láser y plegado de piezas de lámina (pedido de Paula y Nilton, 9/12/2026).

1. Catálogo: las piezas de lámina de cada máquina (material, calibre, cuántas lleva cada máquina, si se pliega).
   Se llena una vez, a mano o con la plantilla de Excel (que también sirve para cargar el conteo que ya hay).
2. Corte: cada lámina cortada en la láser (material, calibre, para qué máquinas salió). Paula anota después,
   con el reporte de la láser, qué piezas salieron y cuántas: suben en «cortadas».
3. Plegado: para qué máquina y qué piezas se plegaron: pasan de «cortadas» a «plegadas».
4. Ensamble: «se armaron N máquinas» descuenta las piezas que lleva cada una.
5. Qué falta: para N máquinas (por defecto, las órdenes abiertas) qué piezas faltan por cortar y por plegar.
"""
import io
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse

from database import db
from routers.inventario import fmt

router = APIRouter()

TZ = ZoneInfo("America/Bogota")
ROLES_LAMINAS = ("admin", "inventario", "supervisor")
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
                        p.cortadas, p.plegadas, p.nota
                 FROM lam_piezas p JOIN maquinas m ON m.id = p.maquina_id
                 WHERE COALESCE(p.activo, TRUE) ORDER BY m.nombre, p.material NULLS LAST, p.calibre NULLS LAST, p.nombre""")
    return [{"id": r[0], "maquina_id": r[1], "maquina": r[2], "nombre": r[3], "material": r[4] or "", "calibre": r[5] or "",
             "por_maquina": float(r[6]), "se_pliega": r[7], "cortadas": float(r[8]), "plegadas": float(r[9]), "nota": r[10] or ""}
            for r in c.fetchall()]


def _ordenes_abiertas(c):
    c.execute("SELECT maquina_id, COALESCE(SUM(cantidad), 0) FROM ordenes WHERE estado = 'ABIERTA' GROUP BY maquina_id")
    return {r[0]: int(r[1]) for r in c.fetchall() if r[0]}


def _cortes(c, limite=60):
    c.execute("""SELECT k.id, k.fecha, k.material, k.calibre, k.laminas, k.maquina_ids, k.operario, k.nota, k.detallado,
                        (SELECT COALESCE(SUM(cantidad), 0) FROM lam_movs WHERE corte_id = k.id)
                 FROM lam_cortes k ORDER BY k.detallado, k.fecha DESC, k.id DESC LIMIT %s""", (limite,))
    return [{"id": r[0], "fecha": r[1].isoformat(), "fecha_txt": r[1].strftime("%d/%m/%Y"), "material": r[2] or "",
             "calibre": r[3] or "", "laminas": float(r[4]) if r[4] is not None else None, "maquina_ids": list(r[5] or []),
             "operario": r[6] or "", "nota": r[7] or "", "detallado": r[8], "piezas": float(r[9])} for r in c.fetchall()]


def _movs(c, limite=300):
    c.execute("""SELECT v.fecha, m.nombre, p.nombre, v.tipo, v.cantidad, v.operario, v.nota, v.usuario, p.material, p.calibre
                 FROM lam_movs v JOIN lam_piezas p ON p.id = v.pieza_id JOIN maquinas m ON m.id = p.maquina_id
                 ORDER BY v.creado DESC, v.id DESC LIMIT %s""", (limite,))
    return [{"fecha": r[0].strftime("%d/%m/%Y"), "maquina": r[1], "pieza": r[2], "tipo": TIPOS.get(r[3], r[3]),
             "cantidad": r[4], "operario": r[5] or "", "nota": r[6] or "", "usuario": r[7] or "",
             "lamina": " · ".join(x for x in (r[8], r[9] and f"cal. {r[9]}") if x)} for r in c.fetchall()]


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
                "cortes": _cortes(c) if vista in ("corte", "historial") else [], "movs": _movs(c) if vista == "historial" else [],
                "hoy": datetime.now(TZ).date().isoformat()}
    conn.commit()
    conn.close()
    return _plantilla(request, contexto)


@router.get("/laminas", response_class=HTMLResponse)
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
    if not ids:
        raise HTTPException(status_code=400, detail="Marque para qué máquinas salió el corte")
    laminas = _num(d.get("laminas"), "láminas") if str(d.get("laminas") or "").strip() else None
    piezas = _lineas(d)
    fecha = _fecha(d.get("fecha"))
    usuario = request.session.get("username")
    conn, c = _conn()
    if d.get("id"):
        corte_id = int(d["id"])
        c.execute("""UPDATE lam_cortes SET fecha=%s, material=%s, calibre=%s, laminas=%s, maquina_ids=%s, operario=%s, nota=%s
                     WHERE id=%s RETURNING detallado""",
                  (fecha, _texto(d, "material", 60), _texto(d, "calibre", 30), laminas, ids, _texto(d, "operario", 60),
                   _texto(d, "nota", 200), corte_id))
        if not c.fetchone():
            conn.close()
            raise HTTPException(status_code=404, detail="Corte no encontrado")
    else:
        c.execute("""INSERT INTO lam_cortes (fecha, material, calibre, laminas, maquina_ids, operario, nota, usuario)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                  (fecha, _texto(d, "material", 60), _texto(d, "calibre", 30), laminas, ids, _texto(d, "operario", 60),
                   _texto(d, "nota", 200), usuario))
        corte_id = c.fetchone()[0]
    for pieza_id, cant in piezas:
        _mover(c, pieza_id, "corte", cant, usuario, fecha, _texto(d, "operario", 60), None, corte_id)
    if piezas:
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
    if not filas:
        conn.close()
        raise HTTPException(status_code=400, detail="Esa máquina no tiene piezas de lámina en el catálogo")
    for pieza_id, por in filas:
        _mover(c, pieza_id, "ensamble", por * n, request.session.get("username"), _fecha(d.get("fecha")), None,
               f"{fmt(n)} máquina(s) armada(s)")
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
