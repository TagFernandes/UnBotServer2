#!/usr/bin/env python3
"""Motor único de checagem de inicialização e diagnóstico do UnBot-Server2.

Este módulo só importa biblioteca padrão no nível de módulo para conseguir
diagnosticar inclusive a ausência de dependências do `requirements.txt` sem
quebrar no `import`.

Modos disponíveis em `executar_checagens(modo=...)`:
- ``boot``:   validação fail-fast de inicialização (dependências, .env,
              config.txt, armazenamento local e conectividade real com
              Firestore — 1 leitura leve). Salva o relatório em disco para
              consulta posterior no painel /admin.
- ``local``:  checagens locais + estado de runtime (0 leituras no Firestore
              e 0 chamadas HTTP externas). Usado ao abrir a aba Diagnóstico
              no /admin.
- ``online``: tudo do modo ``local`` + testes sob demanda em serviços externos
              (Firestore, PagBank, Stripe, SIGAA e Loki/OTel se habilitados).

Uso via CLI:
    python startup_check.py              # modo boot (mesmo do Gunicorn/Flask)
    python startup_check.py --online     # inclui testes online externos
    python startup_check.py --local      # somente checagens locais/offline
    python startup_check.py --json       # imprime relatório em JSON
"""

from __future__ import annotations

import argparse
import ast
from datetime import datetime
import importlib
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CAMINHO_ENV_PADRAO = os.path.join(BASE_DIR, ".env")
CAMINHO_CONFIG_PADRAO = os.path.join(BASE_DIR, "config.txt")
CAMINHO_OFERTA_PADRAO = os.path.join(BASE_DIR, "oferta.json")
CAMINHO_ULTIMO_BOOT_PADRAO = os.path.join(BASE_DIR, "data", ".ultimo_boot_diagnostico.json")

# Dependências obrigatórias (nome_import, pacote_pip)
DEPENDENCIAS_OBRIGATORIAS = (
    ("flask", "Flask"),
    ("flask_cors", "flask-cors"),
    ("flask_jwt_extended", "Flask-JWT-Extended"),
    ("werkzeug", "Werkzeug"),
    ("dotenv", "python-dotenv"),
    ("requests", "requests"),
    ("bs4", "beautifulsoup4"),
    ("cryptography", "cryptography"),
    ("firebase_admin", "firebase-admin"),
    ("stripe", "stripe"),
    ("prometheus_client", "prometheus-client"),
    ("prometheus_flask_exporter", "prometheus-flask-exporter"),
)

DEPENDENCIAS_OTEL = (
    ("opentelemetry.trace", "opentelemetry-api"),
    ("opentelemetry.sdk.trace", "opentelemetry-sdk"),
    ("opentelemetry.exporter.otlp.proto.grpc.trace_exporter", "opentelemetry-exporter-otlp-proto-grpc"),
    ("opentelemetry.instrumentation.flask", "opentelemetry-instrumentation-flask"),
    ("opentelemetry.instrumentation.requests", "opentelemetry-instrumentation-requests"),
)

# Metadados fallback caso `config.py` não possa ser importado (ex.: dependência faltando)
_CAMPOS_CONFIG_FALLBACK = (
    {"chave": "BOT_VALUE", "tipo": "float", "min": 0.0},
    {"chave": "VERSION_SOFTWARE", "tipo": "str"},
    {"chave": "TIME_COOLDOWN", "tipo": "int", "min": 0},
    {"chave": "numeroDeBotsIniciais", "tipo": "int", "min": 0},
    {"chave": "LIMITE_BOTS_PREMIUM", "tipo": "int", "min": 1},
    {"chave": "BOTS_PREMIUM", "tipo": "int", "min": 1},
    {"chave": "indicacaoPremioBots", "tipo": "int", "min": 0},
    {"chave": "INDICACOES", "tipo": "int", "min": 0},
    {"chave": "TYPE_BOT_VERSION", "tipo": "int", "min": 1},
    {"chave": "SIGAA_MAX_CONCORRENCIA", "tipo": "int", "min": 1},
    {"chave": "SIGAA_FILA_TIMEOUT", "tipo": "int", "min": 0},
    {"chave": "SIGAA_HTTP_TIMEOUT", "tipo": "int", "min": 3},
    {"chave": "OFERTA_MODO", "tipo": "str", "opcoes": ["AUTO", "MANUAL"], "maiusculo": True},
    {"chave": "OFERTA_ANO", "tipo": "int", "min": 2000, "max": 2100},
    {"chave": "OFERTA_SEMESTRE", "tipo": "int", "opcoes": [1, 2, 4]},
    {"chave": "OFERTA_INTERVALO_HORAS", "tipo": "int", "min": 1, "max": 168},
    {"chave": "PIX_GATEWAY", "tipo": "str", "opcoes": ["STRIPE", "PAGBANK"], "maiusculo": True},
)

ESPACO_DISCO_AVISO_MB = 200
JWT_MIN_RECOMENDADO = 32
ADMIN_SENHA_MIN_RECOMENDADO = 8


def _bool_env(nome: str, padrao: bool = False) -> bool:
    valor = os.getenv(nome)
    if valor is None:
        return padrao
    return valor.strip().lower() in ("1", "true", "yes", "on")


def _agora_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _item(
    check_id: str,
    categoria: str,
    nome: str,
    status: str,
    mensagem: str,
    *,
    bloqueante: bool = True,
    detalhe: str = "",
    duracao_ms: float = 0.0,
) -> dict:
    return {
        "id": check_id,
        "categoria": categoria,
        "nome": nome,
        "status": status,  # ok | aviso | erro | nao_testado
        "bloqueante": bool(bloqueante),
        "mensagem": mensagem,
        "detalhe": detalhe,
        "duracao_ms": round(float(duracao_ms), 1),
    }


def _medir(fn):
    inicio = time.perf_counter()
    resultado = fn()
    ms = (time.perf_counter() - inicio) * 1000.0
    if isinstance(resultado, dict):
        resultado["duracao_ms"] = round(ms, 1)
    return resultado


def _carregar_env_se_disponivel(caminho_env: str = CAMINHO_ENV_PADRAO) -> None:
    """Carrega .env sem sobrescrever variáveis já definidas no ambiente."""
    try:
        from dotenv import load_dotenv
        if os.path.isfile(caminho_env):
            load_dotenv(caminho_env, override=False)
    except Exception:
        pass


def _obter_caminho_ultimo_boot() -> str:
    override = (os.getenv("STARTUP_CHECK_STATE_PATH") or "").strip()
    if override:
        return override
    sqlite_path = (os.getenv("SQLITE_PATH") or "").strip()
    if sqlite_path:
        pasta = os.path.dirname(os.path.abspath(sqlite_path))
        if pasta:
            return os.path.join(pasta, ".ultimo_boot_diagnostico.json")
    return CAMINHO_ULTIMO_BOOT_PADRAO


def _obter_campos_config():
    cfg = sys.modules.get("config")
    if cfg is not None and hasattr(cfg, "CAMPOS_CONFIG"):
        return list(cfg.CAMPOS_CONFIG)
    caminho_cfg_py = os.path.join(BASE_DIR, "config.py")
    try:
        with open(caminho_cfg_py, "r", encoding="utf-8") as f:
            arvore = ast.parse(f.read(), filename=caminho_cfg_py)
        for node in arvore.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "CAMPOS_CONFIG":
                        valor = ast.literal_eval(node.value)
                        if isinstance(valor, list):
                            return list(valor)
    except Exception:
        pass
    return list(_CAMPOS_CONFIG_FALLBACK)


