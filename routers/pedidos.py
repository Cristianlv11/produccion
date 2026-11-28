"""
Pedidos de material de producción al almacén, entregas de Carlos y descuento por actividad registrada.

Cómo cuadra el inventario (todo por orden y material):
- Paula pide los materiales de una orden: se calcula con la receta × cantidad de la orden (sin tercerizados).
- Carlos entrega desde el almacén: sale del stock como «Entrega» a la orden.
- Cada actividad registrada consume lo que dice la receta para esa actividad × cantidad hecha.
- Si producción consumió más de lo que Carlos le entregó a esa orden, la diferencia se descuenta sola del stock
  («Consumo en producción»). Si después Carlos entrega lo que ya estaba descontado, se devuelve ese descuento
  para no contarlo dos veces. Así el almacén siempre baja por max(entregado, consumido).
- Solo cuentan los registros hechos después de activar esto (no se descuenta la producción vieja).
"""
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from database import db
from routers.inventario import _num, _permitido, _plantilla, fmt
from routers.recetas import asegurar_schema_recetas
from utils_wpp import URL_APP, avisar_roles

router = APIRouter()


def asegurar_schema_pedidos(cursor):
    asegurar_schema_recetas(cursor)
    cursor.execute("CREATE TABLE IF NOT EXISTS inv_config(clave TEXT PRIMARY KEY, valor TEXT)")
    # Desde qué registro de producción se descuenta (los anteriores ya pasaron y no se tocan)
    cursor.execute("""INSERT INTO inv_config (clave, valor)
                      SELECT 'consumo_desde_registro', COALESCE(MAX(id), 0)::text FROM registros_produccion
                      ON CONFLICT (clave) DO NOTHING""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_pedidos(
            id SERIAL PRIMARY KEY,
            orden_id INTEGER NOT NULL UNIQUE REFERENCES ordenes(id) ON DELETE CASCADE,
            solicitado_por TEXT,
            nota TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_pedido_lineas(
            id SERIAL PRIMARY KEY,
            pedido_id INTEGER NOT NULL REFERENCES inv_pedidos(id) ON DELETE CASCADE,
            material_id INTEGER REFERENCES inv_materiales(id) ON DELETE SET NULL,
            descripcion TEXT,
            requerido NUMERIC NOT NULL,
            entregado NUMERIC NOT NULL DEFAULT 0
        )""")
    # Lo que ya se descontó del almacén por consumo sin entrega previa, por orden y material
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_consumos(
            orden_id INTEGER NOT NULL REFERENCES ordenes(id) ON DELETE CASCADE,
            material_id INTEGER NOT NULL REFERENCES inv_materiales(id) ON DELETE CASCADE,
            descontado NUMERIC NOT NULL DEFAULT 0,
            PRIMARY KEY (orden_id, material_id)
        )""")


def _consumo_y_entregas(cursor, orden_id=None):
    """{(orden, material): [consumido, entregado]} de las órdenes con registros nuevos o con entregas."""
    filtro = "AND r.orden_id = %s" if orden_id else ""
    cursor.execute(f"""
        SELECT r.orden_id, l.material_id, SUM(r.cantidad * l.cantidad)
        FROM registros_produccion r
        JOIN ordenes o ON o.id = r.orden_id
        JOIN recetas_lineas l ON l.maquina_id = o.maquina_id AND l.actividad_id = r.actividad_id
        WHERE r.id > (SELECT valor::int FROM inv_config WHERE clave = 'consumo_desde_registro')
          AND l.material_id IS NOT NULL AND NOT COALESCE(l.tercerizado, FALSE) AND COALESCE(r.cantidad, 0) > 0 {filtro}
        GROUP BY r.orden_id, l.material_id
    """, (orden_id,) if orden_id else ())
    datos = {(o, m): [c or Decimal(0), Decimal(0)] for o, m, c in cursor.fetchall()}
    filtro = "WHERE p.orden_id = %s" if orden_id else ""
    cursor.execute(f"""
        SELECT p.orden_id, pl.material_id, SUM(pl.entregado)
        FROM inv_pedido_lineas pl JOIN inv_pedidos p ON p.id = pl.pedido_id
        {filtro} {'AND' if filtro else 'WHERE'} pl.material_id IS NOT NULL
        GROUP BY p.orden_id, pl.material_id
    """, (orden_id,) if orden_id else ())
    for o, m, e in cursor.fetchall():
        datos.setdefault((o, m), [Decimal(0), Decimal(0)])[1] = e or Decimal(0)
    return datos


def sincronizar_consumos(cursor, orden_id=None, usuario="producción"):
    """Ajusta el stock para que el almacén baje por max(entregado, consumido) en cada orden y material."""
    asegurar_schema_pedidos(cursor)
    datos = _consumo_y_entregas(cursor, orden_id)
    filtro = "WHERE orden_id = %s" if orden_id else ""
    cursor.execute(f"SELECT orden_id, material_id, descontado FROM inv_consumos {filtro}", (orden_id,) if orden_id else ())
    ya = {(o, m): d for o, m, d in cursor.fetchall()}
    for clave in set(datos) | set(ya):
        consumido, entregado = datos.get(clave, [Decimal(0), Decimal(0)])
        debe = max(Decimal(0), consumido - entregado)
        delta = debe - ya.get(clave, Decimal(0))
        if delta == 0:
            continue
        o, m = clave
        cursor.execute("SELECT stock FROM inv_materiales WHERE id = %s FOR UPDATE", (m,))
        fila = cursor.fetchone()
        if not fila:
            continue
        nuevo = fila[0] - delta
        nota = (f"Consumo registrado en producción (sin entrega previa)" if delta > 0
                else "Se devuelve un consumo ya descontado: el material se entregó después")
        cursor.execute("""INSERT INTO inv_movimientos (material_id, tipo, cantidad, stock_despues, destino, nota, usuario)
                          VALUES (%s, 'consumo', %s, %s, %s, %s, %s)""", (m, -delta, nuevo, f"Orden {o}", nota, usuario))
        cursor.execute("UPDATE inv_materiales SET stock = %s WHERE id = %s", (nuevo, m))
        cursor.execute("""INSERT INTO inv_consumos (orden_id, material_id, descontado) VALUES (%s,%s,%s)
                          ON CONFLICT (orden_id, material_id) DO UPDATE SET descontado = EXCLUDED.descontado""", (o, m, debe))


def descontar_consumos_seguro(cursor, orden_id=None):
    """Para llamar justo después de guardar un registro de producción: si algo del inventario falla, el registro
    se guarda igual (el descuento se pone al día la próxima vez que alguien abra el inventario)."""
    cursor.execute("SAVEPOINT inv_consumos")
    try:
        sincronizar_consumos(cursor, orden_id)
        cursor.execute("RELEASE SAVEPOINT inv_consumos")
    except Exception as e:  # noqa: BLE001 — nunca debe tumbar el registro de producción
        cursor.execute("ROLLBACK TO SAVEPOINT inv_consumos")
        print("Inventario: no se pudo descontar el consumo:", e)


def resumen_pedidos(cursor):
    """{orden_id: {id, lineas, completas, sin_material}} para mostrar el estado en el panel de producción."""
    cursor.execute("""
        SELECT p.orden_id, p.id, COUNT(pl.id),
               COUNT(pl.id) FILTER (WHERE pl.entregado >= pl.requerido),
               COUNT(pl.id) FILTER (WHERE pl.material_id IS NULL)
        FROM inv_pedidos p LEFT JOIN inv_pedido_lineas pl ON pl.pedido_id = p.id GROUP BY p.orden_id, p.id""")
    return {r[0]: {"id": r[1], "lineas": r[2], "completas": r[3], "sin_material": r[4]} for r in cursor.fetchall()}


def _estado(lineas, completas):
    return "entregado" if lineas and completas >= lineas else ("parcial" if completas else "pendiente")


@router.post("/inventario/pedidos/crear")
async def crear_pedido(request: Request):
    """Producción pide los materiales de una orden (receta × cantidad). Si ya existe, devuelve el mismo."""
    _permitido(request)
    d = await request.json()
    orden_id = int(d.get("orden_id") or 0)
    conn = db()
    c = conn.cursor()
    asegurar_schema_pedidos(c)
    c.execute("SELECT id FROM inv_pedidos WHERE orden_id = %s", (orden_id,))
    fila = c.fetchone()
    if fila:
        conn.close()
        return {"ok": True, "id": fila[0]}
    c.execute("SELECT maquina_id, cantidad FROM ordenes WHERE id = %s", (orden_id,))
    orden = c.fetchone()
    if not orden:
        conn.close()
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    c.execute("""SELECT material_id, MIN(descripcion), SUM(cantidad) FROM recetas_lineas
                 WHERE maquina_id = %s AND NOT COALESCE(tercerizado, FALSE)
                 GROUP BY material_id, CASE WHEN material_id IS NULL THEN descripcion END""", (orden[0],))
    lineas = c.fetchall()
    if not lineas:
        conn.close()
        raise HTTPException(status_code=400, detail="Este producto todavía no tiene receta de materiales")
    c.execute("INSERT INTO inv_pedidos (orden_id, solicitado_por, nota) VALUES (%s,%s,%s) RETURNING id",
              (orden_id, request.session.get("username"), (d.get("nota") or "").strip()[:200] or None))
    pid = c.fetchone()[0]
    for material_id, desc, cant in lineas:
        c.execute("INSERT INTO inv_pedido_lineas (pedido_id, material_id, descripcion, requerido) VALUES (%s,%s,%s,%s)",
                  (pid, material_id, None if material_id else desc, cant * orden[1]))
    conn.commit()
    c.execute("SELECT nombre FROM maquinas WHERE id = %s", (orden[0],))
    avisar_roles(c, ["inventario"], f"📋 *Nuevo pedido de materiales* de {request.session.get('username')}: orden {orden_id} · "
                 f"{c.fetchone()[0]} × {orden[1]} ({len(lineas)} materiales).\n{URL_APP}/inventario/pedidos/{pid}",
                 excepto=request.session.get("username"))
    conn.close()
    return {"ok": True, "id": pid}


@router.get("/inventario/pedidos", response_class=HTMLResponse)
def ver_pedidos(request: Request, ver: str = "pendientes"):
    _permitido(request)
    conn = db()
    c = conn.cursor()
    sincronizar_consumos(c, usuario=request.session.get("username"))
    conn.commit()
    c.execute("""
        SELECT p.id, p.orden_id, m.nombre, o.cantidad, o.estado, p.creado, p.solicitado_por, o.nota,
               COUNT(pl.id), COUNT(pl.id) FILTER (WHERE pl.entregado >= pl.requerido),
               COUNT(pl.id) FILTER (WHERE pl.material_id IS NULL),
               COUNT(pl.id) FILTER (WHERE pl.material_id IS NOT NULL AND pl.entregado < pl.requerido AND i.stock < pl.requerido - pl.entregado)
        FROM inv_pedidos p JOIN ordenes o ON o.id = p.orden_id JOIN maquinas m ON m.id = o.maquina_id
        LEFT JOIN inv_pedido_lineas pl ON pl.pedido_id = p.id LEFT JOIN inv_materiales i ON i.id = pl.material_id
        GROUP BY p.id, m.nombre, o.cantidad, o.estado, o.nota ORDER BY p.creado DESC
    """)
    pedidos = []
    for r in c.fetchall():
        estado = _estado(r[8], r[9])
        if (ver == "pendientes") == (estado == "entregado"):
            continue
        pedidos.append({"id": r[0], "orden": r[1], "producto": r[2], "cantidad": r[3], "orden_estado": r[4],
                        "fecha": r[5].strftime("%d/%m/%Y"), "por": r[6] or "", "nota": r[7] or "", "lineas": r[8],
                        "completas": r[9], "sin_material": r[10], "sin_stock": r[11], "estado": estado})
    # Órdenes abiertas con receta y sin pedido (para pedir desde aquí también)
    c.execute("""SELECT o.id, m.nombre, o.cantidad, o.nota FROM ordenes o JOIN maquinas m ON m.id = o.maquina_id
                 WHERE o.estado <> 'CERRADA' AND COALESCE(o.cantidad, 0) < 9999
                   AND NOT EXISTS (SELECT 1 FROM inv_pedidos p WHERE p.orden_id = o.id)
                   AND EXISTS (SELECT 1 FROM recetas_lineas l WHERE l.maquina_id = o.maquina_id)
                 ORDER BY o.id DESC""")
    sin_pedido = [{"id": r[0], "producto": r[1], "cantidad": r[2], "nota": r[3] or ""} for r in c.fetchall()]
    conn.close()
    return _plantilla(request, "inventario_pedidos.html", {
        "pedidos": pedidos, "sin_pedido": sin_pedido, "ver": ver, "pestana": "pedidos"})


@router.get("/inventario/pedidos/{pedido_id}", response_class=HTMLResponse)
def ver_pedido(request: Request, pedido_id: int):
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_pedidos(c)
    c.execute("""SELECT p.id, p.orden_id, m.nombre, o.cantidad, o.estado, p.creado, p.solicitado_por, o.nota, o.maquina_id
                 FROM inv_pedidos p JOIN ordenes o ON o.id = p.orden_id JOIN maquinas m ON m.id = o.maquina_id
                 WHERE p.id = %s""", (pedido_id,))
    p = c.fetchone()
    if not p:
        conn.close()
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    sincronizar_consumos(c, p[1], usuario=request.session.get("username"))
    conn.commit()
    consumo = {m: v[0] for (o, m), v in _consumo_y_entregas(c, p[1]).items()}
    c.execute("""SELECT pl.id, pl.material_id, i.codigo, i.nombre, i.unidad, i.stock, i.ubicacion, pl.descripcion,
                        pl.requerido, pl.entregado
                 FROM inv_pedido_lineas pl LEFT JOIN inv_materiales i ON i.id = pl.material_id
                 WHERE pl.pedido_id = %s ORDER BY (pl.material_id IS NULL), (pl.entregado >= pl.requerido), i.ubicacion, i.nombre""",
              (pedido_id,))
    lineas = []
    for r in c.fetchall():
        falta = max(Decimal(0), r[8] - r[9])
        lineas.append({"id": r[0], "material_id": r[1], "codigo": r[2] or "", "nombre": r[3] or r[7] or "",
                       "unidad": r[4] or "und", "stock": r[5], "ubicacion": r[6] or "", "requerido": r[8],
                       "entregado": r[9], "falta": falta, "consumido": consumo.get(r[1], Decimal(0)) if r[1] else None,
                       "sugerido": min(falta, max(Decimal(0), r[5])) if r[1] and r[5] is not None else Decimal(0)})
    conn.close()
    for l in lineas:  # para el campo de entrega: sin separador de miles y con coma decimal
        l["sugerido_txt"] = f"{l['sugerido'].quantize(Decimal('0.01')).normalize():f}".replace(".", ",") if l["sugerido"] else ""
    completas = sum(1 for l in lineas if l["falta"] == 0)
    return _plantilla(request, "inventario_pedido.html", {
        "p": {"id": p[0], "orden": p[1], "producto": p[2], "cantidad": p[3], "orden_estado": p[4],
              "fecha": p[5].strftime("%d/%m/%Y"), "por": p[6] or "", "nota": p[7] or "", "maquina_id": p[8],
              "estado": _estado(len(lineas), completas)},
        "lineas": lineas, "completas": completas, "pestana": "pedidos",
        "faltan_stock": sum(1 for l in lineas if l["material_id"] and l["falta"] > max(Decimal(0), l["stock"] or 0))})


@router.post("/inventario/pedidos/{pedido_id}/entregar")
async def entregar(request: Request, pedido_id: int):
    """Carlos entrega materiales del pedido: {items: [{linea_id, cantidad}]}. Cada uno sale del stock como «Entrega»."""
    _permitido(request)
    d = await request.json()
    items = [x for x in d.get("items") or [] if str(x.get("cantidad") or "").strip() not in ("", "0")]
    if not items:
        raise HTTPException(status_code=400, detail="Escriba cuánto entrega de al menos un material")
    usuario = request.session.get("username")
    conn = db()
    c = conn.cursor()
    asegurar_schema_pedidos(c)
    c.execute("SELECT p.orden_id, m.nombre FROM inv_pedidos p JOIN ordenes o ON o.id = p.orden_id JOIN maquinas m ON m.id = o.maquina_id WHERE p.id = %s",
              (pedido_id,))
    fila = c.fetchone()
    if not fila:
        conn.close()
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    orden_id, producto = fila
    sin_stock = []
    for x in items:
        cant = _num(x.get("cantidad"))
        c.execute("""SELECT pl.material_id, i.stock, i.nombre FROM inv_pedido_lineas pl JOIN inv_materiales i ON i.id = pl.material_id
                     WHERE pl.id = %s AND pl.pedido_id = %s FOR UPDATE OF i""", (int(x["linea_id"]), pedido_id))
        l = c.fetchone()
        if not l:
            conn.close()
            raise HTTPException(status_code=400, detail="Ese material no está en el pedido o falta enlazarlo en la receta")
        material_id, stock, nombre = l
        if cant > stock:
            sin_stock.append(f"{nombre} (hay {fmt(stock)})")
        nuevo = stock - cant
        c.execute("""INSERT INTO inv_movimientos (material_id, tipo, cantidad, stock_despues, destino, nota, usuario)
                     VALUES (%s, 'entrega', %s, %s, %s, %s, %s)""",
                  (material_id, -cant, nuevo, f"Orden {orden_id} · {producto}", f"Pedido de materiales {pedido_id}", usuario))
        c.execute("UPDATE inv_materiales SET stock = %s WHERE id = %s", (nuevo, material_id))
        c.execute("UPDATE inv_pedido_lineas SET entregado = entregado + %s WHERE id = %s", (cant, int(x["linea_id"])))
    if sin_stock and not d.get("forzar"):
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=409, detail="No alcanza el stock de: " + ", ".join(sin_stock) + ". ¿Entregar de todas formas?")
    sincronizar_consumos(c, orden_id, usuario)
    conn.commit()
    c.execute("""SELECT p.solicitado_por, COUNT(pl.id), COUNT(pl.id) FILTER (WHERE pl.entregado >= pl.requerido)
                 FROM inv_pedidos p JOIN inv_pedido_lineas pl ON pl.pedido_id = p.id WHERE p.id = %s GROUP BY p.solicitado_por""", (pedido_id,))
    f = c.fetchone()
    if f and f[0]:
        avisar_roles(c, [], f"📦 *{usuario}* entregó materiales de la orden {orden_id} · {producto}: "
                     f"{f[2]} de {f[1]} completos.\n{URL_APP}/inventario/pedidos/{pedido_id}", excepto=usuario, usuarios=[f[0]])
    conn.close()
    return {"ok": True}


@router.post("/inventario/pedidos/{pedido_id}/actualizar")
def actualizar_pedido(request: Request, pedido_id: int):
    """Vuelve a enlazar las líneas del pedido con la receta (cuando Carlos enlazó materiales después de pedir)."""
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_pedidos(c)
    c.execute("""SELECT o.maquina_id, o.cantidad FROM inv_pedidos p JOIN ordenes o ON o.id = p.orden_id WHERE p.id = %s""", (pedido_id,))
    fila = c.fetchone()
    if not fila:
        conn.close()
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    maquina_id, cantidad = fila
    c.execute("""SELECT material_id, SUM(cantidad) FROM recetas_lineas WHERE maquina_id = %s AND material_id IS NOT NULL
                 AND NOT COALESCE(tercerizado, FALSE) GROUP BY material_id""", (maquina_id,))
    receta = dict(c.fetchall())
    c.execute("SELECT id, material_id, entregado FROM inv_pedido_lineas WHERE pedido_id = %s", (pedido_id,))
    actuales = c.fetchall()
    con_material = {m for _, m, _ in actuales if m}
    # Las líneas sin enlazar se cambian por las de la receta que ya están enlazadas
    c.execute("DELETE FROM inv_pedido_lineas WHERE pedido_id = %s AND material_id IS NULL AND entregado = 0", (pedido_id,))
    for mid, cant in receta.items():
        if mid in con_material:
            c.execute("UPDATE inv_pedido_lineas SET requerido = %s WHERE pedido_id = %s AND material_id = %s",
                      (cant * cantidad, pedido_id, mid))
        else:
            c.execute("INSERT INTO inv_pedido_lineas (pedido_id, material_id, requerido) VALUES (%s,%s,%s)",
                      (pedido_id, mid, cant * cantidad))
    c.execute("""INSERT INTO inv_pedido_lineas (pedido_id, descripcion, requerido)
                 SELECT %s, descripcion, SUM(cantidad) * %s FROM recetas_lineas
                 WHERE maquina_id = %s AND material_id IS NULL AND NOT COALESCE(tercerizado, FALSE) GROUP BY descripcion""",
              (pedido_id, cantidad, maquina_id))
    conn.commit()
    conn.close()
    return {"ok": True}
