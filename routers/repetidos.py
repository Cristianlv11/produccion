"""Materiales repetidos en el inventario (Carlos): el mismo material creado varias veces con nombres distintos.

Se agrupan por lo que dice el nombre (familia y medidas: «Arandela Galvaniza 1/4» y «Arandelas Galvanizadas 1/4»),
y Carlos decide: «Son el mismo» los une en el que escoja, o «Son distintos» y el grupo no vuelve a salir.
Al unir: se suma el stock, todo lo que apuntaba al repetido (movimientos, recetas, pedidos, consumos, compras) pasa
al que queda, y el nombre viejo queda como alias para que las facturas y los Excel lo sigan reconociendo.
El repetido no se borra: queda inactivo con una nota «Unido a …».
"""
import re
from decimal import Decimal
from itertools import combinations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from database import db
from routers.inventario import _permitido, _plantilla, fmt
from routers.nomenclatura import firma, limpiar

router = APIRouter()

# Tablas que guardan el material; al unir, pasan al que queda
TABLAS_MATERIAL = ["inv_movimientos", "inv_pedido_lineas", "recetas_lineas", "compras_oc_lineas",
                   "compras_solicitudes", "compras_recepcion_lineas"]


def asegurar_schema_repetidos(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inv_distintos(
            a INTEGER NOT NULL REFERENCES inv_materiales(id) ON DELETE CASCADE,
            b INTEGER NOT NULL REFERENCES inv_materiales(id) ON DELETE CASCADE,
            usuario TEXT,
            creado TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (a, b)
        )""")


def _palabras_clave(nombre):
    """Para lo que no tiene familia reconocida: las palabras del nombre en singular, sin tildes ni orden."""
    t = re.sub(r"[^A-Z0-9/ ]", " ", limpiar(nombre))
    palabras = []
    for w in t.split():
        if len(w) > 3 and w.endswith("ES") and not w[-3].isdigit():
            w = w[:-2]
        elif len(w) > 3 and w.endswith("S"):
            w = w[:-1]
        palabras.append(w)
    return " ".join(sorted(palabras))


def clave_repetido(nombre):
    """Dos materiales con la misma clave probablemente son el mismo. Galvanizado y zincado se tratan igual
    (Kari: «tuerca galvanizada 3/8» y «tuerca zincada 3/8» son la misma); inoxidable no."""
    fam, at = firma(nombre)
    if fam and at.get("diametro"):
        partes = [fam]
        for k in ("diametro", "largo", "espesor", "referencia", "potencia"):
            if at.get(k):
                partes.append(f"{k}={at[k]}")
        for k in ("tipo", "cabeza"):
            if at.get(k) and at[k] not in ("HEXAGONAL", "PLANA"):
                partes.append(f"{k}={at[k]}")
        if at.get("acabado") == "INOXIDABLE":
            partes.append("INOX")
        # Grado 2 y rosca ordinaria son lo normal (casi nunca se escriben); grado 5/8 o rosca fina son otra pieza
        if at.get("grado") in ("G5", "G8"):
            partes.append(at["grado"])
        if at.get("rosca") == "RF":
            partes.append("RF")
        return "|".join(partes)
    return "w:" + _palabras_clave(nombre)


def grupos_repetidos(c):
    c.execute("""SELECT id, codigo, nombre, stock, unidad, categoria, precio, stock_minimo FROM inv_materiales
                 WHERE COALESCE(activo, TRUE) ORDER BY nombre""")
    por_clave = {}
    for r in c.fetchall():
        m = {"id": r[0], "codigo": r[1] or "", "nombre": r[2], "stock": r[3] or Decimal(0), "unidad": r[4] or "und",
             "categoria": r[5] or "", "precio": r[6], "minimo": r[7]}
        por_clave.setdefault(clave_repetido(r[2]), []).append(m)
    c.execute("SELECT a, b FROM inv_distintos")
    distintos = {(a, b) for a, b in c.fetchall()}
    grupos = []
    for clave, mats in por_clave.items():
        if len(mats) < 2:
            continue
        ids = sorted(m["id"] for m in mats)
        # Si Carlos ya dijo que todos son distintos entre sí, no vuelve a salir
        if all((a, b) in distintos for a, b in combinations(ids, 2)):
            continue
        # Usos de cada uno, para que vea cuál conviene dejar
        for m in mats:
            c.execute("""SELECT (SELECT COUNT(*) FROM inv_movimientos WHERE material_id = %s),
                                (SELECT COUNT(*) FROM recetas_lineas WHERE material_id = %s)""", (m["id"], m["id"]))
            m["movimientos"], m["recetas"] = c.fetchone()
        # Sugerido para quedar: el que más se usa (recetas, luego movimientos), luego el de más stock
        mats.sort(key=lambda m: (-m["recetas"], -m["movimientos"], -m["stock"], m["id"]))
        grupos.append({"clave": clave, "materiales": mats, "unidades": len({m["unidad"].lower() for m in mats}) > 1})
    grupos.sort(key=lambda g: g["materiales"][0]["nombre"].lower())
    return grupos


@router.get("/inventario/repetidos", response_class=HTMLResponse)
def ver_repetidos(request: Request):
    _permitido(request)
    conn = db()
    c = conn.cursor()
    asegurar_schema_repetidos(c)
    conn.commit()
    grupos = grupos_repetidos(c)
    conn.close()
    return _plantilla(request, "inventario_repetidos.html", {"grupos": grupos, "pestana": "repetidos"})


@router.post("/inventario/repetidos/distintos")
async def marcar_distintos(request: Request):
    """Los materiales del grupo no son el mismo: el grupo no vuelve a salir."""
    _permitido(request)
    d = await request.json()
    ids = sorted({int(x) for x in d.get("ids") or []})
    if len(ids) < 2:
        raise HTTPException(status_code=400, detail="Faltan los materiales")
    conn = db()
    c = conn.cursor()
    asegurar_schema_repetidos(c)
    for a, b in combinations(ids, 2):
        c.execute("INSERT INTO inv_distintos (a, b, usuario) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                  (a, b, request.session.get("username")))
    conn.commit()
    conn.close()
    return {"ok": True}


@router.post("/inventario/repetidos/unir")
async def unir_materiales(request: Request):
    """Une los repetidos en el que queda: suma el stock y pasa todo lo que los usaba. Todo o nada."""
    _permitido(request)
    d = await request.json()
    queda = int(d.get("queda") or 0)
    unir = sorted({int(x) for x in d.get("unir") or []} - {queda})
    if not queda or not unir:
        raise HTTPException(status_code=400, detail="Escoja con cuál se queda y marque al menos otro que sea el mismo")
    usuario = request.session.get("username")
    conn = db()
    c = conn.cursor()
    try:
        c.execute("""SELECT id, codigo, nombre, stock, unidad, precio, stock_minimo, peso_gr, nombre_anterior
                     FROM inv_materiales WHERE id = ANY(%s) AND COALESCE(activo, TRUE) ORDER BY id FOR UPDATE""",
                  ([queda] + unir,))
        filas = {r[0]: r for r in c.fetchall()}
        if queda not in filas or any(u not in filas for u in unir):
            raise HTTPException(status_code=400, detail="Alguno de esos materiales ya no está: recargue la página")
        k = filas[queda]
        for u in unir:
            if (filas[u][4] or "und").strip().lower() != (k[4] or "und").strip().lower():
                raise HTTPException(status_code=400, detail=f"«{filas[u][2]}» se cuenta en {filas[u][4]} y «{k[2]}» en {k[4]}: "
                                    "no se pueden sumar. Corrija la unidad primero o márquelos como distintos")
        stock = k[3] or Decimal(0)
        precio, minimo, peso = k[5], k[6], k[7]
        for u in unir:
            m = filas[u]
            stock += m[3] or Decimal(0)
            precio = precio if precio is not None else m[5]
            minimo = minimo if minimo is not None else m[6]
            peso = peso if peso is not None else m[7]
            for t in TABLAS_MATERIAL:
                c.execute(f"UPDATE {t} SET material_id = %s WHERE material_id = %s", (queda, u))
            # Consumos por orden: si los dos tenían en la misma orden, se suman
            c.execute("""INSERT INTO inv_consumos (orden_id, material_id, descontado)
                         SELECT orden_id, %s, descontado FROM inv_consumos WHERE material_id = %s
                         ON CONFLICT (orden_id, material_id) DO UPDATE SET descontado = inv_consumos.descontado + EXCLUDED.descontado""",
                      (queda, u))
            c.execute("DELETE FROM inv_consumos WHERE material_id = %s", (u,))
            # Alias: los del repetido pasan al que queda, y su nombre (y el anterior) también
            c.execute("""INSERT INTO inv_alias (material_id, texto, origen)
                         SELECT %s, texto, origen FROM inv_alias WHERE material_id = %s ON CONFLICT DO NOTHING""", (queda, u))
            c.execute("DELETE FROM inv_alias WHERE material_id = %s", (u,))
            for texto in {m[2], m[8]} - {None, "", k[2]}:
                c.execute("INSERT INTO inv_alias (material_id, texto, origen) VALUES (%s,%s,'unido') ON CONFLICT DO NOTHING",
                          (queda, texto))
            c.execute("""UPDATE inv_materiales SET activo = FALSE, stock = 0,
                         nota = TRIM(COALESCE(nota, '') || ' · Unido a ' || %s || ' (' || %s || ')') WHERE id = %s""",
                      (k[1] or str(queda), k[2], u))
            # Queda en el historial del que queda, con lo que sumó
            c.execute("""INSERT INTO inv_movimientos (material_id, tipo, cantidad, stock_despues, nota, usuario)
                         VALUES (%s,'ajuste',%s,%s,%s,%s)""",
                      (queda, m[3] or 0, stock, f"Unido con {m[1] or ''} «{m[2]}» (era el mismo material)", usuario))
        c.execute("UPDATE inv_materiales SET stock = %s, precio = %s, stock_minimo = %s, peso_gr = %s WHERE id = %s",
                  (stock, precio, minimo, peso, queda))
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"ok": True, "stock": fmt(stock), "unidos": len(unir)}
