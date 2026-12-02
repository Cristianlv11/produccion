"""
Nomenclatura estándar del inventario: cada familia tiene sus campos en un orden fijo y el nombre se arma solo.
Ej.: TORNILLO HEXAGONAL GALVANIZADO 3/8" x 1" RO G2.  Así todos escriben igual y las facturas se pueden cruzar.

- FAMILIAS: campos de cada familia (las opciones son sugerencias; se puede escribir otra).
- armar_nombre(familia, atributos): el nombre estándar.
- proponer(nombre): lee un nombre viejo y propone familia y campos (lo revisa Carlos antes de aplicarlo).
"""
import re
import unicodedata

DIAM = ['1/8"', '5/32"', '3/16"', '1/4"', '5/16"', '3/8"', '7/16"', '1/2"', '9/16"', '5/8"', '3/4"', '7/8"', '1"',
        'M4', 'M5', 'M6', 'M8', 'M10', 'M12']
LARGO = ['1/4"', '3/8"', '1/2"', '5/8"', '3/4"', '1"', '1 1/4"', '1 1/2"', '1 3/4"', '2"', '2 1/2"', '3"', '3 1/2"', '4"', '5"', '6"']
ACABADO = ["GALVANIZADO", "INOXIDABLE", "ZINCADO", "NEGRO", "PAVONADO"]

