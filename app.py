import os
from dotenv import load_dotenv

load_dotenv(override=True)  # Carregar variáveis do .env antes da telemetria

metrics_dir = os.getenv("PROMETHEUS_MULTIPROC_DIR", "/tmp/prometheus_data_unbot_server")
os.environ['PROMETHEUS_MULTIPROC_DIR'] = metrics_dir
os.makedirs(metrics_dir, exist_ok=True)
import telemetria

from flask import Flask, request, jsonify, send_from_directory, abort, Response, g
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_cors import CORS
from flask_jwt_extended import (
    JWTManager, create_access_token, jwt_required, get_jwt_identity, verify_jwt_in_request
)
from datetime import timedelta
import json
import math
try:
    from werkzeug.utils import safe_join
except ImportError:
    from flask import safe_join
import requests
import threading
import time
import uuid

import config
from bd import *
import verificadorSenha
import ListaOferta
import pixCode

import re
from datetime import datetime

# Métricas e Traces (OpenTelemetry só é importado/inicializado se OTEL_ENABLED=true)
from prometheus_flask_exporter import PrometheusMetrics

OTEL_ENABLED = telemetria.OTEL_ENABLED
OTLP_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "localhost:4317")
trace = None
tracer = None

if OTEL_ENABLED:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.instrumentation.flask import FlaskInstrumentor

    resource = Resource(attributes={
        "service.name": os.getenv("SERVICE_NAME", "UnBot-Server"),
        "deployment.environment": os.getenv("ENVIRONMENT", "production"),
    })
    tracer_provider = TracerProvider(resource=resource)
    otlp_exporter = OTLPSpanExporter(endpoint=OTLP_ENDPOINT, insecure=True)
    span_processor = BatchSpanProcessor(otlp_exporter)
    tracer_provider.add_span_processor(span_processor)
    trace.set_tracer_provider(tracer_provider)
    tracer = trace.get_tracer(__name__)

from prometheus_client import (
    CollectorRegistry, Counter, Gauge, generate_latest
)
from prometheus_client.multiprocess import MultiProcessCollector

from telemetria import (
    logger,
    USUARIOS_VERIFICANDO_SENHA,
    REQUISICOES_EM_ANDAMENTO,
    EXCECOES_NAO_TRATADAS,
    VERIFICACAO_SENHA_TOTAL,
    definir_contexto,
    limpar_contexto,
    novo_request_id,
    registrar_evento,
    monitorar_dependencia,
)


if os.environ.get("PROMETHEUS_MULTIPROC_DIR") is None:
    logger.error(
        "Atenção! A variável de ambiente PROMETHEUS_MULTIPROC_DIR NÃO foi encontrada. "
        "As métricas dos workers do gunicorn não serão agregadas.",
        extra={"componente": "metricas"},
    )
##################################################################################################

#Config servidor
app = Flask(__name__)
# Um único proxy na frente (Caddy). X-Forwarded-Prefix não é usado e o cliente poderia forjá-lo.
app.wsgi_app = ProxyFix(
    app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=0
)

# Origens autorizadas na API do cliente/site (separadas por vírgula no .env).
# /admin/* NÃO recebe headers CORS cross-origin (acessado em mesma origem).
_CORS_ORIGINS_RAW = os.getenv(
    "CORS_ORIGINS",
    "https://unbot.com.br,https://www.unbot.com.br,http://localhost:5173",
)
_CORS_ORIGINS = [o.strip() for o in _CORS_ORIGINS_RAW.split(",") if o.strip()]
CORS(
    app,
    resources={r"/(?!admin(?:/|$)).*": {"origins": _CORS_ORIGINS}},
    supports_credentials=False,
)

if OTEL_ENABLED:
    FlaskInstrumentor().instrument_app(app, excluded_urls="/metrics,/health")

    # Instrumenta as chamadas HTTP de saída (PagSeguro/PagBank, SIGAA).
    # Sem isso, quando uma dependência externa falha ou fica lenta, o trace mostra
    # apenas "o endpoint demorou" sem dizer quem foi o culpado.
    try:
        from opentelemetry.instrumentation.requests import RequestsInstrumentor
        RequestsInstrumentor().instrument()
    except Exception as _erro_otel_requests:
        logger.warning(
            "Instrumentação de requests indisponível: %s (instale opentelemetry-instrumentation-requests)",
            _erro_otel_requests,
            extra={"componente": "telemetria"},
        )

# Antes esta variável se chamava `metrics` e era sobrescrita pela função de
# rota `def metrics()` logo abaixo — o objeto do exporter ficava inacessível.
METODOS_HTTP = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def _molde_da_rota(requisicao):
    """Rótulo das métricas: /admin/api/usuarios/<matricula>, nunca o endereço real.

    O endereço real levaria a matrícula para o Prometheus e deixaria qualquer URL inventada criar séries sem
    limite. Rotas que não existem ficam todas no mesmo valor.
    """
    return requisicao.url_rule.rule if requisicao.url_rule else "(inexistente)"


_molde_da_rota.__name__ = "path"  # o exporter usa o nome da função como nome do rótulo

prometheus_metrics = PrometheusMetrics(
    app, path=None, excluded_paths=['/metrics', '/health'], group_by=_molde_da_rota,
)
try:
    prometheus_metrics.info(
        "unbot_server_info", "Informações do build do UnBot-Server",
        versao=str(config.read_config().get("VERSION_SOFTWARE", "desconhecida")),
    )
except Exception as _erro_info:
    logger.warning("Não foi possível registrar unbot_server_info: %s", _erro_info,
                   extra={"componente": "metricas"})

#Tokens de Login JWT
TimeExipireToken = 45
app.config["JWT_SECRET_KEY"] = os.getenv('JWT_SECRET_KEY')
app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(days=TimeExipireToken)
app.config["JWT_TOKEN_LOCATION"] = ["headers", "cookies"]
app.config["JWT_ACCESS_COOKIE_NAME"] = "unbot_admin_token"
app.config["JWT_ACCESS_COOKIE_PATH"] = "/admin"
app.config["JWT_COOKIE_CSRF_PROTECT"] = False
app.config["JWT_COOKIE_HTTPONLY"] = True
app.config["JWT_COOKIE_SAMESITE"] = "Lax"

if not app.config["JWT_SECRET_KEY"]:
    logger.critical(
        "JWT_SECRET_KEY não definida no .env — todos os endpoints autenticados falharão.",
        extra={"componente": "configuracao"},
    )

jwt = JWTManager(app)

from admin import admin_bp
app.register_blueprint(admin_bp)


#Pagamento Cartao
AUTH_TOKEN = os.getenv('AUTH_TOKEN_PAGSEGURO') #Token de autenticação pagseguro
BASE_URL = 'https://api.pagseguro.com'
#BASE_URL = 'https://sandbox.api.pagseguro.com'

for _nome_var, _valor_var in (
    ("AUTH_TOKEN_PAGSEGURO", AUTH_TOKEN),
):
    if not _valor_var:
        logger.error(
            "Variável de ambiente %s ausente — as chamadas que dependem dela vão falhar.",
            _nome_var,
            extra={"componente": "configuracao", "variavel": _nome_var},
        )

numero_indicacoes_bonus = config.getNumIndicacoesPremium()


#Inicializacao da threadPix
threadPix = threading.Thread(target=pixCode.threadVerifyPaymentPix, name="threadPix")
threadPix.daemon = True
threadPix.start()

# Inicializacao da thread periodica de coleta de ofertas do SIGAA
ListaOferta.iniciar_thread_oferta()

logger.info(
    "Server iniciado",
    extra={
        "componente": "startup",
        "pid": os.getpid(),
        "otlp": OTLP_ENDPOINT if OTEL_ENABLED else "desabilitado",
    },
)


########################################################   Observabilidade de requisições   ####################################################
CAMPOS_SENSIVEIS = {
    "senha", "password", "senhaatual", "novasenha", "encryptedcard", "encrypted",
    "token", "access-token", "authorization", "card", "cvv", "public_key",
}


def _mascarar(valor):
    texto = str(valor)
    if len(texto) <= 4:
        return "***"
    return f"{texto[:2]}***{texto[-2:]}"


def corpo_seguro(dados, profundidade=0):
    """Body da requisição sem dados sensíveis, para poder logar no erro sem
    vazar senha/cartão. Sem isso, ou não se loga nada (situação atual) ou se
    loga tudo — e nenhuma das duas serve."""
    if profundidade > 3:
        return "..."
    if isinstance(dados, dict):
        seguro = {}
        for chave, valor in dados.items():
            if str(chave).lower() in CAMPOS_SENSIVEIS:
                seguro[chave] = "***"
            elif str(chave).lower() in ("cpf", "matricula", "nascimento"):
                seguro[chave] = _mascarar(valor)
            else:
                seguro[chave] = corpo_seguro(valor, profundidade + 1)
        return seguro
    if isinstance(dados, (list, tuple)):
        return [corpo_seguro(v, profundidade + 1) for v in dados[:10]]
    if isinstance(dados, str) and len(dados) > 300:
        return dados[:300] + "...(truncado)"
    return dados


def _identidade_opcional():
    """Matrícula do JWT quando existir, sem estourar exceção."""
    try:
        verify_jwt_in_request(optional=True)
        identidade = get_jwt_identity()
        return identidade.strip() if identidade else None
    except Exception:
        return None


@app.before_request
def _inicio_requisicao():
    limpar_contexto()
    # O método também é um rótulo e o cliente pode inventar qualquer um; os desconhecidos ficam só no log.
    if request.method not in METODOS_HTTP:
        request.prom_do_not_track = True
    g.request_id = request.headers.get("X-Request-ID") or novo_request_id()
    g.inicio = time.perf_counter()
    definir_contexto(
        request_id=g.request_id,
        endpoint=request.path,
        metodo=request.method,
        ip=request.remote_addr,
        user_agent=request.headers.get("User-Agent", "")[:120],
    )
    REQUISICOES_EM_ANDAMENTO.inc()
    g._req_in_progress = True
    if request.method != "OPTIONS":
        logger.debug("Requisição recebida", extra={"componente": "http"})


@app.after_request
def _fim_requisicao(response):
    duracao = time.perf_counter() - getattr(g, "inicio", time.perf_counter())
    response.headers["X-Request-ID"] = getattr(g, "request_id", "-")

    if request.method != "OPTIONS" and request.path not in ("/metrics", "/health"):
        contexto = {
            "componente": "http",
            "status": response.status_code,
            "duracao_ms": round(duracao * 1000, 1),
        }
        if response.status_code >= 500:
            logger.error("Requisição finalizou com erro do servidor", extra=contexto)
        elif response.status_code >= 400:
            # 4xx eram completamente invisíveis: nenhum log era gerado quando o
            # usuário recebia 401/402/404 e ninguém sabia o porquê.
            corpo = ""
            try:
                corpo = response.get_data(as_text=True)[:300]
            except Exception:
                pass
            logger.warning(
                "Requisição rejeitada (%s)", response.status_code,
                extra={**contexto, "resposta": corpo},
            )
        elif duracao > 5:
            logger.warning("Requisição lenta (%.2fs)", duracao, extra=contexto)
        else:
            logger.info("Requisição concluída", extra=contexto)
    return response


