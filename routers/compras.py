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
from routers.inventario import _num, asegurar_schema_inventario, fmt, pesos
from routers.nomenclatura import buscar_material, firma, limpiar
from routers.pedidos import asegurar_schema_pedidos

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


@router.get("/compras")
def inicio_compras(request: Request):
    _permitido(request)
    return RedirectResponse("/compras/solicitudes", 303)


# ===================== Solicitudes =====================

@router.get("/compras/solicitudes", response_class=HTMLResponse)
def ver_solicitudes(request: Request):
    _permitido(request)
    conn, c = _conn()
    c.execute("""
        SELECT s.id, s.material_id, i.codigo, COALESCE(i.nombre, s.descripcion), i.unidad, i.stock, i.precio, s.cantidad,
               s.motivo, s.solicitado_por, s.creado, s.pedido_id
        FROM compras_solicitudes s LEFT JOIN inv_materiales i ON i.id = s.material_id
        WHERE s.estado = 'pendiente' ORDER BY s.creado, i.nombre""")
    solicitudes = [{"id": r[0], "material_id": r[1], "codigo": r[2] or "", "nombre": r[3], "unidad": r[4] or "und",
                    "stock": r[5], "precio": r[6], "cantidad": r[7], "motivo": r[8] or "", "por": r[9] or "",
                    "fecha": r[10].strftime("%d/%m/%Y"), "pedido_id": r[11]} for r in c.fetchall()]
    # Bajo el mínimo y sin solicitud pendiente ni OC abierta: sugerencias
    c.execute("""
        SELECT i.id, i.codigo, i.nombre, i.unidad, i.stock, i.stock_minimo FROM inv_materiales i
        WHERE COALESCE(i.activo, TRUE) AND i.stock_minimo IS NOT NULL AND i.stock <= i.stock_minimo
          AND NOT EXISTS (SELECT 1 FROM compras_solicitudes s WHERE s.material_id = i.id AND s.estado = 'pendiente')
          AND NOT EXISTS (SELECT 1 FROM compras_oc_lineas l JOIN compras_oc o ON o.id = l.oc_id
                          WHERE l.material_id = i.id AND o.estado IN ('borrador','aprobada','parcial') AND l.recibido < l.cantidad)
        ORDER BY i.nombre""")
    bajos = [{"id": r[0], "codigo": r[1], "nombre": r[2], "unidad": r[3], "stock": r[4], "minimo": r[5]} for r in c.fetchall()]
    contexto = {"solicitudes": solicitudes, "bajos": bajos, "proveedores": _proveedores(c), "materiales": _materiales(c),
                "pestana": "solicitudes"}
    conn.close()
    return _plantilla(request, "compras_solicitudes.html", contexto)