# clave, etiqueta, opciones, obligatorio, cómo va en el nombre ("{v}" o con prefijo/sufijo)
FAMILIAS = {
    "TORNILLO": {"categoria": "Tornillería", "campos": [
        ("cabeza", "Cabeza", ["HEXAGONAL", "ALLEN", "CARRUAJE", "ESTUFA", "CILINDRICO", "AVELLANADO", "AUTOPERFORANTE", "DRYWALL"], True, "{v}"),
        ("acabado", "Acabado", ACABADO, True, "{v}"),
        ("diametro", "Diámetro", DIAM, True, "{v}"),
        ("largo", "Largo", LARGO, True, "x {v}"),
        ("rosca", "Rosca", ["RO", "RF"], False, "{v}"),
        ("grado", "Grado", ["G2", "G5", "G8"], False, "{v}")]},
    "TUERCA": {"categoria": "Tornillería", "campos": [
        ("tipo", "Tipo", ["HEXAGONAL", "SEGURIDAD", "MARIPOSA", "CASTILLO", "CIEGA", "REMACHABLE"], True, "{v}"),
        ("acabado", "Acabado", ACABADO, True, "{v}"),
        ("diametro", "Diámetro", DIAM, True, "{v}"),
        ("rosca", "Rosca", ["RO", "RF"], False, "{v}"),
        ("grado", "Grado", ["G2", "G5", "G8"], False, "{v}")]},
    "ARANDELA": {"categoria": "Tornillería", "campos": [
        ("tipo", "Tipo", ["PLANA", "USS", "SAE"], False, "{v}"),
        ("acabado", "Acabado", ACABADO, True, "{v}"),
        ("diametro", "Diámetro", DIAM, True, "{v}")]},
    "GUASA": {"categoria": "Tornillería", "campos": [
        ("acabado", "Acabado", ACABADO, True, "{v}"),
        ("diametro", "Diámetro", DIAM, True, "{v}")]},
    "PRISIONERO": {"categoria": "Tornillería", "campos": [
        ("cabeza", "Cabeza", ["ALLEN", "CUADRADA"], True, "{v}"),
        ("acabado", "Acabado", ACABADO, False, "{v}"),
        ("diametro", "Diámetro", DIAM, True, "{v}"),
        ("largo", "Largo", LARGO, True, "x {v}")]},
    "REMACHE": {"categoria": "Tornillería", "campos": [
        ("material", "Material", ["ALUMINIO", "ACERO", "INOXIDABLE"], True, "{v}"),
        ("diametro", "Diámetro", ['1/8"', '5/32"', '3/16"', '1/4"'], True, "{v}"),
        ("largo", "Largo", LARGO, False, "x {v}")]},
    "LAMINA": {"categoria": "Láminas", "campos": [
        ("material", "Material", ["A36", "HR", "CR", "GALVANIZADA", "INOX 201", "INOX 304", "INOX 430"], True, "{v}"),
        ("espesor", "Espesor", ["0.9 mm", "1.2 mm", "1.5 mm", "2 mm", "3 mm", "4.5 mm", "6 mm", "9 mm", "CAL 16", "CAL 18", "CAL 20"], True, "{v}"),
        ("acabado", "Acabado", ["2B", "#4", "#4 PE", "PULIDA", "SIN ACABADO"], False, "{v}"),
        ("medida", "Medida", ["1220x2440", "1219x2438", "1500x3000", "1524x3048"], True, "{v}")]},
    "TUBO": {"categoria": "Aceros, tubos y ejes", "campos": [
        ("forma", "Forma", ["REDONDO", "CUADRADO", "RECTANGULAR"], True, "{v}"),
        ("material", "Material", ["ACERO", "GALVANIZADO", "INOX 304", "SCH 40"], True, "{v}"),
        ("medida", "Medida", ['1/2"', '3/4"', '1"', '1 1/2"', '2"', '4"', '6"'], True, "{v}"),
        ("espesor", "Calibre o espesor", ["CAL 16", "CAL 18", "2 mm", "3 mm"], False, "{v}"),
        ("largo", "Largo", ["6 m", "3 m"], False, "x {v}")]},
    "EJE": {"categoria": "Aceros, tubos y ejes", "campos": [
        ("forma", "Forma", ["REDONDO", "CUADRADO", "HEXAGONAL"], True, "{v}"),
        ("material", "Material", ["1018", "1020", "1045", "INOX 304"], True, "{v}"),
        ("diametro", "Diámetro", ['1/2"', '5/8"', '3/4"', '7/8"', '1"', '1 1/4"', '1 1/2"'], True, "{v}"),
        ("largo", "Largo", ["6 m", "1260 mm", "890 mm", "640 mm", "500 mm", "470 mm", "455 mm", "420 mm"], False, "x {v}")]},
    "PLATINA": {"categoria": "Aceros, tubos y ejes", "campos": [
        ("material", "Material", ["ACERO", "INOX 304", "GALVANIZADA"], True, "{v}"),
        ("ancho", "Ancho", ['1/2"', '3/4"', '1"', '1 1/2"', '2"'], True, "{v}"),
        ("espesor", "Espesor", ['1/8"', '3/16"', '1/4"'], True, "x {v}"),
        ("largo", "Largo", ["6 m"], False, "x {v}")]},
    "ANGULO": {"categoria": "Aceros, tubos y ejes", "campos": [
        ("material", "Material", ["ACERO", "INOX 304", "GALVANIZADO"], True, "{v}"),
        ("lado", "Lado", ['3/4"', '1"', '1 1/2"', '2"'], True, "{v}"),
        ("espesor", "Espesor", ['1/8"', '3/16"', '1/4"'], True, "x {v}"),
        ("largo", "Largo", ["6 m"], False, "x {v}")]},
    "CHUMACERA": {"categoria": "Rodamientos y transmisión", "campos": [
        ("tipo", "Tipo", ["PARED 2 HUECOS", "PARED 4 HUECOS", "PEDESTAL"], True, "{v}"),
        ("referencia", "Referencia", ["UCFL 204-12", "UCFL 205-14", "UCFL 205-16", "UCF 205-16", "UCP 205-16", "UCP 206-20", "UC 205-16"], True, "{v}"),
        ("eje", "Eje", ['3/4"', '7/8"', '1"', '1 1/4"'], False, "EJE {v}")]},
    "RODAMIENTO": {"categoria": "Rodamientos y transmisión", "campos": [
        ("referencia", "Referencia", ["6203", "6204", "6205", "6206", "6305"], True, "{v}"),
        ("sello", "Sello", ["2RS", "ZZ", "ABIERTO"], False, "{v}")]},
    "POLEA": {"categoria": "Rodamientos y transmisión", "campos": [
        ("material", "Material", ["ALUMINIO", "HIERRO"], False, "{v}"),
        ("diametro", "Diámetro", ['2"', '3"', '4"', '6"', '8"', '16"'], True, "{v}"),
        ("canales", "Canales", ["1 CANAL A", "2 CANALES A", "1 CANAL B"], False, "{v}"),
        ("eje", "Eje", ['5/8"', '3/4"', '7/8"', '1"'], False, "EJE {v}")]},
    "CORREA": {"categoria": "Rodamientos y transmisión", "campos": [
        ("tipo", "Tipo", ["A", "B", "3V"], True, "{v}"),
        ("numero", "Número", [], True, "{v}")]},
    "PINTURA": {"categoria": "Pintura y químicos", "campos": [
        ("tipo", "Tipo", ["POLIESTER EN POLVO", "ESMALTE", "PRIMER", "AEROSOL", "POLIURETANO", "ANTICORROSIVO"], True, "{v}"),
        ("color", "Color", ["NEGRO", "BLANCO", "ROJO", "VERDE", "AMARILLO", "GRIS", "NARANJA", "TRANSPARENTE"], True, "{v}"),
        ("acabado", "Acabado", ["BRILLANTE", "MATE", "SEMIBRILLANTE", "TEXTURIZADO"], False, "{v}"),
        ("presentacion", "Presentación", ["KG", "CAJA 25 KG", "GALON", "1/2 GALON", "1/4 GALON", "LATA 400 ML"], False, "{v}")]},
    "DISCO": {"categoria": "Herramientas y consumibles", "campos": [
        ("tipo", "Tipo", ["CORTE", "FLAP", "DESBASTE", "PULIR"], True, "{v}"),
        ("diametro", "Diámetro", ['4 1/2"', '7"', '9"', '14"'], True, "{v}"),
        ("grano", "Grano o espesor", ["G40", "G60", "G80", "G120", "1 mm", "1.6 mm"], False, "{v}")]},
    "BROCA": {"categoria": "Herramientas y consumibles", "campos": [
        ("material", "Material", ["HSS", "COBALTO", "CONCRETO", "ESCALONADA"], True, "{v}"),
        ("diametro", "Diámetro", DIAM[:13], True, "{v}")]},
    "MOTOR": {"categoria": "Eléctricos y motores", "campos": [
        ("tipo", "Tipo", ["ELECTRICO MONOFASICO", "ELECTRICO TRIFASICO", "GASOLINA", "DIESEL"], True, "{v}"),
        ("potencia", "Potencia", ["1/2 HP", "3/4 HP", "1 HP", "2 HP", "3 HP", "5.5 HP", "6.5 HP", "7 HP", "9 HP", "13 HP", "15 HP"], True, "{v}"),
        ("rpm", "RPM", ["1750 RPM", "3600 RPM"], False, "{v}"),
        ("marca", "Marca", [], False, "{v}")]},
}
ORDEN_FAMILIAS = list(FAMILIAS)


