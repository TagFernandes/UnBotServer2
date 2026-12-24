"""Adaptador de pagamentos PIX via Stripe.

Implementa criação, consulta (com download/conversão do QR Code PNG para base64,
compatível com o front-end atual) e verificação de assinatura do webhook da Stripe.

Este módulo NÃO controla threads, banco de dados nem regras de ativação Premium —
toda a orquestração e o roteamento entre Stripe e PagBank ficam em `pixCode.py`.
"""

import base64
import json
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
import stripe
from dotenv import load_dotenv

from telemetria import logger, monitorar_dependencia, registrar_evento

load_dotenv()

STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET")
_INITIAL_STRIPE_SECRET_KEY = STRIPE_SECRET_KEY
_INITIAL_STRIPE_WEBHOOK_SECRET = STRIPE_WEBHOOK_SECRET

# Stripe: entre 10 e 259200 segundos (3 dias). Padrão do UnBot é 1 hora.
EXPIRACAO_PIX_SEGUNDOS = int(os.getenv("PIX_EXPIRACAO_SEGUNDOS", 3600))

# Limites do PIX no Stripe (valores em centavos).
VALOR_MINIMO_CENTAVOS = 50
VALOR_MAXIMO_CENTAVOS = 300000  # R$ 3.000,00

FUSO = ZoneInfo("America/Sao_Paulo")


def get_secret_key() -> str:
    """Retorna a chave secreta/restrita da Stripe configurada no ambiente."""
    if STRIPE_SECRET_KEY != _INITIAL_STRIPE_SECRET_KEY:
        return (STRIPE_SECRET_KEY or "").strip()
    return (os.getenv("STRIPE_SECRET_KEY") or "").strip()


def get_webhook_secret() -> str:
    """Retorna o signing secret (whsec_...) do webhook da Stripe."""
    if STRIPE_WEBHOOK_SECRET != _INITIAL_STRIPE_WEBHOOK_SECRET:
        return (STRIPE_WEBHOOK_SECRET or "").strip()
    return (os.getenv("STRIPE_WEBHOOK_SECRET") or "").strip()


def stripe_configurado() -> bool:
    return bool(get_secret_key())


def stripe_webhook_configurado() -> bool:
    return bool(get_webhook_secret())


def _formatar(timestamp) -> str:
    """Unix -> 'AAAA-MM-DD HH:MM:SS' no fuso de São Paulo."""
    if not timestamp:
        return ""
    return datetime.fromtimestamp(int(timestamp), FUSO).strftime("%Y-%m-%d %H:%M:%S")


def _traduzir_status(intent: dict, tolerancia_expiracao: int = 0) -> str:
    """Converte o status do PaymentIntent para o vocabulário do UnBot
    ('pago', 'cancelado', 'pending')."""
    status = str(intent.get("status") or "").lower()

    if status == "succeeded":
        return "pago"
    if status == "canceled":
        return "cancelado"

    expira_em = (intent.get("next_action") or {}).get("pix_display_qr_code", {}).get("expires_at")
    if not expira_em:
        expira_em = ((intent.get("payment_method_options") or {}).get("pix") or {}).get("expires_at")

    # O PIX é confirmado já na criação: voltar a requires_payment_method sem QR Code é a
    # tentativa encerrada (expirada ou recusada), e não um PIX que ainda possa ser pago
    if status == "requires_payment_method" and not intent.get("next_action"):
        return "cancelado"

    if status in ("requires_payment_method", "requires_action") and expira_em:
        limite = int(expira_em) + max(0, int(tolerancia_expiracao))
        if limite < int(time.time()):
            return "cancelado"

    return "pending"


def _para_dict(objeto) -> dict:
    """Converte StripeObject em dict simples na fronteira com a API."""
    if isinstance(objeto, dict):
        return objeto
    try:
        return objeto.to_dict()
    except Exception:
        return json.loads(str(objeto))


def _dados_pix(intent: dict) -> dict:
    """Extrai o bloco pix_display_qr_code do PaymentIntent."""
    return (intent.get("next_action") or {}).get("pix_display_qr_code") or {}


def _baixar_qrcode_base64(url: str) -> str:
    """Baixa o PNG do QR Code da Stripe e devolve em base64 padrão.

    O front-end renderiza `data:image/png;base64,${pixQrCode}`. Se o download
    falhar, devolve string vazia para que o código copia-e-cola siga operando.
    """
    if not url:
        return ""

    try:
        with monitorar_dependencia("stripe", "baixar_qrcode"):
            r = requests.get(url, timeout=15)
    except requests.RequestException as erro:
        logger.warning(
            "Stripe: não foi possível baixar o PNG do QR Code (%s): %s — copia-e-cola continua funcionando",
            type(erro).__name__, erro,
            extra={"componente": "stripe", "etapa": "baixar_qrcode"},
        )
        return ""

    if not (200 <= r.status_code < 300) or not r.content:
        logger.warning(
            "Stripe devolveu HTTP %s ao baixar o PNG do QR Code — copia-e-cola continua funcionando",
            r.status_code,
            extra={"componente": "stripe", "etapa": "baixar_qrcode"},
        )
        return ""

    if r.content[:8] != b"\x89PNG\r\n\x1a\n":
        logger.error(
            "QR Code da Stripe não é um PNG válido (primeiros bytes: %r)",
            r.content[:8],
            extra={"componente": "stripe", "etapa": "baixar_qrcode"},
        )
        return ""

    return base64.b64encode(r.content).decode("ascii")


