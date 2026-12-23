# gunicorn.conf.py
# rodar com: gunicorn -c gunicorn.conf.py app:app

import os
import shutil

worker_class = os.getenv("GUNICORN_WORKER_CLASS", "gthread")
workers = int(os.getenv("GUNICORN_WORKERS", 1))
threads = int(os.getenv("GUNICORN_THREADS", 8))
bind = os.getenv("GUNICORN_BIND", "0.0.0.0:5000")
timeout = int(os.getenv("GUNICORN_TIMEOUT", 60))
graceful_timeout = 30
# Sem isso, uma requisição travada em uma dependência externa some sem deixar
# rastro: o worker é morto por timeout e nada é registrado.
worker_tmp_dir = "/dev/shm"

capture_output = True
errorlog = "-"
# GUNICORN_ACCESSLOG vazio desliga: no contêiner o app já registra cada requisição, sem o IP.
accesslog = os.getenv("GUNICORN_ACCESSLOG", "-") or None
loglevel = os.getenv("GUNICORN_LOGLEVEL", "info")
# %(D)s = duração em microssegundos; sem isso não dá para ver requisição lenta
# no log de acesso.
access_log_format = '%(h)s "%(r)s" %(s)s %(b)s %(D)sus "%(f)s" "%(a)s"'

PROMETHEUS_MULTIPROC_DIR = os.getenv("PROMETHEUS_MULTIPROC_DIR", "/tmp/prometheus_data_unbot_server")
# O master do gunicorn carrega este arquivo ANTES de importar o app, então a
# variável precisa ser definida aqui: sem ela, mark_process_dead() no
# child_exit falha e as métricas de workers mortos ficam presas no /metrics.
os.environ.setdefault("PROMETHEUS_MULTIPROC_DIR", PROMETHEUS_MULTIPROC_DIR)


def logger_class():
    from gunicorn import glogging

    class CustomLogger(glogging.Logger):
        def access(self, resp, req, environ, request_time):
            # Não loga se o caminho for /metrics ou /health (ruído do Prometheus)
            if req.path in ('/metrics', '/health'):
                return
            super().access(resp, req, environ, request_time)

    return CustomLogger


logger_class = logger_class()


def on_starting(server):
    """Limpa os arquivos de métrica dos workers anteriores e executa a
    checagem de inicialização (fail-fast antes de subir workers).

    Sem essa limpeza, os .db de workers mortos continuavam sendo somados pelo
    MultiProcessCollector e os painéis mostravam contadores inflados/errados
    depois de cada restart."""
    try:
        if os.path.isdir(PROMETHEUS_MULTIPROC_DIR):
            shutil.rmtree(PROMETHEUS_MULTIPROC_DIR)
        os.makedirs(PROMETHEUS_MULTIPROC_DIR, exist_ok=True)
        server.log.info("Diretório de métricas limpo: %s", PROMETHEUS_MULTIPROC_DIR)
    except Exception as erro:
        server.log.error("Não foi possível limpar %s: %s", PROMETHEUS_MULTIPROC_DIR, erro)

    import startup_check

    def _log_gunicorn(nivel, mensagem):
        fn = getattr(server.log, nivel, server.log.info)
        fn("%s", mensagem)

    startup_check.validar_inicializacao_ou_sair(
        contexto="gunicorn",
        logger_callback=_log_gunicorn,
    )


def child_exit(server, worker):
    """Remove as métricas do worker que morreu (exigido pelo prometheus_client
    em modo multiprocess). Sem isso as séries de workers mortos ficam
    congeladas para sempre no /metrics."""
    try:
        from prometheus_client import multiprocess
        multiprocess.mark_process_dead(worker.pid, PROMETHEUS_MULTIPROC_DIR)
    except Exception as erro:
        server.log.error("Falha ao marcar worker %s como morto: %s", worker.pid, erro)


def worker_abort(worker):
    """Worker morto por timeout: registra a stack de todas as threads para
    mostrar EXATAMENTE onde ele travou (antes isso era só um 'WORKER TIMEOUT'
    sem contexto nenhum)."""
    import sys
    import threading
    import traceback

    linhas = []
    for thread_id, frame in sys._current_frames().items():
        nome = next((t.name for t in threading.enumerate() if t.ident == thread_id), str(thread_id))
        linhas.append(f"--- Thread {nome} ({thread_id}) ---")
        linhas.extend(traceback.format_stack(frame))

    worker.log.critical(
        "Worker %s abortado por timeout (%ss). Stack no momento do travamento:\n%s",
        worker.pid, timeout, "".join(linhas),
    )


def worker_exit(server, worker):
    """Garante que os logs em buffer cheguem ao Loki antes do worker morrer."""
    try:
        import telemetria
        telemetria.flush_logs()
    except Exception:
        pass
