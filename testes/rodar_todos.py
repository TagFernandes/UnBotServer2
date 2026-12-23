#!/usr/bin/env python3
"""Roda todas as suítes ao mesmo tempo, cada uma em seu processo (os mocks de módulo não se misturam).

Sai com erro se qualquer uma falhar. Uso: python testes/rodar_todos.py
"""
import glob
import os
import subprocess
import sys
import tempfile
import time

PASTA = os.path.dirname(os.path.abspath(__file__))
RAIZ = os.path.dirname(PASTA)
LIMITE_SEGUNDOS = 300
# Variáveis de um servidor real nunca chegam aos testes.
HERDADAS = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "VIRTUAL_ENV", "SYSTEMROOT")


def main():
    suites = sorted(glob.glob(os.path.join(PASTA, "testar_*.py")))
    if not suites:
        sys.exit("Nenhuma suíte encontrada.")
    inicio = time.monotonic()
    falhas = []
    with tempfile.TemporaryDirectory(prefix="unbot_testes_") as temporaria:
        processos = []
        for suite in suites:
            nome = os.path.basename(suite)[:-3]
            pasta = os.path.join(temporaria, nome)
            os.makedirs(pasta)
            ambiente = {k: os.environ[k] for k in HERDADAS if k in os.environ}
            ambiente.update(TMPDIR=pasta, LOG_DIR=os.path.join(pasta, "logs"), PYTHONDONTWRITEBYTECODE="1")
            saida = open(os.path.join(temporaria, nome + ".log"), "w+", encoding="utf-8")
            processos.append((nome, saida, subprocess.Popen(
                [sys.executable, suite], cwd=RAIZ, env=ambiente, stdout=saida, stderr=subprocess.STDOUT)))
        for nome, saida, processo in processos:
            try:
                codigo = processo.wait(timeout=max(1, LIMITE_SEGUNDOS - (time.monotonic() - inicio)))
            except subprocess.TimeoutExpired:
                processo.kill()
                processo.wait()
                codigo = "tempo esgotado"
            saida.seek(0)
            texto = saida.read()
            saida.close()
            resumo = next((l for l in texto.splitlines() if l.startswith("Ran ")), "")
            print(f"{'OK    ' if codigo == 0 else 'FALHOU'} {nome} {resumo}".rstrip())
            if codigo != 0:
                falhas.append(nome)
                print(texto)
    print(f"{len(suites) - len(falhas)}/{len(suites)} suítes passaram em {time.monotonic() - inicio:.1f}s")
    sys.exit(1 if falhas else 0)


if __name__ == "__main__":
    main()
