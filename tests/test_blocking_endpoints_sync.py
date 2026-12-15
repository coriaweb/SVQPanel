"""Endpoints que hacen trabajo bloqueante largo deben ser `def`, no `async def`.

El panel corre con un solo worker de uvicorn: un `async def` que lanza un
proceso o comprime GB bloquea el event loop y deja el panel entero sin
responder. Como `def`, FastAPI los ejecuta en su pool de hilos.
"""

import inspect

from api.routes import domains


def test_estadisticas_goaccess_no_es_corrutina():
    assert not inspect.iscoroutinefunction(domains.domain_stats)


def test_descargar_sitio_no_es_corrutina():
    for fn in (domains.start_domain_site_download,
               domains.domain_site_download_status,
               domains.domain_site_download_file):
        assert not inspect.iscoroutinefunction(fn), fn.__name__
