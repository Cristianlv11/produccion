"""
Inventario del almacén (perfil de Carlos, rol «inventario»; el admin también entra).

- Materiales: lo que hay en el almacén (láminas, tornillería, consumibles…), con stock y precio.
  Cada entrada, entrega o ajuste queda en inv_movimientos con el stock que quedó.
- Fundición y mecanizado: piezas que se mandan a terceros (pecheras, volantes, cilindros…),
  contadas por estado: llegó de fundición sin procesar, en el taller de mecanizado, para arreglar,
  para devolver a fundición, y lista en planta.
- Herramientas asignadas a cada colaborador.

La carga inicial sale de los Excel de Carlos (scripts/importar_inventario.py).
"""
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from database import db
from routers.nomenclatura import FAMILIAS, ORDEN_FAMILIAS, armar_nombre, faltantes, limpiar

router = APIRouter()
TZ = ZoneInfo("America/Bogota")

ROLES_INVENTARIO = ("admin", "inventario", "compras")

CATEGORIAS = [
    "Láminas",
    "Aceros, tubos y ejes",
    "Tornillería",
    "Rodamientos y transmisión",
    "Eléctricos y motores",
    "Pintura y químicos",
    "Gases",
    "Herramientas y consumibles",
    "Caucho y plásticos",
    "Dotación y seguridad",
    "Otros",
]

# Palabras que deciden la categoría al importar (la primera que coincide gana; Carlos puede cambiarla luego)
PALABRAS_CATEGORIA = [
    ("Láminas", (" lamina ", " lámina ", " laminas ")),  # palabra suelta: «laminado» no es una lámina
    ("Gases", ("g.l.p", "glp", " gas ", "cilindro mezcla", "oxigeno", "oxígeno", "nitrogeno", "nitrógeno", "argon", "argón", "acetileno", "co2")),
    ("Tornillería", ("tornillo", "tuerca", "arandela", "guasa", "remache", "prisionero", "esparrago", "espárrago", "perno",
                     "chazo", "puntilla", "grapa", "pasador", "chaveta", "nivelador", "perilla", "guaza", "mariposa", "tonillo")),
    ("Rodamientos y transmisión", ("chumacera", "chumasera", "chumcera", "retenedor", "brisagra", "rodamiento", "balinera", "inserto", "cadena", "piñon", "piñón", "polea",
                                   "correa", "camisa", "buje", "volante", "rodachin", "rodachín", "rueda", "bisagra")),
    ("Eléctricos y motores", ("motor", "terminal", "cable", "breaker", "presostato", "interruptor", "contactor", " rele ", "relé",
                              "enchufe", "clavija", "bombillo", " led ", "tablero", "variador", "ventilador", "estacion de mando", "relevo", "caja de inyeccion")),
    ("Pintura y químicos", ("aerosol", "pintura", "primer", "thinner", "disolvente", "esmalte", "gricoat", "laca", "anticorrosivo",
                            "masilla", "silicona", "pegante", "desengrasante", "aceite", "grasa", "wash", "poliuretano", "polibretano",
                            "poliester", "poker", "catalizador", "caralz", " ral ", "antiseize", "trabador")),
    ("Aceros, tubos y ejes", ("acero", "tubo", "eje ", "platina", "angulo", "ángulo", "varilla", "perfil", "barra", "canal ",
                              "hierro", "inoxidable", "tuberia", "tubería", "niple", "malla")),
    ("Caucho y plásticos", ("caucho", "goma", "empaque", "manguera", "amarre", "plastico", "plástico", "espuma", "polietileno")),
    ("Dotación y seguridad", ("camiseta", "careta", "lentes", "guante", "bota", "overol", "tapabocas", "casco", "protector",
                              "gafas", "gafa ", "delantal", "chaqueta", "polo", "jean ", "chaleco", "mascara", "máscara", "cartucho",
                              "filtro 3m", "filtros conicos", "encapsulado", "arnes", "arnés", "acetato", "bordado", "anclaje")),
    ("Herramientas y consumibles", ("broca", "machuelo", "fresa", "disco", "lija", "pincel", "cinta", "electrodo", "alambre",
                                    "boquilla", "tobera", "segueta", "lima", "brocha", "rodillo", "estopa", "frescasa", "tabla",
                                    "alicate", "avellanador", "adaptador", "calibrador", "flexometro", "flexómetro", "grata", "llave",
                                    "martillo", "prensa", "pulidora", "pulidra", "compresor", "brush", "soldadura", "punta de contacto",
                                    "pomada", "marciano", "machelo", "disc flap", "zuncho", "vinipel")),
]

TIPOS_MOV = {
    "entrada": "Entrada",
    "entrega": "Entrega",
    "ajuste": "Ajuste de conteo",
    "consumo": "Consumo en producción",
}

ESTADOS_PIEZA = [
    ("sin_procesar", "Llegó de fundición (sin procesar)"),
    ("en_mecanizado", "En el taller de mecanizado"),
    ("arreglar", "Mecanizado: arreglar"),
    ("devolver", "Para devolver a fundición"),
    ("en_planta", "Lista en planta"),
]
NOMBRE_ESTADO = dict(ESTADOS_PIEZA)
COLUMNAS_ESTADO = {k for k, _ in ESTADOS_PIEZA}

# Movimientos de las piezas de fundición/mecanizado: (texto, de, a). None = entra o sale de la planta.
MOVS_PIEZA = {
    "llega_fundicion": ("Llega de fundición", None, "sin_procesar"),
    "sale_mecanizado": ("Sale a mecanizado", "sin_procesar", "en_mecanizado"),
    "llega_mecanizado": ("Llega de mecanizado", "en_mecanizado", "en_planta"),
    "a_arreglar": ("Para arreglar", "en_planta", "arreglar"),
    "arreglada": ("Arreglada", "arreglar", "en_planta"),
    "a_devolver": ("Marcar para devolver", "sin_procesar", "devolver"),
    "devuelta": ("Devuelta a fundición", "devolver", None),
    "entrega": ("Entrega a producción", "en_planta", None),
}
# Movimientos que solo tienen sentido si la pieza viene de fundición
SOLO_FUNDICION = {"llega_fundicion", "a_devolver", "devuelta"}


