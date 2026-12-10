"""
Compras (Karina): solicitudes que pasa el almacén, órdenes de compra a proveedores, aprobación y recepción.

Flujo:
1. Carlos (o Karina) pasa a compras lo que no alcanza: desde un pedido de producción o a mano (p. ej. bajo el mínimo).
2. Karina junta solicitudes en una orden de compra (OC) para un proveedor, ajusta cantidades y precios y la aprueba.
3. Cuando llega el material se registra la recepción con la remisión o la factura: entra al inventario con su precio.
   Si se adjunta la factura electrónica (XML de la DIAN o el .zip que la trae), se lee sola y se compara con la OC:
   proveedor (NIT), cantidades, precios y artículos que no estaban pedidos. Cada texto de la factura que se enlaza con
   un material queda como alias para reconocerlo solo la próxima vez.
Los precios son unitarios y sin IVA.
"""
import io
import json
import re
import zipfile
from decimal import Decimal, InvalidOperation

from defusedxml import ElementTree as ET
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from database import db
from routers.inventario import CATEGORIAS, _fecha, _num, asegurar_schema_inventario, categoria_de, fmt, pesos
from routers.nomenclatura import buscar_material, firma, limpiar
from routers.pedidos import asegurar_schema_pedidos
from utils_wpp import URL_APP, avisar_roles

router = APIRouter()

ROLES_COMPRAS = ("admin", "compras", "inventario")
ROLES_APRUEBAN = ("admin", "compras")
ESTADOS_OC = {"borrador": "Borrador", "aprobada": "Aprobada · esperando", "parcial": "Llegó una parte",
              "recibida": "Recibida", "anulada": "Anulada"}
MAX_ARCHIVO = 12 * 1024 * 1024
TIPOS_ARCHIVO = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                 ".webp": "image/webp", ".xml": "application/xml", ".heic": "image/heic"}


