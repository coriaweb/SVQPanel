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


def test_ningun_endpoint_async_sin_await():
    culpables = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        fn = route.endpoint
        if not inspect.iscoroutinefunction(fn):
            continue
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        if not any(isinstance(n, (ast.Await, ast.AsyncFor, ast.AsyncWith)) for n in ast.walk(tree)):
            culpables.append(f"{fn.__module__}.{fn.__name__} ({','.join(route.methods)} {route.path})")
    assert not culpables, "Endpoints async def sin await (pásalos a def):\n" + "\n".join(sorted(set(culpables)))


def test_estadisticas_y_descarga_no_son_corrutinas():
    for fn in (domains.domain_stats, domains.start_domain_site_download,
               domains.domain_site_download_status, domains.domain_site_download_file,
               domains.install_app):
        assert not inspect.iscoroutinefunction(fn), fn.__name__
