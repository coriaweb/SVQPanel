#!/bin/bash
# 0183-cache-estaticos-en-aplicaciones.sh
#
# Caché de navegador para los estáticos de los dominios de tipo «Aplicación».
#
# El vhost de una aplicación (nginx sirve public/ desde disco y pasa el resto al
# proceso) no ponía caducidad a CSS/JS, fuentes e imágenes: cada visita volvía
# a pedirlos y Lighthouse marcaba «Usar tiempos de vida de caché eficientes».
# Los vhosts PHP ya llevaban 30 días. Caso: kellerrust.svqhost.com (.220),
# 8 dic 2026.
#
# El fix de código (scripts/utils.generate_nginx_config, modo app_proxy) lo
# añade a los vhosts nuevos; este update regenera los que ya existen (solo los
# de aplicaciones: los de las webs PHP no cambian y no se tocan). Solo
# invoca código del panel: no hace falta nada en install.sh. Idempotente.

set -u

echo "-> 0183: cache de estaticos en los vhosts de aplicaciones..."

if [ ! -x /opt/svqpanel/venv/bin/python ]; then
    echo "  . venv no encontrado; se omite"
    echo "OK 0183: sin cambios"
    exit 0
fi

cd /opt/svqpanel && /opt/svqpanel/venv/bin/python -m api.cli regenerate_all_vhosts --apps-only 2>&1 | tail -1

if nginx -t >/dev/null 2>&1; then
    systemctl reload nginx >/dev/null 2>&1 || true
    echo "  OK nginx recargado"
else
    echo "  WARN nginx -t fallo; NO se recarga (revisar config)"
    nginx -t 2>&1 | tail -3
fi

echo "OK 0183: vhosts de aplicaciones regenerados"
exit 0