@app.teardown_request
def _limpeza_requisicao(erro=None):
    if getattr(g, "_req_in_progress", False):
        REQUISICOES_EM_ANDAMENTO.dec()
        g._req_in_progress = False
    if erro is not None:
        logger.error(
            "Exceção durante o teardown da requisição: %s", erro,
            exc_info=erro, extra={"componente": "http"},
        )
    limpar_contexto()


@app.errorhandler(HTTPException)
def _tratar_http_exception(erro):
    """404/405/400 etc. deixam de ser silenciosos."""
    logger.warning(
        "HTTP %s em %s: %s", erro.code, request.path, erro.description,
        extra={"componente": "http", "status": erro.code},
    )
    return jsonify({"error": erro.name, "message": erro.description, "code": erro.code}), erro.code


@app.errorhandler(Exception)
def _tratar_excecao_nao_capturada(erro):
    """ESTE é o handler que faltava.

    Antes, qualquer exceção não prevista em um endpoint (KeyError, TypeError,
    None['bot'], timeout do Firestore...) virava um HTTP 500 sem NENHUMA linha
    de log — exatamente o sintoma de "erros acontecendo sem log". Agora cada
    500 gera um log com traceback completo, o corpo da requisição mascarado e
    um erro_id que também volta na resposta, permitindo achar o log exato a
    partir do relato do usuário.
    """
    erro_id = getattr(g, "request_id", novo_request_id())
    tipo = type(erro).__name__
    endpoint = request.endpoint or request.path

    EXCECOES_NAO_TRATADAS.labels(endpoint=request.endpoint or "(inexistente)", tipo=tipo).inc()

    try:
        corpo = corpo_seguro(request.get_json(silent=True))
    except Exception:
        corpo = None

    if trace is not None:
        span = trace.get_current_span()
        try:
            span.record_exception(erro)
        except Exception:
            pass

    logger.error(
        "Exceção não tratada em %s (%s): %s: %s",
        request.path, request.method, tipo, erro,
        exc_info=True,
        extra={
            "componente": "endpoint",
            "exception_type": tipo,
            "erro_id": erro_id,
            "corpo": json.dumps(corpo, ensure_ascii=False, default=str) if corpo else None,
            "args_query": json.dumps(corpo_seguro(request.args.to_dict()), ensure_ascii=False) if request.args else None,
            "usuario": _identidade_opcional(),
        },
    )
    return jsonify({
        "error": "Erro interno ao processar a solicitação",
        "erro_id": erro_id,
    }), 500


########################################################   Logs de falha de autenticação   ####################################################
def _log_auth(motivo, detalhe="", nivel="warning"):
    getattr(logger, nivel)(
        "Autenticação recusada (%s) em %s: %s", motivo, request.path, detalhe,
        extra={"componente": "auth", "motivo": motivo},
    )


@jwt.unauthorized_loader
def _jwt_sem_token(motivo):
    _log_auth("token_ausente", motivo)
    registrar_evento("autenticacao", "token_ausente")
    return jsonify({"msg": "Token de acesso ausente", "code": "401"}), 401


@jwt.invalid_token_loader
def _jwt_invalido(motivo):
    _log_auth("token_invalido", motivo)
    registrar_evento("autenticacao", "token_invalido")
    return jsonify({"msg": "Token inválido", "code": "422"}), 422


@jwt.expired_token_loader
def _jwt_expirado(header, payload):
    _log_auth("token_expirado", f"sub={payload.get('sub')}")
    registrar_evento("autenticacao", "token_expirado")
    return jsonify({"msg": "Sessão expirada, faça login novamente", "code": "401"}), 401


@jwt.revoked_token_loader
def _jwt_revogado(header, payload):
    _log_auth("token_revogado", f"sub={payload.get('sub')}")
    return jsonify({"msg": "Token revogado", "code": "401"}), 401


@app.route('/metrics')
def expor_metricas():
    """
    Agrega as métricas de todos os processos Gunicorn e as expõe.
    """
    registry = CollectorRegistry()
    MultiProcessCollector(registry)
    data = generate_latest(registry)
    return Response(data, mimetype='text/plain; version=0.0.4; charset=utf-8')


_HEALTH_FS_CACHE = {"ts": 0.0, "status": None}
_HEALTH_FS_TTL = float(os.getenv("HEALTH_FIRESTORE_CACHE_SEGUNDOS", "30"))


@app.route('/health', methods=['GET'])
def health():
    """Liveness/readiness: usado pelo Prometheus (blackbox do próprio job) e
    para saber se o processo está vivo mesmo quando os endpoints de negócio
    estão falhando."""
    detalhado = request.args.get("full") == "1"
    resposta = {"status": "ok", "pid": os.getpid(), "servico": "UnBot-Server"}
    if detalhado:
        checagens = {}
        agora = time.monotonic()
        usar_cache_fs = (
            not app.config.get("TESTING")
            and _HEALTH_FS_CACHE["status"] is not None
            and (agora - _HEALTH_FS_CACHE["ts"]) < _HEALTH_FS_TTL
        )
        if usar_cache_fs:
            checagens["firestore"] = _HEALTH_FS_CACHE["status"]
            if checagens["firestore"] != "ok":
                resposta["status"] = "degradado"
        else:
            try:
                with monitorar_dependencia("firestore", "health"):
                    next(iter(db.collection('alunos').limit(1).stream()), None)
                checagens["firestore"] = "ok"
            except Exception as erro:
                checagens["firestore"] = f"erro: {type(erro).__name__}"
                resposta["status"] = "degradado"
            _HEALTH_FS_CACHE["ts"] = agora
            _HEALTH_FS_CACHE["status"] = checagens["firestore"]
        try:
            verificar_saude_sqlite()
            checagens["sqlite"] = "ok"
        except Exception as erro:
            checagens["sqlite"] = f"erro: {type(erro).__name__}"
            resposta["status"] = "degradado"
        try:
            checagens["oferta"] = "ok" if os.path.exists(ListaOferta.nome_arquivo) else "ausente"
        except Exception:
            checagens["oferta"] = "erro"
        resposta["checagens"] = checagens
    return jsonify(resposta), 200 if resposta["status"] == "ok" else 503

##########################################################################################################
def verificarSenha(matricula, senha):
    USUARIOS_VERIFICANDO_SENHA.inc(1)
    try:
        retorno = verificadorSenha.main(matricula, senha)
        VERIFICACAO_SENHA_TOTAL.labels(resultado=str(retorno)).inc()
        return retorno
    finally:
        # Antes, se verificadorSenha.main() levantasse exceção, o gauge nunca
        # era decrementado e o painel "Usuários verificando senha" subia para
        # sempre, escondendo o problema real.
        USUARIOS_VERIFICANDO_SENHA.dec(1)

def validar_cpf(cpf):
    # 1. Verifica se é string e se tem exatamente 11 caracteres
    if not isinstance(cpf, str) or len(cpf) != 11:
        return False

    # 2. Verifica se a string contém apenas números (rejeita pontos e traços)
    if not cpf.isdigit():
        return False

    # 3. Impede CPFs com todos os dígitos iguais (ex: 11111111111),
    # pois estes passam no teste matemático mas são inválidos.
    if cpf == cpf[0] * 11:
        return False

    # --- Cálculo do 1º Dígito Verificador ---
    soma = 0
    for i in range(9):
        soma += int(cpf[i]) * (10 - i)

    resto = (soma * 10) % 11
    digito_1 = resto if resto < 10 else 0

    if int(cpf[9]) != digito_1:
        return False

    # --- Cálculo do 2º Dígito Verificador ---
    soma = 0
    for i in range(10):
        soma += int(cpf[i]) * (11 - i)

    resto = (soma * 10) % 11
    digito_2 = resto if resto < 10 else 0

    if int(cpf[10]) != digito_2:
        return False

    return True

def validar_nascimento(data):
    # 1. Verifica se tem exatamente 8 caracteres e se são apenas números
    if not isinstance(data, str) or len(data) != 8 or not data.isdigit():
        return False

    try:
        # 2. Tenta converter a string no formato Dia (2), Mês (2), Ano (4)
        # Se a data for impossível (ex: 30/02/2000), o Python gera um erro
        datetime.strptime(data, "%d%m%Y")
        return True
    except ValueError:
        # Se cair aqui, é porque a data é matematicamente inválida
        return False
def _json_dict():
    """Retorna o corpo JSON como dict (ou dict vazio se ausente/inválido)."""
    dados = request.get_json(silent=True)
    return dados if isinstance(dados, dict) else {}


def _normalizar_cupom(cupom) -> str:
    if cupom is None:
        return ""
    texto = str(cupom).strip()
    if not texto or texto.lower() == "none":
        return ""
    return texto.upper()


def _preco_valido(valor) -> bool:
    return (
        isinstance(valor, (int, float))
        and not isinstance(valor, bool)
        and math.isfinite(valor)
        and valor >= 0
    )


_PUBLIC_RATE_LIMIT_MAX = int(os.getenv("PUBLIC_AUTH_RATE_LIMIT_MAX", "20"))
_PUBLIC_RATE_LIMIT_JANELA = float(os.getenv("PUBLIC_AUTH_RATE_LIMIT_JANELA", "300"))
_PUBLIC_RATE_LIMIT_BLOQUEIO = float(os.getenv("PUBLIC_AUTH_RATE_LIMIT_BLOQUEIO", "300"))


def _verificar_rate_limit_publico(acao: str):
    """Retorna resposta HTTP 429 se o IP estiver temporariamente bloqueado, ou None."""
    ip = request.remote_addr or "desconhecido"
    chave = f"pub:{acao}:{ip}"
    restante = verificar_rate_limit(chave, janela_segundos=_PUBLIC_RATE_LIMIT_JANELA)
    if restante > 0:
        logger.warning(
            "Rate limit público atingido em %s para IP %s (restante=%ss)",
            acao, ip, restante, extra={"componente": "seguranca", "acao": acao},
        )
        return jsonify({
            "message": f"Muitas tentativas. Tente novamente em {restante} segundos.",
            "msg": f"Muitas tentativas. Tente novamente em {restante} segundos.",
            "code": "10",
            "retry_after": restante,
        }), 429
    return None


def _registrar_tentativa_publica(acao: str):
    ip = request.remote_addr or "desconhecido"
    chave = f"pub:{acao}:{ip}"
    return registrar_tentativa_rate_limit(
        chave,
        max_tentativas=_PUBLIC_RATE_LIMIT_MAX,
        janela_segundos=_PUBLIC_RATE_LIMIT_JANELA,
        bloqueio_segundos=_PUBLIC_RATE_LIMIT_BLOQUEIO,
    )


def _limpar_tentativas_publicas(acao: str):
    ip = request.remote_addr or "desconhecido"
    limpar_rate_limit(f"pub:{acao}:{ip}")


########################################################        Endpoints para o bot    #######################################################
@app.route('/checkUpdateSoftware', methods=['POST'])
def sendVersion():
    versao = config.getSoftwareVersion()
    return jsonify({"msn": versao}), 200