# ---------------------------------------------------------------------------
# Geração
# ---------------------------------------------------------------------------
def createPIX(botPrice, cpf, usuario=None):
    """Cria a cobrança PIX via Stripe PaymentIntent. Retorna dict ou 'erro'."""
    chave = get_secret_key()
    if not chave:
        logger.critical(
            "Tentativa de gerar PIX na Stripe sem STRIPE_SECRET_KEY configurada",
            extra={"componente": "stripe", "usuario": usuario},
        )
        return "erro"

    centavos = int(round(float(botPrice) * 100))
    if not (VALOR_MINIMO_CENTAVOS <= centavos <= VALOR_MAXIMO_CENTAVOS):
        logger.error(
            "Valor de R$ %.2f fora dos limites do PIX na Stripe (mínimo R$ %.2f, máximo R$ %.2f)",
            centavos / 100, VALOR_MINIMO_CENTAVOS / 100, VALOR_MAXIMO_CENTAVOS / 100,
            extra={"componente": "stripe", "valor": centavos / 100, "usuario": usuario},
        )
        registrar_evento("pagamento_pix", "valor_invalido", valor=centavos / 100)
        return "erro"

    documento = "".join(filter(str.isdigit, str(cpf or "")))
    detalhes = {"name": f"Aluno {usuario}" if usuario else "Aluno UnBot"}
    detalhes["email"] = f"{usuario}@aluno.unb.br" if usuario else "contato@unbot.com.br"

    try:
        with monitorar_dependencia("stripe", "criar_pix", usuario=usuario, valor=centavos / 100):
            intent = stripe.PaymentIntent.create(
                amount=centavos,
                currency="brl",
                # A API 2026-09-30.endive removeu payment_method_types: os métodos vêm do
                # painel da Stripe, onde o PIX precisa estar ativo. Quem fixa o PIX aqui é
                # payment_method_data; "never" dispensa return_url na confirmação pelo servidor.
                automatic_payment_methods={"enabled": True, "allow_redirects": "never"},
                payment_method_data={"type": "pix", "billing_details": detalhes},
                payment_method_options={"pix": {"expires_after_seconds": EXPIRACAO_PIX_SEGUNDOS}},
                confirm=True,
                description="Acesso Premium UnBot",
                metadata={
                    "produto": "UnBot",
                    "matricula": str(usuario or ""),
                    "cpf": documento,
                },
                api_key=chave,
            )
    except stripe.StripeError as erro:
        logger.exception(
            "Stripe recusou a criação do PIX (%s): %s | code=%s",
            type(erro).__name__, getattr(erro, "user_message", None) or erro,
            getattr(erro, "code", None),
            extra={
                "componente": "stripe",
                "etapa": "criar_pix",
                "usuario": usuario,
                "stripe_code": str(getattr(erro, "code", "")),
            },
        )
        return "erro"
    except Exception as erro:
        logger.exception(
            "Falha inesperada ao criar o PIX na Stripe (%s): %s",
            type(erro).__name__, erro,
            extra={"componente": "stripe", "etapa": "criar_pix", "usuario": usuario},
        )
        return "erro"

    intent = _para_dict(intent)
    dados = _dados_pix(intent)
    if not dados.get("data"):
        logger.error(
            "Stripe criou o PaymentIntent %s (status=%s) mas não devolveu o código PIX. next_action=%s",
            intent.get("id"), intent.get("status"),
            json.dumps(intent.get("next_action"), default=str)[:400],
            extra={"componente": "stripe", "etapa": "criar_pix", "pix_id": str(intent.get("id"))},
        )
        return "erro"

    retorno = {
        "QR_Code": dados.get("image_url_png", ""),
        "Pix_Code": dados.get("data", ""),
        "id": intent.get("id"),
        "tempExp": _formatar(dados.get("expires_at")),
        "gateway": "stripe",
        # Extras opcionais da Stripe
        "QR_Code_SVG": dados.get("image_url_svg", ""),
        "instrucoes": dados.get("hosted_instructions_url", ""),
    }

    logger.info(
        "PIX criado com sucesso na Stripe. id %s (R$ %.2f, expira em %s)",
        retorno["id"], centavos / 100, retorno["tempExp"],
        extra={
            "componente": "stripe",
            "pix_id": str(retorno["id"]),
            "valor": centavos / 100,
            "usuario": usuario,
        },
    )
    return retorno