def _ler_config_bruto(caminho_config: str):
    """Lê config.txt sem depender de `config.py`, retornando (dados, linhas_malformadas)."""
    dados = {}
    malformadas = []
    with open(caminho_config, "r", encoding="utf-8") as f:
        for numero, raw in enumerate(f, start=1):
            linha = raw.strip()
            if not linha or linha.startswith("#"):
                continue
            if "=" not in linha:
                malformadas.append(numero)
                continue
            chave, valor = linha.split("=", 1)
            dados[chave.strip()] = valor.strip()
    return dados, malformadas


def _validar_valor_campo_config(meta: dict, valor: str) -> str | None:
    """Valida um campo conforme metadados de `CAMPOS_CONFIG`. Retorna mensagem de erro ou None."""
    chave = meta["chave"]
    tipo = meta["tipo"]
    texto = (valor or "").strip()
    if texto == "":
        return f"'{chave}' está vazio"

    if tipo == "float":
        try:
            num = float(texto.replace(",", "."))
        except ValueError:
            return f"'{chave}' deve ser decimal (valor inválido)"
        if "min" in meta and num < meta["min"]:
            return f"'{chave}' deve ser >= {meta['min']}"
        if "max" in meta and num > meta["max"]:
            return f"'{chave}' deve ser <= {meta['max']}"
        return None

    if tipo == "int":
        try:
            num = int(texto)
        except ValueError:
            return f"'{chave}' deve ser inteiro (valor inválido)"
        if "min" in meta and num < meta["min"]:
            return f"'{chave}' deve ser >= {meta['min']}"
        if "max" in meta and num > meta["max"]:
            return f"'{chave}' deve ser <= {meta['max']}"
        if "opcoes" in meta and num not in meta["opcoes"]:
            opcoes = ", ".join(str(o) for o in meta["opcoes"])
            return f"'{chave}' deve ser um de: {opcoes}"
        return None

    # tipo == "str"
    comparar = texto.upper() if meta.get("maiusculo") else texto
    if "opcoes" in meta and comparar not in meta["opcoes"]:
        opcoes = ", ".join(str(o) for o in meta["opcoes"])
        return f"'{chave}' deve ser um de: {opcoes}"
    return None


