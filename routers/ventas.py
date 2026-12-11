"""
Ventas (Lina, contabilidad): clientes, cotizaciones con la lista de precios, ventas y su paso a producción.

Flujo (como lo trabajan hoy):
1. Lina hace la cotización: cliente, máquinas de la lista de precios (con o sin motor, camisa en cobre o inoxidable),
   cantidades, IVA (excluido, 5 % o 19 %), transporte y condiciones. Sale en PDF con el formato de siempre.
2. Si el cliente acepta, la cotización pasa a venta con la fecha de entrega, la forma de pago y el anticipo.
3. A Paula le aparece en Producción para programarla: con un botón cada máquina se vuelve orden de producción.
4. Cuando Paula cierra la orden, le llega el aviso a Lina para coordinar el despacho; Lina la marca como despachada.
5. Las cotizaciones abiertas, con el cierre habitual (8 de cada 10), son la proyección para producción y compras.
Los precios de la lista traen el IVA incluido; en la cotización el valor unitario va sin IVA y el IVA se suma aparte.
"""
import io
import json
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from database import crear_orden, db
from routers.inventario import _num, fmt, pesos
from routers.nomenclatura import limpiar
from routers.recetas import asegurar_schema_recetas
from utils_wpp import URL_APP, avisar_roles

router = APIRouter()

PRIORIDADES = {"alta": "🔴 Alta", "media": "🟡 Media", "baja": "🔵 Baja"}

ROLES_VENTAS = ("admin", "ventas")
IVAS = {"excluido": ("Excluido", Decimal(0)), "exento": ("Exento", Decimal(0)), "5": ("5%", Decimal("0.05")),
        "19": ("19%", Decimal("0.19"))}
CIERRE_HABITUAL = Decimal("0.8")  # Lina: de 10 cotizaciones se hacen efectivas 8
EMPRESA = {"nombre": "AGROINDUSTRIA E INGENIERIA DE PROYECTOS GAMS", "nit": "NIT 901.538.496-8",
           "direccion": "CALLE 77 CR 16 BG 1", "ciudad": "Dosquebradas - Risaralda"}
RESPONSABLE = {"responsable": "Mauricio Muñoz Sanchez", "cargo": "Gerente comercial",
               "responsable_correo": "ventastotalagro@gmail.com", "responsable_tel": "322-633-1987"}
CONDICIONES = {"forma_pago": "DE CONTADO", "tiempo_entrega": "15 DIAS", "garantia": "UN AÑO",
               "vigencia": "15 DIAS", "condiciones_flete": "A CARGO DEL CLIENTE"}

# Lista de precios 2026 (DISTRIBUIDOR.pdf): referencia, categoría, nombre, [(variante, precio con IVA)], IVA, máquina
CATALOGO = [
    ("TMS-350", "Módulos semi-integrados", "MODULO SEMI-INTEGRADO TMS-350 2",
     [("Camisa en cobre · sin motor", 3150000), ("Camisa en cobre · con motor", 3550000),
      ("Camisa en acero inoxidable · sin motor", 3050000), ("Camisa en acero inoxidable · con motor", 3450000)], "excluido", "modulo semintegrado 2"),
    ("TMS-450", "Módulos semi-integrados", "MODULO SEMI-INTEGRADO TMS-450 2 1/2",
     [("Camisa en cobre · sin motor", 3290000), ("Camisa en cobre · con motor", 3940000),
      ("Camisa en acero inoxidable · sin motor", 3190000), ("Camisa en acero inoxidable · con motor", 3840000)], "excluido", "modulo semintegrado 2.5"),
    ("TMS-800", "Módulos semi-integrados", "MODULO SEMI-INTEGRADO TMS-800 3 1/2",
     [("Camisa en cobre · sin motor", 4590000), ("Camisa en cobre · con motor", 5140000),
      ("Camisa en acero inoxidable · sin motor", 4490000), ("Camisa en acero inoxidable · con motor", 5040000)], "excluido", "modulo semintegrado 3.5"),
    ("TDC-350", "Despulpadoras de café", "DESPULPADORA DE CAFÉ TDC-350 2",
     [("Camisa en cobre · sin motor", 1340000), ("Camisa en cobre · con motor", 1740000),
      ("Camisa en acero inoxidable · sin motor", 1240000), ("Camisa en acero inoxidable · con motor", 1640000)], "5", "despulpadora 2"),
    ("TDC-450", "Despulpadoras de café", "DESPULPADORA DE CAFÉ TDC-450 2-1/2",
     [("Camisa en cobre · sin motor", 1649000), ("Camisa en cobre · con motor", 2199000),
      ("Camisa en acero inoxidable · sin motor", 1549000), ("Camisa en acero inoxidable · con motor", 2099000)], "5", "despulpadora 2.5"),
    ("TDC-800", "Despulpadoras de café", "DESPULPADORA DE CAFÉ TDC-800 3-1/2",
     [("Camisa en cobre · sin motor", 2349000), ("Camisa en cobre · con motor", 3899000),
      ("Camisa en acero inoxidable · sin motor", 2315000), ("Camisa en acero inoxidable · con motor", 3799000)], "5", "despulpadora 3.5"),
    ("LH-300", "Máquinas para café", "LAVADOR DE CAFÉ LH-300, FABRICADO EN ACERO INOXIDABLE 304, MOTOR ELECTRICO INCLUIDO",
     [("Motor incluido", 5400000)], "excluido", "lavador de cafe lh 300"),
    ("J-180", "Máquinas para café", "MOLINO DE CAFÉ J-180", [("Motor incorporado", 1200000)], "19", "molino de cafe"),
    ("TPP-800", "Picadoras de pasto", "PICAPASTO TPP-800", [("Sin motor", 1479000), ("Con motor", 2079000)], "excluido", "picapasto junior"),
    ("TPP-800AG", "Picadoras de pasto", "PICAPASTO TPP-800AG",
     [("Motor acoplado PREMIER", 1720000), ("Motor acoplado STIHL", 1820000), ("Motor acoplado HUSQVARNA", 1820000)], "excluido",
     "picapasto motor acoplado"),
    ("TCT-1500", "Picadoras de pasto", "CHIPEADORA TCT-1500, MOTOR A GASOLINA DE 15 HP", [("Motor incluido", 6950000)], "excluido", "chipeadora"),
    ("PT0015", "Accesorios", "CUCHILLA DE REPUESTO CHIPEADORA", [("", 460000)], "19", None),
    ("TCO-500", "Equipos de carga", "CARGUERO DE ORUGA TCO-500", [("Motor a gasolina 6.5 HP", 7140000)], "19", "carguero oruga"),
    ("TBC-500", "Accesorios", "BASE CARGUERO DE ORUGA", [("", 285600)], "19", None),
]


def asegurar_schema_ventas(cursor):
    asegurar_schema_recetas(cursor)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ventas_productos(
            id SERIAL PRIMARY KEY,
            referencia TEXT NOT NULL,
            categoria TEXT,
            nombre TEXT NOT NULL,
            variante TEXT,
            precio_lista NUMERIC NOT NULL,
            iva TEXT NOT NULL DEFAULT 'excluido',
            maquina_id INTEGER REFERENCES maquinas(id) ON DELETE SET NULL,
            orden INTEGER DEFAULT 0,
            activo BOOLEAN DEFAULT TRUE
        )""")
    # Vendedores que suben pedidos pero no los pasan a producción (eso lo hace Lina tras revisarlos)
    cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS pasa_a_venta BOOLEAN DEFAULT TRUE")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ventas_clientes(
            id SERIAL PRIMARY KEY,
            nombre TEXT NOT NULL,
            nit TEXT,
            direccion TEXT,
            telefono TEXT,
            municipio TEXT,
            departamento TEXT,
            correo TEXT,
            contacto TEXT,
            tipo TEXT DEFAULT 'cliente',
            nota TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ventas_cotizaciones(
            id SERIAL PRIMARY KEY,
            numero INTEGER UNIQUE NOT NULL,
            cliente_id INTEGER REFERENCES ventas_clientes(id) ON DELETE SET NULL,
            fecha DATE NOT NULL DEFAULT CURRENT_DATE,
            destino TEXT, forma_pago TEXT, tiempo_entrega TEXT, garantia TEXT, vigencia TEXT, condiciones_flete TEXT,
            valor_transporte NUMERIC DEFAULT 0,
            nota TEXT, observaciones TEXT,
            responsable TEXT, cargo TEXT, responsable_correo TEXT, responsable_tel TEXT,
            estado TEXT NOT NULL DEFAULT 'abierta',
            fecha_venta DATE, fecha_entrega DATE, anticipo NUMERIC, credito BOOLEAN DEFAULT FALSE, venta_nota TEXT,
            motivo_perdida TEXT, despachada DATE,
            creado_por TEXT, creado TIMESTAMP DEFAULT NOW()
        )""")
    # Pedido directo (sin cotización) y el despacho: qué se espera para despachar y la fecha confirmada con el cliente
    cursor.execute("ALTER TABLE ventas_cotizaciones ADD COLUMN IF NOT EXISTS tipo TEXT DEFAULT 'cotizacion'")
    cursor.execute("ALTER TABLE ventas_cotizaciones ADD COLUMN IF NOT EXISTS despacho_espera TEXT")
    cursor.execute("ALTER TABLE ventas_cotizaciones ADD COLUMN IF NOT EXISTS despacho_fecha DATE")
    # Quién de la empresa pidió la cotización o la factura (interno: no sale en el PDF del cliente)
    cursor.execute("ALTER TABLE ventas_cotizaciones ADD COLUMN IF NOT EXISTS solicitado_por TEXT")
    # Prioridad que pone ventas (alta/media/baja): producción la usa para ordenar el día
    cursor.execute("ALTER TABLE ventas_cotizaciones ADD COLUMN IF NOT EXISTS prioridad TEXT")
    # Productos que unas veces se despachan armados y otras desarmados (p. ej. la base del carguero de oruga):
    # solo pasan a producción las líneas que ventas marca «se envía armada»
    cursor.execute("ALTER TABLE ventas_productos ADD COLUMN IF NOT EXISTS armado_opcional BOOLEAN DEFAULT FALSE")
    # Historial del despacho: cada cambio de fecha o motivo queda anotado (control de por qué no se despachó a tiempo)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ventas_despacho_log(
            id SERIAL PRIMARY KEY,
            cotizacion_id INTEGER NOT NULL REFERENCES ventas_cotizaciones(id) ON DELETE CASCADE,
            espera TEXT, fecha DATE, nota TEXT, usuario TEXT, creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ventas_lineas(
            id SERIAL PRIMARY KEY,
            cotizacion_id INTEGER NOT NULL REFERENCES ventas_cotizaciones(id) ON DELETE CASCADE,
            producto_id INTEGER REFERENCES ventas_productos(id) ON DELETE SET NULL,
            descripcion TEXT NOT NULL,
            cantidad INTEGER NOT NULL,
            valor_unitario NUMERIC NOT NULL,
            iva TEXT NOT NULL DEFAULT 'excluido',
            orden_id INTEGER REFERENCES ordenes(id) ON DELETE SET NULL,
            posicion INTEGER DEFAULT 0
        )""")
    cursor.execute("ALTER TABLE ventas_lineas ADD COLUMN IF NOT EXISTS armada BOOLEAN DEFAULT FALSE")
    # Cambio de cantidad pedido por ventas cuando la línea ya está en producción: lo acepta o rechaza producción
    cursor.execute("ALTER TABLE ventas_lineas ADD COLUMN IF NOT EXISTS cambio_cantidad INTEGER")
    cursor.execute("ALTER TABLE ventas_lineas ADD COLUMN IF NOT EXISTS cambio_motivo TEXT")
    cursor.execute("ALTER TABLE ventas_lineas ADD COLUMN IF NOT EXISTS cambio_por TEXT")
    # Remisiones de mercancía (formato de Lina): se imprimen dos copias, una la firma el conductor y otra quien despacha
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ventas_remisiones(
            id SERIAL PRIMARY KEY,
            cotizacion_id INTEGER REFERENCES ventas_cotizaciones(id) ON DELETE SET NULL,
            fecha DATE NOT NULL DEFAULT CURRENT_DATE,
            cliente TEXT, ciudad TEXT, lineas JSONB NOT NULL DEFAULT '[]',
            conductor TEXT, conductor_cc TEXT, placa TEXT, conductor_cel TEXT,
            despacha TEXT, despacha_cel TEXT,
            creado_por TEXT, creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("SELECT COUNT(*) FROM ventas_productos")
    if not cursor.fetchone()[0]:
        cursor.execute("SELECT id, nombre FROM maquinas")
        maquinas = {limpiar(n).lower(): i for i, n in cursor.fetchall()}
        n = 0
        for ref, cat, nombre, variantes, iva, maquina in CATALOGO:
            for variante, precio in variantes:
                n += 1
                cursor.execute("""INSERT INTO ventas_productos (referencia, categoria, nombre, variante, precio_lista, iva, maquina_id, orden)
                                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                               (ref, cat, nombre, variante or None, precio, iva, maquinas.get(maquina) if maquina else None, n))


