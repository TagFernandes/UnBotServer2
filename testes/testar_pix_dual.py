import base64
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TEST_TMP_DIR = tempfile.mkdtemp(prefix="unbot_test_pix_dual_")
_TEST_SQLITE_PATH = os.path.join(_TEST_TMP_DIR, "test_unbot.db")
_TEST_CONFIG_PATH = os.path.join(_TEST_TMP_DIR, "config.txt")
shutil.copy2(os.path.join(ROOT, "config.txt"), _TEST_CONFIG_PATH)

os.environ["LOKI_ENABLED"] = "false"
os.environ["OTEL_ENABLED"] = "false"
os.environ["LOG_LEVEL"] = "ERROR"
os.environ["DESATIVAR_THREAD_OFERTA"] = "1"
os.environ["SQLITE_PATH"] = _TEST_SQLITE_PATH
os.environ["JWT_SECRET_KEY"] = "segredo-teste-pix-dual-1234567890"
os.environ["ADMIN_USER"] = "admin"
os.environ["ADMIN_PASSWORD"] = "senha-admin-teste"
os.environ["AUTH_TOKEN_PAGSEGURO"] = "token-pagbank-teste"
os.environ["STRIPE_SECRET_KEY"] = "rk_test_chave_stripe_teste"
os.environ["STRIPE_WEBHOOK_SECRET"] = "whsec_teste_assinatura"
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_CLIENT_EMAIL", "test@test-project.iam.gserviceaccount.com")
os.environ.setdefault("FIREBASE_PRIVATE_KEY", "-----BEGIN PRIVATE KEY-----\\nTEST\\n-----END PRIVATE KEY-----\\n")
os.environ.setdefault("PROMETHEUS_MULTIPROC_DIR", os.path.join(_TEST_TMP_DIR, "prom"))
os.makedirs(os.environ["PROMETHEUS_MULTIPROC_DIR"], exist_ok=True)


class FakeSnapshot:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = None if data is None else dict(data)
        self.exists = data is not None

    def to_dict(self):
        return None if self._data is None else dict(self._data)


class FakeDocRef:
    def __init__(self, store, doc_id):
        self._store = store
        self._id = str(doc_id)

    def get(self):
        return FakeSnapshot(self._id, self._store.get(self._id))

    def set(self, data):
        self._store[self._id] = dict(data)

    def create(self, data):
        self._store[self._id] = dict(data)

    def update(self, data):
        self._store.setdefault(self._id, {}).update(data)

    def delete(self):
        self._store.pop(self._id, None)


class FakeCollection:
    def __init__(self, store):
        self._store = store

    def document(self, doc_id):
        return FakeDocRef(self._store, doc_id)

    def limit(self, n):
        return self

    def stream(self):
        return iter([])


class FakeFirestore:
    def __init__(self):
        self._cols = {"alunos": {}, "xpaths": {}}

    def collection(self, name):
        return FakeCollection(self._cols.setdefault(name, {}))


_fake_db = FakeFirestore()

with patch("firebase_admin.credentials.Certificate", return_value=MagicMock()), \
     patch("firebase_admin.initialize_app", return_value=MagicMock()), \
     patch("firebase_admin.firestore.client", return_value=_fake_db), \
     patch("threading.Thread"):
    import config
    config.ARQUIVO_CONFIG = _TEST_CONFIG_PATH
    config._invalidar_cache_config()

    import bd
    import pixCode
    import pixCode_stripe
    import app as app_module

from flask_jwt_extended import create_access_token


PNG_VALIDO = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDRfake_png_bytes"