def ruta_pieza(tipo: str, pasa_fundicion: bool):
    """(de, a) del movimiento. Si la pieza no pasa por fundición, «Sale a mecanizado» la manda directo desde afuera."""
    _, de, a = MOVS_PIEZA[tipo]
    if not pasa_fundicion and tipo == "sale_mecanizado":
        de = None
    return de, a


# Textos de los movimientos que vienen de las hojas del Excel (solo historial)
TEXTOS_IMPORTADOS = {
    "imp_llega_fundicion": "Llegó de fundición",
    "imp_devuelta": "Devuelta a fundición",
    "imp_sale_mecanizado": "Salió a mecanizado",
    "imp_llega_mecanizado": "Llegó de mecanizado",
    "ajuste": "Ajuste de conteo",
}


def categoria_de(nombre: str) -> str:
    n = f" {(nombre or '').lower()} "
    for categoria, palabras in PALABRAS_CATEGORIA:
        if any(p in n for p in palabras):
            return categoria
    return "Otros"


def asegurar_schema_inventario(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_materiales(
            id SERIAL PRIMARY KEY,
            codigo TEXT UNIQUE,
            nombre TEXT NOT NULL,
            categoria TEXT NOT NULL DEFAULT 'Otros',
            unidad TEXT NOT NULL DEFAULT 'und',
            stock NUMERIC NOT NULL DEFAULT 0,
            stock_minimo NUMERIC,
            precio NUMERIC,
            ubicacion TEXT,
            nota TEXT,
            activo BOOLEAN DEFAULT TRUE,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    # Peso de una unidad: la tornillería se puede pesar en vez de contar
    cursor.execute("ALTER TABLE inv_materiales ADD COLUMN IF NOT EXISTS peso_gr NUMERIC")
    # Nomenclatura estándar: familia + campos; el nombre se arma solo. El nombre viejo queda como alias (sirve para leer facturas)
    cursor.execute("ALTER TABLE inv_materiales ADD COLUMN IF NOT EXISTS familia TEXT")
    cursor.execute("ALTER TABLE inv_materiales ADD COLUMN IF NOT EXISTS atributos JSONB")
    cursor.execute("ALTER TABLE inv_materiales ADD COLUMN IF NOT EXISTS nombre_anterior TEXT")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_alias(
            id SERIAL PRIMARY KEY,
            material_id INTEGER NOT NULL REFERENCES inv_materiales(id) ON DELETE CASCADE,
            texto TEXT NOT NULL,
            origen TEXT,
            UNIQUE (material_id, texto)
        )""")
    # Pesos de referencia (Excel de tornillería de febrero) para escoger el peso de cada material
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_pesos_ref(
            id SERIAL PRIMARY KEY,
            nombre TEXT NOT NULL,
            peso_gr NUMERIC NOT NULL
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_movimientos(
            id SERIAL PRIMARY KEY,
            material_id INTEGER NOT NULL REFERENCES inv_materiales(id) ON DELETE CASCADE,
            tipo TEXT NOT NULL,
            cantidad NUMERIC NOT NULL,
            stock_despues NUMERIC,
            precio NUMERIC,
            destino TEXT,
            nota TEXT,
            fecha DATE NOT NULL DEFAULT CURRENT_DATE,
            usuario TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_piezas(
            id SERIAL PRIMARY KEY,
            codigo TEXT UNIQUE,
            nombre TEXT NOT NULL,
            medida TEXT,
            sin_procesar NUMERIC NOT NULL DEFAULT 0,
            en_mecanizado NUMERIC NOT NULL DEFAULT 0,
            arreglar NUMERIC NOT NULL DEFAULT 0,
            devolver NUMERIC NOT NULL DEFAULT 0,
            en_planta NUMERIC NOT NULL DEFAULT 0,
            nota TEXT,
            activo BOOLEAN DEFAULT TRUE
        )""")
    # Piezas que no vienen de fundición (p. ej. cilindros: se mandan directo a mecanizado): sin esas casillas
    cursor.execute("ALTER TABLE inv_piezas ADD COLUMN IF NOT EXISTS pasa_fundicion BOOLEAN DEFAULT TRUE")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_movs_piezas(
            id SERIAL PRIMARY KEY,
            pieza_id INTEGER REFERENCES inv_piezas(id) ON DELETE CASCADE,
            pieza_texto TEXT,
            tipo TEXT NOT NULL,
            cantidad NUMERIC NOT NULL,
            taller TEXT,
            nota TEXT,
            fecha DATE,
            importado BOOLEAN DEFAULT FALSE,
            usuario TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_herramientas(
            id SERIAL PRIMARY KEY,
            persona TEXT NOT NULL,
            herramientas TEXT NOT NULL,
            cantidad INTEGER,
            actualizado TIMESTAMP DEFAULT NOW()
        )""")


def _permitido(request: Request):
    from auth import es_jefe_produccion
    if es_jefe_produccion(request):
        return
    if not (request.session.get("username") and request.session.get("role") in ROLES_INVENTARIO):
        raise HTTPException(status_code=401, detail="Debe iniciar sesión con un usuario de inventario")


def _num(valor, campo="cantidad", positivo=True) -> Decimal:
    try:
        n = Decimal(str(valor).replace(",", ".").strip())
    except (InvalidOperation, AttributeError):
        raise HTTPException(status_code=400, detail=f"Escriba un número en {campo}")
    if not n.is_finite() or (positivo and n <= 0):
        raise HTTPException(status_code=400, detail=f"{campo.capitalize()} debe ser mayor que cero")
    return n


def _fecha(valor) -> date:
    if not valor:
        return datetime.now(TZ).date()
    try:
        return date.fromisoformat(str(valor)[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha no válida")


def fmt(n) -> str:
    """Cantidades a la colombiana y sin decimales de sobra: 2.602 · 86,1 · 114,85."""
    if n is None:
        return ""
    d = Decimal(n).quantize(Decimal("0.01")).normalize()
    signo = "-" if d < 0 else ""
    texto = f"{abs(d):f}"
    entero, _, dec = texto.partition(".")
    entero = f"{int(entero):,}".replace(",", ".")
    return signo + entero + ("," + dec if dec else "")


def pesos(n) -> str:
    if n is None:
        return ""
    return "$" + f"{round(Decimal(n)):,}".replace(",", ".")


def familias_para_pagina():
    """Las plantillas de nombre para el formulario: familia -> categoría y campos (clave, etiqueta, opciones, obligatorio, formato)."""
    return {f: {"categoria": FAMILIAS[f]["categoria"],
                "campos": [{"clave": k, "etiqueta": e, "opciones": o, "obligatorio": ob, "formato": fo} for k, e, o, ob, fo in FAMILIAS[f]["campos"]]}
            for f in ORDEN_FAMILIAS}


def _plantilla(request: Request, nombre: str, contexto: dict):
    contexto = {"request": request, "fmt": fmt, "pesos": pesos, **contexto}
    return request.app.state.templates.TemplateResponse(request=request, name=nombre, context=contexto)


# ===================== Materiales =====================

def _materiales(c, material_id=None):
    c.execute("""
        SELECT m.id, m.codigo, m.nombre, m.categoria, m.unidad, m.stock, m.stock_minimo, m.precio, m.ubicacion, m.nota,
               (SELECT MAX(fecha) FROM inv_movimientos v WHERE v.material_id = m.id), m.peso_gr, m.familia, m.atributos, m.nombre_anterior
        FROM inv_materiales m WHERE COALESCE(m.activo, TRUE) = TRUE AND (%s::int IS NULL OR m.id = %s::int)
        ORDER BY m.categoria, m.nombre
    """, (material_id, material_id))
    return [{
        "id": r[0], "codigo": r[1] or "", "nombre": r[2], "categoria": r[3], "unidad": r[4],
        "stock": r[5], "minimo": r[6], "precio": r[7], "ubicacion": r[8] or "", "nota": r[9] or "",
        "valor": (r[5] * r[7]) if (r[7] is not None and r[5] > 0) else None,
        "ultimo": r[10].strftime("%d/%m/%Y") if r[10] else "",
        "peso": r[11], "familia": r[12] or "", "atributos": r[13] or {}, "anterior": r[14] or "",
        "bajo": r[6] is not None and r[5] <= r[6],
        "negativo": r[5] < 0,
    } for r in c.fetchall()]


def _resumen(materiales):
    return {
        "total": len(materiales),
        "valor": sum((m["valor"] for m in materiales if m["valor"]), Decimal(0)),
        "sin_precio": sum(1 for m in materiales if m["precio"] is None),
        "bajos": sum(1 for m in materiales if m["bajo"]),
        "negativos": sum(1 for m in materiales if m["negativo"]),
        "agotados": sum(1 for m in materiales if m["stock"] == 0),
    }


@router.get("/inventario", response_class=HTMLResponse)
def inicio_inventario(request: Request):
    """Inicio del inventario: el lector de códigos arriba, lo pendiente y las secciones en tarjetas grandes."""
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_inventario(c)
    conn.commit()
    materiales = _materiales(c)
    pedidos = 0
    try:
        c.execute("""SELECT COUNT(*) FROM inv_pedidos p JOIN ordenes o ON o.id = p.orden_id
                     WHERE EXISTS (SELECT 1 FROM inv_pedido_lineas pl WHERE pl.pedido_id = p.id AND pl.entregado < pl.requerido)""")
        pedidos = c.fetchone()[0]
    except Exception as e:  # noqa: BLE001 — el inicio no se cae si aún no existen los pedidos
        print("Pedidos pendientes:", e)
        conn.rollback()
    conn.close()
    nombre = (str(request.session.get("username") or "").split(".")[0] or "").capitalize()
    return _plantilla(request, "inventario_inicio.html", {
        "resumen": _resumen(materiales), "pedidos_pendientes": pedidos, "pestana": "inicio", "nombre": nombre,
        "codigos": {m["codigo"].upper(): m["id"] for m in materiales if m["codigo"]}})


@router.get("/inventario/materiales", response_class=HTMLResponse)
def ver_inventario(request: Request):
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_inventario(c)
    conn.commit()
    materiales = _materiales(c)
    conn.close()
    por_cat = {}
    for m in materiales:
        por_cat[m["categoria"]] = por_cat.get(m["categoria"], 0) + 1
    categorias = [(cat, por_cat.get(cat, 0)) for cat in CATEGORIAS]
    return _plantilla(request, "inventario.html", {
        "materiales": materiales, "categorias": categorias, "resumen": _resumen(materiales), "pestana": "materiales",
        "sin_estandar": sum(1 for m in materiales if not m["familia"]),
    })


@router.get("/inventario/material/{mid}/mover", response_class=HTMLResponse)
def pantalla_mover(request: Request, mid: int, tipo: str = "entrega", volver: str = ""):
    """Entra, sale o contar un material, en su propia pantalla (desde la lista o desde el lector de códigos)."""
    _permitido(request)
    conn = db()
    c = conn.cursor()
    m = (_materiales(c, mid) or [None])[0]
    conn.close()
    if not m:
        return RedirectResponse("/inventario/materiales", 303)
    volver = volver if volver.startswith("/inventario") else "/inventario/materiales"
    return _plantilla(request, "inventario_mover.html", {
        "m": m, "tipo": tipo if tipo in ("entrada", "entrega", "ajuste") else "entrega", "volver": volver,
        "hoy": datetime.now(TZ).date().isoformat(), "pestana": "materiales"})


@router.get("/inventario/material/{mid}", response_class=HTMLResponse)
def pantalla_material(request: Request, mid: str, categoria: str = ""):
    """Material nuevo o editar material, en su propia pantalla."""
    _permitido(request)
    conn = db()
    c = conn.cursor()
    m = (_materiales(c, int(mid)) or [None])[0] if mid.isdigit() else None
    c.execute("SELECT nombre, peso_gr FROM inv_pesos_ref ORDER BY nombre")
    pesos_ref = [{"nombre": r[0], "peso": r[1]} for r in c.fetchall()]
    conn.close()
    if mid != "nuevo" and not m:
        return RedirectResponse("/inventario/materiales", 303)
    return _plantilla(request, "inventario_material.html", {
        "m": m, "lista_categorias": CATEGORIAS, "categoria": categoria if categoria in CATEGORIAS else "Otros",
        "familias": familias_para_pagina(), "pesos_ref": pesos_ref, "pestana": "materiales"})


@router.post("/inventario/material")
async def guardar_material(request: Request):
    """Crea un material nuevo o edita uno existente (nombre, categoría, unidad, precio, mínimo, ubicación)."""
    _permitido(request)
    datos = await request.json()
    familia = datos.get("familia") if datos.get("familia") in FAMILIAS else None
    atributos = {k: limpiar(v) for k, v in (datos.get("atributos") or {}).items() if str(v or "").strip()} if familia else None
    if familia:
        falta = faltantes(familia, atributos)
        if falta:
            raise HTTPException(status_code=400, detail="Falta: " + ", ".join(falta))
        nombre = armar_nombre(familia, atributos)
    else:
        nombre = (datos.get("nombre") or "").strip()[:200]
    if not nombre:
        raise HTTPException(status_code=400, detail="Escriba el nombre del material")
    categoria = FAMILIAS[familia]["categoria"] if familia else (datos.get("categoria") if datos.get("categoria") in CATEGORIAS else categoria_de(nombre))
    unidad = (datos.get("unidad") or "und").strip()[:20] or "und"
    precio = _num(datos["precio"], "precio", positivo=False) if str(datos.get("precio") or "").strip() else None
    minimo = _num(datos["minimo"], "mínimo", positivo=False) if str(datos.get("minimo") or "").strip() else None
    peso = _num(datos["peso"], "peso unitario") if str(datos.get("peso") or "").strip() else None
    ubicacion = (datos.get("ubicacion") or "").strip()[:80] or None
    nota = (datos.get("nota") or "").strip()[:200] or None
    conn = db()
    c = conn.cursor()
    asegurar_schema_inventario(c)
    material_id = datos.get("id")
    import json as _json
    c.execute("SELECT id, codigo FROM inv_materiales WHERE UPPER(nombre) = UPPER(%s) AND COALESCE(activo, TRUE) AND id <> %s",
              (nombre, int(material_id or 0)))
    repetido = c.fetchone()
    if repetido and not datos.get("forzar"):
        conn.close()
        raise HTTPException(status_code=409, detail=f"Ya existe «{nombre}» ({repetido[1]}). ¿Guardarlo de todas formas?")
    if material_id:
        c.execute("SELECT nombre, nombre_anterior FROM inv_materiales WHERE id = %s", (int(material_id),))
        viejo = c.fetchone()
        if viejo and viejo[0] != nombre:
            c.execute("INSERT INTO inv_alias (material_id, texto, origen) VALUES (%s,%s,'nombre anterior') ON CONFLICT DO NOTHING",
                      (int(material_id), viejo[0]))
        c.execute("""UPDATE inv_materiales SET nombre=%s, categoria=%s, unidad=%s, precio=%s, stock_minimo=%s,
                     ubicacion=%s, nota=%s, peso_gr=%s, familia=%s, atributos=%s,
                     nombre_anterior=COALESCE(nombre_anterior, CASE WHEN nombre <> %s THEN nombre END) WHERE id=%s""",
                  (nombre, categoria, unidad, precio, minimo, ubicacion, nota, peso, familia,
                   _json.dumps(atributos) if atributos else None, nombre, int(material_id)))
    else:
        stock = _num(datos.get("stock") or 0, "stock inicial", positivo=False)
        c.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM inv_materiales")
        codigo = f"INV-{c.fetchone()[0]:04d}"
        c.execute("""INSERT INTO inv_materiales (codigo, nombre, categoria, unidad, stock, precio, stock_minimo, ubicacion, nota, peso_gr,
                     familia, atributos) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                  (codigo, nombre, categoria, unidad, stock, precio, minimo, ubicacion, nota, peso, familia,
                   _json.dumps(atributos) if atributos else None))
        material_id = c.fetchone()[0]
        if stock:
            c.execute("""INSERT INTO inv_movimientos (material_id, tipo, cantidad, stock_despues, precio, nota, usuario)
                         VALUES (%s, 'entrada', %s, %s, %s, 'Stock inicial al crear el material', %s)""",
                      (material_id, stock, stock, precio, request.session.get("username")))
    conn.commit()
    conn.close()
    return {"ok": True, "id": material_id}


@router.post("/inventario/movimiento")
async def registrar_movimiento(request: Request):
    """Entrada (compra o llegada), entrega (sale del almacén) o ajuste (el conteo físico da otra cifra)."""
    _permitido(request)
    datos = await request.json()
    tipo = datos.get("tipo")
    if tipo not in ("entrada", "entrega", "ajuste"):  # el consumo lo calcula el sistema con las recetas
        raise HTTPException(status_code=400, detail="Tipo de movimiento no válido")
    material_id = int(datos.get("material_id") or 0)
    fecha = _fecha(datos.get("fecha"))
    destino = (datos.get("destino") or "").strip()[:120] or None
    nota = (datos.get("nota") or "").strip()[:200] or None
    if tipo == "entrega" and not destino:
        raise HTTPException(status_code=400, detail="Escriba a quién o para qué se entrega")
    conn = db()
    c = conn.cursor()
    c.execute("SELECT stock, nombre FROM inv_materiales WHERE id = %s FOR UPDATE", (material_id,))
    fila = c.fetchone()
    if not fila:
        conn.close()
        raise HTTPException(status_code=404, detail="Material no encontrado")
    stock, nombre = fila
    precio = None
    if tipo == "ajuste":
        nuevo = _num(datos.get("cantidad"), "conteo", positivo=False)
        if nuevo < 0:
            conn.close()
            raise HTTPException(status_code=400, detail="El conteo no puede ser negativo")
        cantidad = nuevo - stock
        if cantidad == 0:
            conn.close()
            return {"ok": True, "stock": fmt(stock), "sin_cambio": True}
    else:
        cantidad = _num(datos.get("cantidad"))
        if tipo == "entrega":
            if cantidad > stock and not datos.get("forzar"):
                conn.close()
                raise HTTPException(status_code=409, detail=f"Solo hay {fmt(stock)} de «{nombre}». ¿Entregar de todas formas?")
            cantidad = -cantidad
        if tipo == "entrada" and str(datos.get("precio") or "").strip():
            precio = _num(datos["precio"], "precio", positivo=False)
    nuevo_stock = stock + cantidad
    c.execute("""INSERT INTO inv_movimientos (material_id, tipo, cantidad, stock_despues, precio, destino, nota, fecha, usuario)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
              (material_id, tipo, cantidad, nuevo_stock, precio, destino, nota, fecha, request.session.get("username")))
    c.execute("UPDATE inv_materiales SET stock = %s, precio = COALESCE(%s, precio) WHERE id = %s",
              (nuevo_stock, precio, material_id))
    conn.commit()
    conn.close()
    return {"ok": True, "stock": fmt(nuevo_stock)}


@router.post("/inventario/material/{material_id}/archivar")
def archivar_material(material_id: int, request: Request):
    """Lo saca de la lista (no se borra: su historial queda)."""
    _permitido(request)
    conn = db()
    c = conn.cursor()
    c.execute("UPDATE inv_materiales SET activo = FALSE WHERE id = %s", (material_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.get("/inventario/movimientos", response_class=HTMLResponse)
def ver_movimientos(request: Request, material: int = 0, tipo: str = "", desde: str = "", hasta: str = ""):
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_inventario(c)
    conn.commit()
    filtros, params = [], []
    if material:
        filtros.append("v.material_id = %s"); params.append(material)
    if tipo in TIPOS_MOV:
        filtros.append("v.tipo = %s"); params.append(tipo)
    if desde:
        filtros.append("v.fecha >= %s"); params.append(_fecha(desde))
    if hasta:
        filtros.append("v.fecha <= %s"); params.append(_fecha(hasta))
    donde = ("WHERE " + " AND ".join(filtros)) if filtros else ""
    c.execute(f"""
        SELECT v.fecha, m.nombre, m.unidad, v.tipo, v.cantidad, v.stock_despues, v.precio, v.destino, v.nota, v.usuario, m.id
        FROM inv_movimientos v JOIN inv_materiales m ON m.id = v.material_id
        {donde} ORDER BY v.fecha DESC, v.id DESC LIMIT 500
    """, params)
    movs = [{
        "fecha": r[0].strftime("%d/%m/%Y"), "material": r[1], "unidad": r[2], "tipo": TIPOS_MOV.get(r[3], r[3]),
        "clase": r[3], "cantidad": r[4], "stock": r[5], "precio": r[6], "destino": r[7] or "", "nota": r[8] or "",
        "usuario": r[9] or "", "material_id": r[10],
    } for r in c.fetchall()]
    nombre_material = ""
    if material:
        c.execute("SELECT nombre FROM inv_materiales WHERE id = %s", (material,))
        f = c.fetchone()
        nombre_material = f[0] if f else ""
    conn.close()
    return _plantilla(request, "inventario_movimientos.html", {
        "movs": movs, "material": material, "nombre_material": nombre_material, "tipo": tipo,
        "desde": desde, "hasta": hasta, "tipos": TIPOS_MOV, "pestana": "movimientos",
    })


# ===================== Fundición y mecanizado =====================

def _piezas(c, pieza_id=None):
    c.execute("""SELECT id, codigo, nombre, medida, sin_procesar, en_mecanizado, arreglar, devolver, en_planta, nota,
                        COALESCE(pasa_fundicion, TRUE)
                 FROM inv_piezas WHERE COALESCE(activo, TRUE) = TRUE AND (%s::int IS NULL OR id = %s::int) ORDER BY codigo""",
              (pieza_id, pieza_id))
    return [{
        "id": r[0], "codigo": r[1] or "", "nombre": r[2], "medida": r[3] or "",
        "sin_procesar": r[4], "en_mecanizado": r[5], "arreglar": r[6], "devolver": r[7], "en_planta": r[8],
        "nota": r[9] or "", "pasa_fundicion": r[10],
    } for r in c.fetchall()]


@router.get("/inventario/fundicion/pieza/{pid}", response_class=HTMLResponse)
def pantalla_pieza(request: Request, pid: str, accion: str = "mover"):
    """Mover piezas, ajustar el conteo o editar una pieza de fundición, en su propia pantalla."""
    _permitido(request)
    conn = db()
    c = conn.cursor()
    p = (_piezas(c, int(pid)) or [None])[0] if pid.isdigit() else None
    conn.close()
    if pid != "nueva" and not p:
        return RedirectResponse("/inventario/fundicion", 303)
    if not p:
        accion = "editar"
    return _plantilla(request, "inventario_pieza.html", {
        "p": p, "accion": accion if accion in ("mover", "ajustar", "editar") else "mover", "estados": ESTADOS_PIEZA,
        "movimientos": [(k, v[0], NOMBRE_ESTADO.get(v[1], "afuera"), NOMBRE_ESTADO.get(v[2], "afuera")) for k, v in MOVS_PIEZA.items()],
        "hoy": datetime.now(TZ).date().isoformat(), "pestana": "fundicion"})


@router.get("/inventario/fundicion", response_class=HTMLResponse)
def ver_fundicion(request: Request):
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_inventario(c)
    conn.commit()
    piezas = _piezas(c)
    c.execute("""SELECT DISTINCT ON (pieza_id) pieza_id, tipo, cantidad FROM inv_movs_piezas
                 WHERE NOT COALESCE(importado, FALSE) AND creado > NOW() - INTERVAL '7 days' ORDER BY pieza_id, id DESC""")
    ultimos = {r[0]: f"{MOVS_PIEZA[r[1]][0]} · {fmt(r[2])}" for r in c.fetchall() if r[1] in MOVS_PIEZA}
    for p in piezas:
        p["ultimo"] = ultimos.get(p["id"], "")
    c.execute("""SELECT v.fecha, COALESCE(p.nombre || COALESCE(' ' || p.medida, ''), v.pieza_texto), v.tipo, v.cantidad,
                        v.taller, v.nota, v.importado
                 FROM inv_movs_piezas v LEFT JOIN inv_piezas p ON p.id = v.pieza_id
                 ORDER BY v.fecha DESC NULLS LAST, v.id DESC LIMIT 300""")
    movs = [{
        "fecha": r[0].strftime("%d/%m/%Y") if r[0] else "sin fecha", "pieza": r[1] or "",
        "tipo": MOVS_PIEZA[r[2]][0] if r[2] in MOVS_PIEZA else TEXTOS_IMPORTADOS.get(r[2], r[2]),
        "cantidad": r[3], "taller": r[4] or "", "nota": r[5] or "", "importado": r[6],
    } for r in c.fetchall()]
    conn.close()
    return _plantilla(request, "inventario_fundicion.html", {
        "piezas": piezas, "movs": movs, "estados": ESTADOS_PIEZA,
        "movimientos": [(k, v[0], NOMBRE_ESTADO.get(v[1], "afuera"), NOMBRE_ESTADO.get(v[2], "afuera")) for k, v in MOVS_PIEZA.items()],
        "hoy": datetime.now(TZ).date().isoformat(), "pestana": "fundicion",
    })


@router.post("/inventario/fundicion/movimiento")
async def mover_pieza(request: Request):
    _permitido(request)
    datos = await request.json()
    tipo = datos.get("tipo")
    if tipo not in MOVS_PIEZA:
        raise HTTPException(status_code=400, detail="Movimiento no válido")
    cantidad = _num(datos.get("cantidad"))
    pieza_id = int(datos.get("pieza_id") or 0)
    conn = db()
    c = conn.cursor()
    c.execute("SELECT COALESCE(pasa_fundicion, TRUE) FROM inv_piezas WHERE id = %s", (pieza_id,))
    f = c.fetchone()
    if not f:
        conn.close()
        raise HTTPException(status_code=404, detail="Pieza no encontrada")
    if not f[0] and tipo in SOLO_FUNDICION:
        conn.close()
        raise HTTPException(status_code=400, detail="Esta pieza no pasa por fundición")
    de, a = ruta_pieza(tipo, f[0])
    assert de in COLUMNAS_ESTADO | {None} and a in COLUMNAS_ESTADO | {None}
    c.execute(f"SELECT nombre, {de or 'sin_procesar'} FROM inv_piezas WHERE id = %s FOR UPDATE", (pieza_id,))
    fila = c.fetchone()
    if de and cantidad > fila[1]:
        conn.close()
        raise HTTPException(status_code=400, detail=f"En «{NOMBRE_ESTADO[de]}» solo hay {fmt(fila[1])}. Si en realidad hay otra "
                                                    f"cantidad, primero toque «🔢 Ajustar conteo» y ponga lo que hay de verdad.")
    if de:
        c.execute(f"UPDATE inv_piezas SET {de} = {de} - %s WHERE id = %s", (cantidad, pieza_id))
    if a:
        c.execute(f"UPDATE inv_piezas SET {a} = {a} + %s WHERE id = %s", (cantidad, pieza_id))
    c.execute("""INSERT INTO inv_movs_piezas (pieza_id, tipo, cantidad, taller, nota, fecha, usuario)
                 VALUES (%s,%s,%s,%s,%s,%s,%s)""",
              (pieza_id, tipo, cantidad, (datos.get("taller") or "").strip()[:60] or None,
               (datos.get("nota") or "").strip()[:200] or None, _fecha(datos.get("fecha")), request.session.get("username")))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/inventario/fundicion/pieza/{pieza_id}/ajustar")
async def ajustar_pieza(request: Request, pieza_id: int):
    """Conteo físico: se escribe lo que hay de verdad en cada casilla y queda registrado como ajuste."""
    _permitido(request)
    datos = await request.json()
    conn = db()
    c = conn.cursor()
    columnas = [k for k, _ in ESTADOS_PIEZA]
    c.execute(f"SELECT {', '.join(columnas)} FROM inv_piezas WHERE id = %s FOR UPDATE", (pieza_id,))
    fila = c.fetchone()
    if not fila:
        conn.close()
        raise HTTPException(status_code=404, detail="Pieza no encontrada")
    cambios, nuevos = [], {}
    for col, antes in zip(columnas, fila):
        if str(datos.get(col, "")).strip() == "":
            continue
        nuevo = _num(datos[col], NOMBRE_ESTADO[col], positivo=False)
        if nuevo < 0:
            conn.close()
            raise HTTPException(status_code=400, detail=f"«{NOMBRE_ESTADO[col]}» no puede quedar en negativo")
        if nuevo != antes:
            nuevos[col] = nuevo
            cambios.append(f"{NOMBRE_ESTADO[col]}: {fmt(antes)} → {fmt(nuevo)}")
    if not cambios:
        conn.close()
        return {"ok": True, "sin_cambio": True}
    c.execute(f"UPDATE inv_piezas SET {', '.join(f'{k} = %s' for k in nuevos)} WHERE id = %s", list(nuevos.values()) + [pieza_id])
    nota = "; ".join(cambios) + (f" · {datos['nota'].strip()[:120]}" if (datos.get("nota") or "").strip() else "")
    c.execute("""INSERT INTO inv_movs_piezas (pieza_id, tipo, cantidad, nota, fecha, usuario) VALUES (%s,'ajuste',%s,%s,%s,%s)""",
              (pieza_id, sum(nuevos.values(), Decimal(0)) - sum((fila[columnas.index(k)] for k in nuevos), Decimal(0)),
               nota[:300], datetime.now(TZ).date(), request.session.get("username")))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/inventario/fundicion/pieza/{pieza_id}/deshacer")
def deshacer_movimiento_pieza(request: Request, pieza_id: int):
    """Deshace el último movimiento de la pieza (de los últimos 7 días), por si se registró mal."""
    _permitido(request)
    conn = db()
    c = conn.cursor()
    c.execute("""SELECT id, tipo, cantidad FROM inv_movs_piezas WHERE pieza_id = %s AND NOT COALESCE(importado, FALSE)
                 ORDER BY id DESC LIMIT 1""", (pieza_id,))
    m = c.fetchone()
    if not m or m[1] not in MOVS_PIEZA:
        conn.close()
        raise HTTPException(status_code=400, detail="El último registro de esta pieza no se puede deshacer (si fue un ajuste de conteo, vuelva a ajustar)")
    c.execute("SELECT creado FROM inv_movs_piezas WHERE id = %s", (m[0],))
    creado = c.fetchone()[0]
    if creado and creado < datetime.now() - timedelta(days=7):
        conn.close()
        raise HTTPException(status_code=400, detail="Ese movimiento tiene más de una semana: corríjalo con «Ajustar conteo»")
    c.execute("SELECT COALESCE(pasa_fundicion, TRUE) FROM inv_piezas WHERE id = %s", (pieza_id,))
    de, a = ruta_pieza(m[1], c.fetchone()[0])
    if a:
        c.execute(f"UPDATE inv_piezas SET {a} = {a} - %s WHERE id = %s", (m[2], pieza_id))
    if de:
        c.execute(f"UPDATE inv_piezas SET {de} = {de} + %s WHERE id = %s", (m[2], pieza_id))
    c.execute("DELETE FROM inv_movs_piezas WHERE id = %s", (m[0],))
    conn.commit()
    conn.close()
    return {"ok": True, "deshecho": f"{MOVS_PIEZA[m[1]][0]} · {fmt(m[2])}"}


@router.post("/inventario/fundicion/pieza")
async def guardar_pieza(request: Request):
    _permitido(request)
    datos = await request.json()
    nombre = (datos.get("nombre") or "").strip()[:120]
    if not nombre:
        raise HTTPException(status_code=400, detail="Escriba el nombre de la pieza")
    medida = (datos.get("medida") or "").strip()[:40] or None
    nota = (datos.get("nota") or "").strip()[:200] or None
    pasa = datos.get("pasa_fundicion") is not False
    conn = db()
    c = conn.cursor()
    asegurar_schema_inventario(c)
    if datos.get("id"):
        c.execute("UPDATE inv_piezas SET nombre=%s, medida=%s, nota=%s, pasa_fundicion=%s WHERE id=%s",
                  (nombre, medida, nota, pasa, int(datos["id"])))
    else:
        c.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM inv_piezas")
        c.execute("INSERT INTO inv_piezas (codigo, nombre, medida, nota, pasa_fundicion) VALUES (%s,%s,%s,%s,%s)",
                  (f"MAT-{c.fetchone()[0]:03d}", nombre, medida, nota, pasa))
    conn.commit()
    conn.close()
    return {"ok": True}


# ===================== Herramientas =====================

@router.get("/inventario/herramientas", response_class=HTMLResponse)
def ver_herramientas(request: Request):
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_inventario(c)
    conn.commit()
    c.execute("SELECT id, persona, herramientas, cantidad FROM inv_herramientas ORDER BY persona")
    filas = [{"id": r[0], "persona": r[1], "herramientas": r[2], "cantidad": r[3]} for r in c.fetchall()]
    conn.close()
    return _plantilla(request, "inventario_herramientas.html", {"filas": filas, "pestana": "herramientas"})


@router.post("/inventario/herramientas")
async def guardar_herramientas(request: Request):
    _permitido(request)
    datos = await request.json()
    conn = db()
    c = conn.cursor()
    if datos.get("borrar") and datos.get("id"):
        c.execute("DELETE FROM inv_herramientas WHERE id = %s", (int(datos["id"]),))
    else:
        persona = (datos.get("persona") or "").strip()[:80]
        herramientas = (datos.get("herramientas") or "").strip()[:300]
        if not persona or not herramientas:
            conn.close()
            raise HTTPException(status_code=400, detail="Escriba la persona y las herramientas")
        cantidad = len([h for h in herramientas.split(",") if h.strip()])
        if datos.get("id"):
            c.execute("UPDATE inv_herramientas SET persona=%s, herramientas=%s, cantidad=%s, actualizado=NOW() WHERE id=%s",
                      (persona, herramientas, cantidad, int(datos["id"])))
        else:
            c.execute("INSERT INTO inv_herramientas (persona, herramientas, cantidad) VALUES (%s,%s,%s)",
                      (persona, herramientas, cantidad))
    conn.commit()
    conn.close()
    return {"ok": True}


# ===================== Etiquetas con código de barras =====================

def codigo_barras_svg(codigo: str) -> str:
    """Code 128 en SVG (lo lee cualquier pistola lectora). Se incrusta en la página, sin el encabezado XML."""
    import barcode
    from barcode.writer import SVGWriter
    svg = barcode.get("code128", codigo, writer=SVGWriter()).render(
        {"module_width": 0.33, "module_height": 11, "quiet_zone": 3, "write_text": False})
    svg = svg.decode() if isinstance(svg, bytes) else svg
    return svg[svg.index("<svg"):]


@router.get("/inventario/etiquetas", response_class=HTMLResponse)
def ver_etiquetas(request: Request, categoria: str = "", buscar: str = "", ids: str = ""):
    """Hoja para imprimir: una etiqueta por material con nombre, código de barras y código."""
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_inventario(c)
    conn.commit()
    filtros, params = ["COALESCE(activo, TRUE) = TRUE"], []
    lista_ids = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    if lista_ids:
        filtros.append("id = ANY(%s)"); params.append(lista_ids)
    if categoria in CATEGORIAS:
        filtros.append("categoria = %s"); params.append(categoria)
    if buscar.strip():
        for palabra in buscar.split():
            filtros.append("(nombre ILIKE %s OR codigo ILIKE %s)"); params += [f"%{palabra}%", f"%{palabra}%"]
    c.execute(f"""SELECT id, codigo, nombre, categoria, ubicacion FROM inv_materiales
                  WHERE {' AND '.join(filtros)} ORDER BY categoria, nombre LIMIT 600""", params)
    etiquetas = [{"codigo": r[1], "nombre": r[2], "categoria": r[3], "ubicacion": r[4] or "",
                  "barras": codigo_barras_svg(r[1])} for r in c.fetchall() if r[1]]
    conn.close()
    return _plantilla(request, "inventario_etiquetas.html", {
        "etiquetas": etiquetas, "categoria": categoria, "buscar": buscar, "ids": ids,
        "lista_categorias": CATEGORIAS, "pestana": "etiquetas",
    })


# ===================== Nombres estándar =====================

@router.get("/inventario/nombres", response_class=HTMLResponse)
def ver_nombres(request: Request):
    """Propuesta de nombre estándar para los materiales que aún no lo tienen; Carlos revisa y acepta."""
    from routers.nomenclatura import proponer
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_inventario(c)
    conn.commit()
    c.execute("""SELECT id, codigo, nombre, categoria, stock, unidad FROM inv_materiales
                 WHERE COALESCE(activo, TRUE) AND familia IS NULL ORDER BY categoria, nombre""")
    pendientes = c.fetchall()
    c.execute("SELECT COUNT(*) FROM inv_materiales WHERE COALESCE(activo, TRUE) AND familia IS NOT NULL")
    hechos = c.fetchone()[0]
    c.execute("SELECT UPPER(nombre), codigo FROM inv_materiales WHERE COALESCE(activo, TRUE)")
    existentes = {}
    for n, cod in c.fetchall():
        existentes.setdefault(n, []).append(cod)
    conn.close()
    propuestas, sin_familia = [], []
    for mid, codigo, nombre, categoria, stock, unidad in pendientes:
        familia, atributos = proponer(nombre)
        fila = {"id": mid, "codigo": codigo, "nombre": nombre, "categoria": categoria, "stock": stock, "unidad": unidad}
        if not familia:
            sin_familia.append(fila)
            continue
        nuevo = armar_nombre(familia, atributos)
        otros = [x for x in existentes.get(nuevo.upper(), []) if x != codigo]
        propuestas.append({**fila, "familia": familia, "atributos": atributos, "propuesta": nuevo,
                           "falta": faltantes(familia, atributos), "repetido": otros})
    # Los nombres que salen iguales entre sí (dos materiales del Excel que son el mismo) se marcan para unificar
    cuenta = {}
    for p in propuestas:
        cuenta[p["propuesta"]] = cuenta.get(p["propuesta"], 0) + 1
    for p in propuestas:
        p["iguales"] = cuenta[p["propuesta"]] - 1
    propuestas.sort(key=lambda p: (ORDEN_FAMILIAS.index(p["familia"]), bool(p["falta"]), p["propuesta"]))
    return _plantilla(request, "inventario_nombres.html", {
        "propuestas": propuestas, "sin_familia": sin_familia, "hechos": hechos,
        "familias": familias_para_pagina(), "pestana": "nombres",
        "completas": sum(1 for p in propuestas if not p["falta"]),
    })


@router.post("/inventario/nombres/aplicar")
async def aplicar_nombres(request: Request):
    """Aplica el nombre estándar a uno o varios materiales: [{id, familia, atributos}]. El nombre viejo queda como alias."""
    import json as _json
    _permitido(request)
    datos = await request.json()
    items = datos.get("items") or []
    conn = db()
    c = conn.cursor()
    hechos, errores = 0, []
    for it in items:
        familia = it.get("familia")
        if familia not in FAMILIAS:
            errores.append(f"{it.get('id')}: familia no válida")
            continue
        atributos = {k: limpiar(v) for k, v in (it.get("atributos") or {}).items() if str(v or "").strip()}
        falta = faltantes(familia, atributos)
        if falta:
            errores.append(f"{it.get('id')}: falta {', '.join(falta)}")
            continue
        nombre = armar_nombre(familia, atributos)
        c.execute("SELECT nombre FROM inv_materiales WHERE id = %s", (int(it["id"]),))
        fila = c.fetchone()
        if not fila:
            continue
        if fila[0] != nombre:
            c.execute("INSERT INTO inv_alias (material_id, texto, origen) VALUES (%s,%s,'nombre anterior') ON CONFLICT DO NOTHING",
                      (int(it["id"]), fila[0]))
        c.execute("""UPDATE inv_materiales SET nombre=%s, familia=%s, atributos=%s, categoria=%s,
                     nombre_anterior=COALESCE(nombre_anterior, %s) WHERE id=%s""",
                  (nombre, familia, _json.dumps(atributos), FAMILIAS[familia]["categoria"], fila[0], int(it["id"])))
        hechos += 1
    conn.commit()
    conn.close()
    return {"ok": True, "hechos": hechos, "errores": errores}