def _permitido(request: Request):
    from auth import es_jefe_produccion
    if es_jefe_produccion(request):
        return
    if not (request.session.get("username") and request.session.get("role") in ROLES_VENTAS):
        raise HTTPException(status_code=401, detail="Debe iniciar sesión con un usuario de ventas")


def _puede_pasar(c, request: Request) -> bool:
    """¿Este usuario puede pasar cotizaciones y pedidos a venta (a producción)?"""
    if request.session.get("role") != "ventas":
        return True
    c.execute("SELECT COALESCE(pasa_a_venta, TRUE) FROM users WHERE username = %s", (request.session.get("username"),))
    f = c.fetchone()
    return bool(f[0]) if f else True


def _conn():
    conn = db()
    c = conn.cursor()
    asegurar_schema_ventas(c)
    conn.commit()
    return conn, c


def pesos2(n) -> str:
    """$ 1.570.476,19 (como en la cotización de Excel)."""
    if n is None:
        return ""
    d = Decimal(n).quantize(Decimal("0.01"), ROUND_HALF_UP)
    entero, dec = f"{abs(d):.2f}".split(".")
    return ("-" if d < 0 else "") + "$ " + f"{int(entero):,}".replace(",", ".") + "," + dec


def _plantilla(request: Request, nombre: str, contexto: dict):
    contexto.setdefault("sin_tabs", request.session.get("role") == "jefe_produccion")  # Paula solo consulta: sin la barra de ventas
    contexto.update({"request": request, "fmt": fmt, "pesos": pesos, "pesos2": pesos2, "IVAS": IVAS, "prioridades": PRIORIDADES})
    return request.app.state.templates.TemplateResponse(request=request, name=nombre, context=contexto)


def base_sin_iva(precio_lista, iva) -> Decimal:
    return (Decimal(precio_lista) / (1 + IVAS.get(iva, IVAS["excluido"])[1])).quantize(Decimal("0.01"), ROUND_HALF_UP)


def totales(lineas, transporte):
    subtotal, ivas = Decimal(0), {}
    for l in lineas:
        v = Decimal(l["cantidad"]) * Decimal(l["valor_unitario"])
        subtotal += v
        pct = IVAS.get(l["iva"], IVAS["excluido"])[1]
        if pct:
            ivas[l["iva"]] = ivas.get(l["iva"], Decimal(0)) + (v * pct)
    ivas = {k: v.quantize(Decimal("0.01"), ROUND_HALF_UP) for k, v in sorted(ivas.items(), key=lambda x: int(x[0]))}
    transporte = Decimal(transporte or 0)
    return {"subtotal": subtotal, "ivas": ivas, "transporte": transporte,
            "total": subtotal + sum(ivas.values(), Decimal(0)) + transporte}


def _productos(c):
    c.execute("""SELECT p.id, p.referencia, p.categoria, p.nombre, p.variante, p.precio_lista, p.iva, p.maquina_id, m.nombre,
                        COALESCE(p.armado_opcional, FALSE)
                 FROM ventas_productos p LEFT JOIN maquinas m ON m.id = p.maquina_id
                 WHERE COALESCE(p.activo, TRUE) ORDER BY p.orden, p.id""")
    return [{"id": r[0], "referencia": r[1], "categoria": r[2] or "", "nombre": r[3], "variante": r[4] or "",
             "precio_lista": r[5], "iva": r[6], "maquina_id": r[7], "maquina": r[8] or "",
             "armado_opcional": r[9], "base": base_sin_iva(r[5], r[6])} for r in c.fetchall()]


def _clientes(c):
    c.execute("""SELECT id, nombre, nit, direccion, telefono, municipio, departamento, correo, contacto, tipo, nota
                 FROM ventas_clientes ORDER BY nombre""")
    return [{"id": r[0], "nombre": r[1], "nit": r[2] or "", "direccion": r[3] or "", "telefono": r[4] or "",
             "municipio": r[5] or "", "departamento": r[6] or "", "correo": r[7] or "", "contacto": r[8] or "",
             "tipo": r[9] or "cliente", "nota": r[10] or ""} for r in c.fetchall()]


def _estado_lineas(c, cot_id):
    """Líneas con el estado de producción de su orden."""
    c.execute("""SELECT l.id, l.producto_id, l.descripcion, l.cantidad, l.valor_unitario, l.iva, l.orden_id,
                        o.estado, o.porcentaje, p.maquina_id, m.nombre, p.referencia,
                        COALESCE(p.armado_opcional, FALSE), COALESCE(l.armada, FALSE), l.cambio_cantidad, l.cambio_motivo
                 FROM ventas_lineas l LEFT JOIN ventas_productos p ON p.id = l.producto_id
                 LEFT JOIN maquinas m ON m.id = p.maquina_id LEFT JOIN ordenes o ON o.id = l.orden_id
                 WHERE l.cotizacion_id = %s ORDER BY l.posicion, l.id""", (cot_id,))
    salida = []
    for r in c.fetchall():
        r = list(r)
        if r[12] and not r[13] and not r[6]:
            r[9], r[10] = None, None  # se envía desarmada: no pasa por producción
        if r[6]:
            prod = "lista" if r[7] == "CERRADA" else "produccion"
        else:
            prod = "programar" if r[9] else "sin_produccion"
        salida.append({"id": r[0], "producto_id": r[1], "descripcion": r[2], "cantidad": r[3], "valor_unitario": r[4],
                       "iva": r[5], "orden_id": r[6], "orden_estado": r[7], "porcentaje": r[8] or 0, "maquina_id": r[9],
                       "maquina": r[10] or "", "referencia": r[11] or "", "produccion": prod,
                       "valor": Decimal(r[3]) * Decimal(r[4]),
                       "armado_opcional": r[12], "armada": r[13], "cambio_cantidad": r[14], "cambio_motivo": r[15] or ""})
    return salida


