import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

# Garante import da raiz do projeto e desliga telemetria externa nos testes
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TEST_TMP_DIR = tempfile.mkdtemp(prefix="unbot_test_sqlite_")
_TEST_SQLITE_PATH = os.path.join(_TEST_TMP_DIR, "test_unbot.db")

os.environ["LOKI_ENABLED"] = "false"
os.environ["LOG_LEVEL"] = "ERROR"
os.environ["SQLITE_PATH"] = _TEST_SQLITE_PATH
os.environ["JWT_SECRET_KEY"] = "segredo-teste-premium-unbot-1234567890"
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_CLIENT_EMAIL", "test@test-project.iam.gserviceaccount.com")
os.environ.setdefault("FIREBASE_PRIVATE_KEY", "-----BEGIN PRIVATE KEY-----\\nTEST\\n-----END PRIVATE KEY-----\\n")
os.environ.setdefault("PROMETHEUS_MULTIPROC_DIR", os.path.join(tempfile.gettempdir(), "prom_test_unbot"))
os.makedirs(os.environ["PROMETHEUS_MULTIPROC_DIR"], exist_ok=True)


# ---------------------------------------------------------------------------
# Fake Firestore em memória (somente para coleção permanente `alunos`)
# ---------------------------------------------------------------------------
class FakeSnapshot:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = None if data is None else dict(data)
        self.exists = data is not None

    def to_dict(self):
        return None if self._data is None else dict(self._data)


class FakeDocRef:
    def __init__(self, store, collection, doc_id):
        self._store = store
        self._collection = collection
        self.id = doc_id

    def get(self, transaction=None):
        data = self._store.setdefault(self._collection, {}).get(self.id)
        return FakeSnapshot(self.id, data)

    def set(self, data):
        self._store.setdefault(self._collection, {})[self.id] = dict(data)

    def update(self, updates):
        col = self._store.setdefault(self._collection, {})
        if self.id not in col:
            raise KeyError(f"Documento {self._collection}/{self.id} não existe")
        col[self.id].update(updates)

    def delete(self):
        self._store.setdefault(self._collection, {}).pop(self.id, None)


class FakeQuery:
    def __init__(self, store, collection, limit_n=None):
        self._store = store
        self._collection = collection
        self._limit_n = limit_n

    def stream(self):
        col = self._store.setdefault(self._collection, {})
        items = list(col.items())
        if self._limit_n is not None:
            items = items[: self._limit_n]
        for doc_id, data in items:
            yield FakeSnapshot(doc_id, data)


class FakeCollectionRef:
    def __init__(self, store, name):
        self._store = store
        self._name = name

    def document(self, doc_id):
        return FakeDocRef(self._store, self._name, doc_id)

    def limit(self, n):
        return FakeQuery(self._store, self._name, limit_n=n)


class FakeFirestoreDB:
    def __init__(self):
        self.store = {}

    def collection(self, name):
        return FakeCollectionRef(self.store, name)


# Injeta mocks de firebase_admin antes de importar bd/app/pixCode
fake_db = FakeFirestoreDB()
mock_firestore = MagicMock()
mock_firestore.client.return_value = fake_db

with patch("firebase_admin.credentials.Certificate", return_value=MagicMock()), \
     patch("firebase_admin.initialize_app", return_value=MagicMock()), \
     patch("firebase_admin.firestore", mock_firestore, create=True), \
     patch("threading.Thread") as _mock_thread:
    import config
    import bd
    bd.db = fake_db
    bd.firestore = mock_firestore
    import pixCode
    import reset_Data
    import app as app_module


def tearDownModule():
    shutil.rmtree(_TEST_TMP_DIR, ignore_errors=True)


