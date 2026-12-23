#!/usr/bin/env python3
"""Ensaia make publicar, make deploy, make rollback e o make up da VPS neste computador, sem conectar na VPS nem no GHCR.

Um `ssh` falso roda os comandos num contêiner Linux que faz o papel da VPS; o registro é um contêiner local; e a
imagem é um servidor mínimo que funciona, quebra ou adoece conforme o arquivo `modo` de cada commit. O deploy.py, o
vps.sh e o compose.yaml são os reais. Tudo usa nomes próprios e é apagado no fim.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJETO = f"unbot-ensaio-{os.getpid()}"
REDE = "edge-unbot"
PORTA = 40000 + os.getpid() % 20000

SERVIDOR = '''
import http.server, os, signal, sys, time
versao, modo = os.environ["VERSAO"], os.environ["MODO"]
def anotar(evento):
    with open("/data/historico", "a") as f: f.write(f"{evento} {versao}\\n")
if modo == "quebra": sys.exit("quebrou de propósito")
def fim(*_):
    time.sleep(0.3); anotar("fim"); os._exit(0)
signal.signal(signal.SIGTERM, fim)
anotar("inicio")
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(503 if modo == "doente" and "full=1" in self.path else 200); self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("0.0.0.0", 5000), H).serve_forever()
'''
DOCKERFILE = '''FROM python:3.12-slim
RUN useradd --system --uid 10001 app && install -d -o app -g app /data
COPY servidor.py /servidor.py
COPY compose.yaml ops/vps.sh /deploy/
COPY ops/vps.mk /deploy/Makefile
USER app
ARG VERSAO MODO
ENV VERSAO=$VERSAO MODO=$MODO
LABEL org.opencontainers.image.revision=$VERSAO
CMD ["python", "/servidor.py"]
'''
SSH_FALSO = '''#!/bin/sh
for comando; do :; done
exec docker run -i --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$ENSAIO_VPS:$ENSAIO_VPS" \\
    -e COMPOSE_PROJECT_NAME="$ENSAIO_PROJETO" -e UNBOT_REPOSITORIO -e UNBOT_ESPERA "$ENSAIO_PROJETO-vps" sh -c "$comando"
'''


def executar(*comando, **opcoes):
    return subprocess.run(comando, capture_output=True, text=True, timeout=240, **opcoes)


def exigir(*comando, **opcoes):
    r = executar(*comando, **opcoes)
    if r.returncode:
        raise AssertionError(f"{' '.join(comando)}\n{r.stdout}{r.stderr}")
    return r.stdout.strip()


class Ensaio:
    def __init__(self, base):
        self.repo, self.vps, bin_ = (os.path.join(base, n) for n in ("repo", "vps", "bin"))
        for pasta in (self.repo, self.vps, bin_, os.path.join(self.repo, "ops")):
            os.makedirs(pasta)
        with open(os.path.join(bin_, "ssh"), "w") as f:
            f.write(SSH_FALSO)
        os.chmod(os.path.join(bin_, "ssh"), 0o755)
        self.repositorio = f"127.0.0.1:{PORTA}/{PROJETO}"
        self.local = f"{PROJETO}:local"
        self.env = {**os.environ, "PATH": bin_ + os.pathsep + os.environ["PATH"], "ENSAIO_VPS": self.vps,
                    "ENSAIO_PROJETO": PROJETO, "UNBOT_SSH": "vps-falsa", "UNBOT_PASTA": self.vps,
                    "UNBOT_REPOSITORIO": self.repositorio, "UNBOT_ESPERA": "25",
                    "UNBOT_PLATAFORMA": exigir("docker", "version", "-f", "{{.Server.Os}}/{{.Server.Arch}}")}
        exigir("docker", "build", "-q", "-t", f"{PROJETO}-vps", "-", input="FROM docker:cli\nRUN apk add --no-cache make\n")

        for nome in ("compose.yaml", "ops/vps.sh", "ops/vps.mk", "ops/deploy.py"):
            shutil.copy(os.path.join(RAIZ, nome), os.path.join(self.repo, nome))
        # Só o nome da imagem local muda, para o ensaio nunca trocar a unbot-server:local verdadeira.
        self.escrever("ops/deploy.py", self.ler("ops/deploy.py").replace('IMAGEM_LOCAL = "unbot-server:local"',
                                                                         f'IMAGEM_LOCAL = "{self.local}"'))
        self.escrever("servidor.py", SERVIDOR)
        self.escrever("Dockerfile", DOCKERFILE)
        self.escrever("Makefile", "check:\n\t@test \"$$(cat modo)\" != reprovado\n\t@docker build -q --build-arg "
                      f"VERSAO=$$(git rev-parse HEAD) --build-arg MODO=$$(cat modo) -t {self.local} . >/dev/null\n")
        exigir("git", "init", "-q", "--bare", os.path.join(base, "origem.git"))
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", os.path.join(base, "origem.git"))

    def ler(self, nome):
        with open(os.path.join(self.repo, nome), encoding="utf-8") as f:
            return f.read()

    def escrever(self, nome, texto):
        with open(os.path.join(self.repo, nome), "w", encoding="utf-8") as f:
            f.write(texto)

    def git(self, *args):
        return exigir("git", "-c", "user.name=Ensaio", "-c", "user.email=ensaio@localhost", "-c", "commit.gpgsign=false",
                      *args, cwd=self.repo)

    def versao(self, modo, enviar=True):
        self.escrever("modo", modo)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", modo)
        if enviar:
            self.git("push", "-q", "origin", "main")
        return self.git("rev-parse", "HEAD")

    def acao(self, nome, **extra):
        r = executar(sys.executable, "ops/deploy.py", nome, cwd=self.repo, env={**self.env, **extra})
        return r.returncode, r.stdout + r.stderr

    def na_vps(self, comando):
        """Como quem digita dentro da VPS."""
        r = executar("ssh", "vps-falsa", f"cd {self.vps} && {comando}", env=self.env)
        return r.returncode, r.stdout + r.stderr

    def conteineres(self, *filtros):
        filtros = [a for f in (f"label=com.docker.compose.project={PROJETO}", *filtros) for a in ("--filter", f)]
        return exigir("docker", "ps", "-a", "-q", *filtros).split()

    def no_ar(self):
        ids = self.conteineres("status=running")
        if not ids:
            return None
        assert len(ids) == 1, "mais de um contêiner rodando"
        return exigir("docker", "inspect", "-f", '{{index .Config.Labels "org.opencontainers.image.revision"}}', ids[0])

    def historico(self):
        return exigir("docker", "run", "--rm", "-v", f"{PROJETO}_dados:/data:ro", "python:3.12-slim",
                      "cat", "/data/historico").splitlines()


def conferir(condicao, texto, saida=""):
    if not condicao:
        raise AssertionError(f"{texto}\n{saida}")
    print(f"OK  {texto}", flush=True)


def ensaiar(e):
    env = os.path.join(e.vps, ".env")

    def recusa(texto, trecho, **extra):
        antes = e.no_ar()
        codigo, saida = e.acao("deploy", **extra)
        conferir(codigo and trecho in saida and e.no_ar() == antes, texto, saida)

    e.versao("ok")
    e.escrever("solto.txt", "x")
    recusa("recusa alteração sem commit", "sem commit")
    os.remove(os.path.join(e.repo, "solto.txt"))
    recusa("recusa Mac sem login no GHCR", "não está conectado", UNBOT_REPOSITORIO="ghcr.io/x/y", DOCKER_CONFIG=e.vps)
    recusa("recusa VPS sem .env", ".env na VPS")
    with open(env, "w") as f:
        f.write("SEGREDO='a$b'\n")
    os.chmod(env, 0o644)
    recusa("recusa .env aberto a outros usuários", "permissão 600")
    os.chmod(env, 0o600)

    e.versao("quebra")
    codigo, saida = e.acao("deploy")
    conferir(codigo and e.no_ar() is None and "quebrou de propósito" in saida,
             "primeira versão quebrada é parada, com o motivo na tela", saida)

    v1 = e.versao("ok")
    codigo, saida = e.acao("deploy")
    conferir(not codigo and e.no_ar() == v1, "primeiro deploy", saida)
    codigo, saida = e.acao("rollback")
    conferir(codigo and "não há versão anterior" in saida and e.no_ar() == v1, "rollback sem versão anterior é recusado", saida)

    v2 = e.versao("ok")
    codigo, saida = e.acao("deploy")
    conferir(not codigo and e.no_ar() == v2, "segundo deploy", saida)
    e.versao("ok", enviar=False)
    recusa("recusa commit fora do GitHub", "não está no GitHub")
    e.versao("reprovado")
    recusa("testes reprovados não chegam à VPS", "a produção não foi alterada")
    for modo, texto in (("quebra", "versão que não inicia"), ("doente", "versão sem Firestore ou SQLite")):
        e.versao(modo)
        codigo, saida = e.acao("deploy")
        conferir(codigo and e.no_ar() == v2 and "a anterior continua no ar" in saida, f"{texto}: volta sozinha", saida)

    for esperado in (v1, v2):
        codigo, saida = e.acao("rollback")
        conferir(not codigo and e.no_ar() == esperado, "rollback" if esperado == v1 else "rollback do rollback", saida)
    e.git("checkout", "-q", v2)
    codigo, saida = e.acao("deploy")
    conferir(not codigo and e.no_ar() == v2, "repetir o deploy da mesma versão", saida)
    codigo, saida = e.acao("rollback")
    conferir(not codigo and e.no_ar() == v1, "e o caminho de volta continua valendo", saida)

    e.git("checkout", "-q", "main")
    v3 = e.versao("ok")
    codigo, saida = e.acao("publicar")
    conferir(not codigo and e.no_ar() == v1, "make publicar não muda a produção", saida)
    codigo, saida = e.na_vps("make up")
    conferir(not codigo and e.no_ar() == v3, "make up na VPS põe no ar a última publicada", saida)
    codigo, saida = e.na_vps("make rollback")
    conferir(not codigo and e.no_ar() == v1, "make rollback na VPS", saida)
    e.escrever("Makefile", e.ler("Makefile").replace("check:\n", "check:\n\t@echo TESTOU\n"))
    v4 = e.versao("ok")
    codigo, saida = e.acao("publicar")
    conferir(not codigo and "TESTOU" in saida, "publicar versão nova roda os testes", saida)
    codigo, saida = e.acao("deploy")
    conferir(not codigo and e.no_ar() == v4 and "TESTOU" not in saida, "make deploy aproveita a imagem já publicada", saida)
    codigo, saida = e.na_vps(f"make up VERSAO={v2}")
    conferir(not codigo and e.no_ar() == v2, "make up VERSAO=<commit> escolhe a versão", saida)
    codigo, saida = e.na_vps(f"make up VERSAO={'0' * 40}")
    conferir(codigo and "não foi possível baixar" in saida and e.no_ar() == v2, "versão que não existe é recusada", saida)
    e.versao("quebra")
    e.acao("publicar")
    codigo, saida = e.na_vps("make up")
    conferir(codigo and "a anterior continua no ar" in saida and e.no_ar() == v2, "make up com versão quebrada volta sozinho", saida)
    codigo, saida = e.na_vps("make rollback")
    conferir(not codigo and e.no_ar() == v4, "e o rollback continua valendo", saida)

    trava = exigir("docker", "run", "-d", "--rm", "-v", f"{e.vps}:{e.vps}", "docker:cli", "flock", f"{e.vps}/.trava", "sleep", "60")
    try:
        time.sleep(1)
        codigo, saida = e.acao("rollback")
        # No Docker Desktop a trava pode não atravessar a pasta compartilhada; na VPS o disco é local.
        conferir(codigo and "em andamento" in saida and e.no_ar() == v4, "dois deploys ao mesmo tempo são recusados", saida)
    finally:
        executar("docker", "rm", "-f", trava)

    # Cada início só pode vir depois do fim da versão anterior; o volume é o mesmo desde o primeiro deploy.
    linhas = e.historico()
    alternado = all(l.startswith("fim" if i % 2 else "inicio") for i, l in enumerate(linhas))
    conferir(alternado and linhas[0] == f"inicio {v1}", f"nunca houve duas cópias juntas ({len(linhas) // 2} trocas, mesmo volume)",
             "\n".join(linhas))
    imagens = set(exigir("docker", "image", "ls", "--no-trunc", "-q", e.repositorio).split())
    print(f"Imagens guardadas na VPS falsa: {len(imagens)}")


def main():
    rede_ja_existia = not executar("docker", "network", "inspect", REDE).returncode
    inicio = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="unbot-ensaio-", dir="/private/tmp" if sys.platform == "darwin" else None) as base:
        try:
            # Rede do próprio Docker: quem envia e baixa é o daemon, e nada fica exposto na rede local.
            exigir("docker", "run", "-d", "--rm", "--name", f"{PROJETO}-registro", "--network", "host",
                   "-e", f"REGISTRY_HTTP_ADDR=127.0.0.1:{PORTA}", "registry:2")
            time.sleep(1)
            ensaiar(Ensaio(base))
            print(f"Ensaio completo em {time.monotonic() - inicio:.0f}s")
        except AssertionError as erro:
            sys.exit(f"FALHOU: {erro}")
        finally:
            ids = exigir("docker", "ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={PROJETO}").split()
            executar("docker", "rm", "-f", f"{PROJETO}-registro", *ids)
            executar("docker", "volume", "rm", f"{PROJETO}_dados")
            if not rede_ja_existia:
                executar("docker", "network", "rm", REDE)
            imagens = [l.split()[1] for l in exigir("docker", "image", "ls", "--no-trunc", "--format", "{{.Repository}} {{.ID}}")
                       .splitlines() if PROJETO in l.split()[0]]
            if imagens:
                executar("docker", "image", "rm", "-f", *set(imagens))


if __name__ == "__main__":
    main()
