"""
Telemetria do UnBot-Server: logs, métricas e traces.

Princípios desta configuração (os problemas antigos estão comentados em cada ponto):

1. LOG NUNCA PODE DEPENDER DE UM ÚNICO DESTINO.
   Antes o único handler era o Loki. Se o Loki estivesse fora do ar (ou o
   container nem subisse, como acontecia com o schema v12), TODO log era
   perdido silenciosamente. Agora existem 3 destinos:
     - stdout  -> capturado pelo systemd/journald (journalctl -u unbotServer)
     - arquivo -> logs/unbot-server.log com rotação (sobrevive a queda do Loki)
     - Loki    -> para visualização no Grafana

2. TODO ERRO PRECISA DE TRACEBACK E CONTEXTO.
   Use `logger.exception(...)` (ou logger.error(..., exc_info=True)) dentro de
   um `except`. O formatter deste módulo anexa stacktrace, arquivo, linha,
   endpoint, método HTTP, IP, usuário, request_id e trace_id.

3. TUDO PASSA PELO ROOT LOGGER.
   Assim logs do Flask (app.logger), Werkzeug, gunicorn, firebase, urllib3 e
   qualquer biblioteca de terceiros também chegam ao Loki/journal/arquivo.
"""

import json
import logging
import logging.handlers
import os
import socket
import sys
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from functools import wraps

from dotenv import load_dotenv
from prometheus_client import Counter, Gauge, Histogram

import caminhos
import mascara

load_dotenv()

# ---------------------------------------------------------------------------
# Configuração via ambiente (nada de hardcode de host/porta)
# ---------------------------------------------------------------------------
SERVICE_NAME = os.getenv("SERVICE_NAME", "UnBot-Server")
ENVIRONMENT = os.getenv("ENVIRONMENT", "production")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
LOKI_URL = os.getenv("LOKI_URL", "http://localhost:3100/loki/api/v1/push")
LOKI_ENABLED = os.getenv("LOKI_ENABLED", "false").lower() in ("1", "true", "yes")
OTEL_ENABLED = os.getenv("OTEL_ENABLED", "false").lower() in ("1", "true", "yes")
LOG_DIR = caminhos.logs()
LOG_FILE_MAX_BYTES = int(os.getenv("LOG_FILE_MAX_BYTES", 20 * 1024 * 1024))
LOG_FILE_BACKUPS = int(os.getenv("LOG_FILE_BACKUPS", 5))
LOG_CONSOLE_JSON = os.getenv("LOG_CONSOLE_JSON", "false").lower() in ("1", "true", "yes")
HOSTNAME = socket.gethostname()

# ---------------------------------------------------------------------------
# Contexto por requisição/thread (preenchido pelo app.py)
# ---------------------------------------------------------------------------
_contexto_local = threading.local()


def definir_contexto(**kwargs):
    """Anexa informações (request_id, endpoint, usuario, ...) a todos os logs
    emitidos pela thread atual."""
    atual = getattr(_contexto_local, "dados", None)
    if atual is None:
        atual = {}
        _contexto_local.dados = atual
    atual.update({k: v for k, v in kwargs.items() if v is not None})


def obter_contexto():
    return dict(getattr(_contexto_local, "dados", {}) or {})


def limpar_contexto():
    _contexto_local.dados = {}


def novo_request_id():
    return uuid.uuid4().hex[:16]


class ContextoFilter(logging.Filter):
    """Injeta contexto da requisição + trace_id do OpenTelemetry em cada log.

    O trace_id é o que permite pular do log (Loki) direto para o trace (Tempo)
    no Grafana, através dos derivedFields configurados no provisioning.
    """

    def filter(self, record):
        for chave, valor in obter_contexto().items():
            if not hasattr(record, chave):
                setattr(record, chave, valor)

        record.service = SERVICE_NAME
        record.environment = ENVIRONMENT
        record.host = HOSTNAME

        if not hasattr(record, "trace_id"):
            trace_id, span_id = _trace_ids_atuais()
            if trace_id:
                record.trace_id = trace_id
                record.span_id = span_id
        return True


