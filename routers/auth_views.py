
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from auth import login_user, hash_password
from database import db
from limiter import limiter

router = APIRouter()
templates = Jinja2Templates(directory="templates")

@router.get("/admin", response_class=HTMLResponse)
def admin(request: Request):
    if request.session.get("username"):
        role = request.session.get("role")
        if role == "admin": return RedirectResponse("/", status_code=303)
        elif role == "jefe_tickets": return RedirectResponse("/tickets/admin", status_code=303)
        elif role == "operario": return RedirectResponse("/inicio_operario", status_code=303)
        elif role == "inventario": return RedirectResponse("/inventario", status_code=303)
        elif role == "compras": return RedirectResponse("/compras", status_code=303)
        elif role == "ventas": return RedirectResponse("/ventas", status_code=303)
        elif role == "seguimiento": return RedirectResponse("/seguimiento", status_code=303)
        return RedirectResponse("/", status_code=303)
        
    return templates.TemplateResponse(
        request=request, name="login.html", context={"request": request})

@router.post("/admin")
@limiter.limit("5/minute")
def admin_post(request: Request, user: str = Form(...), password: str = Form(...)):
    if login_user(request, user, password):
        if request.session.get("role") in ("operario", "jefe_produccion", "ventas") and request.session.get("debe_cambiar_password"):
            next_page = "/cambiar_password"
        else:
            next_page = request.query_params.get("next")
            
        if not next_page or next_page == "None":
            role = request.session.get("role")
            if role == "admin":
                next_page = "/"
            elif role == "jefe_tickets":
                next_page = "/tickets/admin"
            elif role == "operario":
                next_page = "/inicio_operario"
            elif role == "supervisor":
                next_page = "/produccion_en_proceso"
            elif role == "inventario":
                next_page = "/inventario"
            elif role == "compras":
                next_page = "/compras"
            elif role == "ventas":
                next_page = "/ventas"
            elif role == "seguimiento":
                next_page = "/seguimiento"
            else:
                next_page = "/"

        return RedirectResponse(next_page, status_code=303)

    return templates.TemplateResponse(
        request=request, name="login.html", context={"request": request, "error": "Usuario o contraseña incorrectos"}
    )

@router.get("/cambiar_password", response_class=HTMLResponse)
def cambiar_password_web(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="cambiar_password.html",
        context={"request": request, "error": ""},
    )

@router.post("/cambiar_password", response_class=HTMLResponse)
def cambiar_password_web_post(
    request: Request,
    nueva_password: str = Form(...),
    confirmar_password: str = Form(...),
    actual_password: str = Form(""),
):
    nueva_password = nueva_password.strip()
    confirmar_password = confirmar_password.strip()

    error = ""
    if not nueva_password:
        error = "Nuevo password requerido"
    elif len(nueva_password) < 4:
        error = "El password debe tener minimo 4 caracteres"
    elif nueva_password != confirmar_password:
        error = "Los passwords no coinciden"

    es_operario = request.session.get("role") == "operario"
    clave_usuario = "REPLACE(REPLACE(LOWER(username), ' ', ''), '.', '') = REPLACE(REPLACE(LOWER(%s), ' ', ''), '.', '')"
    if not error and not es_operario:
        # Admin y jefatura: piden la clave actual para cambiarla
        from auth import verify_password
        conn = db(); c = conn.cursor()
        c.execute(f"SELECT password FROM users WHERE {clave_usuario} AND COALESCE(activo, TRUE)", (request.session["username"],))
        fila = c.fetchone(); conn.close()
        if not fila or not verify_password(actual_password, fila[0]):
            error = "La clave actual no es correcta"

    if error:
        return templates.TemplateResponse(
            request=request,
            name="cambiar_password.html",
            context={"request": request, "error": error},
            status_code=400,
        )

    conn = db()
    c = conn.cursor()
    c.execute(
        """
        UPDATE users
        SET password = %s,
            debe_cambiar_password = FALSE
        WHERE """ + clave_usuario + """
          AND role = %s
        """,
        (hash_password(nueva_password), request.session["username"], request.session.get("role")),
    )
    conn.commit()
    conn.close()

    request.session["debe_cambiar_password"] = False
    return RedirectResponse("/registro_web" if es_operario else "/?clave=1", status_code=303)

@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/admin", status_code=303)


@router.get("/privacidad", response_class=HTMLResponse)
def politica_privacidad(request: Request):
    """Política de privacidad de Total Agro App (la pide la Play Store). Es pública."""
    return templates.TemplateResponse(request=request, name="privacidad.html", context={"request": request})
