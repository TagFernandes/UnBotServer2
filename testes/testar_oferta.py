import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TEST_TMP_DIR = tempfile.mkdtemp(prefix="unbot_test_oferta_")
os.environ["LOKI_ENABLED"] = "false"
os.environ["OTEL_ENABLED"] = "false"
os.environ["LOG_LEVEL"] = "ERROR"
os.environ["DESATIVAR_THREAD_OFERTA"] = "1"
os.environ.setdefault("PROMETHEUS_MULTIPROC_DIR", os.path.join(_TEST_TMP_DIR, "prom"))
os.makedirs(os.environ["PROMETHEUS_MULTIPROC_DIR"], exist_ok=True)

import config as config_module
import ListaOferta as oferta_module


HTML_FORM_SIGAA = """
<html><body>
<form id="formTurma" name="formTurma" method="post" action="/sigaa/public/turmas/listar.jsf">
  <select id="formTurma:inputNivel" name="formTurma:inputNivel">
    <option value="">-- SELECIONE --</option>
    <option value="G">GRADUAÇÃO</option>
    <option value="S">STRICTO SENSU</option>
  </select>
  <select id="formTurma:inputDepto" name="formTurma:inputDepto">
    <option value="0">-- SELECIONE --</option>
    <option value="508">DEPTO CIÊNCIAS DA COMPUTAÇÃO</option>
    <option value="673">CAMPUS UNB GAMA</option>
  </select>
  <input id="formTurma:inputAno" type="text" name="formTurma:inputAno" value="2026" />
  <input type="submit" name="formTurma:j_id_jsp_1370969402_11" value="Buscar" />
  <input type="hidden" name="javax.faces.ViewState" value="j_id1" />
</form>
</body></html>
"""

HTML_RESULTADO_CIC = """
<html><body>
<form id="formTurma"><input type="hidden" name="javax.faces.ViewState" value="j_id2" /></form>
<div id="turmasAbertas">
  <table>
    <tbody>
      <tr class="agrupador">
        <td colspan="7"><span class="tituloDisciplina">CIC0004 - ALGORITMOS E PROGRAMAÇÃO DE COMPUTADORES</span></td>
      </tr>
      <tr class="linhaPar">
        <td class="turma">01</td>
        <td>2026.4</td>
        <td class="nome">CARLA CASTANHO (60h)</td>
        <td>24M34 <img src="info.png"/><span>(05/01/2027 - 10/02/2027)</span></td>
      </tr>
      <tr class="linhaImpar">
        <td class="turma">02</td>
        <td>2026.4</td>
        <td class="nome">ANA PAULA (30h) JOÃO SILVA (30h)</td>
        <td>35T12   6T34 (05/01/2027 - 10/02/2027)</td>
      </tr>
    </tbody>
  </table>
</div>
</body></html>
"""

HTML_RESULTADO_FGA = """
<html><body>
<form id="formTurma"><input type="hidden" name="javax.faces.ViewState" value="j_id3" /></form>
<div id="turmasAbertas">
  <table>
    <tbody>
      <tr class="agrupador">
        <td colspan="7"><span class="tituloDisciplina">FGA0001 - INTRODUÇÃO À ENGENHARIA</span></td>
      </tr>
      <tr class="linhaPar">
        <td class="turma">01</td>
        <td>2026.4</td>
        <td class="nome">PEDRO MENDES (60h)</td>
        <td>24T45</td>
      </tr>
    </tbody>
  </table>
</div>
</body></html>
"""

HTML_VAZIO = """
<html><body>
<form id="formTurma"><input type="hidden" name="javax.faces.ViewState" value="j_id4" /></form>
<p>Não foram encontrados resultados para a busca com estes parâmetros.</p>
</body></html>
"""

HTML_SESSAO_EXPIRADA = """
<html><body>
<script>alert('N\\u00E3o foi poss\\u00CDvel finalizar a opera\\u00E7\\u00E3o, pois a p\\u00E1gina que se est\\u00E1 tentando acessar n\\u00E3o est\\u00E1 mais ativa.');</script>
</body></html>
"""