@app.route('/GetTimeCoolDown', methods=['POST'])
def senTiemCoolDown():
    time_cool = config.getTimeCool()
    matric = _json_dict().get("matricula")
    definir_contexto(usuario=matric)
    return jsonify({"time": time_cool})


@app.route('/bot-GetDadosTaskBD', methods=['POST'])
def sendTaskData():
    verify_jwt_in_request()
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)

    taskID = _json_dict().get("TaskID")
    response = getDadosTaskBD(taskID)
    if response is None:
        logger.warning(
            "Task %s não encontrada para o usuário %s", taskID, user,
            extra={"componente": "task", "task_id": taskID},
        )
        return jsonify({}), 200
    if str(response.get("matricula", "")).strip() != user:
        logger.warning(
            "Acesso negado à task %s pelo usuário %s (dono: %s)",
            taskID, user, response.get("matricula"),
            extra={"componente": "seguranca", "task_id": str(taskID), "usuario": user},
        )
        return jsonify({"error": "Permissão negada"}), 403
    return jsonify(response), 200

@app.route('/bot-GetDadosUserBD',  methods=['POST'])
def sendUserData():
    verify_jwt_in_request()
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)

    response = getDadosUserBD(user)
    if response is None:
        logger.error(
            "Usuário %s tem token válido mas não existe mais no banco", user,
            extra={"componente": "usuario"},
        )
        return jsonify({"error": "Usuário não encontrado"}), 404

    saldo = getSaldoUserBD(user) or {}
    seguro = {k: v for k, v in response.items() if k != "senha"}
    seguro["bot"] = int(saldo.get("bot", 0))
    seguro["indicacao"] = int(saldo.get("indicacao", 0))
    seguro["premium"] = bool(saldo.get("premium", False))
    return jsonify(seguro), 200

@app.route('/bot-updateTaskBD',  methods=['POST'])
def updateCompleteOfTask():
    verify_jwt_in_request()
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)

    dados = _json_dict()
    taskID = dados.get("TaskID")
    completeNumber = dados.get("completeNumber")
    definir_contexto(task_id=taskID)

    if not taskID or not isinstance(completeNumber, int) or isinstance(completeNumber, bool):
        return jsonify({"msn": "erro"}), 400

    atualizado = updateTaskBD(taskID, completeNumber, 'complete', matricula=user)
    if not atualizado:
        logger.warning(
            "Tentativa negada/inválida de atualizar task %s pelo usuário %s",
            taskID, user, extra={"componente": "seguranca", "task_id": str(taskID), "usuario": user},
        )
        return jsonify({"msn": "erro"}), 403

    return jsonify({"msn": "ok"}), 200

@app.route('/bot-deleteTaskBD',  methods=['POST'])
def deleteTask():
    verify_jwt_in_request()
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)

    taskID = _json_dict().get("TaskID")

    resultado = deleteTaskBD(taskID, user)
    if resultado != "ok":
        registrar_evento("task", "remocao_invalida", task_id=str(taskID), usuario=user)
        return jsonify({"msn": "erro"}), 200

    registrar_evento("task", "removida", task_id=taskID, usuario=user)

    return jsonify({"msn": "ok"}), 200

@app.route('/bot-createTaskBD',  methods=['POST'])
def createTask():
    verify_jwt_in_request()
    # Usa sempre a identidade do JWT (nunca confia na matrícula enviada no body)
    matricula = get_jwt_identity().strip()
    definir_contexto(usuario=matricula)

    dados = _json_dict()
    cod_req = str(dados.get("codDisciplina") or "").strip()
    horario_req = str(dados.get("horario") or "").strip()
    professor_req = str(dados.get("professor") or "").strip()

    if not cod_req:
        return jsonify({"msn": "erro"}), 400

    response = ListaOferta.verifyMateria(cod_req, horario_req, professor_req)

    if (response != False):
        codDisciplina = response["codigo"]
        horario = response["Horario"]
        professor = response["Professor"]
        nomeDisciplina = response['Nome_disciplina']
    else:
        codDisciplina = cod_req
        horario = horario_req
        professor = professor_req
        nomeDisciplina = ''
        logger.warning(
            "Disciplina não encontrada na oferta ao criar task: cod=%s horario=%s professor=%s",
            codDisciplina, horario, professor,
            extra={"componente": "oferta", "cod_disciplina": codDisciplina},
        )

    ok, resultado = createTaskAtomicoBD(matricula, codDisciplina, horario, professor, nomeDisciplina)
    if ok:
        registrar_evento("task", "criada", cod_disciplina=codDisciplina, usuario=matricula)
        return jsonify({"msn": "ok"}), 200
    elif resultado == "usuario_inexistente":
        logger.error(
            "Tentativa de criar task para matrícula inexistente: %s", matricula,
            extra={"componente": "task"},
        )
        registrar_evento("task", "usuario_inexistente")
        return jsonify({"msn": "erro"}), 200
    else:
        logger.info(
            "Usuário %s tentou criar task sem bots disponíveis", matricula,
            extra={"componente": "task"},
        )
        registrar_evento("task", "sem_bots")
        return jsonify({"msn": "erro"}), 200


@app.route('/bot-GetNewBotData',  methods=['POST'])
def sendBotData():
    dados = _json_dict()
    codDisciplina = dados.get("codDisciplina")
    horario = dados.get("horario")
    professor = dados.get("professor")

    response = ListaOferta.verifyMateria(codDisciplina, horario, professor)

    if (response == False):
        logger.info(
            "Disciplina não encontrada: cod=%s horario=%s professor=%s",
            codDisciplina, horario, professor,
            extra={"componente": "oferta", "cod_disciplina": codDisciplina},
        )
        return jsonify({"msn": "Não encontramos a disciplina especificada"}), 200
    elif (professor == '' and horario == ''):
        return jsonify({"msn": f"{response['Nome_disciplina']}"})
    elif ((professor == "" and horario != '') or (professor != "" and horario == '')):
         return jsonify({"msn": f"{response['Nome_disciplina']} - Turma(s): {response['Turma']}"}), 200
    else:
        return jsonify({"msn": f"{response['Nome_disciplina']} - Turma: {response['Turma']}"}), 200

@app.route('/bot-updateRunTaskBD',  methods=['POST'])
def updateRunBD():
    verify_jwt_in_request()
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)

    dados = _json_dict()
    taskID = dados.get("TaskID")
    run_value = dados.get("value")
    definir_contexto(task_id=taskID)

    if not taskID or not (isinstance(run_value, bool) or run_value in (0, 1)):
        return jsonify({"msn": "erro"}), 400

    atualizado = updateTaskBD(taskID, run_value, 'run', matricula=user)
    if not atualizado:
        logger.warning(
            "Tentativa negada/inválida de alterar run da task %s pelo usuário %s",
            taskID, user, extra={"componente": "seguranca", "task_id": str(taskID), "usuario": user},
        )
        return jsonify({"msn": "erro"}), 403

    return jsonify({"msn": "ok"}), 200

@app.route('/bot-version',  methods=['POST'])
def get_versionBot():
    try:
        version = int(config.read_config()["TYPE_BOT_VERSION"])
        return jsonify({"msn": version}), 200
    except Exception as e:
        logger.exception(
            "Erro no endpoint de bot-version: %s: %s", type(e).__name__, e,
            extra={"componente": "configuracao"},
        )
        return jsonify({"error": "Erro ao definir bot version"}), 500


@app.route('/bot2-xpaths',  methods=['POST'])
def get_xpaths2():
    try:
        xpaths_bot2 = obter_xpath('xpaths_bot2')
        xpaths_bot2_metadados = obter_xpath('xpaths_bot2_metadados')

        data = {
            "caminhosMetaDados": xpaths_bot2_metadados,
            "caminhosPath": xpaths_bot2
        }
        return jsonify(data), 200
    except FileNotFoundError as e:
        logger.exception(
            "XPaths do bot2 não encontrados (%s): %s", type(e).__name__, e,
            extra={"componente": "xpaths", "chaves": "xpaths_bot2, xpaths_bot2_metadados"},
        )
        return jsonify({"error": "XPaths do bot2 não encontrados"}), 500
    except Exception as e:
        logger.exception(
            "Erro ao carregar os xpaths do bot2 (%s): %s", type(e).__name__, e,
            extra={"componente": "xpaths", "chaves": "xpaths_bot2, xpaths_bot2_metadados"},
        )
        return jsonify({"error": "Erro ao carregar os XPaths do bot2"}), 500

@app.route('/bot-xpaths',  methods=['POST'])
def get_xpaths():
    try:
        data = obter_xpath('xpaths')
        return jsonify(data)
    except FileNotFoundError:
        logger.exception(
            "XPath 'xpaths' não encontrado no Firestore nem no cache local",
            extra={"componente": "xpaths"},
        )
        return jsonify({"error": "XPath 'xpaths' não encontrado"}), 500
    except Exception as e:
        logger.exception(
            "Erro ao carregar 'xpaths' (%s): %s", type(e).__name__, e,
            extra={"componente": "xpaths"},
        )
        return jsonify({"error": "Erro ao carregar XPaths"}), 500



@app.route('/bot-compatibilityMode',  methods=['POST'])
def getCompatibilityModeInfo():
    try:
        code = str(_json_dict().get("code"))
        user_ip = request.remote_addr
        if code == "1":
            logger.warning(
                "[%s] Bot rodando em modo Edge (Compatibilidade)", user_ip,
                extra={"componente": "bot", "modo": "edge"},
            )
        elif code == "2":
            logger.error(
                "[%s] Um bot teve erro em iniciar compatibilidade edge", user_ip,
                extra={"componente": "bot", "modo": "edge_falha"},
            )
    except Exception as e:
        logger.exception(
            "Erro no endpoint de compatibilityMode: %s: %s", type(e).__name__, e,
            extra={"componente": "bot"},
        )

    return jsonify({"msn": "ok"}), 200

########################################################        Rotas        ###################################################################

@app.route('/login', methods=['POST'])
def login():
    bloqueio = _verificar_rate_limit_publico("login")
    if bloqueio is not None:
        return bloqueio

    dados = _json_dict()
    username = str(dados.get("username") or "").strip()
    password = dados.get("password")
    definir_contexto(usuario=username)

    if not username or not password:
        logger.warning(
            "Tentativa de login sem usuário ou senha no corpo da requisição",
            extra={"componente": "login"},
        )
        registrar_evento("login", "payload_invalido")
        return jsonify({"msg": "Usuário e senha são obrigatórios", "code": "2"}), 401

    # Verifique as credenciais do usuário
    bdPassword = getDadosUserBD(username)
    if (bdPassword == None):
        _registrar_tentativa_publica("login")
        registrar_evento("login", "usuario_inexistente", usuario=username)
        return jsonify({"msg": "Usuário não encontrado", "code": "2"}), 401

    password = criptografar(str(password))
    if (password == bdPassword['senha']):
        _limpar_tentativas_publicas("login")
        access_token = create_access_token(identity=username)
        response = jsonify({"msn": "AcessToken configurado", "user": access_token, "matricula": username})
        registrar_evento("login", "sucesso", usuario=username)
        return response, 200

    else:
        _registrar_tentativa_publica("login")
        registrar_evento("login", "senha_incorreta", usuario=username)
        return jsonify({"msg": "Usuário ou senha incorretos", "code": "1"}), 401



