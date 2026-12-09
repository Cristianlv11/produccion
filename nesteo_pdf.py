"""
Lee el reporte de nesteo que exporta el software de la láser («Nesting Info» / «Nesting Result N»).

De cada PDF saca:
- partes: cada pieza con su medida, el total que trae el nesteo («Part Qty») y su miniatura.
- hojas: cada lámina distinta del nesteo, cuántas veces se corta, su dibujo y cuántas piezas salen de UNA lámina.
  (Cada «Nesting Result N» es una lámina física; las que salen iguales se juntan.)
"""
import re

import pymupdf

ZOOM_HOJA = 2.0  # ~144 dpi: se ven bien las piezas sin que la imagen pese demasiado


def _nombre(texto) -> str:
    """El PDF parte los nombres largos en varias líneas a mitad de palabra: se pegan sin espacio."""
    t = str(texto or "").replace("\n", "")
    return re.sub(r"\s+", " ", t).strip()


def clave_pieza(texto) -> str:
    return re.sub(r"[^A-Z0-9]", "", _nombre(texto).upper())


def _entero(texto):
    t = re.sub(r"[^\d]", "", str(texto or ""))
    return int(t) if t else None


def _medida(texto) -> str:
    t = str(texto or "").replace("mm", "").strip()
    return re.sub(r"\s*x\s*", " x ", t)


def _png_xref(doc, xref):
    try:
        pix = pymupdf.Pixmap(doc, xref)
        if pix.n - pix.alpha >= 4:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
        return pix.tobytes("png")
    except Exception:  # noqa: BLE001 — una miniatura que no se pueda leer no impide cargar el nesteo
        return None


def _imagen_en(page, bbox):
    """xref de la imagen cuyo centro cae dentro de bbox (la miniatura de esa fila)."""
    x0, y0, x1, y1 = bbox
    for im in page.get_image_info(xrefs=True):
        bx0, by0, bx1, by1 = im["bbox"]
        cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
        if x0 - 2 <= cx <= x1 + 2 and y0 - 2 <= cy <= y1 + 2 and im.get("xref"):
            return im["xref"]
    return None


def _indices(fila, *nombres):
    """Posición de cada encabezado en la fila (None si no está)."""
    salida = []
    for n in nombres:
        salida.append(next((i for i, x in enumerate(fila) if x and _nombre(x).lower() == n.lower()), None))
    return salida


def _dibujo(page):
    """Recorta el dibujo de la lámina: entre el título «Nesting Result N» y la tabla «Material:»."""
    arriba, abajo = 88, None
    for b in page.get_text("blocks"):
        txt = b[4]
        if "Nesting Result" in txt or re.search(r"\d{4}/\d{2}/\d{2}", txt):
            arriba = max(arriba, b[3] + 10)  # deja fuera la raya del encabezado
        if txt.startswith("Material:") or "Total Cut Length:" in txt:
            abajo = b[1] if abajo is None else min(abajo, b[1])
    if abajo is None or abajo - arriba < 50:
        abajo = arriba + 360
    clip = pymupdf.Rect(28, arriba, page.rect.width - 28, abajo - 6)
    return page.get_pixmap(matrix=pymupdf.Matrix(ZOOM_HOJA, ZOOM_HOJA), clip=clip).tobytes("png")