def _cotizacion(c, cot_id):
    c.execute("""SELECT q.id, q.numero, q.cliente_id, q.fecha, q.destino, q.forma_pago, q.tiempo_entrega, q.garantia, q.vigencia,
                        q.condiciones_flete, q.valor_transporte, q.nota, q.observaciones, q.responsable, q.cargo,
                        q.responsable_correo, q.responsable_tel, q.estado, q.fecha_venta, q.fecha_entrega, q.anticipo,
                        q.credito, q.venta_nota, q.motivo_perdida, q.despachada, q.creado_por,
                        COALESCE(q.tipo, 'cotizacion'), q.despacho_espera, q.despacho_fecha, q.solicitado_por,
                        COALESCE(q.prioridad, 'media')
                 FROM ventas_cotizaciones q WHERE q.id = %s""", (cot_id,))
    r = c.fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Cotización no encontrada")
    campos = ["id", "numero", "cliente_id", "fecha", "destino", "forma_pago", "tiempo_entrega", "garantia", "vigencia",
              "condiciones_flete", "valor_transporte", "nota", "observaciones", "responsable", "cargo", "responsable_correo",
              "responsable_tel", "estado", "fecha_venta", "fecha_entrega", "anticipo", "credito", "venta_nota",
              "motivo_perdida", "despachada", "creado_por", "tipo", "despacho_espera", "despacho_fecha", "solicitado_por", "prioridad"]
    q = dict(zip(campos, r))
    for k in campos:
        if q[k] is None and k not in ("cliente_id", "fecha_venta", "fecha_entrega", "anticipo", "despachada", "despacho_fecha"):
            q[k] = ""
    q["cliente"] = None
    if q["cliente_id"]:
        c.execute("SELECT id, nombre, nit, direccion, telefono, municipio, departamento, correo FROM ventas_clientes WHERE id = %s",
                  (q["cliente_id"],))
        x = c.fetchone()
        if x:
            q["cliente"] = dict(zip(["id", "nombre", "nit", "direccion", "telefono", "municipio", "departamento", "correo"],
                                    [v or "" if i else v for i, v in enumerate(x)]))
    q["lineas"] = _estado_lineas(c, cot_id)
    q["totales"] = totales(q["lineas"], q["valor_transporte"] or 0)
    c.execute("""SELECT espera, fecha, nota, usuario, creado FROM ventas_despacho_log WHERE cotizacion_id = %s ORDER BY id DESC""",
              (cot_id,))
    q["despacho_log"] = [{"espera": r[0] or "", "fecha": r[1].strftime("%d/%m/%Y") if r[1] else "", "nota": r[2] or "",
                          "usuario": r[3] or "", "cuando": r[4].strftime("%d/%m/%Y %H:%M")} for r in c.fetchall()]
    # Corregir un pedido o venta confirmado: solo mientras producción no haya creado ninguna orden y no se haya despachado
    q["en_correccion"] = q["estado"] == "abierta" and any(h["espera"] == CORRECCION for h in q["despacho_log"])
    return q


def _resumen_produccion(lineas):
    prods = [l for l in lineas if l["produccion"] != "sin_produccion"]
    if not prods:
        return "sin_produccion"
    if all(l["produccion"] == "lista" for l in prods):
        return "lista"
    if any(l["produccion"] == "programar" for l in prods):
        return "programar"
    return "produccion"


# ===================== Lista =====================

GRUPOS = ("pedidos", "abiertas", "ventas", "despachadas", "perdidas")


def _todas(c):
    """Todas las cotizaciones y pedidos (las últimas 500) con su grupo: pedidos por confirmar, cotizaciones abiertas, ventas…"""
    c.execute("""SELECT q.id, q.numero, q.fecha, q.estado, cl.nombre, cl.municipio, q.fecha_entrega, q.despachada, q.valor_transporte,
                        COALESCE(q.tipo, 'cotizacion'), q.despacho_espera, q.despacho_fecha, q.solicitado_por, q.creado_por,
                        COALESCE(q.prioridad, 'media')
                 FROM ventas_cotizaciones q LEFT JOIN ventas_clientes cl ON cl.id = q.cliente_id ORDER BY q.numero DESC LIMIT 500""")
    todas = []
    for r in c.fetchall():
        lineas = _estado_lineas(c, r[0])
        t = totales(lineas, r[8] or 0)
        prod = _resumen_produccion(lineas) if r[3] == "venta" else ""
        grupo = (("pedidos" if r[9] == "pedido" else "abiertas") if r[3] == "abierta" else "perdidas" if r[3] == "perdida" else
                 "despachadas" if r[7] else "ventas")
        todas.append({"id": r[0], "numero": r[1], "fecha": r[2].strftime("%d/%m/%Y"), "estado": r[3], "cliente": r[4] or "(sin cliente)",
                      "municipio": r[5] or "", "entrega": r[6].strftime("%d/%m/%Y") if r[6] else "",
                      "atrasada": bool(r[6] and r[6] < date.today() and not r[7] and r[3] == "venta"),
                      "despachada": r[7].strftime("%d/%m/%Y") if r[7] else "", "total": t["total"], "produccion": prod,
                      "maquinas": sum(l["cantidad"] for l in lineas if l["maquina_id"]), "grupo": grupo,
                      "tipo": r[9], "espera": r[10] or "", "despacho_fecha": r[11].strftime("%d/%m/%Y") if r[11] else "",
                      "despacho_atrasado": bool(r[11] and r[11] < date.today() and not r[7] and r[3] == "venta"),
                      "solicitado_por": r[12] or "", "creado_por": _nombre_corto(r[13]), "lineas": lineas, "prioridad": r[14],
                      "resumen": ", ".join(f"{l['cantidad']} {l['referencia'] or l['descripcion'][:25]}" for l in lineas[:4])})
    return todas


def _nombre_corto(usuario) -> str:
    """«lina.ventas» → «Lina»."""
    return (str(usuario or "").split(".")[0].split(" ")[0] or "").capitalize()


def _resumen(todas):
    cuenta = {g: sum(1 for x in todas if x["grupo"] == g) for g in GRUPOS}
    return {"cuenta": cuenta,
            "valor_abiertas": sum((x["total"] for x in todas if x["grupo"] == "abiertas"), Decimal(0)),
            "valor_ventas": sum((x["total"] for x in todas if x["grupo"] == "ventas"), Decimal(0)),
            "por_programar": sum(1 for x in todas if x["grupo"] == "ventas" and x["produccion"] == "programar"),
            "en_produccion": sum(1 for x in todas if x["grupo"] == "ventas" and x["produccion"] == "produccion"),
            "listas": sum(1 for x in todas if x["grupo"] == "ventas" and x["produccion"] == "lista"),
            "despachos_atrasados": sum(1 for x in todas if x["despacho_atrasado"]),
            "por_recoger": sum(1 for x in todas if x["grupo"] == "ventas" and x["produccion"] == "lista" and x["espera"] == RECOGIDA),
            "recogida": RECOGIDA}


@router.get("/ventas", response_class=HTMLResponse)
def inicio_ventas(request: Request):
    """Inicio de ventas: lo que se puede hacer, en tarjetas grandes, y lo que está pendiente."""
    _permitido(request)
    conn, c = _conn()
    todas = _todas(c)
    puede = _puede_pasar(c, request)
    conn.close()
    return _plantilla(request, "ventas_inicio.html", {**_resumen(todas), "pestana": "inicio", "puede_pasar": puede,
                                                      "nombre": _nombre_corto(request.session.get("username"))})


@router.get("/ventas/por_cliente", response_class=HTMLResponse)
def ventas_por_cliente(request: Request, buscar: str = ""):
    """Para Paula y Lina: las ventas sin despachar agrupadas por cliente, con cómo va cada máquina en producción."""
    _permitido(request)
    conn, c = _conn()
    todas = [x for x in _todas(c) if x["grupo"] == "ventas"]
    conn.close()
    b = limpiar(buscar) if buscar.strip() else ""
    clientes = {}
    for x in sorted(todas, key=lambda x: x["numero"]):
        if b and b not in limpiar(x["cliente"]) and b not in limpiar(x["municipio"]):
            continue
        g = clientes.setdefault(x["cliente"], {"nombre": x["cliente"], "municipio": x["municipio"], "ventas": [],
                                              "maquinas": 0, "listas": 0, "atrasada": False})
        g["ventas"].append(x)
        for l in x["lineas"]:
            if l["produccion"] != "sin_produccion":
                g["maquinas"] += l["cantidad"]
                g["listas"] += l["cantidad"] if l["produccion"] == "lista" else 0
        g["atrasada"] = g["atrasada"] or x["atrasada"]
    lista = sorted(clientes.values(), key=lambda g: (not g["atrasada"], g["nombre"].lower()))
    return _plantilla(request, "ventas_por_cliente.html", {
        "clientes": lista, "buscar": buscar, "pestana": "cotizaciones", "prioridades": PRIORIDADES,
        "sin_tabs": request.session.get("role") != "ventas", "recogida": RECOGIDA})


@router.get("/ventas/cotizaciones", response_class=HTMLResponse)
def ver_ventas(request: Request, ver: str = ""):
    _permitido(request)
    conn, c = _conn()
    todas = _todas(c)
    conn.close()
    resumen = _resumen(todas)
    if ver not in GRUPOS:
        ver = "pedidos" if resumen["cuenta"]["pedidos"] else "abiertas"
    return _plantilla(request, "ventas_lista.html", {**resumen, "lista": [x for x in todas if x["grupo"] == ver], "ver": ver,
                                                     "pestana": "cotizaciones"})


# ===================== Cotización =====================

# Al corregir un pedido o venta ya confirmado vuelve a borrador; queda en el historial con el motivo
CORRECCION = "Corrección"
CAMBIO_CANTIDAD = "Cambio de cantidad"
# El cliente pasa a recoger a la planta y no ha dicho cuándo: lista en producción, pendiente de recogida
RECOGIDA = "Recoge el cliente en planta (sin fecha)"
ESPERAS_DESPACHO = ["Confirmación del cliente", RECOGIDA, "Abono o pago del cliente", "Transporte (carro)", "Producción",
                    "Cargador o accesorio", "Otro"]


