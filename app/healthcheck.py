"""Healthcheck del container API.

Esiste come file invece di stare inline nel compose perché podman-compose 1.0.6
riscrive il comando dell'healthcheck e rompe le virgolette annidate di un
`python -c "..."`: il container risultava «unhealthy» pur rispondendo correttamente.
Un file senza argomenti da citare elimina il problema alla radice.

Vive dentro `app/` perché il Dockerfile copia una allowlist esplicita di percorsi:
un file alla radice del repo non entrerebbe nell'immagine.
"""

import sys
import urllib.request

URL = "http://127.0.0.1:8000/health"

try:
    with urllib.request.urlopen(URL, timeout=3) as response:
        sys.exit(0 if response.status == 200 else 1)
except Exception:
    sys.exit(1)
