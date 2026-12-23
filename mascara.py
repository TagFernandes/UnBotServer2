"""Remove dados pessoais dos logs que saem do servidor (stdout do contêiner, lido pela monitoração central).

O arquivo local, exibido só no /admin, continua completo.
"""

import ipaddress
import re

OCULTO = "***"

# Campos cujo valor inteiro é dado pessoal ou segredo.
CAMPOS = frozenset({
    "usuario", "user", "username", "matricula", "cpf", "tax_id", "nascimento", "nome", "name", "email", "telefone",
    "phone", "phones", "customer", "holder", "ip", "remote_addr", "senha", "password", "token", "access_token",
    "authorization",
})

# Nomes gerados pelo próprio logging, sem relação com pessoas.
CAMPOS_TECNICOS = frozenset({"timestamp", "level", "logger", "module", "function", "line", "trace_id", "span_id"})

_CHAVES = "|".join(sorted(CAMPOS, key=len, reverse=True))
_JSON_TEXTO = re.compile(rf"""((?:\\?["'])(?:{_CHAVES})(?:\\?["'])\s*:\s*)(\\?["'])(.*?)(?:\2|$)""", re.I | re.S)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CPF_FORMATADO = re.compile(r"(?<!\d)\d{3}\.\d{3}\.\d{3}-\d{2}(?!\d)")
_CNPJ_FORMATADO = re.compile(r"(?<!\d)\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}(?!\d)")
_MATRICULA_FORMATADA = re.compile(r"(?<![\d/])\d{2}/\d{7}(?![\d/])")
# Matrícula (9 dígitos), nascimento (8), CPF (11) e CNPJ (14). Horário Unix tem 10 e continua visível.
_NUMEROS = re.compile(r"(?<![0-9A-Za-z.])(?:\d{8,9}|\d{11}|\d{14})(?![0-9A-Za-z]|\.\d)")
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_IPV6 = re.compile(r"(?<![\w:])[0-9A-Fa-f:]*:[0-9A-Fa-f:]*:[0-9A-Fa-f:.]*(?![\w:])")


def _ipv6(achado):
    texto = achado.group(0)
    try:
        ipaddress.IPv6Address(texto.rstrip(".:") if not texto.endswith("::") else texto)
    except ValueError:
        return texto
    return OCULTO


def texto(valor):
    valor = _JSON_TEXTO.sub(lambda m: f"{m.group(1)}{m.group(2)}{OCULTO}{m.group(2)}", valor)
    for padrao in (_EMAIL, _CPF_FORMATADO, _CNPJ_FORMATADO, _MATRICULA_FORMATADA, _IPV4):
        valor = padrao.sub(OCULTO, valor)
    valor = _IPV6.sub(_ipv6, valor)
    return _NUMEROS.sub(OCULTO, valor)


def dados(valor, campo=None):
    """Cópia de um valor de log sem dados pessoais."""
    if campo in CAMPOS_TECNICOS or valor is None or isinstance(valor, (bool, float)):
        return valor
    if campo is not None and str(campo).lower() in CAMPOS:
        return OCULTO
    if isinstance(valor, dict):
        return {chave: dados(item, chave) for chave, item in valor.items()}
    if isinstance(valor, (list, tuple, set)):
        return [dados(item) for item in valor]
    if isinstance(valor, int):
        limpo = texto(str(valor))
        return valor if limpo == str(valor) else limpo
    return texto(str(valor))
