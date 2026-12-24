"""Configuração de produção (gunicorn).

    gunicorn -c gunicorn.conf.py wsgi:application

Notas:
- SQLite é lido com `mode=ro`; múltiplos workers funcionam bem para leitura.
- O rate limiter e o cache são em memória por processo. Com N workers, o
  limite efetivo é N × requests_per_minute. Se precisar de limite global,
  use Redis (ver backend/metricshub/cache.py).
- `preload_app` é o ajuste de maior retorno em hardware pequeno: a aplicação é
  importada no master e os workers herdam as páginas por fork (copy-on-write).
  Medido no Orange Pi (docs/05): 4 workers caem de 122 MB para 57 MB de PSS.
  Ressalva: com preload, cada worker tem seu próprio rate limiter e cache.
"""

import multiprocessing
import os

bind = f"{os.environ.get('METRICHUB_HOST', '0.0.0.0')}:{os.environ.get('METRICHUB_PORT', '7050')}"
# 2 workers bastam para uma ferramenta de leitura; cada worker custa ~4 MB com
# preload. Em hardware pequeno, mais workers só aumentam o balde do rate limit.
workers = int(os.environ.get("WEB_CONCURRENCY", min(2, (multiprocessing.cpu_count() or 2))))
preload_app = os.environ.get("GUNICORN_PRELOAD", "1") not in {"0", "false", "no"}
threads = int(os.environ.get("GUNICORN_THREADS", "4"))
worker_class = "gthread"
timeout = 60
graceful_timeout = 30
keepalive = 5
max_requests = 1_000          # recicla workers e limita vazamentos de memória
max_requests_jitter = 200
accesslog = "-"
errorlog = "-"
loglevel = os.environ.get("LOG_LEVEL", "info")
forwarded_allow_ips = os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