def _fake_resp(text, url="https://sigaa.unb.br/sigaa/public/turmas/listar.jsf", status=200):
    r = MagicMock()
    r.text = text
    r.url = url
    r.status_code = status
    r.raise_for_status = MagicMock()
    return r


class ListaOfertaTestCase(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_TEST_TMP_DIR, ignore_errors=True)

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="unbot_oferta_case_")
        self._orig_config_path = config_module.ARQUIVO_CONFIG
        self._orig_oferta_file = oferta_module.nome_arquivo
        self._orig_status_file = oferta_module._STATUS_ARQUIVO
        self._orig_lock_file = oferta_module._LOCK_ARQUIVO
        self._orig_pausa = oferta_module.PAUSA_ENTRE_DEPARTAMENTOS

        config_module.ARQUIVO_CONFIG = os.path.join(self.tmp_dir, "config.txt")
        shutil.copy2(self._orig_config_path, config_module.ARQUIVO_CONFIG)

        oferta_module.nome_arquivo = os.path.join(self.tmp_dir, "oferta.json")
        oferta_module._STATUS_ARQUIVO = os.path.join(self.tmp_dir, "status.json")
        oferta_module._LOCK_ARQUIVO = os.path.join(self.tmp_dir, "coleta.lock")
        oferta_module.PAUSA_ENTRE_DEPARTAMENTOS = 0.0

    def tearDown(self):
        config_module.ARQUIVO_CONFIG = self._orig_config_path
        oferta_module.nome_arquivo = self._orig_oferta_file
        oferta_module._STATUS_ARQUIVO = self._orig_status_file
        oferta_module._LOCK_ARQUIVO = self._orig_lock_file
        oferta_module.PAUSA_ENTRE_DEPARTAMENTOS = self._orig_pausa
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    # ---- Regra de Ano/Semestre ----
    def test_regra_semestre_todos_os_meses(self):
        esperado = {
            1: (2025, 4),   # Jan/2026 -> verão 2025.4 (ano menor)
            2: (2026, 1),   # Fev -> 1º semestre
            3: (2026, 1),
            4: (2026, 1),
            5: (2026, 1),   # Mai -> 1º semestre
            6: (2026, 2),   # Jun -> 2º semestre
            7: (2026, 2),
            8: (2026, 2),
            9: (2026, 2),
            10: (2026, 2),  # Out -> 2º semestre
            11: (2026, 4),  # Nov -> verão 2026.4
            12: (2026, 4),  # Dez -> verão 2026.4
        }
        for mes, (ano_esp, sem_esp) in esperado.items():
            res = oferta_module.obter_ano_e_semestre_automatico(datetime(2026, mes, 15))
            self.assertEqual((res["ano"], res["semestre"]), (ano_esp, sem_esp), f"Falha no mês {mes}")

        # Virada Dez/2026 -> Jan/2027 -> Fev/2027
        self.assertEqual(
            oferta_module.obter_ano_e_semestre_automatico(datetime(2026, 12, 14)),
            {"ano": 2026, "semestre": 4},
        )
        self.assertEqual(
            oferta_module.obter_ano_e_semestre_automatico(datetime(2027, 1, 10)),
            {"ano": 2026, "semestre": 4},
        )
        self.assertEqual(
            oferta_module.obter_ano_e_semestre_automatico(datetime(2027, 2, 1)),
            {"ano": 2027, "semestre": 1},
        )

    def test_periodo_efetivo_auto_e_manual(self):
        p_auto = oferta_module.obter_periodo_efetivo(datetime(2026, 12, 14))
        self.assertEqual(p_auto["modo"], "AUTO")
        self.assertEqual(p_auto["ano"], 2026)
        self.assertEqual(p_auto["semestre"], 4)

        config_module.salvar_config({
            "OFERTA_MODO": "MANUAL",
            "OFERTA_ANO": "2027",
            "OFERTA_SEMESTRE": "1",
        })
        p_man = oferta_module.obter_periodo_efetivo(datetime(2026, 12, 14))
        self.assertEqual(p_man["modo"], "MANUAL")
        self.assertEqual(p_man["ano"], 2027)
        self.assertEqual(p_man["semestre"], 1)
        self.assertEqual(p_man["ano_automatico"], 2026)
        self.assertEqual(p_man["semestre_automatico"], 4)

    # ---- Parser HTML ----
    def test_extrair_disciplinas_html(self):
        dados = oferta_module.extrair_disciplinas_html(HTML_RESULTADO_CIC)
        self.assertIn("CIC0004", dados)
        self.assertEqual(dados["CIC0004"]["Nome da Disciplina"], "ALGORITMOS E PROGRAMAÇÃO DE COMPUTADORES")
        self.assertEqual(dados["CIC0004"]["Turma 01"]["Professor"], "CARLA CASTANHO")
        self.assertEqual(dados["CIC0004"]["Turma 01"]["Horario"], "24M34")
        self.assertEqual(dados["CIC0004"]["Turma 02"]["Professor"], "ANA PAULA e JOÃO SILVA")
        self.assertEqual(dados["CIC0004"]["Turma 02"]["Horario"], "35T12 6T34")

    # ---- Coletor HTTP (mocks) ----
    def test_coleta_sucesso_e_verify_materia(self):
        fake_session = MagicMock()
        fake_session.get.side_effect = [
            _fake_resp("<html>home</html>", url="https://sigaa.unb.br/sigaa/public/home.jsf"),
            _fake_resp(HTML_FORM_SIGAA),
        ]
        fake_session.post.side_effect = [
            _fake_resp(HTML_RESULTADO_CIC),
            _fake_resp(HTML_RESULTADO_FGA),
        ]

        with patch("ListaOferta.requests.Session", return_value=fake_session):
            res = oferta_module.coletarOfertaSIGAA(origem="teste")

        self.assertTrue(res["ok"])
        self.assertTrue(res["atualizado"])
        self.assertEqual(res["disciplinas"], 2)
        self.assertEqual(res["departamentos_com_erro"], 0)
        self.assertTrue(os.path.exists(oferta_module.nome_arquivo))

        # Valida verifyMateria em cima do arquivo gerado
        m1 = oferta_module.verifyMateria("CIC0004", "24M34", "CARLA")
        self.assertIsInstance(m1, dict)
        self.assertEqual(m1["Turma"], "01")
        self.assertEqual(m1["Professor"], "CARLA CASTANHO")

        m2 = oferta_module.verifyMateria("CIC0004", "35T12  6T34", "ANA PAULA")
        self.assertIsInstance(m2, dict)
        self.assertEqual(m2["Turma"], "02")
        self.assertEqual(m2["Professor"], "ANA PAULA")

        m3 = oferta_module.verifyMateria("FGA0001", "", "PEDRO")
        self.assertIsInstance(m3, dict)
        self.assertEqual(m3["Turma"], "01")

    def test_coleta_renova_sessao_expirada_e_tolera_erro_em_departamento(self):
        fake_session = MagicMock()
        # 1ª abertura + 1 reabertura por sessão expirada + 1 reabertura por timeout
        fake_session.get.side_effect = [
            _fake_resp("<html>home</html>"),
            _fake_resp(HTML_FORM_SIGAA),
            _fake_resp("<html>home</html>"),
            _fake_resp(HTML_FORM_SIGAA),
            _fake_resp("<html>home</html>"),
            _fake_resp(HTML_FORM_SIGAA),
        ]
        fake_session.post.side_effect = [
            _fake_resp(HTML_SESSAO_EXPIRADA),          # Depto 508 tentativa 1 -> sessão expirada
            _fake_resp(HTML_RESULTADO_CIC),            # Depto 508 tentativa 2 -> sucesso
            requests.exceptions.Timeout("timeout 1"),  # Depto 673 tentativa 1 -> falha
            requests.exceptions.Timeout("timeout 2"),  # Depto 673 tentativa 2 -> falha (segue sem abortar)
        ]

        with patch("ListaOferta.requests.Session", return_value=fake_session):
            res = oferta_module.coletarOfertaSIGAA(origem="teste")

        self.assertTrue(res["ok"])
        self.assertEqual(res["disciplinas"], 1)
        self.assertEqual(res["departamentos_com_erro"], 1)
        salvo = oferta_module.carregarOferta()
        self.assertIn("CIC0004", salvo)

    def test_coleta_vazia_preserva_arquivo_anterior(self):
        antigo = {"MAT0025": {"Nome da Disciplina": "CÁLCULO 1"}}
        with open(oferta_module.nome_arquivo, "w", encoding="utf-8") as f:
            json.dump(antigo, f, ensure_ascii=False)

        fake_session = MagicMock()
        fake_session.get.side_effect = [
            _fake_resp("<html>home</html>"),
            _fake_resp(HTML_FORM_SIGAA),
        ]
        fake_session.post.side_effect = [
            _fake_resp(HTML_VAZIO),
            _fake_resp(HTML_VAZIO),
        ]

        with patch("ListaOferta.requests.Session", return_value=fake_session):
            res = oferta_module.coletarOfertaSIGAA(origem="teste")

        self.assertFalse(res["ok"])
        self.assertFalse(res["atualizado"])
        self.assertEqual(oferta_module.carregarOferta(), antigo)

    def test_normalizar_nome_prof_nao_trunca_letra_e_minuscula(self):
        self.assertEqual(oferta_module.normalizarNomeProf("Pedro Mendes"), "Pedro Mendes")
        self.assertEqual(oferta_module.normalizarNomeProf("José Pereira e Maria Clara"), "José Pereira")
        self.assertEqual(oferta_module.normalizarNomeProf("CARLA de SOUZA"), "CARLA de SOUZA")

    def test_coleta_parcial_com_muitos_erros_preserva_arquivo_anterior(self):
        antigo = {"MAT0025": {"Nome da Disciplina": "CÁLCULO 1"}}
        with open(oferta_module.nome_arquivo, "w", encoding="utf-8") as f:
            json.dump(antigo, f, ensure_ascii=False)

        html_6_deptos = """
        <html><body>
        <form id="formTurma" name="formTurma" method="post" action="/sigaa/public/turmas/listar.jsf">
          <select id="formTurma:inputNivel"><option value="G">GRADUAÇÃO</option></select>
          <select id="formTurma:inputDepto">
            <option value="1">D1</option><option value="2">D2</option><option value="3">D3</option>
            <option value="4">D4</option><option value="5">D5</option><option value="6">D6</option>
          </select>
          <input type="submit" name="formTurma:btn" value="Buscar" />
          <input type="hidden" name="javax.faces.ViewState" value="j_id1" />
        </form></body></html>
        """
        fake_session = MagicMock()
        fake_session.get.side_effect = [_fake_resp("<html>home</html>"), _fake_resp(html_6_deptos)] * 10
        # 1 sucesso + 5 timeouts (2 tentativas cada = 10 exceções) -> 83% erro > 30%
        fake_session.post.side_effect = (
            [_fake_resp(HTML_RESULTADO_CIC)]
            + [requests.exceptions.Timeout("falha")] * 10
        )

        with patch("ListaOferta.requests.Session", return_value=fake_session):
            res = oferta_module.coletarOfertaSIGAA(origem="teste")

        self.assertFalse(res["ok"])
        self.assertFalse(res["atualizado"])
        self.assertEqual(oferta_module.carregarOferta(), antigo)


if __name__ == "__main__":
    unittest.main(verbosity=2)
