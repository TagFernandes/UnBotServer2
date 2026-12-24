"""Roteador de pagamentos PIX (Stripe e PagBank) + adaptador PagBank.

Permite alternar dinamicamente o gateway de criação de novos PIX via `config.txt`
(`PIX_GATEWAY=STRIPE` ou `PIX_GATEWAY=PAGBANK`), mantendo pedidos já abertos
sempre roteados ao gateway de origem e ambos os webhooks ativos em paralelo.

Interface pública preservada para compatibilidade com `app.py`, `admin.py` e testes:

    createPIX(valor, cpf, usuario=None, gateway=None) -> dict | "erro"
    getPaymentPix(id, baixar_qrcode=True, tolerancia_expiracao=0, gateway=None) -> dict | "erro"
    VerifyPaymentPix()                                -> varre pendentes em ambos os gateways
    checkPixTimeControl(min)                          -> controle de periodicidade (SQLite)
    threadVerifyPaymentPix()                          -> laço de fundo
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import random
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

import config
import pixCode_stripe
from telemetria import logger, HORA_CHECAGEM_PIX, PIX_PENDENTES, monitorar_dependencia, registrar_evento
from bd import (
    updatePixStatusBD,
    confirmarPixAtomicamenteBD,
    confirmarEAtivarPremiumPixBD,
    confirmarEAtivarPremiumPedidoBD,
    cancelarPixAtomicamenteBD,
    cancelarPedidoAtomicamenteBD,
    updateBotUserBD,
    getPixCodesBD,
    getPixPendentesBD,
    getPedidosPendentesComOrderIdBD,
    getPedidoPixPorIdBD,
    getPedidoPorOrderOuReferenceBD,
    vincularOrderIdPedidoBD,
    getPix_InfoBD,
    inferirGatewayPedido,
    adquirir_execucao_job,
    finalizar_execucao_job,
    obter_estado_job,
)

load_dotenv()

ACCESS_TOKEN = os.getenv("AUTH_TOKEN_PAGSEGURO")
_INITIAL_ACCESS_TOKEN = ACCESS_TOKEN
BASE_URL = os.getenv("PAGBANK_BASE_URL", "https://api.pagseguro.com")
NOTIFICATION_URL = os.getenv("PIX_NOTIFICATION_URL", "https://api.unbot.com.br/webhook/pagbank")

# Padrão do PagBank é 24h; mantemos 1h, como era na Appmax.
EXPIRACAO_PIX_SEGUNDOS = int(os.getenv("PIX_EXPIRACAO_SEGUNDOS", 3600))
# Carência antes de marcar como cancelado na varredura automática (evita corrida com liquidação no último segundo)
PIX_TOLERANCIA_EXPIRACAO_SEGUNDOS = int(os.getenv("PIX_TOLERANCIA_EXPIRACAO_SEGUNDOS", 600))
# Rede de segurança do webhook. O alerta "Checagem de PIX parada", no repositório de infra, depende deste intervalo.
MINUTOS_ENTRE_CHECAGENS_PIX = 5

FUSO = ZoneInfo("America/Sao_Paulo")

if not ACCESS_TOKEN:
    logger.error(
        "AUTH_TOKEN_PAGSEGURO não configurado no .env — nenhuma cobrança PIX poderá ser gerada",
        extra={"componente": "pagbank"},
    )


def _get_pagbank_token() -> str:
    if ACCESS_TOKEN != _INITIAL_ACCESS_TOKEN:
        return (ACCESS_TOKEN or "").strip()
    return (os.getenv("AUTH_TOKEN_PAGSEGURO") or "").strip()


def getGatewayAtivo() -> str:
    """Retorna o gateway PIX configurado em config.txt ('stripe' ou 'pagbank')."""
    return config.getPixGateway().lower()


def gatewayConfigurado(gateway: str) -> bool:
    """Retorna True se as credenciais mínimas do gateway informado estão presentes no .env."""
    gw = str(gateway or "").strip().lower()
    if gw == "stripe":
        return pixCode_stripe.stripe_configurado()
    if gw == "pagbank":
        return bool(_get_pagbank_token())
    return False


def resolverGatewayPedido(pix_id, gateway: str = None) -> str:
    """Determina em qual gateway ('stripe' ou 'pagbank') um pedido deve ser consultado."""
    gw = str(gateway or "").strip().lower()
    if gw in ("stripe", "pagbank"):
        return gw
    pid = str(pix_id or "").strip()
    if pid.startswith("pi_"):
        return "stripe"
    if pid.startswith("ORDE_"):
        return "pagbank"
    try:
        pedido = getPedidoPorOrderOuReferenceBD(order_id=pid)
        if pedido and pedido.get("gateway") in ("stripe", "pagbank"):
            return pedido["gateway"]
    except Exception:
        pass
    return inferirGatewayPedido(pid)


def _headers():
    # Mesmo formato de Authorization que o fluxo de cartão já usa em app.py.
    return {
        "Content-Type": "application/json",
        "accept": "application/json",
        "Authorization": _get_pagbank_token(),
    }


def _semear_metrica_pix():
    """Preenche o gauge com a última checagem registrada no SQLite ao subir.

    Mesma razão do gauge da oferta: sem isso o valor nasce em 0 a cada restart
    e o alerta VerificacaoPixParada dispara falsamente até a primeira
    varredura.
    """
    try:
        estado = obter_estado_job("pix")
        if estado and estado["ultimo_ts"] > 0:
            HORA_CHECAGEM_PIX.set(estado["ultimo_ts"])
    except Exception as erro:
        logger.warning(
            "Não foi possível semear a métrica de checagem de PIX: %s", erro,
            extra={"componente": "pagamento"},
        )


_semear_metrica_pix()


def horario_calculo(tempo):
    """Mantida por compatibilidade: horário de São Paulo daqui a `tempo` horas."""
    return (datetime.now(FUSO) + timedelta(hours=tempo)).strftime("%Y-%m-%d %H:%M:%S")


def _formatar_iso(texto):
    """ISO-8601 do PagBank -> "AAAA-MM-DD HH:MM:SS" no fuso de São Paulo
    (formato que o front-end já recebia)."""
    if not texto:
        return ""
    try:
        momento = datetime.fromisoformat(str(texto).replace("Z", "+00:00"))
    except ValueError:
        return str(texto)
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=FUSO)
    return momento.astimezone(FUSO).strftime("%Y-%m-%d %H:%M:%S")


def _expirou(texto, tolerancia_segundos: int = 0):
    if not texto:
        return False
    try:
        momento = datetime.fromisoformat(str(texto).replace("Z", "+00:00"))
    except ValueError:
        return False
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=FUSO)
    return (momento + timedelta(seconds=max(0, int(tolerancia_segundos)))) < datetime.now(FUSO)


def _link(qr_code, relacao):
    for link in qr_code.get("links") or []:
        if link.get("rel") == relacao:
            return link.get("href", "")
    return ""


def _baixar_qrcode_base64(qr_code):
    """Baixa a imagem do QR Code já em base64.

    O front-end monta a tag <img> como `data:image/png;base64,${pixQrCode}`,
    então ele precisa do conteúdo em base64 — não da URL. Baixamos aqui para
    não ter que mexer no front.

    ATENÇÃO: este endpoint do PagBank responde HTTP 500 se a requisição levar
    o header Authorization. Tem que ser chamado SEM autenticação (a própria
    URL já contém o identificador do QR Code).
    """
    url = _link(qr_code, "QRCODE.BASE64")
    if not url:
        return ""

    try:
        with monitorar_dependencia("pagbank", "baixar_qrcode"):
            r = requests.get(url, timeout=15)
    except requests.RequestException as erro:
        logger.warning(
            "Não foi possível baixar o QR Code em base64 (%s): %s — o código "
            "copia-e-cola continua funcionando",
            type(erro).__name__, erro, extra={"componente": "pagbank", "etapa": "baixar_qrcode"},
        )
        return ""

    if 200 <= r.status_code < 300 and r.text.strip():
        return _normalizar_base64(r.text)

    logger.warning(
        "PagBank devolveu HTTP %s ao baixar o QR Code em base64: %s — o código "
        "copia-e-cola continua funcionando",
        r.status_code, r.text[:200], extra={"componente": "pagbank", "etapa": "baixar_qrcode"},
    )
    return ""


def _normalizar_base64(texto):
    """Converte base64url para base64 padrão.

    O PagBank devolve a imagem em base64**url** (usa '-' e '_' no lugar de '+'
    e '/', e às vezes sem padding). O navegador, ao montar
    `data:image/png;base64,...`, espera o alfabeto padrão — com base64url a
    imagem simplesmente não renderiza.
    """
    texto = texto.strip().replace("-", "+").replace("_", "/")
    resto = len(texto) % 4
    if resto:
        texto += "=" * (4 - resto)

    # Confere que sobrou um PNG de verdade: se o formato mudar, queremos um
    # log claro em vez de uma imagem quebrada e silenciosa na tela do usuário.
    try:
        binario = base64.b64decode(texto, validate=True)
    except (binascii.Error, ValueError) as erro:
        logger.error(
            "QR Code do PagBank não é base64 válido mesmo após normalizar (%s) — "
            "a tela vai mostrar imagem quebrada, mas o copia-e-cola funciona",
            erro, extra={"componente": "pagbank", "etapa": "baixar_qrcode"},
        )
        return ""

    if binario[:8] != b"\x89PNG\r\n\x1a\n":
        logger.error(
            "QR Code do PagBank decodificou para algo que não é PNG (primeiros bytes: %r)",
            binario[:8], extra={"componente": "pagbank", "etapa": "baixar_qrcode"},
        )
        return ""

    return texto


def _resposta_pagbank(response, etapa, **contexto):
    """Interpreta a resposta do PagBank explicando qualquer falha.

    O PagBank devolve os erros em `error_messages`, com código e descrição —
    registrar isso é o que transforma "não consegui gerar o PIX" em uma causa
    acionável (CPF inválido, chave PIX ausente na conta, etc.).
    """
    base = {"componente": "pagbank", "etapa": etapa, "status": response.status_code, **contexto}

    try:
        corpo = response.json()
    except ValueError:
        logger.error(
            "PagBank devolveu um corpo que não é JSON na etapa '%s' (HTTP %s): %s",
            etapa, response.status_code, response.text[:400], extra=base,
        )
        return None

    if not (200 <= response.status_code < 300):
        mensagens = corpo.get("error_messages") if isinstance(corpo, dict) else None
        if mensagens:
            detalhe = "; ".join(
                f"{m.get('code')}: {m.get('description')}"
                + (f" (campo {m.get('parameter_name')})" if m.get("parameter_name") else "")
                for m in mensagens
            )
        else:
            detalhe = json.dumps(corpo, ensure_ascii=False)[:400]
        logger.error(
            "PagBank recusou a etapa '%s' com HTTP %s: %s",
            etapa, response.status_code, detalhe,
            extra={**base, "motivo": detalhe[:120]},
        )
        return None

    return corpo


# ---------------------------------------------------------------------------
# Geração
# ---------------------------------------------------------------------------
def createPIXPagBank(botPrice, cpf, usuario=None):
    """Cria o pedido com QR Code PIX no PagBank. Retorna dict ou 'erro'."""
    if not _get_pagbank_token():
        logger.critical(
            "Tentativa de gerar PIX sem AUTH_TOKEN_PAGSEGURO configurado",
            extra={"componente": "pagbank", "usuario": usuario},
        )
        return "erro"

    centavos = int(round(float(botPrice) * 100))
    if centavos <= 0:
        logger.error(
            "Valor inválido para PIX: R$ %.2f", centavos / 100,
            extra={"componente": "pagbank", "valor": centavos / 100, "usuario": usuario},
        )
        registrar_evento("pagamento_pix", "valor_invalido", valor=centavos / 100)
        return "erro"

    # O PagBank exige tax_id válido no customer; sem isso a resposta é um 400
    # genérico que não diz qual campo está errado.
    documento = "".join(filter(str.isdigit, str(cpf or "")))
    if len(documento) not in (11, 14):
        logger.error(
            "CPF inválido ao gerar PIX para %s: recebido %r (esperado 11 dígitos)",
            usuario, cpf,
            extra={"componente": "pagbank", "usuario": usuario},
        )
        registrar_evento("pagamento_pix", "cpf_invalido")
        return "erro"

    expiracao = (datetime.now(FUSO) + timedelta(seconds=EXPIRACAO_PIX_SEGUNDOS)).isoformat(timespec="seconds")

    payload = {
        "reference_id": f"unbot-{usuario or 'sem-matricula'}-{int(time.time())}",
        "customer": {
            "name": f"Aluno {usuario}" if usuario else "Aluno UnBot",
            "email": f"{usuario}@aluno.unb.br" if usuario else "contato@unbot.com.br",
            "tax_id": documento,
        },
        "items": [{
            "name": "Bot UnBot",
            "quantity": 1,
            "unit_amount": centavos,
        }],
        "qr_codes": [{
            "amount": {"value": centavos},
            "expiration_date": expiracao,
        }],
        "notification_urls": [NOTIFICATION_URL],
    }

    try:
        with monitorar_dependencia("pagbank", "criar_pedido_pix", usuario=usuario, valor=centavos / 100):
            response = requests.post(f"{BASE_URL}/orders", headers=_headers(),
                                     data=json.dumps(payload), timeout=30)
    except requests.RequestException as erro:
        logger.exception(
            "PagBank: falha de rede ao criar o pedido PIX (%s): %s", type(erro).__name__, erro,
            extra={"componente": "pagbank", "etapa": "criar_pedido_pix", "usuario": usuario},
        )
        return "erro"

    pedido = _resposta_pagbank(response, "criar_pedido_pix", usuario=usuario, valor=centavos / 100)
    if pedido is None:
        return "erro"

    qr_codes = pedido.get("qr_codes") or []
    if not qr_codes or not qr_codes[0].get("text"):
        logger.error(
            "PagBank criou o pedido %s mas não devolveu o QR Code. Resposta: %s",
            pedido.get("id"), json.dumps(pedido, ensure_ascii=False)[:500],
            extra={"componente": "pagbank", "etapa": "criar_pedido_pix",
                   "pix_id": str(pedido.get("id"))},
        )
        return "erro"

    qr = qr_codes[0]
    retorno = {
        "QR_Code": _link(qr, "QRCODE.PNG"),
        "Pix_Code": qr.get("text", ""),
        "id": pedido.get("id"),
        "tempExp": _formatar_iso(qr.get("expiration_date")),
        "gateway": "pagbank",
        # Extras, ignorados por quem não os usa:
        "QR_Code_BASE64": _link(qr, "QRCODE.BASE64"),
        "qr_code_id": qr.get("id", ""),
    }

    logger.info(
        "PIX criado com sucesso no PagBank. pedido %s (R$ %.2f, expira em %s)",
        retorno["id"], centavos / 100, retorno["tempExp"],
        extra={"componente": "pagbank", "pix_id": str(retorno["id"]),
               "valor": centavos / 100, "usuario": usuario},
    )
    return retorno


def createPIX(botPrice, cpf, usuario=None, gateway=None):
    """Cria a cobrança PIX roteando para o gateway ativo ('stripe' ou 'pagbank')."""
    gw = str(gateway or getGatewayAtivo()).strip().lower()
    if gw == "stripe":
        return pixCode_stripe.createPIX(botPrice, cpf, usuario=usuario)
    return createPIXPagBank(botPrice, cpf, usuario=usuario)


# ---------------------------------------------------------------------------
# Consulta
# ---------------------------------------------------------------------------
def _status_pedido(pedido, tolerancia_expiracao: int = 0):
    """Converte o estado do pedido para o vocabulário que o resto do sistema
    já usa ("pago", "cancelado", "pending").

    Prioriza sempre cobranças PAID antes de CANCELED/DECLINED para evitar
    falso cancelamento quando um pedido possui múltiplas tentativas.
    """
    cobrancas = pedido.get("charges") or []
    situacoes = [str(c.get("status", "")).upper() for c in cobrancas]
    if "PAID" in situacoes:
        return "pago"
    if any(s in ("CANCELED", "DECLINED") for s in situacoes):
        return "cancelado"

    qr_codes = pedido.get("qr_codes") or []
    if qr_codes and _expirou(qr_codes[0].get("expiration_date"), tolerancia_segundos=tolerancia_expiracao):
        return "cancelado"

    return "pending"


def getPaymentPixPagBank(ID, baixar_qrcode: bool = True, tolerancia_expiracao: int = 0):
    """Consulta o pedido no PagBank e devolve o formato padrão do UnBot."""
    if not _get_pagbank_token():
        logger.error("Consulta de PIX sem AUTH_TOKEN_PAGSEGURO configurado",
                     extra={"componente": "pagbank"})
        return "erro"

    pix_id = str(ID)
    try:
        with monitorar_dependencia("pagbank", "consultar_pedido", pix_id=pix_id):
            response = requests.get(f"{BASE_URL}/orders/{pix_id}", headers=_headers(), timeout=30)
    except requests.RequestException as erro:
        logger.exception(
            "PagBank: falha de rede ao consultar o pedido %s (%s): %s",
            pix_id, type(erro).__name__, erro,
            extra={"componente": "pagbank", "etapa": "consultar_pedido", "pix_id": pix_id},
        )
        return "erro"

    pedido = _resposta_pagbank(response, "consultar_pedido", pix_id=pix_id)
    if pedido is None:
        return "erro"

    qr_list = pedido.get("qr_codes") or []
    qr = qr_list[0] if qr_list else {}
    charges = pedido.get("charges") or []
    valor_centavos = (qr.get("amount") or {}).get("value")
    if valor_centavos is None and charges:
        valor_centavos = (charges[0].get("amount") or {}).get("value", 0)
    return {
        "total": (valor_centavos or 0) / 100,
        "status": _status_pedido(pedido, tolerancia_expiracao=tolerancia_expiracao),
        # base64 (e não URL): é o formato que o front-end já consome desde a
        # época da Appmax, em `data:image/png;base64,${pixQrCode}`.
        "pix_qrcode": _baixar_qrcode_base64(qr) if (baixar_qrcode and qr) else "",
        "pix_qrcode_url": _link(qr, "QRCODE.PNG") if qr else "",
        "pix_qrcode_base64_url": _link(qr, "QRCODE.BASE64") if qr else "",
        "qr_code_id": qr.get("id", "") if qr else "",
        "pix_emv": qr.get("text", "") if qr else "",
        "pix_expiration_date": _formatar_iso(qr.get("expiration_date")) if qr else "",
        "pix_creation_date": _formatar_iso(pedido.get("created_at")),
        "status_pagbank": [c.get("status") for c in charges],
        "reference_id": pedido.get("reference_id", ""),
        "gateway": "pagbank",
    }


def getPaymentPix(ID, baixar_qrcode: bool = True, tolerancia_expiracao: int = 0, gateway=None):
    """Consulta o pedido no gateway de origem (Stripe ou PagBank)."""
    gw = resolverGatewayPedido(ID, gateway=gateway)
    if gw == "stripe":
        return pixCode_stripe.getPaymentPix(
            ID,
            baixar_qrcode=baixar_qrcode,
            tolerancia_expiracao=tolerancia_expiracao,
        )
    return getPaymentPixPagBank(
        ID,
        baixar_qrcode=baixar_qrcode,
        tolerancia_expiracao=tolerancia_expiracao,
    )


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------
def verificarAutenticidade(corpo_bruto, token_recebido):
    """Confere o header x-authenticity-token (SHA256 do token + '-' + corpo).

    O PagBank documenta a validação por SHA256 mas não publica a fórmula com
    clareza, e há relatos de o header não vir no sandbox. Por isso esta
    checagem é defesa em profundidade, NÃO a autorização: quem decide se o
    pagamento existe é a consulta autenticada em GET /orders/{id}, feita em
    `confirmarPagamentoWebhook`. Assim, mesmo que alguém descubra a URL do
    webhook e mande um "PAID" forjado, nada é creditado.
    """
    token_pb = _get_pagbank_token()
    if not token_recebido or not token_pb:
        return False
    if isinstance(corpo_bruto, bytes):
        corpo_bruto = corpo_bruto.decode("utf-8", errors="replace")
    esperado = hashlib.sha256(f"{token_pb}-{corpo_bruto}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(esperado, str(token_recebido).strip())


def confirmarPagamentoWebhook(order_id, reference_id=None):
    """Confirma o pagamento (PIX ou Cartão) consultando a API (fonte da verdade) e ativa Premium.

    Idempotente: se o pedido já estiver 'pago'/'paid' no banco, não ativa novamente.
    Se o pedido tiver sido marcado como 'cancelado' localmente (ex.: corrida na
    expiração) mas a API oficial do PagBank confirmar PAID, ainda ativa o Premium.
    Também resolve pedidos de cartão que sofreram timeout antes de salvar o order_id,
    casando pelo `reference_id`.
    """
    if not order_id and not reference_id:
        logger.warning("Webhook do PagBank sem id de pedido nem reference_id", extra={"componente": "pagbank"})
        return False

    pedido = getPedidoPorOrderOuReferenceBD(order_id=order_id, reference_id=reference_id)
    if pedido is None:
        logger.warning(
            "Webhook do PagBank informou o pedido %s (ref=%s), que não está no banco",
            order_id, reference_id or "-", extra={"componente": "pagbank", "pix_id": str(order_id or reference_id)},
        )
        return False

    status_atual = str(pedido.get("status") or "").lower()
    if status_atual in ("pago", "paid"):
        logger.info(
            "Webhook do PagBank: pedido %s já estava com status '%s', nada a fazer",
            order_id or pedido.get("pixID"), status_atual,
            extra={"componente": "pagbank", "pix_id": str(order_id or pedido.get("pixID"))},
        )
        return False

    consulta_id = str(order_id or pedido.get("pixID") or "").strip()
    if order_id and not pedido.get("pixID"):
        vincularOrderIdPedidoBD(pedido["id"], order_id)

    if not consulta_id:
        logger.warning(
            "Webhook do PagBank para ref=%s sem order_id para consulta na API",
            reference_id, extra={"componente": "pagbank"},
        )
        return False

    dados = getPaymentPix(
        consulta_id,
        baixar_qrcode=False,
        tolerancia_expiracao=PIX_TOLERANCIA_EXPIRACAO_SEGUNDOS,
        gateway="pagbank",
    )
    if dados == "erro" or not isinstance(dados, dict):
        logger.error(
            "Não foi possível confirmar na API do PagBank o pedido %s avisado pelo webhook",
            consulta_id, extra={"componente": "pagbank", "pix_id": consulta_id},
        )
        return False

    if dados.get("status") == "pago":
        return bool(pedidoPago(pedido_id=pedido["id"], order_id=consulta_id, permitir_de_cancelado=True))

    if dados.get("status") == "cancelado" and status_atual == "pending":
        if cancelarPedidoAtomicamenteBD(pedido_id=pedido["id"], order_id=consulta_id):
            evento = "pagamento_cartao" if pedido.get("type") == "card" else "pagamento_pix"
            registrar_evento(evento, "expirado", pix_id=consulta_id)
        return False

    logger.info(
        "Webhook do PagBank para o pedido %s, mas a API ainda reporta '%s' (cobranças: %s)",
        consulta_id, dados.get("status"), dados.get("status_pagbank"),
        extra={"componente": "pagbank", "pix_id": consulta_id},
    )
    return False


def confirmarPagamentoWebhookStripe(evento: dict) -> bool:
    """Processa eventos já validados por assinatura HMAC do webhook da Stripe.

    - `payment_intent.succeeded`: ativa Premium atomicamente (inclusive se o
      pedido tiver sido marcado como cancelado por corrida na expiração).
    - `payment_intent.canceled` / `payment_intent.payment_failed`: cancela
      atomicamente se ainda `pending` e devolve eventual cupom reservado.
    """
    if not isinstance(evento, dict):
        return False

    tipo_evento = str(evento.get("type") or "")
    objeto = (evento.get("data") or {}).get("object") or {}
    pi_id = str(objeto.get("id") or "").strip()

    if not pi_id:
        logger.warning(
            "Webhook da Stripe (%s) sem PaymentIntent id",
            tipo_evento, extra={"componente": "stripe"},
        )
        return False

    pedido = getPedidoPorOrderOuReferenceBD(order_id=pi_id)
    if pedido is None:
        metadata = objeto.get("metadata") if isinstance(objeto.get("metadata"), dict) else {}
        produto = str(metadata.get("produto") or "").strip().lower()
        if produto != "unbot":
            logger.debug(
                "Webhook da Stripe (%s) ignorado: PaymentIntent %s pertence a outro projeto (produto=%r)",
                tipo_evento, pi_id, metadata.get("produto"),
                extra={"componente": "stripe", "pix_id": pi_id},
            )
            return False
        logger.warning(
            "Webhook da Stripe (%s) informou PaymentIntent %s do UnBot, que não está no banco",
            tipo_evento, pi_id, extra={"componente": "stripe", "pix_id": pi_id},
        )
        return False

    status_atual = str(pedido.get("status") or "").lower()

    if tipo_evento == "payment_intent.succeeded":
        if status_atual in ("pago", "paid"):
            logger.info(
                "Webhook da Stripe: PIX %s já estava com status '%s', nada a fazer",
                pi_id, status_atual, extra={"componente": "stripe", "pix_id": pi_id},
            )
            return False
        return bool(pedidoPago(pedido_id=pedido["id"], order_id=pi_id, permitir_de_cancelado=True))

    if tipo_evento in ("payment_intent.canceled", "payment_intent.payment_failed"):
        if status_atual != "pending":
            return False
        deve_cancelar = (
            tipo_evento == "payment_intent.canceled"
            or pixCode_stripe._traduzir_status(objeto) == "cancelado"
        )
        if deve_cancelar and cancelarPedidoAtomicamenteBD(pedido_id=pedido["id"], order_id=pi_id):
            registrar_evento("pagamento_pix", "expirado", pix_id=pi_id)
            logger.info(
                "Webhook da Stripe (%s): PIX %s cancelado/expirado",
                tipo_evento, pi_id, extra={"componente": "stripe", "pix_id": pi_id},
            )
            return True
        return False

    logger.debug(
        "Webhook da Stripe ignorado (tipo=%s, pi=%s)",
        tipo_evento, pi_id, extra={"componente": "stripe", "pix_id": pi_id},
    )
    return False


# ---------------------------------------------------------------------------
# Confirmação
# ---------------------------------------------------------------------------
def _confirmar_e_ativar(funcao, evento: str, identificador: str, *args, **kwargs) -> dict:
    """Ativa o Premium de um pedido já pago; se falhar, registra o evento que dispara o alerta "Pago e não creditado"."""
    try:
        resultado = funcao(*args, **kwargs)
    except Exception:
        registrar_evento(evento, "erro_ativacao_premium", pix_id=identificador)
        raise
    if resultado.get("motivo") == "usuario_inexistente":
        registrar_evento(evento, "erro_ativacao_premium", pix_id=identificador)
    return resultado


def registrarSePagoEmDuplicidade(resultado: dict, evento: str, identificador: str):
    """Avisa quando o aluno pagou de novo já sendo Premium por outro pagamento (caso de reembolso)."""
    if resultado.get("ok") and resultado.get("em_duplicidade"):
        registrar_evento(
            evento, "pago_em_duplicidade", nivel=logging.ERROR,
            usuario=resultado.get("user"), pix_id=identificador,
        )


def pedidoPago(pedido_id=None, order_id=None, reference_id=None, permitir_de_cancelado: bool = False):
    """Marca o pedido (PIX ou Cartão) como pago e ativa Premium na MESMA transação do SQLite."""
    identificador = str(order_id or reference_id or pedido_id or "")
    logger.info(
        "Processando confirmação do pedido %s", identificador,
        extra={"componente": "pagamento", "pix_id": identificador},
    )
    resultado = _confirmar_e_ativar(
        confirmarEAtivarPremiumPedidoBD, "pagamento_pedido", identificador,
        pedido_id=pedido_id,
        order_id=order_id,
        reference_id=reference_id,
        permitir_de_cancelado=permitir_de_cancelado,
    )
    if not resultado.get("ok"):
        motivo = resultado.get("motivo")
        if motivo == "nao_encontrado":
            registrar_evento("pagamento_pix", "pago_sem_pedido", pix_id=identificador)
        else:
            logger.info(
                "Pedido %s não ativado (motivo=%s)",
                identificador, motivo, extra={"componente": "pagamento", "pix_id": identificador},
            )
        return False

    user = resultado.get("user")
    evento = "pagamento_cartao" if resultado.get("type") == "card" else "pagamento_pix"
    registrar_evento(evento, "pago", usuario=user, pix_id=identificador)
    registrarSePagoEmDuplicidade(resultado, evento, identificador)
    return True


def pixPago(pix_id, permitir_de_cancelado: bool = False):
    """Marca o pedido PIX como pago e ativa Premium na MESMA transação atômica do SQLite."""
    logger.info(
        "Processando confirmação do pix %s", pix_id,
        extra={"componente": "pagamento", "pix_id": str(pix_id)},
    )
    resultado = _confirmar_e_ativar(
        confirmarEAtivarPremiumPixBD, "pagamento_pix", str(pix_id),
        pix_id,
        permitir_de_cancelado=permitir_de_cancelado,
    )
    if not resultado.get("ok"):
        motivo = resultado.get("motivo")
        if motivo == "nao_encontrado":
            registrar_evento("pagamento_pix", "pago_sem_pedido", pix_id=str(pix_id))
        else:
            logger.info(
                "PIX %s não ativado (motivo=%s)",
                pix_id, motivo, extra={"componente": "pagamento", "pix_id": str(pix_id)},
            )
        return False

    user = resultado.get("user")
    registrar_evento("pagamento_pix", "pago", usuario=user, pix_id=str(pix_id))
    registrarSePagoEmDuplicidade(resultado, "pagamento_pix", str(pix_id))
    return True


def VerifyPaymentPix():
    """Rede de segurança: varre os pedidos pendentes (PIX e Cartão com order_id) e confirma os pagos.

    Continua existindo mesmo com o webhook — se o webhook falhar ou o servidor
    estiver fora no momento do pagamento, ninguém fica sem receber.
    """
    logger.info("Verificando Pagamentos Pendentes (PIX/Cartão)", extra={"componente": "pagamento"})

    HORA_CHECAGEM_PIX.set_to_current_time()

    pedidos_pendentes = getPedidosPendentesComOrderIdBD()
    pendentes_inicio = len(pedidos_pendentes)
    ainda_pendentes = 0

    for pedido in pedidos_pendentes:
        order_id = pedido["pixID"]
        tipo = pedido["type"]
        gw = resolverGatewayPedido(order_id, gateway=pedido.get("gateway"))
        dados = getPaymentPix(
            order_id,
            baixar_qrcode=False,
            tolerancia_expiracao=PIX_TOLERANCIA_EXPIRACAO_SEGUNDOS,
            gateway=gw,
        )
        if dados == "erro" or not isinstance(dados, dict):
            logger.error(
                "Não foi possível consultar o status do pedido %s (%s/%s) — será tentado na próxima rodada",
                order_id, tipo, gw, extra={"componente": gw, "pix_id": str(order_id)},
            )
            ainda_pendentes += 1
            continue

        status = dados.get('status')
        if status == "pago":
            logger.info(
                "Pedido pago (%s/%s): %s (detalhe: %s)",
                tipo, gw, order_id, dados.get("status_stripe") or dados.get("status_pagbank"),
                extra={"componente": "pagamento", "pix_id": str(order_id)},
            )
            try:
                pedidoPago(pedido_id=pedido["id"], order_id=order_id)
            except Exception as erro:
                logger.exception(
                    "Falha ao ativar Premium do pedido pago %s (%s): %s", order_id, type(erro).__name__, erro,
                    extra={"componente": "pagamento", "pix_id": str(order_id)},
                )
                ainda_pendentes += 1
                continue
        elif status == "cancelado":
            logger.info(
                "Pedido %s (%s) cancelado/expirado", order_id, tipo,
                extra={"componente": "pagamento", "pix_id": str(order_id)},
            )
            cancelarPedidoAtomicamenteBD(pedido_id=pedido["id"], order_id=order_id)
        else:
            ainda_pendentes += 1

    PIX_PENDENTES.set(ainda_pendentes)
    logger.info(
        "Verificação de pedidos pendentes concluída: %s pendente(s) no início, %s ainda pendente(s)",
        pendentes_inicio, ainda_pendentes,
        extra={"componente": "pagamento", "pix_pendentes": ainda_pendentes},
    )


def checkPixTimeControl(minutos_limite: int) -> bool:
    """Executa VerifyPaymentPix se já tiver decorrido `minutos_limite`, com lock atômico no SQLite.

    Retorna True se este worker adquiriu o lock e executou a verificação, False caso contrário.
    """
    intervalo_segundos = max(0, float(minutos_limite) * 60.0)
    if not adquirir_execucao_job("pix", intervalo_segundos=intervalo_segundos):
        return False

    logger.info(
        "Iniciando verificação de pix pagos após %s minuto(s).", minutos_limite,
        extra={"componente": "pagamento"},
    )
    sucesso = False
    try:
        VerifyPaymentPix()
        sucesso = True
    except Exception as e:
        logger.exception(
            "Erro na funcao VerifyPaymentPix (%s): %s", type(e).__name__, e,
            extra={"componente": "pagamento"},
        )
    finally:
        try:
            ts = finalizar_execucao_job("pix", sucesso=sucesso)
            if sucesso:
                logger.debug(
                    "PixCode: Timestamp %s salvo em controle_jobs (SQLite).",
                    int(ts), extra={"componente": "pagamento"},
                )
        except Exception as e:
            logger.exception(
                "Não foi possível finalizar o registro do job 'pix' no SQLite: %s", e,
                extra={"componente": "pagamento"},
            )
    return True


def threadVerifyPaymentPix():
    # Breve pausa inicial para concluir o boot do servidor; a coordenação entre
    # múltiplos workers é garantida atomicamente via SQLite (controle_jobs).
    time.sleep(2)

    logger.info(
        "Thread de verificação de PIX iniciada (checagem a cada %s min)", MINUTOS_ENTRE_CHECAGENS_PIX,
        extra={"componente": "pagamento"},
    )

    while True:
        try:
            checkPixTimeControl(MINUTOS_ENTRE_CHECAGENS_PIX)
        except Exception as e:
            logger.exception(
                "Erro na thread de verificar pix (%s): %s", type(e).__name__, e,
                extra={"componente": "pagamento"},
            )
        time.sleep(60)
