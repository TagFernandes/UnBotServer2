"""Métricas do /metrics: nenhum rótulo pode depender do que o cliente escreve na requisição."""
import os
import sys
import unittest

PASTA = os.path.dirname(os.path.abspath(__file__))
if PASTA not in sys.path:
    sys.path.insert(0, PASTA)

# Só o app já montado com o Firestore falso. Em processo próprio: a suíte do admin apaga as métricas ao terminar.
from testar_admin import app_module


class MetricasTestCase(unittest.TestCase):
    """Rótulos das métricas sem dados pessoais e sem crescer conforme o que o cliente envia."""

    def setUp(self):
        self.client = app_module.app.test_client()

    def _metricas(self):
        resp = self.client.get("/metrics")
        self.assertEqual(resp.status_code, 200)
        return [l for l in resp.get_data(as_text=True).splitlines() if l.startswith("flask_http_request")]

    def test_matricula_nao_vira_rotulo(self):
        self.client.get("/admin/api/usuarios/231098765")
        linhas = self._metricas()
        self.assertFalse([l for l in linhas if "231098765" in l])
        self.assertTrue([l for l in linhas if 'path="/admin/api/usuarios/<matricula>"' in l])

    def test_url_e_metodo_inventados_nao_criam_series(self):
        self.client.get("/inventada-0")
        antes = len(self._metricas())
        for i in range(1, 30):
            self.assertEqual(self.client.get(f"/inventada-{i}").status_code, 404)
            self.assertEqual(self.client.open("/login", method=f"INVENTADO{i}").status_code, 405)
        linhas = self._metricas()
        self.assertEqual(len(linhas), antes)
        self.assertFalse([l for l in linhas if "inventad" in l.lower()])
        self.assertTrue([l for l in linhas if 'path="(inexistente)"' in l])


if __name__ == "__main__":
    unittest.main()