@app.route('/cadastro', methods=['POST'])
def cadastro():
    bloqueio = _verificar_rate_limit_publico("cadastro")
    if bloqueio is not None:
        return bloqueio

    data = _json_dict()
    try:
        matricula = str(data.get('matricula') or '').strip()
        senha = str(data.get('senha') or '')
        indicacao = str(data.get('indicacao') or '').strip()
        definir_contexto(usuario=matricula)

        if not matricula or not senha:
            registrar_evento("cadastro", "dados_incompletos")
            return jsonify({"message": "Matrícula e senha são obrigatórios", "code": "2"}), 400

        cpf = str(data.get('cpf') or '').strip()
        nascimento = str(data.get('nascimento') or '').strip()
        if (cpf != "" and nascimento == "") or (cpf == "" and nascimento != ""):
            registrar_evento("cadastro", "dados_incompletos")
            return jsonify({"message": "Para atualizar CPF ou data de nascimento, ambos os campos devem ser preenchidos", "code":"9"}), 401

        if (cpf != "" and validar_cpf(cpf) == False):
            registrar_evento("cadastro", "cpf_invalido")
            return jsonify({"message": "CPF inválido", "code":"4"}), 401
        if (nascimento != "" and validar_nascimento(nascimento) == False):
            registrar_evento("cadastro", "nascimento_invalido")
            return jsonify({"message": "Data de nascimento inválida", "code":"4"}), 401

        #Verifica indicacao
        if (indicacao != ''):
            if indicacao == matricula:
                registrar_evento("cadastro", "indicacao_invalida")
                return jsonify({"message": "Código de indicação inválido", "code":"3"}), 401
            if (getDadosUserBD(indicacao) == None):
                registrar_evento("cadastro", "indicacao_invalida")
                return jsonify({"message": "Código de indicação inválido", "code":"3"}), 401
            if (getDadosUserBD(matricula) != None):
                registrar_evento("cadastro", "ja_cadastrado")
                return jsonify({"message": "Usuário já cadastrado", "code":"3"}), 401

        _registrar_tentativa_publica("cadastro")

        #Verificação senha sigaa
        verifySenha = verificarSenha(matricula, senha)
        if (verifySenha == "True"):
            if (createUserBD(matricula, senha, cpf, nascimento, updatePassword=False) == True):
                if (indicacao != ''):
                    updateIndicacaoNumberBD(indicacao, indicado_matricula=matricula)
                _limpar_tentativas_publicas("cadastro")
                registrar_evento("cadastro", "sucesso", usuario=matricula)
                return jsonify({"message": "Usuário cadastrado com sucesso", "code":"5"}), 200
            else:
                registrar_evento("cadastro", "ja_cadastrado")
                return jsonify({"message": "Usuário já cadastrado", "code":"6"}), 401

        elif (verifySenha == "False"):
             registrar_evento("cadastro", "senha_sigaa_incorreta")
             return jsonify({"message": "A senha deve ser a mesma do SIGAA", "code":"7"}), 401

        elif (verifySenha == "TimeOut"):
             logger.warning(
                 "SILOC sobrecarregado ao verificar a senha da matrícula %s", matricula,
                 extra={"componente": "siloc"},
             )
             registrar_evento("cadastro", "siloc_timeout")
             return jsonify({"message": "Servidores sobrecarregados, tente novamente mais tarde", "code":"10"}), 401
        else:
            logger.error(
                "Resposta não mapeada do verificador de senha no cadastro: %r", verifySenha,
                extra={"componente": "siloc", "resposta": str(verifySenha)},
            )
            registrar_evento("cadastro", "resposta_nao_mapeada")
            return jsonify({"message": "Erro ao processar a solicitação", "code":"8"}), 401

    except Exception as e:
        logger.exception(
            "Endpoint de Cadastro falhou (%s): %s", type(e).__name__, e,
            extra={"componente": "cadastro", "corpo": json.dumps(corpo_seguro(data), ensure_ascii=False, default=str)},
        )
        registrar_evento("cadastro", "excecao")
        return jsonify({"error": "Erro ao processar os dados"}), 500


@app.route('/reset_pass', methods=['POST'])
def resetPass():
    bloqueio = _verificar_rate_limit_publico("reset_pass")
    if bloqueio is not None:
        return bloqueio

    data = _json_dict()
    try:
        matricula = str(data.get('matricula') or '').strip()
        senha = str(data.get('senha') or '')
        definir_contexto(usuario=matricula)

        if not matricula or not senha:
            return jsonify({"message": "Matrícula e senha são obrigatórios", "code": "2"}), 400

        _registrar_tentativa_publica("reset_pass")

        #Verificação senha sigaa
        verifySenha = verificarSenha(matricula, senha)
        if (verifySenha == "True"):
            if (createUserBD(matricula, senha, updatePassword=True) == True):
                _limpar_tentativas_publicas("reset_pass")
                registrar_evento("reset_senha", "sucesso", usuario=matricula)
                return jsonify({"message": "Senha atualizada", "code":"5"}), 200
            else:
                registrar_evento("reset_senha", "senha_igual_anterior")
                return jsonify({"message": "Senha já cadastrada", "code":"6"}), 401

        elif (verifySenha == "False"):
             registrar_evento("reset_senha", "senha_sigaa_incorreta")
             return jsonify({"message": "A senha deve ser a mesma do SIGAA", "code":"7"}), 401

        elif (verifySenha == "TimeOut"):
             logger.warning(
                 "SILOC sobrecarregado ao resetar senha da matrícula %s", matricula,
                 extra={"componente": "siloc"},
             )
             registrar_evento("reset_senha", "siloc_timeout")
             return jsonify({"message": "Servidores sobrecarregados, tente novamente mais tarde", "code":"10"}), 401
        else:
            logger.error(
                "Resposta não mapeada do verificador de senha no reset_pass: %r", verifySenha,
                extra={"componente": "siloc", "resposta": str(verifySenha)},
            )
            registrar_evento("reset_senha", "resposta_nao_mapeada")
            return jsonify({"message": "Erro ao processar a solicitação", "code":"8"}), 401

    except Exception as e:
        logger.exception(
            "Endpoint reset_pass falhou (%s): %s", type(e).__name__, e,
            extra={"componente": "reset_senha"},
        )
        registrar_evento("reset_senha", "excecao")
        return jsonify({"error": "Erro ao processar os dados"}), 500

@app.route('/Update_userData', methods=['POST'])
@jwt_required()
def UpdateUserData():
    data = _json_dict()
    try:
        matricula = get_jwt_identity().strip()
        senha = str(data.get('senha') or '')
        cpf = str(data.get('cpf') or '').strip()
        nascimento = str(data.get('nascimento') or '').strip()
        definir_contexto(usuario=matricula)

        if cpf == "" and nascimento == "":
            registrar_evento("atualizacao_dados", "dados_incompletos")
            return jsonify({"message": "Informe CPF e data de nascimento para atualizar", "code": "9"}), 400

        if (cpf != "" and validar_cpf(cpf) == False):
            registrar_evento("atualizacao_dados", "cpf_invalido")
            return jsonify({"message": "CPF inválido", "code":"4"}), 401
        if (nascimento != "" and validar_nascimento(nascimento) == False):
            registrar_evento("atualizacao_dados", "nascimento_invalido")
            return jsonify({"message": "Data de nascimento inválida", "code":"4"}), 401

        if (cpf != "" and nascimento == "") or (cpf == "" and nascimento != ""):
            registrar_evento("atualizacao_dados", "dados_incompletos")
            return jsonify({"message": "Para atualizar CPF ou data de nascimento, ambos os campos devem ser preenchidos", "code":"9"}), 401


        #Verificação senha sigaa
        verifySenha = verificarSenha(matricula, senha)
        if (verifySenha == "True"):
            if updateUserBD(matricula, cpf=cpf, nascimento=nascimento) == True:
                registrar_evento("atualizacao_dados", "sucesso", usuario=matricula)
                return jsonify({"message": "Dados atualizados com sucesso", "code":"5"}), 200
            else:
                logger.error(
                    "updateUserBD retornou falso para a matrícula %s", matricula,
                    extra={"componente": "usuario"},
                )
                registrar_evento("atualizacao_dados", "falha_banco")
                return jsonify({"message": "Erro ao atualizar dados", "code":"6"}), 500

        elif (verifySenha == "False"):
             registrar_evento("atualizacao_dados", "senha_incorreta")
             return jsonify({"message": "Senha incorreta", "code":"7"}), 401

        elif (verifySenha == "TimeOut"):
             logger.warning(
                 "SILOC sobrecarregado ao atualizar dados da matrícula %s", matricula,
                 extra={"componente": "siloc"},
             )
             registrar_evento("atualizacao_dados", "siloc_timeout")
             return jsonify({"message": "Servidores sobrecarregados, tente novamente mais tarde", "code":"10"}), 401
        else:
            logger.error(
                "Resposta não mapeada do verificador de senha no Update_userData: %r", verifySenha,
                extra={"componente": "siloc", "resposta": str(verifySenha)},
            )
            registrar_evento("atualizacao_dados", "resposta_nao_mapeada")
            return jsonify({"message": "Erro ao processar a solicitação", "code":"8"}), 500

    except Exception as e:
        logger.exception(
            "Endpoint Update_userData falhou (%s): %s", type(e).__name__, e,
            extra={"componente": "usuario"},
        )
        registrar_evento("atualizacao_dados", "excecao")
        return jsonify({"error": "Erro ao processar os dados"}), 500


@app.route('/deleteAccount', methods=['POST'])
def deleteAccount():
    bloqueio = _verificar_rate_limit_publico("delete_account")
    if bloqueio is not None:
        return bloqueio

    data = _json_dict()
    try:
        matricula = str(data.get('matricula') or '').strip()
        senha = str(data.get('senha') or '')
        definir_contexto(usuario=matricula)

        if not matricula or not senha:
            registrar_evento("exclusao_conta", "dados_ausentes", usuario=matricula)
            return jsonify({"message": "Informe sua matrícula e senha do SIGAA", "code": "2"}), 400

        _registrar_tentativa_publica("delete_account")

        # Mesma verificação do cadastro (valida diretamente no SIGAA/SILOC)
        verifySenha = verificarSenha(matricula, senha)
        if verifySenha == "True":
            if deleteUserBD(matricula):
                _limpar_tentativas_publicas("delete_account")
                registrar_evento("exclusao_conta", "sucesso", usuario=matricula)
                return jsonify({"message": "Conta excluída com sucesso", "code": "5"}), 200
            registrar_evento("exclusao_conta", "usuario_inexistente", usuario=matricula)
            return jsonify({"message": "Usuário não encontrado", "code": "6"}), 404

        elif verifySenha == "False":
            registrar_evento("exclusao_conta", "senha_sigaa_incorreta", usuario=matricula)
            return jsonify({"message": "A senha deve ser a mesma do SIGAA", "code": "7"}), 401

        elif verifySenha == "TimeOut":
            logger.warning(
                "SILOC sobrecarregado ao verificar senha para exclusão da matrícula %s",
                matricula, extra={"componente": "siloc"},
            )
            registrar_evento("exclusao_conta", "siloc_timeout", usuario=matricula)
            return jsonify({"message": "Servidores sobrecarregados, tente novamente mais tarde", "code": "10"}), 401

        else:
            logger.error(
                "Resposta não mapeada do verificador de senha na exclusão de conta: %r",
                verifySenha, extra={"componente": "siloc", "resposta": str(verifySenha)},
            )
            registrar_evento("exclusao_conta", "resposta_nao_mapeada", usuario=matricula)
            return jsonify({"message": "Erro ao processar a solicitação", "code": "8"}), 401

    except Exception as e:
        logger.exception(
            "Endpoint deleteAccount falhou (%s): %s", type(e).__name__, e,
            extra={"componente": "usuario"},
        )
        registrar_evento("exclusao_conta", "excecao")
        return jsonify({"error": "Erro ao processar os dados"}), 500