def _testar_escrita_diretorio(caminho_dir: str) -> tuple[bool, str]:
    try:
        os.makedirs(caminho_dir, exist_ok=True)
        teste_path = os.path.join(
            caminho_dir,
            f".unbot_write_test_{os.getpid()}_{threading.get_ident()}_{uuid.uuid4().hex[:6]}",
        )
        with open(teste_path, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(teste_path)
        return True, ""
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _validar_url(valor: str) -> bool:
    try:
        parsed = urlparse(valor)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def _extrair_host_porta_endpoint(endpoint: str, porta_padrao: int = 4317) -> tuple[str, int] | None:
    texto = (endpoint or "").strip()
    if not texto:
        return None
    if "://" in texto:
        parsed = urlparse(texto)
        if not parsed.hostname:
            return None
        porta = parsed.port or (443 if parsed.scheme == "https" else 80)
        return parsed.hostname, porta
    if ":" in texto:
        host, porta_str = texto.rsplit(":", 1)
        try:
            return host.strip("[]"), int(porta_str)
        except ValueError:
            return None
    return texto, porta_padrao


# ---------------------------------------------------------------------------
# Checagens individuais — Dependências & Runtime
# ---------------------------------------------------------------------------

def checar_dependencias_python() -> dict:
    def _run():
        faltando = []
        for modulo, pacote in DEPENDENCIAS_OBRIGATORIAS:
            try:
                importlib.import_module(modulo)
            except Exception:
                faltando.append(pacote)

        if faltando:
            return _item(
                "deps_python",
                "Dependências",
                "Pacotes Python obrigatórios",
                "erro",
                f"Pacotes ausentes: {', '.join(faltando)}",
                bloqueante=True,
                detalhe="Execute: pip install -r requirements.txt",
            )
        return _item(
            "deps_python",
            "Dependências",
            "Pacotes Python obrigatórios",
            "ok",
            f"Todos os {len(DEPENDENCIAS_OBRIGATORIAS)} pacotes obrigatórios importados com sucesso.",
            bloqueante=True,
            detalhe=f"Python {sys.version.split()[0]}",
        )

    return _medir(_run)


def checar_timezone() -> dict:
    def _run():
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo("America/Sao_Paulo")
            agora = datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S %Z")
            return _item(
                "deps_timezone",
                "Dependências",
                "Fuso horário (America/Sao_Paulo)",
                "ok",
                "Base de fusos horários disponível.",
                bloqueante=True,
                detalhe=agora,
            )
        except Exception as exc:
            return _item(
                "deps_timezone",
                "Dependências",
                "Fuso horário (America/Sao_Paulo)",
                "erro",
                f"Não foi possível carregar America/Sao_Paulo ({type(exc).__name__}).",
                bloqueante=True,
                detalhe="Instale o pacote 'tzdata' (obrigatório no Windows).",
            )

    return _medir(_run)


def checar_dependencias_observabilidade() -> dict:
    def _run():
        loki_ativo = _bool_env("LOKI_ENABLED", False)
        otel_ativo = _bool_env("OTEL_ENABLED", False)
        faltando = []

        if loki_ativo:
            try:
                importlib.import_module("loki_logger_handler.loki_logger_handler")
            except Exception:
                faltando.append("loki-logger-handler")

        if otel_ativo:
            for modulo, pacote in DEPENDENCIAS_OTEL:
                try:
                    importlib.import_module(modulo)
                except Exception:
                    faltando.append(pacote)

        if faltando:
            return _item(
                "deps_observabilidade",
                "Dependências",
                "Pacotes de observabilidade (Loki / OTel)",
                "erro",
                f"Observabilidade habilitada, mas faltam pacotes: {', '.join(faltando)}",
                bloqueante=True,
                detalhe="Instale os pacotes ou desative LOKI_ENABLED / OTEL_ENABLED.",
            )

        if not loki_ativo and not otel_ativo:
            return _item(
                "deps_observabilidade",
                "Dependências",
                "Pacotes de observabilidade (Loki / OTel)",
                "ok",
                "Loki e OpenTelemetry desabilitados por configuração.",
                bloqueante=True,
                detalhe="LOKI_ENABLED=false, OTEL_ENABLED=false",
            )

        ativos = [n for n, on in (("Loki", loki_ativo), ("OpenTelemetry", otel_ativo)) if on]
        return _item(
            "deps_observabilidade",
            "Dependências",
            "Pacotes de observabilidade (Loki / OTel)",
            "ok",
            f"Dependências presentes para: {', '.join(ativos)}.",
            bloqueante=True,
        )

    return _medir(_run)


# ---------------------------------------------------------------------------
# Checagens individuais — Variáveis de Ambiente (.env) & Segurança
# ---------------------------------------------------------------------------

def checar_jwt_secret() -> dict:
    def _run():
        chave = (os.getenv("JWT_SECRET_KEY") or "").strip()
        if not chave:
            return _item(
                "env_jwt",
                "Variáveis & Segurança",
                "JWT_SECRET_KEY",
                "erro",
                "JWT_SECRET_KEY não definida no ambiente/.env.",
                bloqueante=True,
                detalhe="Obrigatória para autenticação JWT dos usuários e do painel /admin.",
            )
        if len(chave) < JWT_MIN_RECOMENDADO:
            return _item(
                "env_jwt",
                "Variáveis & Segurança",
                "JWT_SECRET_KEY",
                "aviso",
                f"JWT_SECRET_KEY definida, porém curta ({len(chave)} caracteres; recomendado >= {JWT_MIN_RECOMENDADO}).",
                bloqueante=True,
            )
        return _item(
            "env_jwt",
            "Variáveis & Segurança",
            "JWT_SECRET_KEY",
            "ok",
            f"Configurada ({len(chave)} caracteres).",
            bloqueante=True,
        )

    return _medir(_run)


def checar_admin_credenciais() -> dict:
    def _run():
        usuario = (os.getenv("ADMIN_USER") or "admin").strip()
        senha = os.getenv("ADMIN_PASSWORD") or ""
        if not senha.strip():
            return _item(
                "env_admin",
                "Variáveis & Segurança",
                "Credenciais do Painel Admin",
                "erro",
                "ADMIN_PASSWORD não definida no ambiente/.env.",
                bloqueante=True,
                detalhe="Obrigatória para habilitar o painel /admin com segurança.",
            )
        if len(senha) < ADMIN_SENHA_MIN_RECOMENDADO:
            return _item(
                "env_admin",
                "Variáveis & Segurança",
                "Credenciais do Painel Admin",
                "aviso",
                f"ADMIN_PASSWORD configurada, mas curta ({len(senha)} caracteres; recomendado >= {ADMIN_SENHA_MIN_RECOMENDADO}).",
                bloqueante=True,
                detalhe=f"Usuário: {usuario}",
            )
        return _item(
            "env_admin",
            "Variáveis & Segurança",
            "Credenciais do Painel Admin",
            "ok",
            f"Usuário '{usuario}' e ADMIN_PASSWORD configurados ({len(senha)} caracteres).",
            bloqueante=True,
        )

    return _medir(_run)


def _montar_credencial_firebase_env() -> tuple[dict | None, str | None]:
    project_id = (os.getenv("FIREBASE_PROJECT_ID") or "").strip()
    client_email = (os.getenv("FIREBASE_CLIENT_EMAIL") or "").strip()
    private_key_raw = os.getenv("FIREBASE_PRIVATE_KEY") or ""
    private_key = private_key_raw.replace("\\n", "\n").strip()

    faltando = [
        nome
        for nome, valor in (
            ("FIREBASE_PROJECT_ID", project_id),
            ("FIREBASE_CLIENT_EMAIL", client_email),
            ("FIREBASE_PRIVATE_KEY", private_key),
        )
        if not valor
    ]
    if faltando:
        return None, f"Variáveis ausentes: {', '.join(faltando)}"

    if "@" not in client_email or "." not in client_email:
        return None, "FIREBASE_CLIENT_EMAIL não parece um e-mail válido de Service Account."

    if "-----BEGIN" not in private_key or "PRIVATE KEY-----" not in private_key or "-----END" not in private_key:
        return None, "FIREBASE_PRIVATE_KEY sem cabeçalho/rodapé PEM válido (BEGIN/END PRIVATE KEY)."

    # Tenta validar a estrutura criptográfica da chave PEM sem chamar rede
    try:
        from cryptography.hazmat.primitives import serialization
        serialization.load_pem_private_key(private_key.encode("utf-8"), password=None)
    except ImportError:
        pass
    except Exception as exc:
        return None, f"FIREBASE_PRIVATE_KEY inválida (falha ao decodificar PEM: {type(exc).__name__})."

    return {
        "type": "service_account",
        "project_id": project_id,
        "client_email": client_email,
        "private_key": private_key,
        "token_uri": "https://oauth2.googleapis.com/token",
    }, None


def checar_firebase_env() -> dict:
    def _run():
        cred_dict, erro = _montar_credencial_firebase_env()
        if erro:
            return _item(
                "env_firebase",
                "Variáveis & Segurança",
                "Credenciais Firebase (Firestore)",
                "erro",
                erro,
                bloqueante=True,
            )
        return _item(
            "env_firebase",
            "Variáveis & Segurança",
            "Credenciais Firebase (Firestore)",
            "ok",
            f"Credenciais e chave PEM válidas para o projeto '{cred_dict['project_id']}'.",
            bloqueante=True,
            detalhe=cred_dict["client_email"],
        )

    return _medir(_run)


def checar_pagbank_env() -> dict:
    def _run():
        token = (os.getenv("AUTH_TOKEN_PAGSEGURO") or "").strip()
        if not token:
            return _item(
                "env_pagbank",
                "Variáveis & Segurança",
                "Token PagBank (AUTH_TOKEN_PAGSEGURO)",
                "erro",
                "AUTH_TOKEN_PAGSEGURO não definido (obrigatório para cartão e PIX PagBank).",
                bloqueante=True,
            )
        base_url = (os.getenv("PAGBANK_BASE_URL") or "https://api.pagseguro.com").strip()
        if not _validar_url(base_url):
            return _item(
                "env_pagbank",
                "Variáveis & Segurança",
                "Token PagBank (AUTH_TOKEN_PAGSEGURO)",
                "erro",
                f"PAGBANK_BASE_URL inválida: {base_url!r}",
                bloqueante=True,
            )
        return _item(
            "env_pagbank",
            "Variáveis & Segurança",
            "Token PagBank (AUTH_TOKEN_PAGSEGURO)",
            "ok",
            f"Configurado ({len(token)} caracteres).",
            bloqueante=True,
            detalhe=f"Base URL: {base_url}",
        )

    return _medir(_run)


def checar_stripe_env(gateway_ativo: str = "PAGBANK") -> dict:
    def _run():
        gateway = (gateway_ativo or "PAGBANK").strip().upper()
        ativo = gateway == "STRIPE"
        secret_key = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
        webhook_secret = (os.getenv("STRIPE_WEBHOOK_SECRET") or "").strip()
        ambiente = (os.getenv("ENVIRONMENT") or "production").strip().lower()

        erros = []
        avisos = []

        if not secret_key:
            if ativo:
                erros.append("STRIPE_SECRET_KEY ausente (obrigatória com PIX_GATEWAY=STRIPE)")
            else:
                avisos.append("STRIPE_SECRET_KEY não configurada (fallback PIX Stripe indisponível)")
        else:
            prefixos_validos = ("sk_live_", "rk_live_", "sk_test_", "rk_test_")
            if not secret_key.startswith(prefixos_validos):
                erros.append("STRIPE_SECRET_KEY com prefixo inesperado (esperado sk_live_, rk_live_, sk_test_ ou rk_test_)")
            elif ("_test_" in secret_key) and ambiente == "production":
                avisos.append("STRIPE_SECRET_KEY de TESTE detectada com ENVIRONMENT=production")

        if not webhook_secret:
            if ativo:
                erros.append("STRIPE_WEBHOOK_SECRET ausente (obrigatória com PIX_GATEWAY=STRIPE)")
            elif secret_key:
                avisos.append("STRIPE_WEBHOOK_SECRET não configurada (webhook Stripe rejeitará eventos)")
        elif not webhook_secret.startswith("whsec_"):
            erros.append("STRIPE_WEBHOOK_SECRET com formato inválido (esperado prefixo whsec_)")

        if erros:
            return _item(
                "env_stripe",
                "Variáveis & Segurança",
                "Credenciais Stripe (PIX)",
                "erro",
                "; ".join(erros),
                bloqueante=ativo or bool(secret_key or webhook_secret),
                detalhe=f"PIX_GATEWAY atual: {gateway}",
            )

        if avisos:
            return _item(
                "env_stripe",
                "Variáveis & Segurança",
                "Credenciais Stripe (PIX)",
                "aviso",
                "; ".join(avisos),
                bloqueante=ativo,
                detalhe=f"PIX_GATEWAY atual: {gateway}",
            )

        tipo_chave = "restrita" if secret_key.startswith("rk_") else "secreta"
        modo_chave = "live" if "_live_" in secret_key else "test"
        return _item(
            "env_stripe",
            "Variáveis & Segurança",
            "Credenciais Stripe (PIX)",
            "ok",
            f"Chave {tipo_chave} ({modo_chave}) e webhook secret configurados.",
            bloqueante=ativo,
            detalhe=f"PIX_GATEWAY atual: {gateway}",
        )

    return _medir(_run)


def checar_parametros_env() -> dict:
    def _run():
        erros = []
        avisos = []

        inteiros_positivos = (
            ("PIX_EXPIRACAO_SEGUNDOS", "3600", 10, 259200),
            ("PIX_TOLERANCIA_EXPIRACAO_SEGUNDOS", "600", 0, 86400),
            ("XPATH_TTL_SEGUNDOS", "86400", 60, 31536000),
            ("GUNICORN_WORKERS", "1", 1, 64),
            ("GUNICORN_THREADS", "8", 1, 128),
            ("GUNICORN_TIMEOUT", "60", 5, 600),
            ("LOG_FILE_MAX_BYTES", str(20 * 1024 * 1024), 1024, None),
            ("LOG_FILE_BACKUPS", "5", 0, 100),
        )
        for nome, padrao, minimo, maximo in inteiros_positivos:
            bruto = (os.getenv(nome) or padrao).strip()
            try:
                val = int(bruto)
                if minimo is not None and val < minimo:
                    erros.append(f"{nome}={val} (< {minimo})")
                if maximo is not None and val > maximo:
                    erros.append(f"{nome}={val} (> {maximo})")
            except ValueError:
                erros.append(f"{nome} não é inteiro válido ({bruto!r})")

        urls = (
            ("PIX_NOTIFICATION_URL", "https://api.unbot.com.br/webhook/pagbank"),
            ("SIGAA_LOGIN_URL", "https://sigaa.unb.br/"),
        )
        for nome, padrao in urls:
            val = (os.getenv(nome) or padrao).strip()
            if not _validar_url(val):
                erros.append(f"{nome} inválida ({val!r})")

        cors_raw = os.getenv(
            "CORS_ORIGINS",
            "https://unbot.com.br,https://www.unbot.com.br,http://localhost:5173",
        )
        origens = [o.strip() for o in cors_raw.split(",") if o.strip()]
        if not origens:
            avisos.append("CORS_ORIGINS está vazio")
        elif "*" in origens:
            avisos.append("CORS_ORIGINS contém wildcard '*' (inseguro em produção)")

        if erros:
            return _item(
                "env_parametros",
                "Variáveis & Segurança",
                "Parâmetros numéricos, URLs e CORS",
                "erro",
                "; ".join(erros),
                bloqueante=True,
            )
        if avisos:
            return _item(
                "env_parametros",
                "Variáveis & Segurança",
                "Parâmetros numéricos, URLs e CORS",
                "aviso",
                "; ".join(avisos),
                bloqueante=True,
                detalhe=f"{len(origens)} origem(ns) CORS",
            )
        return _item(
            "env_parametros",
            "Variáveis & Segurança",
            "Parâmetros numéricos, URLs e CORS",
            "ok",
            "Todos os parâmetros numéricos, URLs e origens CORS são válidos.",
            bloqueante=True,
            detalhe=f"{len(origens)} origem(ns) CORS configurada(s)",
        )

    return _medir(_run)


# ---------------------------------------------------------------------------
# Checagens individuais — config.txt
# ---------------------------------------------------------------------------

def checar_config_txt(caminho_config: str = CAMINHO_CONFIG_PADRAO) -> tuple[dict, str]:
    """Valida config.txt e retorna (item_diagnostico, pix_gateway_efetivo)."""
    gateway_holder = {"gateway": "PAGBANK"}

    def _run():
        if not os.path.isfile(caminho_config):
            return _item(
                "config_txt",
                "Configuração",
                "Arquivo config.txt",
                "erro",
                f"Arquivo config.txt não encontrado em {caminho_config}.",
                bloqueante=True,
            )

        try:
            dados, malformadas = _ler_config_bruto(caminho_config)
        except Exception as exc:
            return _item(
                "config_txt",
                "Configuração",
                "Arquivo config.txt",
                "erro",
                f"Falha ao ler config.txt ({type(exc).__name__}: {exc}).",
                bloqueante=True,
            )

        campos = _obter_campos_config()
        chaves_conhecidas = {c["chave"] for c in campos}
        erros = []
        avisos = []

        if malformadas:
            avisos.append(f"linhas ignoradas sem '=': {', '.join(str(n) for n in malformadas)}")

        for meta in campos:
            chave = meta["chave"]
            if chave not in dados:
                erros.append(f"chave obrigatória ausente: '{chave}'")
                continue
            erro_campo = _validar_valor_campo_config(meta, dados[chave])
            if erro_campo:
                erros.append(erro_campo)

        extras = sorted(k for k in dados if k not in chaves_conhecidas)
        if extras:
            avisos.append(f"chaves extras desconhecidas: {', '.join(extras)}")

        gw = str(dados.get("PIX_GATEWAY") or "PAGBANK").strip().upper()
        if gw in ("STRIPE", "PAGBANK"):
            gateway_holder["gateway"] = gw

        if erros:
            return _item(
                "config_txt",
                "Configuração",
                "Arquivo config.txt",
                "erro",
                f"{len(erros)} problema(s) em config.txt: {'; '.join(erros[:5])}",
                bloqueante=True,
                detalhe=f"Arquivo: {caminho_config}",
            )

        if avisos:
            return _item(
                "config_txt",
                "Configuração",
                "Arquivo config.txt",
                "aviso",
                f"Todos os {len(campos)} campos obrigatórios válidos, mas há avisos: {'; '.join(avisos)}",
                bloqueante=True,
                detalhe=f"PIX_GATEWAY={gateway_holder['gateway']} · VERSION={dados.get('VERSION_SOFTWARE', '-')}",
            )

        return _item(
            "config_txt",
            "Configuração",
            "Arquivo config.txt",
            "ok",
            f"Todos os {len(campos)} campos obrigatórios válidos.",
            bloqueante=True,
            detalhe=f"PIX_GATEWAY={gateway_holder['gateway']} · VERSION={dados.get('VERSION_SOFTWARE', '-')}",
        )

    return _medir(_run), gateway_holder["gateway"]


# ---------------------------------------------------------------------------
# Checagens individuais — Armazenamento Local
# ---------------------------------------------------------------------------

def checar_sqlite() -> dict:
    def _run():
        sqlite_path = os.getenv("SQLITE_PATH", os.path.join(BASE_DIR, "data", "unbot.db"))
        abs_path = os.path.abspath(sqlite_path)
        pasta = os.path.dirname(abs_path) or BASE_DIR

        gravavel, erro_dir = _testar_escrita_diretorio(pasta)
        if not gravavel:
            return _item(
                "storage_sqlite",
                "Armazenamento Local",
                "Banco SQLite",
                "erro",
                f"Diretório do SQLite sem permissão de escrita ({pasta}).",
                bloqueante=True,
                detalhe=erro_dir,
            )

        existe = os.path.exists(abs_path)
        if not existe:
            return _item(
                "storage_sqlite",
                "Armazenamento Local",
                "Banco SQLite",
                "ok",
                "Diretório gravável; arquivo SQLite será inicializado no arranque.",
                bloqueante=True,
                detalhe=abs_path,
            )

        try:
            conn = sqlite3.connect(abs_path, timeout=5.0)
            try:
                conn.execute("SELECT 1").fetchone()
                integridade = conn.execute("PRAGMA quick_check(1)").fetchone()
                modo_journal = conn.execute("PRAGMA journal_mode").fetchone()
            finally:
                conn.close()
            if integridade and str(integridade[0]).lower() != "ok":
                return _item(
                    "storage_sqlite",
                    "Armazenamento Local",
                    "Banco SQLite",
                    "erro",
                    f"Falha na checagem de integridade do SQLite: {integridade[0]}",
                    bloqueante=True,
                    detalhe=abs_path,
                )
            tamanho_mb = os.path.getsize(abs_path) / (1024 * 1024)
            journal = modo_journal[0] if modo_journal else "-"
            return _item(
                "storage_sqlite",
                "Armazenamento Local",
                "Banco SQLite",
                "ok",
                f"Conexão e integridade OK ({tamanho_mb:.2f} MB, journal={journal}).",
                bloqueante=True,
                detalhe=abs_path,
            )
        except Exception as exc:
            return _item(
                "storage_sqlite",
                "Armazenamento Local",
                "Banco SQLite",
                "erro",
                f"Erro ao acessar SQLite ({type(exc).__name__}: {exc}).",
                bloqueante=True,
                detalhe=abs_path,
            )

    return _medir(_run)


def checar_diretorios_e_disco() -> dict:
    def _run():
        log_dir = os.getenv("LOG_DIR", os.path.join(BASE_DIR, "logs"))
        prom_dir = os.getenv(
            "PROMETHEUS_MULTIPROC_DIR",
            os.path.join(tempfile.gettempdir(), "prometheus_data_unbot_server")
            if os.name == "nt"
            else "/tmp/prometheus_data_unbot_server",
        )
        data_dir = os.path.dirname(
            os.path.abspath(os.getenv("SQLITE_PATH", os.path.join(BASE_DIR, "data", "unbot.db")))
        )

        erros = []
        for rotulo, caminho in (("LOG_DIR", log_dir), ("PROMETHEUS_MULTIPROC_DIR", prom_dir)):
            ok, erro = _testar_escrita_diretorio(caminho)
            if not ok:
                erros.append(f"{rotulo} ({caminho}): {erro}")

        if erros:
            return _item(
                "storage_dirs",
                "Armazenamento Local",
                "Diretórios de logs, métricas e espaço em disco",
                "erro",
                "; ".join(erros),
                bloqueante=True,
            )

        livre_mb = None
        try:
            uso = shutil.disk_usage(data_dir if os.path.isdir(data_dir) else BASE_DIR)
            livre_mb = uso.free / (1024 * 1024)
        except OSError:
            pass

        detalhe = f"Logs: {log_dir} · Métricas: {prom_dir}"
        if livre_mb is not None and livre_mb < ESPACO_DISCO_AVISO_MB:
            return _item(
                "storage_dirs",
                "Armazenamento Local",
                "Diretórios de logs, métricas e espaço em disco",
                "aviso",
                f"Diretórios graváveis, mas espaço livre baixo ({livre_mb:.0f} MB < {ESPACO_DISCO_AVISO_MB} MB).",
                bloqueante=True,
                detalhe=detalhe,
            )

        livre_txt = f"{livre_mb / 1024:.1f} GB livres" if livre_mb is not None else "espaço não aferido"
        return _item(
            "storage_dirs",
            "Armazenamento Local",
            "Diretórios de logs, métricas e espaço em disco",
            "ok",
            f"Permissões de escrita OK ({livre_txt}).",
            bloqueante=True,
            detalhe=detalhe,
        )

    return _medir(_run)


def checar_oferta_e_xpaths(caminho_oferta: str = CAMINHO_OFERTA_PADRAO) -> dict:
    def _run():
        avisos = []
        detalhes = []

        # oferta.json
        if not os.path.isfile(caminho_oferta):
            avisos.append("oferta.json ainda ausente (será coletado automaticamente)")
        else:
            try:
                with open(caminho_oferta, "r", encoding="utf-8") as f:
                    conteudo = json.load(f)
                qtd = len(conteudo) if isinstance(conteudo, (list, dict)) else 0
                detalhes.append(f"oferta.json OK ({qtd} itens)")
            except Exception as exc:
                return _item(
                    "storage_arquivos",
                    "Armazenamento Local",
                    "Arquivo oferta.json & Cache de XPaths",
                    "erro",
                    f"oferta.json corrompido ({type(exc).__name__}).",
                    bloqueante=True,
                    detalhe=caminho_oferta,
                )

        # xpaths_cache no SQLite (se existir)
        sqlite_path = os.path.abspath(os.getenv("SQLITE_PATH", os.path.join(BASE_DIR, "data", "unbot.db")))
        if os.path.isfile(sqlite_path):
            try:
                conn = sqlite3.connect(sqlite_path, timeout=3.0)
                try:
                    tabela = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='xpaths_cache'"
                    ).fetchone()
                    if tabela:
                        total_xpaths = conn.execute("SELECT COUNT(*) FROM xpaths_cache").fetchone()[0]
                        if total_xpaths == 0:
                            avisos.append("cache local de XPaths vazio (será populado do Firestore sob demanda)")
                        else:
                            detalhes.append(f"{total_xpaths} conjunto(s) de XPaths em cache")
                finally:
                    conn.close()
            except Exception:
                pass

        if avisos:
            return _item(
                "storage_arquivos",
                "Armazenamento Local",
                "Arquivo oferta.json & Cache de XPaths",
                "aviso",
                "; ".join(avisos),
                bloqueante=False,
                detalhe=" · ".join(detalhes),
            )

        return _item(
            "storage_arquivos",
            "Armazenamento Local",
            "Arquivo oferta.json & Cache de XPaths",
            "ok",
            "oferta.json válido e cache local íntegro.",
            bloqueante=False,
            detalhe=" · ".join(detalhes),
        )

    return _medir(_run)


