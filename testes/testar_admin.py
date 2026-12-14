import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TEST_TMP_DIR = tempfile.mkdtemp(prefix="unbot_test_admin_")
_TEST_SQLITE_PATH = os.path.join(_TEST_TMP_DIR, "test_unbot.db")

os.environ["LOKI_ENABLED"] = "false"
os.environ["OTEL_ENABLED"] = "false"
os.environ["LOG_LEVEL"] = "ERROR"
os.environ["DESATIVAR_THREAD_OFERTA"] = "1"
os.environ["SQLITE_PATH"] = _TEST_SQLITE_PATH
os.environ["JWT_SECRET_KEY"] = "segredo-teste-admin-unbot-1234567890"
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
        return FakeDocRef(self._store, self._name, str(doc_id))

    def limit(self, n):
        return FakeQuery(self._store, self._name, limit_n=n)


class FakeFirestore:
    def __init__(self):
        self.store = {"alunos": {}}
        self.leituras = 0

    def collection(self, name):
        self.leituras += 1
        return FakeCollectionRef(self.store, name)


# Mocka Firebase e threadPix antes de importar app.py
_fake_fs = FakeFirestore()
with patch("firebase_admin.credentials.Certificate", return_value=MagicMock()), \
     patch("firebase_admin.initialize_app", return_value=MagicMock()), \
     patch("firebase_admin.firestore.client", return_value=_fake_fs), \
     patch("threading.Thread") as _mock_thread:
    _mock_thread.return_value = MagicMock()
    import app as app_module
    import admin as admin_module
    import bd as bd_module
    import config as config_module
    import ListaOferta as oferta_module
    import telemetria as telemetria_module

from flask_jwt_extended import create_access_token