@app.route('/verifyLogin', methods=['POST'])
@jwt_required()
def verifyLogin():
    return jsonify({"message": "Usuário logado"}), 200


@app.route('/getPrice', methods=['POST'])
def getPrice():
    data = _json_dict()
    cupom = _normalizar_cupom(data.get('cupom'))
    quantidadeBots = data.get('quantidade')

    if quantidadeBots is None:
        logger.warning(
            "getPrice chamado sem a quantidade de bots: %s",
            json.dumps(corpo_seguro(data), ensure_ascii=False, default=str),
            extra={"componente": "pagamento"},
        )
        return jsonify({"message": "Quantidade de bots não informada"}), 400

    if not isinstance(quantidadeBots, int) or isinstance(quantidadeBots, bool) or quantidadeBots < 1:
        return jsonify({"message": "Quantidade inválida"}), 400

    if cupom:
        desconto = getCupomDiscount(cupom) or 0
    else:
        desconto = 0

    ValorDoBot = config.getValorBot()
    ValorCobranca = ValorDoBot - ((desconto / 100) * ValorDoBot)
    ValorCobranca = round(round(ValorCobranca, 2) * quantidadeBots, 2)

    return jsonify({"valor": ValorCobranca}), 200




@app.route('/mainView', methods=['POST'])
def getMainView():
    verify_jwt_in_request()

    response = {}
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)

    dadosUsuario = getSaldoUserBD(user)
    if dadosUsuario is None:
        logger.error(
            "mainView: usuário %s autenticado não existe no banco", user,
            extra={"componente": "usuario"},
        )
        return jsonify({"error": "Usuário não encontrado"}), 404

    if config.usuario_eh_premium(dadosUsuario):
        # Mantém número alto apenas na resposta JSON para compatibilidade com builds antigos do .exe
        botsDisponiveis = max(config.getBotsPremium(), int(dadosUsuario['bot']))
    else:
        botsDisponiveis = int(dadosUsuario['bot'])
    botsExecutando = getTasksOfUser(user)


    response['botsDisponiveis'] = botsDisponiveis
    contador = 1
    for task in botsExecutando:
        taskData = getDadosTaskBD(task)
        if taskData is None:
            logger.warning(
                "Task %s listada para %s mas não encontrada no banco", task, user,
                extra={"componente": "task", "task_id": task},
            )
            continue
        taskData['id'] = task

        if 'matricula' in taskData: del taskData['matricula']

        response[f'bot{contador}'] = taskData
        contador += 1

    return jsonify(response), 200





@app.route('/verifyCupom', methods=['POST'])
def verifyCupom():
    data = _json_dict()
    cupom = _normalizar_cupom(data.get('cupom'))

    desconto = getCupomDiscount(cupom)
    if desconto == None or desconto == 0:
        registrar_evento("cupom", "invalido", cupom=str(cupom))
        return jsonify({"message": "Cupom não encontrado ou esgotado"}), 404
    else:
        registrar_evento("cupom", "valido", cupom=str(cupom))
        return jsonify({"message": "Cupom encontrado", "desconto": desconto}), 200




@app.route('/getPublicKey', methods=['POST'])
def sendPublicKey():
    try:
        PK = getPublicKey()
        return jsonify(PK)
    except Exception as e:
        logger.exception(
            "Falha ao obter a chave pública do PagSeguro (%s): %s", type(e).__name__, e,
            extra={"componente": "pagseguro"},
        )
        return jsonify({"message": "Erro ao obter chave pública do provedor de pagamento"}), 502


def getPublicKey():
    url = f'{BASE_URL}/public-keys'

    headers = {
        'Content-Type': 'application/json',
        'Authorization': AUTH_TOKEN
    }

    body = json.dumps({
        "type": "card"
    })

    with monitorar_dependencia("pagseguro", "public-keys"):
        reqs = requests.post(url, headers=headers, data=body, timeout=30)
        if reqs.status_code >= 400:
            logger.error(
                "PagSeguro respondeu %s ao pedir a chave pública: %s",
                reqs.status_code, reqs.text[:500],
                extra={"componente": "pagseguro", "status": reqs.status_code},
            )
            reqs.raise_for_status()
        return reqs.json()['public_key']


def _reconciliar_pix_pendentes_usuario(user: str) -> dict:
    """Consulta no PagBank eventuais PIX ainda 'pending' do usuário.

    Retorna:
      - {"ja_pago": True, "ativos": [], "erros": []} se algum PIX já foi pago
        (ativando o Premium atomicamente antes de retornar).
      - {"ja_pago": False, "ativos": [(pedido, dados_pagbank), ...], "erros": [pedido, ...]}
        com os PIX ainda ativos (cancelando localmente os que já expiraram).
    """
    pendentes = getPixPendentesUsuarioBD(user)
    ativos = []
    erros = []

    for pedido in pendentes:
        pix_id = pedido["pixID"]
        gw = pedido.get("gateway") or inferirGatewayPedido(pix_id)
        dados = pixCode.getPaymentPix(
            pix_id,
            baixar_qrcode=False,
            tolerancia_expiracao=pixCode.PIX_TOLERANCIA_EXPIRACAO_SEGUNDOS,
            gateway=gw,
        )
        if dados == "erro" or not isinstance(dados, dict):
            logger.warning(
                "Não foi possível verificar o PIX pendente %s (%s) do usuário %s",
                pix_id, gw, user, extra={"componente": gw, "pix_id": pix_id, "usuario": user},
            )
            erros.append(pedido)
            continue

        status_pb = dados.get("status")
        if status_pb == "pago":
            logger.info(
                "PIX pendente %s do usuário %s confirmado como pago durante pré-checagem",
                pix_id, user, extra={"componente": "pagamento", "pix_id": pix_id, "usuario": user},
            )
            pixCode.pixPago(pix_id, permitir_de_cancelado=True)
            return {"ja_pago": True, "ativos": [], "erros": []}

        if status_pb == "cancelado":
            cancelarPixAtomicamenteBD(pix_id)
            continue

        ativos.append((pedido, dados))

    return {"ja_pago": False, "ativos": ativos, "erros": erros}


def _cancelar_pix_stripe_abertos(user: str) -> str:
    """Cancela na Stripe os PIX em aberto do usuário, para um novo pagamento não ser cobrado em dobro.

    Retorna "ok" (nenhum continua pagável), "pago" (um já estava pago e o Premium foi ativado)
    ou "erro" (a Stripe não confirmou: não se pode cobrar de novo). Ignora os do PagBank.
    """
    for pedido in getPixPendentesUsuarioBD(user):
        pix_id = pedido["pixID"]
        if (pedido.get("gateway") or inferirGatewayPedido(pix_id)) != "stripe":
            continue
        resultado = pixCode.pixCode_stripe.cancelarPIX(pix_id)
        if resultado == "pago":
            pixCode.pixPago(pix_id, permitir_de_cancelado=True)
            return "pago"
        if resultado != "cancelado":
            registrar_evento("pagamento_pix", "cancelamento_nao_confirmado", usuario=user, pix_id=pix_id)
            return "erro"
        # O webhook payment_intent.canceled pode chegar antes: só quem tira de 'pending' devolve o cupom
        cancelarPixAtomicamenteBD(pix_id)
        registrar_evento("pagamento_pix", "substituido", usuario=user, pix_id=pix_id)
    return "ok"


def _resposta_cartao_pendente():
    return jsonify({
        "message": "Seu pagamento anterior com cartão ainda está sendo confirmado. "
                   "Aguarde alguns minutos antes de tentar de novo, para não ser cobrado duas vezes."
    }), 409


def _resposta_pix_nao_cancelado():
    return jsonify({
        "message": "Não foi possível cancelar seu PIX anterior. Nada foi cobrado agora; "
                   "tente novamente em instantes."
    }), 409


def _reconciliar_cartoes_pendentes_usuario(user: str) -> bool:
    """Atualiza com o PagBank as cobranças de cartão em aberto do usuário.

    Retorna True se alguma já foi paga (ativando o Premium). As recusadas são canceladas e
    liberam nova tentativa; as demais seguem pendentes e bloqueiam em `reservarPedidoCartaoBD`.
    """
    for pedido in getCartoesPendentesComOrderIdBD(user):
        order_id = pedido["pixID"]
        dados = pixCode.getPaymentPix(order_id, baixar_qrcode=False, gateway="pagbank")
        status = dados.get("status") if isinstance(dados, dict) else None
        if status == "pago":
            pixCode.pedidoPago(pedido_id=pedido["id"], order_id=order_id)
            return True
        if status == "cancelado":
            cancelarPedidoAtomicamenteBD(pedido_id=pedido["id"], order_id=order_id)
    return False