class TestPixDualGateway(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_TEST_TMP_DIR, ignore_errors=True)

    def setUp(self):
        shutil.copy2(os.path.join(ROOT, "config.txt"), _TEST_CONFIG_PATH)
        config.ARQUIVO_CONFIG = _TEST_CONFIG_PATH
        config._invalidar_cache_config()

        _fake_db._cols["alunos"].clear()
        with sqlite3.connect(_TEST_SQLITE_PATH) as conn:
            conn.execute("DELETE FROM pedidos")
            conn.execute("DELETE FROM saldos")
            conn.execute("DELETE FROM cupons")
            conn.execute("DELETE FROM tasks")
            conn.execute("DELETE FROM rate_limits")
            conn.execute("DELETE FROM controle_jobs")

        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()

        # Cria dois alunos de teste
        for mat in ("211000001", "211000002"):
            _fake_db._cols["alunos"][mat] = {
                "matricula": mat,
                "senha": bd.criptografar("123456"),
                "cpf": "12345678909",
                "nascimento": "01012000",
            }
            bd.getSaldoUserBD(mat)

    def _token_aluno(self, matricula="211000001"):
        with app_module.app.app_context():
            return create_access_token(identity=matricula)

    def _token_admin(self):
        with app_module.app.app_context():
            return create_access_token(
                identity="admin:admin",
                additional_claims={"role": "admin", "user": "admin"},
            )

    def test_migracao_coluna_gateway_idempotente(self):
        legacy_db = os.path.join(_TEST_TMP_DIR, "legacy_migracao.db")
        if os.path.exists(legacy_db):
            os.remove(legacy_db)

        conn = sqlite3.connect(legacy_db)
        conn.executescript(
            """
            CREATE TABLE pedidos (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                user TEXT NOT NULL,
                value REAL NOT NULL,
                pixID TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                numBots TEXT NOT NULL DEFAULT '0',
                cupom TEXT NOT NULL DEFAULT '',
                reference_id TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO pedidos VALUES ('p1', 'pix', '211000001', 9.9, 'pi_123456', 'pending', 'premium', '', '');
            INSERT INTO pedidos VALUES ('p2', 'pix', '211000001', 9.9, 'ORDE_999', 'pago', 'premium', '', '');
            INSERT INTO pedidos VALUES ('p3', 'card', '211000002', 9.9, '', 'paid', 'premium', '', 'ref-card');
            INSERT INTO pedidos VALUES ('p4', 'pix', '211000002', 0.0, '', 'pago', 'premium', 'FREE100', '');
            """
        )
        conn.close()

        original_path = bd.SQLITE_PATH
        try:
            bd.init_sqlite(legacy_db)
            bd.init_sqlite(legacy_db)  # segunda chamada deve ser idempotente

            conn = sqlite3.connect(legacy_db)
            conn.row_factory = sqlite3.Row
            rows = {r["id"]: r["gateway"] for r in conn.execute("SELECT id, gateway FROM pedidos").fetchall()}
            conn.close()
        finally:
            bd.SQLITE_PATH = original_path

        self.assertEqual(rows["p1"], "stripe")
        self.assertEqual(rows["p2"], "pagbank")
        self.assertEqual(rows["p3"], "pagbank")
        self.assertEqual(rows["p4"], "")

    def test_create_pix_stripe_e_qrcode_base64(self):
        config.salvar_config({"PIX_GATEWAY": "STRIPE"})
        futuro = int(time.time()) + 3600

        fake_intent = {
            "id": "pi_stripe_001",
            "amount": 990,
            "created": int(time.time()),
            "status": "requires_action",
            "next_action": {
                "pix_display_qr_code": {
                    "data": "00020126580014BR.GOV.BCB.PIX0136stripe-emv",
                    "image_url_png": "https://payments.stripe.com/pix/qr.png",
                    "image_url_svg": "https://payments.stripe.com/pix/qr.svg",
                    "hosted_instructions_url": "https://payments.stripe.com/pix/instructions",
                    "expires_at": futuro,
                }
            },
        }

        fake_png_resp = MagicMock(status_code=200, content=PNG_VALIDO)
        token = self._token_aluno("211000001")

        with patch("pixCode_stripe.stripe.PaymentIntent.create", return_value=fake_intent) as mock_create, \
             patch("pixCode_stripe.stripe.PaymentIntent.retrieve", return_value=fake_intent), \
             patch("pixCode_stripe.requests.get", return_value=fake_png_resp), \
             patch.object(pixCode, "checkPixTimeControl", return_value=False):

            r_create = self.client.post(
                "/PixPaymentController",
                headers={"Authorization": f"Bearer {token}"},
                json={"quantity": 1, "totalPrice": 9.9, "cpf": "12345678909"},
            )
            self.assertEqual(r_create.status_code, 200, r_create.get_data(as_text=True))
            body = r_create.get_json()
            self.assertEqual(body["id"], "pi_stripe_001")
            self.assertEqual(body["gateway"], "stripe")

            # Confere e-mail corrigido (@aluno.unb.br)
            kwargs = mock_create.call_args.kwargs
            self.assertEqual(kwargs["payment_method_data"]["billing_details"]["email"], "211000001@aluno.unb.br")

            # A API da Stripe (2026-09-30.endive em diante) recusa payment_method_types
            self.assertNotIn("payment_method_types", kwargs)
            self.assertEqual(
                kwargs["automatic_payment_methods"],
                {"enabled": True, "allow_redirects": "never"},
            )
            self.assertEqual(kwargs["payment_method_data"]["type"], "pix")
            self.assertTrue(kwargs["confirm"])

            # Confere coluna gateway salva no SQLite
            pedido = bd.getPedidoPixPorIdBD("pi_stripe_001")
            self.assertIsNotNone(pedido)
            self.assertEqual(pedido["gateway"], "stripe")

            # Confere /PixGetData devolvendo QR Code em base64 compatível com o front
            r_get = self.client.post(
                "/PixGetData",
                headers={"Authorization": f"Bearer {token}"},
                json={"id": "pi_stripe_001"},
            )
            self.assertEqual(r_get.status_code, 200, r_get.get_data(as_text=True))
            dados_front = r_get.get_json()
            self.assertEqual(dados_front["status"], "pendente")
            self.assertEqual(dados_front["pixCode"], "00020126580014BR.GOV.BCB.PIX0136stripe-emv")
            self.assertEqual(base64.b64decode(dados_front["pixQrCode"]), PNG_VALIDO)

    def test_troca_gateway_no_admin_mantem_pedidos_em_voo_roteados(self):
        admin_headers = {"Authorization": f"Bearer {self._token_admin()}"}
        token_u1 = self._token_aluno("211000001")
        token_u2 = self._token_aluno("211000002")

        # 1. Ativa STRIPE pelo admin
        r_sw1 = self.client.put(
            "/admin/api/config",
            headers=admin_headers,
            json={"valores": {"PIX_GATEWAY": "STRIPE"}},
        )
        self.assertEqual(r_sw1.status_code, 200, r_sw1.get_data(as_text=True))

        # 2. Cria PIX #1 na Stripe
        fake_stripe_pix = {
            "QR_Code": "https://stripe.test/qr.png",
            "Pix_Code": "EMV_STRIPE_1",
            "id": "pi_inflight_1",
            "tempExp": "2099-01-01 00:00:00",
            "gateway": "stripe",
        }
        with patch("pixCode_stripe.createPIX", return_value=fake_stripe_pix) as mock_st_create:
            r1 = self.client.post(
                "/PixPaymentController",
                headers={"Authorization": f"Bearer {token_u1}"},
                json={"quantity": 1, "totalPrice": 9.9, "cpf": "12345678909"},
            )
            self.assertEqual(r1.status_code, 200)
            mock_st_create.assert_called_once()

        # 3. Alterna para PAGBANK (fallback) pelo admin
        r_sw2 = self.client.put(
            "/admin/api/config",
            headers=admin_headers,
            json={"valores": {"PIX_GATEWAY": "PAGBANK"}},
        )
        self.assertEqual(r_sw2.status_code, 200)

        # 4. Cria PIX #2 no PagBank
        fake_pb_pix = {
            "QR_Code": "https://pagbank.test/qr.png",
            "Pix_Code": "EMV_PAGBANK_2",
            "id": "ORDE_inflight_2",
            "tempExp": "2099-01-01 00:00:00",
            "gateway": "pagbank",
        }
        with patch.object(pixCode, "createPIXPagBank", return_value=fake_pb_pix) as mock_pb_create:
            r2 = self.client.post(
                "/PixPaymentController",
                headers={"Authorization": f"Bearer {token_u2}"},
                json={"quantity": 1, "totalPrice": 9.9, "cpf": "12345678909"},
            )
            self.assertEqual(r2.status_code, 200)
            mock_pb_create.assert_called_once()

        # 5. Varredura VerifyPaymentPix deve consultar cada pedido no SEU gateway de origem
        with patch("pixCode_stripe.getPaymentPix", return_value={"status": "pago", "status_stripe": "succeeded", "gateway": "stripe"}) as mock_st_get, \
             patch.object(pixCode, "getPaymentPixPagBank", return_value={"status": "pago", "status_pagbank": ["PAID"], "gateway": "pagbank"}) as mock_pb_get:
            pixCode.VerifyPaymentPix()

            mock_st_get.assert_called_once()
            self.assertEqual(mock_st_get.call_args.args[0], "pi_inflight_1")
            mock_pb_get.assert_called_once()
            self.assertEqual(mock_pb_get.call_args.args[0], "ORDE_inflight_2")

        self.assertTrue(bd.getSaldoUserBD("211000001")["premium"])
        self.assertTrue(bd.getSaldoUserBD("211000002")["premium"])

    def test_webhook_stripe_assinatura_pagamento_idempotencia_e_cancelamento(self):
        # Mesmo com gateway ativo em PAGBANK, /webhook/stripe deve continuar operando
        config.salvar_config({"PIX_GATEWAY": "PAGBANK"})

        bd.adicionarPedidoBD(
            "pix", "211000001", 9.9, status="pending",
            pixID="pi_wh_pago", numBots="premium", gateway="stripe",
        )

        # Sem STRIPE_WEBHOOK_SECRET -> 503
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": ""}):
            r_503 = self.client.post("/webhook/stripe", data=b"{}", headers={"Stripe-Signature": "t=1,v1=abc"})
            self.assertEqual(r_503.status_code, 503)

        # Assinatura inválida -> 400
        r_400 = self.client.post("/webhook/stripe", data=b"{}", headers={"Stripe-Signature": "invalida"})
        self.assertEqual(r_400.status_code, 400)

        # Evento válido payment_intent.succeeded -> ativa Premium
        evento_pago = {
            "type": "payment_intent.succeeded",
            "data": {"object": {"id": "pi_wh_pago", "status": "succeeded"}},
        }
        with patch("pixCode_stripe.construirEventoWebhook", return_value=evento_pago):
            r_ok = self.client.post("/webhook/stripe", data=b"{}", headers={"Stripe-Signature": "ok"})
            self.assertEqual(r_ok.status_code, 200)
            self.assertTrue(bd.getSaldoUserBD("211000001")["premium"])
            self.assertEqual(bd.getPedidoPixPorIdBD("pi_wh_pago")["status"], "pago")

            # Reenvio duplicado -> idempotente (200)
            r_dup = self.client.post("/webhook/stripe", data=b"{}", headers={"Stripe-Signature": "ok"})
            self.assertEqual(r_dup.status_code, 200)

        # Evento payment_intent.canceled -> cancela e devolve cupom reservado
        bd.admin_criar_cupom("UNB10", 10, 5)
        self.assertTrue(bd.consumirCupomAtomicamenteBD("UNB10"))
        bd.adicionarPedidoBD(
            "pix", "211000002", 8.91, status="pending",
            pixID="pi_wh_cancel", numBots="premium", cupom="UNB10", gateway="stripe",
        )
        evento_cancel = {
            "type": "payment_intent.canceled",
            "data": {"object": {"id": "pi_wh_cancel", "status": "canceled"}},
        }
        with patch("pixCode_stripe.construirEventoWebhook", return_value=evento_cancel):
            r_can = self.client.post("/webhook/stripe", data=b"{}", headers={"Stripe-Signature": "ok"})
            self.assertEqual(r_can.status_code, 200)

        self.assertEqual(bd.getPedidoPixPorIdBD("pi_wh_cancel")["status"], "cancelado")
        cupons = {c["codigo"]: c["quantidade"] for c in bd.admin_listar_cupons()}
        self.assertEqual(cupons["UNB10"], 5)

        # Evento de outro projeto na mesma conta Stripe -> ignorado silenciosamente (sem WARNING) e retorna 200
        evento_outro_projeto = {
            "type": "payment_intent.succeeded",
            "data": {"object": {"id": "pi_outro_projeto_999", "status": "succeeded", "metadata": {"produto": "OutroApp"}}},
        }
        with patch("pixCode_stripe.construirEventoWebhook", return_value=evento_outro_projeto), \
             patch.object(pixCode.logger, "warning") as mock_warn:
            r_outro = self.client.post("/webhook/stripe", data=b"{}", headers={"Stripe-Signature": "ok"})
            self.assertEqual(r_outro.status_code, 200)
            mock_warn.assert_not_called()

    def test_admin_trava_credenciais_dashboard_e_consulta_gateway(self):
        admin_headers = {"Authorization": f"Bearer {self._token_admin()}"}

        # Bloqueia ativar STRIPE sem STRIPE_SECRET_KEY
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            r_fail = self.client.put(
                "/admin/api/config",
                headers=admin_headers,
                json={"valores": {"PIX_GATEWAY": "STRIPE"}},
            )
            self.assertEqual(r_fail.status_code, 400)

        # Bloqueia ativar PAGBANK sem AUTH_TOKEN_PAGSEGURO
        with patch.dict(os.environ, {"AUTH_TOKEN_PAGSEGURO": ""}):
            r_fail_pb = self.client.put(
                "/admin/api/config",
                headers=admin_headers,
                json={"valores": {"PIX_GATEWAY": "PAGBANK"}},
            )
            self.assertEqual(r_fail_pb.status_code, 400)

        # Permite STRIPE sem webhook secret, mas retorna aviso
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "rk_test_ok", "STRIPE_WEBHOOK_SECRET": ""}):
            r_warn = self.client.put(
                "/admin/api/config",
                headers=admin_headers,
                json={"valores": {"PIX_GATEWAY": "STRIPE"}},
            )
            self.assertEqual(r_warn.status_code, 200)
            self.assertIn("aviso", r_warn.get_json())

        # Dashboard traz saúde de ambos e pix_gateway ativo
        r_dash = self.client.get("/admin/api/dashboard", headers=admin_headers)
        self.assertEqual(r_dash.status_code, 200)
        dash = r_dash.get_json()
        self.assertEqual(dash["config_resumo"]["pix_gateway"], "STRIPE")
        self.assertEqual(dash["saude"]["stripe_key"], "ok")
        self.assertEqual(dash["saude"]["stripe_webhook"], "ok")
        self.assertEqual(dash["saude"]["pagbank_token"], "ok")

        # Filtro de pedidos por gateway + consulta manual roteada à Stripe
        bd.adicionarPedidoBD("pix", "211000001", 9.9, status="pending", pixID="pi_admin_1", gateway="stripe")
        bd.adicionarPedidoBD("pix", "211000002", 9.9, status="pending", pixID="ORDE_admin_2", gateway="pagbank")

        r_list = self.client.get("/admin/api/pedidos?gateway=stripe", headers=admin_headers)
        self.assertEqual(r_list.status_code, 200)
        itens = r_list.get_json()["itens"]
        self.assertEqual(len(itens), 1)
        self.assertEqual(itens[0]["pixID"], "pi_admin_1")
        self.assertEqual(itens[0]["gateway"], "stripe")

        with patch("pixCode_stripe.getPaymentPix", return_value={"status": "pending", "total": 9.9, "gateway": "stripe"}) as mock_st:
            r_cons = self.client.post("/admin/api/pedidos/pi_admin_1/consultar-gateway", headers=admin_headers)
            self.assertEqual(r_cons.status_code, 200)
            payload = r_cons.get_json()
            self.assertEqual(payload["gateway"], "stripe")
            self.assertEqual(payload["dados"]["status"], "pending")
            mock_st.assert_called_once()


    # --- Proteção contra pagamento em dobro -------------------------------

    def _pedir_pix(self, matricula="211000001", preco=9.9, **extra):
        return self.client.post(
            "/PixPaymentController",
            headers={"Authorization": f"Bearer {self._token_aluno(matricula)}"},
            json={"quantity": 1, "totalPrice": preco, "cpf": "12345678909", **extra},
        )

    def _pagar_cartao(self, matricula="211000001"):
        return self.client.post(
            "/CardPaymentController",
            headers={"Authorization": f"Bearer {self._token_aluno(matricula)}"},
            json={
                "quantity": 1, "totalPrice": 9.9, "encryptedCard": "ENC",
                "cardHolder": "Aluno", "cpf": "12345678909",
            },
        )

    def _pix_aberto(self, pix_id="pi_antigo", cupom="", valor=9.9):
        bd.adicionarPedidoBD(
            "pix", "211000001", valor, status="pending", pixID=pix_id, numBots="premium", cupom=cupom, gateway="stripe",
        )

    def _status(self, pix_id):
        return bd.getPedidoPixPorIdBD(pix_id)["status"]

    def _stripe(self, cancelar=None, situacao="requires_action"):
        """Stripe simulada: `cancelar` é o retorno ou a exceção de cancel; `situacao`, o status consultado."""
        opcoes = {"side_effect": cancelar} if isinstance(cancelar, Exception) else {"return_value": cancelar}
        return (
            patch("pixCode_stripe.stripe.PaymentIntent.cancel", **opcoes),
            patch("pixCode_stripe.stripe.PaymentIntent.retrieve", return_value={"status": situacao}),
        )

    NOVO_PIX = {"id": "pi_novo", "Pix_Code": "EMV_NOVO", "QR_Code": "", "tempExp": "", "gateway": "stripe"}
    CARTAO_PAGO = MagicMock(status_code=201, json=lambda: {"id": "ORDE_CARTAO", "charges": [{"status": "PAID"}]})

    def test_pix_com_outro_cupom_cancela_o_antigo_na_stripe_antes_de_gerar(self):
        bd.admin_criar_cupom("VELHO", 50, 0)
        bd.admin_criar_cupom("NOVO90", 90, 1)
        self._pix_aberto(cupom="VELHO", valor=4.95)
        ordem = []
        cancel, retrieve = self._stripe()
        with cancel as m_cancel, retrieve, patch.object(pixCode, "createPIX") as m_create:
            m_cancel.side_effect = lambda *a, **k: ordem.append("cancelar") or {"status": "canceled"}
            m_create.side_effect = lambda *a, **k: ordem.append("criar") or dict(self.NOVO_PIX)
            r = self._pedir_pix(preco=0.99, coupon="NOVO90")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(ordem, ["cancelar", "criar"])
        self.assertEqual((self._status("pi_antigo"), self._status("pi_novo")), ("cancelado", "pending"))

        # O webhook do cancelamento chega depois e não devolve o cupom outra vez
        pixCode.confirmarPagamentoWebhookStripe(
            {"type": "payment_intent.canceled", "data": {"object": {"id": "pi_antigo", "status": "canceled"}}}
        )
        cupons = {c["codigo"]: c["quantidade"] for c in bd.admin_listar_cupons()}
        self.assertEqual(cupons, {"VELHO": 1, "NOVO90": 0})

    def test_pix_antigo_pago_na_hora_da_troca_ativa_e_nao_gera_outro(self):
        bd.admin_criar_cupom("NOVO90", 90, 1)
        self._pix_aberto()
        consultas = [{"status": "requires_action"}, {"status": "succeeded"}]
        with patch("pixCode_stripe.stripe.PaymentIntent.cancel", side_effect=RuntimeError("já pago")), \
             patch("pixCode_stripe.stripe.PaymentIntent.retrieve", side_effect=consultas), \
             patch.object(pixCode, "createPIX") as m_create:
            r = self._pedir_pix(preco=0.99, coupon="NOVO90")
            m_create.assert_not_called()
        self.assertEqual(r.status_code, 400)
        self.assertTrue(bd.getSaldoUserBD("211000001")["premium"])
        self.assertEqual(self._status("pi_antigo"), "pago")

    def test_sem_confirmacao_da_stripe_nao_gera_pix_nem_cobra_cartao(self):
        self._pix_aberto()
        # A consulta também falha: antes, o PIX com erro era ignorado e um segundo era gerado
        with patch("pixCode_stripe.stripe.PaymentIntent.cancel", side_effect=RuntimeError("rede")), \
             patch("pixCode_stripe.stripe.PaymentIntent.retrieve", side_effect=RuntimeError("rede")), \
             patch.object(pixCode, "createPIX") as m_create, \
             patch.object(app_module.requests, "post") as m_post:
            self.assertEqual(self._pedir_pix().status_code, 409)
            self.assertEqual(self._pagar_cartao().status_code, 409)
            m_create.assert_not_called()
            m_post.assert_not_called()
        self.assertEqual(self._status("pi_antigo"), "pending")
        # Nada foi cobrado no cartão, então ele não fica bloqueado
        self.assertFalse(bd.temCartaoPendenteBD("211000001"))

    def test_cartao_cancela_pix_da_stripe_antes_de_cobrar(self):
        self._pix_aberto()
        cancel, retrieve = self._stripe({"status": "canceled"})
        with cancel as m_cancel, retrieve, patch.object(app_module.requests, "post") as m_post:
            def cobrar(*args, **kwargs):
                m_cancel.assert_called_once()
                return self.CARTAO_PAGO
            m_post.side_effect = cobrar
            self.assertEqual(self._pagar_cartao().status_code, 200)
        self.assertEqual(self._status("pi_antigo"), "cancelado")

    def test_cartao_nao_cobra_se_o_pix_foi_pago_na_ultima_hora(self):
        self._pix_aberto()
        consultas = [{"status": "requires_action"}, {"status": "succeeded"}]
        with patch("pixCode_stripe.stripe.PaymentIntent.cancel", side_effect=RuntimeError("já pago")), \
             patch("pixCode_stripe.stripe.PaymentIntent.retrieve", side_effect=consultas), \
             patch.object(app_module.requests, "post") as m_post:
            self.assertEqual(self._pagar_cartao().status_code, 400)
            m_post.assert_not_called()
        self.assertTrue(bd.getSaldoUserBD("211000001")["premium"])

    def test_pix_bloqueado_enquanto_ha_cartao_pendente(self):
        ref = f"unbot-card-211000001-{int(time.time())}-abc123"
        self.assertEqual(bd.reservarPedidoCartaoBD("211000001", 9.9, ref)[1], "ok")
        with patch.object(pixCode, "createPIX") as m_create:
            self.assertEqual(self._pedir_pix().status_code, 409)
            m_create.assert_not_called()

    def test_cartao_enviado_enquanto_o_pix_era_criado_invalida_o_pix(self):
        def criar(*args, **kwargs):
            bd.reservarPedidoCartaoBD("211000001", 9.9, f"unbot-card-211000001-{int(time.time())}-abc123")
            return dict(self.NOVO_PIX)

        cancel, retrieve = self._stripe({"status": "canceled"})
        with cancel as m_cancel, retrieve, patch.object(pixCode, "createPIX", side_effect=criar):
            self.assertEqual(self._pedir_pix().status_code, 409)
            m_cancel.assert_called_once()
        self.assertEqual(self._status("pi_novo"), "cancelado")

    def test_pix_expirado_na_stripe_sem_qrcode_nao_e_reaproveitado(self):
        self._pix_aberto()
        expirado = {"id": "pi_antigo", "status": "requires_payment_method", "next_action": None}
        with patch("pixCode_stripe.stripe.PaymentIntent.retrieve", return_value=expirado), \
             patch.object(pixCode, "createPIX", return_value=dict(self.NOVO_PIX)):
            r = self._pedir_pix()
        self.assertEqual(r.get_json()["id"], "pi_novo")
        self.assertEqual(self._status("pi_antigo"), "cancelado")

    def test_pagamento_em_dobro_registra_evento(self):
        self._pix_aberto("pi_1")
        with patch.object(pixCode, "registrar_evento") as m_evento:
            self.assertTrue(pixCode.pedidoPago(order_id="pi_1"))
            self.assertNotIn("pago_em_duplicidade", [c.args[1] for c in m_evento.call_args_list])

            self._pix_aberto("pi_2")
            self.assertTrue(pixCode.pedidoPago(order_id="pi_2"))
            self.assertIn("pago_em_duplicidade", [c.args[1] for c in m_evento.call_args_list])


if __name__ == "__main__":
    unittest.main()
