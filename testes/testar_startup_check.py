import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import startup_check


def _gerar_pem_teste() -> str:
    chave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_bytes = chave.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return pem_bytes.decode("utf-8")


_PEM_VALIDO = _gerar_pem_teste()
_PEM_ESCAPADO = _PEM_VALIDO.replace("\n", "\\n")


class _FakeFirestoreOk:
    def __init__(self):
        self.chamadas = 0

    def collection(self, nome):
        self.chamadas += 1
        q = MagicMock()
        q.limit.return_value.stream.return_value = iter([])
        return q


class _FakeFirestoreErro:
    def collection(self, nome):
        raise RuntimeError("Falha simulada no Firestore")


class StartupCheckUnitTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="unbot_startup_check_")
        self.config_path = os.path.join(self.tmp_dir, "config.txt")
        self.oferta_path = os.path.join(self.tmp_dir, "oferta.json")
        self.sqlite_path = os.path.join(self.tmp_dir, "data", "unbot.db")
        self.log_dir = os.path.join(self.tmp_dir, "logs")
        self.prom_dir = os.path.join(self.tmp_dir, "prom")
        self.boot_state_path = os.path.join(self.tmp_dir, "data", ".ultimo_boot_diagnostico.json")

        os.makedirs(os.path.dirname(self.sqlite_path), exist_ok=True)
        conn = sqlite3.connect(self.sqlite_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE controle_jobs (job TEXT PRIMARY KEY, ultimo_ts REAL, rodando_desde REAL, worker_pid INTEGER)")
        conn.execute("CREATE TABLE xpaths_cache (chave TEXT PRIMARY KEY, conteudo_json TEXT, sincronizado_em REAL, atualizado_firestore TEXT)")
        conn.execute("INSERT INTO xpaths_cache VALUES ('xpaths', '{}', 1700000000, '2026-01-01')")
        conn.commit()
        conn.close()

        shutil.copy2(os.path.join(ROOT, "config.txt"), self.config_path)
        with open(self.oferta_path, "w", encoding="utf-8") as f:
            json.dump({"CIC0004": {"Nome da Disciplina": "ALGORITMOS"}}, f)

        self.env_valido = {
            "JWT_SECRET_KEY": "segredo-jwt-muito-forte-com-mais-de-32-caracteres-1234",
            "ADMIN_USER": "admin",
            "ADMIN_PASSWORD": "senha-admin-forte-999",
            "FIREBASE_PROJECT_ID": "projeto-teste-unbot",
            "FIREBASE_CLIENT_EMAIL": "bot@projeto-teste-unbot.iam.gserviceaccount.com",
            "FIREBASE_PRIVATE_KEY": _PEM_ESCAPADO,
            "AUTH_TOKEN_PAGSEGURO": "PAGBANK_TOKEN_SECRETO_NAO_VAZAR_9876543210",
            "STRIPE_SECRET_KEY": "rk_live_SEGREDO_STRIPE_NAO_VAZAR_1234567890",
            "STRIPE_WEBHOOK_SECRET": "whsec_SEGREDO_WEBHOOK_NAO_VAZAR_1234567890",
            "SQLITE_PATH": self.sqlite_path,
            "LOG_DIR": self.log_dir,
            "PROMETHEUS_MULTIPROC_DIR": self.prom_dir,
            "STARTUP_CHECK_STATE_PATH": self.boot_state_path,
            "LOKI_ENABLED": "false",
            "OTEL_ENABLED": "false",
            "ENVIRONMENT": "production",
        }

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _executar(self, modo="boot", env_extra=None, db_client=None, **kwargs):
        env = dict(self.env_valido)
        if env_extra:
            for k, v in env_extra.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        with patch.dict(os.environ, env, clear=True):
            return startup_check.executar_checagens(
                modo=modo,
                contexto="teste",
                db_client=db_client,
                caminho_config=self.config_path,
                caminho_oferta=self.oferta_path,
                carregar_env=False,
                **kwargs,
            )

    def _item(self, relatorio, check_id):
        for it in relatorio["itens"]:
            if it["id"] == check_id:
                return it
        self.fail(f"Item {check_id!r} não encontrado no relatório.")

    def test_boot_aprovado_persiste_ultimo_boot_e_nao_vaza_segredos(self):
        fake_fs = _FakeFirestoreOk()
        rel = self._executar(modo="boot", db_client=fake_fs)

        self.assertTrue(rel["aprovado_boot"])
        self.assertEqual(rel["erros_bloqueantes"], 0)
        self.assertEqual(rel["status_geral"], "ok")
        self.assertEqual(fake_fs.chamadas, 1)

        # Persiste e lê o último boot
        with patch.dict(os.environ, self.env_valido, clear=True):
            lido = startup_check.ler_ultimo_boot()
        self.assertIsNotNone(lido)
        self.assertEqual(lido["contexto"], "teste")
        self.assertTrue(lido["aprovado_boot"])

        # Nenhum segredo pode vazar em JSON nem no texto formatado
        dump_json = json.dumps(rel, ensure_ascii=False)
        dump_txt = startup_check.formatar_relatorio_texto(rel)
        for segredo in (
            self.env_valido["JWT_SECRET_KEY"],
            self.env_valido["ADMIN_PASSWORD"],
            self.env_valido["AUTH_TOKEN_PAGSEGURO"],
            self.env_valido["STRIPE_SECRET_KEY"],
            self.env_valido["STRIPE_WEBHOOK_SECRET"],
            "BEGIN PRIVATE KEY",
        ):
            self.assertNotIn(segredo, dump_json)
            self.assertNotIn(segredo, dump_txt)

    def test_erros_bloqueantes_individuais(self):
        fake_fs = _FakeFirestoreOk()

        # 1. JWT_SECRET_KEY ausente
        rel = self._executar(env_extra={"JWT_SECRET_KEY": ""}, db_client=fake_fs, persistir_boot=False)
        self.assertFalse(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "env_jwt")["status"], "erro")

        # 2. ADMIN_PASSWORD ausente
        rel = self._executar(env_extra={"ADMIN_PASSWORD": ""}, db_client=fake_fs, persistir_boot=False)
        self.assertFalse(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "env_admin")["status"], "erro")

        # 3. AUTH_TOKEN_PAGSEGURO ausente
        rel = self._executar(env_extra={"AUTH_TOKEN_PAGSEGURO": ""}, db_client=fake_fs, persistir_boot=False)
        self.assertFalse(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "env_pagbank")["status"], "erro")

        # 4. FIREBASE_PRIVATE_KEY inválida
        rel = self._executar(
            env_extra={"FIREBASE_PRIVATE_KEY": "chave-invalida"},
            db_client=fake_fs,
            persistir_boot=False,
        )
        self.assertFalse(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "env_firebase")["status"], "erro")

        # 5. Firestore falha na leitura do boot
        rel = self._executar(db_client=_FakeFirestoreErro(), persistir_boot=False)
        self.assertFalse(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "ext_firestore")["status"], "erro")

        # 6. Parâmetro numérico/URL inválido
        rel = self._executar(
            env_extra={"PIX_EXPIRACAO_SEGUNDOS": "nao_numero", "PIX_NOTIFICATION_URL": "ftp://errado"},
            db_client=fake_fs,
            persistir_boot=False,
        )
        self.assertFalse(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "env_parametros")["status"], "erro")

    def test_stripe_bloqueante_quando_ativo_e_aviso_quando_fallback(self):
        fake_fs = _FakeFirestoreOk()

        # Com PIX_GATEWAY=PAGBANK (padrão do config.txt copiado), Stripe ausente -> aviso (não bloqueia)
        rel = self._executar(
            env_extra={"STRIPE_SECRET_KEY": "", "STRIPE_WEBHOOK_SECRET": ""},
            db_client=fake_fs,
            persistir_boot=False,
        )
        self.assertTrue(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "env_stripe")["status"], "aviso")

        # Alterando PIX_GATEWAY=STRIPE, Stripe ausente -> erro bloqueante
        with open(self.config_path, "r", encoding="utf-8") as f:
            conteudo = f.read().replace("PIX_GATEWAY=PAGBANK", "PIX_GATEWAY=STRIPE")
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write(conteudo)

        rel = self._executar(
            env_extra={"STRIPE_SECRET_KEY": "", "STRIPE_WEBHOOK_SECRET": ""},
            db_client=fake_fs,
            persistir_boot=False,
        )
        self.assertFalse(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "env_stripe")["status"], "erro")
        self.assertTrue(self._item(rel, "env_stripe")["bloqueante"])

    def test_config_txt_invalido_bloqueia_boot(self):
        fake_fs = _FakeFirestoreOk()
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write("BOT_VALUE=invalido\nOFERTA_SEMESTRE=9\n")

        rel = self._executar(db_client=fake_fs, persistir_boot=False)
        self.assertFalse(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "config_txt")["status"], "erro")

    def test_oferta_corrompida_bloqueia_mas_ausente_gera_aviso(self):
        fake_fs = _FakeFirestoreOk()

        os.remove(self.oferta_path)
        rel = self._executar(db_client=fake_fs, persistir_boot=False)
        self.assertTrue(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "storage_arquivos")["status"], "aviso")

        with open(self.oferta_path, "w", encoding="utf-8") as f:
            f.write("{json invalido")
        rel = self._executar(db_client=fake_fs, persistir_boot=False)
        self.assertFalse(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "storage_arquivos")["status"], "erro")

    def test_avisos_nao_bloqueantes(self):
        fake_fs = _FakeFirestoreOk()
        rel = self._executar(
            env_extra={
                "JWT_SECRET_KEY": "curto123",
                "STRIPE_SECRET_KEY": "sk_test_1234567890",
                "ENVIRONMENT": "production",
            },
            db_client=fake_fs,
            persistir_boot=False,
        )
        self.assertTrue(rel["aprovado_boot"])
        self.assertEqual(self._item(rel, "env_jwt")["status"], "aviso")
        self.assertEqual(self._item(rel, "env_stripe")["status"], "aviso")

    def test_modo_local_faz_zero_leituras_no_firestore(self):
        fake_fs = _FakeFirestoreOk()
        rel = self._executar(modo="local", db_client=fake_fs)
        self.assertEqual(fake_fs.chamadas, 0)
        self.assertEqual(self._item(rel, "ext_firestore")["status"], "nao_testado")
        self.assertEqual(self._item(rel, "ext_pagbank")["status"], "nao_testado")
        self.assertEqual(self._item(rel, "ext_stripe")["status"], "nao_testado")
        self.assertEqual(self._item(rel, "ext_sigaa")["status"], "nao_testado")

    def test_modo_online_executa_todas_integracoes_mockadas(self):
        fake_fs = _FakeFirestoreOk()

        def _fake_get(url, **kwargs):
            resp = MagicMock()
            if "pagseguro.com" in url:
                resp.status_code = 404  # token aceito para pedido inexistente
            elif "api.stripe.com" in url:
                resp.status_code = 200
            elif "sigaa.unb.br" in url:
                resp.status_code = 200
            else:
                resp.status_code = 200
            return resp

        with patch("requests.get", side_effect=_fake_get):
            rel = self._executar(modo="online", db_client=fake_fs)

        self.assertEqual(fake_fs.chamadas, 1)
        self.assertEqual(self._item(rel, "ext_firestore")["status"], "ok")
        self.assertEqual(self._item(rel, "ext_pagbank")["status"], "ok")
        self.assertEqual(self._item(rel, "ext_stripe")["status"], "ok")
        self.assertEqual(self._item(rel, "ext_sigaa")["status"], "ok")
        self.assertEqual(self._item(rel, "ext_observabilidade")["status"], "ok")

    def test_validar_inicializacao_ou_sair_aborta_com_exit_1_e_respeita_skip(self):
        env_falho = dict(self.env_valido, JWT_SECRET_KEY="")
        with patch.dict(os.environ, env_falho, clear=True):
            with patch.object(startup_check.caminhos, "config", return_value=self.config_path), \
                 patch.object(startup_check.caminhos, "oferta", return_value=self.oferta_path):
                with self.assertRaises(SystemExit) as ctx:
                    startup_check.validar_inicializacao_ou_sair(
                        contexto="teste",
                        db_client=_FakeFirestoreOk(),
                    )
                self.assertEqual(ctx.exception.code, 1)

        env_skip = dict(env_falho, SKIP_STARTUP_CHECK="1")
        with patch.dict(os.environ, env_skip, clear=True):
            res = startup_check.validar_inicializacao_ou_sair(contexto="teste")
            self.assertIsNone(res)

    def test_gunicorn_on_starting_chama_validar_inicializacao(self):
        import importlib.util
        import types

        # `gunicorn` depende de `fcntl` no Linux; mockamos `gunicorn.glogging` se necessário no Windows
        fake_gunicorn = types.ModuleType("gunicorn")
        fake_glogging = types.ModuleType("gunicorn.glogging")
        fake_glogging.Logger = type("Logger", (), {"access": lambda self, *a, **k: None})
        fake_gunicorn.glogging = fake_glogging

        with patch.dict(sys.modules, {"gunicorn": fake_gunicorn, "gunicorn.glogging": fake_glogging}):
            spec = importlib.util.spec_from_file_location("gunicorn_conf_mod", os.path.join(ROOT, "gunicorn.conf.py"))
            gconf = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(gconf)

        # Roda num processo filho, para o master não carregar o gRPC antes de criar os workers
        rastro = os.path.join(self.prom_dir, "..", "rastro_on_starting.txt")

        def aprovar(**kwargs):
            with open(rastro, "w", encoding="utf-8") as f:
                f.write(f"{os.getpid()} {kwargs['contexto']}")

        gconf.PROMETHEUS_MULTIPROC_DIR = self.prom_dir
        with patch.object(startup_check, "validar_inicializacao_ou_sair", side_effect=aprovar):
            gconf.on_starting(MagicMock())
        with open(rastro, encoding="utf-8") as f:
            pid, contexto = f.read().split()
        os.remove(rastro)
        self.assertEqual(contexto, "gunicorn")
        self.assertNotEqual(int(pid), os.getpid())

        # Reprovada ou com falha inesperada: o master encerra sem subir workers
        for falha in (SystemExit(1), RuntimeError("simulado")):
            with patch.object(startup_check, "validar_inicializacao_ou_sair", side_effect=falha), \
                 self.assertRaises(SystemExit) as ctx:
                gconf.on_starting(MagicMock())
            self.assertEqual(ctx.exception.code, 1)