@app.route('/CardPaymentController', methods=['POST'])
@jwt_required()
def CardPaymentController():
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)

    data = _json_dict()
    encrypted_card = data.get('encryptedCard')
    coupon = _normalizar_cupom(data.get('coupon'))
    nomeCartao = str(data.get('cardHolder') or '').strip()
    cpf_limpo = "".join(filter(str.isdigit, str(data.get('cpf') or "")))
    quantidadeBots = data.get('quantity')
    precoCliente = data.get('totalPrice')

    if precoCliente is None or quantidadeBots is None:
        logger.warning(
            "CardPaymentController recebeu payload incompleto: %s",
            json.dumps(corpo_seguro(data), ensure_ascii=False, default=str),
            extra={"componente": "pagamento"},
        )
        registrar_evento("pagamento_cartao", "payload_invalido")
        return jsonify({"message": "Dados da compra incompletos"}), 400

    # Plano único Premium: exige quantity == 1 (evita cobrança multiplicada)
    if not isinstance(quantidadeBots, int) or isinstance(quantidadeBots, bool) or quantidadeBots != 1:
        logger.warning(
            "CardPaymentController recebeu quantidade inválida (%r) do usuário %s",
            quantidadeBots, user,
            extra={"componente": "pagamento", "usuario": user},
        )
        registrar_evento("pagamento_cartao", "quantidade_invalida", usuario=user)
        return jsonify({"message": "Quantidade inválida"}), 400

    if not _preco_valido(precoCliente):
        registrar_evento("pagamento_cartao", "preco_invalido", usuario=user)
        return jsonify({"message": "Valor da compra inválido"}), 400

    dadosUsuario = getSaldoUserBD(user)
    if dadosUsuario is None:
        return jsonify({"message": "Usuário não encontrado"}), 404
    if config.usuario_eh_premium(dadosUsuario):
        logger.info(
            "CardPaymentController bloqueou recompra de usuário já Premium: %s",
            user, extra={"componente": "pagamento", "usuario": user},
        )
        registrar_evento("pagamento_cartao", "ja_premium", usuario=user)
        return jsonify({"message": "Usuário já possui acesso Premium"}), 400

    # Antes de cobrar o cartão, verifica se o usuário já pagou um PIX pendente (evita cobrança dupla)
    rec_pix = _reconciliar_pix_pendentes_usuario(user)
    if rec_pix["ja_pago"]:
        registrar_evento("pagamento_cartao", "ja_premium_via_pix", usuario=user)
        return jsonify({"message": "Usuário já possui acesso Premium"}), 400

    # O mesmo para uma cobrança de cartão anterior que tenha ficado em análise
    if _reconciliar_cartoes_pendentes_usuario(user):
        registrar_evento("pagamento_cartao", "ja_premium", usuario=user)
        return jsonify({"message": "Usuário já possui acesso Premium"}), 400

    precoClienteCentavos = int(round(float(precoCliente) * 100))

    if coupon:
        desconto = getCupomDiscount(coupon)
        if desconto == None or desconto == 0:
            registrar_evento("pagamento_cartao", "cupom_invalido")
            return jsonify({"message": "Cupom não encontrado ou esgotado"}), 404
    else:
        desconto = 0

    # Cupom de 100%: ativa acesso Premium atomicamente sem enviar ao gateway
    if desconto == 100:
        ok_cupom, motivo = ativarPremiumComCupom100BD(user, coupon, "card")
        if ok_cupom:
            registrar_evento("pagamento_cartao", "cupom_100", usuario=user)
            return jsonify({"message": "Acesso Premium ativado com sucesso"}), 200
        if motivo == "ja_premium":
            return jsonify({"message": "Usuário já possui acesso Premium"}), 400
        registrar_evento("pagamento_cartao", "cupom_esgotado", usuario=user)
        return jsonify({"message": "Cupom não encontrado ou esgotado"}), 404

    if not encrypted_card or not nomeCartao or len(cpf_limpo) not in (11, 14):
        registrar_evento("pagamento_cartao", "dados_cartao_invalidos", usuario=user)
        return jsonify({"message": "Verifique os dados do cartão e o CPF informados"}), 400

    ValorDoBot = config.getValorBot()
    ValorCobrancaReais = ValorDoBot - ((desconto / 100) * ValorDoBot)
    ValorCobranca = int(round(ValorCobrancaReais * 100))

    if abs(ValorCobranca - precoClienteCentavos) >= 5:
        logger.warning(
            "Divergência de preço no cartão: servidor=%s cliente=%s (usuário %s)",
            ValorCobranca, precoClienteCentavos, user,
            extra={"componente": "pagamento", "valor_servidor": ValorCobranca, "valor_cliente": precoClienteCentavos},
        )
        registrar_evento("pagamento_cartao", "divergencia_preco")
        return jsonify({"message": "Erro ao consultar valor do item, recarregue a página"}), 402

    # Reserva o cupom atomicamente antes de cobrar para evitar corrida de estoque
    cupom_reservado = False
    if coupon:
        if not consumirCupomAtomicamenteBD(coupon):
            registrar_evento("pagamento_cartao", "cupom_esgotado", usuario=user)
            return jsonify({"message": "Cupom não encontrado ou esgotado"}), 404
        cupom_reservado = True

    reference_id = f"unbot-card-{user}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    try:
        pedido_id, motivo = reservarPedidoCartaoBD(user, ValorCobranca / 100, reference_id, cupom=coupon)
    except Exception:
        if cupom_reservado:
            devolverCupomBD(coupon)
        raise

    if pedido_id is None:
        if cupom_reservado:
            devolverCupomBD(coupon)
        if motivo == "ja_premium":
            registrar_evento("pagamento_cartao", "ja_premium", usuario=user)
            return jsonify({"message": "Usuário já possui acesso Premium"}), 400
        logger.info(
            "CardPaymentController bloqueou nova cobrança para %s: já existe cartão pendente",
            user, extra={"componente": "pagamento", "usuario": user},
        )
        registrar_evento("pagamento_cartao", "bloqueado_cartao_pendente", usuario=user)
        return _resposta_cartao_pendente()

    # Com o cartão já reservado (o que bloqueia novos PIX), invalida o PIX aberto antes de cobrar
    try:
        cancelamento = _cancelar_pix_stripe_abertos(user)
    except Exception:
        cancelarPedidoAtomicamenteBD(pedido_id=pedido_id)
        raise
    if cancelamento != "ok":
        cancelarPedidoAtomicamenteBD(pedido_id=pedido_id)
        if cancelamento == "pago":
            registrar_evento("pagamento_cartao", "ja_premium_via_pix", usuario=user)
            return jsonify({"message": "Usuário já possui acesso Premium"}), 400
        registrar_evento("pagamento_cartao", "bloqueado_pix_nao_cancelado", usuario=user)
        return _resposta_pix_nao_cancelado()

    url = f'{BASE_URL}/orders'
    headers = {
        'Content-Type': 'application/json',
        'Authorization': AUTH_TOKEN
    }

    body = json.dumps({
        "reference_id": reference_id,
        "customer": {
            "name": nomeCartao,
            "email": f'{user}@aluno.unb.br',
            "tax_id": cpf_limpo,
        },
        "items": [
            {
                "reference_id": "SigaaBot",
                "name": "Acesso Premium UnBot",
                "quantity": 1,
                "unit_amount": ValorCobranca,
            }
        ],
        "notification_urls": [pixCode.NOTIFICATION_URL],
        "charges": [
            {
                "amount": {
                    "value": ValorCobranca,
                    "currency": "BRL"
                },
                "payment_method": {
                    "soft_descriptor": "SigaaBot",
                    "type": "CREDIT_CARD",
                    "installments": 1,
                    "capture": True,
                    "card": {
                        "encrypted": encrypted_card,
                        "store": False
                    },
                    "holder": {
                        "name": nomeCartao,
                        "tax_id": cpf_limpo
                    }
                }
            }
        ]
    })
    try:
        with monitorar_dependencia("pagseguro", "orders", usuario=user):
            reqs = requests.post(url, headers=headers, data=body, timeout=30)

        if 400 <= reqs.status_code < 500:
            cancelarPedidoAtomicamenteBD(pedido_id=pedido_id)
            logger.error(
                "PagSeguro recusou a criação do pedido (HTTP %s): %s",
                reqs.status_code, reqs.text[:800],
                extra={"componente": "pagseguro", "status": reqs.status_code, "usuario": user},
            )
            registrar_evento("pagamento_cartao", "erro_provedor")
            return jsonify({"message": "Erro ao processar a solicitação, verifique os dados inseridos"}), 500

        if reqs.status_code >= 500:
            # Mantém pedido como 'pending' (com reference_id) para eventual recuperação via webhook
            logger.error(
                "PagSeguro retornou HTTP %s na criação do pedido %s (mantido pending para webhook): %s",
                reqs.status_code, reference_id, reqs.text[:800],
                extra={"componente": "pagseguro", "status": reqs.status_code, "usuario": user},
            )
            registrar_evento("pagamento_cartao", "erro_provedor_5xx")
            return jsonify({"message": "Erro ao processar a solicitação, verifique os dados inseridos"}), 500

        try:
            resp_data = reqs.json()
        except ValueError:
            logger.error(
                "PagSeguro retornou corpo não-JSON (HTTP %s, ref=%s): %s",
                reqs.status_code, reference_id, reqs.text[:400],
                extra={"componente": "pagseguro", "status": reqs.status_code, "usuario": user},
            )
            registrar_evento("pagamento_cartao", "resposta_invalida")
            return jsonify({"message": "Erro ao processar a solicitação, verifique os dados inseridos"}), 500

        order_id_card = str(resp_data.get("id") or "").strip() if isinstance(resp_data, dict) else ""
        if order_id_card:
            vincularOrderIdPedidoBD(pedido_id, order_id_card)

        charges = resp_data.get('charges', []) if isinstance(resp_data, dict) else []
        if not charges:
            cancelarPedidoAtomicamenteBD(pedido_id=pedido_id, order_id=order_id_card)
            logger.error(
                "Resposta do PagSeguro sem 'charges' para o usuário %s: %s",
                user, json.dumps(resp_data)[:800],
                extra={"componente": "pagseguro", "usuario": user},
            )
            registrar_evento("pagamento_cartao", "resposta_sem_charges")
            return jsonify({"message": "Erro ao processar a solicitação, verifique os dados inseridos"}), 500

        for charge in charges:
            status_charge = str(charge.get('status') or '').upper()
            if status_charge == 'PAID':
                logger.info(
                    "Pagamento com cartão aprovado para %s no valor de R$ %.2f (pedido %s)",
                    user, ValorCobranca / 100, order_id_card,
                    extra={"componente": "pagamento", "valor": ValorCobranca / 100, "usuario": user},
                )
                res_ativacao = confirmarEAtivarPremiumPedidoBD(
                    pedido_id=pedido_id,
                    order_id=order_id_card,
                )
                if not res_ativacao.get("ok") and res_ativacao.get("motivo") != "ja_pago":
                    logger.critical(
                        "Cartão PAID (%s) para %s mas falha ao ativar Premium no banco (motivo=%s)!",
                        order_id_card, user, res_ativacao.get("motivo"),
                        extra={"componente": "pagamento", "usuario": user},
                    )
                    registrar_evento("pagamento_cartao", "erro_ativacao_premium", usuario=user)
                    return jsonify({"message": "Pagamento recebido, mas houve falha ao ativar seu plano. Contate o suporte."}), 500
                registrar_evento("pagamento_cartao", "pago", usuario=user, valor=ValorCobranca / 100)
                pixCode.registrarSePagoEmDuplicidade(res_ativacao, "pagamento_cartao", order_id_card)
                return jsonify({"message": "Pagamento realizado com sucesso"}), 200

            elif status_charge in ('DECLINED', 'CANCELED'):
                cancelarPedidoAtomicamenteBD(pedido_id=pedido_id, order_id=order_id_card)
                payment_response = charge.get('payment_response', {})
                mensagem = payment_response.get('message', "Pagamento Recusado")
                logger.warning(
                    "Pagamento com cartão recusado para %s: %s (código %s)",
                    user, mensagem, payment_response.get('code'),
                    extra={"componente": "pagamento", "usuario": user, "motivo": mensagem},
                )
                registrar_evento("pagamento_cartao", "recusado", usuario=user)
                return jsonify({"message": "Compra não autorizada"}), 402

            elif status_charge in ('IN_ANALYSIS', 'WAITING', 'AUTHORIZED'):
                # Mantém pedido como 'pending' com order_id vinculado; webhook e varredura confirmam quando aprovar
                logger.info(
                    "Pagamento com cartão em status '%s' para %s (pedido %s) — aguardando confirmação assíncrona",
                    status_charge, user, order_id_card,
                    extra={"componente": "pagseguro", "usuario": user, "status_charge": status_charge, "pix_id": order_id_card},
                )
                registrar_evento("pagamento_cartao", "em_analise", usuario=user)
                return jsonify({
                    "message": "Pagamento em análise pela operadora. Assim que aprovado, seu acesso Premium será ativado automaticamente."
                }), 202

            else:
                cancelarPedidoAtomicamenteBD(pedido_id=pedido_id, order_id=order_id_card)
                logger.error(
                    "Status inesperado do PagSeguro para %s: %s | resposta: %s",
                    user, charge.get('status'), json.dumps(charge)[:800],
                    extra={"componente": "pagseguro", "usuario": user, "status_charge": str(charge.get('status'))},
                )
                registrar_evento("pagamento_cartao", "status_inesperado")
                return jsonify({"message": "Erro ao processar a solicitação, verifique os dados inseridos"}), 500
        cancelarPedidoAtomicamenteBD(pedido_id=pedido_id, order_id=order_id_card)
        return jsonify({"message": "Erro ao processar a solicitação, verifique os dados inseridos"}), 500
    except requests.RequestException as e:
        # Timeout / falha de rede: mantém pedido 'pending' (com reference_id) para o webhook recuperar se foi cobrado
        logger.exception(
            "Falha de rede/timeout no pagamento com cartão para %s (ref=%s, %s): %s — pedido mantido pending para webhook",
            user, reference_id, type(e).__name__, e,
            extra={"componente": "pagamento", "usuario": user, "pix_id": reference_id},
        )
        registrar_evento("pagamento_cartao", "timeout_rede")
        return jsonify({"message": "Erro ao processar a solicitação"}), 500
    except Exception as e:
        # A cobrança pode ter ocorrido: o pedido segue 'pending' para o webhook ou a varredura resolverem
        logger.exception(
            "Erro no endpoint de compra com cartão para %s (%s): %s", user, type(e).__name__, e,
            extra={"componente": "pagamento", "usuario": user},
        )
        registrar_evento("pagamento_cartao", "excecao")
        return jsonify({"message": "Erro ao processar a solicitação"}), 500