@router.get("/ventas/cotizacion/{cot_id}", response_class=HTMLResponse)
def ver_cotizacion(request: Request, cot_id: str, tipo: str = "cotizacion"):
    _permitido(request)
    conn, c = _conn()
    if cot_id == "nueva":
        c.execute("SELECT COALESCE(MAX(numero), 194) + 1 FROM ventas_cotizaciones")
        q = {"id": None, "numero": c.fetchone()[0], "cliente_id": None, "cliente": None, "fecha": date.today(), "destino": "",
             "valor_transporte": 0, "nota": "", "observaciones": "", "solicitado_por": "", "estado": "abierta", "lineas": [],
             "tipo": "pedido" if tipo == "pedido" else "cotizacion",
             "totales": totales([], 0), **CONDICIONES, **RESPONSABLE}
    else:
        q = _cotizacion(c, int(cot_id))
    productos = _productos(c)
    clientes = _clientes(c)
    c.execute("""SELECT solicitado_por FROM ventas_cotizaciones WHERE solicitado_por IS NOT NULL
                 GROUP BY solicitado_por ORDER BY COUNT(*) DESC LIMIT 20""")
    solicitantes = [r[0] for r in c.fetchall()]
    a_json = lambda o: json.dumps(o, default=lambda v: float(v) if isinstance(v, Decimal) else str(v), ensure_ascii=False)  # noqa: E731
    contexto = {"q": q, "productos": productos, "clientes": clientes, "pestana": "cotizaciones", "puede_pasar": _puede_pasar(c, request),
                "entrega_sugerida": _dias_habiles(date.today(), 5), "esperas": ESPERAS_DESPACHO, "recogida": RECOGIDA, "solicitantes": solicitantes,
                "plazos": {n: _dias_habiles(date.today(), n).isoformat() for n in (5, 10, 15, 20)},
                "productos_json": a_json([{k: p[k] for k in ("id", "referencia", "categoria", "nombre", "variante", "precio_lista", "iva", "base", "maquina", "armado_opcional")}
                                          for p in productos]),
                "clientes_json": a_json(clientes),
                "lineas_json": a_json([{k: l[k] for k in ("producto_id", "descripcion", "cantidad", "valor_unitario", "iva", "armada")} for l in q["lineas"]])}
    conn.close()
    return _plantilla(request, "ventas_cotizacion.html", contexto)


def _dias_habiles(desde: date, n: int) -> date:
    d = desde
    while n:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


