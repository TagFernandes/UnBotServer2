"""Blueprint do Painel Administrativo (/admin e /admin/api/*) do UnBot-Server2.

Autenticação:
- Usuário único configurado via .env (ADMIN_USER padrão 'admin' e ADMIN_PASSWORD obrigatória).
- JWT com claim {"role": "admin"} e expiração curta (12h), trafegado em cookie HttpOnly
  restrito ao path '/admin' (ou header Authorization Bearer).
- Proteção básica contra força bruta por IP.
"""

from collections import deque
from datetime import datetime, timedelta
from functools import wraps
import hmac
import json
import os
import secrets
import shutil
import sqlite3
import threading
import time
from urllib.parse import urlparse

from flask import Blueprint, current_app, jsonify, make_response, render_template, request, send_file
from flask_jwt_extended import (
    create_access_token,
    get_jwt,
    get_jwt_identity,
    verify_jwt_in_request,
)

import bd
import config
import ListaOferta
import pixCode
import reset_Data
import startup_check
import telemetria
from telemetria import logger

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKUP_DIR = os.path.join(BASE_DIR, "data", "backups")

XPATH_CHAVES_PERMITIDAS = bd.XPATH_DESCRICOES

ADMIN_TOKEN_EXPIRACAO_HORAS = 12
MAX_TENTATIVAS_LOGIN = 5
DIAGNOSTICO_ONLINE_COOLDOWN_SEGUNDOS = 10
_diagnostico_online_lock = threading.Lock()
_diagnostico_online_ultimo_ts = 0.0
JANELA_BLOQUEIO_SEGUNDOS = 300  # 5 minutos

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.before_request
def _proteger_mesma_origem_admin():
    """Bloqueia requisições cross-origin (CSRF) enviadas por navegadores para /admin/api/*."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = (request.headers.get("Origin") or "").strip()
        if origin:
            origin_host = urlparse(origin).netloc.lower()
            req_host = (request.host or "").lower()
            if origin_host and req_host and origin_host != req_host:
                logger.warning(
                    "[ADMIN] Requisição cross-origin bloqueada em %s (Origin=%s, Host=%s)",
                    request.path, origin, req_host, extra={"componente": "admin"},
                )
                return jsonify({"error": "Origem não permitida"}), 403


# ---------------------------------------------------------------------------
# Helpers de segurança e autenticação
# ---------------------------------------------------------------------------
def _credenciais_admin():
    usuario = (os.getenv("ADMIN_USER") or "admin").strip()
    senha = os.getenv("ADMIN_PASSWORD") or ""
    return usuario, senha


def _ip_cliente():
    return request.remote_addr or "desconhecido"


def _verificar_bloqueio_ip(ip: str):
    return bd.verificar_rate_limit(f"admin_login:{ip}", janela_segundos=JANELA_BLOQUEIO_SEGUNDOS)


def _registrar_falha_login(ip: str):
    falhas, _ = bd.registrar_tentativa_rate_limit(
        f"admin_login:{ip}",
        max_tentativas=MAX_TENTATIVAS_LOGIN,
        janela_segundos=JANELA_BLOQUEIO_SEGUNDOS,
        bloqueio_segundos=JANELA_BLOQUEIO_SEGUNDOS,
    )
    return falhas


def _limpar_falhas_login(ip: str):
    bd.limpar_rate_limit(f"admin_login:{ip}")


def _nome_cookie_admin():
    return current_app.config.get("JWT_ACCESS_COOKIE_NAME", "unbot_admin_token")


def admin_required(fn):
    """Exige JWT válido com claim role == 'admin' (aceita cookie HttpOnly ou Bearer)."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            verify_jwt_in_request(locations=["cookies", "headers"])
        except Exception as erro:
            logger.warning(
                "Acesso admin negado sem token válido em %s: %s",
                request.path, erro, extra={"componente": "admin"},
            )
            return jsonify({"error": "Autenticação administrativa necessária"}), 401

        claims = get_jwt()
        if claims.get("role") != "admin":
            logger.warning(
                "Tentativa de acesso admin com token não-admin (%s) em %s",
                get_jwt_identity(), request.path, extra={"componente": "admin"},
            )
            return jsonify({"error": "Permissão negada"}), 403

        return fn(*args, **kwargs)
    return wrapper