# ---------------------------------------------------------------------------
# Checagens individuais — Runtime (exibidas no painel /admin)
# ---------------------------------------------------------------------------

def checar_runtime_jobs() -> dict:
    def _run():
        sqlite_path = os.path.abspath(os.getenv("SQLITE_PATH", os.path.join(BASE_DIR, "data", "unbot.db")))
        if not os.path.isfile(sqlite_path):
            return _item(
                "runtime_pix_job",
                "Runtime",
                "Thread de varredura PIX",
                "aviso",
                "SQLite ainda não inicializado — sem registro de heartbeat.",
                bloqueante=False,
            )
        try:
            conn = sqlite3.connect(sqlite_path, timeout=3.0)
            conn.row_factory = sqlite3.Row
            try:
                tabela = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='controle_jobs'"
                ).fetchone()
                if not tabela:
                    return _item(
                        "runtime_pix_job",
                        "Runtime",
                        "Thread de varredura PIX",
                        "aviso",
                        "Tabela controle_jobs ainda não criada.",
                        bloqueante=False,
                    )
                row = conn.execute(
                    "SELECT ultimo_ts, rodando_desde, worker_pid FROM controle_jobs WHERE job = 'pix'"
                ).fetchone()
            finally:
                conn.close()

            if row is None or float(row["ultimo_ts"] or 0) <= 0:
                return _item(
                    "runtime_pix_job",
                    "Runtime",
                    "Thread de varredura PIX",
                    "aviso",
                    "Ainda sem execução registrada desde a criação do banco.",
                    bloqueante=False,
                )

            ultimo_ts = float(row["ultimo_ts"])
            idade_min = round((time.time() - ultimo_ts) / 60.0, 1)
            ultima_str = datetime.fromtimestamp(ultimo_ts).strftime("%Y-%m-%d %H:%M:%S")
            rodando = row["rodando_desde"] is not None
            estado = "em execução" if rodando else "ociosa"
            if idade_min > 15:
                return _item(
                    "runtime_pix_job",
                    "Runtime",
                    "Thread de varredura PIX",
                    "aviso",
                    f"Última varredura há {idade_min} min (acima de 15 min).",
                    bloqueante=False,
                    detalhe=f"Última execução: {ultima_str} · Estado: {estado}",
                )
            return _item(
                "runtime_pix_job",
                "Runtime",
                "Thread de varredura PIX",
                "ok",
                f"Ativa — última varredura há {idade_min} min ({estado}).",
                bloqueante=False,
                detalhe=f"Última execução: {ultima_str}",
            )
        except Exception as exc:
            return _item(
                "runtime_pix_job",
                "Runtime",
                "Thread de varredura PIX",
                "aviso",
                f"Não foi possível consultar heartbeat ({type(exc).__name__}).",
                bloqueante=False,
            )

    return _medir(_run)