@app.route('/PixPaymentController', methods=['POST'])
@jwt_required()
def PixPaymentController():
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)

    data = _json_dict()
    coupon = _normalizar_cupom(data.get('coupon'))
    cpf = data.get('cpf')
    quantidadeBots = data.get('quantity')
    precoCliente = data.get('totalPrice')

    if precoCliente is None or quantidadeBots is None:
        logger.warning(
            "PixPaymentController recebeu payload incompleto (totalPrice=%r, quantity=%r): %s",
            precoCliente, quantidadeBots,
            json.dumps(corpo_seguro(data), ensure_ascii=False, default=str),
            extra={"componente": "pagamento", "usuario": user},
        )
        registrar_evento("pagamento_pix", "payload_invalido")
        return jsonify({"message": "Dados da compra incompletos"}), 400

    # Plano único Premium: exige quantity == 1
    if not isinstance(quantidadeBots, int) or isinstance(quantidadeBots, bool) or quantidadeBots != 1:
        logger.warning(
            "PixPaymentController recebeu quantidade inválida (%r) do usuário %s",
            quantidadeBots, user,
            extra={"componente": "pagamento", "usuario": user},
        )
        registrar_evento("pagamento_pix", "quantidade_invalida", usuario=user)
        return jsonify({"message": "Quantidade inválida"}), 400

    if not _preco_valido(precoCliente):
        registrar_evento("pagamento_pix", "preco_invalido", usuario=user)
        return jsonify({"message": "Valor da compra inválido"}), 400

    dadosUsuario = getSaldoUserBD(user)
    if dadosUsuario is None:
        return jsonify({"message": "Usuário não encontrado"}), 404
    if config.usuario_eh_premium(dadosUsuario):
        logger.info(
            "PixPaymentController bloqueou recompra de usuário já Premium: %s",
            user, extra={"componente": "pagamento", "usuario": user},
        )
        registrar_evento("pagamento_pix", "ja_premium", usuario=user)
        return jsonify({"message": "Usuário já possui acesso Premium"}), 400

    # Verifica PIX já abertos no PagBank antes de gerar outro (evita pagamento duplicado)
    rec_pix = _reconciliar_pix_pendentes_usuario(user)
    if rec_pix["ja_pago"]:
        registrar_evento("pagamento_pix", "ja_premium_via_pix", usuario=user)
        return jsonify({"message": "Usuário já possui acesso Premium"}), 400

    if _reconciliar_cartoes_pendentes_usuario(user):
        registrar_evento("pagamento_pix", "ja_premium", usuario=user)
        return jsonify({"message": "Usuário já possui acesso Premium"}), 400

    precoClienteCentavos = int(round(float(precoCliente) * 100))

    if coupon:
        desconto = getCupomDiscount(coupon)
        if desconto == None or desconto == 0:
            registrar_evento("pagamento_pix", "cupom_invalido")
            return jsonify({"message": "Cupom não encontrado ou esgotado"}), 404
    else:
        desconto = 0

    if desconto == 100:
        ok_cupom, motivo = ativarPremiumComCupom100BD(user, coupon, "pix")
        if ok_cupom:
            registrar_evento("pagamento_pix", "cupom_100", usuario=user)
            return jsonify({"message": "Acesso Premium ativado com sucesso"}), 200
        if motivo == "ja_premium":
            return jsonify({"message": "Usuário já possui acesso Premium"}), 400
        registrar_evento("pagamento_pix", "cupom_esgotado", usuario=user)
        return jsonify({"message": "Cupom não encontrado ou esgotado"}), 404

    ValorDoBot = config.getValorBot()
    ValorCobrancaReais = ValorDoBot - ((desconto / 100) * ValorDoBot)
    ValorCobranca = int(round(ValorCobrancaReais * 100))

    if abs(ValorCobranca - precoClienteCentavos) >= 5:
        logger.warning(
            "Divergência de preço no PIX: servidor=%s cliente=%s (usuário %s)",
            ValorCobranca, precoClienteCentavos, user,
            extra={"componente": "pagamento", "valor_servidor": ValorCobranca, "valor_cliente": precoClienteCentavos},
        )
        registrar_evento("pagamento_pix", "divergencia_preco")
        return jsonify({"message": "Erro ao consultar valor do item, recarregue a página"}), 402

    # Cartão em análise ou sem resposta pode ter sido cobrado: não oferece um PIX ao mesmo tempo
    if temCartaoPendenteBD(user):
        registrar_evento("pagamento_pix", "bloqueado_cartao_pendente", usuario=user)
        return _resposta_cartao_pendente()

    # PIX aberto e válido: reaproveita se mesmo valor/cupom. Senão, o da Stripe é cancelado e
    # substituído; o do PagBank, que não oferece cancelamento, bloqueia até expirar.
    if rec_pix["ativos"]:
        pedido_ativo, dados_ativo = rec_pix["ativos"][0]
        valor_ativo_centavos = int(round(float(pedido_ativo["value"]) * 100))
        cupom_ativo = (pedido_ativo.get("cupom") or "").strip().upper()
        cupom_novo = (coupon or "").strip().upper()

        if abs(valor_ativo_centavos - ValorCobranca) < 5 and cupom_ativo == cupom_novo:
            reaproveitado = {
                "QR_Code": dados_ativo.get("pix_qrcode_url", ""),
                "Pix_Code": dados_ativo.get("pix_emv", ""),
                "id": pedido_ativo["pixID"],
                "tempExp": dados_ativo.get("pix_expiration_date", ""),
                "QR_Code_BASE64": dados_ativo.get("pix_qrcode_base64_url", ""),
                "qr_code_id": dados_ativo.get("qr_code_id", ""),
            }
            logger.info(
                "Reaproveitando PIX aberto %s para %s (R$ %.2f)",
                pedido_ativo["pixID"], user, ValorCobranca / 100,
                extra={"componente": "pagamento", "pix_id": pedido_ativo["pixID"], "usuario": user},
            )
            registrar_evento("pagamento_pix", "reaproveitado", usuario=user, pix_id=pedido_ativo["pixID"])
            return jsonify(reaproveitado), 200

        pagbank_aberto = next(
            (p["pixID"] for p, _ in rec_pix["ativos"]
             if (p.get("gateway") or inferirGatewayPedido(p["pixID"])) != "stripe"),
            None,
        )
        if pagbank_aberto:
            logger.info(
                "PixPaymentController bloqueou novo PIX para %s: já existe PIX aberto %s com valor/cupom diferente",
                user, pagbank_aberto,
                extra={"componente": "pagamento", "pix_id": pagbank_aberto, "usuario": user},
            )
            registrar_evento("pagamento_pix", "bloqueado_pix_aberto", usuario=user)
            return jsonify({
                "message": "Você já possui um PIX em aberto. Conclua o pagamento pendente ou aguarde a expiração para gerar outro."
            }), 409

    # Inclui os PIX cuja consulta falhou acima: sem confirmação da Stripe, não gera outro
    cancelamento = _cancelar_pix_stripe_abertos(user)
    if cancelamento == "pago":
        registrar_evento("pagamento_pix", "ja_premium_via_pix", usuario=user)
        return jsonify({"message": "Usuário já possui acesso Premium"}), 400
    if cancelamento != "ok":
        return _resposta_pix_nao_cancelado()

    # Reserva cupom atomicamente antes de gerar o PIX; devolve se o gateway falhar ou o PIX expirar
    cupom_reservado = False
    if coupon:
        if not consumirCupomAtomicamenteBD(coupon):
            registrar_evento("pagamento_pix", "cupom_esgotado", usuario=user)
            return jsonify({"message": "Cupom não encontrado ou esgotado"}), 404
        cupom_reservado = True

    gateway_ativo = pixCode.getGatewayAtivo()
    try:
        pix = pixCode.createPIX(ValorCobranca / 100, cpf, usuario=user)
    except Exception as e:
        if cupom_reservado:
            devolverCupomBD(coupon)
        logger.exception(
            "Erro ao gerar PIX (%s) para %s (%s): %s", gateway_ativo, user, type(e).__name__, e,
            extra={"componente": gateway_ativo, "usuario": user, "valor": ValorCobranca / 100},
        )
        registrar_evento("pagamento_pix", "excecao")
        return jsonify({"message": "Erro ao processar a solicitação"}), 500

    if pix == "erro":
        if cupom_reservado:
            devolverCupomBD(coupon)
        logger.error(
            "Gateway PIX (%s) não retornou um PIX válido para %s (valor R$ %.2f) — veja o log "
            "imediatamente acima para o motivo exato",
            gateway_ativo, user, ValorCobranca / 100,
            extra={"componente": gateway_ativo, "usuario": user},
        )
        registrar_evento("pagamento_pix", "falha_gateway")
        return jsonify({"message": "Verifique os dados inseridos ou tente novamente mais tarde"}), 500

    orderID = pix['id']
    gateway_usado = (pix.get("gateway") if isinstance(pix, dict) else "") or inferirGatewayPedido(orderID, gateway_ativo)
    try:
        adicionarPedidoBD(
            "pix", user, ValorCobranca / 100, status="pending",
            pixID=orderID, numBots="premium", cupom=coupon, gateway=gateway_usado,
        )
    except Exception:
        if cupom_reservado:
            devolverCupomBD(coupon)
        raise

    # Um cartão pode ter sido enviado enquanto o PIX era criado: com o pedido já gravado, ou o
    # cartão enxerga este PIX, ou este PIX enxerga o cartão
    if temCartaoPendenteBD(user):
        _cancelar_pix_stripe_abertos(user)
        if gateway_usado != "stripe":
            cancelarPixAtomicamenteBD(orderID)  # o código não chegou a ser mostrado ao aluno
        registrar_evento("pagamento_pix", "bloqueado_cartao_pendente", usuario=user)
        return _resposta_cartao_pendente()

    registrar_evento("pagamento_pix", "gerado", usuario=user, pix_id=str(orderID), valor=ValorCobranca / 100)
    return jsonify(pix), 200