def _trace_ids_atuais():
    if not OTEL_ENABLED:
        return None, None
    try:
        from opentelemetry import trace as _trace

        span = _trace.get_current_span()
        ctx = span.get_span_context()
        if ctx and ctx.is_valid:
            return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
    except Exception:
        pass
    return None, None


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------
_CAMPOS_PADRAO_LOGRECORD = set(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()
) | {"message", "asctime", "taskName"}


def _campos_extras(record):
    return {
        k: v
        for k, v in record.__dict__.items()
        if k not in _CAMPOS_PADRAO_LOGRECORD and not k.startswith("_")
    }


class ConsoleFormatter(logging.Formatter):
    """Formato legível para journald: inclui contexto e traceback completo."""

    default_time_format = "%Y-%m-%d %H:%M:%S"

    def format(self, record):
        base = super().format(record)
        extras = _campos_extras(record)
        # service/environment/host já estão no label da stack; não poluem o console
        for descartavel in ("service", "environment", "host"):
            extras.pop(descartavel, None)
        if extras:
            partes = " ".join(f"{k}={v}" for k, v in sorted(extras.items()) if v not in (None, ""))
            if partes:
                base = f"{base} | {partes}"
        return base


class JsonConsoleFormatter(logging.Formatter):
    """Uma linha JSON por log: arquivo local (completo) e, com LOG_CONSOLE_JSON=true,
    stdout do contêiner, lido pela monitoração central (mascarar=True)."""

    def __init__(self, mascarar=False):
        super().__init__()
        self.mascarar = mascarar

    def format(self, record):
        dados = {
            "timestamp": record.created,
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }
        dados.update(_campos_extras(record))
        if record.exc_info:
            dados["stacktrace"] = "".join(traceback.format_exception(*record.exc_info))
        if self.mascarar:
            dados = mascara.dados(dados)
        return json.dumps(dados, ensure_ascii=False, default=str)


def _criar_loki_handler():
    """Importa e instancia o handler do Loki apenas quando LOKI_ENABLED=true."""
    from loki_logger_handler.loki_logger_handler import LokiLoggerHandler
    from loki_logger_handler.formatters.logger_formatter import LoggerFormatter

    class FormatterLokiUnBot(LoggerFormatter):
        """Formatter do Loki com duas correções importantes:

        - o formatter original só anexa `stacktrace` quando o levelname começa com
          "ER" (ou seja, CRITICAL/FATAL perdiam o traceback);
        - agora sempre que houver exceção o stacktrace vai junto, além de
          arquivo/linha/função, que é o que faltava para entender os erros.
        """

        def format(self, record):
            formatado, loki_metadata = super().format(record)
            if record.exc_info and not formatado.get("stacktrace"):
                formatado["stacktrace"] = "".join(traceback.format_exception(*record.exc_info))
            if record.exc_info or record.levelno >= logging.WARNING:
                formatado.setdefault("file", record.filename)
                formatado.setdefault("path", record.pathname)
                formatado.setdefault("line", record.lineno)
            if record.exc_info and record.exc_info[0] is not None:
                formatado.setdefault("exception_type", record.exc_info[0].__name__)
            return formatado, loki_metadata

    return LokiLoggerHandler(
        url=LOKI_URL,
        labels={
            "application": "UnBot",
            "service": SERVICE_NAME,
            "environment": ENVIRONMENT,
            "host": HOSTNAME,
        },
        # `level` vira label -> permite {application="UnBot", level="ERROR"}
        label_keys=["level"],
        default_formatter=FormatterLokiUnBot(),
        # Sem isso, falha de push para o Loki era 100% silenciosa.
        enable_self_errors=True,
        timeout=5,
    )


class ContadorDeLogsHandler(logging.Handler):
    """Transforma volume de log em métrica: permite alertar/graficar
    'erros por minuto' no Prometheus mesmo sem consultar o Loki."""

    def emit(self, record):
        try:
            LOGS_TOTAL.labels(level=record.levelname, logger=record.name.split(".")[0]).inc()
            if record.levelno >= logging.ERROR:
                tipo = "desconhecido"
                if record.exc_info and record.exc_info[0] is not None:
                    tipo = record.exc_info[0].__name__
                ERROS_TOTAL.labels(
                    componente=getattr(record, "componente", record.module),
                    tipo=tipo,
                ).inc()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Métricas Prometheus