# ---------------------------------------------------------------------------
# Checagens individuais — Integrações Externas (Online)
# ---------------------------------------------------------------------------

def checar_firestore_online(db_client=None, bloqueante: bool = True) -> dict:
    def _run():
        if db_client is not None:
            try:
                next(iter(db_client.collection("alunos").limit(1).stream()), None)
                return _item(
                    "ext_firestore",
                    "Integrações Externas",
                    "Firestore (leitura leve)",
                    "ok",
                    "Conectado e respondendo normalmente (1 leitura).",
                    bloqueante=bloqueante,
                    detalhe=os.getenv("FIREBASE_PROJECT_ID", ""),
                )
            except Exception as exc:
                return _item(
                    "ext_firestore",
                    "Integrações Externas",
                    "Firestore (leitura leve)",
                    "erro",
                    f"Falha ao consultar Firestore ({type(exc).__name__}: {exc}).",
                    bloqueante=bloqueante,
                )

        cred_dict, erro_env = _montar_credencial_firebase_env()
        if erro_env:
            return _item(
                "ext_firestore",
                "Integrações Externas",
                "Firestore (leitura leve)",
                "erro",
                f"Credenciais inválidas: {erro_env}",
                bloqueante=bloqueante,
            )

        try:
            import firebase_admin
            from firebase_admin import credentials, firestore
        except Exception as exc:
            return _item(
                "ext_firestore",
                "Integrações Externas",
                "Firestore (leitura leve)",
                "erro",
                f"Pacote firebase-admin indisponível ({type(exc).__name__}).",
                bloqueante=bloqueante,
            )

        app_nome = f"startup-check-{uuid.uuid4().hex[:10]}"
        temp_app = None
        try:
            cred = credentials.Certificate(cred_dict)
            temp_app = firebase_admin.initialize_app(cred, name=app_nome)
            client = firestore.client(app=temp_app)
            next(iter(client.collection("alunos").limit(1).stream(timeout=15)), None)
            return _item(
                "ext_firestore",
                "Integrações Externas",
                "Firestore (leitura leve)",
                "ok",
                "Conectado e respondendo normalmente (1 leitura).",
                bloqueante=bloqueante,
                detalhe=cred_dict["project_id"],
            )
        except Exception as exc:
            return _item(
                "ext_firestore",
                "Integrações Externas",
                "Firestore (leitura leve)",
                "erro",
                f"Falha ao conectar/ler no Firestore ({type(exc).__name__}: {exc}).",
                bloqueante=bloqueante,
            )
        finally:
            if temp_app is not None:
                try:
                    firebase_admin.delete_app(temp_app)
                except Exception:
                    pass

    return _medir(_run)


