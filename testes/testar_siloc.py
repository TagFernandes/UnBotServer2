#!/usr/bin/env python3
"""Regressão do fluxo de validação de senha local via CAS/SIGAA da UnB.

Cobre as respostas reais do CAS (sucesso via 302 + ticket ST-*, credenciais
inválidas, controle dinâmico de concorrência/fila e falhas de rede/HTTP) e
confere a mensagem que chega ao usuário final pelo app.py.
"""
import os
import sys
import tempfile
import threading
import time

RAIZ_PROJETO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROM_DIR = os.path.join(tempfile.gettempdir(), "prom_test_siloc")
os.makedirs(PROM_DIR, exist_ok=True)
os.environ["PROMETHEUS_MULTIPROC_DIR"] = PROM_DIR
os.environ["LOKI_ENABLED"] = "false"
os.environ["LOG_LEVEL"] = "CRITICAL"

sys.path.insert(0, RAIZ_PROJETO)
os.chdir(RAIZ_PROJETO)

import requests
import config
import verificadorSenha

HTML_FORM_CAS = """<!doctype html>
<html>
<body>
<form id="login-form" action="/sso-server/login;jsessionid=ABC123?service=https%3A%2F%2Fsig.unb.br%2Fsigaa%2Flogin%2Fcas" method="post">
  <input id="username" name="username" type="text" value="" />
  <input id="password" name="password" type="password" value="" />
  <input type="hidden" name="lt" value="LT-12345-ticket-sso-server" />
  <input type="hidden" name="execution" value="e1s1" />
  <input type="hidden" name="_eventId" value="submit" />
  <button name="submit" value="Submit">Entrar</button>
</form>
</body>
</html>
"""

HTML_CREDENCIAIS_INVALIDAS = """<!doctype html>
<html>
<body>
<p id="errors" class="login-error" style="color: red; margin-bottom: 0.5rem;">Credenciais inválidas.</p>
</body>
</html>
"""

URL_CAS = "https://autenticacao.unb.br/sso-server/login?service=https%3A%2F%2Fsig.unb.br%2Fsigaa%2Flogin%2Fcas"

falhas = []


def checar(nome, condicao, detalhe=""):
    print(f"  {'OK  ' if condicao else 'FALHA'}  {nome}" + (f"  ({detalhe})" if detalhe else ""))
    if not condicao:
        falhas.append(nome)


class RespostaFake:
    def __init__(self, status_code, text="", url=URL_CAS, headers=None):
        self.status_code = status_code
        self.text = text
        self.url = url
        self.headers = headers or {}


class SessaoFake:
    def __init__(self, get_fn, post_fn):
        self._get_fn = get_fn
        self._post_fn = post_fn
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def get(self, *args, **kwargs):
        return self._get_fn(*args, **kwargs)

    def post(self, *args, **kwargs):
        return self._post_fn(*args, **kwargs)


def simular(get_fn=None, post_fn=None, matricula="211039000", senha="senha-qualquer"):
    get_padrao = get_fn or (lambda *a, **k: RespostaFake(200, HTML_FORM_CAS))
    post_padrao = post_fn or (lambda *a, **k: RespostaFake(200, HTML_CREDENCIAIS_INVALIDAS))
    verificadorSenha._criar_sessao = lambda: SessaoFake(get_padrao, post_padrao)
    return verificadorSenha.main(matricula, senha)


# Mesmo mapeamento que app.py aplica em /cadastro, /reset_pass, /Update_userData e /deleteAccount
def mensagem_ao_usuario(retorno):
    return {
        "True": "sucesso",
        "False": "A senha deve ser a mesma do SIGAA",
        "TimeOut": "Servidores sobrecarregados, tente novamente mais tarde",
    }.get(retorno, "Erro ao processar a solicitação")


print("=== 1. Login válido (HTTP 302 com ticket ST-* para SIGAA) ===")
payload_capturado = {}


def post_valido(url, data=None, allow_redirects=True, **kwargs):
    payload_capturado["url"] = url
    payload_capturado["data"] = data
    payload_capturado["allow_redirects"] = allow_redirects
    return RespostaFake(
        302,
        headers={"Location": "https://sig.unb.br/sigaa/login/cas?ticket=ST-99999-abc-sso-server"},
    )


r = simular(post_fn=post_valido, matricula="  211039000  ", senha="segredo")
checar("retorna 'True'", r == "True", repr(r))
checar("POST usa allow_redirects=False", payload_capturado.get("allow_redirects") is False)
checar("matrícula recebe strip()", payload_capturado["data"]["username"] == "211039000")
checar("envia campos ocultos lt/execution/_eventId",
       payload_capturado["data"].get("lt") == "LT-12345-ticket-sso-server"
       and payload_capturado["data"].get("execution") == "e1s1"
       and payload_capturado["data"].get("_eventId") == "submit")
checar("resolve action relativo para autenticacao.unb.br",
       payload_capturado["url"].startswith("https://autenticacao.unb.br/sso-server/login;jsessionid=ABC123"))

