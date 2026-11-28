"""
Carga las recetas (materiales por unidad) desde el Excel de balanceo.

Uso:
    python scripts/importar_recetas.py BALANCEO.xlsx [--db URL] [--reemplazar] [--probar]

- Hojas «costo maquinas» (materiales) y «costo tercerizado maquina» (tercerizados): 7 bloques de 5 columnas,
  título del producto en la fila 1 y líneas desde la fila 3 (descripción, cantidad, precio, total).
- Cada línea se enlaza con el material del inventario cuando el nombre estándar coincide (misma familia y mismas
  medidas); si no, queda «sin enlazar» con la descripción del Excel para que Carlos la enlace en pantalla.
- Las líneas con cantidad 0 se omiten (en el Excel son opciones que esa máquina no lleva).
- Todas quedan «sin actividad»: en qué paso se gasta cada material se define en la pantalla de la receta.
- --reemplazar: borra antes las líneas que vinieron de este Excel (origen «balanceo»); las manuales se respetan.
- --probar: solo muestra el resumen, no escribe nada.
"""
import argparse
import os
import re
import sys
from decimal import Decimal, InvalidOperation

import openpyxl
import psycopg2

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from routers.nomenclatura import armar_nombre, limpiar, proponer  # noqa: E402
from routers.recetas import asegurar_schema_recetas  # noqa: E402

# Título del bloque en el Excel → palabras que debe tener el nombre del producto en la tabla maquinas
PRODUCTOS = [
    ("DESPULPADORA 2 1/2", ["despulpadora", "2.5"]),
    ("DESPULPADORA 3 1/2", ["despulpadora", "3.5"]),
    ("PICA PASTO TPPJ", ["picapasto", "junior"]),
    ("PICA PASTO MOTOR ACOPLADO", ["picapasto", "acoplado"]),
    ("MODULO SEMINTEGRADO 2 1/2", ["semintegrado", "2.5"]),
    ("MODULO SEMINTEGRADO 3 1/2", ["semintegrado", "3.5"]),
    ("LAVADORA LH", ["lavador", "lh"]),
]


def numero(v):
    try:
        return Decimal(str(v).replace(",", ".")) if v not in (None, "") else None
    except InvalidOperation:
        return None


def clave_producto(titulo):
    t = limpiar(titulo)
    return next((k for k, _ in PRODUCTOS if k in t), None)


def leer_bloques(wb):
    """{titulo_excel: [(descripcion, cantidad, precio, tercerizado)]}"""
    salida = {}
    for hoja, terc in (("costo maquinas", False), ("costo tercerizado maquina", True)):
        ws = wb[hoja]
        for col in range(1, ws.max_column + 1, 5):
            clave = clave_producto(ws.cell(1, col).value or "")
            if not clave:
                continue
            for fila in range(3, ws.max_row + 1):
                desc = re.sub(r"\s+", " ", str(ws.cell(fila, col).value or "")).strip()
                cant, precio = numero(ws.cell(fila, col + 1).value), numero(ws.cell(fila, col + 2).value)
                if not desc or not cant:
                    continue
                salida.setdefault(clave, []).append((desc.replace("ϕ", "Ø"), cant, precio, terc))
    return salida


def firma(nombre):
    fam, at = proponer(nombre)
    return fam, {k: v for k, v in at.items() if v}


def buscar_material(desc, materiales, por_nombre):
    """Devuelve el id del material del inventario que corresponde a la descripción del Excel, o None."""
    exacto = por_nombre.get(limpiar(desc))
    if exacto:
        return exacto
    fam, at = firma(desc)
    # La familia debe ser lo primero que dice la descripción («PERILLA ... CON EJE» no es un eje)
    if not fam or not at or firma(" ".join(limpiar(desc).split()[:2]))[0] != fam:
        return None
    estandar = armar_nombre(fam, at)
    if estandar in por_nombre:
        return por_nombre[estandar]
    # Misma familia y medidas: todo lo que ambos dicen debe coincidir, y las medidas principales deben estar en ambos
    principales = [k for k in ("diametro", "largo", "referencia", "espesor", "potencia", "acabado") if k in at]
    mejores, puntos = [], -1
    for mid, mfam, mat in materiales:
        if mfam != fam or any(mat.get(k) != at[k] for k in principales):
            continue
        if any(k in mat and mat[k] != v for k, v in at.items()):
            continue
        p = sum(1 for k in at if k in mat)
        if p > puntos:
            mejores, puntos = [mid], p
        elif p == puntos:
            mejores.append(mid)
    return mejores[0] if len(mejores) == 1 and principales else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("excel")
    ap.add_argument("--db", default=os.environ.get("DATABASE_URL"))
    ap.add_argument("--reemplazar", action="store_true")
    ap.add_argument("--probar", action="store_true")
    args = ap.parse_args()

    bloques = leer_bloques(openpyxl.load_workbook(args.excel, data_only=True))
    conn = psycopg2.connect(args.db)
    c = conn.cursor()
    asegurar_schema_recetas(c)

    c.execute("SELECT id, nombre FROM maquinas")
    maquinas = c.fetchall()
    c.execute("SELECT id, nombre FROM inv_materiales WHERE COALESCE(activo, TRUE)")
    filas = c.fetchall()
    c.execute("SELECT material_id, texto FROM inv_alias")
    alias = c.fetchall()
    por_nombre = {limpiar(n): i for i, n in filas}
    por_nombre.update({limpiar(t): i for i, t in alias})
    materiales = [(i, *firma(n)) for i, n in filas]
    nombres = dict(filas)

    total_lineas = total_enlazadas = 0
    for clave, palabras in PRODUCTOS:
        lineas = bloques.get(clave, [])
        maq = [m for m in maquinas if all(p in limpiar(m[1]).lower() for p in palabras)]
        if len(maq) != 1:
            print(f"!! {clave}: no encontré un único producto con {palabras} (encontré {[m[1] for m in maq]}); se omite")
            continue
        maquina_id = maq[0][0]
        print(f"\n== {clave} → {maq[0][1]} (id {maquina_id}): {len(lineas)} líneas")
        if args.reemplazar and not args.probar:
            c.execute("DELETE FROM recetas_lineas WHERE maquina_id = %s AND origen = 'balanceo'", (maquina_id,))
        elif not args.reemplazar:
            c.execute("SELECT COUNT(*) FROM recetas_lineas WHERE maquina_id = %s AND origen = 'balanceo'", (maquina_id,))
            if c.fetchone()[0]:
                print("   ya tiene líneas del Excel; use --reemplazar para cargarlas de nuevo. Se omite.")
                continue
        for desc, cant, precio, terc in lineas:
            mid = None if terc else buscar_material(desc, materiales, por_nombre)
            total_lineas += 1
            total_enlazadas += bool(mid)
            print(f"   {'✓' if mid else '·'} {cant:>6} {desc[:60]:<60} {('→ ' + nombres[mid][:45]) if mid else ''}")
            if not args.probar:
                c.execute("""INSERT INTO recetas_lineas (maquina_id, material_id, descripcion, cantidad, tercerizado, precio_ref, origen)
                             VALUES (%s,%s,%s,%s,%s,%s,'balanceo')""", (maquina_id, mid, desc, cant, terc, precio))
    print(f"\nTotal: {total_lineas} líneas, {total_enlazadas} enlazadas al inventario")
    if args.probar:
        conn.rollback()
        print("(prueba: no se guardó nada)")
    else:
        conn.commit()
    conn.close()


if __name__ == "__main__":
    main()
