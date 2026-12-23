"""Dados fora do código (DATA_DIR) e máscara de dados pessoais no stdout."""
import json
import logging
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="unbot_test_conteiner_")
os.environ["LOKI_ENABLED"] = "false"
os.environ["OTEL_ENABLED"] = "false"
os.environ["LOG_LEVEL"] = "CRITICAL"
os.environ["LOG_DIR"] = os.path.join(_TMP, "logs")
os.environ["PROMETHEUS_MULTIPROC_DIR"] = os.path.join(_TMP, "prom")
os.makedirs(os.environ["PROMETHEUS_MULTIPROC_DIR"], exist_ok=True)

import caminhos
import mascara
import startup_check
import telemetria


def _ler(caminho):
    with open(caminho, encoding="utf-8") as f:
        return f.read()


class CaminhosTestCase(unittest.TestCase):
    def setUp(self):
        self.dados = tempfile.mkdtemp(dir=_TMP)
        ambiente = patch.dict(os.environ)
        ambiente.start()
        self.addCleanup(ambiente.stop)
        for nome in ("DATA_DIR", "SQLITE_PATH", "LOG_DIR", "STARTUP_CHECK_STATE_PATH"):
            os.environ.pop(nome, None)

    def test_sem_data_dir_mantem_os_caminhos_de_sempre(self):
        self.assertEqual(caminhos.config(), os.path.join(ROOT, "config.txt"))
        self.assertEqual(caminhos.oferta(), os.path.join(ROOT, "oferta.json"))
        self.assertEqual(caminhos.sqlite(), os.path.join(ROOT, "data", "unbot.db"))
        self.assertEqual(caminhos.backups(), os.path.join(ROOT, "data", "backups"))
        self.assertEqual(caminhos.logs(), os.path.join(ROOT, "logs"))
        antes = _ler(caminhos.config())
        self.assertEqual(caminhos.preparar_config(), [])
        self.assertEqual(_ler(caminhos.config()), antes)

    def test_com_data_dir_tudo_vai_para_a_pasta(self):
        os.environ["DATA_DIR"] = self.dados
        for caminho in (caminhos.config(), caminhos.oferta(), caminhos.sqlite(), caminhos.backups(),
                        caminhos.logs(), startup_check._obter_caminho_ultimo_boot()):
            self.assertEqual(os.path.dirname(caminho), self.dados)

    def test_variaveis_especificas_continuam_valendo(self):
        os.environ.update(DATA_DIR=self.dados, SQLITE_PATH="/outro/banco.db", LOG_DIR="/outro/logs")
        self.assertEqual(caminhos.sqlite(), "/outro/banco.db")
        self.assertEqual(caminhos.logs(), "/outro/logs")

    def test_primeiro_boot_copia_o_config(self):
        os.environ["DATA_DIR"] = os.path.join(self.dados, "nova")
        self.assertIn("BOT_VALUE", caminhos.preparar_config())
        self.assertEqual(_ler(caminhos.config()), _ler(caminhos.CONFIG_ORIGINAL))

    def test_valor_editado_e_preservado_e_chave_nova_entra_com_comentario(self):
        os.environ["DATA_DIR"] = self.dados
        original = _ler(caminhos.CONFIG_ORIGINAL)
        editado = original.replace("BOT_VALUE=9.9", "BOT_VALUE=12.5")
        sem_gateway = "\n".join(l for l in editado.splitlines() if "PIX_GATEWAY" not in l and "Gateway ativo" not in l)
        with open(caminhos.config(), "w", encoding="utf-8") as f:
            f.write(sem_gateway)
        self.assertEqual(caminhos.preparar_config(), ["PIX_GATEWAY"])
        final = _ler(caminhos.config())
        self.assertIn("BOT_VALUE=12.5", final)
        self.assertNotIn("BOT_VALUE=9.9", final)
        self.assertRegex(final, r"# Gateway ativo[^\n]*\nPIX_GATEWAY=PAGBANK\n")
        self.assertEqual(caminhos.preparar_config(), [])
        self.assertEqual(_ler(caminhos.config()), final)

    def test_checagem_de_boot_olha_o_config_de_data_dir(self):
        os.environ["DATA_DIR"] = self.dados
        with open(caminhos.config(), "w", encoding="utf-8") as f:
            f.write(_ler(caminhos.CONFIG_ORIGINAL).replace("PIX_GATEWAY=PAGBANK", "PIX_GATEWAY=STRIPE"))
        _, gateway = startup_check.checar_config_txt()
        self.assertEqual(gateway, "STRIPE")


class MascaraTestCase(unittest.TestCase):
    PESSOAIS = ("231012345", "12345678901", "123.456.789-01", "01022003", "203.0.113.77", "2001:db8::1f",
                "maria.teste@exemplo.com", "Maria da Silva")

    def _registro(self):
        try:
            raise RuntimeError("falha para 231012345 em 203.0.113.77")
        except RuntimeError:
            info = sys.exc_info()
        registro = logging.LogRecord(
            "UnBot-Server", logging.ERROR, __file__, 1,
            "Usuário %s (CPF %s / %s, nasc. %s) IP %s e %s, unbot-card-%s-1766500000-ab12cd",
            ("231012345", "12345678901", "123.456.789-01", "01022003", "203.0.113.77", "2001:db8::1f", "231012345"),
            info,
        )
        registro.usuario = "231012345"
        registro.ip = "203.0.113.77"
        registro.endpoint = "/admin/api/usuarios/231012345"
        registro.resposta = json.dumps({"customer": {"name": "Maria da Silva", "email": "maria.teste@exemplo.com",
                                                     "tax_id": "12345678901"}, "code": "10"})
        registro.contexto = {"matricula": 231012345, "itens": ["231012345", 7]}
        registro.trace_id = "0af7651916cd43dd8448eb211c80319c"
        registro.status = 401
        registro.duracao_ms = 12.5
        return registro

    def test_stdout_nao_tem_dado_pessoal(self):
        saida = telemetria.JsonConsoleFormatter(mascarar=True).format(self._registro())
        for valor in self.PESSOAIS:
            self.assertNotIn(valor, saida)

    def test_dados_tecnicos_continuam_visiveis(self):
        dados = json.loads(telemetria.JsonConsoleFormatter(mascarar=True).format(self._registro()))
        self.assertEqual(dados["trace_id"], "0af7651916cd43dd8448eb211c80319c")
        self.assertEqual((dados["status"], dados["duracao_ms"], dados["level"]), (401, 12.5, "ERROR"))
        self.assertIn("1766500000-ab12cd", dados["message"])
        self.assertIn("RuntimeError", dados["stacktrace"])
        self.assertEqual(mascara.texto("coleta às 12:30:45 de 2026-12-23, versão 2.0"),
                         "coleta às 12:30:45 de 2026-12-23, versão 2.0")

    def test_resposta_cortada_no_meio_do_nome(self):
        self.assertNotIn("Maria", mascara.texto('{"customer": {"name": "Maria da Sil'))

    def test_arquivo_local_continua_completo(self):
        self.assertIn("231012345", telemetria.JsonConsoleFormatter().format(self._registro()))


if __name__ == "__main__":
    unittest.main()
