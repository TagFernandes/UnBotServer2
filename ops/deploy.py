#!/usr/bin/env python3
"""Envia a imagem do commit atual ao registro (make publicar), põe no ar na VPS (make deploy) ou volta à versão anterior (make rollback).

O que roda na VPS está em ops/vps.sh. Configuração por variável de ambiente, todas opcionais:
UNBOT_SSH (vps), UNBOT_PASTA (/opt/apps/unbot), UNBOT_REPOSITORIO (ghcr.io/tagfernandes/unbot-server),
UNBOT_ESPERA (90 segundos para o contêiner ficar saudável) e UNBOT_PLATAFORMA (linux/amd64).
"""
import json
import os
import shlex
import subprocess
import sys

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SSH = os.getenv("UNBOT_SSH", "vps")
PASTA = os.getenv("UNBOT_PASTA", "/opt/apps/unbot")
REPOSITORIO = os.getenv("UNBOT_REPOSITORIO", "ghcr.io/tagfernandes/unbot-server")
ESPERA = os.getenv("UNBOT_ESPERA", "90")
IMAGEM_LOCAL = "unbot-server:local"
PLATAFORMA = os.getenv("UNBOT_PLATAFORMA", "linux/amd64")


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


def na_vps(acao, erro, *args):
    with open(os.path.join(RAIZ, "ops", "vps.sh"), encoding="utf-8") as f:
        script = f.read()
    ssh(f"sh -s -- {acao} {shlex.quote(PASTA)} {shlex.join([ESPERA, *args])}", script, erro)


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


def ja_publicada(referencia, commit):
    """A etiqueta do commit só é enviada depois das verificações; por isso, se existe, não precisa testar de novo."""
    if subprocess.run(["docker", "pull", "--quiet", "--platform", PLATAFORMA, referencia], capture_output=True).returncode:
        return False
    return revisao_de(referencia) == commit


def revisao_de(imagem):
    return ler("docker", "image", "inspect", imagem, "--format", '{{index .Config.Labels "org.opencontainers.image.revision"}}')


def enviar(origem, destino):
    ler("docker", "tag", origem, destino)
    r = subprocess.run(["docker", "push", "--quiet", destino], cwd=RAIZ, capture_output=True, text=True)
    if r.returncode:
        falhar(f"envio da imagem falhou: {(r.stderr or r.stdout).strip()[-600:]}")


def publicar_commit(commit):
    """Deixa a imagem do commit no registro, testada, e a marca como a última. Retorna a referência."""
    referencia = f"{REPOSITORIO}:{commit}"
    if ja_publicada(referencia, commit):
        print("Esta versão já foi testada e publicada.")
    else:
        rodar("make", "check", erro="verificações falharam; nada foi publicado e a produção não foi alterada")
        if (revisao := revisao_de(IMAGEM_LOCAL)) != commit:
            falhar(f"a imagem local é do commit {revisao[:7]}, não de {commit[:7]}")
        if ler("git", "status", "--porcelain") or ler("git", "rev-parse", "HEAD") != commit:
            falhar("o código mudou durante o build; rode de novo")
        print("Enviando a imagem ao registro...")
        enviar(IMAGEM_LOCAL, referencia)
    enviar(referencia, f"{REPOSITORIO}:ultima")
    return referencia


def publicar():
    commit = conferir_commit()
    conferir_login()
    publicar_commit(commit)
    print(f"Publicada: {commit}\nA produção não mudou. Para pôr no ar: make deploy aqui, ou make up em {PASTA}, na VPS.")


def deploy():
    commit = conferir_commit()
    conferir_login()
    na_vps("conferir", "a VPS não está pronta; nada foi alterado")
    referencia = publicar_commit(commit)
    na_vps("atualizar", "deploy não concluído; veja a mensagem acima", referencia)


def rollback():
    na_vps("voltar", "rollback não concluído; veja a mensagem acima")


if __name__ == "__main__":
    acoes = {"publicar": publicar, "deploy": deploy, "rollback": rollback}
    if len(sys.argv) != 2 or sys.argv[1] not in acoes:
        sys.exit("Uso: ops/deploy.py publicar|deploy|rollback")
    sys.stdout.reconfigure(line_buffering=True)
    acoes[sys.argv[1]]()