def checar_pagbank_online() -> dict:
    def _run():
        token = (os.getenv("AUTH_TOKEN_PAGSEGURO") or "").strip()
        if not token:
            return _item(
                "ext_pagbank",
                "Integrações Externas",
                "PagBank API (autenticação)",
                "erro",
                "AUTH_TOKEN_PAGSEGURO não configurado.",
                bloqueante=False,
            )
        base_url = (os.getenv("PAGBANK_BASE_URL") or "https://api.pagseguro.com").strip().rstrip("/")
        try:
            import requests
            resp = requests.get(
                f"{base_url}/orders/ORDE_00000000-0000-0000-0000-000000000000",
                headers={
                    "Accept": "application/json",
                    "Authorization": token,
                },
                timeout=10,
            )
        except Exception as exc:
            return _item(
                "ext_pagbank",
                "Integrações Externas",
                "PagBank API (autenticação)",
                "erro",
                f"Falha de rede ao consultar PagBank ({type(exc).__name__}).",
                bloqueante=False,
                detalhe=base_url,
            )

        if resp.status_code in (401, 403):
            return _item(
                "ext_pagbank",
                "Integrações Externas",
                "PagBank API (autenticação)",
                "erro",
                f"Token recusado pelo PagBank (HTTP {resp.status_code}).",
                bloqueante=False,
                detalhe=base_url,
            )
        if resp.status_code >= 500:
            return _item(
                "ext_pagbank",
                "Integrações Externas",
                "PagBank API (autenticação)",
                "aviso",
                f"API do PagBank retornou erro temporário (HTTP {resp.status_code}).",
                bloqueante=False,
                detalhe=base_url,
            )
        return _item(
            "ext_pagbank",
            "Integrações Externas",
            "PagBank API (autenticação)",
            "ok",
            f"Token aceito pelo PagBank (HTTP {resp.status_code} sem gerar pedido).",
            bloqueante=False,
            detalhe=base_url,
        )

    return _medir(_run)


def checar_stripe_online(gateway_ativo: str = "PAGBANK") -> dict:
    def _run():
        key = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
        if not key:
            status = "erro" if gateway_ativo == "STRIPE" else "aviso"
            return _item(
                "ext_stripe",
                "Integrações Externas",
                "Stripe API (autenticação)",
                status,
                "STRIPE_SECRET_KEY não configurada.",
                bloqueante=False,
            )
        try:
            import requests
            resp = requests.get(
                "https://api.stripe.com/v1/payment_intents",
                params={"limit": 1},
                headers={"Authorization": f"Bearer {key}"},
                timeout=10,
            )
        except Exception as exc:
            return _item(
                "ext_stripe",
                "Integrações Externas",
                "Stripe API (autenticação)",
                "erro",
                f"Falha de rede ao consultar Stripe ({type(exc).__name__}).",
                bloqueante=False,
            )

        if resp.status_code == 200:
            modo = "live" if "_live_" in key else "test"
            return _item(
                "ext_stripe",
                "Integrações Externas",
                "Stripe API (autenticação)",
                "ok",
                f"Chave aceita pela Stripe ({modo}) com acesso a PaymentIntents.",
                bloqueante=False,
                detalhe="GET /v1/payment_intents?limit=1 -> HTTP 200",
            )
        if resp.status_code == 401:
            return _item(
                "ext_stripe",
                "Integrações Externas",
                "Stripe API (autenticação)",
                "erro",
                "Chave recusada pela Stripe (HTTP 401 — Unauthorized).",
                bloqueante=False,
            )
        if resp.status_code == 403:
            return _item(
                "ext_stripe",
                "Integrações Externas",
                "Stripe API (autenticação)",
                "aviso",
                "Chave autenticada, mas sem permissão de listagem em PaymentIntents (HTTP 403).",
                bloqueante=False,
                detalhe="Verifique as permissões da chave restrita no painel Stripe.",
            )
        return _item(
            "ext_stripe",
            "Integrações Externas",
            "Stripe API (autenticação)",
            "erro",
            f"Resposta inesperada da Stripe (HTTP {resp.status_code}).",
            bloqueante=False,
        )

    return _medir(_run)


