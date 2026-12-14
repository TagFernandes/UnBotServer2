import contextlib
import os
import re
import tempfile
import threading
import time
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from dotenv import load_dotenv

import config
from telemetria import logger, monitorar_dependencia

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

load_dotenv()

SIGAA_LOGIN_URL = os.getenv("SIGAA_LOGIN_URL", "https://sigaa.unb.br/")
SIGAA_CONNECT_TIMEOUT = float(os.getenv("SIGAA_CONNECT_TIMEOUT", "5"))
_SIGAA_HOSTS_VALIDOS = ("sig.unb.br", "sigaa.unb.br")

_HEADERS_PADRAO = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}

_LOCK_DIR = (
    "/dev/shm"
    if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK)
    else tempfile.gettempdir()
)
_LOCK_PREFIXO = "unbot_sigaa_slot_"
_POLL_INTERVALO_SEGUNDOS = 0.05

# Controle em memória usado no Windows (onde fcntl não existe)
_condicao_slots = threading.Condition()
_slots_em_uso = 0

_PADROES_CREDENCIAIS_INVALIDAS = (
    "credenciais inválidas",
    "credenciais invalidas",
    "usuário ou senha",
    "usuario ou senha",
    "senha incorreta",
    "invalid credentials",
)
_RE_ERRO_LOGIN = re.compile(
    r'<(?:p|div|span)\b[^>]*(?:id=["\']errors["\']|class=["\'][^"\']*login-error[^"\']*["\'])[^>]*>(.*?)</(?:p|div|span)>',
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_TAGS_HTML = re.compile(r"<[^>]+>")


class _FormLoginParser(HTMLParser):
    """Extrai o formulário de login do CAS (action e campos hidden/inputs)."""

    def __init__(self):
        super().__init__()
        self.forms = []
        self._form_atual = None

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == "form":
            self._form_atual = {"attrs": d, "inputs": []}
            self.forms.append(self._form_atual)
        elif tag == "input" and self._form_atual is not None:
            self._form_atual["inputs"].append(d)

    def handle_endtag(self, tag):
        if tag == "form":
            self._form_atual = None

    def obter_form_login(self):
        """Retorna o primeiro formulário que contenha campos username e password."""
        for form in self.forms:
            nomes = {inp.get("name") for inp in form["inputs"]}
            if "username" in nomes and "password" in nomes:
                return form
        return None


@contextlib.contextmanager
def _adquirir_slot_linux(fila_timeout: float):
    """Adquire um slot de concorrência entre threads e processos via fcntl.flock.

    Cada slot corresponde a um arquivo dedicado em /dev/shm (ou /tmp). O limite
    máximo é relido dinamicamente de config.txt a cada tentativa, permitindo
    ajustes em tempo real pelo painel admin sem reiniciar o servidor.
    """
    prazo = time.monotonic() + max(0.0, float(fila_timeout))
    arquivo_lock = None

    while True:
        limite = config.getSigaaMaxConcorrencia()
        for indice in range(limite):
            caminho = os.path.join(_LOCK_DIR, f"{_LOCK_PREFIXO}{indice}.lock")
            f = None
            try:
                f = open(caminho, "a+")
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                arquivo_lock = f
                break
            except BlockingIOError:
                if f is not None:
                    f.close()
            except OSError as erro:
                if f is not None:
                    f.close()
                logger.warning(
                    "Falha ao abrir lock de slot %s (%s): %s",
                    caminho, type(erro).__name__, erro,
                    extra={"componente": "siloc", "etapa": "slot-lock"},
                )

        if arquivo_lock is not None:
            break

        restante = prazo - time.monotonic()
        if restante <= 0:
            yield False
            return
        time.sleep(min(_POLL_INTERVALO_SEGUNDOS, restante))

    try:
        yield True
    finally:
        try:
            fcntl.flock(arquivo_lock.fileno(), fcntl.LOCK_UN)
        finally:
            arquivo_lock.close()


@contextlib.contextmanager
def _adquirir_slot_memoria(fila_timeout: float):
    """Adquire um slot de concorrência em memória (usado no Windows)."""
    global _slots_em_uso
    prazo = time.monotonic() + max(0.0, float(fila_timeout))
    adquirido = False

    with _condicao_slots:
        while True:
            limite = config.getSigaaMaxConcorrencia()
            if _slots_em_uso < limite:
                _slots_em_uso += 1
                adquirido = True
                break

            restante = prazo - time.monotonic()
            if restante <= 0:
                break
            _condicao_slots.wait(timeout=min(0.2, restante))

    if not adquirido:
        yield False
        return

    try:
        yield True
    finally:
        with _condicao_slots:
            _slots_em_uso = max(0, _slots_em_uso - 1)
            _condicao_slots.notify_all()


def _adquirir_slot(fila_timeout: float):
    if fcntl is not None:
        return _adquirir_slot_linux(fila_timeout)
    return _adquirir_slot_memoria(fila_timeout)


def _eh_redirect_sucesso_cas(resposta) -> bool:
    """Confirma redirecionamento 3xx do CAS de volta ao SIGAA com ticket ST-*."""
    if resposta.status_code not in (301, 302, 303, 307, 308):
        return False

    location = resposta.headers.get("Location", "")
    if not location:
        return False

    parsed = urlparse(location)
    host = (parsed.hostname or "").lower()
    caminho = (parsed.path or "").lower()
    eh_destino_sigaa = (
        host in _SIGAA_HOSTS_VALIDOS
        or (host.endswith(".unb.br") and "/sigaa" in caminho)
    )
    if not eh_destino_sigaa:
        return False

    tickets = parse_qs(parsed.query).get("ticket", [])
    return any(ticket.startswith("ST-") for ticket in tickets)


def _extrair_erro_login(html: str) -> str:
    """Extrai o texto limpo do bloco de erro do CAS, se presente."""
    match = _RE_ERRO_LOGIN.search(html or "")
    if not match:
        return ""
    texto = _RE_TAGS_HTML.sub("", match.group(1))
    return " ".join(texto.split()).strip()


def _eh_credencial_invalida(html: str) -> bool:
    corpo_lower = (html or "").lower()
    if any(padrao in corpo_lower for padrao in _PADROES_CREDENCIAIS_INVALIDAS):
        return True
    erro_bloco = _extrair_erro_login(html).lower()
    return any(padrao in erro_bloco for padrao in _PADROES_CREDENCIAIS_INVALIDAS)


def _criar_sessao() -> requests.Session:
    sessao = requests.Session()
    sessao.headers.update(_HEADERS_PADRAO)
    return sessao


def _validar_no_cas(matricula: str, senha: str, http_timeout: float) -> str:
    timeout_tupla = (SIGAA_CONNECT_TIMEOUT, float(http_timeout))

    with _criar_sessao() as sessao:
        # 1. Abre o SIGAA e segue o redirect até o formulário de login do CAS
        try:
            with monitorar_dependencia("siloc", "sigaa-login-get", usuario=matricula):
                resposta_form = sessao.get(
                    SIGAA_LOGIN_URL,
                    timeout=timeout_tupla,
                    allow_redirects=True,
                )
        except requests.exceptions.Timeout as e:
            logger.warning(
                "Timeout ao carregar tela de login do SIGAA/CAS para matrícula %s (%s): %s",
                matricula, type(e).__name__, e,
                extra={"componente": "siloc", "etapa": "sigaa-login-get"},
            )
            return "TimeOut"
        except requests.exceptions.RequestException as e:
            logger.exception(
                "Erro de conexão ao acessar SIGAA/CAS (%s): %s",
                type(e).__name__, e,
                extra={"componente": "siloc", "etapa": "sigaa-login-get"},
            )
            return "ErroConexao"

        if resposta_form.status_code >= 400:
            logger.error(
                "SIGAA/CAS retornou HTTP %s ao carregar tela de login para matrícula %s",
                resposta_form.status_code, matricula,
                extra={"componente": "siloc", "etapa": "sigaa-login-get",
                       "status": resposta_form.status_code},
            )
            return "ErroHTTP"

        parser = _FormLoginParser()
        parser.feed(resposta_form.text)
        form = parser.obter_form_login()
        if form is None:
            logger.error(
                "Formulário de login do CAS não encontrado em %s (HTTP %s) para matrícula %s",
                resposta_form.url, resposta_form.status_code, matricula,
                extra={"componente": "siloc", "etapa": "sigaa-login-get",
                       "status": resposta_form.status_code},
            )
            return "Erro nao mapeado"

        payload = {}
        for inp in form["inputs"]:
            nome = inp.get("name")
            if not nome:
                continue
            tipo_inp = str(inp.get("type") or "text").lower()
            # Não envia checkboxes/radios desmarcados (ex.: warn=true no CAS) nem botões não clicados
            if tipo_inp in ("checkbox", "radio") and "checked" not in inp:
                continue
            if tipo_inp in ("button", "reset", "file", "image"):
                continue
            payload[nome] = inp.get("value", "")

        payload["username"] = matricula
        payload["password"] = senha

        action = form["attrs"].get("action", "")
        post_url = urljoin(resposta_form.url, action) if action else resposta_form.url

        # 2. Envia credenciais ao CAS sem seguir o redirect de volta ao portal JSF
        try:
            with monitorar_dependencia("siloc", "check-login", usuario=matricula):
                resposta_login = sessao.post(
                    post_url,
                    data=payload,
                    timeout=timeout_tupla,
                    allow_redirects=False,
                )
        except requests.exceptions.Timeout as e:
            logger.warning(
                "Timeout ao autenticar matrícula %s no CAS (%s): %s",
                matricula, type(e).__name__, e,
                extra={"componente": "siloc", "etapa": "check-login"},
            )
            return "TimeOut"
        except requests.exceptions.RequestException as e:
            logger.exception(
                "Erro de conexão ao autenticar matrícula %s no CAS (%s): %s",
                matricula, type(e).__name__, e,
                extra={"componente": "siloc", "etapa": "check-login"},
            )
            return "ErroConexao"

        # 3. Classifica o retorno do CAS
        if _eh_redirect_sucesso_cas(resposta_login):
            return "True"

        if resposta_login.status_code in (200, 401) and _eh_credencial_invalida(resposta_login.text):
            return "False"

        if resposta_login.status_code >= 400:
            logger.error(
                "CAS respondeu HTTP %s sem erro de credenciais reconhecível para matrícula %s",
                resposta_login.status_code, matricula,
                extra={"componente": "siloc", "etapa": "check-login",
                       "status": resposta_login.status_code},
            )
            return "ErroHTTP"

        location_info = ""
        if resposta_login.headers.get("Location"):
            loc_parsed = urlparse(resposta_login.headers["Location"])
            location_info = f"{loc_parsed.scheme}://{loc_parsed.netloc}{loc_parsed.path}"
        erro_cas = _extrair_erro_login(resposta_login.text)
        logger.error(
            "Resposta não mapeada do CAS para matrícula %s (HTTP %s, location=%r, erro_cas=%r)",
            matricula, resposta_login.status_code, location_info, erro_cas[:200],
            extra={"componente": "siloc", "etapa": "check-login",
                   "status": resposta_login.status_code},
        )
        return "Erro nao mapeado"


def main(matricula_usuario, senha_usuario):
    """Valida matrícula e senha diretamente no CAS/SIGAA da UnB via HTTP puro.

    Retorna:
        "True"             -> credenciais válidas no SIGAA
        "False"            -> matrícula ou senha incorretas
        "TimeOut"          -> fila de concorrência lotada ou timeout do SIGAA/CAS
        "ErroConexao"      -> falha de rede/DNS/SSL ao falar com a UnB
        "ErroHTTP"         -> resposta 4xx/5xx inesperada do SIGAA/CAS
        "Erro nao mapeado" -> HTML/redirect fora do formato esperado do CAS
    """
    matricula = str(matricula_usuario or "").strip()
    senha = str(senha_usuario or "")
    if not matricula or not senha:
        return "False"

    fila_timeout = config.getSigaaFilaTimeout()
    http_timeout = config.getSigaaHttpTimeout()

    with _adquirir_slot(fila_timeout) as adquiriu:
        if not adquiriu:
            logger.warning(
                "Limite de concorrência do SIGAA atingido (%s slots, espera=%ss) para matrícula %s",
                config.getSigaaMaxConcorrencia(), fila_timeout, matricula,
                extra={"componente": "siloc", "etapa": "fila-concorrencia"},
            )
            return "TimeOut"

        return _validar_no_cas(matricula, senha, http_timeout)