def _criar_backup_sqlite(prefixo: str = "unbot") -> dict:
    """Cria backup consistente do banco SQLite usando a API nativa .backup() (segura em WAL)."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    if not os.path.exists(bd.SQLITE_PATH):
        raise FileNotFoundError(f"Banco SQLite não encontrado em {bd.SQLITE_PATH}")

    carimbo = datetime.now().strftime("%Y%m%d_%H%M%S")
    nome_arquivo = f"{prefixo}_{carimbo}.db"
    destino = os.path.join(BACKUP_DIR, nome_arquivo)
    if os.path.exists(destino):
        nome_arquivo = f"{prefixo}_{carimbo}_{secrets.token_hex(2)}.db"
        destino = os.path.join(BACKUP_DIR, nome_arquivo)

    src = sqlite3.connect(bd.SQLITE_PATH, timeout=5.0)
    dst = sqlite3.connect(destino)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    tamanho_kb = round(os.path.getsize(destino) / 1024, 1)
    logger.info(
        "[ADMIN] Backup do SQLite criado: %s (%.1f KB)",
        nome_arquivo, tamanho_kb, extra={"componente": "admin"},
    )
    return {"arquivo": nome_arquivo, "tamanho_kb": tamanho_kb, "criado_em": carimbo}


def _validar_cpf_basico(cpf: str) -> bool:
    if not cpf:
        return True
    if not isinstance(cpf, str) or len(cpf) != 11 or not cpf.isdigit() or cpf == cpf[0] * 11:
        return False
    soma1 = sum(int(cpf[i]) * (10 - i) for i in range(9))
    d1 = (soma1 * 10) % 11
    d1 = d1 if d1 < 10 else 0
    if int(cpf[9]) != d1:
        return False
    soma2 = sum(int(cpf[i]) * (11 - i) for i in range(10))
    d2 = (soma2 * 10) % 11
    d2 = d2 if d2 < 10 else 0
    return int(cpf[10]) == d2


def _validar_nascimento_basico(data: str) -> bool:
    if not data:
        return True
    if not isinstance(data, str) or len(data) != 8 or not data.isdigit():
        return False
    try:
        datetime.strptime(data, "%d%m%Y")
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Interface Web (/admin)
# ---------------------------------------------------------------------------
@admin_bp.route("", methods=["GET"])
@admin_bp.route("/", methods=["GET"])
def painel_index():
    return render_template("admin/index.html")


# ---------------------------------------------------------------------------
# Autenticação (/admin/api/login, logout, me)
# ---------------------------------------------------------------------------
@admin_bp.route("/api/login", methods=["POST"])
def admin_login():
    usuario_env, senha_env = _credenciais_admin()
    if not senha_env:
        logger.error(
            "[ADMIN] Tentativa de login bloqueada: ADMIN_PASSWORD não configurada no .env",
            extra={"componente": "admin"},
        )
        return jsonify({"error": "Painel desabilitado: defina ADMIN_PASSWORD no arquivo .env"}), 503

    ip = _ip_cliente()
    restante = _verificar_bloqueio_ip(ip)
    if restante > 0:
        return jsonify({
            "error": f"Muitas tentativas inválidas. Tente novamente em {restante} segundos.",
            "retry_after": restante,
        }), 429

    dados = request.get_json(silent=True) or {}
    usuario = str(dados.get("username") or "").strip()
    senha = str(dados.get("password") or "")

    user_ok = hmac.compare_digest(usuario.encode("utf-8"), usuario_env.encode("utf-8"))
    pass_ok = hmac.compare_digest(senha.encode("utf-8"), senha_env.encode("utf-8"))

    if not (user_ok and pass_ok):
        falhas = _registrar_falha_login(ip)
        logger.warning(
            "[ADMIN] Login falhou para '%s' (IP %s, tentativa %s/%s)",
            usuario, ip, falhas, MAX_TENTATIVAS_LOGIN,
            extra={"componente": "admin"},
        )
        return jsonify({"error": "Usuário ou senha inválidos"}), 401

    _limpar_falhas_login(ip)
    token = create_access_token(
        identity=f"admin:{usuario_env}",
        additional_claims={"role": "admin", "user": usuario_env},
        expires_delta=timedelta(hours=ADMIN_TOKEN_EXPIRACAO_HORAS),
    )

    resp = make_response(jsonify({"ok": True, "username": usuario_env}), 200)
    resp.set_cookie(
        _nome_cookie_admin(),
        token,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
        path="/admin",
        max_age=ADMIN_TOKEN_EXPIRACAO_HORAS * 3600,
    )
    logger.info("[ADMIN] Login realizado com sucesso (IP %s)", ip, extra={"componente": "admin"})
    return resp


@admin_bp.route("/api/logout", methods=["POST"])
def admin_logout():
    resp = make_response(jsonify({"ok": True}), 200)
    resp.delete_cookie(_nome_cookie_admin(), path="/admin", samesite="Lax")
    return resp


@admin_bp.route("/api/me", methods=["GET"])
@admin_required
def admin_me():
    claims = get_jwt()
    return jsonify({
        "autenticado": True,
        "username": claims.get("user", "admin"),
    }), 200


# ---------------------------------------------------------------------------
# Módulo 1: Dashboard & Saúde do Sistema
# ---------------------------------------------------------------------------
@admin_bp.route("/api/dashboard", methods=["GET"])
@admin_required
def admin_dashboard():
    limite_premium = config.getLimiteBotsPremium()
    resumo = bd.admin_get_resumo_bd(limite_premium)
    oferta_info = ListaOferta.statusOferta()

    # Saúde das integrações (Firestore só é pingado quando solicitado para economizar leituras)
    testar_firestore = request.args.get("check_firestore") == "1"
    saude = {
        "sqlite": "ok",
        "firestore": "nao_testado",
        "oferta": "ok" if oferta_info["existe"] else "ausente",
        "pagbank_token": "ok" if pixCode.gatewayConfigurado("pagbank") else "ausente",
        "stripe_key": "ok" if pixCode.gatewayConfigurado("stripe") else "ausente",
        "stripe_webhook": "ok" if pixCode.pixCode_stripe.stripe_webhook_configurado() else "ausente",
        "validador_sigaa": "local_http",
    }

    try:
        bd.verificar_saude_sqlite()
    except Exception as erro:
        saude["sqlite"] = f"erro: {type(erro).__name__}"

    if testar_firestore:
        try:
            next(iter(bd.db.collection("alunos").limit(1).stream()), None)
            saude["firestore"] = "ok"
        except Exception as erro:
            saude["firestore"] = f"erro: {type(erro).__name__}"

    # Heartbeat da threadPix (tabela controle_jobs no SQLite)
    thread_pix = {
        "ultimo_timestamp": None,
        "ultima_execucao": None,
        "idade_minutos": None,
        "rodando": False,
    }
    try:
        estado_pix = bd.obter_estado_job("pix")
        if estado_pix:
            ts = estado_pix["ultimo_ts"]
            rodando = estado_pix["rodando_desde"] is not None
            if ts > 0:
                dt = datetime.fromtimestamp(ts)
                thread_pix = {
                    "ultimo_timestamp": ts,
                    "ultima_execucao": dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "idade_minutos": round((time.time() - ts) / 60, 1),
                    "rodando": rodando,
                }
            else:
                thread_pix["rodando"] = rodando
    except Exception as erro:
        thread_pix["erro"] = str(erro)

    return jsonify({
        **resumo,
        "saude": saude,
        "oferta": oferta_info,
        "thread_pix": thread_pix,
        "config_resumo": {
            "bot_value": config.getValorBot(),
            "version_software": config.getSoftwareVersion(),
            "limite_premium": limite_premium,
            "bots_premium": config.getBotsPremium(),
            "type_bot_version": config.read_config().get("TYPE_BOT_VERSION", ""),
            "pix_gateway": config.getPixGateway(),
        },
        "servidor": {
            "pid": os.getpid(),
            "hora_servidor": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
    }), 200


# ---------------------------------------------------------------------------
# Módulo 2: Gestão de Usuários e Saldos
# ---------------------------------------------------------------------------
@admin_bp.route("/api/usuarios", methods=["GET"])
@admin_required
def admin_listar_usuarios():
    busca = request.args.get("busca", "")
    filtro_premium = request.args.get("premium", "todos")
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 25, type=int)
    limite_premium = config.getLimiteBotsPremium()

    dados = bd.admin_listar_saldos(
        busca=busca,
        filtro_premium=filtro_premium,
        limite_premium=limite_premium,
        page=page,
        per_page=per_page,
    )
    return jsonify(dados), 200


@admin_bp.route("/api/usuarios/<matricula>", methods=["GET"])
@admin_required
def admin_obter_usuario(matricula):
    limite_premium = config.getLimiteBotsPremium()
    detalhe = bd.admin_detalhe_usuario(matricula, limite_premium=limite_premium)
    if detalhe is None:
        return jsonify({"error": f"Usuário '{matricula}' não encontrado no Firestore nem no SQLite"}), 404
    return jsonify(detalhe), 200


@admin_bp.route("/api/usuarios/<matricula>/saldo", methods=["PATCH"])
@admin_required
def admin_editar_saldo_usuario(matricula):
    dados = request.get_json(silent=True) or {}
    acao = dados.get("acao")

    bots = dados.get("bots")
    delta_bots = dados.get("delta_bots")
    indicacao = dados.get("indicacao")
    premium = dados.get("premium")

    if acao == "conceder_premium":
        premium = True
    elif acao == "remover_premium":
        premium = False

    if bots is None and delta_bots is None and indicacao is None and premium is None:
        return jsonify({"error": "Informe 'bots', 'delta_bots', 'indicacao', 'premium' ou 'acao'"}), 400

    try:
        resultado = bd.admin_ajustar_saldo(
            matricula,
            bots=bots,
            delta_bots=delta_bots,
            indicacao=indicacao,
            premium=premium,
        )
    except (TypeError, ValueError) as erro:
        return jsonify({"error": f"Valor inválido: {erro}"}), 400

    if resultado is None:
        return jsonify({"error": f"Usuário '{matricula}' não encontrado"}), 404

    logger.info(
        "[ADMIN] Saldo do usuário %s atualizado -> bots=%s, indicacao=%s, premium=%s (acao=%s)",
        matricula, resultado["bot"], resultado["indicacao"], resultado["premium"], acao or "manual",
        extra={"componente": "admin", "usuario": str(matricula)},
    )
    return jsonify(resultado), 200


@admin_bp.route("/api/usuarios/<matricula>/dados", methods=["PATCH"])
@admin_required
def admin_editar_dados_usuario(matricula):
    dados = request.get_json(silent=True) or {}
    cpf = dados.get("cpf")
    nascimento = dados.get("nascimento")
    senha = dados.get("senha")

    if cpf is None and nascimento is None and (senha is None or senha == ""):
        return jsonify({"error": "Nenhum campo informado para atualizar"}), 400

    if cpf is not None:
        cpf = "".join(filter(str.isdigit, str(cpf)))
        if cpf and not _validar_cpf_basico(cpf):
            return jsonify({"error": "CPF inválido"}), 400

    if nascimento is not None:
        nascimento = "".join(filter(str.isdigit, str(nascimento)))
        if nascimento and not _validar_nascimento_basico(nascimento):
            return jsonify({"error": "Data de nascimento inválida (use DDMMAAAA)"}), 400

    if bd.getDadosUserBD(matricula) is None:
        return jsonify({"error": f"Usuário '{matricula}' não encontrado no Firestore"}), 404

    senha_arg = str(senha) if (senha is not None and str(senha) != "") else None
    bd.updateUserBD(matricula, senha=senha_arg, cpf=cpf, nascimento=nascimento)
    logger.info(
        "[ADMIN] Dados cadastrais do usuário %s atualizados (cpf=%s, nascimento=%s, senha=%s)",
        matricula, cpf is not None, nascimento is not None, senha_arg is not None,
        extra={"componente": "admin", "usuario": str(matricula)},
    )
    return jsonify({"ok": True, "matricula": matricula}), 200


@admin_bp.route("/api/usuarios/<matricula>", methods=["DELETE"])
@admin_required
def admin_excluir_usuario(matricula):
    ok = bd.deleteUserBD(matricula)
    if not ok:
        return jsonify({"error": f"Usuário '{matricula}' não encontrado no Firestore"}), 404
    logger.warning(
        "[ADMIN] Conta do usuário %s excluída permanentemente",
        matricula, extra={"componente": "admin", "usuario": str(matricula)},
    )
    return jsonify({"ok": True, "matricula": matricula}), 200


# ---------------------------------------------------------------------------
# Módulo 3: Pedidos e Pagamentos (PIX & Cartão)
# ---------------------------------------------------------------------------
@admin_bp.route("/api/pedidos", methods=["GET"])
@admin_required
def admin_pedidos():
    status = request.args.get("status", "")
    tipo = request.args.get("tipo", "")
    busca = request.args.get("busca", "")
    gateway = request.args.get("gateway", "")
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 25, type=int)

    dados = bd.admin_listar_pedidos(
        status=status,
        tipo=tipo,
        matricula=busca,
        gateway=gateway,
        page=page,
        per_page=per_page,
    )
    return jsonify(dados), 200


@admin_bp.route("/api/pedidos/<pix_id>/consultar-gateway", methods=["POST"])
@admin_bp.route("/api/pedidos/<pix_id>/consultar-pagbank", methods=["POST"])
@admin_required
def admin_consultar_pagbank(pix_id):
    pedido = bd.admin_get_pedido_por_pix(pix_id)
    gw = pixCode.resolverGatewayPedido(pix_id, gateway=(pedido or {}).get("gateway"))
    nome_gw = "Stripe" if gw == "stripe" else "PagBank"

    resultado = pixCode.getPaymentPix(pix_id, gateway=gw)
    if resultado == "erro" or not isinstance(resultado, dict):
        return jsonify({"error": f"Não foi possível consultar o PIX '{pix_id}' na {nome_gw}"}), 502

    logger.info(
        "[ADMIN] Consulta manual %s para PIX %s -> status=%s",
        nome_gw, pix_id, resultado.get("status"),
        extra={"componente": "admin", "pix_id": str(pix_id)},
    )
    return jsonify({
        "ok": True,
        "pix_id": pix_id,
        "gateway": gw,
        "dados": resultado,
        "pagbank": resultado,
    }), 200


@admin_bp.route("/api/pedidos/<pix_id>/aprovar", methods=["POST"])
@admin_required
def admin_aprovar_pix(pix_id):
    resultado = bd.confirmarEAtivarPremiumPixBD(pix_id, permitir_de_cancelado=False)
    if not resultado.get("ok"):
        motivo = resultado.get("motivo")
        if motivo == "nao_encontrado":
            return jsonify({"error": f"Pedido PIX '{pix_id}' não encontrado"}), 404
        if motivo == "usuario_inexistente":
            return jsonify({"error": f"Usuário '{resultado.get('user')}' não encontrado para ativar Premium"}), 404
        if motivo == "ja_pago":
            return jsonify({"error": "Este pedido PIX já está marcado como pago"}), 409
        return jsonify({"error": "Pedido PIX não está mais pendente (ativação duplicada evitada)"}), 409

    usuario = resultado["user"]
    logger.warning(
        "[ADMIN] PIX %s aprovado manualmente para %s (Premium ativado atomicamente)",
        pix_id, usuario,
        extra={"componente": "admin", "pix_id": str(pix_id), "usuario": str(usuario)},
    )
    return jsonify({
        "ok": True,
        "pix_id": pix_id,
        "usuario": usuario,
        "premium_ativado": True,
        "creditado": True,
    }), 200


@admin_bp.route("/api/pedidos/<pix_id>/cancelar", methods=["POST"])
@admin_required
def admin_cancelar_pix(pix_id):
    pedido = bd.admin_get_pedido_por_pix(pix_id)
    if pedido is None:
        return jsonify({"error": f"Pedido PIX '{pix_id}' não encontrado"}), 404
    if str(pedido["status"]).lower() in ("pago", "paid"):
        return jsonify({"error": "Não é possível cancelar um pedido já pago"}), 409

    if not bd.cancelarPixAtomicamenteBD(pix_id):
        bd.updatePixStatusBD(pix_id, 0)
    logger.info(
        "[ADMIN] PIX %s marcado como cancelado manualmente",
        pix_id, extra={"componente": "admin", "pix_id": str(pix_id)},
    )
    return jsonify({"ok": True, "pix_id": pix_id, "status": "cancelado"}), 200


# ---------------------------------------------------------------------------
# Módulo 4: Gestão de Cupons
# ---------------------------------------------------------------------------
@admin_bp.route("/api/cupons", methods=["GET"])
@admin_required
def admin_get_cupons():
    return jsonify({"itens": bd.admin_listar_cupons()}), 200


@admin_bp.route("/api/cupons", methods=["POST"])
@admin_required
def admin_post_cupom():
    dados = request.get_json(silent=True) or {}
    try:
        cupom = bd.admin_criar_cupom(
            dados.get("codigo"),
            dados.get("desconto"),
            dados.get("quantidade"),
        )
    except (TypeError, ValueError) as erro:
        return jsonify({"error": str(erro)}), 400

    logger.info(
        "[ADMIN] Cupom criado: %s (%s%%, qtd=%s)",
        cupom["codigo"], cupom["desconto"], cupom["quantidade"],
        extra={"componente": "admin", "cupom": cupom["codigo"]},
    )
    return jsonify(cupom), 201


@admin_bp.route("/api/cupons/<codigo>", methods=["PUT"])
@admin_required
def admin_put_cupom(codigo):
    dados = request.get_json(silent=True) or {}
    try:
        ok = bd.admin_atualizar_cupom(
            codigo,
            dados.get("desconto"),
            dados.get("quantidade"),
        )
    except (TypeError, ValueError) as erro:
        return jsonify({"error": str(erro)}), 400

    if not ok:
        return jsonify({"error": f"Cupom '{codigo}' não encontrado"}), 404

    logger.info(
        "[ADMIN] Cupom atualizado: %s (desconto=%s%%, qtd=%s)",
        codigo.upper(), dados.get("desconto"), dados.get("quantidade"),
        extra={"componente": "admin", "cupom": codigo.upper()},
    )
    return jsonify({
        "codigo": codigo.upper(),
        "desconto": int(dados.get("desconto")),
        "quantidade": int(dados.get("quantidade")),
    }), 200


@admin_bp.route("/api/cupons/<codigo>", methods=["DELETE"])
@admin_required
def admin_delete_cupom(codigo):
    ok = bd.admin_deletar_cupom(codigo)
    if not ok:
        return jsonify({"error": f"Cupom '{codigo}' não encontrado"}), 404
    logger.info("[ADMIN] Cupom removido: %s", codigo.upper(), extra={"componente": "admin", "cupom": codigo.upper()})
    return jsonify({"ok": True, "codigo": codigo.upper()}), 200


# ---------------------------------------------------------------------------
# Módulo 5: Monitoramento de Tasks
# ---------------------------------------------------------------------------
@admin_bp.route("/api/tasks", methods=["GET"])
@admin_required
def admin_get_tasks():
    dados = bd.admin_listar_tasks(
        matricula=request.args.get("matricula", ""),
        cod_disciplina=request.args.get("disciplina", ""),
        complete=request.args.get("complete", ""),
        run=request.args.get("run", ""),
        page=request.args.get("page", 1, type=int),
        per_page=request.args.get("per_page", 25, type=int),
    )
    return jsonify(dados), 200


@admin_bp.route("/api/tasks/<task_id>", methods=["PATCH"])
@admin_required
def admin_patch_task(task_id):
    dados = request.get_json(silent=True) or {}
    permitidos = {k: v for k, v in dados.items() if k in ("run", "complete", "horario", "professor", "NomeDisciplina")}
    if not permitidos:
        return jsonify({"error": "Nenhum campo válido informado"}), 400

    try:
        ok = bd.admin_atualizar_task(task_id, permitidos)
    except (TypeError, ValueError) as erro:
        return jsonify({"error": str(erro)}), 400

    if not ok:
        return jsonify({"error": f"Task '{task_id}' não encontrada"}), 404

    logger.info(
        "[ADMIN] Task %s atualizada: %s", task_id, permitidos,
        extra={"componente": "admin", "task_id": str(task_id)},
    )
    return jsonify({"ok": True, "task_id": task_id, "atualizado": permitidos}), 200


@admin_bp.route("/api/tasks/<task_id>", methods=["DELETE"])
@admin_required
def admin_delete_task(task_id):
    devolver_bot = str(request.args.get("devolver_bot", "false")).lower() in ("1", "true", "yes")
    res = bd.admin_deletar_task(task_id, devolver_bot=devolver_bot)
    if res != "ok":
        return jsonify({"error": f"Task '{task_id}' não encontrada"}), 404

    logger.info(
        "[ADMIN] Task %s removida (devolver_bot=%s)", task_id, devolver_bot,
        extra={"componente": "admin", "task_id": str(task_id)},
    )
    return jsonify({"ok": True, "task_id": task_id, "devolver_bot": devolver_bot}), 200


# ---------------------------------------------------------------------------
# Módulo 6: Configurações Dinâmicas (config.txt) e XPaths
# ---------------------------------------------------------------------------
@admin_bp.route("/api/config", methods=["GET"])
@admin_required
def admin_get_config():
    return jsonify(config.get_config_estruturado()), 200


@admin_bp.route("/api/config", methods=["PUT"])
@admin_required
def admin_put_config():
    dados = request.get_json(silent=True) or {}
    valores = dados.get("valores") if isinstance(dados.get("valores"), dict) else dados

    aviso = ""
    if isinstance(valores, dict) and "PIX_GATEWAY" in valores:
        gw_req = str(valores.get("PIX_GATEWAY") or "").strip().upper()
        if gw_req == "STRIPE" and not pixCode.gatewayConfigurado("stripe"):
            return jsonify({
                "error": "Não é possível ativar STRIPE: configure STRIPE_SECRET_KEY no arquivo .env."
            }), 400
        if gw_req == "PAGBANK" and not pixCode.gatewayConfigurado("pagbank"):
            return jsonify({
                "error": "Não é possível ativar PAGBANK: configure AUTH_TOKEN_PAGSEGURO no arquivo .env."
            }), 400
        if gw_req == "STRIPE" and not pixCode.pixCode_stripe.stripe_webhook_configurado():
            aviso = "STRIPE_WEBHOOK_SECRET não configurada no .env — confirmações dependerão da varredura periódica até configurar o webhook."

    try:
        alteracoes = config.salvar_config(valores)
    except ValueError as erro:
        return jsonify({"error": str(erro)}), 400

    logger.warning(
        "[ADMIN] config.txt salvo: %s",
        json.dumps(alteracoes, ensure_ascii=False),
        extra={"componente": "admin"},
    )
    resp = {"ok": True, "alteracoes": alteracoes, "config": config.get_config_estruturado()}
    if aviso:
        resp["aviso"] = aviso
    return jsonify(resp), 200


@admin_bp.route("/api/xpaths", methods=["GET"])
@admin_required
def admin_listar_xpaths():
    return jsonify({
        "arquivos": bd.listar_status_xpaths(),
        "ttl_segundos": bd.XPATH_TTL_SEGUNDOS,
    }), 200


@admin_bp.route("/api/xpaths/<nome>", methods=["GET"])
@admin_required
def admin_ler_xpath(nome):
    if nome not in XPATH_CHAVES_PERMITIDAS:
        return jsonify({"error": "Chave XPath não permitida"}), 400

    try:
        dados = bd.obter_xpath(nome)
    except FileNotFoundError:
        return jsonify({"nome": nome, "conteudo": "{}", "existe": False}), 200
    except Exception as err:
        logger.exception(
            "[ADMIN] Falha ao ler XPath '%s': %s", nome, err,
            extra={"componente": "admin"},
        )
        return jsonify({"error": f"Falha ao carregar '{nome}': {err}"}), 500

    formatado = json.dumps(dados, ensure_ascii=False, indent=4)
    status_item = next(
        (item for item in bd.listar_status_xpaths() if item["nome"] == nome),
        None,
    )
    return jsonify({
        "nome": nome,
        "conteudo": formatado,
        "existe": True,
        "sincronizado_em": status_item["sincronizado_em"] if status_item else None,
        "atualizado_firestore": status_item["atualizado_firestore"] if status_item else None,
    }), 200


@admin_bp.route("/api/xpaths/<nome>", methods=["PUT"])
@admin_required
def admin_salvar_xpath(nome):
    if nome not in XPATH_CHAVES_PERMITIDAS:
        return jsonify({"error": "Chave XPath não permitida"}), 400

    dados = request.get_json(silent=True) or {}
    conteudo = dados.get("conteudo")
    if conteudo is None:
        return jsonify({"error": "Campo 'conteudo' é obrigatório"}), 400

    if isinstance(conteudo, (dict, list)):
        parsed = conteudo
    else:
        try:
            parsed = json.loads(str(conteudo))
        except json.JSONDecodeError as err:
            return jsonify({
                "error": f"JSON inválido na linha {err.lineno}, coluna {err.colno}: {err.msg}"
            }), 400

    try:
        salvo = bd.salvar_xpath(nome, parsed)
    except Exception as err:
        logger.exception(
            "[ADMIN] Falha ao salvar XPath '%s' no Firestore: %s", nome, err,
            extra={"componente": "admin"},
        )
        return jsonify({"error": f"Falha ao salvar '{nome}' no Firestore: {err}"}), 500

    logger.warning(
        "[ADMIN] XPath '%s' atualizado no Firestore e SQLite",
        nome,
        extra={"componente": "admin"},
    )
    return jsonify({
        "ok": True,
        "nome": nome,
        "sincronizado_em": salvo["sincronizado_em"],
        "atualizado_firestore": salvo["atualizado_firestore"],
        "conteudo": json.dumps(parsed, ensure_ascii=False, indent=4),
    }), 200


@admin_bp.route("/api/xpaths/sincronizar", methods=["POST"])
@admin_required
def admin_sincronizar_xpaths():
    dados = request.get_json(silent=True) or {}
    chave = dados.get("chave")
    if chave is not None and chave not in XPATH_CHAVES_PERMITIDAS:
        return jsonify({"error": "Chave XPath não permitida"}), 400

    resultado = bd.sincronizar_xpaths_firestore(chave=chave)
    logger.warning(
        "[ADMIN] Sincronização manual de XPaths do Firestore (chave=%s, ok=%s)",
        chave or "todas", resultado["ok"],
        extra={"componente": "admin"},
    )
    status_http = 200 if resultado["ok"] else 502
    return jsonify({
        "ok": resultado["ok"],
        "sincronizados": resultado["sincronizados"],
        "arquivos": bd.listar_status_xpaths(),
    }), status_http


# ---------------------------------------------------------------------------
# Módulo 7: Oferta de Disciplinas (SIGAA)
# ---------------------------------------------------------------------------
@admin_bp.route("/api/oferta/status", methods=["GET"])
@admin_required
def admin_oferta_status():
    return jsonify(ListaOferta.statusOferta()), 200


@admin_bp.route("/api/oferta/atualizar", methods=["POST"])
@admin_required
def admin_oferta_atualizar():
    resultado = ListaOferta.dispararAtualizacaoOferta(origem="admin")
    status_atual = ListaOferta.statusOferta()
    logger.info(
        "[ADMIN] Atualização forçada da oferta SIGAA: iniciada=%s ja_em_andamento=%s",
        resultado.get("iniciada"),
        resultado.get("ja_em_andamento"),
        extra={"componente": "admin"},
    )
    codigo_http = 202 if resultado.get("iniciada") else 200
    return jsonify({"resultado": resultado, "status": status_atual}), codigo_http


@admin_bp.route("/api/oferta/download", methods=["GET"])
@admin_required
def admin_oferta_download():
    caminho = os.path.abspath(ListaOferta.nome_arquivo)
    if not os.path.isfile(caminho):
        return jsonify({"error": "Arquivo oferta.json ainda não foi gerado."}), 404
    return send_file(
        caminho,
        mimetype="application/json",
        as_attachment=True,
        download_name="oferta.json",
    )


@admin_bp.route("/api/oferta/buscar", methods=["GET"])
@admin_required
def admin_oferta_buscar():
    termo = request.args.get("q", "")
    limite = min(100, max(1, request.args.get("limite", 40, type=int)))
    itens = ListaOferta.buscarNaOferta(termo, limite=limite)
    return jsonify({"itens": itens, "total_retornado": len(itens)}), 200


# ---------------------------------------------------------------------------
# Módulo 8: Manutenção Semestral e Logs
# ---------------------------------------------------------------------------
@admin_bp.route("/api/manutencao/backups", methods=["GET"])
@admin_required
def admin_listar_backups():
    itens = []
    if os.path.isdir(BACKUP_DIR):
        for nome in sorted(os.listdir(BACKUP_DIR), reverse=True):
            caminho = os.path.join(BACKUP_DIR, nome)
            if os.path.isfile(caminho):
                itens.append({
                    "arquivo": nome,
                    "tamanho_kb": round(os.path.getsize(caminho) / 1024, 1),
                    "modificado_em": datetime.fromtimestamp(os.path.getmtime(caminho)).strftime("%Y-%m-%d %H:%M:%S"),
                })
    return jsonify({"itens": itens[:30]}), 200


@admin_bp.route("/api/manutencao/backup", methods=["POST"])
@admin_required
def admin_fazer_backup():
    try:
        info = _criar_backup_sqlite(prefixo="manual")
    except Exception as erro:
        logger.exception("[ADMIN] Erro ao criar backup manual do SQLite: %s", erro, extra={"componente": "admin"})
        return jsonify({"error": f"Falha ao criar backup: {erro}"}), 500
    return jsonify({"ok": True, "backup": info}), 201


@admin_bp.route("/api/manutencao/reset", methods=["POST"])
@admin_required
def admin_reset_semestral():
    _, senha_env = _credenciais_admin()
    dados = request.get_json(silent=True) or {}
    senha = str(dados.get("password") or "")
    confirmacao = str(dados.get("confirmacao") or "").strip().upper()
    tabelas = dados.get("tabelas") or []

    if not senha_env or not hmac.compare_digest(senha.encode("utf-8"), senha_env.encode("utf-8")):
        return jsonify({"error": "Senha de administrador incorreta"}), 401

    if confirmacao != "RESETAR":
        return jsonify({"error": "Digite exatamente 'RESETAR' para confirmar"}), 400

    tabelas_validas = [t for t in tabelas if t in reset_Data.TABELAS_RESET]
    if not tabelas_validas:
        return jsonify({"error": "Selecione ao menos uma tabela válida para limpar"}), 400

    try:
        backup = _criar_backup_sqlite(prefixo="pre_reset")
        removidos = reset_Data.resetar_tabelas_sqlite(bd.SQLITE_PATH, tabelas_validas)
    except Exception as erro:
        logger.exception("[ADMIN] Falha no reset semestral: %s", erro, extra={"componente": "admin"})
        return jsonify({"error": f"Falha ao executar reset: {erro}"}), 500

    logger.warning(
        "[ADMIN] Reset semestral executado: tabelas=%s removidos=%s backup=%s",
        tabelas_validas, removidos, backup["arquivo"],
        extra={"componente": "admin"},
    )
    return jsonify({"ok": True, "backup": backup, "removidos": removidos}), 200


def _ler_ultimas_linhas_arquivo(caminho: str, max_linhas: int, max_bytes: int = 2 * 1024 * 1024) -> list:
    """Lê apenas a cauda do arquivo de log (sem varrer dezenas de megabytes do início)."""
    tamanho = os.path.getsize(caminho)
    if tamanho == 0:
        return []

    inicio = max(0, tamanho - max_bytes)
    with open(caminho, "rb") as f:
        if inicio > 0:
            f.seek(inicio)
            # Descarta a primeira linha possivelmente cortada ao meio
            f.readline()
        bruto = f.read().decode("utf-8", errors="replace")

    linhas = deque(maxlen=max_linhas)
    for linha in bruto.splitlines():
        texto = linha.rstrip("\r\n")
        if texto:
            linhas.append(texto)
    return list(linhas)


def _formatar_timestamp_log(valor) -> str:
    if valor in (None, ""):
        return ""
    if isinstance(valor, (int, float)):
        try:
            return datetime.fromtimestamp(float(valor)).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            return str(valor)
    texto = str(valor).strip()
    try:
        num = float(texto)
        if num > 1_000_000_000:
            return datetime.fromtimestamp(num).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        pass
    return texto


@admin_bp.route("/api/logs", methods=["GET"])
@admin_required
def admin_ler_logs():
    nivel = (request.args.get("nivel") or "").strip().upper()
    busca = (request.args.get("busca") or "").strip().lower()
    linhas_max = min(500, max(10, request.args.get("linhas", 150, type=int)))

    log_path = os.path.join(telemetria.LOG_DIR, "unbot-server.log")
    if not os.path.exists(log_path):
        return jsonify({"arquivo": log_path, "existe": False, "itens": []}), 200

    buffer_max = max(linhas_max * 6, 1500)
    linhas_brutas = _ler_ultimas_linhas_arquivo(log_path, max_linhas=buffer_max)

    itens = []
    for linha in reversed(linhas_brutas):
        item = {"raw": linha, "level": "INFO", "timestamp": "", "message": linha, "componente": "", "request_id": ""}
        try:
            obj = json.loads(linha)
            if isinstance(obj, dict):
                item["level"] = str(obj.get("level") or obj.get("levelname") or "INFO").upper()
                item["timestamp"] = _formatar_timestamp_log(obj.get("timestamp") or obj.get("time"))
                item["message"] = str(obj.get("message") or obj.get("msg") or linha)
                item["componente"] = str(obj.get("componente") or "")
                item["request_id"] = str(obj.get("request_id") or obj.get("erro_id") or "")
                item["extra"] = obj
        except json.JSONDecodeError:
            # Formato texto simples: tenta inferir nível
            upper = linha.upper()
            for lvl in ("CRITICAL", "ERROR", "WARNING", "DEBUG", "INFO"):
                if f" {lvl} " in upper or f"[{lvl}]" in upper or f"| {lvl}" in upper:
                    item["level"] = lvl
                    break

        if nivel and nivel != "ALL":
            if nivel == "ERROR_UP":
                if item["level"] not in ("ERROR", "CRITICAL"):
                    continue
            elif item["level"] != nivel:
                continue

        if busca and busca not in linha.lower():
            continue

        itens.append(item)
        if len(itens) >= linhas_max:
            break

    return jsonify({
        "arquivo": log_path,
        "existe": True,
        "tamanho_kb": round(os.path.getsize(log_path) / 1024, 1),
        "total_retornado": len(itens),
        "itens": itens,
    }), 200


# ---------------------------------------------------------------------------
# Módulo 9: Diagnóstico & Checagem de Inicialização
# ---------------------------------------------------------------------------
def _cooldown_restante_diagnostico_online() -> int:
    if _diagnostico_online_ultimo_ts <= 0:
        return 0
    decorrido = time.monotonic() - _diagnostico_online_ultimo_ts
    restante = DIAGNOSTICO_ONLINE_COOLDOWN_SEGUNDOS - decorrido
    return max(0, int(restante + 0.999)) if restante > 0 else 0


@admin_bp.route("/api/diagnostico", methods=["GET"])
@admin_required
def admin_diagnostico_local():
    """Executa apenas checagens locais/runtime (0 leituras no Firestore)."""
    relatorio = startup_check.executar_checagens(
        modo="local",
        contexto="admin_local",
        carregar_env=False,
        persistir_boot=False,
    )
    ultimo_boot = startup_check.ler_ultimo_boot()
    return jsonify({
        "diagnostico": relatorio,
        "ultimo_boot": ultimo_boot,
        "cooldown_restante_segundos": _cooldown_restante_diagnostico_online(),
        "servidor": {
            "pid": os.getpid(),
            "hora_servidor": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
    }), 200


@admin_bp.route("/api/diagnostico/online", methods=["POST"])
@admin_required
def admin_diagnostico_online():
    """Executa checagens completas incluindo integrações externas sob demanda."""
    global _diagnostico_online_ultimo_ts

    with _diagnostico_online_lock:
        restante = _cooldown_restante_diagnostico_online()
        if restante > 0:
            return jsonify({
                "error": f"Aguarde {restante}s antes de executar outra checagem online.",
                "cooldown_restante_segundos": restante,
            }), 429
        _diagnostico_online_ultimo_ts = time.monotonic()

    relatorio = startup_check.executar_checagens(
        modo="online",
        contexto="admin_online",
        db_client=bd.db,
        carregar_env=False,
        persistir_boot=False,
    )
    ultimo_boot = startup_check.ler_ultimo_boot()

    logger.info(
        "Admin executou diagnóstico completo (online): status=%s ok=%s avisos=%s erros=%s duracao_ms=%s",
        relatorio["status_geral"],
        relatorio["contagem"]["ok"],
        relatorio["contagem"]["aviso"],
        relatorio["contagem"]["erro"],
        relatorio["duracao_total_ms"],
        extra={"componente": "admin"},
    )

    return jsonify({
        "diagnostico": relatorio,
        "ultimo_boot": ultimo_boot,
        "cooldown_restante_segundos": DIAGNOSTICO_ONLINE_COOLDOWN_SEGUNDOS,
        "servidor": {
            "pid": os.getpid(),
            "hora_servidor": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
    }), 200