def checar_sigaa_online() -> dict:
    def _run():
        url = (os.getenv("SIGAA_LOGIN_URL") or "https://sigaa.unb.br/").strip()
        try:
            import requests
            resp = requests.get(url, timeout=8, allow_redirects=True)
        except Exception as exc:
            return _item(
                "ext_sigaa",
                "Integrações Externas",
                "SIGAA (disponibilidade)",
                "aviso",
                f"SIGAA inacessível ou lento ({type(exc).__name__}).",
                bloqueante=False,
                detalhe=url,
            )

        if 200 <= resp.status_code < 400:
            return _item(
                "ext_sigaa",
                "Integrações Externas",
                "SIGAA (disponibilidade)",
                "ok",
                f"SIGAA respondendo (HTTP {resp.status_code}).",
                bloqueante=False,
                detalhe=url,
            )
        return _item(
            "ext_sigaa",
            "Integrações Externas",
            "SIGAA (disponibilidade)",
            "aviso",
            f"SIGAA retornou HTTP {resp.status_code}.",
            bloqueante=False,
            detalhe=url,
        )

    return _medir(_run)


def checar_observabilidade_online() -> dict:
    def _run():
        loki_ativo = _bool_env("LOKI_ENABLED", False)
        otel_ativo = _bool_env("OTEL_ENABLED", False)
        if not loki_ativo and not otel_ativo:
            return _item(
                "ext_observabilidade",
                "Integrações Externas",
                "Loki / OpenTelemetry",
                "ok",
                "Desabilitados por configuração.",
                bloqueante=False,
                detalhe="LOKI_ENABLED=false, OTEL_ENABLED=false",
            )

        problemas = []
        detalhes = []

        if loki_ativo:
            loki_url = (os.getenv("LOKI_URL") or "http://localhost:3100/loki/api/v1/push").strip()
            hp = _extrair_host_porta_endpoint(loki_url, 3100)
            if not hp:
                problemas.append(f"LOKI_URL inválida ({loki_url})")
            else:
                try:
                    with socket.create_connection(hp, timeout=3):
                        detalhes.append(f"Loki TCP OK ({hp[0]}:{hp[1]})")
                except OSError as exc:
                    problemas.append(f"Loki inacessível em {hp[0]}:{hp[1]} ({type(exc).__name__})")

        if otel_ativo:
            otel_ep = (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "localhost:4317").strip()
            hp = _extrair_host_porta_endpoint(otel_ep, 4317)
            if not hp:
                problemas.append(f"OTEL_EXPORTER_OTLP_ENDPOINT inválido ({otel_ep})")
            else:
                try:
                    with socket.create_connection(hp, timeout=3):
                        detalhes.append(f"OTel TCP OK ({hp[0]}:{hp[1]})")
                except OSError as exc:
                    problemas.append(f"OTel inacessível em {hp[0]}:{hp[1]} ({type(exc).__name__})")

        if problemas:
            return _item(
                "ext_observabilidade",
                "Integrações Externas",
                "Loki / OpenTelemetry",
                "aviso",
                "; ".join(problemas),
                bloqueante=False,
                detalhe=" · ".join(detalhes),
            )
        return _item(
            "ext_observabilidade",
            "Integrações Externas",
            "Loki / OpenTelemetry",
            "ok",
            "Endpoints de observabilidade acessíveis.",
            bloqueante=False,
            detalhe=" · ".join(detalhes),
        )

    return _medir(_run)


# ---------------------------------------------------------------------------
# Orquestração, Persistência do Último Boot e Formatação
# ---------------------------------------------------------------------------

def _resumir_relatorio(
    itens: list[dict],
    *,
    modo: str,
    contexto: str,
    duracao_total_ms: float,
) -> dict:
    contagem = {"ok": 0, "aviso": 0, "erro": 0, "nao_testado": 0}
    erros_bloqueantes = 0
    for it in itens:
        st = it.get("status", "erro")
        contagem[st] = contagem.get(st, 0) + 1
        if st == "erro" and it.get("bloqueante"):
            erros_bloqueantes += 1

    if contagem["erro"] > 0:
        status_geral = "erro"
    elif contagem["aviso"] > 0:
        status_geral = "aviso"
    else:
        status_geral = "ok"

    return {
        "modo": modo,
        "contexto": contexto,
        "status_geral": status_geral,
        "aprovado_boot": erros_bloqueantes == 0,
        "erros_bloqueantes": erros_bloqueantes,
        "contagem": contagem,
        "total": len(itens),
        "executado_em": _agora_str(),
        "timestamp": time.time(),
        "duracao_total_ms": round(duracao_total_ms, 1),
        "pid": os.getpid(),
        "ambiente": os.getenv("ENVIRONMENT", "production"),
        "python": sys.version.split()[0],
        "itens": itens,
    }


def salvar_ultimo_boot(relatorio: dict, caminho: str | None = None) -> bool:
    destino = caminho or _obter_caminho_ultimo_boot()
    try:
        pasta = os.path.dirname(os.path.abspath(destino))
        if pasta:
            os.makedirs(pasta, exist_ok=True)
        tmp = f"{destino}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(relatorio, f, ensure_ascii=False, indent=2)
        os.replace(tmp, destino)
        return True
    except OSError:
        return False


def ler_ultimo_boot(caminho: str | None = None) -> dict | None:
    origem = caminho or _obter_caminho_ultimo_boot()
    if not os.path.isfile(origem):
        return None
    try:
        with open(origem, "r", encoding="utf-8") as f:
            dados = json.load(f)
        return dados if isinstance(dados, dict) else None
    except Exception:
        return None