class AdminDiagnosticoEndpointTestCase(unittest.TestCase):
    """Valida endpoints /admin/api/diagnostico e /admin/api/diagnostico/online."""

    def test_endpoints_diagnostico_e_cooldown(self):
        # Reaproveita o app já inicializado com mocks de testar_admin
        import testes.testar_admin as ta

        client = ta.app_module.app.test_client()

        # Sem autenticação -> 401
        resp_unauth = client.get("/admin/api/diagnostico")
        self.assertEqual(resp_unauth.status_code, 401)

        with ta.app_module.app.app_context():
            token = ta.create_access_token(
                identity="admin",
                additional_claims={"role": "admin"},
            )
        headers = {"Authorization": f"Bearer {token}"}

        # Reset cooldown antes do teste
        ta.admin_module._diagnostico_online_ultimo_ts = 0.0
        ta._fake_fs.leituras = 0

        # GET /admin/api/diagnostico -> local, 0 leituras Firestore
        resp_local = client.get("/admin/api/diagnostico", headers=headers)
        self.assertEqual(resp_local.status_code, 200)
        dados_local = resp_local.get_json()
        self.assertEqual(dados_local["diagnostico"]["modo"], "local")
        self.assertEqual(ta._fake_fs.leituras, 0)
        self.assertIn("ultimo_boot", dados_local)

        # POST /admin/api/diagnostico/online -> executa online com 1 leitura no Firestore
        fake_resp = MagicMock(status_code=200)
        with patch("requests.get", return_value=fake_resp):
            resp_online = client.post("/admin/api/diagnostico/online", headers=headers)
        self.assertEqual(resp_online.status_code, 200)
        dados_online = resp_online.get_json()
        self.assertEqual(dados_online["diagnostico"]["modo"], "online")
        self.assertEqual(ta._fake_fs.leituras, 1)

        # Chamada imediata seguinte -> bloqueada por cooldown (429)
        resp_cooldown = client.post("/admin/api/diagnostico/online", headers=headers)
        self.assertEqual(resp_cooldown.status_code, 429)
        self.assertGreater(resp_cooldown.get_json()["cooldown_restante_segundos"], 0)

        # Página /admin contém a nova aba Diagnóstico
        resp_html = client.get("/admin")
        self.assertEqual(resp_html.status_code, 200)
        html = resp_html.get_data(as_text=True)
        self.assertIn("Diagnóstico &amp; Inicialização", html)
        self.assertIn("executarDiagnosticoOnline()", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