# ---------------------------------------------------------------------------
# multiprocess_mode é obrigatório em Gauge quando se roda gunicorn com vários
# workers (PROMETHEUS_MULTIPROC_DIR). Sem isso a agregação vira uma série por
# PID e os painéis mostram valores errados/duplicados.
HORA_CHECAGEM_PIX = Gauge(
    "ULTIMA_CHECAGEM_PIX",
    "Timestamp Unix da última vez que foi feita a verificacao PIX.",
    multiprocess_mode="max",
)

HORA_ATUALIZACAO_OFERTA = Gauge(
    "ULTIMA_ATUALIZACAO_OFERTA_MATERIAS",
    "Timestamp Unix da última vez que a oferta foi atualizada.",
    multiprocess_mode="max",
)

USUARIOS_VERIFICANDO_SENHA = Gauge(
    "USUARIOS_VERIFICANDO_SENHA",
    "Numero de usuarios verificando senha no momento.",
    multiprocess_mode="livesum",
)

WORKERS_ATIVOS = Gauge(
    "unbot_workers_ativos",
    "Workers do gunicorn vivos (cada processo publica 1; a soma é o total).",
    multiprocess_mode="livesum",
)

PIX_PENDENTES = Gauge(
    "unbot_pix_pendentes",
    "Quantidade de PIX com status 'pending' na última verificação.",
    multiprocess_mode="max",
)

LOGS_TOTAL = Counter(
    "unbot_logs_total",
    "Quantidade de registros de log emitidos, por nível.",
    ["level", "logger"],
)

ERROS_TOTAL = Counter(
    "unbot_erros_total",
    "Erros registrados no log (nível ERROR ou acima), por componente e tipo de exceção.",
    ["componente", "tipo"],
)

EXCECOES_NAO_TRATADAS = Counter(
    "unbot_excecoes_nao_tratadas_total",
    "Exceções que escaparam dos endpoints e viraram HTTP 500.",
    ["endpoint", "tipo"],
)

REQUISICOES_EM_ANDAMENTO = Gauge(
    "unbot_requisicoes_em_andamento",
    "Requisições HTTP sendo processadas neste momento.",
    multiprocess_mode="livesum",
)

