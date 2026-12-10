import re
from fastapi import Request, Form
from fastapi.responses import RedirectResponse
from passlib.context import CryptContext
from database import db

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

def hash_password(password: str):
    return pwd_context.hash(password)

def verify_password(plain_password: str, hashed_password: str):
    return pwd_context.verify(plain_password, hashed_password)

# Jefe de producción (Paula): todo lo de producción, sin configuración, usuarios, precios ni compras
_PROD_EXACTAS = {"/", "/panel", "/produccion_en_proceso", "/wip", "/terminados", "/metricas", "/metricas_operarios",
                 "/informes_gerenciales", "/exportar_excel", "/crear_orden_web", "/sincronizar_ordenes_abiertas",
                 "/bonos", "/avisos", "/laminas", "/inventario/pedidos/crear"}
_PROD_PREFIJOS = ("/panel/", "/cerrar/", "/orden/", "/terminados/", "/metricas/", "/bonos/", "/avisos/", "/laminas/")


def ruta_produccion(path: str, method: str = "GET") -> bool:
    if path in _PROD_EXACTAS or path.startswith(_PROD_PREFIJOS):
        return True
    if path.startswith("/ventas/linea/") and path.endswith("/orden"):  # pasar una venta a producción
        return True
    # Pedidos por cliente y el detalle de cada venta: los consulta (las acciones de ventas siguen siendo de ventas)
    if method in ("GET", "HEAD") and (path == "/ventas/por_cliente" or re.fullmatch(r"/ventas/cotizacion/\d+", path)):
        return True
    # El inventario lo consulta, no lo modifica
    return (path == "/inventario" or path.startswith("/inventario/")) and method in ("GET", "HEAD")


def es_jefe_produccion(request: Request) -> bool:
    return (bool(request.session.get("username")) and request.session.get("role") == "jefe_produccion"
            and ruta_produccion(request.url.path, request.method))


def require_admin(request: Request):
    if not request.session.get("username"):
        return False
    return request.session.get("role") == "admin" or es_jefe_produccion(request)

def require_operario(request: Request):
    return (
        bool(request.session.get("username"))
        and request.session.get("role") == "operario"
        and bool(request.session.get("operario_id"))
    )

def require_jefe_tickets(request: Request):
    return bool(request.session.get("username")) and request.session.get("role") in ("admin", "jefe_tickets")

def login_user(request: Request, username: str, password: str):
    conn = db()
    c = conn.cursor()

    c.execute("""
        SELECT u.password, u.role, u.operario_id, o.nombre,
               COALESCE(u.debe_cambiar_password, FALSE)
        FROM users u
        LEFT JOIN operarios o ON o.id = u.operario_id
        WHERE REPLACE(REPLACE(LOWER(u.username), ' ', ''), '.', '') = REPLACE(REPLACE(LOWER(%s), ' ', ''), '.', '')
          AND COALESCE(u.activo, TRUE) = TRUE
    """, (username,))
    resultado = c.fetchone()
    conn.close()

    if resultado and verify_password(password, resultado[0]):
        request.session.clear()
        import secrets
        request.session["csrf_token"] = secrets.token_hex(32)
        request.session["username"] = username
        request.session["role"] = resultado[1]
        if resultado[2]:
            request.session["operario_id"] = resultado[2]
            request.session["operario_nombre"] = resultado[3]
        request.session["debe_cambiar_password"] = bool(resultado[4])
        return True

    return False
