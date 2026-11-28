"""
Recetas (lista de materiales) de cada producto, por actividad: qué material se gasta, cuánto por unidad y en qué actividad.
Con esto, más adelante, al registrar una actividad se descuentan sus materiales del inventario.

Una línea puede estar «sin enlazar» (viene del Excel con la descripción, aún sin el material del inventario) o
«sin actividad» (se sabe que la máquina lo lleva pero no en qué paso se gasta): la pantalla las muestra para completarlas.
"""
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from database import db
from routers.inventario import _num, _permitido, _plantilla, asegurar_schema_inventario, fmt, pesos

router = APIRouter()


def asegurar_schema_recetas(cursor):
    asegurar_schema_inventario(cursor)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS recetas_lineas(
            id SERIAL PRIMARY KEY,
            maquina_id INTEGER NOT NULL REFERENCES maquinas(id) ON DELETE CASCADE,
            actividad_id INTEGER REFERENCES actividades(id) ON DELETE SET NULL,
            material_id INTEGER REFERENCES inv_materiales(id) ON DELETE SET NULL,
            descripcion TEXT,
            cantidad NUMERIC NOT NULL,
            tercerizado BOOLEAN DEFAULT FALSE,
            precio_ref NUMERIC,
            origen TEXT,
            nota TEXT,
            creado TIMESTAMP DEFAULT NOW()
        )""")


@router.get("/inventario/recetas", response_class=HTMLResponse)
def ver_productos(request: Request):
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_recetas(c)
    conn.commit()
    c.execute("""
        SELECT m.id, m.nombre, COUNT(l.id),
               COUNT(l.id) FILTER (WHERE l.material_id IS NULL),
               COUNT(l.id) FILTER (WHERE l.actividad_id IS NULL),
               COALESCE(SUM(l.cantidad * COALESCE(i.precio, l.precio_ref)), 0)
        FROM maquinas m
        LEFT JOIN recetas_lineas l ON l.maquina_id = m.id
        LEFT JOIN inv_materiales i ON i.id = l.material_id
        WHERE EXISTS (SELECT 1 FROM procesos p WHERE p.maquina_id = m.id AND COALESCE(p.activo, TRUE))
          -- En «maquinas» también hay áreas de trabajo que no son productos y no llevan receta
          AND m.nombre !~* '^(administrativo|apoyo|entrega|seguimiento)'
        GROUP BY m.id, m.nombre ORDER BY COUNT(l.id) DESC, m.nombre
    """)
    productos = [{"id": r[0], "nombre": r[1], "lineas": r[2], "sin_material": r[3], "sin_actividad": r[4], "costo": r[5]}
                 for r in c.fetchall()]
    conn.close()
    return _plantilla(request, "recetas.html", {"productos": productos, "pestana": "recetas"})


@router.get("/inventario/recetas/{maquina_id}", response_class=HTMLResponse)
def ver_receta(request: Request, maquina_id: int):
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_recetas(c)
    conn.commit()
    c.execute("SELECT nombre FROM maquinas WHERE id = %s", (maquina_id,))
    fila = c.fetchone()
    if not fila:
        conn.close()
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    c.execute("""SELECT a.id, a.nombre, p.nombre FROM actividades a JOIN procesos p ON p.id = a.proceso_id
                 WHERE p.maquina_id = %s AND COALESCE(p.activo, TRUE) AND COALESCE(a.activo, TRUE) ORDER BY p.id, a.id""", (maquina_id,))
    actividades = [{"id": r[0], "nombre": r[1], "proceso": r[2]} for r in c.fetchall()]
    c.execute("""
        SELECT l.id, l.actividad_id, l.material_id, i.codigo, i.nombre, i.unidad, i.precio, l.descripcion, l.cantidad,
               l.tercerizado, l.precio_ref, l.nota, i.stock
        FROM recetas_lineas l LEFT JOIN inv_materiales i ON i.id = l.material_id
        WHERE l.maquina_id = %s ORDER BY l.tercerizado, COALESCE(i.nombre, l.descripcion)
    """, (maquina_id,))
    lineas = []
    for r in c.fetchall():
        precio = r[6] if r[6] is not None else r[10]
        lineas.append({"id": r[0], "actividad_id": r[1], "material_id": r[2], "codigo": r[3] or "", "material": r[4] or "",
                       "unidad": r[5] or "und", "descripcion": r[7] or "", "cantidad": r[8], "tercerizado": r[9],
                       "precio": precio, "costo": (r[8] * precio) if precio is not None else None, "nota": r[11] or "",
                       "stock": r[12]})
    c.execute("""SELECT id, codigo, nombre, unidad FROM inv_materiales WHERE COALESCE(activo, TRUE) ORDER BY nombre""")
    materiales = [{"id": r[0], "codigo": r[1], "nombre": r[2], "unidad": r[3]} for r in c.fetchall()]
    conn.close()
    # Agrupar por proceso y actividad, en el orden del producto; lo que no tiene actividad va primero para completarlo
    grupos = [{"clave": "sin", "titulo": "Sin actividad asignada", "proceso": "", "lineas": [l for l in lineas if not l["actividad_id"]]}]
    for a in actividades:
        ls = [l for l in lineas if l["actividad_id"] == a["id"]]
        if ls:
            grupos.append({"clave": a["id"], "titulo": a["nombre"], "proceso": a["proceso"], "lineas": ls})
    total = sum((l["costo"] for l in lineas if l["costo"] is not None and not l["tercerizado"]), Decimal(0))
    total_terc = sum((l["costo"] for l in lineas if l["costo"] is not None and l["tercerizado"]), Decimal(0))
    return _plantilla(request, "receta.html", {
        "maquina_id": maquina_id, "producto": fila[0], "grupos": grupos, "actividades": actividades,
        "materiales": materiales, "total": total, "total_terc": total_terc, "lineas": lineas,
        "sin_material": sum(1 for l in lineas if not l["material_id"]),
        "sin_actividad": sum(1 for l in lineas if not l["actividad_id"]), "pestana": "recetas",
    })


@router.post("/inventario/recetas/linea")
async def guardar_linea(request: Request):
    """Crea o edita una línea: material, cantidad por unidad de producto y actividad donde se gasta."""
    _permitido(request)
    d = await request.json()
    cantidad = _num(d.get("cantidad"), "cantidad")
    material_id = int(d["material_id"]) if str(d.get("material_id") or "").strip() else None
    actividad_id = int(d["actividad_id"]) if str(d.get("actividad_id") or "").strip() else None
    conn = db()
    c = conn.cursor()
    asegurar_schema_recetas(c)
    if actividad_id:
        c.execute("""SELECT 1 FROM actividades a JOIN procesos p ON p.id = a.proceso_id WHERE a.id = %s AND p.maquina_id = %s""",
                  (actividad_id, int(d["maquina_id"])))
        if not c.fetchone():
            conn.close()
            raise HTTPException(status_code=400, detail="Esa actividad no es de este producto")
    if d.get("id"):
        c.execute("""UPDATE recetas_lineas SET material_id = COALESCE(%s, material_id), actividad_id = %s, cantidad = %s,
                     nota = %s WHERE id = %s""",
                  (material_id, actividad_id, cantidad, (d.get("nota") or "").strip()[:200] or None, int(d["id"])))
    else:
        if not material_id:
            conn.close()
            raise HTTPException(status_code=400, detail="Escoja el material")
        c.execute("""INSERT INTO recetas_lineas (maquina_id, actividad_id, material_id, cantidad, tercerizado, origen, nota)
                     VALUES (%s,%s,%s,%s,%s,'manual',%s)""",
                  (int(d["maquina_id"]), actividad_id, material_id, cantidad, bool(d.get("tercerizado")),
                   (d.get("nota") or "").strip()[:200] or None))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/inventario/recetas/linea/{linea_id}/borrar")
def borrar_linea(request: Request, linea_id: int):
    _permitido(request)
    conn = db()
    c = conn.cursor()
    c.execute("DELETE FROM recetas_lineas WHERE id = %s", (linea_id,))
    conn.commit()
    conn.close()
    return {"ok": True}