@router.post("/ventas/cotizacion")
async def guardar_cotizacion(request: Request):
    """Crea o actualiza la cotización con todas sus líneas (solo mientras está abierta)."""
    _permitido(request)
    d = await request.json()
    lineas = []
    for i, l in enumerate(d.get("lineas") or []):
        desc = re.sub(r"\s+", " ", (l.get("descripcion") or "")).strip()[:300]
        if not desc:
            continue
        cant = int(_num(l.get("cantidad"), "cantidad"))
        valor = _num(l.get("valor_unitario"), "valor unitario", positivo=False)
        iva = l.get("iva") if l.get("iva") in IVAS else "excluido"
        lineas.append((int(l["producto_id"]) if str(l.get("producto_id") or "").isdigit() else None, desc, cant, valor, iva, i,
                       bool(l.get("armada"))))
    if not lineas:
        raise HTTPException(status_code=400, detail="Agregue al menos una máquina o producto")
    cliente_id = int(d["cliente_id"]) if str(d.get("cliente_id") or "").isdigit() else None
    if not cliente_id:
        raise HTTPException(status_code=400, detail="Escoja el cliente (o créelo con «＋ Cliente nuevo»)")
    texto = lambda k, n=120: (str(d.get(k) or "")).strip()[:n] or None  # noqa: E731
    transporte = _num(d.get("valor_transporte") or 0, "transporte", positivo=False) if str(d.get("valor_transporte") or "").strip() else 0
    fecha = date.fromisoformat(d["fecha"]) if d.get("fecha") else date.today()
    valores = (cliente_id, fecha, texto("destino"), texto("forma_pago"), texto("tiempo_entrega"), texto("garantia"), texto("vigencia"),
               texto("condiciones_flete"), transporte, texto("nota", 500), texto("observaciones", 1000), texto("responsable"),
               texto("cargo"), texto("responsable_correo"), texto("responsable_tel"), texto("solicitado_por", 80))
    conn, c = _conn()
    if d.get("id"):
        cot_id = int(d["id"])
        c.execute("SELECT estado FROM ventas_cotizaciones WHERE id = %s", (cot_id,))
        f = c.fetchone()
        if not f:
            conn.close()
            raise HTTPException(status_code=404, detail="Cotización no encontrada")
        if f[0] != "abierta":
            conn.close()
            raise HTTPException(status_code=400, detail="Esta cotización ya es venta: no se puede cambiar")
        c.execute("""UPDATE ventas_cotizaciones SET cliente_id=%s, fecha=%s, destino=%s, forma_pago=%s, tiempo_entrega=%s, garantia=%s,
                     vigencia=%s, condiciones_flete=%s, valor_transporte=%s, nota=%s, observaciones=%s, responsable=%s, cargo=%s,
                     responsable_correo=%s, responsable_tel=%s, solicitado_por=%s WHERE id=%s""", valores + (cot_id,))
        c.execute("DELETE FROM ventas_lineas WHERE cotizacion_id = %s", (cot_id,))
    else:
        c.execute("SELECT COALESCE(MAX(numero), 194) + 1 FROM ventas_cotizaciones")
        numero = c.fetchone()[0]
        c.execute("""INSERT INTO ventas_cotizaciones (numero, cliente_id, fecha, destino, forma_pago, tiempo_entrega, garantia, vigencia,
                     condiciones_flete, valor_transporte, nota, observaciones, responsable, cargo, responsable_correo, responsable_tel,
                     solicitado_por, creado_por, tipo) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                  (numero,) + valores + (request.session.get("username"), "pedido" if d.get("tipo") == "pedido" else "cotizacion"))
        cot_id = c.fetchone()[0]
    for producto_id, desc, cant, valor, iva, pos, armada in lineas:
        c.execute("""INSERT INTO ventas_lineas (cotizacion_id, producto_id, descripcion, cantidad, valor_unitario, iva, posicion, armada)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", (cot_id, producto_id, desc, cant, valor, iva, pos, armada))
    conn.commit()
    if not d.get("id"):
        # Cotización o pedido nuevo: los demás de ventas (Lina) se enteran para revisarlo y pasarlo a venta
        usuario = request.session.get("username")
        c.execute("SELECT nombre FROM ventas_clientes WHERE id = %s", (cliente_id,))
        f = c.fetchone()
        tipo = "Pedido nuevo" if d.get("tipo") == "pedido" else "Cotización nueva"
        revisar = "" if _puede_pasar(c, request) else " para revisar y pasar a producción"
        avisar_roles(c, ["ventas"], f"📝 *{tipo}{revisar}* N.º {numero} · {f[0] if f else ''} · de {usuario}\n"
                     + "\n".join(f"{cant} × {desc[:60]}" for _, desc, cant, *_ in lineas[:8])
                     + f"\n{URL_APP}/ventas", excepto=usuario)
    conn.close()
    return {"ok": True, "id": cot_id}


@router.get("/ventas/cotizacion/{cot_id}/confirmar", response_class=HTMLResponse)
def pantalla_confirmar(request: Request, cot_id: int):
    """El cliente aceptó (o se confirma el pedido): fecha, prioridad y pago, en su propia pantalla."""
    _permitido(request)
    conn, c = _conn()
    q = _cotizacion(c, cot_id)
    puede = _puede_pasar(c, request)
    conn.close()
    if q["estado"] != "abierta" or not puede:
        return RedirectResponse(f"/ventas/cotizacion/{cot_id}", 303)
    return _plantilla(request, "ventas_confirmar.html", {
        "q": q, "pestana": "cotizaciones", "entrega_sugerida": _dias_habiles(date.today(), 5),
        "plazos": {n: _dias_habiles(date.today(), n).isoformat() for n in (5, 10, 15, 20)}})


@router.get("/ventas/cotizacion/{cot_id}/corregir", response_class=HTMLResponse)
def pantalla_corregir(request: Request, cot_id: int):
    _permitido(request)
    conn, c = _conn()
    q = _cotizacion(c, cot_id)
    conn.close()
    if q["estado"] != "venta" or q["despachada"]:
        return RedirectResponse(f"/ventas/cotizacion/{cot_id}", 303)
    return _plantilla(request, "ventas_corregir.html", {"q": q, "pestana": "cotizaciones"})


@router.post("/ventas/cotizacion/{cot_id}/venta")
async def pasar_a_venta(request: Request, cot_id: int):
    """El cliente aceptó: queda como venta con su entrega comprometida y le aparece a Paula para programarla."""
    _permitido(request)
    d = await request.json()
    try:
        entrega = date.fromisoformat(d.get("fecha_entrega") or "")
    except ValueError:
        raise HTTPException(status_code=400, detail="Escriba la fecha de entrega comprometida")
    anticipo = _num(d["anticipo"], "anticipo", positivo=False) if str(d.get("anticipo") or "").strip() else None
    prioridad = d.get("prioridad") if d.get("prioridad") in PRIORIDADES else "media"
    conn, c = _conn()
    if not _puede_pasar(c, request):
        conn.close()
        raise HTTPException(status_code=403, detail="Lina revisa el pedido y lo pasa a producción")
    q = _cotizacion(c, cot_id)
    if q["estado"] != "abierta":
        conn.close()
        raise HTTPException(status_code=400, detail="Esta cotización ya no está abierta")
    c.execute("""UPDATE ventas_cotizaciones SET estado='venta', fecha_venta=CURRENT_DATE, fecha_entrega=%s, anticipo=%s, credito=%s,
                 venta_nota=%s, forma_pago=COALESCE(NULLIF(%s, ''), forma_pago), prioridad=%s WHERE id=%s""",
              (entrega, anticipo, bool(d.get("credito")), (d.get("venta_nota") or "").strip()[:300] or None,
               (d.get("forma_pago") or "").strip()[:120], prioridad, cot_id))
    conn.commit()
    maquinas = [f"{l['cantidad']} × {l['descripcion'][:60]}" for l in q["lineas"] if l["maquina_id"]]
    if maquinas:
        cliente = q["cliente"]["nombre"] if q["cliente"] else ""
        origen = "pedido" if q["tipo"] == "pedido" else "cotización"
        titulo = "Venta corregida para programar" if q["en_correccion"] else "Nueva venta para programar"
        avisar_roles(c, ["admin", "ventas"], f"🧾 *{titulo}* · {origen} {q['numero']} · {cliente}\n"
                     + "\n".join(maquinas) + f"\nLista en planta para: {entrega.strftime('%d/%m/%Y')}"
                     + f"\nPrioridad: {PRIORIDADES[prioridad]}\n{URL_APP}/panel",
                     excepto=request.session.get("username"))
    conn.close()
    return {"ok": True}


@router.post("/ventas/cotizacion/{cot_id}/prioridad")
async def cambiar_prioridad(request: Request, cot_id: int):
    """Ventas cambia la prioridad de una venta ya confirmada (producción la ve en su panel)."""
    _permitido(request)
    d = await request.json()
    if d.get("prioridad") not in PRIORIDADES:
        raise HTTPException(status_code=400, detail="Escoja alta, media o baja")
    conn, c = _conn()
    c.execute("UPDATE ventas_cotizaciones SET prioridad=%s WHERE id=%s AND estado='venta'", (d["prioridad"], cot_id))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/ventas/cotizacion/{cot_id}/estado")
async def cambiar_estado(request: Request, cot_id: int):
    """Perdida (con motivo), reabrir una perdida, o marcar la venta como despachada."""
    _permitido(request)
    d = await request.json()
    accion = d.get("accion")
    conn, c = _conn()
    q = _cotizacion(c, cot_id)
    if accion == "perdida" and q["estado"] == "abierta":
        c.execute("UPDATE ventas_cotizaciones SET estado='perdida', motivo_perdida=%s WHERE id=%s",
                  ((d.get("motivo") or "").strip()[:300] or None, cot_id))
    elif accion == "reabrir" and q["estado"] == "perdida":
        c.execute("UPDATE ventas_cotizaciones SET estado='abierta', motivo_perdida=NULL WHERE id=%s", (cot_id,))
    elif accion == "despachada" and q["estado"] == "venta":
        c.execute("UPDATE ventas_cotizaciones SET despachada=CURRENT_DATE, despacho_espera=NULL WHERE id=%s", (cot_id,))
        c.execute("INSERT INTO ventas_despacho_log (cotizacion_id, espera, fecha, nota, usuario) VALUES (%s, 'Despachada', CURRENT_DATE, %s, %s)",
                  (cot_id, (d.get("nota") or "").strip()[:300] or None, request.session.get("username")))
    elif accion == "despacho" and q["estado"] == "venta" and not q["despachada"]:
        # Qué se espera para despachar y la fecha acordada; si se corre la fecha, queda el motivo en el historial
        espera = d.get("espera") if d.get("espera") in ESPERAS_DESPACHO else None
        try:
            fecha = date.fromisoformat(d["fecha"]) if d.get("fecha") else None
        except ValueError:
            conn.close()
            raise HTTPException(status_code=400, detail="La fecha de despacho no es válida")
        nota = (d.get("nota") or "").strip()[:300] or None
        if q["despacho_fecha"] and fecha != q["despacho_fecha"] and not espera:
            conn.close()
            raise HTTPException(status_code=400, detail="Si cambia la fecha de despacho, escoja el motivo")
        c.execute("UPDATE ventas_cotizaciones SET despacho_espera=%s, despacho_fecha=%s WHERE id=%s", (espera, fecha, cot_id))
        c.execute("INSERT INTO ventas_despacho_log (cotizacion_id, espera, fecha, nota, usuario) VALUES (%s,%s,%s,%s,%s)",
                  (cot_id, espera, fecha, nota, request.session.get("username")))
    elif accion == "corregir" and q["estado"] == "venta" and not q["despachada"]:
        if any(l["orden_id"] for l in q["lineas"]):
            conn.close()
            raise HTTPException(status_code=400, detail="Producción ya creó la orden de este pedido: para cambiarlo hable con Paula")
        motivo = (d.get("motivo") or "").strip()[:300]
        if not motivo:
            conn.close()
            raise HTTPException(status_code=400, detail="Escriba qué hay que corregir")
        c.execute("UPDATE ventas_cotizaciones SET estado='abierta' WHERE id=%s", (cot_id,))
        c.execute("INSERT INTO ventas_despacho_log (cotizacion_id, espera, nota, usuario) VALUES (%s,%s,%s,%s)",
                  (cot_id, CORRECCION, motivo, request.session.get("username")))
    elif accion == "pedir_cantidad" and q["estado"] == "venta" and not q["despachada"]:
        # La línea ya está en producción: no se cambia directo, se le pide a producción y ella lo acepta
        linea = next((l for l in q["lineas"] if str(l["id"]) == str(d.get("linea_id"))), None)
        try:
            cantidad = int(d.get("cantidad"))
        except (TypeError, ValueError):
            cantidad = 0
        motivo = (d.get("motivo") or "").strip()[:300]
        if not linea or not linea["orden_id"]:
            conn.close()
            raise HTTPException(status_code=400, detail="Esa línea no está en producción: corrija el pedido normalmente")
        if cantidad < 1 or cantidad > 999:
            conn.close()
            raise HTTPException(status_code=400, detail="Escriba la cantidad nueva")
        if cantidad == linea["cantidad"]:
            conn.close()
            raise HTTPException(status_code=400, detail="Es la misma cantidad que ya tiene")
        usuario = request.session.get("username")
        c.execute("UPDATE ventas_lineas SET cambio_cantidad=%s, cambio_motivo=%s, cambio_por=%s WHERE id=%s",
                  (cantidad, motivo or None, usuario, linea["id"]))
        c.execute("INSERT INTO ventas_despacho_log (cotizacion_id, espera, nota, usuario) VALUES (%s,%s,%s,%s)",
                  (cot_id, CAMBIO_CANTIDAD, f"Pide cambiar {linea['descripcion'][:60]} de {linea['cantidad']} a {cantidad}"
                   + (f" · {motivo}" if motivo else ""), usuario))
        cliente = q["cliente"]["nombre"] if q["cliente"] else ""
        _aviso_aparte(c, ["jefe_produccion"], f"✏️ *Cambio de cantidad* · {'pedido' if q['tipo'] == 'pedido' else 'venta'} {q['numero']} · {cliente}\n"
                     f"{linea['descripcion'][:60]}: de {linea['cantidad']} a {cantidad}" + (f" ({motivo})" if motivo else "")
                     + f"\nOrden {linea['orden_id']}: acéptelo o recházelo en {URL_APP}/panel/orden/{linea['orden_id']}", excepto=usuario)
    elif accion == "cancelar_cantidad" and q["estado"] == "venta":
        c.execute("UPDATE ventas_lineas SET cambio_cantidad=NULL, cambio_motivo=NULL, cambio_por=NULL WHERE cotizacion_id=%s AND id=%s",
                  (cot_id, d.get("linea_id")))
    elif accion == "solicitado":
        # Se puede anotar o corregir en cualquier momento (p. ej. quién pide la factura después de la venta)
        c.execute("UPDATE ventas_cotizaciones SET solicitado_por=%s WHERE id=%s",
                  ((d.get("solicitado_por") or "").strip()[:80] or None, cot_id))
    elif accion == "copiar":
        c.execute("SELECT COALESCE(MAX(numero), 194) + 1 FROM ventas_cotizaciones")
        numero = c.fetchone()[0]
        c.execute("""INSERT INTO ventas_cotizaciones (numero, cliente_id, destino, forma_pago, tiempo_entrega, garantia, vigencia,
                     condiciones_flete, valor_transporte, nota, observaciones, responsable, cargo, responsable_correo, responsable_tel, creado_por)
                     SELECT %s, cliente_id, destino, forma_pago, tiempo_entrega, garantia, vigencia, condiciones_flete, valor_transporte,
                            nota, observaciones, responsable, cargo, responsable_correo, responsable_tel, %s
                     FROM ventas_cotizaciones WHERE id = %s RETURNING id""", (numero, request.session.get("username"), cot_id))
        nuevo = c.fetchone()[0]
        c.execute("""INSERT INTO ventas_lineas (cotizacion_id, producto_id, descripcion, cantidad, valor_unitario, iva, posicion, armada)
                     SELECT %s, producto_id, descripcion, cantidad, valor_unitario, iva, posicion, armada FROM ventas_lineas
                     WHERE cotizacion_id = %s""",
                  (nuevo, cot_id))
        conn.commit()
        conn.close()
        return {"ok": True, "id": nuevo}
    else:
        conn.close()
        raise HTTPException(status_code=400, detail="No se puede hacer eso con esta cotización")
    conn.commit()
    conn.close()
    return {"ok": True, "id": cot_id}


def _firma_cotizacion(cot_id: int) -> str:
    """Firma para abrir la hoja de una cotización fuera de la app (en Chrome) sin iniciar sesión."""
    import hashlib
    import hmac
    import os
    clave = (os.getenv("SECRET_KEY") or "sin-clave").encode()
    return hmac.new(clave, f"cotizacion:{cot_id}".encode(), hashlib.sha256).hexdigest()[:32]


@router.get("/cotizacion_pdf/{cot_id}", response_class=HTMLResponse)
def cotizacion_publica(request: Request, cot_id: int, t: str = ""):
    """La misma hoja de impresión, abierta en Chrome desde la app con un enlace firmado (solo esa cotización)."""
    import hmac
    if not hmac.compare_digest(t, _firma_cotizacion(cot_id)):
        raise HTTPException(status_code=404, detail="Enlace no válido")
    return _hoja_cotizacion(request, cot_id, None)


@router.get("/ventas/cotizacion/{cot_id}/imprimir", response_class=HTMLResponse)
def imprimir_cotizacion(request: Request, cot_id: int):
    _permitido(request)
    # http:// para que la app lo abra afuera, en Chrome (Railway lo pasa a https)
    externo = str(request.base_url).replace("https://", "http://").rstrip("/") + f"/cotizacion_pdf/{cot_id}?t={_firma_cotizacion(cot_id)}"
    return _hoja_cotizacion(request, cot_id, externo)


def _hoja_cotizacion(request: Request, cot_id: int, enlace_externo):
    conn, c = _conn()
    q = _cotizacion(c, cot_id)
    conn.close()
    meses = ["ENERO", "FEBRERO", "MARZO", "ABRIL", "MAYO", "JUNIO", "JULIO", "AGOSTO", "SEPTIEMBRE", "OCTUBRE", "NOVIEMBRE", "DICIEMBRE"]
    fecha = f"{q['fecha'].day} DE {meses[q['fecha'].month - 1]} DE {q['fecha'].year}"
    return _plantilla(request, "ventas_imprimir.html", {"q": q, "empresa": EMPRESA, "fecha_larga": fecha, "enlace_externo": enlace_externo})


# ===================== Remisiones =====================

DESPACHA = {"despacha": "LINA RENDON", "despacha_cel": "323-575-6486"}
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def _remisiones(c, cot_id):
    c.execute("""SELECT id, fecha, lineas, conductor, placa FROM ventas_remisiones WHERE cotizacion_id = %s ORDER BY id DESC""", (cot_id,))
    return [{"id": r[0], "fecha": r[1].strftime("%d/%m/%Y"), "lineas": r[2] or [], "conductor": r[3] or "", "placa": r[4] or ""}
            for r in c.fetchall()]


@router.get("/ventas/cotizacion/{cot_id}/remision", response_class=HTMLResponse)
def nueva_remision(request: Request, cot_id: int, copiar: int = 0):
    """Formulario de la remisión de una venta: se llena con el cliente y las máquinas, y se corrige lo que salga distinto."""
    _permitido(request)
    conn, c = _conn()
    q = _cotizacion(c, cot_id)
    hechas = _remisiones(c, cot_id)
    base = None
    if copiar:
        c.execute("""SELECT cliente, ciudad, lineas, conductor, conductor_cc, placa, conductor_cel, despacha, despacha_cel
                     FROM ventas_remisiones WHERE id = %s AND cotizacion_id = %s""", (copiar, cot_id))
        r = c.fetchone()
        if r:
            base = dict(zip(("cliente", "ciudad", "lineas", "conductor", "conductor_cc", "placa", "conductor_cel", "despacha", "despacha_cel"), r))
    conn.close()
    cl = q.get("cliente") or {}
    ciudad = ", ".join(x for x in ((cl.get("municipio") or "").strip().title(), (cl.get("departamento") or "").strip().title()) if x)
    rem = base or {"cliente": cl.get("nombre") or "", "ciudad": ciudad,
                   "lineas": [{"descripcion": l["descripcion"], "cantidad": l["cantidad"]} for l in q["lineas"]],
                   "conductor": "", "conductor_cc": "", "placa": "", "conductor_cel": "", **DESPACHA}
    return _plantilla(request, "ventas_remision.html", {"q": q, "rem": rem, "hechas": hechas, "hoy": date.today().isoformat()})


@router.post("/ventas/cotizacion/{cot_id}/remision")
async def guardar_remision(request: Request, cot_id: int):
    _permitido(request)
    d = await request.json()
    t = lambda k, n=80: (str(d.get(k) or "")).strip()[:n]  # noqa: E731
    lineas = []
    for l in d.get("lineas") or []:
        desc = str(l.get("descripcion") or "").strip()[:200]
        try:
            cant = Decimal(str(l.get("cantidad") or "0").replace(",", "."))
        except Exception:  # noqa: BLE001
            cant = Decimal(0)
        if desc and cant > 0:
            lineas.append({"descripcion": desc, "cantidad": int(cant) if cant == int(cant) else float(cant)})
    if not lineas:
        raise HTTPException(status_code=400, detail="Escriba al menos una máquina con su cantidad")
    if not t("cliente", 150):
        raise HTTPException(status_code=400, detail="Escriba el cliente")
    try:
        fecha = date.fromisoformat(t("fecha", 10)) if t("fecha", 10) else date.today()
    except ValueError:
        raise HTTPException(status_code=400, detail="La fecha no es válida")
    conn, c = _conn()
    c.execute("SELECT 1 FROM ventas_cotizaciones WHERE id = %s", (cot_id,))
    if not c.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Venta no encontrada")
    c.execute("""INSERT INTO ventas_remisiones (cotizacion_id, fecha, cliente, ciudad, lineas, conductor, conductor_cc, placa, conductor_cel,
                 despacha, despacha_cel, creado_por) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
              (cot_id, fecha, t("cliente", 150), t("ciudad", 120), json.dumps(lineas, ensure_ascii=False), t("conductor"), t("conductor_cc", 30),
               t("placa", 20).upper(), t("conductor_cel", 30), t("despacha") or DESPACHA["despacha"], t("despacha_cel", 30),
               request.session.get("username")))
    rid = c.fetchone()[0]
    conn.commit()
    conn.close()
    return {"ok": True, "id": rid}


def _firma_remision(rid: int) -> str:
    import hashlib
    import hmac
    import os
    clave = (os.getenv("SECRET_KEY") or "sin-clave").encode()
    return hmac.new(clave, f"remision:{rid}".encode(), hashlib.sha256).hexdigest()[:32]


@router.get("/remision_pdf/{rid}", response_class=HTMLResponse)
def remision_publica(request: Request, rid: int, t: str = ""):
    """La hoja de la remisión abierta en Chrome desde la app (la vista de la app no imprime)."""
    import hmac
    if not hmac.compare_digest(t, _firma_remision(rid)):
        raise HTTPException(status_code=404, detail="Enlace no válido")
    return _hoja_remision(request, rid, None)


@router.get("/ventas/remision/{rid}/imprimir", response_class=HTMLResponse)
def imprimir_remision(request: Request, rid: int):
    _permitido(request)
    externo = str(request.base_url).replace("https://", "http://").rstrip("/") + f"/remision_pdf/{rid}?t={_firma_remision(rid)}"
    return _hoja_remision(request, rid, externo)


def _hoja_remision(request: Request, rid: int, enlace_externo):
    conn, c = _conn()
    c.execute("""SELECT fecha, cliente, ciudad, lineas, conductor, conductor_cc, placa, conductor_cel, despacha, despacha_cel, cotizacion_id
                 FROM ventas_remisiones WHERE id = %s""", (rid,))
    r = c.fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="Remisión no encontrada")
    rem = dict(zip(("fecha", "cliente", "ciudad", "lineas", "conductor", "conductor_cc", "placa", "conductor_cel", "despacha",
                    "despacha_cel", "cotizacion_id"), r))
    f = rem["fecha"]
    rem["fecha_larga"] = f"Dosquebradas, {f.day:02d} de {MESES[f.month - 1]} de {f.year}"
    return request.app.state.templates.TemplateResponse(request=request, name="ventas_remision_imprimir.html",
                                                        context={"request": request, "rem": rem, "enlace_externo": enlace_externo})


# ===================== Producción =====================

def prioridad_ordenes(cursor):
    """Prioridad de la venta de cada orden de producción que salió de una venta: {orden_id: 'alta'|'media'|'baja'}."""
    try:
        asegurar_schema_ventas(cursor)
        cursor.execute("""SELECT l.orden_id, MIN(CASE COALESCE(q.prioridad, 'media') WHEN 'alta' THEN 0 WHEN 'media' THEN 1 ELSE 2 END)
                          FROM ventas_lineas l JOIN ventas_cotizaciones q ON q.id = l.cotizacion_id
                          WHERE l.orden_id IS NOT NULL GROUP BY l.orden_id""")
        return {r[0]: ("alta", "media", "baja")[r[1]] for r in cursor.fetchall()}
    except Exception as e:  # noqa: BLE001 — el panel de producción nunca debe caerse por ventas
        print("Prioridad de órdenes:", e)
        cursor.connection.rollback()
        return {}


def ventas_por_programar(cursor):
    """Para el panel de Paula: líneas de ventas confirmadas con máquina y sin orden todavía."""
    try:
        asegurar_schema_ventas(cursor)
        cursor.execute("""
            SELECT l.id, q.id, q.numero, cl.nombre, cl.municipio, l.cantidad, l.descripcion, p.maquina_id, m.nombre, q.fecha_entrega,
                   COALESCE(q.prioridad, 'media')
            FROM ventas_lineas l JOIN ventas_cotizaciones q ON q.id = l.cotizacion_id
            JOIN ventas_productos p ON p.id = l.producto_id JOIN maquinas m ON m.id = p.maquina_id
            LEFT JOIN ventas_clientes cl ON cl.id = q.cliente_id
            WHERE q.estado = 'venta' AND q.despachada IS NULL AND l.orden_id IS NULL
              AND (NOT COALESCE(p.armado_opcional, FALSE) OR COALESCE(l.armada, FALSE))
            ORDER BY CASE COALESCE(q.prioridad, 'media') WHEN 'alta' THEN 0 WHEN 'media' THEN 1 ELSE 2 END,
                     q.fecha_entrega NULLS LAST, q.numero""")
        return [{"linea_id": r[0], "cot_id": r[1], "numero": r[2], "cliente": r[3] or "", "municipio": r[4] or "", "cantidad": r[5],
                 "descripcion": r[6], "maquina_id": r[7], "maquina": r[8],
                 "entrega": r[9].strftime("%d/%m/%Y") if r[9] else "",
                 "atrasada": bool(r[9] and r[9] < date.today()), "prioridad": r[10]} for r in cursor.fetchall()]
    except Exception as e:  # noqa: BLE001 — el panel de producción nunca debe caerse por ventas
        print("Ventas por programar:", e)
        cursor.connection.rollback()
        return []


@router.post("/ventas/linea/{linea_id}/orden")
def crear_orden_de_venta(request: Request, linea_id: int):
    """Paula: vuelve una línea de venta en orden de producción (con la nota de la venta y el cliente)."""
    if request.session.get("role") not in ("admin", "jefe_produccion"):
        raise HTTPException(status_code=403, detail="Solo producción puede crear órdenes")
    conn, c = _conn()
    c.execute("""SELECT l.orden_id, l.cantidad, CASE WHEN NOT COALESCE(p.armado_opcional, FALSE) OR COALESCE(l.armada, FALSE)
                        THEN p.maquina_id END, q.numero, cl.nombre FROM ventas_lineas l
                 JOIN ventas_cotizaciones q ON q.id = l.cotizacion_id JOIN ventas_productos p ON p.id = l.producto_id
                 LEFT JOIN ventas_clientes cl ON cl.id = q.cliente_id WHERE l.id = %s AND q.estado = 'venta'""", (linea_id,))
    f = c.fetchone()
    if not f or not f[2]:
        conn.close()
        raise HTTPException(status_code=400, detail="Esa venta no tiene un producto de producción")
    if f[0]:
        conn.close()
        return {"ok": True, "orden_id": f[0]}
    orden_id = crear_orden(c, f[2], f[1], f"Venta {f[3]} · {f[4] or ''}"[:80], para_stock=False)
    c.execute("UPDATE ventas_lineas SET orden_id = %s WHERE id = %s", (orden_id, linea_id))
    conn.commit()
    conn.close()
    return {"ok": True, "orden_id": orden_id}


def _aviso_aparte(cursor, roles, mensaje, **kw):
    """Aviso que nunca deshace lo guardado: si la consulta del aviso falla, solo se vuelve al punto de antes."""
    cursor.execute("SAVEPOINT aviso_cambio")
    avisar_roles(cursor, roles, mensaje, **kw)
    try:
        cursor.execute("RELEASE SAVEPOINT aviso_cambio")
    except Exception:  # noqa: BLE001 — la transacción quedó abortada por el aviso: se vuelve al savepoint
        cursor.execute("ROLLBACK TO SAVEPOINT aviso_cambio")


def resolver_cambio_cantidad(cursor, orden_id: int, aceptar: bool, usuario: str):
    """Producción acepta o rechaza el cambio de cantidad que pidió ventas. Al aceptar cambian la venta y la orden:
    las actividades pasan al total nuevo; si la orden ya estaba cerrada sigue cerrada (lo nuevo ya está hecho)."""
    asegurar_schema_ventas(cursor)
    cursor.execute("""SELECT l.id, l.cotizacion_id, l.cantidad, l.cambio_cantidad, l.cambio_por, l.descripcion, o.estado, q.numero
                      FROM ventas_lineas l JOIN ordenes o ON o.id = l.orden_id JOIN ventas_cotizaciones q ON q.id = l.cotizacion_id
                      WHERE l.orden_id = %s AND l.cambio_cantidad IS NOT NULL""", (orden_id,))
    f = cursor.fetchone()
    if not f:
        return None
    linea_id, cot_id, antes, nueva, quien, descripcion, estado, numero = f
    cursor.execute("UPDATE ventas_lineas SET cambio_cantidad=NULL, cambio_motivo=NULL, cambio_por=NULL WHERE id=%s", (linea_id,))
    if aceptar:
        cursor.execute("UPDATE ventas_lineas SET cantidad=%s WHERE id=%s", (nueva, linea_id))
        cursor.execute("UPDATE ordenes SET cantidad=%s WHERE id=%s", (nueva, orden_id))
        if estado == "CERRADA":
            cursor.execute("UPDATE orden_actividades SET cantidad_total=%s, cantidad_realizada=%s WHERE orden_id=%s", (nueva, nueva, orden_id))
        else:
            cursor.execute("""UPDATE orden_actividades SET cantidad_total=%s, cantidad_realizada=LEAST(cantidad_realizada, %s)
                              WHERE orden_id=%s""", (nueva, nueva, orden_id))
            from database import recalcular_porcentaje_orden
            recalcular_porcentaje_orden(cursor, orden_id)
    nota = f"{descripcion[:60]}: de {antes} a {nueva} · {'aceptado' if aceptar else 'rechazado'} por producción"
    cursor.execute("INSERT INTO ventas_despacho_log (cotizacion_id, espera, nota, usuario) VALUES (%s,%s,%s,%s)",
                   (cot_id, CAMBIO_CANTIDAD, nota, usuario))
    _aviso_aparte(cursor, [], f"{'✅' if aceptar else '✖️'} *Cambio de cantidad {'aceptado' if aceptar else 'rechazado'}* · venta {numero}\n{nota}\n"
                 f"{URL_APP}/ventas/cotizacion/{cot_id}", usuarios=[quien] if quien else [], excepto=usuario)
    return {"antes": antes, "nueva": nueva}


def avisar_orden_cerrada(cursor, orden_id: int):
    """Al cerrar una orden de una venta: si ya quedó lista toda la venta, se le avisa a ventas para el despacho."""
    try:
        asegurar_schema_ventas(cursor)
        cursor.execute("SELECT cotizacion_id FROM ventas_lineas WHERE orden_id = %s", (orden_id,))
        f = cursor.fetchone()
        if not f:
            return
        q = _cotizacion(cursor, f[0])
        if _resumen_produccion(q["lineas"]) != "lista":
            return
        cliente = q["cliente"]["nombre"] if q["cliente"] else ""
        lugar = q["cliente"]["municipio"] if q["cliente"] else ""
        avisar_roles(cursor, ["ventas", "seguimiento"], f"✅ *Máquinas listas para despacho* · venta {q['numero']} · {cliente} ({lugar})\n"
                     + "\n".join(f"{l['cantidad']} × {l['descripcion'][:60]}" for l in q["lineas"] if l["maquina_id"])
                     + f"\n{URL_APP}/ventas/cotizacion/{q['id']}")
    except Exception as e:  # noqa: BLE001
        print("Aviso de venta lista:", e)


# ===================== Proyección =====================

@router.get("/ventas/proyeccion", response_class=HTMLResponse)
def ver_proyeccion(request: Request):
    """Lo que viene: ventas confirmadas sin terminar + cotizaciones abiertas × cierre habitual, por máquina, y los
    materiales que eso pide según las recetas contra lo que hay en el almacén."""
    _permitido(request)
    conn, c = _conn()
    c.execute("""SELECT p.maquina_id, m.nombre, q.estado, SUM(l.cantidad)
                 FROM ventas_lineas l JOIN ventas_cotizaciones q ON q.id = l.cotizacion_id
                 JOIN ventas_productos p ON p.id = l.producto_id JOIN maquinas m ON m.id = p.maquina_id
                 LEFT JOIN ordenes o ON o.id = l.orden_id
                 WHERE (NOT COALESCE(p.armado_opcional, FALSE) OR COALESCE(l.armada, FALSE)) AND ((q.estado = 'abierta' AND q.fecha > CURRENT_DATE - 90)
                    OR (q.estado = 'venta' AND q.despachada IS NULL AND COALESCE(o.estado, '') <> 'CERRADA'))
                 GROUP BY p.maquina_id, m.nombre, q.estado""")
    por_maquina = {}
    for mid, nombre, estado, cant in c.fetchall():
        x = por_maquina.setdefault(mid, {"maquina_id": mid, "maquina": nombre, "vendidas": 0, "cotizadas": 0})
        x["vendidas" if estado == "venta" else "cotizadas"] += cant
    for x in por_maquina.values():
        x["probables"] = (Decimal(x["cotizadas"]) * CIERRE_HABITUAL).quantize(Decimal("1"), ROUND_HALF_UP)
        x["total"] = x["vendidas"] + x["probables"]
    maquinas = sorted(por_maquina.values(), key=lambda x: -x["total"])
    # Materiales: receta × máquinas por fabricar, contra el stock
    necesidad = {}
    for x in maquinas:
        c.execute("""SELECT l.material_id, i.codigo, i.nombre, i.unidad, i.stock, SUM(l.cantidad) FROM recetas_lineas l
                     JOIN inv_materiales i ON i.id = l.material_id
                     WHERE l.maquina_id = %s AND NOT COALESCE(l.tercerizado, FALSE) GROUP BY l.material_id, i.codigo, i.nombre, i.unidad, i.stock""",
                  (x["maquina_id"],))
        for mid, cod, nom, uni, stock, cant in c.fetchall():
            n = necesidad.setdefault(mid, {"codigo": cod, "nombre": nom, "unidad": uni, "stock": stock, "seguro": Decimal(0), "probable": Decimal(0)})
            n["seguro"] += cant * x["vendidas"]
            n["probable"] += cant * x["total"]
    faltan = sorted([dict(n, falta=max(Decimal(0), n["probable"] - (n["stock"] or 0))) for n in necesidad.values()
                     if n["probable"] > (n["stock"] or 0)], key=lambda n: n["nombre"])
    c.execute("""SELECT COUNT(*) FROM ventas_productos p WHERE p.maquina_id IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM recetas_lineas r WHERE r.maquina_id = p.maquina_id)""")
    sin_receta = c.fetchone()[0]
    conn.close()
    return _plantilla(request, "ventas_proyeccion.html", {
        "maquinas": maquinas, "faltan": faltan, "sin_receta": sin_receta, "cierre": int(CIERRE_HABITUAL * 100),
        "pestana": "proyeccion"})


# ===================== Clientes =====================

@router.get("/ventas/clientes", response_class=HTMLResponse)
def ver_clientes(request: Request, buscar: str = ""):
    _permitido(request)
    conn, c = _conn()
    clientes = _clientes(c)
    c.execute("""SELECT cliente_id, COUNT(*), COUNT(*) FILTER (WHERE estado = 'venta') FROM ventas_cotizaciones GROUP BY cliente_id""")
    hist = {r[0]: (r[1], r[2]) for r in c.fetchall()}
    conn.close()
    for x in clientes:
        x["cotizaciones"], x["ventas"] = hist.get(x["id"], (0, 0))
    if buscar:
        b = limpiar(buscar).lower()
        clientes = [x for x in clientes if b in limpiar(" ".join([x["nombre"], x["nit"], x["municipio"], x["departamento"]])).lower()]
    return _plantilla(request, "ventas_clientes.html", {"clientes": clientes, "buscar": buscar, "pestana": "clientes"})


@router.get("/ventas/clientes/{cid}", response_class=HTMLResponse)
def pantalla_cliente(request: Request, cid: str):
    """Cliente nuevo o editar cliente, en su propia pantalla."""
    _permitido(request)
    conn, c = _conn()
    cliente = next((x for x in _clientes(c) if str(x["id"]) == cid), None) if cid.isdigit() else None
    conn.close()
    if cid != "nuevo" and not cliente:
        return RedirectResponse("/ventas/clientes", 303)
    return _plantilla(request, "ventas_cliente.html", {"cliente": cliente, "pestana": "clientes"})


@router.post("/ventas/clientes")
async def guardar_cliente(request: Request):
    _permitido(request)
    d = await request.json()
    nombre = re.sub(r"\s+", " ", (d.get("nombre") or "")).strip()[:150]
    if not nombre:
        raise HTTPException(status_code=400, detail="Escriba el nombre del cliente")
    campos = ["nit", "direccion", "telefono", "municipio", "departamento", "correo", "contacto", "nota"]
    valores = [nombre] + [(str(d.get(k) or "")).strip()[:150] or None for k in campos]
    tipo = d.get("tipo") if d.get("tipo") in ("cliente", "distribuidor", "prospecto") else "cliente"
    conn, c = _conn()
    if d.get("id"):
        c.execute("""UPDATE ventas_clientes SET nombre=%s, nit=%s, direccion=%s, telefono=%s, municipio=%s, departamento=%s, correo=%s,
                     contacto=%s, nota=%s, tipo=%s WHERE id=%s""", valores + [tipo, int(d["id"])])
        cid = int(d["id"])
    else:
        # Si ya existe (mismo NIT o mismo nombre) no se repite: se usa el que hay
        c.execute("SELECT id, nombre, nit FROM ventas_clientes")
        nit = re.sub(r"\D", "", str(d.get("nit") or "").split("-")[0])
        cid = next((i for i, n, t in c.fetchall() if (nit and re.sub(r"\D", "", str(t or "").split("-")[0]) == nit)
                    or limpiar(n) == limpiar(nombre)), None)
        if not cid:
            c.execute("""INSERT INTO ventas_clientes (nombre, nit, direccion, telefono, municipio, departamento, correo, contacto, nota, tipo)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""", valores + [tipo])
            cid = c.fetchone()[0]
    conn.commit()
    conn.close()
    return {"ok": True, "id": cid, "nombre": nombre}


COLUMNAS_CLIENTE = {
    "nombre": ("nombre", "razon social", "cliente", "empresa", "almacen"),
    "nit": ("nit", "cedula", "documento", "identificacion"),
    "direccion": ("direccion", "dirrecion"),
    "telefono": ("telefono", "celular", "movil", "whatsapp", "tel"),
    "municipio": ("municipio", "ciudad"),
    "departamento": ("departamento", "depto", "dpto"),
    "correo": ("correo", "email", "e-mail", "mail"),
    "contacto": ("contacto", "nombres contacto", "encargado", "propietario"),
    "dv": ("digito verificacion", "dv"),
}


@router.post("/ventas/clientes/importar")
async def importar_clientes(request: Request, archivo: UploadFile = File(...), tipo: str = Form("prospecto"), probar: str = Form("")):
    """Carga clientes o prospectos desde Excel (p. ej. la base de almacenes agro). Los que ya existan se completan."""
    _permitido(request)
    import openpyxl
    datos = await archivo.read()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(datos), read_only=True, data_only=True)
        filas = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Suba el archivo en Excel (.xlsx)")
    mapa = None
    for i, f in enumerate(filas[:15]):
        m = {}
        for j, celda in enumerate(f):
            t = limpiar(str(celda or "")).lower()
            if t.startswith("tipo de"):  # «Tipo de identificación» no es el NIT
                continue
            for campo, claves in COLUMNAS_CLIENTE.items():
                if campo not in m and any(t == k or t.startswith(k) for k in claves) and not (campo == "nombre" and "contacto" in t):
                    m[campo] = j
                    break
        if "nombre" in m:
            mapa = m
            break
    if not mapa:
        raise HTTPException(status_code=400, detail="No encontré la columna del nombre del cliente")
    tipo = tipo if tipo in ("cliente", "distribuidor", "prospecto") else "prospecto"
    conn, c = _conn()
    c.execute("SELECT id, nombre, nit FROM ventas_clientes")
    existentes, por_nit = {}, {}
    for i_, n_, t_ in c.fetchall():
        existentes[limpiar(n_)] = i_
        if re.sub(r"\D", "", str(t_ or "").split("-")[0]):
            por_nit[re.sub(r"\D", "", str(t_ or "").split("-")[0])] = i_
    nuevos = actualizados = 0
    for f in filas[i + 1:]:
        d = {}
        for campo, j in mapa.items():
            v = f[j] if j < len(f) else None
            if isinstance(v, float) and v.is_integer():
                v = int(v)
            d[campo] = re.sub(r"\s+", " ", str(v)).strip()[:150] if v not in (None, "") else None
        if not d.get("nombre") or d["nombre"].lower().startswith("procesado en"):  # pie del informe del programa contable
            continue
        if d.get("nit") and d.get("dv") and "-" not in d["nit"]:
            d["nit"] = f'{d["nit"]}-{d["dv"]}'
        if d.get("contacto") and limpiar(d["contacto"]) == limpiar(d["nombre"]):
            d["contacto"] = None
        nit_dig = re.sub(r"\D", "", str(d.get("nit") or "").split("-")[0])
        cid = (por_nit.get(nit_dig) if nit_dig else None) or existentes.get(limpiar(d["nombre"]))
        if cid:
            c.execute("""UPDATE ventas_clientes SET nit=COALESCE(NULLIF(nit,''),%s), direccion=COALESCE(NULLIF(direccion,''),%s),
                         telefono=COALESCE(NULLIF(telefono,''),%s), municipio=COALESCE(NULLIF(municipio,''),%s),
                         departamento=COALESCE(NULLIF(departamento,''),%s), correo=COALESCE(NULLIF(correo,''),%s),
                         contacto=COALESCE(NULLIF(contacto,''),%s) WHERE id=%s""",
                      (d.get("nit"), d.get("direccion"), d.get("telefono"), d.get("municipio"), d.get("departamento"),
                       d.get("correo"), d.get("contacto"), cid))
            actualizados += 1
        else:
            c.execute("""INSERT INTO ventas_clientes (nombre, nit, direccion, telefono, municipio, departamento, correo, contacto, tipo)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                      (d["nombre"], d.get("nit"), d.get("direccion"), d.get("telefono"), d.get("municipio"), d.get("departamento"),
                       d.get("correo"), d.get("contacto"), tipo))
            existentes[limpiar(d["nombre"])] = c.fetchone()[0]
            nuevos += 1
    if probar:
        conn.rollback()
    else:
        conn.commit()
    conn.close()
    return {"ok": True, "nuevos": nuevos, "actualizados": actualizados, "columnas": sorted(mapa)}