class AdminPanelTestCase(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_TEST_TMP_DIR, ignore_errors=True)

    def setUp(self):
        self._orig_db = bd_module.db
        self._orig_sqlite_path = bd_module.SQLITE_PATH

        self.tmp_dir = tempfile.mkdtemp(prefix="unbot_admin_case_")
        self.db_path = os.path.join(self.tmp_dir, "case.db")
        bd_module.init_sqlite(self.db_path)

        _fake_fs.store = {
            "alunos": {},
            "xpaths": {
                "xpaths": {"dados": {"botao": "//button"}, "atualizado_em": "2026-12-14T10:00:00Z"},
                "xpaths_bot2": {"dados": [{"type": "id", "value": "username"}], "atualizado_em": "2026-12-14T10:00:00Z"},
                "xpaths_bot2_metadados": {"dados": {"sigaaLink": "https://sigaa.unb.br/"}, "atualizado_em": "2026-12-14T10:00:00Z"},
            },
        }
        _fake_fs.leituras = 0
        bd_module.db = _fake_fs
        self._orig_xpath_ttl = bd_module.XPATH_TTL_SEGUNDOS

        # Isola arquivos de config, backups, oferta e logs
        self._orig_config_path = config_module.ARQUIVO_CONFIG
        self._orig_backup_dir = admin_module.BACKUP_DIR
        self._orig_base_dir = admin_module.BASE_DIR
        self._orig_oferta_file = oferta_module.nome_arquivo
        self._orig_log_dir = telemetria_module.LOG_DIR

        config_module.ARQUIVO_CONFIG = os.path.join(self.tmp_dir, "config.txt")
        shutil.copy2(self._orig_config_path, config_module.ARQUIVO_CONFIG)

        admin_module.BASE_DIR = self.tmp_dir
        admin_module.BACKUP_DIR = os.path.join(self.tmp_dir, "backups")
        bd_module.finalizar_execucao_job("pix", sucesso=True, timestamp=1700000000)

        oferta_module.nome_arquivo = os.path.join(self.tmp_dir, "oferta.json")
        with open(oferta_module.nome_arquivo, "w", encoding="utf-8") as f:
            json.dump({
                "CIC0004": {
                    "Nome da Disciplina": "ALGORITMOS E PROGRAMAÇÃO",
                    "Turma 01": {"Professor": "CARLA", "Horario": "24M12"},
                }
            }, f, ensure_ascii=False)

        telemetria_module.LOG_DIR = self.tmp_dir
        with open(os.path.join(self.tmp_dir, "unbot-server.log"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"level": "INFO", "timestamp": 1765630800.0, "message": "Servidor ok"}) + "\n")
            f.write(json.dumps({"level": "ERROR", "timestamp": "2026-12-13 10:01:00", "message": "Falha x", "erro_id": "abc123erro"}) + "\n")

        bd_module.limpar_rate_limits_prefixo("admin_login:")
        os.environ["ADMIN_USER"] = "admin"
        os.environ["ADMIN_PASSWORD"] = "senhaSuperSegura!"

        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()

    def tearDown(self):
        bd_module.db = self._orig_db
        bd_module.SQLITE_PATH = self._orig_sqlite_path
        bd_module.XPATH_TTL_SEGUNDOS = self._orig_xpath_ttl
        config_module.ARQUIVO_CONFIG = self._orig_config_path
        admin_module.BACKUP_DIR = self._orig_backup_dir
        admin_module.BASE_DIR = self._orig_base_dir
        oferta_module.nome_arquivo = self._orig_oferta_file
        telemetria_module.LOG_DIR = self._orig_log_dir
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _fazer_login(self):
        r = self.client.post("/admin/api/login", json={"username": "admin", "password": "senhaSuperSegura!"})
        self.assertEqual(r.status_code, 200)
        return r

    # ---- Interface & Auth ----
    def test_pagina_admin_renderiza_html(self):
        r = self.client.get("/admin")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"UnBot Admin", r.data)

    def test_auth_bloqueada_sem_env_password(self):
        os.environ["ADMIN_PASSWORD"] = ""
        r = self.client.post("/admin/api/login", json={"username": "admin", "password": ""})
        self.assertEqual(r.status_code, 503)

    def test_auth_forca_bruta_e_isolamento_token_aluno(self):
        # 5 falhas -> 6a bloqueada com 429
        for _ in range(5):
            r = self.client.post("/admin/api/login", json={"username": "admin", "password": "errada"})
            self.assertEqual(r.status_code, 401)
        r6 = self.client.post("/admin/api/login", json={"username": "admin", "password": "senhaSuperSegura!"})
        self.assertEqual(r6.status_code, 429)

        # Limpa bloqueio e testa token de aluno (sem role=admin)
        bd_module.limpar_rate_limits_prefixo("admin_login:")
        with app_module.app.app_context():
            token_aluno = create_access_token(identity="211000001")
        r_aluno = self.client.get("/admin/api/me", headers={"Authorization": f"Bearer {token_aluno}"})
        self.assertEqual(r_aluno.status_code, 403)

        # Sem token -> 401
        self.assertEqual(self.client.get("/admin/api/me").status_code, 401)

        # Bloqueio CSRF cross-origin em mutação no /admin
        r_csrf = self.client.post(
            "/admin/api/login",
            json={"username": "admin", "password": "senhaSuperSegura!"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(r_csrf.status_code, 403)

        # Login válido seta cookie HttpOnly no path /admin
        r_ok = self._fazer_login()
        set_cookie = r_ok.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Path=/admin", set_cookie)
        self.assertEqual(self.client.get("/admin/api/me").status_code, 200)

        # Logout
        self.assertEqual(self.client.post("/admin/api/logout").status_code, 200)
        self.assertEqual(self.client.get("/admin/api/me").status_code, 401)

    # ---- Dashboard ----
    def test_dashboard_kpis_e_zero_firestore_padrao(self):
        self._fazer_login()
        bd_module.createUserBD("211000111", "1234", cpf="12345678909", nascimento="01012000")
        bd_module.ativarPremiumUserBD("211000111", True)  # Premium explícito
        bd_module.createTaskBD("211000111", "CIC0004", "24M12", "CARLA", nome_dis="ALGORITMOS")
        bd_module.adicionarPedidoBD("pix", "211000111", 9.90, status="pago", pixID="ORDE_1", numBots="10000")
        bd_module.adicionarPedidoBD("card", "211000111", 19.80, status="paid")
        bd_module.adicionarPedidoBD("pix", "211000111", 9.90, status="pending", pixID="ORDE_2", numBots="10000")
        bd_module.admin_criar_cupom("PROMO10", 10, 5)

        leituras_antes = _fake_fs.leituras
        r = self.client.get("/admin/api/dashboard")
        self.assertEqual(r.status_code, 200)
        dados = r.get_json()
        self.assertEqual(_fake_fs.leituras, leituras_antes)  # Zero leituras no Firestore!
        self.assertEqual(dados["usuarios"]["total"], 1)
        self.assertEqual(dados["usuarios"]["premium"], 1)
        self.assertAlmostEqual(dados["financeiro"]["receita_total"], 29.70)
        self.assertEqual(dados["financeiro"]["pix_pendentes"], 1)
        self.assertEqual(dados["cupons"]["ativos"], 1)
        self.assertEqual(dados["saude"]["firestore"], "nao_testado")

        # Com check_firestore=1 faz 1 leitura
        r2 = self.client.get("/admin/api/dashboard?check_firestore=1")
        self.assertEqual(r2.get_json()["saude"]["firestore"], "ok")

    # ---- Usuários ----
    def test_usuarios_fluxo_completo(self):
        self._fazer_login()
        bd_module.createUserBD("221000222", "abc", cpf="12345678909", nascimento="15052001")

        # Listagem via SQLite sem tocar no Firestore
        leituras_antes = _fake_fs.leituras
        r_list = self.client.get("/admin/api/usuarios?busca=2210")
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(_fake_fs.leituras, leituras_antes)
        self.assertEqual(r_list.get_json()["total"], 1)

        # Detalhe sob demanda (lê Firestore)
        r_det = self.client.get("/admin/api/usuarios/221000222")
        self.assertEqual(r_det.status_code, 200)
        self.assertTrue(r_det.get_json()["existe_firestore"])

        # Ajustar saldo (5 bots) + conceder e remover premium sem perder os 5 bots
        r_bots = self.client.patch("/admin/api/usuarios/221000222/saldo", json={"bots": 5})
        self.assertEqual(r_bots.status_code, 200)
        self.assertEqual(r_bots.get_json()["bot"], 5)
        self.assertFalse(r_bots.get_json()["premium"])

        r_saldo = self.client.patch("/admin/api/usuarios/221000222/saldo", json={"acao": "conceder_premium", "indicacao": 3})
        self.assertEqual(r_saldo.status_code, 200)
        self.assertTrue(r_saldo.get_json()["premium"])
        self.assertEqual(r_saldo.get_json()["bot"], 5)
        self.assertEqual(r_saldo.get_json()["indicacao"], 3)

        r_rem = self.client.patch("/admin/api/usuarios/221000222/saldo", json={"acao": "remover_premium"})
        self.assertEqual(r_rem.status_code, 200)
        self.assertFalse(r_rem.get_json()["premium"])
        self.assertEqual(r_rem.get_json()["bot"], 5)

        # Validação de CPF inválido
        r_cpf_inv = self.client.patch("/admin/api/usuarios/221000222/dados", json={"cpf": "11111111111"})
        self.assertEqual(r_cpf_inv.status_code, 400)

        # Exclusão
        r_del = self.client.delete("/admin/api/usuarios/221000222")
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(self.client.get("/admin/api/usuarios/221000222").status_code, 404)

    # ---- Pedidos ----
    def test_pedidos_consulta_aprovacao_atomica_e_cancelamento(self):
        self._fazer_login()
        bd_module.createUserBD("231000333", "abc")
        bd_module.adicionarPedidoBD("pix", "231000333", 9.90, status="pending", pixID="ORDE_APROVAR", numBots="10000")
        bd_module.adicionarPedidoBD("pix", "231000333", 9.90, status="pending", pixID="ORDE_CANCELAR", numBots="10000")

        with patch("pixCode.getPaymentPix", return_value={"status": "pago", "total": 9.90}):
            r_pb = self.client.post("/admin/api/pedidos/ORDE_APROVAR/consultar-pagbank")
            self.assertEqual(r_pb.status_code, 200)
            self.assertEqual(r_pb.get_json()["pagbank"]["status"], "pago")

        # Aprovar 1a vez -> 200 e ativa Premium sem alterar bots
        bots_antes = bd_module.getSaldoUserBD("231000333")["bot"]
        r_ap1 = self.client.post("/admin/api/pedidos/ORDE_APROVAR/aprovar", json={})
        self.assertEqual(r_ap1.status_code, 200)
        self.assertTrue(r_ap1.get_json()["premium_ativado"])
        saldo_pos = bd_module.getSaldoUserBD("231000333")
        self.assertTrue(saldo_pos["premium"])
        self.assertEqual(saldo_pos["bot"], bots_antes)

        # Aprovar 2a vez -> 409 (sem ativação duplicada)
        r_ap2 = self.client.post("/admin/api/pedidos/ORDE_APROVAR/aprovar", json={})
        self.assertEqual(r_ap2.status_code, 409)
        self.assertEqual(bd_module.getSaldoUserBD("231000333")["bot"], bots_antes)

        # Cancelar pendente
        r_can = self.client.post("/admin/api/pedidos/ORDE_CANCELAR/cancelar")
        self.assertEqual(r_can.status_code, 200)
        self.assertEqual(bd_module.admin_get_pedido_por_pix("ORDE_CANCELAR")["status"], "cancelado")

    # ---- Cupons ----
    def test_cupons_crud(self):
        self._fazer_login()
        r_create = self.client.post("/admin/api/cupons", json={"codigo": "unb20", "desconto": 20, "quantidade": 5})
        self.assertEqual(r_create.status_code, 201)
        self.assertEqual(r_create.get_json()["codigo"], "UNB20")

        # Duplicado -> 400
        self.assertEqual(
            self.client.post("/admin/api/cupons", json={"codigo": "UNB20", "desconto": 20, "quantidade": 5}).status_code,
            400,
        )

        # Atualizar
        r_put = self.client.put("/admin/api/cupons/UNB20", json={"desconto": 25, "quantidade": 10})
        self.assertEqual(r_put.status_code, 200)
        self.assertEqual(bd_module.getCupomDiscount("UNB20"), 25)

        # Deletar
        self.assertEqual(self.client.delete("/admin/api/cupons/UNB20").status_code, 200)
        self.assertEqual(bd_module.getCupomDiscount("UNB20"), 0)

    # ---- Tasks ----
    def test_tasks_gestao_e_devolucao_bot(self):
        self._fazer_login()
        bd_module.createUserBD("241000444", "abc")
        t1 = bd_module.createTaskBD("241000444", "CIC0004", "24M12", "CARLA")
        t2 = bd_module.createTaskBD("241000444", "MAT0025", "35T23", "JOAO")

        self.assertEqual(self.client.get("/admin/api/tasks?matricula=241000444").get_json()["total"], 2)

        r_patch = self.client.patch(f"/admin/api/tasks/{t1}", json={"run": False, "complete": 1})
        self.assertEqual(r_patch.status_code, 200)
        dados_t1 = bd_module.getDadosTaskBD(t1)
        self.assertFalse(dados_t1["run"])
        self.assertEqual(dados_t1["complete"], 1)

        bots_antes = bd_module.getSaldoUserBD("241000444")["bot"]
        self.assertEqual(self.client.delete(f"/admin/api/tasks/{t1}?devolver_bot=true").status_code, 200)
        self.assertEqual(bd_module.getSaldoUserBD("241000444")["bot"], bots_antes + 1)

        self.assertEqual(self.client.delete(f"/admin/api/tasks/{t2}?devolver_bot=false").status_code, 200)
        self.assertEqual(bd_module.getSaldoUserBD("241000444")["bot"], bots_antes + 1)

    # ---- Config & XPaths ----
    def test_config_e_xpaths(self):
        self._fazer_login()
        r_cfg = self.client.put("/admin/api/config", json={"valores": {"BOT_VALUE": "14.5", "TIME_COOLDOWN": "8"}})
        self.assertEqual(r_cfg.status_code, 200)
        self.assertAlmostEqual(config_module.getValorBot(), 14.5)
        self.assertEqual(config_module.getTimeCool(), 8)

        # Tipo inválido -> 400
        self.assertEqual(
            self.client.put("/admin/api/config", json={"valores": {"TIME_COOLDOWN": "abc"}}).status_code,
            400,
        )

        # XPaths: JSON inválido -> 400, chave fora da whitelist -> 400, path traversal -> 400/404, válido -> 200 (write-through Firestore + SQLite)
        self.assertEqual(
            self.client.put("/admin/api/xpaths/xpaths", json={"conteudo": "{invalido"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/admin/api/xpaths/config.txt").status_code,
            400,
        )
        self.assertIn(
            self.client.get("/admin/api/xpaths/..%2Fconfig.txt").status_code,
            (400, 404),
        )
        r_xp = self.client.put("/admin/api/xpaths/xpaths", json={"conteudo": '{"novo": "//div"}'})
        self.assertEqual(r_xp.status_code, 200)
        body_xp = r_xp.get_json()
        self.assertTrue(body_xp["ok"])
        self.assertIsNotNone(body_xp["sincronizado_em"])
        self.assertIsNotNone(body_xp["atualizado_firestore"])
        # Confirmou gravação no Firestore (fonte da verdade) e no cache SQLite
        self.assertEqual(_fake_fs.store["xpaths"]["xpaths"]["dados"], {"novo": "//div"})
        self.assertEqual(bd_module.obter_xpath("xpaths"), {"novo": "//div"})

    def test_xpaths_cache_ttl_fallback_sync_e_rotas_bot(self):
        self._fazer_login()
        _fake_fs.leituras = 0

        # 1. Primeira leitura via rota pública popula o cache SQLite a partir do Firestore
        r1 = self.client.post("/bot-xpaths")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.get_json(), {"botao": "//button"})
        self.assertEqual(_fake_fs.leituras, 1)

        # 2. Segunda leitura com cache quente NÃO consulta o Firestore
        r2 = self.client.post("/bot-xpaths")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json(), {"botao": "//button"})
        self.assertEqual(_fake_fs.leituras, 1)

        # 3. Rota /bot2-xpaths retorna estrutura esperada a partir do Firestore/SQLite
        r_bot2 = self.client.post("/bot2-xpaths")
        self.assertEqual(r_bot2.status_code, 200)
        self.assertEqual(
            r_bot2.get_json(),
            {
                "caminhosPath": [{"type": "id", "value": "username"}],
                "caminhosMetaDados": {"sigaaLink": "https://sigaa.unb.br/"},
            },
        )

        # 4. Alteração direta no Console do Firebase + botão Sincronizar agora no /admin
        _fake_fs.store["xpaths"]["xpaths"]["dados"] = {"botao": "//button[@id='v2']"}
        # Antes de sincronizar (dentro do TTL), continua servindo do SQLite
        self.assertEqual(self.client.post("/bot-xpaths").get_json(), {"botao": "//button"})

        r_sync = self.client.post("/admin/api/xpaths/sincronizar", json={})
        self.assertEqual(r_sync.status_code, 200)
        self.assertTrue(r_sync.get_json()["ok"])
        self.assertEqual(self.client.post("/bot-xpaths").get_json(), {"botao": "//button[@id='v2']"})

        # 5. Expiração do TTL (24h): busca novamente no Firestore
        _fake_fs.store["xpaths"]["xpaths"]["dados"] = {"botao": "//button[@id='v3']"}
        bd_module.XPATH_TTL_SEGUNDOS = 0
        self.assertEqual(self.client.post("/bot-xpaths").get_json(), {"botao": "//button[@id='v3']"})

        # 6. Fallback resiliente: se o Firestore falhar com TTL expirado, serve o último cache válido do SQLite
        def _falhar_firestore(*args, **kwargs):
            raise RuntimeError("Firestore indisponível")

        with patch.object(_fake_fs, "collection", side_effect=_falhar_firestore):
            self.assertEqual(self.client.post("/bot-xpaths").get_json(), {"botao": "//button[@id='v3']"})

    def test_controle_jobs_pix_sqlite_atomico_e_heartbeat(self):
        import pixCode as pix_module

        # 1. Deploy limpo (job novo sem registro prévio) -> adquire e executa imediatamente
        self.assertTrue(bd_module.adquirir_execucao_job("job_novo", intervalo_segundos=1500))
        # Enquanto rodando (lease ativo), outro worker NÃO consegue adquirir
        self.assertFalse(bd_module.adquirir_execucao_job("job_novo", intervalo_segundos=0))

        # 2. Em caso de falha, libera o lease sem avançar ultimo_ts (permite nova tentativa)
        bd_module.finalizar_execucao_job("job_novo", sucesso=False)
        estado = bd_module.obter_estado_job("job_novo")
        self.assertIsNone(estado["rodando_desde"])
        self.assertEqual(estado["ultimo_ts"], 0.0)
        self.assertTrue(bd_module.adquirir_execucao_job("job_novo", intervalo_segundos=1500))

        # 3. Em caso de sucesso, grava ultimo_ts e bloqueia reexecução dentro do intervalo
        bd_module.finalizar_execucao_job("job_novo", sucesso=True)
        self.assertFalse(bd_module.adquirir_execucao_job("job_novo", intervalo_segundos=1500))

        # 4. checkPixTimeControl executa VerifyPaymentPix após expirar e atualiza heartbeat no /admin
        with patch.object(pix_module, "VerifyPaymentPix") as mock_verify:
            # No setUp, 'pix' tem timestamp 1700000000 (bem antigo) -> deve executar
            self.assertTrue(pix_module.checkPixTimeControl(25))
            mock_verify.assert_called_once()
            # Segunda chamada imediata -> bloqueada pelo intervalo de 25 min
            self.assertFalse(pix_module.checkPixTimeControl(25))
            mock_verify.assert_called_once()

        self._fazer_login()
        r_dash = self.client.get("/admin/api/dashboard")
        self.assertEqual(r_dash.status_code, 200)
        tp = r_dash.get_json()["thread_pix"]
        self.assertIsNotNone(tp["ultimo_timestamp"])
        self.assertFalse(tp["rodando"])
        self.assertLess(tp["idade_minutos"], 1.0)

    # ---- Oferta ----
    def test_oferta_status_busca_download_config_e_disparo(self):
        self._fazer_login()
        r_st = self.client.get("/admin/api/oferta/status")
        self.assertEqual(r_st.status_code, 200)
        st = r_st.get_json()
        self.assertEqual(st["total_disciplinas"], 1)
        self.assertIn("modo", st)
        self.assertIn("ano_efetivo", st)
        self.assertIn("semestre_efetivo", st)
        self.assertIn("intervalo_horas", st)
        self.assertIn("coleta", st)

        r_b = self.client.get("/admin/api/oferta/buscar?q=CARLA")
        self.assertEqual(r_b.status_code, 200)
        self.assertEqual(r_b.get_json()["itens"][0]["codigo"], "CIC0004")

        # Download do oferta.json
        r_dl = self.client.get("/admin/api/oferta/download")
        self.assertEqual(r_dl.status_code, 200)
        self.assertIn("attachment", r_dl.headers.get("Content-Disposition", ""))
        self.assertIn("CIC0004", r_dl.get_data(as_text=True))

        # Salvar configurações de oferta via atalho PUT /admin/api/config
        r_cfg = self.client.put(
            "/admin/api/config",
            json={
                "valores": {
                    "OFERTA_MODO": "MANUAL",
                    "OFERTA_ANO": "2027",
                    "OFERTA_SEMESTRE": "2",
                    "OFERTA_INTERVALO_HORAS": "6",
                }
            },
        )
        self.assertEqual(r_cfg.status_code, 200)
        st2 = self.client.get("/admin/api/oferta/status").get_json()
        self.assertEqual(st2["modo"], "MANUAL")
        self.assertEqual(st2["ano_efetivo"], 2027)
        self.assertEqual(st2["semestre_efetivo"], 2)
        self.assertEqual(st2["intervalo_horas"], 6)

        # Semestre inválido -> 400
        r_inv = self.client.put(
            "/admin/api/config",
            json={"valores": {"OFERTA_SEMESTRE": "3"}},
        )
        self.assertEqual(r_inv.status_code, 400)

        # Disparo assíncrono de atualização (mockado) -> 202
        with patch.object(
            oferta_module,
            "dispararAtualizacaoOferta",
            return_value={
                "ok": True,
                "iniciada": True,
                "ja_em_andamento": False,
                "ano": 2027,
                "semestre": 2,
                "mensagem": "Coleta iniciada.",
            },
        ) as mock_disp:
            r_up = self.client.post("/admin/api/oferta/atualizar")
            self.assertEqual(r_up.status_code, 202)
            self.assertTrue(r_up.get_json()["resultado"]["iniciada"])
            mock_disp.assert_called_once_with(origem="admin")

    # ---- Manutenção & Logs ----
    def test_manutencao_backup_reset_e_logs(self):
        self._fazer_login()
        bd_module.createUserBD("251000555", "abc")
        bd_module.createTaskBD("251000555", "CIC0004", "24M12", "CARLA")

        # Backup manual
        r_bk = self.client.post("/admin/api/manutencao/backup")
        self.assertEqual(r_bk.status_code, 201)

        # Reset sem confirmação válida -> 400
        r_r1 = self.client.post("/admin/api/manutencao/reset", json={
            "password": "senhaSuperSegura!",
            "confirmacao": "ERRADO",
            "tabelas": ["tasks"],
        })
        self.assertEqual(r_r1.status_code, 400)

        # Reset com senha errada -> 401
        r_r2 = self.client.post("/admin/api/manutencao/reset", json={
            "password": "errada",
            "confirmacao": "RESETAR",
            "tabelas": ["tasks"],
        })
        self.assertEqual(r_r2.status_code, 401)

        # Reset válido -> limpa tasks e cria backup prévio
        r_r3 = self.client.post("/admin/api/manutencao/reset", json={
            "password": "senhaSuperSegura!",
            "confirmacao": "RESETAR",
            "tabelas": ["tasks"],
        })
        self.assertEqual(r_r3.status_code, 200)
        self.assertEqual(r_r3.get_json()["removidos"]["tasks"], 1)
        self.assertIn("pre_reset_", r_r3.get_json()["backup"]["arquivo"])

        # Logs filtrando por erro_id e timestamp Unix convertido para data legível
        r_logs = self.client.get("/admin/api/logs?nivel=ERROR_UP&busca=abc123erro")
        self.assertEqual(r_logs.status_code, 200)
        itens = r_logs.get_json()["itens"]
        self.assertEqual(len(itens), 1)
        self.assertEqual(itens[0]["level"], "ERROR")

        r_all_logs = self.client.get("/admin/api/logs?nivel=INFO")
        self.assertEqual(r_all_logs.status_code, 200)
        info_itens = r_all_logs.get_json()["itens"]
        self.assertEqual(len(info_itens), 1)
        self.assertRegex(info_itens[0]["timestamp"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


if __name__ == "__main__":
    unittest.main(verbosity=2)