# ---------------------------------------------------------------------------
# Consulta
# ---------------------------------------------------------------------------
def getPaymentPix(ID, baixar_qrcode: bool = True, tolerancia_expiracao: int = 0):
    """Consulta o PaymentIntent na Stripe e devolve o formato padrão do UnBot."""
    chave = get_secret_key()
    if not chave:
        logger.error(
            "Consulta de PIX na Stripe sem STRIPE_SECRET_KEY configurada",
            extra={"componente": "stripe"},
        )
        return "erro"

    pix_id = str(ID)
    try:
        with monitorar_dependencia("stripe", "consultar_pix", pix_id=pix_id):
            intent = stripe.PaymentIntent.retrieve(pix_id, api_key=chave)
    except stripe.InvalidRequestError as erro:
        logger.error(
            "PaymentIntent %s não encontrado na Stripe: %s",
            pix_id, erro,
            extra={"componente": "stripe", "etapa": "consultar_pix", "pix_id": pix_id},
        )
        return "erro"
    except stripe.StripeError as erro:
        logger.exception(
            "Stripe falhou ao consultar o PIX %s (%s): %s",
            pix_id, type(erro).__name__, erro,
            extra={"componente": "stripe", "etapa": "consultar_pix", "pix_id": pix_id},
        )
        return "erro"
    except Exception as erro:
        logger.exception(
            "Falha inesperada ao consultar o PIX %s na Stripe (%s): %s",
            pix_id, type(erro).__name__, erro,
            extra={"componente": "stripe", "etapa": "consultar_pix", "pix_id": pix_id},
        )
        return "erro"

    intent = _para_dict(intent)
    dados = _dados_pix(intent)
    url_png = dados.get("image_url_png", "")

    return {
        "total": (intent.get("amount") or 0) / 100,
        "status": _traduzir_status(intent, tolerancia_expiracao=tolerancia_expiracao),
        "pix_qrcode": _baixar_qrcode_base64(url_png) if (baixar_qrcode and url_png) else "",
        "pix_qrcode_url": url_png,
        "pix_qrcode_base64_url": "",
        "qr_code_id": "",
        "pix_emv": dados.get("data", ""),
        "pix_expiration_date": _formatar(dados.get("expires_at")),
        "pix_creation_date": _formatar(intent.get("created")),
        "status_stripe": intent.get("status"),
        "gateway": "stripe",
    }


# ---------------------------------------------------------------------------
# Cancelamento
# ---------------------------------------------------------------------------
def cancelarPIX(ID) -> str:
    """Cancela na Stripe um PIX ainda não pago, para que o QR Code não possa mais ser pago.

    Retorna 'cancelado', 'pago' (não há mais o que cancelar) ou 'erro' quando a Stripe não
    confirmou nenhum dos dois: nesse caso o PIX pode continuar válido.
    """
    chave = get_secret_key()
    pix_id = str(ID)
    if not chave:
        logger.error(
            "Cancelamento de PIX na Stripe sem STRIPE_SECRET_KEY configurada",
            extra={"componente": "stripe", "pix_id": pix_id},
        )
        return "erro"

    try:
        with monitorar_dependencia("stripe", "cancelar_pix", pix_id=pix_id):
            intent = _para_dict(stripe.PaymentIntent.cancel(pix_id, api_key=chave))
    except Exception as erro:
        # Já pago, já cancelado ou falha de rede: quem decide é o estado atual do PaymentIntent
        logger.warning(
            "Stripe não cancelou o PIX %s (%s): %s — consultando o estado atual",
            pix_id, type(erro).__name__, erro,
            extra={"componente": "stripe", "etapa": "cancelar_pix", "pix_id": pix_id},
        )
        consulta = getPaymentPix(pix_id, baixar_qrcode=False)
        intent = {"status": consulta.get("status_stripe")} if isinstance(consulta, dict) else {}

    return {"succeeded": "pago", "canceled": "cancelado"}.get(intent.get("status"), "erro")


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------
def construirEventoWebhook(corpo_bruto: bytes, sig_header: str) -> dict:
    """Valida a assinatura HMAC do webhook da Stripe e retorna o evento como dict.

    Levanta:
      - RuntimeError se STRIPE_WEBHOOK_SECRET não estiver configurada.
      - ValueError / stripe.SignatureVerificationError se payload ou assinatura forem inválidos.
    """
    secret = get_webhook_secret()
    if not secret:
        raise RuntimeError("STRIPE_WEBHOOK_SECRET não configurada no .env")
    if not sig_header:
        raise ValueError("Header Stripe-Signature ausente")

    evento = stripe.Webhook.construct_event(corpo_bruto, sig_header, secret)
    return _para_dict(evento)