print("\n=== 2. Credenciais inválidas (HTTP 200 + 'Credenciais inválidas.') ===")
r = simular()
checar("retorna 'False'", r == "False", repr(r))
checar("usuário vê 'A senha deve ser a mesma do SIGAA'",
       mensagem_ao_usuario(r) == "A senha deve ser a mesma do SIGAA", mensagem_ao_usuario(r))

print("\n=== 3. Matrícula ou senha vazias ===")
r = verificadorSenha.main("   ", "abc")
checar("matrícula vazia -> 'False'", r == "False", repr(r))
r = verificadorSenha.main("211039000", "")
checar("senha vazia -> 'False'", r == "False", repr(r))

print("\n=== 4. Controle de concorrência (fila cheia -> TimeOut e fila com folga -> True) ===")
orig_max = config.getSigaaMaxConcorrencia
orig_fila = config.getSigaaFilaTimeout
orig_http = config.getSigaaHttpTimeout
try:
    config.getSigaaMaxConcorrencia = lambda: 1
    config.getSigaaFilaTimeout = lambda: 0
    config.getSigaaHttpTimeout = lambda: 15

    entrou_no_slot = threading.Event()
    liberar_slot = threading.Event()

    def post_lento(*a, **k):
        entrou_no_slot.set()
        liberar_slot.wait(timeout=5)
        return RespostaFake(
            302,
            headers={"Location": "https://sig.unb.br/sigaa/login/cas?ticket=ST-1-ok"},
        )

    verificadorSenha._criar_sessao = lambda: SessaoFake(
        lambda *a, **k: RespostaFake(200, HTML_FORM_CAS),
        post_lento,
    )

    resultado_t1 = {}

    def rodar_t1():
        resultado_t1["r"] = verificadorSenha.main("111", "abc")

    t1 = threading.Thread(target=rodar_t1)
    t1.start()
    checar("thread 1 adquiriu o único slot", entrou_no_slot.wait(timeout=2))

    # Com fila=0s e 1 slot ocupado, a segunda chamada deve retornar TimeOut na hora
    r_lotado = verificadorSenha.main("222", "abc")
    checar("fila cheia retorna 'TimeOut'", r_lotado == "TimeOut", repr(r_lotado))
    checar("usuário vê aviso de sobrecarga",
           mensagem_ao_usuario(r_lotado) == "Servidores sobrecarregados, tente novamente mais tarde")

    # Agora libera a thread 1 em 0.15s com fila=2s -> a segunda chamada deve aguardar e conseguir
    config.getSigaaFilaTimeout = lambda: 2
    threading.Timer(0.15, liberar_slot.set).start()
    r_esperou = verificadorSenha.main("333", "abc")
    t1.join(timeout=5)
    checar("thread 1 concluiu com 'True'", resultado_t1.get("r") == "True", repr(resultado_t1))
    checar("thread 2 esperou o slot vagar e concluiu com 'True'", r_esperou == "True", repr(r_esperou))
finally:
    config.getSigaaMaxConcorrencia = orig_max
    config.getSigaaFilaTimeout = orig_fila
    config.getSigaaHttpTimeout = orig_http

print("\n=== 5. Falhas técnicas (Timeout, Conexão, HTTP 5xx, Redirect sem ticket) ===")
def raise_timeout(*a, **k):
    raise requests.exceptions.ReadTimeout("timeout simulado")

def raise_conn(*a, **k):
    raise requests.exceptions.ConnectionError("dns falhou")

r = simular(post_fn=raise_timeout)
checar("ReadTimeout no POST -> 'TimeOut'", r == "TimeOut", repr(r))

r = simular(get_fn=raise_timeout)
checar("ReadTimeout no GET -> 'TimeOut'", r == "TimeOut", repr(r))

r = simular(get_fn=raise_conn)
checar("ConnectionError no GET -> 'ErroConexao'", r == "ErroConexao", repr(r))

r = simular(post_fn=lambda *a, **k: RespostaFake(503, "<html>Service Unavailable</html>"))
checar("HTTP 503 no POST -> 'ErroHTTP'", r == "ErroHTTP", repr(r))
checar("usuário vê 'Erro ao processar a solicitação'",
       mensagem_ao_usuario(r) == "Erro ao processar a solicitação")

r = simular(post_fn=lambda *a, **k: RespostaFake(302, headers={"Location": "https://autenticacao.unb.br/trocar-senha"}))
checar("302 para outro destino sem ticket ST-* -> 'Erro nao mapeado'", r == "Erro nao mapeado", repr(r))

r = simular(get_fn=lambda *a, **k: RespostaFake(200, "<html>Manutenção programada</html>"))
checar("HTML sem form de login -> 'Erro nao mapeado'", r == "Erro nao mapeado", repr(r))

print()
if falhas:
    print(f"✗ {len(falhas)} falha(s): {falhas}")
    sys.exit(1)
print("✓ todos os casos passaram")