def asegurar_schema_compras(cursor):
    asegurar_schema_pedidos(cursor)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS compras_proveedores(
            id SERIAL PRIMARY KEY,
            nombre TEXT NOT NULL,
            nit TEXT,
            telefono TEXT,
            correo TEXT,
            contacto TEXT,
            nota TEXT,
            activo BOOLEAN DEFAULT TRUE,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS compras_oc(
            id SERIAL PRIMARY KEY,
            proveedor_id INTEGER REFERENCES compras_proveedores(id) ON DELETE SET NULL,
            estado TEXT NOT NULL DEFAULT 'borrador',
            nota TEXT,
            entrega_estimada DATE,
            creado_por TEXT,
            creado TIMESTAMP DEFAULT NOW(),
            aprobado_por TEXT,
            aprobado TIMESTAMP
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS compras_oc_lineas(
            id SERIAL PRIMARY KEY,
            oc_id INTEGER NOT NULL REFERENCES compras_oc(id) ON DELETE CASCADE,
            material_id INTEGER REFERENCES inv_materiales(id) ON DELETE SET NULL,
            descripcion TEXT,
            cantidad NUMERIC NOT NULL,
            precio NUMERIC,
            recibido NUMERIC NOT NULL DEFAULT 0
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS compras_solicitudes(
            id SERIAL PRIMARY KEY,
            material_id INTEGER REFERENCES inv_materiales(id) ON DELETE CASCADE,
            descripcion TEXT,
            cantidad NUMERIC NOT NULL,
            motivo TEXT,
            pedido_id INTEGER REFERENCES inv_pedidos(id) ON DELETE SET NULL,
            estado TEXT NOT NULL DEFAULT 'pendiente',
            oc_id INTEGER REFERENCES compras_oc(id) ON DELETE SET NULL,
            solicitado_por TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    # Como en el formato de Excel: herramientas y dotación que no son del inventario van como texto,
    # con prioridad («necesaria» o «si se consigue») y notas para compras
    cursor.execute("ALTER TABLE compras_solicitudes ADD COLUMN IF NOT EXISTS prioridad TEXT")
    cursor.execute("ALTER TABLE compras_solicitudes ADD COLUMN IF NOT EXISTS nota TEXT")
    cursor.execute("ALTER TABLE compras_solicitudes ADD COLUMN IF NOT EXISTS oc_linea_id INTEGER REFERENCES compras_oc_lineas(id) ON DELETE SET NULL")
    # Nota de la línea de la OC: «Pidieron X, no había: se cambió por esta» (sale también en la impresa)
    cursor.execute("ALTER TABLE compras_oc_lineas ADD COLUMN IF NOT EXISTS nota TEXT")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS compras_recepciones(
            id SERIAL PRIMARY KEY,
            oc_id INTEGER NOT NULL REFERENCES compras_oc(id) ON DELETE CASCADE,
            documento_tipo TEXT,
            documento_numero TEXT,
            factura_numero TEXT,
            factura_nit TEXT,
            factura_total NUMERIC,
            avisos TEXT,
            nota TEXT,
            recibido_por TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS compras_recepcion_lineas(
            id SERIAL PRIMARY KEY,
            recepcion_id INTEGER NOT NULL REFERENCES compras_recepciones(id) ON DELETE CASCADE,
            oc_linea_id INTEGER REFERENCES compras_oc_lineas(id) ON DELETE SET NULL,
            material_id INTEGER REFERENCES inv_materiales(id) ON DELETE SET NULL,
            cantidad NUMERIC NOT NULL,
            precio NUMERIC
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS compras_archivos(
            id SERIAL PRIMARY KEY,
            recepcion_id INTEGER REFERENCES compras_recepciones(id) ON DELETE CASCADE,
            nombre TEXT,
            tipo TEXT,
            contenido BYTEA,
            creado TIMESTAMP DEFAULT NOW()
        )""")


def _permitido(request: Request, aprobar=False):
    roles = ROLES_APRUEBAN if aprobar else ROLES_COMPRAS
    if not (request.session.get("username") and request.session.get("role") in roles):
        raise HTTPException(status_code=403 if request.session.get("username") else 401,
                            detail="Solo compras puede aprobar" if aprobar else "Debe iniciar sesión con un usuario de compras")


def _plantilla(request: Request, nombre: str, contexto: dict):
    contexto.update({"request": request, "fmt": fmt, "pesos": pesos, "ESTADOS_OC": ESTADOS_OC,
                     "puede_aprobar": request.session.get("role") in ROLES_APRUEBAN})
    return request.app.state.templates.TemplateResponse(request=request, name=nombre, context=contexto)


def _conn():
    conn = db()
    c = conn.cursor()
    asegurar_schema_compras(c)
    conn.commit()
    return conn, c


def _materiales(c):
    c.execute("SELECT id, codigo, nombre, unidad, stock, precio FROM inv_materiales WHERE COALESCE(activo, TRUE) ORDER BY nombre")
    return [{"id": r[0], "codigo": r[1], "nombre": r[2], "unidad": r[3], "stock": r[4], "precio": r[5]} for r in c.fetchall()]


def _proveedores(c):
    c.execute("SELECT id, nombre, nit, telefono, correo, contacto, nota FROM compras_proveedores WHERE COALESCE(activo, TRUE) ORDER BY nombre")
    return [{"id": r[0], "nombre": r[1], "nit": r[2] or "", "telefono": r[3] or "", "correo": r[4] or "",
             "contacto": r[5] or "", "nota": r[6] or ""} for r in c.fetchall()]


def _nit(texto) -> str:
    """NIT sin dígito de verificación ni puntos: «900.123.456-7» → «900123456»."""
    return re.sub(r"\D", "", str(texto or "").split("-")[0])


@router.get("/compras", response_class=HTMLResponse)
def inicio_compras(request: Request):
    """Inicio de compras: lo pendiente y las secciones en tarjetas grandes."""
    _permitido(request)
    conn, c = _conn()
    todas = _solicitudes(c, "s.estado = 'pendiente' OR o.estado IN ('borrador','aprobada','parcial')")
    c.execute("SELECT estado, COUNT(*) FROM compras_oc WHERE estado IN ('borrador','aprobada','parcial') GROUP BY estado")
    ocs = dict(c.fetchall())
    c.execute("""SELECT COUNT(*) FROM inv_materiales i
        WHERE COALESCE(i.activo, TRUE) AND i.stock_minimo IS NOT NULL AND i.stock <= i.stock_minimo
          AND NOT EXISTS (SELECT 1 FROM compras_solicitudes s WHERE s.material_id = i.id AND s.estado = 'pendiente')
          AND NOT EXISTS (SELECT 1 FROM compras_oc_lineas l JOIN compras_oc o ON o.id = l.oc_id
                          WHERE l.material_id = i.id AND o.estado IN ('borrador','aprobada','parcial') AND l.recibido < l.cantidad)""")
    bajos = c.fetchone()[0]
    conn.close()
    cuenta = {"pedir": sum(1 for x in todas if x["estado"] == "pedir"),
              "necesarias": sum(1 for x in todas if x["estado"] == "pedir" and x["prioridad"] == "necesaria"),
              "llegar": sum(1 for x in todas if x["estado"] == "llegar"),
              "borradores": ocs.get("borrador", 0), "abiertas": ocs.get("aprobada", 0) + ocs.get("parcial", 0), "bajos": bajos}
    nombre = (str(request.session.get("username") or "").split(".")[0] or "").capitalize()
    return _plantilla(request, "compras_inicio.html", {"cuenta": cuenta, "nombre": nombre, "pestana": "inicio"})


# ===================== Solicitudes =====================

ESTADO_SOLICITUD_SQL = """
    CASE WHEN s.estado = 'pendiente' THEN 'pedir'
         WHEN s.estado = 'entregada' THEN 'llego'
         WHEN o.estado = 'borrador' THEN 'borrador'
         WHEN o.estado = 'recibida' OR l.recibido >= l.cantidad THEN 'llego'
         WHEN o.estado IN ('aprobada', 'parcial') THEN 'llegar'
         ELSE 'pedir' END"""
ESTADOS_SOLICITUD = {"pedir": "Pendiente por pedir", "borrador": "En orden de compra (borrador)",
                     "llegar": "Pendiente por llegar", "llego": "Llegó"}


def _solicitudes(c, donde="TRUE", params=()):
    c.execute(f"""
        SELECT s.id, s.material_id, i.codigo, COALESCE(i.nombre, s.descripcion), i.unidad, i.stock, i.precio, s.cantidad,
               s.motivo, s.solicitado_por, s.creado, s.pedido_id, s.prioridad, s.nota, s.oc_id, l.precio, l.recibido,
               {ESTADO_SOLICITUD_SQL}, p.nombre, s.estado = 'entregada'
        FROM compras_solicitudes s LEFT JOIN inv_materiales i ON i.id = s.material_id
        LEFT JOIN compras_oc o ON o.id = s.oc_id LEFT JOIN compras_oc_lineas l ON l.id = s.oc_linea_id
        LEFT JOIN compras_proveedores p ON p.id = o.proveedor_id
        WHERE s.estado <> 'descartada' AND ({donde}) ORDER BY s.creado DESC, s.id DESC""", params)
    return [{"id": r[0], "material_id": r[1], "codigo": r[2] or "", "nombre": r[3] or "", "unidad": r[4] or "und",
             "stock": r[5], "precio": r[15] if r[15] is not None else r[6], "cantidad": r[7], "motivo": r[8] or "",
             "por": r[9] or "", "fecha": r[10].strftime("%d/%m/%Y"), "creado": r[10], "pedido_id": r[11],
             "prioridad": r[12] or "", "nota": r[13] or "", "oc_id": r[14], "recibido": r[16], "estado": r[17],
             "estado_txt": "Salió de bodega" if r[19] else ESTADOS_SOLICITUD[r[17]], "proveedor": r[18] or "",
             "de_bodega": bool(r[19])} for r in c.fetchall()]


@router.get("/compras/solicitudes", response_class=HTMLResponse)
def ver_solicitudes(request: Request, ver: str = "pedir", agregar: int = 0):
    _permitido(request)
    conn, c = _conn()
    todas = _solicitudes(c, "s.creado > NOW() - INTERVAL '120 days' OR s.estado = 'pendiente'")
    cuenta = {"pedir": sum(1 for s in todas if s["estado"] in ("pedir", "borrador")),
              "llegar": sum(1 for s in todas if s["estado"] == "llegar"),
              "llego": sum(1 for s in todas if s["estado"] == "llego")}
    if ver not in cuenta:
        ver = "pedir"
    if ver == "pedir":
        solicitudes = sorted([s for s in todas if s["estado"] in ("pedir", "borrador")],
                             key=lambda s: (s["estado"] != "pedir", s["prioridad"] != "necesaria", s["creado"]))
    else:
        solicitudes = [s for s in todas if s["estado"] == ver][:300]
    # Bajo el mínimo y sin solicitud pendiente ni OC abierta: sugerencias
    c.execute("""
        SELECT i.id, i.codigo, i.nombre, i.unidad, i.stock, i.stock_minimo FROM inv_materiales i
        WHERE COALESCE(i.activo, TRUE) AND i.stock_minimo IS NOT NULL AND i.stock <= i.stock_minimo
          AND NOT EXISTS (SELECT 1 FROM compras_solicitudes s WHERE s.material_id = i.id AND s.estado = 'pendiente')
          AND NOT EXISTS (SELECT 1 FROM compras_oc_lineas l JOIN compras_oc o ON o.id = l.oc_id
                          WHERE l.material_id = i.id AND o.estado IN ('borrador','aprobada','parcial') AND l.recibido < l.cantidad)
        ORDER BY i.nombre""")
    bajos = [{"id": r[0], "codigo": r[1], "nombre": r[2], "unidad": r[3], "stock": r[4], "minimo": r[5]} for r in c.fetchall()]
    # Órdenes abiertas, para agregarles lo marcado (el proveedor trae más cosas)
    c.execute("""SELECT o.id, o.estado, p.nombre FROM compras_oc o LEFT JOIN compras_proveedores p ON p.id = o.proveedor_id
                 WHERE o.estado IN ('borrador','aprobada','parcial') ORDER BY o.id DESC""")
    ocs_abiertas = [{"id": r[0], "estado": r[1], "proveedor": r[2] or "(sin proveedor)"} for r in c.fetchall()]
    contexto = {"solicitudes": solicitudes, "bajos": bajos if ver == "pedir" else [], "proveedores": _proveedores(c),
                "ocs_abiertas": ocs_abiertas, "agregar": agregar, "categorias": CATEGORIAS,
                "materiales": _materiales(c), "pestana": "solicitudes", "ver": ver, "cuenta": cuenta}
    conn.close()
    return _plantilla(request, "compras_solicitudes.html", contexto)


@router.post("/compras/solicitudes")
async def crear_solicitud(request: Request):
    _permitido(request)
    d = await request.json()
    cantidad = _num(d.get("cantidad"))
    material_id = int(d.get("material_id") or 0) or None
    descripcion = re.sub(r"\s+", " ", (d.get("descripcion") or "")).strip()[:200] or None
    prioridad = d.get("prioridad") if d.get("prioridad") in ("necesaria", "si_se_consigue") else None
    conn, c = _conn()
    if material_id:
        c.execute("SELECT 1 FROM inv_materiales WHERE id = %s", (material_id,))
        if not c.fetchone():
            conn.close()
            raise HTTPException(status_code=400, detail="Escoja el material de la lista")
        descripcion = None
    elif not descripcion:
        conn.close()
        raise HTTPException(status_code=400, detail="Escriba qué se necesita")
    c.execute("""INSERT INTO compras_solicitudes (material_id, descripcion, cantidad, motivo, prioridad, nota, solicitado_por)
                 VALUES (%s,%s,%s,%s,%s,%s,%s)""",
              (material_id, descripcion, cantidad, (d.get("motivo") or "").strip()[:150] or None, prioridad,
               (d.get("nota") or "").strip()[:300] or None, request.session.get("username")))
    conn.commit()
    if material_id:
        c.execute("SELECT nombre FROM inv_materiales WHERE id = %s", (material_id,))
        descripcion = c.fetchone()[0]
    motivo = (d.get("motivo") or "").strip()
    avisar_roles(c, ["compras"], f"🛒 *Nueva solicitud de compra* de {request.session.get('username')}\n"
                 f"{fmt(cantidad)} × {descripcion}" + (f" · {motivo}" if motivo else "")
                 + (" · *NECESARIA*" if prioridad == "necesaria" else "") + f"\n{URL_APP}/compras/solicitudes",
                 excepto=request.session.get("username"))
    conn.close()
    return {"ok": True}


@router.post("/compras/solicitudes/{sid}/descartar")
def descartar_solicitud(request: Request, sid: int):
    _permitido(request)
    conn, c = _conn()
    c.execute("UPDATE compras_solicitudes SET estado = 'descartada' WHERE id = %s AND estado = 'pendiente'", (sid,))
    conn.commit()
    conn.close()
    return {"ok": True}


def _material_escogido(c, d, usuario):
    """El material que escogieron en el diálogo (de la lista) o el que escribieron para crearlo con 0 en bodega.
    Devuelve (material_id, nombre, codigo_si_se_creó). Lanza 400 si no hay nada."""
    material_id = int(d.get("material_id") or 0) or None
    if material_id:
        c.execute("SELECT nombre FROM inv_materiales WHERE id = %s AND COALESCE(activo, TRUE)", (material_id,))
        m = c.fetchone()
        if not m:
            raise HTTPException(status_code=400, detail="Escoja el material de la lista")
        return material_id, m[0], None
    nombre = re.sub(r"\s+", " ", (d.get("nombre") or "")).strip()[:200]
    if not nombre:
        raise HTTPException(status_code=400, detail="Escoja el material de la lista o escriba el nombre para crearlo")
    c.execute("SELECT id, nombre FROM inv_materiales WHERE UPPER(nombre) = UPPER(%s) AND COALESCE(activo, TRUE)", (nombre,))
    ya = c.fetchone()
    if ya:
        return ya[0], ya[1], None
    categoria = d.get("categoria") if d.get("categoria") in CATEGORIAS else categoria_de(nombre)
    unidad = (d.get("unidad") or "und").strip()[:20] or "und"
    c.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM inv_materiales")
    codigo = f"INV-{c.fetchone()[0]:04d}"
    c.execute("""INSERT INTO inv_materiales (codigo, nombre, categoria, unidad, stock, nota)
                 VALUES (%s,%s,%s,%s,0,%s) RETURNING id""",
              (codigo, nombre, categoria, unidad, f"Creado desde compras por {usuario}"))
    return c.fetchone()[0], nombre, codigo


def _avisar_creado(c, usuario, nombre, creado):
    if creado:
        avisar_roles(c, ["inventario"], f"📦 {usuario} creó *{nombre}* ({creado}) en el inventario, con 0 en bodega, para pedirlo. "
                     f"Revise que no esté ya con otro nombre (si sí, únalos en «Repetidos»).\n{URL_APP}/inventario",
                     excepto=usuario)


@router.post("/compras/solicitudes/{sid}/vincular")
async def vincular_solicitud(request: Request, sid: int):
    """Dos usos, el mismo diálogo:
    - Vincular: una solicitud escrita a mano que sí es del inventario se une a un material que ya existe o se crea
      (con 0 en bodega), para que al llegar se sume al inventario. El texto queda como alias (es lo mismo).
    - Cambiar referencia (cambio=True): lo pedido no se consigue y se compra otra referencia (pidieron tornillo
      1/2 x 1 1/4 y hay 1/2 x 1 1/2). Queda nota de lo que pidieron y se avisa a quien lo pidió y a inventario.
      No se guarda alias: no es lo mismo."""
    _permitido(request)
    d = await request.json()
    usuario = request.session.get("username")
    conn, c = _conn()
    try:
        c.execute("""SELECT s.material_id, COALESCE(i.nombre, s.descripcion), s.solicitado_por, s.cantidad FROM compras_solicitudes s
                     LEFT JOIN inv_materiales i ON i.id = s.material_id
                     WHERE s.id = %s AND s.estado = 'pendiente' FOR UPDATE OF s""", (sid,))
        f = c.fetchone()
        cambio = bool(d.get("cambio"))
        if not f or (f[0] and not cambio):
            raise HTTPException(status_code=400, detail="Esa solicitud ya no está pendiente por pedir: recargue la página")
        material_antes, texto, solicitante, cantidad = f[0], f[1] or "", f[2], f[3]
        material_id, nombre, creado = _material_escogido(c, d, usuario)
        if cambio and material_id == material_antes:
            raise HTTPException(status_code=400, detail="Es la misma referencia que pidieron: escoja la que sí se consigue")
    except HTTPException:
        conn.rollback()
        conn.close()
        raise
    if cambio:
        c.execute("""UPDATE compras_solicitudes SET material_id = %s, descripcion = NULL,
                     nota = CONCAT_WS(' · ', NULLIF(TRIM(nota), ''), %s) WHERE id = %s""",
                  (material_id, f"Pidieron «{texto}», no había: se cambió", sid))
    else:
        c.execute("UPDATE compras_solicitudes SET material_id = %s, descripcion = NULL WHERE id = %s", (material_id, sid))
        if texto and texto.strip().upper() != nombre.strip().upper():
            c.execute("INSERT INTO inv_alias (material_id, texto, origen) VALUES (%s,%s,'solicitud') ON CONFLICT DO NOTHING",
                      (material_id, texto))
    conn.commit()
    if cambio:
        avisar_roles(c, ["inventario"], f"🔁 {usuario} cambió una solicitud de compra porque no se consigue lo pedido:\n"
                     f"Pidieron: {fmt(cantidad)} × {texto}\nSe va a comprar: {nombre}\n{URL_APP}/compras/solicitudes",
                     excepto=usuario, usuarios=[solicitante] if solicitante else None)
    _avisar_creado(c, usuario, nombre, creado)
    conn.close()
    return {"ok": True, "material_id": material_id, "creado": creado}


@router.post("/compras/solicitudes/{sid}/de_bodega")
def solicitud_de_bodega(request: Request, sid: int):
    """Lo pedido ya hay en bodega: no se compra. Se descuenta del inventario como una entrega a quien lo pidió y la
    solicitud queda cerrada («Salió de bodega», en la pestaña «Llegó»). A inventario le llega aviso para entregarlo."""
    _permitido(request)
    usuario = request.session.get("username")
    conn, c = _conn()
    c.execute("""SELECT s.material_id, s.cantidad, s.motivo, s.solicitado_por FROM compras_solicitudes s
                 WHERE s.id = %s AND s.estado = 'pendiente' FOR UPDATE""", (sid,))
    f = c.fetchone()
    if not f:
        conn.close()
        raise HTTPException(status_code=400, detail="Esa solicitud ya no está pendiente por pedir: recargue la página")
    material_id, cantidad, motivo, solicitante = f
    if not material_id:
        conn.close()
        raise HTTPException(status_code=400, detail="No es del inventario: primero únala a un material con «🔗 Es del inventario»")
    c.execute("SELECT stock, nombre, unidad FROM inv_materiales WHERE id = %s FOR UPDATE", (material_id,))
    stock, nombre, unidad = c.fetchone()
    stock = stock or Decimal(0)
    if cantidad > stock:
        conn.close()
        raise HTTPException(status_code=400, detail=f"Solo hay {fmt(stock)} {unidad or 'und'} de «{nombre}»: no alcanza para {fmt(cantidad)}")
    nuevo = stock - cantidad
    destino = (motivo or solicitante or "Solicitud de compra")[:120]
    c.execute("""INSERT INTO inv_movimientos (material_id, tipo, cantidad, stock_despues, destino, nota, fecha, usuario)
                 VALUES (%s,'entrega',%s,%s,%s,%s,%s,%s)""",
              (material_id, -cantidad, nuevo, destino, f"Solicitud de compra {sid}: había en bodega, no se compró", _fecha(None), usuario))
    c.execute("UPDATE inv_materiales SET stock = %s WHERE id = %s", (nuevo, material_id))
    c.execute("""UPDATE compras_solicitudes SET estado = 'entregada',
                 nota = CONCAT_WS(' · ', NULLIF(TRIM(nota), ''), %s) WHERE id = %s""",
              (f"Salió de bodega ({usuario})", sid))
    conn.commit()
    avisar_roles(c, ["inventario"], f"📦 *Sale de bodega:* {fmt(cantidad)} {unidad or 'und'} de {nombre} para {destino}\n"
                 f"{usuario} lo marcó en compras: ya se descontó del inventario (quedan {fmt(nuevo)}). Entréguelo, por favor.\n"
                 f"{URL_APP}/inventario", excepto=usuario, usuarios=[solicitante] if solicitante else None)
    conn.close()
    return {"ok": True, "stock": fmt(nuevo)}


@router.post("/compras/ordenes/{oc_id}/linea/{lid}/cambiar")
async def cambiar_linea_oc(request: Request, oc_id: int, lid: int):
    """En la OC: lo pedido no lo hay y se compra otra referencia. La línea queda con la que se consiguió y con la nota
    «Pidieron X, no había: se cambió por esta» (sale en la OC impresa); las solicitudes de esa línea cambian igual y
    se avisa a quien lo pidió y a inventario. Solo si de esa línea no ha llegado nada."""
    _permitido(request, aprobar=True)
    d = await request.json()
    usuario = request.session.get("username")
    conn, c = _conn()
    try:
        c.execute("SELECT estado FROM compras_oc WHERE id = %s FOR UPDATE", (oc_id,))
        e = c.fetchone()
        if not e or e[0] not in ("borrador", "aprobada", "parcial"):
            raise HTTPException(status_code=400, detail="Esa orden ya está cerrada (recibida o anulada)")
        c.execute("""SELECT l.material_id, COALESCE(i.nombre, l.descripcion), l.cantidad, l.recibido FROM compras_oc_lineas l
                     LEFT JOIN inv_materiales i ON i.id = l.material_id WHERE l.id = %s AND l.oc_id = %s""", (lid, oc_id))
        f = c.fetchone()
        if not f:
            raise HTTPException(status_code=404, detail="Ese material no es de esta orden")
        material_antes, texto, cantidad, recibido = f[0], f[1] or "", f[2], f[3]
        if recibido:
            raise HTTPException(status_code=400, detail="De ese material ya llegó una parte: no se puede cambiar")
        material_id, nombre, creado = _material_escogido(c, d, usuario)
        if material_id == material_antes:
            raise HTTPException(status_code=400, detail="Es la misma referencia que pidieron: escoja la que sí se consiguió")
    except HTTPException:
        conn.rollback()
        conn.close()
        raise
    nota = f"Pidieron «{texto}», no había: se cambió por esta"
    c.execute("""UPDATE compras_oc_lineas SET material_id = %s, descripcion = NULL,
                 nota = CONCAT_WS(' · ', NULLIF(TRIM(nota), ''), %s) WHERE id = %s""", (material_id, nota, lid))
    c.execute("""UPDATE compras_solicitudes SET material_id = %s, descripcion = NULL,
                 nota = CONCAT_WS(' · ', NULLIF(TRIM(nota), ''), %s) WHERE oc_linea_id = %s RETURNING solicitado_por""",
              (material_id, f"Pidieron «{texto}», no había: se cambió", lid))
    solicitantes = sorted({r[0] for r in c.fetchall() if r[0]})
    conn.commit()
    c.execute("SELECT p.nombre FROM compras_oc o LEFT JOIN compras_proveedores p ON p.id = o.proveedor_id WHERE o.id = %s", (oc_id,))
    proveedor = (c.fetchone() or ["?"])[0]
    avisar_roles(c, ["inventario"], f"🔁 *Orden de compra {oc_id}* ({proveedor}): no había lo que pidieron y se cambió.\n"
                 f"Pidieron: {fmt(cantidad)} × {texto}\nLlega: {nombre}\n{URL_APP}/compras/ordenes/{oc_id}",
                 excepto=usuario, usuarios=solicitantes)
    _avisar_creado(c, usuario, nombre, creado)
    conn.close()
    return {"ok": True}


@router.post("/compras/desde_pedido/{pedido_id}")
def solicitar_desde_pedido(request: Request, pedido_id: int):
    """Pasa a compras lo que falta para un pedido de producción y no alcanza con el stock."""
    _permitido(request)
    conn, c = _conn()
    c.execute("SELECT orden_id FROM inv_pedidos WHERE id = %s", (pedido_id,))
    fila = c.fetchone()
    if not fila:
        conn.close()
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    c.execute("""
        SELECT pl.material_id, (pl.requerido - pl.entregado) - GREATEST(i.stock, 0)
        FROM inv_pedido_lineas pl JOIN inv_materiales i ON i.id = pl.material_id
        WHERE pl.pedido_id = %s AND pl.requerido - pl.entregado > GREATEST(i.stock, 0)
          AND NOT EXISTS (SELECT 1 FROM compras_solicitudes s WHERE s.pedido_id = %s AND s.material_id = pl.material_id
                          AND s.estado <> 'descartada')""", (pedido_id, pedido_id))
    faltan = c.fetchall()
    for material_id, cantidad in faltan:
        c.execute("""INSERT INTO compras_solicitudes (material_id, cantidad, motivo, pedido_id, solicitado_por, prioridad)
                     VALUES (%s,%s,%s,%s,%s,'necesaria')""", (material_id, cantidad, f"Orden {fila[0]}", pedido_id, request.session.get("username")))
    conn.commit()
    if faltan:
        avisar_roles(c, ["compras"], f"🛒 *{request.session.get('username')}* pasó a compras {len(faltan)} materiales que no alcanzan "
                     f"para la orden {fila[0]}.\n{URL_APP}/compras/solicitudes", excepto=request.session.get("username"))
    conn.close()
    return {"ok": True, "cantidad": len(faltan)}


# ===================== Proveedores =====================

@router.get("/compras/proveedores", response_class=HTMLResponse)
def ver_proveedores(request: Request):
    _permitido(request)
    conn, c = _conn()
    contexto = {"proveedores": _proveedores(c), "pestana": "proveedores"}
    conn.close()
    return _plantilla(request, "compras_proveedores.html", contexto)


@router.post("/compras/proveedores")
async def guardar_proveedor(request: Request):
    _permitido(request, aprobar=True)
    d = await request.json()
    nombre = (d.get("nombre") or "").strip()[:150]
    if not nombre:
        raise HTTPException(status_code=400, detail="Escriba el nombre del proveedor")
    valores = [nombre] + [(d.get(k) or "").strip()[:150] or None for k in ("nit", "telefono", "correo", "contacto", "nota")]
    conn, c = _conn()
    if d.get("id"):
        c.execute("""UPDATE compras_proveedores SET nombre=%s, nit=%s, telefono=%s, correo=%s, contacto=%s, nota=%s WHERE id=%s""",
                  valores + [int(d["id"])])
        pid = int(d["id"])
    else:
        c.execute("""INSERT INTO compras_proveedores (nombre, nit, telefono, correo, contacto, nota) VALUES (%s,%s,%s,%s,%s,%s)
                     RETURNING id""", valores)
        pid = c.fetchone()[0]
    conn.commit()
    conn.close()
    return {"ok": True, "id": pid}


# ===================== Órdenes de compra =====================

@router.post("/compras/ordenes")
async def crear_oc(request: Request):
    """Crea una OC en borrador para un proveedor con las solicitudes escogidas (se suman por material)."""
    _permitido(request, aprobar=True)
    d = await request.json()
    ids = [int(x) for x in d.get("solicitudes") or []]
    proveedor_id = int(d.get("proveedor_id") or 0) or None
    if not proveedor_id:
        raise HTTPException(status_code=400, detail="Escoja el proveedor")
    conn, c = _conn()
    c.execute("INSERT INTO compras_oc (proveedor_id, creado_por) VALUES (%s,%s) RETURNING id", (proveedor_id, request.session.get("username")))
    oc = c.fetchone()[0]
    if ids:
        _agregar_solicitudes(c, oc, ids)
    conn.commit()
    conn.close()
    return {"ok": True, "id": oc}


def _agregar_solicitudes(c, oc, ids):
    """Pasa solicitudes pendientes a la OC. Los materiales del inventario se suman (y si la OC ya lo tiene, se suma a
    esa línea); lo que es texto (herramientas, dotación) va cada uno en su línea. Devuelve los nombres agregados."""
    c.execute("""SELECT s.material_id, SUM(s.cantidad), MAX(i.precio), ARRAY_AGG(s.id), MAX(i.nombre) FROM compras_solicitudes s
                 JOIN inv_materiales i ON i.id = s.material_id
                 WHERE s.id = ANY(%s) AND s.estado = 'pendiente' GROUP BY s.material_id""", (ids,))
    grupos = [(m, cant, precio, None, sids, nom) for m, cant, precio, sids, nom in c.fetchall()]
    c.execute("""SELECT s.descripcion, s.cantidad, s.id FROM compras_solicitudes s
                 WHERE s.id = ANY(%s) AND s.estado = 'pendiente' AND s.material_id IS NULL ORDER BY s.id""", (ids,))
    grupos += [(None, cant, None, desc, [sid], desc) for desc, cant, sid in c.fetchall()]
    nombres = []
    for material_id, cantidad, precio, desc, sids, nombre in grupos:
        linea = None
        if material_id:
            c.execute("SELECT id FROM compras_oc_lineas WHERE oc_id = %s AND material_id = %s ORDER BY id LIMIT 1", (oc, material_id))
            f = c.fetchone()
            if f:
                linea = f[0]
                c.execute("UPDATE compras_oc_lineas SET cantidad = cantidad + %s WHERE id = %s", (cantidad, linea))
        if not linea:
            c.execute("""INSERT INTO compras_oc_lineas (oc_id, material_id, descripcion, cantidad, precio)
                         VALUES (%s,%s,%s,%s,%s) RETURNING id""", (oc, material_id, desc, cantidad, precio))
            linea = c.fetchone()[0]
        c.execute("UPDATE compras_solicitudes SET estado = 'en_oc', oc_id = %s, oc_linea_id = %s WHERE id = ANY(%s)",
                  (oc, linea, sids))
        nombres.append(f"{fmt(cantidad)} {nombre}")
    return nombres


def _devolver_faltante(c, oc_id):
    """Si en la OC se pidió menos de lo solicitado (el proveedor solo tiene una parte), lo que falta vuelve a
    «Pendiente por pedir»: la(s) solicitud(es) quedan con lo que cubre la orden y el resto sale como solicitud nueva.
    Devuelve [(nombre, faltante)]."""
    c.execute("""SELECT l.id, l.cantidad, SUM(s.cantidad), COALESCE(MAX(i.nombre), MAX(l.descripcion)) FROM compras_oc_lineas l
                 JOIN compras_solicitudes s ON s.oc_linea_id = l.id LEFT JOIN inv_materiales i ON i.id = l.material_id
                 WHERE l.oc_id = %s GROUP BY l.id, l.cantidad HAVING l.cantidad < SUM(s.cantidad)""", (oc_id,))
    devueltos = []
    for lid, cantidad, solicitado, nombre in c.fetchall():
        falta = solicitado - cantidad
        devueltos.append((nombre, falta))
        # Se descuenta de las últimas solicitudes hacia atrás
        c.execute("SELECT id, cantidad FROM compras_solicitudes WHERE oc_linea_id = %s ORDER BY id DESC", (lid,))
        for sid, scant in c.fetchall():
            if falta <= 0:
                break
            parte = min(falta, scant)
            if parte == scant:
                # Toda esa solicitud queda sin cubrir: vuelve entera a pendiente
                c.execute("""UPDATE compras_solicitudes SET estado = 'pendiente', oc_id = NULL, oc_linea_id = NULL,
                             nota = CONCAT_WS(' · ', NULLIF(TRIM(nota), ''), 'No alcanzó en la OC ' || %s) WHERE id = %s""",
                          (str(oc_id), sid))
            else:
                c.execute("UPDATE compras_solicitudes SET cantidad = cantidad - %s WHERE id = %s", (parte, sid))
                c.execute("""INSERT INTO compras_solicitudes (material_id, descripcion, cantidad, motivo, pedido_id, solicitado_por,
                                 prioridad, nota, estado, creado)
                             SELECT material_id, descripcion, %s, motivo, pedido_id, solicitado_por, prioridad,
                                    CONCAT_WS(' · ', NULLIF(TRIM(nota), ''), 'Faltó en la OC ' || %s), 'pendiente', creado
                             FROM compras_solicitudes WHERE id = %s""", (parte, str(oc_id), sid))
            falta -= parte
    return devueltos


def _estado_tras_cambio(c, oc_id):
    """Después de quitar o agregar en una OC aprobada: sin nada → anulada; todo llegó → recibida; si no, como iba."""
    c.execute("""SELECT COUNT(*), COUNT(*) FILTER (WHERE recibido < cantidad) FROM compras_oc_lineas WHERE oc_id = %s""", (oc_id,))
    lineas, faltan = c.fetchone()
    c.execute("SELECT COUNT(*) FROM compras_recepciones WHERE oc_id = %s", (oc_id,))
    llegadas = c.fetchone()[0]
    if not lineas:
        estado = "anulada"
    elif not faltan and llegadas:
        estado = "recibida"
    else:
        estado = "parcial" if llegadas else "aprobada"
    c.execute("UPDATE compras_oc SET estado = %s WHERE id = %s", (estado, oc_id))
    return estado


@router.post("/compras/ordenes/{oc_id}/agregar")
async def agregar_a_oc(request: Request, oc_id: int):
    """Agrega solicitudes pendientes a una OC que ya existe (borrador o aprobada): el proveedor trae más cosas."""
    _permitido(request, aprobar=True)
    d = await request.json()
    ids = [int(x) for x in d.get("solicitudes") or []]
    if not ids:
        raise HTTPException(status_code=400, detail="Marque lo que va a agregar a la orden")
    conn, c = _conn()
    c.execute("SELECT estado FROM compras_oc WHERE id = %s FOR UPDATE", (oc_id,))
    f = c.fetchone()
    if not f or f[0] not in ("borrador", "aprobada", "parcial"):
        conn.close()
        raise HTTPException(status_code=400, detail="Esa orden ya está cerrada (recibida o anulada): haga una nueva")
    nombres = _agregar_solicitudes(c, oc_id, ids)
    if not nombres:
        conn.close()
        raise HTTPException(status_code=400, detail="Lo marcado ya no está pendiente por pedir: recargue la página")
    if f[0] != "borrador":
        _estado_tras_cambio(c, oc_id)
    conn.commit()
    if f[0] != "borrador":
        oc = _oc(c, oc_id)
        avisar_roles(c, ["inventario"], f"📄 *Orden de compra {oc_id}* ({oc['proveedor']['nombre']}): se agregó "
                     + ", ".join(nombres[:5]) + ("…" if len(nombres) > 5 else "") + f"\n{URL_APP}/compras/ordenes/{oc_id}",
                     excepto=request.session.get("username"))
    conn.close()
    return {"ok": True, "id": oc_id}


@router.post("/compras/ordenes/{oc_id}/linea/{lid}/no_llega")
def linea_no_llega(request: Request, oc_id: int, lid: int):
    """En una OC aprobada, un material que el proveedor no va a traer: lo que falta vuelve a «Pendiente por pedir».
    Si ya llegó una parte, la línea queda con lo que llegó."""
    _permitido(request, aprobar=True)
    conn, c = _conn()
    c.execute("SELECT estado FROM compras_oc WHERE id = %s FOR UPDATE", (oc_id,))
    f = c.fetchone()
    if not f or f[0] not in ("aprobada", "parcial"):
        conn.close()
        raise HTTPException(status_code=400, detail="Esta orden no está esperando material")
    c.execute("""SELECT l.cantidad, l.recibido, COALESCE(i.nombre, l.descripcion) FROM compras_oc_lineas l
                 LEFT JOIN inv_materiales i ON i.id = l.material_id WHERE l.id = %s AND l.oc_id = %s""", (lid, oc_id))
    l = c.fetchone()
    if not l:
        conn.close()
        raise HTTPException(status_code=404, detail="Ese material no es de esta orden")
    cantidad, recibido, nombre = l
    falta = cantidad - recibido
    if falta <= 0:
        conn.close()
        raise HTTPException(status_code=400, detail="De ese material ya llegó todo")
    if not recibido:
        # No llegó nada: la línea sale y sus solicitudes vuelven a pendiente, tal como estaban
        c.execute("UPDATE compras_solicitudes SET estado = 'pendiente', oc_id = NULL, oc_linea_id = NULL WHERE oc_linea_id = %s", (lid,))
        c.execute("DELETE FROM compras_oc_lineas WHERE id = %s", (lid,))
    else:
        # Llegó una parte: la línea queda con lo que llegó y lo que falta se vuelve a pedir
        c.execute("UPDATE compras_oc_lineas SET cantidad = recibido WHERE id = %s", (lid,))
        c.execute("""INSERT INTO compras_solicitudes (material_id, descripcion, cantidad, motivo, solicitado_por, prioridad, nota, estado)
                     SELECT material_id, descripcion, %s, motivo, solicitado_por, prioridad,
                            CONCAT_WS(' · ', NULLIF(TRIM(nota), ''), 'Faltó en la OC ' || %s), 'pendiente'
                     FROM compras_solicitudes WHERE oc_linea_id = %s ORDER BY id LIMIT 1""", (falta, str(oc_id), lid))
        if not c.rowcount:
            c.execute("""INSERT INTO compras_solicitudes (material_id, descripcion, cantidad, solicitado_por, nota, estado)
                         SELECT material_id, descripcion, %s, %s, %s, 'pendiente' FROM compras_oc_lineas WHERE id = %s""",
                      (falta, request.session.get("username"), f"Faltó en la OC {oc_id}", lid))
    estado = _estado_tras_cambio(c, oc_id)
    conn.commit()
    c.execute("SELECT p.nombre FROM compras_oc o LEFT JOIN compras_proveedores p ON p.id = o.proveedor_id WHERE o.id = %s", (oc_id,))
    proveedor = (c.fetchone() or ["?"])[0]
    avisar_roles(c, ["inventario"], f"📄 *Orden de compra {oc_id}* ({proveedor}): {nombre} ya no llega"
                 + (" (la orden quedó anulada)" if estado == "anulada" else "") + f"\n{URL_APP}/compras/ordenes/{oc_id}",
                 excepto=request.session.get("username"))
    conn.close()
    return {"ok": True, "estado": estado}


def _oc(c, oc_id):
    c.execute("""SELECT o.id, o.estado, o.nota, o.entrega_estimada, o.creado_por, o.creado, o.aprobado_por, o.aprobado,
                        p.id, p.nombre, p.nit, p.telefono, p.correo, p.contacto
                 FROM compras_oc o LEFT JOIN compras_proveedores p ON p.id = o.proveedor_id WHERE o.id = %s""", (oc_id,))
    r = c.fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Orden de compra no encontrada")
    oc = {"id": r[0], "estado": r[1], "nota": r[2] or "", "entrega": r[3], "creado_por": r[4] or "",
          "fecha": r[5].strftime("%d/%m/%Y"), "aprobado_por": r[6] or "", "aprobado": r[7].strftime("%d/%m/%Y") if r[7] else "",
          "proveedor": {"id": r[8], "nombre": r[9] or "(sin proveedor)", "nit": r[10] or "", "telefono": r[11] or "",
                        "correo": r[12] or "", "contacto": r[13] or ""}}
    c.execute("""SELECT l.id, l.material_id, i.codigo, COALESCE(i.nombre, l.descripcion), i.unidad, l.cantidad, l.precio, l.recibido, i.stock,
                        l.nota
                 FROM compras_oc_lineas l LEFT JOIN inv_materiales i ON i.id = l.material_id WHERE l.oc_id = %s ORDER BY l.id""", (oc_id,))
    oc["lineas"] = [{"id": x[0], "material_id": x[1], "codigo": x[2] or "", "nombre": x[3] or "", "unidad": x[4] or "und",
                     "cantidad": x[5], "precio": x[6], "recibido": x[7], "stock": x[8], "nota": x[9] or "",
                     "pendiente": max(Decimal(0), x[5] - x[7]),
                     "subtotal": (x[5] * x[6]) if x[6] is not None else None} for x in c.fetchall()]
    oc["total"] = sum((l["subtotal"] for l in oc["lineas"] if l["subtotal"] is not None), Decimal(0))
    return oc


@router.get("/compras/ordenes", response_class=HTMLResponse)
def ver_ocs(request: Request, ver: str = "abiertas"):
    _permitido(request)
    conn, c = _conn()
    estados = ("borrador", "aprobada", "parcial") if ver == "abiertas" else ("recibida", "anulada")
    c.execute("""
        SELECT o.id, o.estado, p.nombre, o.creado, COUNT(l.id), COALESCE(SUM(l.cantidad * l.precio), 0),
               COUNT(l.id) FILTER (WHERE l.recibido >= l.cantidad), o.entrega_estimada
        FROM compras_oc o LEFT JOIN compras_proveedores p ON p.id = o.proveedor_id LEFT JOIN compras_oc_lineas l ON l.oc_id = o.id
        WHERE o.estado = ANY(%s) GROUP BY o.id, p.nombre ORDER BY o.id DESC LIMIT 200""", (list(estados),))
    ocs = [{"id": r[0], "estado": r[1], "proveedor": r[2] or "(sin proveedor)", "fecha": r[3].strftime("%d/%m/%Y"),
            "lineas": r[4], "total": r[5], "completas": r[6], "entrega": r[7].strftime("%d/%m/%Y") if r[7] else ""} for r in c.fetchall()]
    conn.close()
    return _plantilla(request, "compras_ordenes.html", {"ocs": ocs, "ver": ver, "pestana": "ordenes"})


@router.get("/compras/ordenes/{oc_id}", response_class=HTMLResponse)
def ver_oc(request: Request, oc_id: int):
    _permitido(request)
    conn, c = _conn()
    oc = _oc(c, oc_id)
    c.execute("""SELECT r.id, r.creado, r.documento_tipo, r.documento_numero, r.factura_numero, r.factura_total, r.avisos, r.recibido_por, r.nota
                 FROM compras_recepciones r WHERE r.oc_id = %s ORDER BY r.id""", (oc_id,))
    recepciones = []
    for r in c.fetchall():
        c.execute("SELECT id, nombre FROM compras_archivos WHERE recepcion_id = %s ORDER BY id", (r[0],))
        archivos = [{"id": a[0], "nombre": a[1]} for a in c.fetchall()]
        c.execute("""SELECT COALESCE(i.nombre, ol.descripcion, ''), rl.cantidad, rl.precio, i.unidad FROM compras_recepcion_lineas rl
                     LEFT JOIN inv_materiales i ON i.id = rl.material_id LEFT JOIN compras_oc_lineas ol ON ol.id = rl.oc_linea_id
                     WHERE rl.recepcion_id = %s""", (r[0],))
        recepciones.append({"id": r[0], "fecha": r[1].strftime("%d/%m/%Y %H:%M"), "tipo": r[2] or "", "numero": r[3] or "",
                            "factura": r[4] or "", "total": r[5], "avisos": json.loads(r[6]) if r[6] else [],
                            "por": r[7] or "", "nota": r[8] or "", "archivos": archivos,
                            "lineas": [{"nombre": x[0], "cantidad": x[1], "precio": x[2], "unidad": x[3] or "und"} for x in c.fetchall()]})
    c.execute("""SELECT s.motivo, COALESCE(i.nombre, s.descripcion), s.cantidad FROM compras_solicitudes s
                 LEFT JOIN inv_materiales i ON i.id = s.material_id WHERE s.oc_id = %s ORDER BY s.id""", (oc_id,))
    motivos = sorted({r[0] for r in c.fetchall() if r[0]})
    contexto = {"oc": oc, "recepciones": recepciones, "motivos": motivos, "materiales": _materiales(c),
                "proveedores": _proveedores(c), "categorias": CATEGORIAS, "pestana": "ordenes"}
    conn.close()
    return _plantilla(request, "compras_oc.html", contexto)


def _solo_borrador(c, oc_id):
    c.execute("SELECT estado FROM compras_oc WHERE id = %s", (oc_id,))
    f = c.fetchone()
    if not f:
        raise HTTPException(status_code=404, detail="Orden de compra no encontrada")
    if f[0] != "borrador":
        raise HTTPException(status_code=400, detail="La orden ya está aprobada: no se puede cambiar")


@router.post("/compras/ordenes/{oc_id}/datos")
async def guardar_datos_oc(request: Request, oc_id: int):
    _permitido(request, aprobar=True)
    d = await request.json()
    conn, c = _conn()
    _solo_borrador(c, oc_id)
    entrega = (d.get("entrega") or "").strip() or None
    c.execute("UPDATE compras_oc SET proveedor_id = %s, nota = %s, entrega_estimada = %s WHERE id = %s",
              (int(d.get("proveedor_id") or 0) or None, (d.get("nota") or "").strip()[:300] or None, entrega, oc_id))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/compras/ordenes/{oc_id}/linea")
async def guardar_linea_oc(request: Request, oc_id: int):
    _permitido(request, aprobar=True)
    d = await request.json()
    cantidad = _num(d.get("cantidad"))
    precio = _num(d["precio"], "precio", positivo=False) if str(d.get("precio") or "").strip() else None
    conn, c = _conn()
    _solo_borrador(c, oc_id)
    if d.get("id"):
        c.execute("UPDATE compras_oc_lineas SET cantidad = %s, precio = %s WHERE id = %s AND oc_id = %s", (cantidad, precio, int(d["id"]), oc_id))
    elif d.get("material_id"):
        material_id = int(d.get("material_id") or 0)
        c.execute("SELECT precio FROM inv_materiales WHERE id = %s", (material_id,))
        m = c.fetchone()
        if not m:
            conn.close()
            raise HTTPException(status_code=400, detail="Escoja el material de la lista")
        c.execute("INSERT INTO compras_oc_lineas (oc_id, material_id, cantidad, precio) VALUES (%s,%s,%s,%s)",
                  (oc_id, material_id, cantidad, precio if precio is not None else m[0]))
    else:
        desc = re.sub(r"\s+", " ", (d.get("descripcion") or "")).strip()[:200]
        if not desc:
            conn.close()
            raise HTTPException(status_code=400, detail="Escriba qué se va a comprar")
        c.execute("INSERT INTO compras_oc_lineas (oc_id, descripcion, cantidad, precio) VALUES (%s,%s,%s,%s)",
                  (oc_id, desc, cantidad, precio))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/compras/ordenes/{oc_id}/linea/{lid}/borrar")
def borrar_linea_oc(request: Request, oc_id: int, lid: int):
    _permitido(request, aprobar=True)
    conn, c = _conn()
    _solo_borrador(c, oc_id)
    # la solicitud vuelve a quedar pendiente por pedir
    c.execute("UPDATE compras_solicitudes SET estado = 'pendiente', oc_id = NULL, oc_linea_id = NULL WHERE oc_linea_id = %s", (lid,))
    c.execute("DELETE FROM compras_oc_lineas WHERE id = %s AND oc_id = %s", (lid, oc_id))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/compras/ordenes/{oc_id}/aprobar")
def aprobar_oc(request: Request, oc_id: int):
    _permitido(request, aprobar=True)
    conn, c = _conn()
    _solo_borrador(c, oc_id)
    oc = _oc(c, oc_id)
    if not oc["lineas"]:
        conn.close()
        raise HTTPException(status_code=400, detail="La orden no tiene materiales")
    if not oc["proveedor"]["id"]:
        conn.close()
        raise HTTPException(status_code=400, detail="Escoja el proveedor")
    c.execute("UPDATE compras_oc SET estado = 'aprobada', aprobado_por = %s, aprobado = NOW() WHERE id = %s",
              (request.session.get("username"), oc_id))
    devueltos = _devolver_faltante(c, oc_id)
    conn.commit()
    llega = f", llega más o menos el {oc['entrega'].strftime('%d/%m')}" if oc["entrega"] else ""
    avisar_roles(c, ["inventario"], f"📄 *Orden de compra {oc_id}* aprobada a {oc['proveedor']['nombre']} "
                 f"({len(oc['lineas'])} materiales{llega}). Cuando llegue, regístrela aquí:\n{URL_APP}/compras/ordenes/{oc_id}")
    conn.close()
    return {"ok": True, "devueltos": [f"{fmt(f)} {n}" for n, f in devueltos]}


@router.post("/compras/ordenes/{oc_id}/anular")
def anular_oc(request: Request, oc_id: int):
    _permitido(request, aprobar=True)
    conn, c = _conn()
    c.execute("SELECT COUNT(*) FROM compras_recepciones WHERE oc_id = %s", (oc_id,))
    if c.fetchone()[0]:
        conn.close()
        raise HTTPException(status_code=400, detail="Ya llegó material de esta orden: no se puede anular")
    c.execute("UPDATE compras_oc SET estado = 'anulada' WHERE id = %s", (oc_id,))
    c.execute("UPDATE compras_solicitudes SET estado = 'pendiente', oc_id = NULL, oc_linea_id = NULL WHERE oc_id = %s", (oc_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.get("/compras/ordenes/{oc_id}/imprimir", response_class=HTMLResponse)
def imprimir_oc(request: Request, oc_id: int):
    _permitido(request)
    # http:// para que la app lo abra afuera, en Chrome (Railway lo pasa a https)
    externo = str(request.base_url).replace("https://", "http://").rstrip("/") + f"/oc_pdf/{oc_id}?t={_firma_oc(oc_id)}"
    return _hoja_oc(request, oc_id, externo)


def _firma_oc(oc_id: int) -> str:
    """Firma para abrir la hoja de una orden de compra fuera de la app (en Chrome) sin iniciar sesión."""
    import hashlib
    import hmac
    import os
    clave = (os.getenv("SECRET_KEY") or "sin-clave").encode()
    return hmac.new(clave, f"oc:{oc_id}".encode(), hashlib.sha256).hexdigest()[:32]


@router.get("/oc_pdf/{oc_id}", response_class=HTMLResponse)
def oc_publica(request: Request, oc_id: int, t: str = ""):
    """La misma hoja de la orden de compra, abierta en Chrome desde la app con un enlace firmado (solo esa orden)."""
    import hmac
    if not hmac.compare_digest(t, _firma_oc(oc_id)):
        raise HTTPException(status_code=404, detail="Enlace no válido")
    return _hoja_oc(request, oc_id, None)


def _hoja_oc(request: Request, oc_id: int, enlace_externo):
    conn, c = _conn()
    oc = _oc(c, oc_id)
    conn.close()
    return _plantilla(request, "compras_oc_imprimir.html", {"oc": oc, "enlace_externo": enlace_externo})


# ===================== Factura electrónica (XML DIAN) =====================

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _hijo(e, *ruta):
    """Primer descendiente siguiendo la ruta de nombres (sin importar el espacio de nombres)."""
    for nombre in ruta:
        if e is None:
            return None
        e = next((x for x in e if _local(x.tag) == nombre), None)
    return e


def _texto(e, *ruta):
    x = _hijo(e, *ruta)
    return (x.text or "").strip() if x is not None and x.text else ""


def _dec(t):
    try:
        return Decimal(str(t).strip())
    except (InvalidOperation, AttributeError):
        return None


def leer_factura_xml(datos: bytes):
    """Lee una factura electrónica UBL de la DIAN (o el AttachedDocument que la envuelve). Devuelve dict o lanza ValueError."""
    raiz = ET.fromstring(datos)
    if _local(raiz.tag) == "AttachedDocument":
        # La factura viene como texto dentro de Attachment/ExternalReference/Description
        interna = next((x.text for x in raiz.iter() if _local(x.tag) == "Description" and x.text and "Invoice" in x.text), None)
        if not interna:
            raise ValueError("El XML no trae la factura adentro")
        raiz = ET.fromstring(interna.strip().encode("utf-8"))
    if _local(raiz.tag) not in ("Invoice", "CreditNote"):
        raise ValueError("El archivo no es una factura electrónica")
    proveedor = _hijo(raiz, "AccountingSupplierParty", "Party")
    lineas = []
    for ln in raiz:
        if _local(ln.tag) not in ("InvoiceLine", "CreditNoteLine"):
            continue
        cant = _dec(_texto(ln, "InvoicedQuantity") or _texto(ln, "CreditedQuantity")) or Decimal(0)
        valor = _dec(_texto(ln, "LineExtensionAmount")) or Decimal(0)
        precio = (valor / cant) if cant else _dec(_texto(ln, "Price", "PriceAmount"))
        lineas.append({"texto": _texto(ln, "Item", "Description") or _texto(ln, "Item", "SellersItemIdentification", "ID"),
                       "codigo": _texto(ln, "Item", "SellersItemIdentification", "ID") or _texto(ln, "Item", "StandardItemIdentification", "ID"),
                       "cantidad": cant, "precio": precio.quantize(Decimal("0.01")) if precio is not None else None, "valor": valor})
    return {
        "numero": _texto(raiz, "ID"), "fecha": _texto(raiz, "IssueDate"),
        "nit": _nit(_texto(proveedor, "PartyTaxScheme", "CompanyID") or _texto(proveedor, "PartyLegalEntity", "CompanyID")),
        "proveedor": _texto(proveedor, "PartyTaxScheme", "RegistrationName") or _texto(proveedor, "PartyName", "Name"),
        "subtotal": _dec(_texto(raiz, "LegalMonetaryTotal", "LineExtensionAmount")),
        "total": _dec(_texto(raiz, "LegalMonetaryTotal", "PayableAmount")),
        "lineas": lineas,
    }


def _extraer_archivos(subidos):
    """[(nombre, tipo, bytes)] de los archivos subidos; un .zip de la DIAN se abre y se guardan el XML y el PDF de adentro."""
    salida = []
    for nombre, datos in subidos:
        ext = ("." + nombre.rsplit(".", 1)[-1].lower()) if "." in nombre else ""
        if ext == ".zip":
            try:
                with zipfile.ZipFile(io.BytesIO(datos)) as z:
                    for info in z.infolist():
                        e = ("." + info.filename.rsplit(".", 1)[-1].lower()) if "." in info.filename else ""
                        if e in (".xml", ".pdf") and info.file_size <= MAX_ARCHIVO:
                            salida.append((info.filename.rsplit("/", 1)[-1], TIPOS_ARCHIVO[e], z.read(info)))
            except zipfile.BadZipFile:
                raise HTTPException(status_code=400, detail=f"No se pudo abrir el .zip «{nombre}»")
        elif ext in TIPOS_ARCHIVO:
            salida.append((nombre, TIPOS_ARCHIVO[ext], datos))
        else:
            raise HTTPException(status_code=400, detail=f"«{nombre}»: suba PDF, foto, XML o el .zip de la factura")
    return salida


async def _leer_subidos(archivos):
    subidos = []
    for a in archivos or []:
        if not a or not a.filename:
            continue
        datos = await a.read()
        if len(datos) > MAX_ARCHIVO:
            raise HTTPException(status_code=400, detail=f"«{a.filename}» pesa más de 12 MB")
        subidos.append((a.filename, datos))
    return _extraer_archivos(subidos)


def comparar_factura(c, oc, factura):
    """Enlaza cada línea de la factura con una línea de la OC y arma los avisos para revisar."""
    c.execute("SELECT id, nombre FROM inv_materiales WHERE COALESCE(activo, TRUE)")
    filas = c.fetchall()
    c.execute("SELECT material_id, texto FROM inv_alias")
    por_nombre = {limpiar(n): i for i, n in filas}
    por_nombre.update({limpiar(t): i for i, t in c.fetchall()})
    materiales = [(i, *firma(n)) for i, n in filas]
    por_material = {l["material_id"]: l for l in oc["lineas"] if l["material_id"]}
    avisos = []
    if oc["proveedor"]["nit"] and factura["nit"] and _nit(oc["proveedor"]["nit"]) != factura["nit"]:
        avisos.append(f"El NIT de la factura ({factura['nit']}) no es el del proveedor de la orden ({oc['proveedor']['nit']})")
    for ln in factura["lineas"]:
        # Primero entre lo que se pidió en esta orden (así no lo confunde con materiales parecidos), luego en todo el inventario
        mid = ((por_nombre.get(limpiar(ln["codigo"])) if ln["codigo"] else None) or por_nombre.get(limpiar(ln["texto"]))
               or buscar_material(ln["texto"], [m for m in materiales if m[0] in por_material], {})
               or buscar_material(ln["texto"], materiales, por_nombre))
        ol = por_material.get(mid) if mid else None
        if not ol:  # herramientas y dotación: se comparan por palabras con la descripción de la orden
            ol = _parecida(ln["texto"], [l for l in oc["lineas"] if not l["material_id"]])
        ln["material_id"] = mid
        ln["oc_linea_id"] = ol["id"] if ol else None
        if not ol:
            avisos.append(f"«{ln['texto']}» no se reconoció entre lo pedido: enlácelo a mano o no lo reciba")
            continue
        if ol["precio"] and ln["precio"] is not None and abs(ln["precio"] - ol["precio"]) > ol["precio"] * Decimal("0.01"):
            avisos.append(f"{ol['nombre']}: precio de factura {pesos(ln['precio'])}, en la orden {pesos(ol['precio'])}")
    facturado = {}
    for ln in factura["lineas"]:
        if ln["oc_linea_id"]:
            facturado[ln["oc_linea_id"]] = facturado.get(ln["oc_linea_id"], Decimal(0)) + ln["cantidad"]
    for ol in oc["lineas"]:
        f = facturado.get(ol["id"])
        if f is not None and f > ol["pendiente"]:
            avisos.append(f"{ol['nombre']}: facturan {fmt(f)}, quedaban pendientes {fmt(ol['pendiente'])}")
        elif f is not None and f < ol["pendiente"]:
            avisos.append(f"{ol['nombre']}: facturan {fmt(f)} de {fmt(ol['pendiente'])} pendientes (llega una parte)")
    return avisos


def _palabras(t):
    return {w for w in re.findall(r"[a-z0-9/]+", limpiar(t).lower()) if len(w) > 1}


def _parecida(texto, lineas):
    """Línea de la OC (de texto libre) que comparte la mayoría de las palabras con el texto de la factura."""
    p = _palabras(texto)
    mejor, puntos = None, 0.0
    for l in lineas:
        q = _palabras(l["nombre"])
        if p and q:
            s = len(p & q) / min(len(p), len(q))
            if s > puntos:
                mejor, puntos = l, s
    return mejor if puntos >= 0.6 else None


def _json(o):
    if isinstance(o, Decimal):
        return float(o)
    raise TypeError


@router.post("/compras/ordenes/{oc_id}/leer_factura")
async def leer_factura(request: Request, oc_id: int, archivos: list[UploadFile] = File(...)):
    """Lee el XML (o .zip) de la factura electrónica y lo compara con la OC, sin guardar nada."""
    _permitido(request)
    xml = next((d for n, t, d in await _leer_subidos(archivos) if t == "application/xml"), None)
    if not xml:
        raise HTTPException(status_code=400, detail="No encontré el XML de la factura electrónica")
    try:
        factura = leer_factura_xml(xml)
    except (ValueError, ET.ParseError) as e:
        raise HTTPException(status_code=400, detail=f"No se pudo leer la factura: {e}")
    except Exception:  # noqa: BLE001 — XML malicioso o raro
        raise HTTPException(status_code=400, detail="No se pudo leer la factura")
    conn, c = _conn()
    oc = _oc(c, oc_id)
    avisos = comparar_factura(c, oc, factura)
    otras = _otras_oc_de_la_factura(c, oc, factura, avisos)
    conn.close()
    return Response(json.dumps({"ok": True, "factura": factura, "avisos": avisos, "otras": otras}, default=_json),
                    media_type="application/json")


def _otras_oc_de_la_factura(c, oc, factura, avisos):
    """Una sola factura puede traer lo de varias OC del mismo proveedor. Lo que no se reconoció en esta orden se busca en
    las otras órdenes abiertas de ese proveedor (o del NIT de la factura); lo que aparezca queda marcado con su OC para
    recibirlo de una vez. Cambia factura y avisos y devuelve esas órdenes con sus líneas."""
    for ln in factura["lineas"]:
        ln["oc_id"] = oc["id"] if ln.get("oc_linea_id") else None
    sueltas = [ln for ln in factura["lineas"] if not ln.get("oc_linea_id")]
    if not sueltas:
        return []
    c.execute("""SELECT o.id FROM compras_oc o LEFT JOIN compras_proveedores p ON p.id = o.proveedor_id
                 WHERE o.estado IN ('aprobada', 'parcial') AND o.id <> %s
                   AND (o.proveedor_id = %s OR (%s <> '' AND REGEXP_REPLACE(SPLIT_PART(COALESCE(p.nit, ''), '-', 1), '[^0-9]', '', 'g') = %s))
                 ORDER BY o.id""",
              (oc["id"], oc["proveedor"]["id"], factura.get("nit") or "", factura.get("nit") or ""))
    otras = []
    for (otra_id,) in c.fetchall():
        quedan = [ln for ln in sueltas if not ln.get("oc_linea_id")]
        if not quedan:
            break
        otra = _oc(c, otra_id)
        sub = {"nit": "", "lineas": quedan}  # el NIT ya se revisó con la primera orden
        av = comparar_factura(c, otra, sub)
        encontradas = [ln for ln in quedan if ln.get("oc_linea_id")]
        if not encontradas:
            for ln in quedan:  # comparar_factura las deja en None; se dejan como estaban
                ln["oc_linea_id"] = None
            continue
        for ln in encontradas:
            ln["oc_id"] = otra_id
        avisos.extend(a for a in av if "no se reconoció" not in a)
        otras.append({"id": otra_id, "estado": otra["estado"],
                      "lineas": [{"id": l["id"], "nombre": l["nombre"], "codigo": l["codigo"], "material_id": l["material_id"],
                                  "cantidad": l["cantidad"], "recibido": l["recibido"], "pendiente": l["pendiente"],
                                  "precio": l["precio"]} for l in otra["lineas"]]})
    # Los avisos de «no se reconoció» de lo que sí apareció en otra orden ya no aplican
    ya = {f"«{ln['texto']}»" for ln in factura["lineas"] if ln.get("oc_id") and ln["oc_id"] != oc["id"]}
    avisos[:] = [a for a in avisos if not ("no se reconoció" in a and any(a.startswith(t) for t in ya))]
    for o in otras:
        n = sum(1 for ln in factura["lineas"] if ln.get("oc_id") == o["id"])
        avisos.insert(0, f"Esta factura también trae {n} artículo{'s' if n != 1 else ''} de la OC {o['id']}: se reciben juntas, cada una con su llegada")
    return otras


# ===================== Recepción =====================

@router.get("/compras/ordenes/{oc_id}/recibir", response_class=HTMLResponse)
def ver_recibir(request: Request, oc_id: int):
    _permitido(request)
    conn, c = _conn()
    oc = _oc(c, oc_id)
    conn.close()
    if oc["estado"] not in ("aprobada", "parcial"):
        return RedirectResponse(f"/compras/ordenes/{oc_id}", 303)
    for l in oc["lineas"]:
        l["pendiente_txt"] = f"{l['pendiente'].quantize(Decimal('0.01')).normalize():f}".replace(".", ",") if l["pendiente"] else ""
        l["precio_txt"] = f"{l['precio'].quantize(Decimal('0.01')).normalize():f}".replace(".", ",") if l["precio"] is not None else ""
    return _plantilla(request, "compras_recibir.html", {"oc": oc, "pestana": "ordenes"})


@router.post("/compras/ordenes/{oc_id}/recibir")
async def recibir(request: Request, oc_id: int, datos: str = Form(...), archivos: list[UploadFile] = File(None)):
    """Registra lo que llegó: entra al inventario con su precio, se guardan los soportes y los alias de la factura.
    Si la misma factura trae lo de otras OC abiertas del mismo proveedor, cada orden queda con su recepción, todo junto."""
    _permitido(request)
    d = json.loads(datos)
    items = [x for x in d.get("items") or [] if str(x.get("cantidad") or "").strip() not in ("", "0")]
    if not items:
        raise HTTPException(status_code=400, detail="Escriba cuánto llegó de al menos un material")
    tipo = d.get("documento_tipo") if d.get("documento_tipo") in ("remision", "factura") else "remision"
    numero = (d.get("documento_numero") or "").strip()[:60]
    if not numero:
        raise HTTPException(status_code=400, detail="Escriba el número de la remisión o factura")
    soportes = await _leer_subidos(archivos)
    usuario = request.session.get("username")
    conn, c = _conn()
    oc = _oc(c, oc_id)
    if oc["estado"] not in ("aprobada", "parcial"):
        conn.close()
        raise HTTPException(status_code=400, detail="Esta orden no está esperando material")
    # A qué orden va cada material: esta u otra abierta del mismo proveedor que venga en la misma factura
    ordenes = {oc_id: oc}
    linea_oc = {l["id"]: oc_id for l in oc["lineas"]}
    otras_ids = sorted({int(x) for x in d.get("otras_oc") or [] if int(x) != oc_id})
    for otra_id in otras_ids:
        otra = _oc(c, otra_id)
        if otra["estado"] not in ("aprobada", "parcial") or otra["proveedor"]["id"] != oc["proveedor"]["id"] and not (
                d.get("factura") and _nit(otra["proveedor"]["nit"]) == _nit((d.get("factura") or {}).get("nit"))):
            conn.close()
            raise HTTPException(status_code=400, detail=f"La OC {otra_id} no está esperando material de este proveedor")
        ordenes[otra_id] = otra
        linea_oc.update({l["id"]: otra_id for l in otra["lineas"]})
    por_oc = {}
    for x in items:
        destino = linea_oc.get(int(x["linea_id"]))
        if not destino:
            conn.close()
            raise HTTPException(status_code=400, detail="Un material no es de esta orden")
        por_oc.setdefault(destino, []).append(x)
    alias_por_oc = {}
    for a in d.get("alias") or []:
        destino = linea_oc.get(int(a.get("linea_id") or 0))
        if destino:
            alias_por_oc.setdefault(destino, []).append(a)
    juntas = sorted(por_oc)
    resultados = []
    for un_oc in juntas:
        compartida = [o for o in juntas if o != un_oc]
        nota = (d.get("nota") or "").strip()
        if compartida:
            nota = " · ".join(t for t in [nota, "Misma factura que la OC " + ", ".join(map(str, compartida))] if t)
        resultados.append(_registrar_recepcion(c, ordenes[un_oc], por_oc[un_oc], alias_por_oc.get(un_oc, []), tipo, numero, d,
                                               nota[:300], usuario, soportes))
    conn.commit()
    for un_oc, nombres, faltan in resultados:
        o = ordenes[un_oc]
        c.execute("SELECT DISTINCT solicitado_por FROM compras_solicitudes WHERE oc_id = %s AND solicitado_por IS NOT NULL", (un_oc,))
        solicitantes = [r[0] for r in c.fetchall()]
        avisar_roles(c, ["compras"], f"📥 *Llegó material* de la orden de compra {un_oc} ({o['proveedor']['nombre']}): {nombres}"
                     + (" · falta una parte" if faltan else " · completa") + f"\n{URL_APP}/compras/ordenes/{un_oc}",
                     excepto=usuario, usuarios=solicitantes)
    conn.close()
    return {"ok": True, "ordenes": juntas}


def _registrar_recepcion(c, oc, items, alias, tipo, numero, d, nota, usuario, soportes):
    """Una recepción de una OC: entra al inventario, marca lo recibido, guarda alias y soportes. No hace commit."""
    oc_id = oc["id"]
    lineas = {l["id"]: l for l in oc["lineas"]}
    factura = d.get("factura") or {}
    c.execute("""INSERT INTO compras_recepciones (oc_id, documento_tipo, documento_numero, factura_numero, factura_nit, factura_total,
                 avisos, nota, recibido_por) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
              (oc_id, tipo, numero, (factura.get("numero") or "")[:60] or None, (factura.get("nit") or "")[:30] or None,
               _dec(factura.get("total")) if factura.get("total") is not None else None,
               json.dumps(d.get("avisos") or [], ensure_ascii=False) if d.get("avisos") else None,
               nota or None, usuario))
    rid = c.fetchone()[0]
    for x in items:
        ol = lineas[int(x["linea_id"])]
        cant = _num(x.get("cantidad"))
        precio = _num(x["precio"], "precio", positivo=False) if str(x.get("precio") or "").strip() else ol["precio"]
        if not ol["material_id"]:  # herramienta o dotación: no es del inventario, solo se marca lo que llegó
            c.execute("UPDATE compras_oc_lineas SET recibido = recibido + %s, precio = COALESCE(%s, precio) WHERE id = %s",
                      (cant, precio, ol["id"]))
            c.execute("INSERT INTO compras_recepcion_lineas (recepcion_id, oc_linea_id, cantidad, precio) VALUES (%s,%s,%s,%s)",
                      (rid, ol["id"], cant, precio))
            continue
        c.execute("SELECT stock FROM inv_materiales WHERE id = %s FOR UPDATE", (ol["material_id"],))
        nuevo = c.fetchone()[0] + cant
        c.execute("""INSERT INTO inv_movimientos (material_id, tipo, cantidad, stock_despues, precio, destino, nota, usuario)
                     VALUES (%s,'entrada',%s,%s,%s,%s,%s,%s)""",
                  (ol["material_id"], cant, nuevo, precio, oc["proveedor"]["nombre"][:120],
                   f"OC {oc_id} · {'Factura' if tipo == 'factura' else 'Remisión'} {numero}", usuario))
        c.execute("UPDATE inv_materiales SET stock = %s, precio = COALESCE(%s, precio) WHERE id = %s", (nuevo, precio, ol["material_id"]))
        c.execute("UPDATE compras_oc_lineas SET recibido = recibido + %s WHERE id = %s", (cant, ol["id"]))
        c.execute("INSERT INTO compras_recepcion_lineas (recepcion_id, oc_linea_id, material_id, cantidad, precio) VALUES (%s,%s,%s,%s,%s)",
                  (rid, ol["id"], ol["material_id"], cant, precio))
    # Alias: el texto con que el proveedor factura cada material, para reconocerlo solo la próxima vez
    for a in alias:
        ol = lineas.get(int(a.get("linea_id") or 0))
        texto = (a.get("texto") or "").strip()[:200]
        if ol and ol["material_id"] and texto:
            c.execute("INSERT INTO inv_alias (material_id, texto, origen) VALUES (%s,%s,'factura') ON CONFLICT DO NOTHING",
                      (ol["material_id"], texto))
    for nombre, tipo_arch, contenido in soportes:
        c.execute("INSERT INTO compras_archivos (recepcion_id, nombre, tipo, contenido) VALUES (%s,%s,%s,%s)",
                  (rid, nombre[:150], tipo_arch, contenido))
    c.execute("""SELECT COUNT(*) FILTER (WHERE recibido < cantidad) FROM compras_oc_lineas WHERE oc_id = %s""", (oc_id,))
    faltan = c.fetchone()[0]
    c.execute("UPDATE compras_oc SET estado = %s WHERE id = %s", ("parcial" if faltan else "recibida", oc_id))
    nombres = ", ".join(lineas[int(x["linea_id"])]["nombre"] for x in items[:4]) + ("…" if len(items) > 4 else "")
    return oc_id, nombres, faltan


@router.post("/compras/recepciones/{rid}/archivos")
async def agregar_archivos(request: Request, rid: int, archivos: list[UploadFile] = File(...)):
    """Agregar después la factura (foto, PDF o XML) a una recepción que llegó solo con remisión."""
    _permitido(request)
    soportes = await _leer_subidos(archivos)
    conn, c = _conn()
    c.execute("SELECT oc_id FROM compras_recepciones WHERE id = %s", (rid,))
    f = c.fetchone()
    if not f:
        conn.close()
        raise HTTPException(status_code=404, detail="Recepción no encontrada")
    avisos = []
    xml = next((d for n, t, d in soportes if t == "application/xml"), None)
    if xml:
        try:
            factura = leer_factura_xml(xml)
            avisos = comparar_factura(c, _oc(c, f[0]), factura)
            c.execute("UPDATE compras_recepciones SET factura_numero = %s, factura_nit = %s, factura_total = %s, avisos = %s WHERE id = %s",
                      (factura["numero"][:60] or None, factura["nit"][:30] or None, factura["total"],
                       json.dumps(avisos, ensure_ascii=False) if avisos else None, rid))
        except Exception:  # noqa: BLE001 — se guarda el archivo aunque no se pueda leer
            avisos = ["No se pudo leer el XML; quedó guardado como archivo"]
    for nombre, tipo_arch, contenido in soportes:
        c.execute("INSERT INTO compras_archivos (recepcion_id, nombre, tipo, contenido) VALUES (%s,%s,%s,%s)",
                  (rid, nombre[:150], tipo_arch, contenido))
    conn.commit()
    conn.close()
    return {"ok": True, "avisos": avisos}


@router.get("/compras/archivo/{aid}")
def descargar_archivo(request: Request, aid: int):
    _permitido(request)
    conn, c = _conn()
    c.execute("SELECT nombre, tipo, contenido FROM compras_archivos WHERE id = %s", (aid,))
    f = c.fetchone()
    conn.close()
    if not f:
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    nombre = re.sub(r'[^\w.\- ]', "_", f[0] or "archivo")
    # Fotos y PDF se ven en el navegador; el XML se descarga (un XML abierto en el navegador podría ejecutar código)
    modo = "attachment" if (f[1] or "").endswith("xml") else "inline"
    return Response(bytes(f[2]), media_type=f[1] or "application/octet-stream",
                    headers={"Content-Disposition": f'{modo}; filename="{nombre}"', "X-Content-Type-Options": "nosniff",
                             "Content-Security-Policy": "sandbox"})


# ===================== Excel con el formato de siempre =====================

@router.get("/compras/solicitudes/excel")
def solicitudes_excel(request: Request, desde: str = "", hasta: str = ""):
    """Las solicitudes en el formato «Solicitud de materiales, equipos, herramientas y dotación» con los colores de estado."""
    _permitido(request)
    from datetime import date, timedelta
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    try:
        d1 = date.fromisoformat(desde) if desde else date.today() - timedelta(days=30)
        d2 = date.fromisoformat(hasta) if hasta else date.today()
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha no válida")
    conn, c = _conn()
    filas = _solicitudes(c, "s.creado::date BETWEEN %s AND %s OR s.estado = 'pendiente'", (d1, d2))
    conn.close()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Solicitudes"
    verde = "2D6A2E"
    ws.merge_cells("A1:H1")
    ws["A1"] = "SOLICITUD DE MATERIALES, EQUIPOS, HERRAMIENTAS Y DOTACION"
    ws["A1"].font = Font(bold=True, size=14, color=verde)
    ws["A2"] = f"Del {d1.strftime('%d/%m/%Y')} al {d2.strftime('%d/%m/%Y')} (y todo lo pendiente por pedir)"
    colores = {"pedir": "FFFF0000", "borrador": "FFFF0000", "llegar": "FFFFC000", "llego": "FF00B050"}
    ws["J2"], ws["J3"], ws["J4"] = "Pendiente por pedir", "Pendiente por llegar", "Llegó"
    for celda, col in (("I2", colores["pedir"]), ("I3", colores["llegar"]), ("I4", colores["llego"])):
        ws[celda].fill = PatternFill("solid", fgColor=col)
    encabezados = ["NOMBRE SOLICITANTE", "HERRAMIENTA O MATERIAL REQUERIDO", "FECHA", "CANTIDAD SOLICITADA", "OBSERVACION",
                   "ESTADO", "PRECIO UNITARIO (SIN IVA)", "NOTAS PARA KARINA"]
    borde = Border(*(Side(style="thin", color="BBBBBB"),) * 4)
    for i, t in enumerate(encabezados, 1):
        x = ws.cell(6, i, t)
        x.font, x.fill, x.border = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor=verde), borde
        x.alignment = Alignment(wrap_text=True, vertical="center")
    for n, s in enumerate(sorted(filas, key=lambda s: s["creado"]), 7):
        prioridad = {"necesaria": "NECESARIA", "si_se_consigue": "Si no se consigue no pasa nada"}.get(s["prioridad"], "")
        estado = s["estado_txt"] + (f" · OC {s['oc_id']} {s['proveedor']}" if s["oc_id"] else "")
        valores = [s["por"], s["nombre"], s["creado"].date(), float(s["cantidad"]), s["motivo"], estado,
                   float(s["precio"]) if s["precio"] is not None else None, " · ".join(x for x in (prioridad, s["nota"]) if x)]
        for i, v in enumerate(valores, 1):
            x = ws.cell(n, i, v)
            x.border = borde
            x.alignment = Alignment(wrap_text=True, vertical="top")
        ws.cell(n, 3).number_format = "DD/MM/YYYY"
        ws.cell(n, 7).number_format = '"$"#,##0'
        ws.cell(n, 6).fill = PatternFill("solid", fgColor=colores[s["estado"]])
    for col, ancho in zip("ABCDEFGH", (22, 48, 12, 12, 30, 30, 16, 36)):
        ws.column_dimensions[col].width = ancho
    ws.freeze_panes = "A7"
    salida = io.BytesIO()
    wb.save(salida)
    nombre = f"Solicitud de materiales {d1.strftime('%d-%m-%Y')} a {d2.strftime('%d-%m-%Y')}.xlsx"
    return Response(salida.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{nombre}"'})


# ===================== Solicitudes desde un Excel (listas de tornillería de cada máquina) =====================
# Luiyi y Sebastián mandan un Excel con una hoja por máquina («N.º DE PIEZA» y «CANTIDAD»), o el formato de siempre
# («Herramienta o material requerido», «Cantidad solicitada»…). Se suman las piezas repetidas entre las hojas escogidas
# y cada una se enlaza con el inventario de Carlos; lo que Karina enlaza a mano queda como alias para la próxima vez.

COLUMNAS_SOLICITUD = {
    "solicitante": ("nombre solicitante", "solicitante", "solicitado por", "quien solicita"),
    "material": ("n.o de pieza", "no de pieza", "n de pieza", "numero de pieza", "pieza", "herramienta o material",
                 "material", "descripcion", "item", "articulo", "producto", "referencia", "nombre"),
    "cantidad": ("cantidad", "cant"),
    "observacion": ("observacion", "para que", "uso", "maquina"),
    "nota": ("notas", "nota"),
}


def _columna_solicitud(texto):
    t = re.sub(r"[º°]", "o", limpiar(str(texto or "")).lower()).strip(" .:")
    if not t:
        return None
    for campo, claves in COLUMNAS_SOLICITUD.items():
        if any(t == k or t.startswith(k) for k in claves):
            return campo
    return None


def _corregir_texto(t):
    """Errores de digitación frecuentes en las listas: «TORN ILLO», «GALVAN IZADA», «ARANDELAPLANA», «1"GALVANIZADO»."""
    t = re.sub(r"\s+", " ", str(t or "")).strip()
    t = re.sub(r"(?i)\btorn\s+illo", "TORNILLO", t)
    t = re.sub(r"(?i)\bgalvan\s+iza", "GALVANIZA", t)
    t = re.sub(r"(?i)\b(arandela|tornillo|tuerca|guasa)(plana|hexagonal|ancha|estrecha)", r"\1 \2", t)
    t = re.sub(r'"(?=[A-Za-z])', '" ', t)
    return t


def leer_solicitud_excel(datos: bytes):
    """[{hoja, texto, cantidad, solicitante, observacion, nota}] de todas las hojas que tengan columnas de pieza y cantidad."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(datos), read_only=True, data_only=True)
    filas, hojas = [], []
    for ws in wb.worksheets:
        todas = [list(r) for r in ws.iter_rows(values_only=True)]
        for i, f in enumerate(todas[:15]):
            mapa = {}
            for j, celda in enumerate(f):
                campo = _columna_solicitud(celda) if isinstance(celda, str) else None
                if campo and campo not in mapa:
                    mapa[campo] = j
            if "material" in mapa and "cantidad" in mapa:
                break
        else:
            continue
        n = 0
        for f in todas[i + 1:]:
            def val(campo):
                j = mapa.get(campo)
                v = f[j] if j is not None and j < len(f) else None
                return re.sub(r"\s+", " ", str(v)).strip() if v not in (None, "") else ""
            texto = _corregir_texto(val("material"))
            if not texto or texto.upper().startswith(("TOTAL", "N.º DE PIEZA")):
                continue
            try:
                cantidad = Decimal(val("cantidad").replace(",", "."))
            except (InvalidOperation, ValueError):
                continue
            if cantidad <= 0:
                continue
            filas.append({"hoja": ws.title.strip(), "texto": texto[:200], "cantidad": cantidad, "solicitante": val("solicitante")[:80],
                          "observacion": val("observacion")[:150], "nota": val("nota")[:300]})
            n += 1
        if n:
            hojas.append({"nombre": ws.title.strip(), "filas": n})
    return filas, hojas


# Lo que no cambia la pieza: «hexagonal» y «plana» son lo normal, y la rosca casi nunca se escribe
_ATRIB_IGNORABLES = {("tipo", "HEXAGONAL"), ("tipo", "PLANA"), ("cabeza", "HEXAGONAL")}


def _contexto_materiales(c):
    c.execute("SELECT id, codigo, nombre, unidad, stock FROM inv_materiales WHERE COALESCE(activo, TRUE)")
    filas = c.fetchall()
    info = {r[0]: {"id": r[0], "codigo": r[1] or "", "nombre": r[2], "unidad": r[3] or "und", "stock": r[4]} for r in filas}
    por_nombre = {limpiar(r[2]): r[0] for r in filas}
    c.execute("SELECT material_id, texto FROM inv_alias")
    alias = {limpiar(t): i for i, t in c.fetchall() if i in info}
    por_nombre.update(alias)
    firmas = [(r[0], *firma(r[2])) for r in filas]
    return {"info": info, "por_nombre": por_nombre, "firmas": firmas}


def emparejar_pieza(texto, ctx):
    """(material_id seguro o None, [ids sugeridos]). Seguro: nombre o alias exacto, o mismas medidas sin nada que no cuadre."""
    exacto = ctx["por_nombre"].get(limpiar(texto))
    if exacto:
        return exacto, []
    fam, at = firma(texto)
    mid = buscar_material(texto, ctx["firmas"], ctx["por_nombre"])
    if mid and fam:
        mat = next((m[2] for m in ctx["firmas"] if m[0] == mid), {})
        # Todo lo que pide el Excel (grado, acabado…) debe estar en el material; si no, se sugiere pero lo confirma Karina
        if all(mat.get(k) == v or (k, v) in _ATRIB_IGNORABLES or k == "rosca" for k, v in at.items()):
            return mid, []
    sugeridos = []
    if fam and at:
        puntos = []
        for i, mfam, mat in ctx["firmas"]:
            if mfam != fam:
                continue
            # Otra medida, otro grado u otro tipo es otra pieza; el acabado (zincado/galvanizado) solo baja en la lista
            if "diametro" in at and mat.get("diametro") != at["diametro"]:
                continue
            if any(k in mat and mat[k] != v and k not in ("acabado", "rosca") and (k, v) not in _ATRIB_IGNORABLES
                   for k, v in at.items()):
                continue
            p = sum(2 if k in ("diametro", "largo") else 1 for k, v in at.items() if mat.get(k) == v)
            p -= sum(2 for k, v in at.items() if k == "acabado" and k in mat and mat[k] != v)
            puntos.append((p, i))
        sugeridos = [i for p, i in sorted(puntos, key=lambda x: -x[0])[:4]]
    if mid and mid not in sugeridos:
        sugeridos.insert(0, mid)
    if not fam:  # sin familia reconocida (poleas, pines, cuñas…): por palabras del nombre, sin contar medidas
        palabras = [w for w in re.findall(r"[a-z]+", limpiar(texto).lower()) if len(w) > 3]
        p = set(palabras)
        puntos = []
        for i, m in ctx["info"].items():
            q = {w for w in _palabras(m["nombre"]) if w.isalpha() and len(w) > 3}
            # La primera palabra dice qué es («perno», «polea»): debe estar en el nombre del material
            if p and q and palabras[0] in q:
                s = len(p & q) / min(len(p), len(q))
                if s >= 0.5:
                    puntos.append((s, i))
        sugeridos = [i for s, i in sorted(puntos, key=lambda x: -x[0])[:4]]
    return None, sugeridos


@router.post("/compras/solicitudes/leer_excel")
async def leer_excel_solicitud(request: Request, archivo: UploadFile = File(...)):
    """Lee el Excel y devuelve las piezas (sumadas por hoja) enlazadas con el inventario, sin guardar nada."""
    _permitido(request)
    datos = await archivo.read()
    if len(datos) > MAX_ARCHIVO:
        raise HTTPException(status_code=400, detail="El archivo pesa más de 12 MB")
    if not (archivo.filename or "").lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=400, detail="Suba el Excel (.xlsx). Si es .xls viejo, ábralo y guárdelo como .xlsx")
    try:
        filas, hojas = leer_solicitud_excel(datos)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="No se pudo leer el Excel")
    if not filas:
        raise HTTPException(status_code=400, detail="No encontré las columnas de la pieza y la cantidad (por ejemplo «N.º DE PIEZA» y «CANTIDAD»)")
    conn, c = _conn()
    ctx = _contexto_materiales(c)
    conn.close()
    # Se juntan las filas que son la misma pieza (el mismo material, o el mismo texto si no se reconoce)
    piezas, orden = {}, []
    for f in filas:
        mid, sug = emparejar_pieza(f["texto"], ctx)
        # Sin material: la misma familia y medidas es la misma pieza aunque esté escrita distinto («18x1"» y «18 x 1"»)
        fam, at = firma(f["texto"])
        clave = (f"m{mid}" if mid else "f" + fam + json.dumps(at, sort_keys=True) if fam and at
                 else "t" + re.sub(r"[^A-Z0-9/]", "", limpiar(f["texto"])))
        if clave not in piezas:
            piezas[clave] = {"texto": f["texto"], "material_id": mid, "sugeridos": sug, "por_hoja": {}, "textos": [],
                             "solicitantes": [], "observaciones": [], "notas": []}
            orden.append(clave)
        p = piezas[clave]
        p["por_hoja"][f["hoja"]] = float(Decimal(str(p["por_hoja"].get(f["hoja"], 0))) + f["cantidad"])
        for k, v in (("textos", f["texto"]), ("solicitantes", f["solicitante"]), ("observaciones", f["observacion"]), ("notas", f["nota"])):
            if v and v not in p[k]:
                p[k].append(v)
    salida = [piezas[k] for k in orden]
    usados = {p["material_id"] for p in salida if p["material_id"]} | {i for p in salida for i in p["sugeridos"]}
    info = {i: ctx["info"][i] for i in usados}
    return Response(json.dumps({"ok": True, "hojas": hojas, "piezas": salida, "materiales": info}, default=_json),
                    media_type="application/json")


@router.post("/compras/solicitudes/importar")
async def importar_solicitudes(request: Request):
    """Crea las solicitudes revisadas por Karina; los enlaces que hizo a mano quedan como alias."""
    _permitido(request)
    d = await request.json()
    items = d.get("items") or []
    if not items:
        raise HTTPException(status_code=400, detail="No hay nada marcado para solicitar")
    prioridad = d.get("prioridad") if d.get("prioridad") in ("necesaria", "si_se_consigue") else None
    usuario = request.session.get("username")
    por = re.sub(r"\s+", " ", d.get("solicitado_por") or "").strip()[:80] or usuario
    conn, c = _conn()
    c.execute("SELECT id, nombre FROM inv_materiales WHERE COALESCE(activo, TRUE)")
    nombres = {r[0]: r[1] for r in c.fetchall()}
    creadas, alias = 0, 0
    for it in items:
        try:
            cantidad = Decimal(str(it.get("cantidad")).replace(",", ".").strip())
        except (InvalidOperation, ValueError):
            continue
        if not cantidad.is_finite() or cantidad <= 0:
            continue
        mid = int(it.get("material_id") or 0) or None
        if mid and mid not in nombres:
            conn.rollback()
            conn.close()
            raise HTTPException(status_code=400, detail="Uno de los materiales escogidos ya no está en el inventario: recargue y vuelva a intentar")
        texto = re.sub(r"\s+", " ", it.get("texto") or "").strip()[:200]
        if not mid and not texto:
            continue
        c.execute("""INSERT INTO compras_solicitudes (material_id, descripcion, cantidad, motivo, prioridad, nota, solicitado_por)
                     VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                  (mid, None if mid else texto, cantidad, (it.get("motivo") or "").strip()[:150] or None, prioridad,
                   (it.get("nota") or "").strip()[:300] or None, por))
        creadas += 1
        if mid and it.get("manual"):
            for t in it.get("textos") or [texto]:
                t = re.sub(r"\s+", " ", str(t)).strip()[:200]
                if t and limpiar(t) != limpiar(nombres[mid]):
                    c.execute("INSERT INTO inv_alias (material_id, texto, origen) VALUES (%s,%s,'solicitud') ON CONFLICT DO NOTHING", (mid, t))
                    alias += c.rowcount
    # Enlaces que hizo a mano en piezas que al final no pidió (había en bodega): también se aprenden
    for a in d.get("alias") or []:
        mid = int(a.get("material_id") or 0)
        if mid in nombres:
            for t in a.get("textos") or []:
                t = re.sub(r"\s+", " ", str(t)).strip()[:200]
                if t and limpiar(t) != limpiar(nombres[mid]):
                    c.execute("INSERT INTO inv_alias (material_id, texto, origen) VALUES (%s,%s,'solicitud') ON CONFLICT DO NOTHING", (mid, t))
                    alias += c.rowcount
    conn.commit()
    if creadas:
        avisar_roles(c, ["compras"], f"🛒 *{usuario}* subió {creadas} solicitudes de compra desde Excel ({por}).\n{URL_APP}/compras/solicitudes",
                     excepto=usuario)
    conn.close()
    return {"ok": True, "creadas": creadas, "alias": alias}


# ===================== Proveedores desde Excel =====================

COLUMNAS_PROVEEDOR = {
    # El orden importa: «Nombres contacto» es contacto, no el nombre del proveedor
    "contacto": ("nombres contacto", "nombre contacto", "contacto", "asesor", "vendedor", "persona"),
    "nombre": ("nombre", "razon social", "empresa"),
    "nit": ("nit", "documento", "cedula", "identificacion", "rut"),
    "telefono": ("telefono", "celular", "movil", "whatsapp", "tel"),
    "correo": ("correo", "email", "e-mail", "mail"),
    "nota": ("nota", "observacion", "categoria", "productos", "que vende"),
    "direccion": ("direccion",),
    "ciudad": ("ciudad", "municipio"),
    # Exportación de terceros de Siigo: «Proveedor» Si/No y «Estado» Activo/Inactivo
    "es_proveedor": ("proveedor",),
    "estado": ("estado",),
    "tipo_id": ("tipo de identificacion",),
}


def _columna(texto):
    t = limpiar(str(texto or "")).lower().strip(" .:")
    if t.startswith("tipo de identificacion"):
        return "tipo_id"
    for campo, claves in COLUMNAS_PROVEEDOR.items():
        if any(t == k or t.startswith(k) for k in claves):
            return campo
    return None


def leer_proveedores(datos: bytes, nombre: str):
    """Filas [{nombre, nit, telefono, correo, contacto, nota}] de un Excel o CSV; la fila de títulos se busca sola."""
    filas = []
    if nombre.lower().endswith(".csv"):
        import csv
        texto = datos.decode("utf-8-sig", errors="replace")
        dialecto = csv.Sniffer().sniff(texto[:2000], delimiters=",;\t") if texto.strip() else csv.excel
        filas = list(csv.reader(io.StringIO(texto), dialecto))
    else:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(datos), read_only=True, data_only=True)
        for ws in wb.worksheets:
            filas = [list(r) for r in ws.iter_rows(values_only=True)]
            if any(any(c not in (None, "") for c in f) for f in filas):
                break
    # Títulos: la primera fila (de las 15 primeras) donde se reconoce la columna del nombre
    for i, f in enumerate(filas[:15]):
        mapa = {}
        for j, celda in enumerate(f):
            campo = _columna(celda)
            if campo and campo not in mapa:
                mapa[campo] = j
        if "nombre" in mapa:
            break
    else:
        raise HTTPException(status_code=400, detail="No encontré la columna del nombre del proveedor (por ejemplo «Nombre» o «Razón social»)")
    salida, omitidos = [], 0
    for f in filas[i + 1:]:
        d = {}
        for campo, j in mapa.items():
            v = f[j] if j < len(f) else None
            if isinstance(v, float) and v.is_integer():
                v = int(v)
            d[campo] = re.sub(r"\s+", " ", str(v)).strip()[:150] if v not in (None, "") else ""
        if not d.get("nombre") or d["nombre"].lower().startswith("procesado en"):
            continue
        # De Siigo solo los marcados como proveedor y activos (el listado de terceros trae también clientes)
        if "es_proveedor" in mapa and limpiar(d.get("es_proveedor", "")).lower() not in ("si", "s", "x", "1", "true"):
            omitidos += 1
            continue
        if "estado" in mapa and limpiar(d.get("estado", "")).lower().startswith("inactiv"):
            omitidos += 1
            continue
        # Siigo escribe los teléfonos como «000-3146304642-»
        d["telefono"] = re.sub(r"^0+-", "", d.get("telefono", "")).strip("- ") if d.get("telefono") else ""
        if limpiar(d.get("contacto", "")) == limpiar(d["nombre"]):
            d["contacto"] = ""
        lugar = ", ".join(x for x in (d.get("direccion"), d.get("ciudad")) if x)
        d["nota"] = " · ".join(x for x in (d.get("nota"), lugar) if x)[:200]
        salida.append(d)
    return salida, omitidos


@router.post("/compras/proveedores/importar")
async def importar_proveedores(request: Request, archivo: UploadFile = File(...), probar: str = Form("")):
    """Carga varios proveedores de una vez. Si ya existe (mismo NIT o mismo nombre), completa sus datos sin borrar nada."""
    _permitido(request, aprobar=True)
    datos = await archivo.read()
    if len(datos) > MAX_ARCHIVO:
        raise HTTPException(status_code=400, detail="El archivo pesa más de 12 MB")
    try:
        filas, omitidos = leer_proveedores(datos, archivo.filename or "")
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="No se pudo leer el archivo: súbalo en Excel (.xlsx) o CSV")
    if not filas:
        raise HTTPException(status_code=400, detail="El archivo no tiene proveedores")
    conn, c = _conn()
    c.execute("SELECT id, nombre, nit FROM compras_proveedores")
    por_nit, por_nombre = {}, {}
    for pid, nom, nit in c.fetchall():
        if _nit(nit):
            por_nit[_nit(nit)] = pid
        por_nombre[limpiar(nom)] = pid
    nuevos, actualizados, vistos = 0, 0, set()
    for d in filas:
        clave = _nit(d.get("nit")) or limpiar(d["nombre"])
        if clave in vistos:
            continue
        vistos.add(clave)
        pid = por_nit.get(_nit(d.get("nit"))) if _nit(d.get("nit")) else None
        pid = pid or por_nombre.get(limpiar(d["nombre"]))
        if pid:
            c.execute("""UPDATE compras_proveedores SET nit = COALESCE(NULLIF(nit, ''), %s), telefono = COALESCE(NULLIF(telefono, ''), %s),
                         correo = COALESCE(NULLIF(correo, ''), %s), contacto = COALESCE(NULLIF(contacto, ''), %s),
                         nota = COALESCE(NULLIF(nota, ''), %s), activo = TRUE WHERE id = %s""",
                      (d.get("nit") or None, d.get("telefono") or None, d.get("correo") or None,
                       d.get("contacto") or None, d.get("nota") or None, pid))
            actualizados += 1
        else:
            c.execute("""INSERT INTO compras_proveedores (nombre, nit, telefono, correo, contacto, nota) VALUES (%s,%s,%s,%s,%s,%s)""",
                      (d["nombre"], d.get("nit") or None, d.get("telefono") or None, d.get("correo") or None,
                       d.get("contacto") or None, d.get("nota") or None))
            nuevos += 1
    if probar:
        conn.rollback()
    else:
        conn.commit()
    conn.close()
    return {"ok": True, "nuevos": nuevos, "actualizados": actualizados, "filas": len(filas), "omitidos": omitidos,
            "columnas": sorted({k for d in filas for k, v in d.items() if v and k in ("nombre", "nit", "telefono", "correo", "contacto", "nota")})}


@router.get("/compras/proveedores/plantilla")
def plantilla_proveedores(request: Request):
    _permitido(request)
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Proveedores"
    titulos = ["Nombre o razón social", "NIT", "Teléfono", "Correo", "Contacto", "Nota (qué vende, ciudad…)"]
    ws.append(titulos)
    ws.append(["Tornillos del Eje SAS", "900555111-3", "3001234567", "ventas@ejemplo.com", "Andrés", "Tornillería, Manizales"])
    for i, ancho in enumerate((34, 16, 16, 28, 20, 34), 1):
        ws.cell(1, i).font = Font(bold=True, color="FFFFFF")
        ws.cell(1, i).fill = PatternFill("solid", fgColor="2D6A2E")
        ws.column_dimensions[chr(64 + i)].width = ancho
    salida = io.BytesIO()
    wb.save(salida)
    return Response(salida.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="Plantilla proveedores.xlsx"'})