def leer_nesteo(datos: bytes) -> dict:
    try:
        doc = pymupdf.open(stream=datos, filetype="pdf")
    except Exception:  # noqa: BLE001
        raise ValueError("No se pudo abrir el PDF")
    texto = "\n".join(p.get_text() for p in doc)
    if "Nesting" not in texto:
        raise ValueError("Este PDF no parece un reporte de nesteo de la láser (no dice «Nesting Info»)")
    material = (re.search(r"Material:\s*\n?(.+)", texto) or [None, ""])[1].strip()
    partes, hojas = {}, []
    hoja = None           # hoja que se está leyendo (sus piezas pueden seguir en la página siguiente)
    en_resultados = False
    col_info = None       # (orden, nombre, medida, total) de la tabla «Part Info»
    for page in doc:
        texto_pag = page.get_text()
        if "Nesting Result" in texto_pag:
            en_resultados = True
            num = re.search(r"Nesting Result\s*(\d+)", texto_pag)
            orden = int(num.group(1)) if num else len(hojas) + 1
            tam = re.search(r"Plate Size:\s*([\d.,]+ x [\d.,]+)", texto_pag)
            hoja = {"orden": orden, "imagen": _dibujo(page), "piezas": {}, "medida": _medida(tam.group(1)) if tam else "", "veces": 1}
            hojas.append(hoja)
        for t in page.find_tables().tables:
            filas = t.extract()
            for i, fila in enumerate(filas):
                textos = [_nombre(x) for x in fila] + [""] * 16  # relleno: no todas las filas traen todas las columnas
                if not en_resultados:
                    if "Part Name" in textos and "Part Qty" in textos:
                        # «Nested Qty»: lo que de verdad quedó acomodado en las láminas (las que no caben quedan en «Remained»)
                        col_info = tuple(_indices(fila, "Order", "Part Name", "Size(mm*mm)", "Nested Qty"))
                        continue
                    if col_info and None not in (col_info[1], col_info[3]):
                        nombre = textos[col_info[1]]
                        total = _entero(textos[col_info[3]])
                        if nombre and total and re.fullmatch(r"\d+", textos[col_info[0]] or ""):
                            k = clave_pieza(nombre)
                            mini = None
                            try:
                                xref = _imagen_en(page, t.rows[i].bbox)
                                mini = _png_xref(doc, xref) if xref else None
                            except IndexError:
                                pass
                            partes[k] = {"nombre": nombre, "medida": _medida(textos[col_info[2]]) if col_info[2] is not None else "",
                                         "total": total, "miniatura": mini}
                else:
                    # Fila de una lámina: «nombre | medida (…mm) | cantidad». Las columnas cambian entre páginas,
                    # así que se ubica la celda de la medida y se toma el nombre antes y la cantidad después.
                    if hoja is None:
                        continue
                    i_med = next((j for j, x in enumerate(textos) if re.fullmatch(r"[\d.,]+ x [\d.,]+ ?mm", x or "")), None)
                    if i_med is None:
                        continue
                    nombre = next((textos[j] for j in range(i_med - 1, -1, -1) if textos[j]), "")
                    cant = next((_entero(textos[j]) for j in range(i_med + 1, len(textos)) if re.fullmatch(r"\d+", textos[j] or "")), None)
                    if nombre and cant:
                        k = clave_pieza(nombre)
                        hoja["piezas"][k] = hoja["piezas"].get(k, 0) + cant
                        if k not in partes:
                            partes[k] = {"nombre": nombre, "medida": _medida(textos[i_med]), "total": None, "miniatura": None}
    if not hojas:
        raise ValueError("No encontré ninguna lámina («Nesting Result») en el PDF")
    # Los nombres de «Part Info» y de cada lámina se parten distinto: se unen por prefijo si no coinciden exacto
    claves = list(partes)
    for h in hojas:
        arregladas = {}
        for k, cant in h["piezas"].items():
            if k not in partes or partes[k]["total"] is None:
                igual = next((c for c in claves if partes[c]["total"] is not None and (c.startswith(k) or k.startswith(c))), None)
                if igual:
                    partes.pop(k, None) if partes.get(k, {}).get("total") is None and k != igual else None
                    k = igual
            arregladas[k] = arregladas.get(k, 0) + cant
        h["piezas"] = arregladas
    # Cada «Nesting Result» es una lámina física: las que salen iguales (mismas piezas) se juntan en una con «veces»
    juntas = []
    for h in hojas:
        if juntas and juntas[-1]["piezas"] == h["piezas"]:
            juntas[-1]["veces"] += 1
        else:
            juntas.append(h)
    hojas = juntas
    for i, h in enumerate(hojas, start=1):
        h["orden"] = i
    for k, p in partes.items():
        if p["total"] is None:
            p["total"] = sum(h["piezas"].get(k, 0) * h["veces"] for h in hojas)
    usadas = {k for h in hojas for k in h["piezas"]}
    partes = {k: p for k, p in partes.items() if k in usadas or p["total"]}
    return {"material": material, "partes": partes, "hojas": hojas}


def base_sugerida(partes: dict):
    """Para cuántas máquinas es el nesteo, deducido de los nombres: «… Q.2 …» = 2 por máquina, así que total / 2.
    Se toma el valor más repetido si lo comparte al menos la mitad de las piezas; si no, None (queda por confirmar)."""
    from collections import Counter
    cuenta = Counter()
    for p in partes.values():
        m = re.search(r"Q\s*[.,]?\s*(\d+)", p["nombre"])
        if m and int(m.group(1)) and p["total"]:
            cuenta[p["total"] / int(m.group(1))] += 1
    if not cuenta:
        return None
    valor, veces = cuenta.most_common(1)[0]
    return int(valor) if veces * 2 >= len(partes) and valor >= 1 and float(valor).is_integer() else None