@router.post("/compras/solicitudes")
async def crear_solicitud(request: Request):
    _permitido(request)
    d = await request.json()
    cantidad = _num(d.get("cantidad"))
    material_id = int(d.get("material_id") or 0)
    conn, c = _conn()
    c.execute("SELECT 1 FROM inv_materiales WHERE id = %s", (material_id,))
    if not c.fetchone():
        conn.close()
        raise HTTPException(status_code=400, detail="Escoja el material de la lista")
    c.execute("""INSERT INTO compras_solicitudes (material_id, cantidad, motivo, solicitado_por) VALUES (%s,%s,%s,%s)""",
              (material_id, cantidad, (d.get("motivo") or "").strip()[:150] or None, request.session.get("username")))
    conn.commit()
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
        c.execute("""INSERT INTO compras_solicitudes (material_id, cantidad, motivo, pedido_id, solicitado_por)
                     VALUES (%s,%s,%s,%s,%s)""", (material_id, cantidad, f"Orden {fila[0]}", pedido_id, request.session.get("username")))
    conn.commit()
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
        c.execute("""SELECT s.material_id, SUM(s.cantidad), MAX(i.precio) FROM compras_solicitudes s JOIN inv_materiales i ON i.id = s.material_id
                     WHERE s.id = ANY(%s) AND s.estado = 'pendiente' GROUP BY s.material_id""", (ids,))
        for material_id, cantidad, precio in c.fetchall():
            c.execute("INSERT INTO compras_oc_lineas (oc_id, material_id, cantidad, precio) VALUES (%s,%s,%s,%s)",
                      (oc, material_id, cantidad, precio))
        c.execute("UPDATE compras_solicitudes SET estado = 'en_oc', oc_id = %s WHERE id = ANY(%s) AND estado = 'pendiente'", (oc, ids))
    conn.commit()
    conn.close()
    return {"ok": True, "id": oc}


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
    c.execute("""SELECT l.id, l.material_id, i.codigo, COALESCE(i.nombre, l.descripcion), i.unidad, l.cantidad, l.precio, l.recibido, i.stock
                 FROM compras_oc_lineas l LEFT JOIN inv_materiales i ON i.id = l.material_id WHERE l.oc_id = %s ORDER BY l.id""", (oc_id,))
    oc["lineas"] = [{"id": x[0], "material_id": x[1], "codigo": x[2] or "", "nombre": x[3] or "", "unidad": x[4] or "und",
                     "cantidad": x[5], "precio": x[6], "recibido": x[7], "stock": x[8],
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
        c.execute("""SELECT COALESCE(i.nombre, ''), rl.cantidad, rl.precio, i.unidad FROM compras_recepcion_lineas rl
                     LEFT JOIN inv_materiales i ON i.id = rl.material_id WHERE rl.recepcion_id = %s""", (r[0],))
        recepciones.append({"id": r[0], "fecha": r[1].strftime("%d/%m/%Y %H:%M"), "tipo": r[2] or "", "numero": r[3] or "",
                            "factura": r[4] or "", "total": r[5], "avisos": json.loads(r[6]) if r[6] else [],
                            "por": r[7] or "", "nota": r[8] or "", "archivos": archivos,
                            "lineas": [{"nombre": x[0], "cantidad": x[1], "precio": x[2], "unidad": x[3] or "und"} for x in c.fetchall()]})
    c.execute("""SELECT s.motivo, COALESCE(i.nombre, s.descripcion), s.cantidad FROM compras_solicitudes s
                 LEFT JOIN inv_materiales i ON i.id = s.material_id WHERE s.oc_id = %s ORDER BY s.id""", (oc_id,))
    motivos = sorted({r[0] for r in c.fetchall() if r[0]})
    contexto = {"oc": oc, "recepciones": recepciones, "motivos": motivos, "materiales": _materiales(c),
                "proveedores": _proveedores(c), "pestana": "ordenes"}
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
    else:
        material_id = int(d.get("material_id") or 0)
        c.execute("SELECT precio FROM inv_materiales WHERE id = %s", (material_id,))
        m = c.fetchone()
        if not m:
            conn.close()
            raise HTTPException(status_code=400, detail="Escoja el material de la lista")
        c.execute("INSERT INTO compras_oc_lineas (oc_id, material_id, cantidad, precio) VALUES (%s,%s,%s,%s)",
                  (oc_id, material_id, cantidad, precio if precio is not None else m[0]))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/compras/ordenes/{oc_id}/linea/{lid}/borrar")
def borrar_linea_oc(request: Request, oc_id: int, lid: int):
    _permitido(request, aprobar=True)
    conn, c = _conn()
    _solo_borrador(c, oc_id)
    c.execute("SELECT material_id FROM compras_oc_lineas WHERE id = %s AND oc_id = %s", (lid, oc_id))
    f = c.fetchone()
    c.execute("DELETE FROM compras_oc_lineas WHERE id = %s AND oc_id = %s", (lid, oc_id))
    if f and f[0]:  # la solicitud vuelve a quedar pendiente
        c.execute("UPDATE compras_solicitudes SET estado = 'pendiente', oc_id = NULL WHERE oc_id = %s AND material_id = %s", (oc_id, f[0]))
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
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/compras/ordenes/{oc_id}/anular")
def anular_oc(request: Request, oc_id: int):
    _permitido(request, aprobar=True)
    conn, c = _conn()
    c.execute("SELECT COUNT(*) FROM compras_recepciones WHERE oc_id = %s", (oc_id,))
    if c.fetchone()[0]:
        conn.close()
        raise HTTPException(status_code=400, detail="Ya llegó material de esta orden: no se puede anular")
    c.execute("UPDATE compras_oc SET estado = 'anulada' WHERE id = %s", (oc_id,))
    c.execute("UPDATE compras_solicitudes SET estado = 'pendiente', oc_id = NULL WHERE oc_id = %s", (oc_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.get("/compras/ordenes/{oc_id}/imprimir", response_class=HTMLResponse)
def imprimir_oc(request: Request, oc_id: int):
    _permitido(request)
    conn, c = _conn()
    oc = _oc(c, oc_id)
    conn.close()
    return _plantilla(request, "compras_oc_imprimir.html", {"oc": oc})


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
    conn.close()
    return Response(json.dumps({"ok": True, "factura": factura, "avisos": avisos}, default=_json), media_type="application/json")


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
    """Registra lo que llegó: entra al inventario con su precio, se guardan los soportes y los alias de la factura."""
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
    lineas = {l["id"]: l for l in oc["lineas"]}
    factura = d.get("factura") or {}
    c.execute("""INSERT INTO compras_recepciones (oc_id, documento_tipo, documento_numero, factura_numero, factura_nit, factura_total,
                 avisos, nota, recibido_por) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
              (oc_id, tipo, numero, (factura.get("numero") or "")[:60] or None, (factura.get("nit") or "")[:30] or None,
               _dec(factura.get("total")) if factura.get("total") is not None else None,
               json.dumps(d.get("avisos") or [], ensure_ascii=False) if d.get("avisos") else None,
               (d.get("nota") or "").strip()[:300] or None, usuario))
    rid = c.fetchone()[0]
    for x in items:
        ol = lineas.get(int(x["linea_id"]))
        if not ol or not ol["material_id"]:
            conn.rollback()
            conn.close()
            raise HTTPException(status_code=400, detail="Un material no es de esta orden")
        cant = _num(x.get("cantidad"))
        precio = _num(x["precio"], "precio", positivo=False) if str(x.get("precio") or "").strip() else ol["precio"]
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
    for a in d.get("alias") or []:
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
    conn.commit()
    conn.close()
    return {"ok": True}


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