# ===================== Lista de precios =====================

@router.get("/ventas/precios", response_class=HTMLResponse)
def ver_precios(request: Request):
    _permitido(request)
    conn, c = _conn()
    productos = _productos(c)
    c.execute("SELECT id, nombre FROM maquinas ORDER BY nombre")
    maquinas = c.fetchall()
    conn.close()
    return _plantilla(request, "ventas_precios.html", {"productos": productos, "maquinas": maquinas, "pestana": "precios"})


@router.get("/ventas/precios/{pid}", response_class=HTMLResponse)
def pantalla_producto(request: Request, pid: str):
    """Producto nuevo o editar producto de la lista de precios, en su propia pantalla."""
    _permitido(request)
    conn, c = _conn()
    producto = next((x for x in _productos(c) if str(x["id"]) == pid), None) if pid.isdigit() else None
    c.execute("SELECT id, nombre FROM maquinas ORDER BY nombre")
    maquinas = c.fetchall()
    conn.close()
    if pid != "nuevo" and not producto:
        return RedirectResponse("/ventas/precios", 303)
    return _plantilla(request, "ventas_producto.html", {"p": producto, "maquinas": maquinas, "pestana": "precios"})


@router.post("/ventas/precios")
async def guardar_precio(request: Request):
    _permitido(request)
    d = await request.json()
    precio = _num(d.get("precio_lista"), "precio")
    iva = d.get("iva") if d.get("iva") in IVAS else "excluido"
    referencia = (d.get("referencia") or "").strip()[:40]
    nombre = (d.get("nombre") or "").strip()[:200]
    if not referencia or not nombre:
        raise HTTPException(status_code=400, detail="Escriba la referencia y la descripción")
    maquina_id = int(d["maquina_id"]) if str(d.get("maquina_id") or "").isdigit() else None
    armado_opcional = bool(d.get("armado_opcional")) and maquina_id is not None
    conn, c = _conn()
    if d.get("id"):
        c.execute("""UPDATE ventas_productos SET referencia=%s, nombre=%s, variante=%s, categoria=%s, precio_lista=%s, iva=%s, maquina_id=%s,
                     activo=%s, armado_opcional=%s WHERE id=%s""",
                  (referencia, nombre, (d.get("variante") or "").strip()[:120] or None, (d.get("categoria") or "").strip()[:80] or None,
                   precio, iva, maquina_id, not d.get("quitar"), armado_opcional, int(d["id"])))
    else:
        c.execute("""INSERT INTO ventas_productos (referencia, nombre, variante, categoria, precio_lista, iva, maquina_id, armado_opcional, orden)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,%s,(SELECT COALESCE(MAX(orden),0)+1 FROM ventas_productos))""",
                  (referencia, nombre, (d.get("variante") or "").strip()[:120] or None, (d.get("categoria") or "").strip()[:80] or None,
                   precio, iva, maquina_id, armado_opcional))
    conn.commit()
    conn.close()
    return {"ok": True}
