#!/usr/bin/env python3
"""Publica o commit atual na VPS (make deploy) ou volta à versão anterior (make rollback).

O que roda na VPS está em ops/vps.sh. Configuração por variável de ambiente, todas opcionais:
UNBOT_SSH (vps), UNBOT_PASTA (/opt/apps/unbot), UNBOT_REPOSITORIO (ghcr.io/tagfernandes/unbot-server) e
UNBOT_ESPERA (90 segundos para o contêiner ficar saudável).
"""
import json
import os
import re
import shlex
import subprocess
import sys

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SSH = os.getenv("UNBOT_SSH", "vps")
PASTA = os.getenv("UNBOT_PASTA", "/opt/apps/unbot")
REPOSITORIO = os.getenv("UNBOT_REPOSITORIO", "ghcr.io/tagfernandes/unbot-server")
ESPERA = os.getenv("UNBOT_ESPERA", "90")
IMAGEM_LOCAL = "unbot-server:local"
IMAGEM_NO_COMPOSE = "${UNBOT_IMAGE:-unbot-server:local}"


def falhar(texto):
    sys.exit(f"ERRO: {texto}")


def ler(*comando):
    r = subprocess.run(comando, cwd=RAIZ, capture_output=True, text=True)
    if r.returncode:
        falhar(f"{' '.join(comando[:3])}: {r.stderr.strip()}")
    return r.stdout.strip()


def rodar(*comando, erro):
    if subprocess.run(comando, cwd=RAIZ).returncode:
        falhar(erro)


def ssh(comando, entrada, erro):
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
                        SSH, comando], input=entrada, text=True)
    if r.returncode:
        falhar(erro)


def na_vps(acao, erro):
    with open(os.path.join(RAIZ, "ops", "vps.sh"), encoding="utf-8") as f:
        script = f.read()
    ssh(f"sh -s -- {acao} {shlex.quote(PASTA)} {shlex.quote(ESPERA)}", script, erro)


def conferir_commit():
    """Só vai para produção o que está no GitHub; retorna o commit."""
    if ler("git", "status", "--porcelain"):
        falhar("há alterações sem commit")
    commit = ler("git", "rev-parse", "HEAD")
    ler("git", "fetch", "--quiet", "--prune", "origin")
    ramos = ler("git", "branch", "--remotes", "--contains", commit, "--format", "%(refname:short)").split()
    if not ramos:
        falhar("este commit ainda não está no GitHub; faça git push")
    print(f"Commit {commit[:7]} ({', '.join(r for r in ramos if '/' in r)}): {ler('git', 'log', '-1', '--format=%s')}")
    return commit


def conferir_login():
    """Falha antes do build, e não depois, se o Mac não puder publicar."""
    servidor = REPOSITORIO.split("/", 1)[0]
    if servidor.startswith(("localhost", "127.0.0.1")):
        return
    config = os.path.join(os.getenv("DOCKER_CONFIG") or os.path.expanduser("~/.docker"), "config.json")
    try:
        with open(config, encoding="utf-8") as f:
            conectado = servidor in json.load(f).get("auths", {})
    except (OSError, ValueError):
        conectado = False
    if not conectado:
        falhar(f"o Docker deste computador não está conectado a {servidor}; veja a seção Deploy do README")


def publicar_imagem(commit):
    """Envia a imagem testada e retorna a referência com digest, que não muda mais."""
    revisao = ler("docker", "image", "inspect", IMAGEM_LOCAL, "--format",
                  '{{index .Config.Labels "org.opencontainers.image.revision"}}')
    if revisao != commit:
        falhar(f"a imagem local é do commit {revisao[:7]}, não de {commit[:7]}")
    if ler("git", "status", "--porcelain") or ler("git", "rev-parse", "HEAD") != commit:
        falhar("o código mudou durante o build; rode de novo")
    referencia = f"{REPOSITORIO}:{commit}"
    ler("docker", "tag", IMAGEM_LOCAL, referencia)
    r = subprocess.run(["docker", "push", referencia], cwd=RAIZ, capture_output=True, text=True)
    digest = re.search(r"digest: (sha256:[0-9a-f]{64})", r.stdout)
    if r.returncode or not digest:
        falhar(f"envio da imagem falhou: {(r.stderr or r.stdout).strip()[-600:]}")
    return f"{referencia}@{digest.group(1)}"


def compose_com_imagem(referencia):
    with open(os.path.join(RAIZ, "compose.yaml"), encoding="utf-8") as f:
        texto = f.read()
    if texto.count(IMAGEM_NO_COMPOSE) != 1:
        falhar("compose.yaml precisa ter a imagem do serviço api como " + IMAGEM_NO_COMPOSE)
    return texto.replace(IMAGEM_NO_COMPOSE, referencia)


def deploy():
    commit = conferir_commit()
    conferir_login()
    na_vps("conferir", "a VPS não está pronta; nada foi alterado")
    rodar("make", "check", erro="verificações falharam; a produção não foi alterada")
    print("Enviando a imagem ao registro...")
    referencia = publicar_imagem(commit)
    ssh(f"umask 077 && cat > {shlex.quote(PASTA + '/compose.novo.yaml')}", compose_com_imagem(referencia),
        "não foi possível enviar o compose.yaml; a produção não foi alterada")
    na_vps("publicar", "deploy não concluído; veja a mensagem acima")


def rollback():
    na_vps("voltar", "rollback não concluído; veja a mensagem acima")


if __name__ == "__main__":
    acoes = {"deploy": deploy, "rollback": rollback}
    if len(sys.argv) != 2 or sys.argv[1] not in acoes:
        sys.exit("Uso: ops/deploy.py deploy|rollback")
    sys.stdout.reconfigure(line_buffering=True)
    acoes[sys.argv[1]]()
