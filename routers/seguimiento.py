"""Seguimiento de pedidos (Nilton): solo consulta.

Muestra los pedidos y ventas confirmados que no se han despachado, según cómo van en producción:
por programar (producción todavía no crea la orden), en producción (con el avance de la orden) y listos por despachar
(con lo que se espera para despacharlos: recogida, pago, transporte…). Abajo, lo despachado en los últimos 15 días.
No muestra precios ni deja cambiar nada: eso sigue siendo de ventas (Lina) y producción (Paula).
"""
from datetime import date

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from database import db
from routers.ventas import RECOGIDA, _estado_lineas, _resumen_produccion

router = APIRouter()

ROLES_SEGUIMIENTO = ("admin", "seguimiento", "ventas")
GRUPOS = [("programar", "📋 Por programar", "Confirmados; producción todavía no ha creado la orden."),
          ("produccion", "🔧 En producción", "Ya tienen orden de producción."),
          ("lista", "✅ Listos · por despachar", "Terminados en planta, pendientes de despacho o de que el cliente los recoja.")]


def _fecha(d):
    return d.strftime("%d/%m/%Y") if d else ""


@router.get("/seguimiento", response_class=HTMLResponse)
def ver_seguimiento(request: Request):
    if not (request.session.get("username") and request.session.get("role") in ROLES_SEGUIMIENTO):
        raise HTTPException(status_code=401, detail="Este usuario no puede ver el seguimiento")
    conn = db()
    c = conn.cursor()
    c.execute("""SELECT q.id, q.numero, COALESCE(q.tipo, 'cotizacion'), cl.nombre, cl.municipio, q.fecha_venta, q.fecha_entrega,
                        q.despachada, q.despacho_espera, q.despacho_fecha, q.solicitado_por, q.venta_nota
                 FROM ventas_cotizaciones q LEFT JOIN ventas_clientes cl ON cl.id = q.cliente_id
                 WHERE q.estado = 'venta' AND (q.despachada IS NULL OR q.despachada >= CURRENT_DATE - 15)
                 ORDER BY COALESCE(q.fecha_entrega, q.fecha_venta, q.fecha), q.numero""")
    hoy = date.today()
    pendientes, despachados = [], []
    for r in c.fetchall():
        lineas = _estado_lineas(c, r[0])
        prod = _resumen_produccion(lineas)
        p = {"numero": r[1], "tipo": "Pedido" if r[2] == "pedido" else "Venta", "cliente": r[3] or "(sin cliente)",
             "municipio": r[4] or "", "fecha_venta": _fecha(r[5]), "entrega": _fecha(r[6]),
             "atrasada": bool(r[6] and r[6] < hoy and not r[7]), "despachada": _fecha(r[7]),
             "espera": r[8] or "", "despacho_fecha": _fecha(r[9]), "recoge": r[8] == RECOGIDA,
             "solicitado_por": r[10] or "", "nota": r[11] or "",
             "grupo": "lista" if prod in ("lista", "sin_produccion") else prod,
             "lineas": [{"cantidad": l["cantidad"], "nombre": l["referencia"] or l["descripcion"], "detalle": l["descripcion"] if l["referencia"] else "",
                         "estado": l["produccion"], "orden_id": l["orden_id"], "porcentaje": int(l["porcentaje"] or 0)} for l in lineas]}
        (despachados if r[7] else pendientes).append(p)
    conn.close()
    grupos = [(clave, titulo, ayuda, [p for p in pendientes if p["grupo"] == clave]) for clave, titulo, ayuda in GRUPOS]
    despachados.sort(key=lambda p: p["despachada"][6:] + p["despachada"][3:5] + p["despachada"][:2], reverse=True)
    return request.app.state.templates.TemplateResponse(request=request, name="seguimiento.html", context={
        "request": request, "grupos": grupos, "despachados": despachados,
        "atrasados": sum(1 for p in pendientes if p["atrasada"]), "total": len(pendientes)})
