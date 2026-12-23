#!/usr/bin/env python3
"""Sobe a imagem com o compose.yaml de produção, sem internet e com credenciais falsas, e confere o contêiner.

Uso: python3 ops/testar_imagem.py [imagem]   (padrão: unbot-server:local)
Usa um projeto Compose próprio e o apaga no fim, com o volume; não toca no ambiente de desenvolvimento.
"""
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGEM = sys.argv[1] if len(sys.argv) > 1 else "unbot-server:local"
PROJETO = f"unbot-teste-{os.getpid()}"
# $ e # são os caracteres que o Compose poderia interpretar no .env.
SENHA_ADMIN = "aA1$HOME#" + secrets.token_hex(12)
MATRICULA, IP = "231012345", "203.0.113.77"

# Roda dentro do contêiner: a rede do teste não tem portas nem internet.
CLIENTE = r"""
import json, sys, urllib.error, urllib.request
pedido = json.load(sys.stdin)
req = urllib.request.Request("http://127.0.0.1:5000" + pedido["rota"], method=pedido["metodo"],
    data=json.dumps(pedido["corpo"]).encode() if pedido["corpo"] is not None else None,
    headers={"Content-Type": "application/json", **pedido["cabecalhos"]})
try:
    r = urllib.request.urlopen(req, timeout=15)
except urllib.error.HTTPError as erro:
    r = erro
print(json.dumps({"status": r.status, "cookie": r.headers.get("Set-Cookie") or "", "corpo": r.read().decode()}))
"""


def main():
    with tempfile.TemporaryDirectory(prefix="unbot-imagem-") as pasta:
        env = os.path.join(pasta, "env")
        chave = subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
                               check=True, capture_output=True, text=True).stdout
        with open(env, "w", encoding="utf-8") as f:
            os.chmod(env, 0o600)
            f.write("\n".join([
                f"JWT_SECRET_KEY={secrets.token_hex(32)}", "ADMIN_USER=admin", f"ADMIN_PASSWORD='{SENHA_ADMIN}'",
                "AUTH_TOKEN_PAGSEGURO=token-falso-0123456789abcdef", "FIREBASE_PROJECT_ID=projeto-falso",
                "FIREBASE_CLIENT_EMAIL=teste@projeto-falso.iam.gserviceaccount.com",
                "FIREBASE_PRIVATE_KEY='" + chave.replace("\n", "\\n") + "'"]) + "\n")
        ambiente = {**os.environ, "UNBOT_ENV_FILE": env, "UNBOT_IMAGE": IMAGEM}

        def compose(*args, entrada=None, conferir=True):
            r = subprocess.run(["docker", "compose", "-p", PROJETO, "-f", "compose.yaml", "-f", "ops/compose.teste.yaml",
                                *args], cwd=RAIZ, env=ambiente, input=entrada, capture_output=True, text=True, timeout=180)
            if conferir and r.returncode:
                raise AssertionError(f"docker compose {args[0]}: {r.stdout}{r.stderr}")
            return r.stdout

        def http(metodo, rota, corpo=None, **cabecalhos):
            pedido = {"metodo": metodo, "rota": rota, "corpo": corpo,
                      "cabecalhos": {k.replace("_", "-"): v for k, v in cabecalhos.items()}}
            return json.loads(compose("exec", "-T", "api", "python", "-c", CLIENTE, entrada=json.dumps(pedido)))

        def ok(condicao, texto, detalhe=""):
            if not condicao:
                raise AssertionError(f"{texto} {detalhe}".strip())
            print(f"OK  {texto}")

        def subir():
            compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "90")

        try:
            subir()
            ok(http("GET", "/health")["status"] == 200, "sobe saudável com o compose.yaml de produção")
            relatorio = json.loads(compose("exec", "-T", "api", "python", "-c",
                "import json,startup_check as s; print(json.dumps(s.executar_checagens(modo='local', persistir_boot=False)))"
            ).splitlines()[-1])
            ok(relatorio["aprovado_boot"], "checagens locais aprovadas", json.dumps(relatorio, ensure_ascii=False)[:3000])

            senha = compose("exec", "-T", "api", "printenv", "ADMIN_PASSWORD").rstrip("\n")
            ok(senha == SENHA_ADMIN, "senha com $ e # chega intacta")
            teste = compose("exec", "-T", "api", "sh", "-c",
                            "id -u; touch /app/x 2>/dev/null && echo gravou || echo protegido; date +%z").split()
            ok(teste == ["10001", "protegido", "-0300"], "sem root, código somente leitura, horário de Brasília", str(teste))

            proxy = {"X_Forwarded_For": IP, "X_Forwarded_Proto": "https"}
            login = http("POST", "/admin/api/login", {"username": "admin", "password": SENHA_ADMIN}, **proxy)
            ok(login["status"] == 200 and "Secure" in login["cookie"], "login do /admin com cookie seguro", str(login["status"]))
            cookie = login["cookie"].split(";", 1)[0]
            salvo = http("PUT", "/admin/api/config", {"valores": {"BOT_VALUE": "12.5"}}, Cookie=cookie)
            ok(salvo["status"] == 200, "config.txt editado pelo /admin", salvo["corpo"][:300])

            # 401 com matrícula no caminho e IP vindo do proxy: os dois precisam ficar fora do stdout.
            http("GET", f"/admin/api/usuarios/{MATRICULA}", **proxy)
            http("POST", "/admin/api/login", {"username": MATRICULA, "password": "x"}, **proxy)
            local = compose("exec", "-T", "api", "cat", "/data/logs/unbot-server.log")
            ok(MATRICULA in local and IP in local, "arquivo local completo, com o IP real do cliente")
            saida = compose("logs", "--no-log-prefix", "api")
            ok(MATRICULA not in saida and IP not in saida, "stdout sem matrícula nem IP")
            ok('"message": "[ADMIN] Login falhou' in saida, "stdout em JSON com os eventos do app")
            ok("unbot_" in http("GET", "/metrics")["corpo"], "métricas disponíveis na rede interna")

            id_conteiner = compose("ps", "-q", "api").strip()
            memoria = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", id_conteiner],
                                     capture_output=True, text=True).stdout.strip()
            inicio = time.monotonic()
            compose("stop", "api")
            codigo = subprocess.run(["docker", "inspect", "-f", "{{.State.ExitCode}}", id_conteiner],
                                    capture_output=True, text=True).stdout.strip()
            ok(codigo == "0", f"encerra sozinho em {time.monotonic() - inicio:.1f}s", f"código {codigo}")
            compose("rm", "-f", "api")
            subir()
            ok("BOT_VALUE=12.5" in compose("exec", "-T", "api", "cat", "/data/config.txt").splitlines(),
               "valor editado sobrevive ao contêiner recriado")
            print(f"Memória parado: {memoria}")
        except Exception:
            print(compose("logs", "--no-log-prefix", "--tail", "60", "api", conferir=False), file=sys.stderr)
            raise
        finally:
            compose("down", "--volumes", "--timeout", "5", conferir=False)


if __name__ == "__main__":
    try:
        main()
    except AssertionError as erro:
        sys.exit(f"FALHOU: {erro}")