def executar_checagens(
    modo: str = "boot",
    *,
    contexto: str = "cli",
    db_client=None,
    caminho_config: str | None = None,
    caminho_oferta: str | None = None,
    carregar_env: bool = True,
    persistir_boot: bool | None = None,
) -> dict:
    """Executa o conjunto de checagens para o modo solicitado ('boot', 'local', 'online')."""
    if modo not in ("boot", "local", "online"):
        raise ValueError(f"Modo de checagem inválido: {modo!r}")

    caminho_config = caminho_config or CAMINHO_CONFIG_PADRAO
    caminho_oferta = caminho_oferta or CAMINHO_OFERTA_PADRAO

    inicio_total = time.perf_counter()
    if carregar_env:
        _carregar_env_se_disponivel()

    itens: list[dict] = []

    # 1. Dependências
    itens.append(checar_dependencias_python())
    itens.append(checar_timezone())
    itens.append(checar_dependencias_observabilidade())

    # 2. Configuração de negócio (lê PIX_GATEWAY efetivo para validar gateways)
    item_config, gateway_ativo = checar_config_txt(caminho_config=caminho_config)

    # 3. Variáveis & Segurança
    itens.append(checar_jwt_secret())
    itens.append(checar_admin_credenciais())
    itens.append(checar_firebase_env())
    itens.append(checar_pagbank_env())
    itens.append(checar_stripe_env(gateway_ativo=gateway_ativo))
    itens.append(checar_parametros_env())

    # Insere item do config.txt na categoria Configuração
    itens.append(item_config)

    # 4. Armazenamento Local
    itens.append(checar_sqlite())
    itens.append(checar_diretorios_e_disco())
    itens.append(checar_oferta_e_xpaths(caminho_oferta=caminho_oferta))

    # 5. Runtime (apenas local / online — no boot o servidor ainda não iniciou threads)
    if modo in ("local", "online"):
        itens.append(checar_runtime_jobs())

    # 6. Integrações Externas
    if modo == "boot":
        # No boot: Firestore é bloqueante (1 leitura leve)
        itens.append(checar_firestore_online(db_client=db_client, bloqueante=True))
    elif modo == "local":
        # No modo local do painel: 0 chamadas externas / 0 leituras Firestore
        itens.append(_item(
            "ext_firestore",
            "Integrações Externas",
            "Firestore (leitura leve)",
            "nao_testado",
            "Sob demanda — clique em 'Checagem Completa (Online)' para testar (1 leitura).",
            bloqueante=True,
        ))
        itens.append(_item(
            "ext_pagbank",
            "Integrações Externas",
            "PagBank API (autenticação)",
            "nao_testado",
            "Sob demanda — clique em 'Checagem Completa (Online)' para testar.",
            bloqueante=False,
        ))
        itens.append(_item(
            "ext_stripe",
            "Integrações Externas",
            "Stripe API (autenticação)",
            "nao_testado",
            "Sob demanda — clique em 'Checagem Completa (Online)' para testar.",
            bloqueante=False,
        ))
        itens.append(_item(
            "ext_sigaa",
            "Integrações Externas",
            "SIGAA (disponibilidade)",
            "nao_testado",
            "Sob demanda — clique em 'Checagem Completa (Online)' para testar.",
            bloqueante=False,
        ))
        itens.append(_item(
            "ext_observabilidade",
            "Integrações Externas",
            "Loki / OpenTelemetry",
            "nao_testado",
            "Sob demanda — clique em 'Checagem Completa (Online)' para testar.",
            bloqueante=False,
        ))
    elif modo == "online":
        itens.append(checar_firestore_online(db_client=db_client, bloqueante=True))
        itens.append(checar_pagbank_online())
        itens.append(checar_stripe_online(gateway_ativo=gateway_ativo))
        itens.append(checar_sigaa_online())
        itens.append(checar_observabilidade_online())

    duracao_total_ms = (time.perf_counter() - inicio_total) * 1000.0
    relatorio = _resumir_relatorio(
        itens,
        modo=modo,
        contexto=contexto,
        duracao_total_ms=duracao_total_ms,
    )

    deve_persistir = (modo == "boot") if persistir_boot is None else persistir_boot
    if deve_persistir:
        salvar_ultimo_boot(relatorio)

    return relatorio


def formatar_relatorio_texto(relatorio: dict) -> str:
    simbolos = {
        "ok": "[OK]  ",
        "aviso": "[WARN]",
        "erro": "[ERRO]",
        "nao_testado": "[--]  ",
    }
    linhas = [
        "=" * 72,
        f"UnBot-Server2 — Checagem de Inicialização (modo={relatorio['modo']}, contexto={relatorio['contexto']})",
        f"Executado em: {relatorio['executado_em']} | Duração: {relatorio['duracao_total_ms']} ms | PID: {relatorio['pid']}",
        "=" * 72,
    ]
    categoria_atual = None
    for it in relatorio["itens"]:
        if it["categoria"] != categoria_atual:
            categoria_atual = it["categoria"]
            linhas.append(f"\n[{categoria_atual}]")
        marca = simbolos.get(it["status"], "[?]")
        bloq = " (BLOQUEANTE)" if it["status"] == "erro" and it["bloqueante"] else ""
        linhas.append(f"  {marca} {it['nome']}{bloq}: {it['mensagem']} ({it['duracao_ms']} ms)")
        if it.get("detalhe"):
            linhas.append(f"         -> {it['detalhe']}")

    c = relatorio["contagem"]
    linhas.append("\n" + "-" * 72)
    linhas.append(
        f"Resumo: {c['ok']} OK | {c['aviso']} aviso(s) | {c['erro']} erro(s) "
        f"({relatorio['erros_bloqueantes']} bloqueante(s))"
    )
    if relatorio["aprovado_boot"]:
        linhas.append("Resultado: APROVADO para inicialização.")
    else:
        linhas.append("Resultado: BLOQUEADO — corrija os erros bloqueantes acima antes de iniciar.")
    linhas.append("-" * 72)
    return "\n".join(linhas)


def validar_inicializacao_ou_sair(
    contexto: str = "boot",
    logger_callback=None,
    db_client=None,
) -> dict | None:
    """Executa a checagem de boot e encerra o processo se houver erro bloqueante."""
    if _bool_env("SKIP_STARTUP_CHECK", False):
        msg = "SKIP_STARTUP_CHECK=1 ativo — pulando checagem de inicialização."
        if logger_callback:
            logger_callback("warning", msg)
        else:
            print(msg, file=sys.stderr)
        return None

    relatorio = executar_checagens(
        modo="boot",
        contexto=contexto,
        db_client=db_client,
        persistir_boot=True,
    )
    texto = formatar_relatorio_texto(relatorio)

    if logger_callback:
        nivel = "info" if relatorio["aprovado_boot"] else "critical"
        logger_callback(nivel, "\n" + texto)
    else:
        destino = sys.stdout if relatorio["aprovado_boot"] else sys.stderr
        print(texto, file=destino)

    if not relatorio["aprovado_boot"]:
        sys.exit(1)

    return relatorio


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Checagem de inicialização e diagnóstico do UnBot-Server2."
    )
    grupo = parser.add_mutually_exclusive_group()
    grupo.add_argument(
        "--online",
        action="store_true",
        help="Executa checagens locais + integrações externas (Firestore, PagBank, Stripe, SIGAA, Loki/OTel).",
    )
    grupo.add_argument(
        "--local",
        action="store_true",
        help="Executa somente checagens locais/offline (0 chamadas externas e 0 leituras no Firestore).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Exibe o relatório completo em JSON.",
    )
    parser.add_argument(
        "--nao-salvar",
        action="store_true",
        help="Não sobrescreve o arquivo do último boot.",
    )
    args = parser.parse_args(argv)

    modo = "online" if args.online else ("local" if args.local else "boot")
    persistir = False if args.nao_salvar else (modo == "boot")
    relatorio = executar_checagens(modo=modo, contexto="cli", persistir_boot=persistir)

    if args.json:
        print(json.dumps(relatorio, ensure_ascii=False, indent=2))
    else:
        print(formatar_relatorio_texto(relatorio))

    if modo == "online":
        return 0 if relatorio["contagem"]["erro"] == 0 else 1
    return 0 if relatorio["aprovado_boot"] else 1


if __name__ == "__main__":
    sys.exit(main())