DEPENDENCIA_LATENCIA = Histogram(
    "unbot_dependencia_duracao_segundos",
    "Duração das chamadas a dependências externas (Firestore, AppMax, PagSeguro, SIGAA).",
    ["dependencia", "operacao", "resultado"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)

DEPENDENCIA_ERROS = Counter(
    "unbot_dependencia_erros_total",
    "Falhas em chamadas a dependências externas.",
    ["dependencia", "operacao", "tipo"],
)

NEGOCIO_EVENTOS = Counter(
    "unbot_eventos_negocio_total",
    "Eventos de negócio (login, cadastro, pagamento, task, cupom) e seu resultado.",
    ["evento", "resultado"],
)

VERIFICACAO_SENHA_TOTAL = Counter(
    "unbot_verificacao_senha_total",
    "Resultado das verificações de senha no SIGAA/SILOC.",
    ["resultado"],
)

# ---------------------------------------------------------------------------
# Montagem do logger
# ---------------------------------------------------------------------------
_nivel = getattr(logging, LOG_LEVEL, logging.INFO)

_handlers = []

_console = logging.StreamHandler(sys.__stdout__)
_console.setFormatter(
    JsonConsoleFormatter(mascarar=True)
    if LOG_CONSOLE_JSON
    else ConsoleFormatter(
        "%(asctime)s.%(msecs)03d %(levelname)-8s [%(name)s] %(module)s:%(lineno)d - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
)
_handlers.append(_console)

try:
    os.makedirs(LOG_DIR, exist_ok=True)
    log_file_path = os.path.join(LOG_DIR, "unbot-server.log")
    # Em modo multiprocesso (GUNICORN_WORKERS > 1), RotatingFileHandler não é
    # seguro entre processos (corrida de rename/truncate). Nesse cenário usa
    # WatchedFileHandler (Linux, compatível com logrotate) ou FileHandler.
    gunicorn_workers = int(os.getenv("GUNICORN_WORKERS", "1") or 1)
    if gunicorn_workers > 1 and hasattr(logging.handlers, "WatchedFileHandler"):
        _arquivo = logging.handlers.WatchedFileHandler(
            log_file_path,
            encoding="utf-8",
            delay=False,
        )
    else:
        # delay=False de propósito: se o arquivo não for gravável (permissão do
        # diretório, por exemplo), a falha acontece aqui uma única vez e o handler
        # é descartado — em vez de imprimir um traceback de logging a CADA log.
        _arquivo = logging.handlers.RotatingFileHandler(
            log_file_path,
            maxBytes=LOG_FILE_MAX_BYTES,
            backupCount=LOG_FILE_BACKUPS,
            encoding="utf-8",
            delay=False,
        )
    _arquivo.setFormatter(JsonConsoleFormatter())
    _handlers.append(_arquivo)
except Exception as erro_arquivo:  # nunca deixar o log de arquivo derrubar o app
    print(
        f"[telemetria] AVISO: log em arquivo desabilitado ({type(erro_arquivo).__name__}: "
        f"{erro_arquivo}). Verifique as permissões de {LOG_DIR} — os logs continuam indo "
        f"para o journald e para o Loki.",
        file=sys.__stderr__,
    )

loki_handler = None
if LOKI_ENABLED:
    try:
        loki_handler = _criar_loki_handler()
        _handlers.append(loki_handler)
    except Exception as erro_loki:
        print(f"[telemetria] Loki desabilitado ({erro_loki})", file=sys.__stderr__)

_handlers.append(ContadorDeLogsHandler())

_filtro_contexto = ContextoFilter()

root = logging.getLogger()
root.setLevel(_nivel)
for h in list(root.handlers):
    root.removeHandler(h)
for h in _handlers:
    h.addFilter(_filtro_contexto)
    root.addHandler(h)

# Logger da aplicação. propagate=True: os handlers do root fazem o trabalho.
logger = logging.getLogger("UnBot-Server")
logger.setLevel(_nivel)

# gunicorn cria os próprios handlers; sem isso os logs de acesso/erro apareciam
# só no journal e não no Loki (e duplicavam quando apareciam).
for nome in ("gunicorn.error", "gunicorn.access", "werkzeug", "flask.app"):
    _l = logging.getLogger(nome)
    _l.handlers = []
    _l.propagate = True

# Bibliotecas verborrágicas
for nome, nivel in (
    ("urllib3", logging.WARNING),
    ("google", logging.WARNING),
    ("google.auth", logging.WARNING),
    ("google.api_core", logging.WARNING),
    ("firebase_admin", logging.INFO),
    ("opentelemetry", logging.WARNING),
    ("LokiHandlerDebug", logging.ERROR),
):
    logging.getLogger(nome).setLevel(nivel)

logging.captureWarnings(True)  # warnings.warn(...) vira log


# ---------------------------------------------------------------------------
# Captura de tudo que escapa
# ---------------------------------------------------------------------------
def handle_unhandled_exception(exc_type, exc_value, exc_traceback):
    """Qualquer exceção não tratada no processo principal."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return

    logger.critical(
        "Exceção não tratada no processo: %s: %s",
        exc_type.__name__,
        exc_value,
        exc_info=(exc_type, exc_value, exc_traceback),
        extra={"componente": "processo", "exception_type": exc_type.__name__},
    )
    # No contêiner o traceback já saiu acima, mascarado; repeti-lo aqui exporia os dados.
    if not LOG_CONSOLE_JSON:
        sys.__excepthook__(exc_type, exc_value, exc_traceback)


sys.excepthook = handle_unhandled_exception


def _handle_thread_exception(args):
    """Exceções em threads (ex.: a thread de verificação de PIX) morriam
    silenciosamente: a thread simplesmente parava e ninguém ficava sabendo."""
    if issubclass(args.exc_type, SystemExit):
        return
    logger.critical(
        "Exceção não tratada na thread %s: %s: %s",
        getattr(args.thread, "name", "?"),
        args.exc_type.__name__,
        args.exc_value,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        extra={"componente": "thread", "exception_type": args.exc_type.__name__},
    )


threading.excepthook = _handle_thread_exception


# ---------------------------------------------------------------------------
# Helpers de instrumentação usados pelo resto do código
# ---------------------------------------------------------------------------
@contextmanager
def monitorar_dependencia(dependencia, operacao, **contexto):
    """Mede duração, conta erros e loga com traceback qualquer chamada externa.

    Uso:
        with monitorar_dependencia("firestore", "getDadosUserBD", matricula=m):
            doc = db.collection(...).get()
    """
    inicio = time.perf_counter()
    resultado = "ok"
    try:
        yield
    except Exception as erro:
        resultado = "erro"
        DEPENDENCIA_ERROS.labels(
            dependencia=dependencia, operacao=operacao, tipo=type(erro).__name__
        ).inc()
        logger.exception(
            "Falha na dependência %s durante %s: %s: %s",
            dependencia,
            operacao,
            type(erro).__name__,
            erro,
            extra={
                "componente": dependencia,
                "operacao": operacao,
                "exception_type": type(erro).__name__,
                **contexto,
            },
        )
        raise
    finally:
        duracao = time.perf_counter() - inicio
        DEPENDENCIA_LATENCIA.labels(
            dependencia=dependencia, operacao=operacao, resultado=resultado
        ).observe(duracao)
        if duracao > 5:
            logger.warning(
                "Dependência lenta: %s.%s levou %.2fs",
                dependencia,
                operacao,
                duracao,
                extra={"componente": dependencia, "operacao": operacao, "duracao_s": round(duracao, 3), **contexto},
            )


def instrumentar(dependencia, operacao=None):
    """Decorador equivalente ao contexto acima."""

    def _decorador(func):
        nome = operacao or func.__name__

        @wraps(func)
        def _wrapper(*args, **kwargs):
            with monitorar_dependencia(dependencia, nome):
                return func(*args, **kwargs)

        return _wrapper

    return _decorador


def registrar_evento(evento, resultado, nivel=logging.INFO, mensagem=None, **contexto):
    """Evento de negócio: vira métrica (Prometheus) e log (Loki) ao mesmo tempo."""
    NEGOCIO_EVENTOS.labels(evento=evento, resultado=resultado).inc()
    logger.log(
        nivel,
        mensagem or "Evento de negócio: %s -> %s" % (evento, resultado),
        extra={"componente": "negocio", "evento": evento, "resultado": resultado, **contexto},
    )


def flush_logs():
    """Força o envio do buffer do Loki (usado no shutdown do worker)."""
    for h in logging.getLogger().handlers:
        try:
            if loki_handler is not None and h is loki_handler:
                h._send()
            else:
                h.flush()
        except Exception:
            pass


class StreamToLogger:
    """Mantido por compatibilidade. NÃO é mais instalado em sys.stdout/stderr:
    isso criava recursão (stderr -> logger -> lastResort -> stderr) e escondia
    os erros do próprio logging. stdout/stderr agora vão para o journald."""

    def __init__(self, logger_, log_level):
        self.logger = logger_
        self.log_level = log_level

    def write(self, buf):
        for line in buf.rstrip().splitlines():
            if line.strip():
                self.logger.log(self.log_level, line.strip())

    def flush(self):
        pass


WORKERS_ATIVOS.set(1)  # este processo está vivo; some no /metrics = nº de workers

logger.info(
    "Telemetria inicializada",
    extra={
        "componente": "telemetria",
        "log_level": LOG_LEVEL,
        "loki": LOKI_URL if LOKI_ENABLED else "desabilitado",
        "otel": "habilitado" if OTEL_ENABLED else "desabilitado",
        "log_dir": LOG_DIR,
        "pid": os.getpid(),
    },
)