def sin_tildes(t: str) -> str:
    t = unicodedata.normalize("NFD", str(t or ""))
    return "".join(c for c in t if unicodedata.category(c) != "Mn")


def limpiar(v: str) -> str:
    """Valores en mayúsculas, sin tildes ni espacios de más; 3/8 -> 3/8" para medidas en pulgadas."""
    v = re.sub(r"\s+", " ", sin_tildes(v).upper()).strip()
    return v


FEMENINAS = {"TUERCA", "ARANDELA", "GUASA", "LAMINA", "CHUMACERA", "POLEA", "CORREA", "PINTURA", "BROCA", "PLATINA"}
FEMENINO = {"GALVANIZADO": "GALVANIZADA", "ZINCADO": "ZINCADA", "NEGRO": "NEGRA", "PAVONADO": "PAVONADA"}


def armar_nombre(familia: str, atributos: dict) -> str:
    fam = FAMILIAS[familia]
    partes = [familia]
    for clave, _, _, _, formato in fam["campos"]:
        v = limpiar(atributos.get(clave, ""))
        if familia in FEMENINAS:
            v = FEMENINO.get(v, v)  # «tuerca galvanizada», no «galvanizado»
        if v:
            partes.append(formato.replace("{v}", v))
    return " ".join(partes)


def faltantes(familia: str, atributos: dict):
    return [etq for clave, etq, _, oblig, _ in FAMILIAS[familia]["campos"] if oblig and not limpiar(atributos.get(clave, ""))]


# ---------- Leer un nombre viejo y proponer familia y campos ----------
DETECTAR = [("TORNILLO", r"\bto?r?nillos?\b|\btonillo"), ("PRISIONERO", r"\bprisioner"), ("TUERCA", r"\btuercas?\b"),
            ("ARANDELA", r"\barandelas?\b"), ("GUASA", r"\bguasas?\b|\bguaza"), ("REMACHE", r"\bremache"),
            ("LAMINA", r"\blaminas?\b"), ("CHUMACERA", r"\bchuma[cs]era|\bchumcera"), ("RODAMIENTO", r"\brodamiento"),
            ("POLEA", r"\bpoleas?\b"), ("CORREA", r"\bcorreas?\b"), ("DISCO", r"\bdisco|\bdisc\b"), ("BROCA", r"\bbrocas?\b"),
            ("MOTOR", r"\bmotor\b(?!\s*tools?\b)"), ("PINTURA", r"\bpintura|\baerosol|\bprimer\b|\bpoliester|\besmalte"),
            ("TUBO", r"\btub(o|os|eria)\b"), ("EJE", r"\beje\b|\bacero\s+redondo|\bredondo\b|\bacero\s+cuadrado"),
            ("PLATINA", r"\bplatina"), ("ANGULO", r"\bangulo")]
FRACC = r'\d+\s*/\s*\d+|\d+(?:[.,]\d+)?'