@app.route('/webhook/pagbank', methods=['POST'])
def webhookPagBank():
    """Recebe as notificações do PagBank e credita o pagamento na hora.

    Segurança: o corpo da notificação NÃO é usado para decidir se houve
    pagamento. Ele serve só para saber qual pedido reconferir — quem confirma
    é a consulta autenticada em GET /orders/{id}, feita dentro de
    `confirmarPagamentoWebhook`. Assim, mesmo que alguém descubra esta URL e
    mande um "PAID" forjado, nada é creditado.
    """
    corpo = request.get_data()
    token_autenticidade = request.headers.get("x-authenticity-token")

    try:
        notificacao = json.loads(corpo or b"{}")
    except ValueError as e:
        logger.error(
            "Webhook do PagBank com corpo inválido: %s | %s", e, corpo[:200],
            extra={"componente": "pagbank"},
        )
        return jsonify({"error": "payload inválido"}), 400

    if not isinstance(notificacao, dict):
        logger.warning(
            "Webhook do PagBank com JSON não-objeto: %s", type(notificacao).__name__,
            extra={"componente": "pagbank"},
        )
        return jsonify({"error": "payload inválido"}), 400

    # O id do pedido vem no corpo e também no header x-product-id; reference_id permite casar cartão pós-timeout.
    order_id = notificacao.get("id") or request.headers.get("x-product-id")
    reference_id = notificacao.get("reference_id")
    definir_contexto(pix_id=str(order_id or reference_id or ""))

    autentico = pixCode.verificarAutenticidade(corpo, token_autenticidade)
    if not autentico:
        logger.warning(
            "Notificação do PagBank sem x-authenticity-token válido (origem %s) — "
            "seguindo com reconferência via API, que é a fonte da verdade",
            request.remote_addr,
            extra={"componente": "pagbank", "pix_id": str(order_id or reference_id or ""),
                   "header_presente": bool(token_autenticidade)},
        )

    logger.info(
        "Webhook do PagBank recebido para o pedido %s (ref=%s, autenticidade verificada: %s)",
        order_id, reference_id or "-", autentico,
        extra={"componente": "pagbank", "pix_id": str(order_id or reference_id or "")},
    )

    try:
        pixCode.confirmarPagamentoWebhook(order_id, reference_id=reference_id)
    except Exception as e:
        logger.exception(
            "Falha ao processar a notificação do PagBank (%s): %s", type(e).__name__, e,
            extra={"componente": "pagbank", "pix_id": str(order_id or reference_id or "")},
        )
        return jsonify({"error": "falha ao processar"}), 500

    return jsonify({"recebido": True}), 200


@app.route('/webhook/stripe', methods=['POST'])
def webhookStripe():
    """Recebe notificações assinadas da Stripe (HMAC) e ativa Premium na hora.

    Permanece sempre ativo em paralelo a /webhook/pagbank, mesmo quando o
    gateway PIX ativo no painel admin for PagBank, para que PIX gerados
    anteriormente na Stripe ainda sejam confirmados normalmente.
    """
    corpo = request.get_data()
    assinatura = request.headers.get("Stripe-Signature")

    try:
        evento = pixCode.pixCode_stripe.construirEventoWebhook(corpo, assinatura)
    except RuntimeError as erro:
        logger.error(
            "Webhook da Stripe recusado: %s", erro,
            extra={"componente": "stripe"},
        )
        return jsonify({"error": "webhook stripe não configurado"}), 503
    except Exception as erro:
        logger.warning(
            "Webhook da Stripe com assinatura ou payload inválido (%s): %s",
            type(erro).__name__, erro,
            extra={"componente": "stripe"},
        )
        return jsonify({"error": "assinatura ou payload inválido"}), 400

    tipo_evento = str(evento.get("type") or "")
    objeto = (evento.get("data") or {}).get("object") or {}
    pi_id = str(objeto.get("id") or "").strip()
    definir_contexto(pix_id=pi_id)

    logger.info(
        "Webhook da Stripe recebido: %s (pi=%s)",
        tipo_evento, pi_id or "-",
        extra={"componente": "stripe", "pix_id": pi_id},
    )

    try:
        pixCode.confirmarPagamentoWebhookStripe(evento)
    except Exception as erro:
        logger.exception(
            "Falha ao processar a notificação da Stripe (%s): %s",
            type(erro).__name__, erro,
            extra={"componente": "stripe", "pix_id": pi_id},
        )
        return jsonify({"error": "falha ao processar"}), 500

    return jsonify({"recebido": True}), 200


@app.route('/ReciveAppmax', methods=['GET', 'POST'])
def reciveAppMaxRequest():
    """Rota legada da AppMax. Mantida para não quebrar nada que ainda a chame:
    apenas dispara a varredura dos PIX pendentes (que hoje consulta o PagBank)."""
    logger.info("Endpoint legado /ReciveAppmax acionado", extra={"componente": "pagamento"})
    try:
        pixCode.VerifyPaymentPix()
    except Exception as e:
        logger.exception(
            "Falha ao processar a chamada em /ReciveAppmax (%s): %s", type(e).__name__, e,
            extra={"componente": "pagamento"},
        )
    return "ok"

@app.route('/PixGetData', methods=['POST'])
@jwt_required()
def getPixData():
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)

    dataRecive = _json_dict()
    pix_id = str(dataRecive.get('id') or '').strip()
    if not pix_id:
        return jsonify({"message": "ID do PIX não informado"}), 400

    definir_contexto(pix_id=pix_id)
    pedido = getPedidoPixPorIdBD(pix_id)
    if pedido is None:
        return jsonify({"message": "PIX não encontrado"}), 404
    if str(pedido.get("user") or "").strip() != user:
        logger.warning(
            "Acesso negado ao PIX %s pelo usuário %s",
            pix_id, user, extra={"componente": "seguranca", "pix_id": pix_id, "usuario": user},
        )
        return jsonify({"message": "Permissão negada"}), 403

    pixCode.checkPixTimeControl(pixCode.MINUTOS_ENTRE_CHECAGENS_PIX)
    gw = pedido.get("gateway") or inferirGatewayPedido(pix_id)
    data = pixCode.getPaymentPix(pix_id, gateway=gw)

    if data == "erro" or not isinstance(data, dict):
        logger.error(
            "Gateway (%s) não retornou dados do PIX %s (retorno: %r)", gw, pix_id, data,
            extra={"componente": gw, "pix_id": pix_id},
        )
        return jsonify({"message": "Não foi possível consultar o PIX"}), 502

    faltando = [c for c in ("total", "status", "pix_qrcode", "pix_emv", "pix_expiration_date", "pix_creation_date") if c not in data]
    if faltando:
        logger.error(
            "Resposta do gateway (%s) para o PIX %s sem os campos %s: %s",
            gw, pix_id, faltando, json.dumps(data, default=str)[:600],
            extra={"componente": gw, "pix_id": pix_id},
        )
        return jsonify({"message": "Resposta inválida do provedor de pagamento"}), 502

    STATUS_PARA_O_FRONT = {"pago": "integrado", "cancelado": "cancelado", "pending": "pendente"}

    # Ativa Premium imediatamente se o PagBank já confirmou pagamento (sem esperar varredura)
    status_local = str(pedido.get("status") or "").lower()
    if data.get("status") == "pago" and status_local not in ("pago", "paid"):
        pixCode.pixPago(pix_id, permitir_de_cancelado=True)
    elif data.get("status") == "cancelado" and status_local == "pending":
        cancelarPixAtomicamenteBD(pix_id)

    if not data.get('pix_qrcode'):
        logger.warning(
            "PIX %s será exibido sem a imagem do QR Code (o código copia-e-cola está ok)",
            pix_id, extra={"componente": "pagbank", "pix_id": pix_id},
        )

    retorno = {
        "total": data['total'],
        "status": STATUS_PARA_O_FRONT.get(data['status'], data['status']),
        "pixQrCode": data['pix_qrcode'],
        "pixCode": data['pix_emv'],
        "expDate": data['pix_expiration_date'],
        "creationDate": data['pix_creation_date']
    }
    return retorno, 200


@app.route('/GetOpenPix', methods=['POST'])
@jwt_required()
def getOpenPix():
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)
    retorno = getPix_openFromUserBD(user)

    return retorno, 200


@app.route('/indicacoes', methods=['POST'])
@jwt_required()
def indication():
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)
    dados = getSaldoUserBD(user)
    if dados is None:
        logger.error(
            "indicacoes: usuário %s autenticado não existe no banco", user,
            extra={"componente": "usuario"},
        )
        return jsonify({"error": "Usuário não encontrado"}), 404
    return {"numero_premio": config.getNumIndicacoesPremium(), "indicacoes": dados.get('indicacao', 0)}, 200

@app.route('/userData', methods=['POST'])
@jwt_required()
def userData():
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)
    dados = getDadosUserBD(user)
    if dados is None:
        logger.error(
            "userData: usuário %s autenticado não existe no banco", user,
            extra={"componente": "usuario"},
        )
        return jsonify({"error": "Usuário não encontrado"}), 404
    return {"cpf": dados.get('cpf', ''), "nascimento": dados.get('nascimento', '')}, 200

@app.route('/verifyPremium', methods=['POST'])
@jwt_required()
def verifyPremium():
    user = get_jwt_identity().strip()
    definir_contexto(usuario=user)
    dados = getSaldoUserBD(user)
    if dados is None:
        logger.error(
            "verifyPremium: usuário %s autenticado não existe no banco", user,
            extra={"componente": "usuario"},
        )
        return jsonify({"error": "Usuário não encontrado"}), 404
    if config.usuario_eh_premium(dados):
        return "premium", 401
    else:
        return "free", 200


if __name__ == '__main__':
    import startup_check
    startup_check.validar_inicializacao_ou_sair(contexto="flask_dev", db_client=db)
    app.run(host='0.0.0.0', port=5000, debug=False)
