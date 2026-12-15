"""Los endpoints solo pueden ser `async def` si de verdad esperan algo (`await`).

El panel corre con un solo worker de uvicorn. Un `async def` sin await se
ejecuta en el event loop: si lanza un proceso, consulta la red, comprime GB o
simplemente usa la sesión síncrona de SQLAlchemy, deja el panel ENTERO sin
responder mientras tanto (visto con «Descargar sitio», GoAccess, el
instalador de apps o `apt-get update`). Como `def`, FastAPI los ejecuta en su
pool de hilos. Si un endpoint necesita await (leer una subida, request.body)
y además hace trabajo pesado, ese trabajo va con run_in_threadpool.
"""

import ast
import inspect
import textwrap

from fastapi.routing import APIRoute

from api.main import app
from api.routes import domains


def iter_api_routes(routes, prefix=""):
    """(ruta completa, APIRoute) de toda la app. FastAPI >= 0.16x ya no aplana
    los routers incluidos en app.routes: los deja como _IncludedRouter (con el
    router original y su prefijo), así que hay que bajar a ellos."""
    for r in routes:
        if isinstance(r, APIRoute):
            yield prefix + r.path, r
        elif hasattr(r, "original_router") and hasattr(r, "include_context"):
            yield from iter_api_routes(r.original_router.routes,
                                       prefix + (r.include_context.prefix or ""))


def test_recorre_todas_las_rutas():
    # Si FastAPI vuelve a cambiar cómo guarda los routers, el test de abajo
    # quedaría vacío y pasaría sin comprobar nada.
    assert len(list(iter_api_routes(app.routes))) > 300


def test_ningun_endpoint_async_sin_await():
    culpables = []
    for path, route in iter_api_routes(app.routes):
        fn = route.endpoint
        if not inspect.iscoroutinefunction(fn):
            continue
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        if not any(isinstance(n, (ast.Await, ast.AsyncFor, ast.AsyncWith)) for n in ast.walk(tree)):
            culpables.append(f"{fn.__module__}.{fn.__name__} ({','.join(route.methods)} {path})")
    assert not culpables, "Endpoints async def sin await (pásalos a def):\n" + "\n".join(sorted(set(culpables)))


def test_estadisticas_y_descarga_no_son_corrutinas():
    for fn in (domains.domain_stats, domains.start_domain_site_download,
               domains.domain_site_download_status, domains.domain_site_download_file,
               domains.install_app):
        assert not inspect.iscoroutinefunction(fn), fn.__name__