def _medidas(t):
    """Medidas en pulgadas en el orden en que aparecen: «1" 1/2» y «1 1/2» quedan como 1 1/2"."""
    t = re.sub(r'(\d)\s*"\s*(\d+/\d+)', r"\1 \2", t)
    t = re.sub(r'(\d)\s*-\s*(\d+/\d+)', r"\1 \2", t)
    t = re.sub(r'(\d)\.\s*(\d+/\d+)', r"\1 \2", t)
    salida = []
    # «G2 3/8» es grado 2 y diámetro 3/8, no 2 3/8: el número pegado a la g (o a °/º) no es medida
    for m in re.finditer(r'(?<![g°º\d])(\d+\s+\d+/\d+|\d+/\d+|\d+(?:[.,]\d+)?)(\s*(mm|"|pulg|m\b))?', t):
        val, unidad = m.group(1), (m.group(3) or "")
        salida.append((re.sub(r"\s+", " ", val), unidad))
    return salida


def proponer(nombre: str):
    """Devuelve (familia, atributos) o (None, {}) si no se reconoce."""
    t = sin_tildes(nombre).lower()
    fam = next((f for f, patron in DETECTAR if re.search(patron, t)), None)
    if not fam:
        return None, {}
    a = {}
    acab = ("INOXIDABLE" if re.search(r"\b(inox|noxid)", t) else "GALVANIZADO" if re.search(r"\b(galv|glav)", t) else
            "ZINCADO" if re.search(r"\bzinc", t) else "PAVONADO" if "pavonad" in t else "NEGRO" if re.search(r"\bnegr", t) else "")
    med = _medidas(t)
    pulg = [v + '"' for v, u in med if u in ('"', "pulg") or ("/" in v)]
    if fam in ("TORNILLO", "TUERCA", "ARANDELA", "GUASA", "PRISIONERO"):
        if acab:
            a["acabado"] = acab
        if fam == "TORNILLO":
            a["cabeza"] = ("ALLEN" if "allen" in t else "CARRUAJE" if "carruaje" in t else "ESTUFA" if "estufa" in t else
                           "CILINDRICO" if "cilindric" in t else "AVELLANADO" if "avellan" in t else "HEXAGONAL" if "hex" in t else "")
        if fam == "TUERCA":
            a["tipo"] = ("SEGURIDAD" if "segur" in t else "MARIPOSA" if "maripos" in t else "CASTILLO" if "castill" in t else
                         "CIEGA" if "ciega" in t else "HEXAGONAL")
        if fam == "PRISIONERO":
            a["cabeza"] = "ALLEN" if "allen" in t else "CUADRADA" if "cuadrad" in t else ""
        if fam == "ARANDELA":
            a["tipo"] = "USS" if "uss" in t else ("PLANA" if "plana" in t else "")
        m = re.search(r"\bm\s?(\d{1,2})\b", t)
        medidas = pulg or ([f"M{m.group(1)}"] if m else [])
        if medidas:
            a["diametro"] = medidas[0]
        if fam in ("TORNILLO", "PRISIONERO") and len(medidas) > 1:
            a["largo"] = medidas[1]
        if re.search(r"\bro\b|ordinari", t):
            a["rosca"] = "RO"
        elif re.search(r"\brf\b|rosca fina", t):
            a["rosca"] = "RF"
        g = re.search(r"g(?:°|º|rado)?\s?\.?\s?([258])\b", t)
        if g:
            a["grado"] = "G" + g.group(1)
    elif fam == "LAMINA":
        mat = re.search(r"\b(a\s?36|hr|cr|galvaniz\w*)\b", t)
        inox = re.search(r"\b(201|304|430)\b", t)
        a["material"] = ("INOX " + inox.group(1)) if inox else (limpiar(mat.group(1)).replace("A 36", "A36") if mat else "")
        if a["material"].startswith("GALVANIZ"):
            a["material"] = "GALVANIZADA"
        esp = re.search(r"(\d+(?:[.,]\d+)?)\s*mm\b", t)
        codigo = re.search(r"\b0?(\d)[.,]\s?(\d{2})\b", t) or re.search(r"\b0(\d)(\d{2})\b", t)
        if esp:
            a["espesor"] = esp.group(1).replace(",", ".").rstrip("0").rstrip(".") + " mm" if "." in esp.group(1).replace(",", ".") \
                else esp.group(1) + " mm"
        elif codigo:  # «00.90», «01.90» o «0090»: espesor en mm con dos decimales
            a["espesor"] = f"{int(codigo.group(1))}.{codigo.group(2)}".rstrip("0").rstrip(".") + " mm"
        cal = re.search(r"\bc(?:al)?-?\s?(\d{2})\b", t)
        if cal and not esp:
            a["espesor"] = "CAL " + cal.group(1)
        dims = re.findall(r"(\d{4})\s*[x\*]\s*(\d{4})", t.replace(" ", ""))
        if dims:
            a["medida"] = f"{dims[0][0]}x{dims[0][1]}"
        elif re.search(r"1[,.]2\s*m?\s*[x\*]\s*2[,.]4", t):
            a["medida"] = "1220x2440"
        a["acabado"] = "#4 PE" if re.search(r"#\s?4", t) and "pe" in t else ("#4" if re.search(r"#\s?4", t) else ("2B" if "2b" in t else ""))
    elif fam == "CHUMACERA":
        ref = re.search(r"\b(ucfl|ucf|ucp|uc)\s?-?\s?(\d{3})\s?-?\s?(\d{2})", t)
        if ref:
            a["referencia"] = f"{ref.group(1).upper()} {ref.group(2)}-{ref.group(3)}"
            a["tipo"] = {"UCFL": "PARED 2 HUECOS", "UCF": "PARED 4 HUECOS", "UCP": "PEDESTAL"}.get(ref.group(1).upper(), "")
        if "pedestal" in t:
            a["tipo"] = "PEDESTAL"
        if pulg:
            a["eje"] = pulg[-1]
    elif fam == "MOTOR":
        a["tipo"] = ("GASOLINA" if "gasolin" in t else "DIESEL" if "diesel" in t else
                     "ELECTRICO TRIFASICO" if "trifas" in t else "ELECTRICO MONOFASICO" if ("monofas" in t or "electric" in t) else "")
        hp = re.search(r"(\d+(?:[.,]\d+)?(?:\s?/\s?\d+)?)\s*hp", t)
        if hp:
            a["potencia"] = hp.group(1).replace(" ", "").replace(",", ".") + " HP"
        for marca in ("truper", "siemens", "weg", "rato", "honda", "pretul"):
            if marca in t:
                a["marca"] = marca.upper()
    elif fam == "BROCA":
        a["material"] = "COBALTO" if "cobalt" in t else ("CONCRETO" if "concret" in t else ("HSS" if "hss" in t else ""))
        if pulg:
            a["diametro"] = pulg[0]
    elif fam == "DISCO":
        a["tipo"] = "FLAP" if "flap" in t else ("CORTE" if "corte" in t else ("DESBASTE" if "desbast" in t else ""))
        d = re.search(r'(\d+\s?\d?/?\d*)\s*"', t)
        if d:
            a["diametro"] = d.group(1).strip() + '"'
        elif "115" in t:
            a["diametro"] = '4 1/2"'
        g = re.search(r"grano\s?(\d+)", t)
        if g:
            a["grano"] = "G" + g.group(1)
    elif fam == "EJE":
        a["forma"] = "CUADRADO" if "cuadrad" in t else ("HEXAGONAL" if "hexag" in t else "REDONDO")
        mat = re.search(r"\b(1018|1020|1045|304)\b", t)
        if mat:
            a["material"] = "INOX 304" if mat.group(1) == "304" else mat.group(1)
        if pulg:
            a["diametro"] = pulg[0]
        largo = re.search(r"(\d{3,4})\s*mm", t)
        if largo:
            a["largo"] = largo.group(1) + " mm"
        elif re.search(r"6\s*m(etros)?\b", t):
            a["largo"] = "6 m"
    elif fam == "TUBO":
        a["forma"] = "CUADRADO" if "cuadrad" in t else ("RECTANGULAR" if "rectang" in t else "REDONDO")
        a["material"] = "INOX 304" if "304" in t or "inox" in t else ("SCH 40" if "sch" in t else ("GALVANIZADO" if "galv" in t else "ACERO"))
        if pulg:
            a["medida"] = pulg[0]
    elif fam == "PINTURA":
        a["tipo"] = ("AEROSOL" if "aerosol" in t else "POLIESTER EN POLVO" if "poliester" in t else "PRIMER" if "primer" in t else
                     "POLIURETANO" if "poliuret" in t else "ESMALTE")
        for color in ("negro", "blanco", "rojo", "verde", "amarillo", "gris", "naranja", "transparente"):
            if color in t:
                a["color"] = color.upper()
                break
        a["acabado"] = ("SEMIBRILLANTE" if "semibrill" in t else "BRILLANTE" if "brill" in t else "MATE" if "mate" in t else "")
    return fam, {k: v for k, v in a.items() if v}


# ===================== Reconocer un texto libre (Excel, factura) como un material del inventario =====================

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