class TestPremiumLogicAndFixes(unittest.TestCase):
    def setUp(self):
        fake_db.store.clear()
        bd.init_sqlite(_TEST_SQLITE_PATH)
        with sqlite3.connect(_TEST_SQLITE_PATH) as conn:
            for tabela in ("saldos", "tasks", "pedidos", "cupons", "indicacoes_usadas", "rate_limits"):
                conn.execute(f"DELETE FROM {tabela}")
            conn.commit()
        self.client = app_module.app.test_client()

    def _auth_headers(self, user):
        with app_module.app.app_context():
            token = app_module.create_access_token(identity=user)
        return {"Authorization": f"Bearer {token}"}

    def _seed_saldo(self, matricula, bot=1, indicacao=0, premium=0):
        fake_db.store.setdefault("alunos", {})[matricula] = {
            "matricula": matricula,
            "senha": "hash",
            "cpf": "12345678909",
            "nascimento": "01/01/2000",
        }
        with sqlite3.connect(_TEST_SQLITE_PATH) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO saldos (matricula, bot, indicacao, premium) VALUES (?, ?, ?, ?)",
                (matricula, bot, indicacao, int(bool(premium))),
            )
            conn.commit()

    def _seed_task(self, task_id, matricula, cod="CIC0004", horario="24M12", prof="Prof"):
        with sqlite3.connect(_TEST_SQLITE_PATH) as conn:
            conn.execute(
                """
                INSERT INTO tasks (id, matricula, codDisciplina, NomeDisciplina, horario, professor, complete, run)
                VALUES (?, ?, ?, '', ?, ?, 0, 1)
                """,
                (task_id, matricula, cod, horario, prof),
            )
            conn.commit()

    def _seed_cupom(self, codigo, desconto, quantidade):
        with sqlite3.connect(_TEST_SQLITE_PATH) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cupons (codigo, desconto, quantidade) VALUES (?, ?, ?)",
                (codigo.upper(), desconto, quantidade),
            )
            conn.commit()

    def _get_saldo(self, matricula):
        return bd.getSaldoUserBD(matricula)

    # ------------------------------------------------------------------
    # 1. Config.txt e helpers
    # ------------------------------------------------------------------
    def test_config_premium_values(self):
        self.assertEqual(config.getLimiteBotsPremium(), 100)
        self.assertEqual(config.getBotsPremium(), 10000)
        self.assertEqual(config.getBotsIniciais(), 1)
        self.assertEqual(config.getIndicacaoPremioBots(), 10000)
        self.assertEqual(config.getNumIndicacoesPremium(), 5)
        self.assertFalse(config.usuario_eh_premium({"bot": 99}))
        self.assertTrue(config.usuario_eh_premium({"bot": 100}))
        # Flag explícita `premium` prevalece sobre qualquer quantidade de bots
        self.assertFalse(config.usuario_eh_premium({"bot": 150, "premium": False}))
        self.assertTrue(config.usuario_eh_premium({"bot": 0, "premium": True}))

    # ------------------------------------------------------------------
    # 2. Exploit /bot-deleteTaskBD
    # ------------------------------------------------------------------
    def test_delete_task_inexistente_nao_credita_bot(self):
        self._seed_saldo("111", bot=1)
        resp = self.client.post(
            "/bot-deleteTaskBD",
            json={"TaskID": "nao_existe"},
            headers=self._auth_headers("111"),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"msn": "erro"})
        self.assertEqual(self._get_saldo("111")["bot"], 1)

    def test_delete_task_de_outro_usuario_nao_deleta_nem_credita(self):
        self._seed_saldo("111", bot=1)
        self._seed_saldo("222", bot=0)
        self._seed_task("task_222", "222")
        resp = self.client.post(
            "/bot-deleteTaskBD",
            json={"TaskID": "task_222"},
            headers=self._auth_headers("111"),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"msn": "erro"})
        self.assertIsNotNone(bd.getDadosTaskBD("task_222"))
        self.assertEqual(self._get_saldo("111")["bot"], 1)

    def test_delete_task_valida_reembolsa_uma_unica_vez(self):
        self._seed_saldo("111", bot=0)
        self._seed_task("task_111", "111")
        headers = self._auth_headers("111")

        resp1 = self.client.post("/bot-deleteTaskBD", json={"TaskID": "task_111"}, headers=headers)
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp1.get_json(), {"msn": "ok"})
        self.assertEqual(self._get_saldo("111")["bot"], 1)
        self.assertIsNone(bd.getDadosTaskBD("task_111"))

        # Segunda tentativa com o mesmo TaskID não pode creditar novamente
        resp2 = self.client.post("/bot-deleteTaskBD", json={"TaskID": "task_111"}, headers=headers)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.get_json(), {"msn": "erro"})
        self.assertEqual(self._get_saldo("111")["bot"], 1)

    # ------------------------------------------------------------------
    # 3. Criação atômica de task
    # ------------------------------------------------------------------
    def test_create_task_atomico_respeita_saldo(self):
        self._seed_saldo("111", bot=1)
        ok1, task_id = bd.createTaskAtomicoBD("111", "CIC0004", "24M12", "Prof")
        self.assertTrue(ok1)
        self.assertIsInstance(task_id, str)
        self.assertEqual(self._get_saldo("111")["bot"], 0)

        ok2, motivo = bd.createTaskAtomicoBD("111", "CIC0004", "24M12", "Prof")
        self.assertFalse(ok2)
        self.assertEqual(motivo, "sem_bots")
        self.assertEqual(self._get_saldo("111")["bot"], 0)

    # ------------------------------------------------------------------
    # 4. /verifyPremium mantém contrato esperado pelo frontend
    # ------------------------------------------------------------------
    def test_verify_premium_contrato(self):
        self._seed_saldo("free_user", bot=1, premium=0)
        self._seed_saldo("free_many_bots", bot=150, premium=0)
        self._seed_saldo("prem_user", bot=1, premium=1)

        r_free = self.client.post("/verifyPremium", headers=self._auth_headers("free_user"))
        self.assertEqual(r_free.status_code, 200)
        self.assertEqual(r_free.get_data(as_text=True), "free")

        # Usuário Free com 150 bots continua Free (desacoplado)
        r_free_many = self.client.post("/verifyPremium", headers=self._auth_headers("free_many_bots"))
        self.assertEqual(r_free_many.status_code, 200)
        self.assertEqual(r_free_many.get_data(as_text=True), "free")

        r_prem = self.client.post("/verifyPremium", headers=self._auth_headers("prem_user"))
        self.assertEqual(r_prem.status_code, 401)
        self.assertEqual(r_prem.get_data(as_text=True), "premium")

    # ------------------------------------------------------------------
    # 5. Validações de quantity, bloqueio de recompra e cupom 100%
    # ------------------------------------------------------------------
    def test_card_e_pix_rejeitam_quantity_invalido(self):
        self._seed_saldo("111", bot=1)
        headers = self._auth_headers("111")

        for bad_qty in (0.1, 0, -1, 2, True, "1"):
            r_card = self.client.post(
                "/CardPaymentController",
                json={"quantity": bad_qty, "totalPrice": 9.9, "coupon": ""},
                headers=headers,
            )
            self.assertEqual(r_card.status_code, 400, f"Card aceitou quantity={bad_qty!r}")

            r_pix = self.client.post(
                "/PixPaymentController",
                json={"quantity": bad_qty, "totalPrice": 9.9, "coupon": "", "cpf": "12345678909"},
                headers=headers,
            )
            self.assertEqual(r_pix.status_code, 400, f"PIX aceitou quantity={bad_qty!r}")

    def test_card_e_pix_bloqueiam_usuario_ja_premium(self):
        self._seed_saldo("prem", bot=1, premium=1)
        headers = self._auth_headers("prem")

        r_card = self.client.post(
            "/CardPaymentController",
            json={"quantity": 1, "totalPrice": 9.9, "coupon": ""},
            headers=headers,
        )
        self.assertEqual(r_card.status_code, 400)

        r_pix = self.client.post(
            "/PixPaymentController",
            json={"quantity": 1, "totalPrice": 9.9, "coupon": "", "cpf": "12345678909"},
            headers=headers,
        )
        self.assertEqual(r_pix.status_code, 400)

    def test_cupom_100_ativa_premium_no_cartao_e_no_pix(self):
        self._seed_saldo("111", bot=3, premium=0)
        self._seed_saldo("222", bot=2, premium=0)
        self._seed_cupom("GRATIS", desconto=100, quantidade=2)

        r_card = self.client.post(
            "/CardPaymentController",
            json={"quantity": 1, "totalPrice": 0, "coupon": "GRATIS"},
            headers=self._auth_headers("111"),
        )
        self.assertEqual(r_card.status_code, 200)
        saldo_111 = self._get_saldo("111")
        self.assertTrue(saldo_111["premium"])
        self.assertEqual(saldo_111["bot"], 3)  # Saldo de bots preservado

        with patch.object(pixCode, "createPIX") as mock_create_pix:
            r_pix = self.client.post(
                "/PixPaymentController",
                json={"quantity": 1, "totalPrice": 0, "coupon": "GRATIS", "cpf": "12345678909"},
                headers=self._auth_headers("222"),
            )
            self.assertEqual(r_pix.status_code, 200)
            saldo_222 = self._get_saldo("222")
            self.assertTrue(saldo_222["premium"])
            self.assertEqual(saldo_222["bot"], 2)
            mock_create_pix.assert_not_called()

        # Cupom agora tem quantidade 0 -> terceira pessoa recebe 404 (nunca fica negativo)
        self._seed_saldo("333", bot=1, premium=0)
        r_esgotado = self.client.post(
            "/PixPaymentController",
            json={"quantity": 1, "totalPrice": 0, "coupon": "GRATIS", "cpf": "12345678909"},
            headers=self._auth_headers("333"),
        )
        self.assertEqual(r_esgotado.status_code, 404)
        self.assertFalse(self._get_saldo("333")["premium"])

    # ------------------------------------------------------------------
    # 6. Indicações e idempotência de PIX
    # ------------------------------------------------------------------
    def test_indicacao_premia_uma_vez_ao_atingir_meta(self):
        self._seed_saldo("111", bot=5, indicacao=4, premium=0)
        bd.updateIndicacaoNumberBD("111", indicado_matricula="novo_1")
        saldo = self._get_saldo("111")
        self.assertEqual(saldo["indicacao"], 5)
        self.assertTrue(saldo["premium"])
        self.assertEqual(saldo["bot"], 5)  # Bots preservados

        # Nova indicação quando já é premium incrementa contador mas mantém premium e bots
        bd.updateIndicacaoNumberBD("111", indicado_matricula="novo_2")
        saldo = self._get_saldo("111")
        self.assertEqual(saldo["indicacao"], 6)
        self.assertTrue(saldo["premium"])
        self.assertEqual(saldo["bot"], 5)

    def test_pix_pago_idempotente(self):
        self._seed_saldo("111", bot=3, premium=0)
        bd.adicionarPedidoBD("pix", "111", 9.9, status="pending", pixID="ORDE_123", numBots="premium")

        self.assertTrue(pixCode.pixPago("ORDE_123"))
        self.assertEqual(bd.getPixCodesBD().get("ORDE_123"), "pago")
        saldo = self._get_saldo("111")
        self.assertTrue(saldo["premium"])
        self.assertEqual(saldo["bot"], 3)

        # Segunda chamada (ex.: webhook + thread simultâneos) não ativa novamente
        self.assertFalse(pixCode.pixPago("ORDE_123"))
        self.assertTrue(self._get_saldo("111")["premium"])

    # ------------------------------------------------------------------
    # 7. Arquitetura híbrida: lazy-creation de saldo, /health e reset
    # ------------------------------------------------------------------
    def test_lazy_creation_saldo_para_aluno_existente_no_firestore(self):
        fake_db.store["alunos"] = {
            "antigo_1": {"matricula": "antigo_1", "senha": "hash", "cpf": "", "nascimento": ""}
        }
        saldo = bd.getSaldoUserBD("antigo_1")
        self.assertEqual(saldo, {"matricula": "antigo_1", "bot": 1, "indicacao": 0, "premium": False})
        self.assertIsNone(bd.getSaldoUserBD("inexistente_999"))

    def test_health_full_checa_firestore_e_sqlite(self):
        resp = self.client.get("/health?full=1")
        dados = resp.get_json()
        self.assertEqual(dados["checagens"]["firestore"], "ok")
        self.assertEqual(dados["checagens"]["sqlite"], "ok")

    def test_reset_data_limpa_todas_tabelas_sqlite(self):
        self._seed_saldo("111", bot=50, indicacao=3, premium=1)
        self._seed_task("t1", "111")
        self._seed_cupom("TESTE", 10, 5)
        bd.adicionarPedidoBD("pix", "111", 9.9, status="pending", pixID="ORDE_999", numBots="premium")

        removidos = reset_Data.resetar_tabelas_sqlite(_TEST_SQLITE_PATH)
        self.assertEqual(removidos, {"tasks": 1, "pedidos": 1, "cupons": 1, "saldos": 1})
        self.assertEqual(bd.getTasksOfUser("111"), [])
        self.assertEqual(bd.getPixCodesBD(), {})
        self.assertEqual(bd.getCupomDiscount("TESTE"), 0)
        # Aluno continua existindo no Firestore e recebe saldo inicial novamente
        self.assertEqual(bd.getSaldoUserBD("111"), {"matricula": "111", "bot": 1, "indicacao": 0, "premium": False})

    # ------------------------------------------------------------------
    # 8. Exclusão de conta (/deleteAccount) pública com validação via SILOC
    # ------------------------------------------------------------------
    def test_delete_account_rejeita_dados_ausentes_senha_errada_e_timeout(self):
        self._seed_saldo("111", bot=3, indicacao=2)
        self._seed_task("t1", "111")

        resp_vazio = self.client.post("/deleteAccount", json={"matricula": "", "senha": "123"})
        self.assertEqual(resp_vazio.status_code, 400)

        with patch.object(app_module, "verificarSenha", return_value="False") as mock_verif:
            resp = self.client.post("/deleteAccount", json={"matricula": "111", "senha": "errada"})
            self.assertEqual(resp.status_code, 401)
            self.assertEqual(resp.get_json()["code"], "7")
            mock_verif.assert_called_once_with("111", "errada")

        with patch.object(app_module, "verificarSenha", return_value="TimeOut"):
            resp = self.client.post("/deleteAccount", json={"matricula": "111", "senha": "qualquer"})
            self.assertEqual(resp.status_code, 401)
            self.assertEqual(resp.get_json()["code"], "10")

        # Nada foi removido
        self.assertIn("111", fake_db.store["alunos"])
        self.assertEqual(bd.getTasksOfUser("111"), ["t1"])
        self.assertEqual(self._get_saldo("111")["bot"], 3)

    def test_delete_account_sucesso_remove_firestore_e_sqlite(self):
        self._seed_saldo("111", bot=5, indicacao=2)
        self._seed_saldo("222", bot=2, indicacao=1)
        self._seed_task("t_111", "111")
        self._seed_task("t_222", "222")
        bd.adicionarPedidoBD("pix", "111", 9.9, status="pending", pixID="ORDE_111", numBots="1")
        bd.adicionarPedidoBD("pix", "222", 9.9, status="pending", pixID="ORDE_222", numBots="1")

        with patch.object(app_module, "verificarSenha", return_value="True") as mock_verif:
            resp = self.client.post("/deleteAccount", json={"matricula": "111", "senha": "correta"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["code"], "5")
            mock_verif.assert_called_once_with("111", "correta")

        # Conta 111 completamente removida (Firestore + SQLite)
        self.assertNotIn("111", fake_db.store["alunos"])
        self.assertIsNone(bd.getSaldoUserBD("111"))
        self.assertEqual(bd.getTasksOfUser("111"), [])
        self.assertEqual(bd.getPix_openFromUserBD("111"), [])

        # Conta 222 permanece intacta
        self.assertIn("222", fake_db.store["alunos"])
        self.assertEqual(self._get_saldo("222")["bot"], 2)
        self.assertEqual(bd.getTasksOfUser("222"), ["t_222"])
        self.assertEqual(len(bd.getPix_openFromUserBD("222")), 1)

        # Pedido da conta excluída foi anonimizado e cancelado (não deletado), preservando histórico financeiro
        pedido_111 = bd.getPedidoPixPorIdBD("ORDE_111")
        self.assertIsNotNone(pedido_111)
        self.assertTrue(pedido_111["user"].startswith("excluido_"))
        self.assertEqual(pedido_111["status"], "cancelado")

    # ------------------------------------------------------------------
    # 9. Correções críticas de segurança, IDOR, Premium, Cupons e Atomicidade
    # ------------------------------------------------------------------
    def test_idor_bloqueado_nos_endpoints_de_bot(self):
        self._seed_saldo("111", bot=0, premium=0)
        self._seed_saldo("222", bot=3, premium=0)
        self._seed_task("task_222", "222")
        headers_111 = self._auth_headers("111")

        # 1. /bot-createTaskBD deve ignorar matricula='222' no body e usar JWT='111' (sem bots)
        r_create = self.client.post(
            "/bot-createTaskBD",
            json={"matricula": "222", "codDisciplina": "CIC0004", "horario": "24M12", "professor": "Prof"},
            headers=headers_111,
        )
        self.assertEqual(r_create.get_json(), {"msn": "erro"})
        self.assertEqual(self._get_saldo("222")["bot"], 3)

        # 2. /bot-GetDadosTaskBD de task de outro usuário -> 403
        r_get = self.client.post("/bot-GetDadosTaskBD", json={"TaskID": "task_222"}, headers=headers_111)
        self.assertEqual(r_get.status_code, 403)

        # 3. /bot-updateTaskBD de task de outro usuário -> 403
        r_upd = self.client.post(
            "/bot-updateTaskBD",
            json={"TaskID": "task_222", "completeNumber": 1},
            headers=headers_111,
        )
        self.assertEqual(r_upd.status_code, 403)
        self.assertEqual(bd.getDadosTaskBD("task_222")["complete"], 0)

        # 4. /bot-updateRunTaskBD de task de outro usuário -> 403
        r_run = self.client.post(
            "/bot-updateRunTaskBD",
            json={"TaskID": "task_222", "value": False},
            headers=headers_111,
        )
        self.assertEqual(r_run.status_code, 403)
        self.assertTrue(bd.getDadosTaskBD("task_222")["run"])

    def test_bot_get_dados_user_mescla_sqlite_e_nao_expoe_senha(self):
        self._seed_saldo("111", bot=5, indicacao=2, premium=0)
        r = self.client.post("/bot-GetDadosUserBD", headers=self._auth_headers("111"))
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertNotIn("senha", body)
        self.assertEqual(body["cpf"], "12345678909")
        self.assertEqual(body["bot"], 5)
        self.assertEqual(body["indicacao"], 2)
        self.assertFalse(body["premium"])

    def test_premium_cria_e_deleta_tasks_sem_alterar_saldo_bots(self):
        self._seed_saldo("prem", bot=0, premium=1)
        ok1, t1 = bd.createTaskAtomicoBD("prem", "CIC0004", "24M12", "Prof")
        ok2, t2 = bd.createTaskAtomicoBD("prem", "MAT0025", "35T12", "Prof2")
        self.assertTrue(ok1 and ok2)
        self.assertEqual(self._get_saldo("prem")["bot"], 0)

        self.assertEqual(bd.deleteTaskBD(t1, "prem"), "ok")
        self.assertEqual(self._get_saldo("prem")["bot"], 0)

    def test_pix_cupom_reservado_e_devolvido_ao_cancelar_ou_falhar(self):
        self._seed_saldo("111", bot=1, premium=0)
        self._seed_cupom("DESC50", desconto=50, quantidade=1)
        headers = self._auth_headers("111")

        # Falha no gateway devolve o cupom
        with patch.object(pixCode, "createPIX", return_value="erro"):
            r_err = self.client.post(
                "/PixPaymentController",
                json={"quantity": 1, "totalPrice": 4.95, "coupon": "DESC50", "cpf": "12345678909"},
                headers=headers,
            )
            self.assertEqual(r_err.status_code, 500)
        self.assertEqual(bd.getCupomDiscount("DESC50"), 50)

        # Sucesso consome o cupom imediatamente (segunda pessoa não consegue reutilizar)
        with patch.object(pixCode, "createPIX", return_value={"id": "ORDE_CUPOM_1", "Pix_Code": "000201", "QR_Code": "", "tempExp": ""}):
            r_ok = self.client.post(
                "/PixPaymentController",
                json={"quantity": 1, "totalPrice": 4.95, "coupon": "DESC50", "cpf": "12345678909"},
                headers=headers,
            )
            self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(bd.getCupomDiscount("DESC50"), 0)

        # Cancelar o PIX devolve o cupom ao estoque
        self.assertTrue(bd.cancelarPixAtomicamenteBD("ORDE_CUPOM_1"))
        self.assertEqual(bd.getCupomDiscount("DESC50"), 50)

    def test_pix_webhook_tardio_apos_cancelamento_ainda_ativa_premium(self):
        self._seed_saldo("111", bot=1, premium=0)
        bd.adicionarPedidoBD("pix", "111", 9.9, status="cancelado", pixID="ORDE_LATE", numBots="premium")

        with patch.object(pixCode, "getPaymentPix", return_value={"status": "pago", "status_pagbank": ["PAID"]}):
            self.assertTrue(pixCode.confirmarPagamentoWebhook("ORDE_LATE"))
        self.assertTrue(self._get_saldo("111")["premium"])
        self.assertEqual(bd.getPedidoPixPorIdBD("ORDE_LATE")["status"], "pago")

    def test_pix_nao_marca_pago_se_usuario_inexistente(self):
        bd.adicionarPedidoBD("pix", "fantasma", 9.9, status="pending", pixID="ORDE_FANTASMA", numBots="premium")
        self.assertFalse(pixCode.pixPago("ORDE_FANTASMA"))
        # Permanece pending (não perdido silenciosamente)
        self.assertEqual(bd.getPedidoPixPorIdBD("ORDE_FANTASMA")["status"], "pending")

    def test_pix_get_data_exige_jwt_e_dono(self):
        self._seed_saldo("111", bot=1)
        self._seed_saldo("222", bot=1)
        bd.adicionarPedidoBD("pix", "111", 9.9, status="pending", pixID="ORDE_111_ONLY")

        # Sem token -> 401
        self.assertEqual(self.client.post("/PixGetData", json={"id": "ORDE_111_ONLY"}).status_code, 401)
        # Outro usuário -> 403
        self.assertEqual(
            self.client.post("/PixGetData", json={"id": "ORDE_111_ONLY"}, headers=self._auth_headers("222")).status_code,
            403,
        )
        # Inexistente -> 404
        self.assertEqual(
            self.client.post("/PixGetData", json={"id": "ORDE_NAO_EXISTE"}, headers=self._auth_headers("111")).status_code,
            404,
        )

    def test_delete_account_e_recadastro_nao_duplica_indicacao(self):
        self._seed_saldo("indicador", bot=1, indicacao=0, premium=0)

        with patch.object(app_module, "verificarSenha", return_value="True"):
            r1 = self.client.post(
                "/cadastro",
                json={"matricula": " 999 ", "senha": "s1", "indicacao": "indicador"},
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(self._get_saldo("indicador")["indicacao"], 1)
            # Matrícula foi normalizada sem espaços
            self.assertIn("999", fake_db.store["alunos"])

            r_del = self.client.post("/deleteAccount", json={"matricula": "999", "senha": "s1"})
            self.assertEqual(r_del.status_code, 200)

            # Recadastro da mesma matrícula com mesma indicação NÃO incrementa novamente
            r2 = self.client.post(
                "/cadastro",
                json={"matricula": "999", "senha": "s1", "indicacao": "indicador"},
            )
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(self._get_saldo("indicador")["indicacao"], 1)

    def test_update_user_data_nao_apaga_cpf_e_nascimento_com_vazio(self):
        self._seed_saldo("111", bot=1)
        r = self.client.post(
            "/Update_userData",
            json={"senha": "abc", "cpf": "", "nascimento": ""},
            headers=self._auth_headers("111"),
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(fake_db.store["alunos"]["111"]["cpf"], "12345678909")

    def test_migracao_legada_saldos_sem_coluna_premium(self):
        legacy_db = os.path.join(_TEST_TMP_DIR, "legacy_mig.db")
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("CREATE TABLE saldos (matricula TEXT PRIMARY KEY, bot INTEGER NOT NULL DEFAULT 1, indicacao INTEGER NOT NULL DEFAULT 0)")
            conn.execute("INSERT INTO saldos (matricula, bot, indicacao) VALUES ('free1', 5, 0)")
            conn.execute("INSERT INTO saldos (matricula, bot, indicacao) VALUES ('prem1', 10000, 2)")
            conn.commit()
        try:
            bd.init_sqlite(legacy_db)
            self.assertFalse(bd.getSaldoUserBD("free1")["premium"])
            self.assertEqual(bd.getSaldoUserBD("free1")["bot"], 5)
            self.assertTrue(bd.getSaldoUserBD("prem1")["premium"])
        finally:
            bd.init_sqlite(_TEST_SQLITE_PATH)

    def test_cors_restringe_origens_e_bloqueia_admin(self):
        r_ok = self.client.post("/checkUpdateSoftware", headers={"Origin": "https://unbot.com.br"})
        self.assertEqual(r_ok.headers.get("Access-Control-Allow-Origin"), "https://unbot.com.br")
        self.assertIsNone(r_ok.headers.get("Access-Control-Allow-Credentials"))

        r_evil = self.client.post("/checkUpdateSoftware", headers={"Origin": "https://evil.example"})
        self.assertIsNone(r_evil.headers.get("Access-Control-Allow-Origin"))

        r_admin = self.client.get("/admin/api/me", headers={"Origin": "https://unbot.com.br"})
        self.assertIsNone(r_admin.headers.get("Access-Control-Allow-Origin"))

    # ------------------------------------------------------------------
    # 10. Resiliência de pagamentos (PIX imediato, duplicidade e Cartão)
    # ------------------------------------------------------------------
    def test_pix_get_data_ativa_premium_imediatamente_quando_pago(self):
        self._seed_saldo("111", bot=1, premium=0)
        bd.adicionarPedidoBD("pix", "111", 9.9, status="pending", pixID="ORDE_IMEDIATO", numBots="premium")

        resposta_pagbank = {
            "total": 9.9,
            "status": "pago",
            "pix_qrcode": "iVBORw0KGgo=",
            "pix_emv": "000201...",
            "pix_expiration_date": "2026-12-14 20:00:00",
            "pix_creation_date": "2026-12-14 19:00:00",
        }
        with patch.object(pixCode, "checkPixTimeControl", return_value=False), \
             patch.object(pixCode, "getPaymentPix", return_value=resposta_pagbank):
            r = self.client.post("/PixGetData", json={"id": "ORDE_IMEDIATO"}, headers=self._auth_headers("111"))

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["status"], "integrado")
        self.assertTrue(self._get_saldo("111")["premium"])
        self.assertEqual(bd.getPedidoPixPorIdBD("ORDE_IMEDIATO")["status"], "pago")

    def test_pix_reaproveita_aberto_mesmo_valor_e_bloqueia_valor_diferente(self):
        self._seed_saldo("111", bot=1, premium=0)
        self._seed_cupom("DESC50", desconto=50, quantidade=2)
        bd.adicionarPedidoBD("pix", "111", 9.9, status="pending", pixID="ORDE_ABERTO", numBots="premium")
        headers = self._auth_headers("111")

        dados_aberto = {
            "total": 9.9,
            "status": "pending",
            "pix_qrcode": "",
            "pix_qrcode_url": "https://api.pagseguro.com/qr.png",
            "pix_qrcode_base64_url": "https://api.pagseguro.com/qr.b64",
            "qr_code_id": "QRCO_123",
            "pix_emv": "000201_EXISTENTE",
            "pix_expiration_date": "2026-12-14 21:00:00",
            "pix_creation_date": "2026-12-14 20:00:00",
        }

        # Mesmo valor e sem cupom -> reaproveita sem chamar createPIX
        with patch.object(pixCode, "getPaymentPix", return_value=dados_aberto), \
             patch.object(pixCode, "createPIX") as mock_create:
            r_reuse = self.client.post(
                "/PixPaymentController",
                json={"quantity": 1, "totalPrice": 9.9, "cpf": "12345678909"},
                headers=headers,
            )
            self.assertEqual(r_reuse.status_code, 200)
            body = r_reuse.get_json()
            self.assertEqual(body["id"], "ORDE_ABERTO")
            self.assertEqual(body["Pix_Code"], "000201_EXISTENTE")
            mock_create.assert_not_called()

        # Cupom diferente enquanto PIX ainda está aberto -> 409 e cupom intacto
        with patch.object(pixCode, "getPaymentPix", return_value=dados_aberto), \
             patch.object(pixCode, "createPIX") as mock_create:
            r_conflict = self.client.post(
                "/PixPaymentController",
                json={"quantity": 1, "totalPrice": 4.95, "coupon": "DESC50", "cpf": "12345678909"},
                headers=headers,
            )
            self.assertEqual(r_conflict.status_code, 409)
            mock_create.assert_not_called()
        self.assertEqual(bd.getCupomDiscount("DESC50"), 50)

    def test_pix_aberto_ja_pago_ativa_e_bloqueia_segundo_pix(self):
        self._seed_saldo("111", bot=1, premium=0)
        bd.adicionarPedidoBD("pix", "111", 9.9, status="pending", pixID="ORDE_PAGO_DELAY", numBots="premium")

        with patch.object(pixCode, "getPaymentPix", return_value={"status": "pago", "status_pagbank": ["PAID"]}), \
             patch.object(pixCode, "createPIX") as mock_create:
            r = self.client.post(
                "/PixPaymentController",
                json={"quantity": 1, "totalPrice": 9.9, "cpf": "12345678909"},
                headers=self._auth_headers("111"),
            )
            self.assertEqual(r.status_code, 400)
            mock_create.assert_not_called()
        self.assertTrue(self._get_saldo("111")["premium"])
        self.assertEqual(bd.getPedidoPixPorIdBD("ORDE_PAGO_DELAY")["status"], "pago")

    def test_pix_aberto_expirado_cancela_devolve_cupom_e_cria_novo(self):
        self._seed_saldo("111", bot=1, premium=0)
        self._seed_cupom("DESC50", desconto=50, quantidade=0)
        bd.adicionarPedidoBD("pix", "111", 4.95, status="pending", pixID="ORDE_EXP", numBots="premium", cupom="DESC50")

        with patch.object(pixCode, "getPaymentPix", return_value={"status": "cancelado"}), \
             patch.object(pixCode, "createPIX", return_value={"id": "ORDE_NOVO", "Pix_Code": "000201_NEW", "QR_Code": "", "tempExp": ""}) as mock_create:
            r = self.client.post(
                "/PixPaymentController",
                json={"quantity": 1, "totalPrice": 4.95, "coupon": "DESC50", "cpf": "12345678909"},
                headers=self._auth_headers("111"),
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()["id"], "ORDE_NOVO")
            mock_create.assert_called_once()
        self.assertEqual(bd.getPedidoPixPorIdBD("ORDE_EXP")["status"], "cancelado")
        self.assertEqual(bd.getPedidoPixPorIdBD("ORDE_NOVO")["status"], "pending")

    def test_cartao_bloqueia_se_pix_pendente_ja_foi_pago(self):
        self._seed_saldo("111", bot=1, premium=0)
        bd.adicionarPedidoBD("pix", "111", 9.9, status="pending", pixID="ORDE_PIX_JA_PAGO", numBots="premium")

        with patch.object(pixCode, "getPaymentPix", return_value={"status": "pago", "status_pagbank": ["PAID"]}), \
             patch.object(app_module.requests, "post") as mock_post:
            r = self.client.post(
                "/CardPaymentController",
                json={
                    "quantity": 1, "totalPrice": 9.9, "encryptedCard": "ENC",
                    "cardHolder": "Aluno", "cpf": "12345678909",
                },
                headers=self._auth_headers("111"),
            )
            self.assertEqual(r.status_code, 400)
            mock_post.assert_not_called()
        self.assertTrue(self._get_saldo("111")["premium"])

    def test_cartao_permite_com_pix_pendente_nao_pago_e_cancela_pix_ao_aprovar(self):
        self._seed_saldo("111", bot=1, premium=0)
        self._seed_cupom("CUPPIX", desconto=20, quantidade=0)
        bd.adicionarPedidoBD("pix", "111", 7.92, status="pending", pixID="ORDE_PIX_ABERTO", numBots="premium", cupom="CUPPIX")

        fake_resp = MagicMock()
        fake_resp.status_code = 201
        fake_resp.json.return_value = {"id": "ORDE_CARD_OK", "charges": [{"status": "PAID"}]}

        with patch.object(pixCode, "getPaymentPix", return_value={"status": "pending"}), \
             patch.object(app_module.requests, "post", return_value=fake_resp) as mock_post:
            r = self.client.post(
                "/CardPaymentController",
                json={
                    "quantity": 1, "totalPrice": 9.9, "encryptedCard": "ENC",
                    "cardHolder": "Aluno", "cpf": "12345678909",
                },
                headers=self._auth_headers("111"),
            )
            self.assertEqual(r.status_code, 200)
            payload_enviado = app_module.json.loads(mock_post.call_args.kwargs["data"])
            self.assertIn("reference_id", payload_enviado)
            self.assertIn("notification_urls", payload_enviado)

        self.assertTrue(self._get_saldo("111")["premium"])
        self.assertEqual(bd.getPedidoPorOrderOuReferenceBD(order_id="ORDE_CARD_OK")["status"], "paid")
        # PIX pendente anterior foi cancelado atomicamente e seu cupom devolvido
        self.assertEqual(bd.getPedidoPixPorIdBD("ORDE_PIX_ABERTO")["status"], "cancelado")
        self.assertEqual(bd.getCupomDiscount("CUPPIX"), 20)

    def test_cartao_timeout_recuperado_automaticamente_via_webhook_por_reference_id(self):
        self._seed_saldo("111", bot=1, premium=0)
        captured_ref = {}

        def fake_post_timeout(*args, **kwargs):
            body = app_module.json.loads(kwargs["data"])
            captured_ref["ref"] = body["reference_id"]
            raise app_module.requests.Timeout("timeout simulado")

        with patch.object(app_module.requests, "post", side_effect=fake_post_timeout):
            r = self.client.post(
                "/CardPaymentController",
                json={
                    "quantity": 1, "totalPrice": 9.9, "encryptedCard": "ENC",
                    "cardHolder": "Aluno", "cpf": "12345678909",
                },
                headers=self._auth_headers("111"),
            )
            self.assertEqual(r.status_code, 500)

        # Pedido ficou salvo como pending com reference_id
        ref_id = captured_ref["ref"]
        pedido_pendente = bd.getPedidoPorOrderOuReferenceBD(reference_id=ref_id)
        self.assertIsNotNone(pedido_pendente)
        self.assertEqual(pedido_pendente["status"], "pending")
        self.assertFalse(self._get_saldo("111")["premium"])

        # Webhook do PagBank chega depois com order_id + reference_id -> ativa Premium!
        with patch.object(pixCode, "getPaymentPix", return_value={"status": "pago", "status_pagbank": ["PAID"]}):
            r_wh = self.client.post(
                "/webhook/pagbank",
                json={"id": "ORDE_CARD_TIMEOUT", "reference_id": ref_id},
            )
            self.assertEqual(r_wh.status_code, 200)

        self.assertTrue(self._get_saldo("111")["premium"])
        pedido_final = bd.getPedidoPorOrderOuReferenceBD(order_id="ORDE_CARD_TIMEOUT")
        self.assertIsNotNone(pedido_final)
        self.assertEqual(pedido_final["status"], "paid")

    def _comprar_cartao(self, **extra):
        return self.client.post(
            "/CardPaymentController",
            json={
                "quantity": 1, "totalPrice": 9.9, "encryptedCard": "ENC",
                "cardHolder": "Aluno", "cpf": "12345678909", **extra,
            },
            headers=self._auth_headers("111"),
        )

    @staticmethod
    def _resposta_cartao(order_id, status):
        resp = MagicMock(status_code=201)
        resp.json.return_value = {"id": order_id, "charges": [{"status": status}]}
        return resp

    def test_cartao_em_analise_bloqueia_nova_cobranca_ate_o_desfecho(self):
        self._seed_saldo("111", bot=1, premium=0)
        self._seed_cupom("CUPCARD", desconto=50, quantidade=1)
        with patch.object(app_module.requests, "post", return_value=self._resposta_cartao("ORDE_C1", "IN_ANALYSIS")):
            self.assertEqual(self._comprar_cartao().status_code, 202)

        # Em análise, ou sem resposta do PagBank: não cobra de novo e devolve o cupom
        for consulta in ({"status": "pending"}, "erro"):
            with patch.object(pixCode, "getPaymentPix", return_value=consulta), \
                 patch.object(app_module.requests, "post") as mock_post:
                r = self._comprar_cartao(totalPrice=4.95, coupon="CUPCARD")
                self.assertEqual(r.status_code, 409)
                mock_post.assert_not_called()
            self.assertEqual(bd.getCupomDiscount("CUPCARD"), 50)

        # Recusada: libera nova tentativa
        with patch.object(pixCode, "getPaymentPix", return_value={"status": "cancelado"}), \
             patch.object(app_module.requests, "post", return_value=self._resposta_cartao("ORDE_C2", "IN_ANALYSIS")):
            self.assertEqual(self._comprar_cartao().status_code, 202)
        self.assertEqual(bd.getPedidoPorOrderOuReferenceBD(order_id="ORDE_C1")["status"], "cancelado")

        # Aprovada: ativa o Premium sem cobrar de novo
        with patch.object(pixCode, "getPaymentPix", return_value={"status": "pago"}), \
             patch.object(app_module.requests, "post") as mock_post:
            self.assertEqual(self._comprar_cartao().status_code, 400)
            mock_post.assert_not_called()
        self.assertTrue(self._get_saldo("111")["premium"])

    def test_cartao_sem_resposta_bloqueia_por_tempo_limitado(self):
        self._seed_saldo("111", bot=1, premium=0)
        with patch.object(app_module.requests, "post", side_effect=app_module.requests.Timeout("simulado")) as mock_post:
            self.assertEqual(self._comprar_cartao().status_code, 500)
            self.assertEqual(self._comprar_cartao().status_code, 409)
            self.assertEqual(mock_post.call_count, 1)

        depois = time.time() + bd.CARTAO_SEM_RESPOSTA_BLOQUEIO_SEGUNDOS + 1
        with patch.object(bd.time, "time", return_value=depois):
            self.assertEqual(bd.reservarPedidoCartaoBD("111", 9.9, "unbot-card-111-0-abc")[1], "ok")

    def test_cartao_envio_duplicado_durante_a_cobranca_cobra_uma_vez(self):
        self._seed_saldo("111", bot=1, premium=0)
        repetidas = []

        def post_lento(*args, **kwargs):
            repetidas.append(self._comprar_cartao().status_code)
            return self._resposta_cartao("ORDE_UNICA", "PAID")

        with patch.object(app_module.requests, "post", side_effect=post_lento) as mock_post:
            self.assertEqual(self._comprar_cartao().status_code, 200)
            self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(repetidas, [409])
        self.assertEqual(bd.reservarPedidoCartaoBD("111", 9.9, "unbot-card-111-0-abc"), (None, "ja_premium"))

    def test_cartao_erro_apos_a_cobranca_mantem_pedido_pendente(self):
        self._seed_saldo("111", bot=1, premium=0)
        with patch.object(app_module.requests, "post", return_value=self._resposta_cartao("ORDE_ERRO", "PAID")), \
             patch.object(app_module, "confirmarEAtivarPremiumPedidoBD", side_effect=RuntimeError("banco ocupado")):
            self.assertEqual(self._comprar_cartao().status_code, 500)
        self.assertEqual(bd.getPedidoPorOrderOuReferenceBD(order_id="ORDE_ERRO")["status"], "pending")

    def test_cartao_em_analise_recuperado_pela_varredura_periodica(self):
        self._seed_saldo("111", bot=1, premium=0)
        fake_resp = MagicMock()
        fake_resp.status_code = 201
        fake_resp.json.return_value = {"id": "ORDE_CARD_ANALISE", "charges": [{"status": "IN_ANALYSIS"}]}

        with patch.object(app_module.requests, "post", return_value=fake_resp):
            r = self.client.post(
                "/CardPaymentController",
                json={
                    "quantity": 1, "totalPrice": 9.9, "encryptedCard": "ENC",
                    "cardHolder": "Aluno", "cpf": "12345678909",
                },
                headers=self._auth_headers("111"),
            )
            self.assertEqual(r.status_code, 202)

        self.assertFalse(self._get_saldo("111")["premium"])
        self.assertEqual(bd.getPedidoPorOrderOuReferenceBD(order_id="ORDE_CARD_ANALISE")["status"], "pending")

        # Varredura periódica consulta PagBank e ativa Premium quando virar PAID
        with patch.object(pixCode, "getPaymentPix", return_value={"status": "pago", "status_pagbank": ["PAID"]}):
            pixCode.VerifyPaymentPix()

        self.assertTrue(self._get_saldo("111")["premium"])
        self.assertEqual(bd.getPedidoPorOrderOuReferenceBD(order_id="ORDE_CARD_ANALISE")["status"], "paid")

    def test_pago_e_nao_creditado_gera_evento_e_e_tentado_de_novo(self):
        """O alerta da infra depende do evento erro_ativacao_premium; a varredura seguinte precisa conseguir creditar."""
        self._seed_saldo("111", bot=1, premium=0)
        bd.adicionarPedidoBD("pix", "111", 9.9, pixID="ORDE_SEM_CREDITO", gateway="pagbank")
        pago = {"status": "pago", "status_pagbank": ["PAID"]}

        def eventos(registrar):
            return [c.args[1] for c in registrar.call_args_list]

        with patch.object(pixCode, "getPaymentPix", return_value=pago):
            for falha in ({"side_effect": RuntimeError("banco ocupado")},
                          {"return_value": {"ok": False, "motivo": "usuario_inexistente"}}):
                with patch.object(pixCode, "confirmarEAtivarPremiumPedidoBD", **falha), \
                     patch.object(pixCode, "registrar_evento") as registrar:
                    pixCode.VerifyPaymentPix()
                self.assertEqual(eventos(registrar), ["erro_ativacao_premium"])
                self.assertFalse(self._get_saldo("111")["premium"])

            with patch.object(pixCode, "registrar_evento") as registrar:
                pixCode.VerifyPaymentPix()
            self.assertEqual(eventos(registrar), ["pago"])
        self.assertTrue(self._get_saldo("111")["premium"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
