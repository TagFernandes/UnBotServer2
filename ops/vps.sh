#!/bin/sh
# Parte do deploy que roda na VPS: enviada por SSH pelo ops/deploy.py ou chamada pelo make up de lá (ops/vps.mk).
#   vps.sh conferir PASTA | atualizar PASTA ESPERA IMAGEM | voltar PASTA ESPERA
#
# Em PASTA ficam: .env, compose.yaml (no ar), compose.anterior.yaml (para o rollback), deploy.log, Makefile e este script.
# O compose, o Makefile e o script vêm de /deploy, dentro da imagem.
# Cada compose já traz a imagem exata, com digest: o par compose + imagem volta junto.
set -eu

# Avisar nunca pode interromper uma troca pela metade (com o SSH caído, o echo falha).
dizer() { echo "$*" >&2 || true; }

falhar() { dizer "ERRO: $*"; exit 1; }

# A saída vai para o log: se o SSH cair no meio da troca, o comando não morre por falta de quem o leia.
# /dev/null na entrada: este script chega pela entrada padrão e o Docker consumiria o resto dele.
compose() {
    arquivo=$1
    shift
    docker compose --project-directory "$pasta" -f "$pasta/$arquivo" "$@" </dev/null
}

imagem_de() { compose "$1" config --images api; }

# Contêiner com a imagem pedida, commit certo e Firestore e SQLite respondendo.
verificar() {
    imagem=$(imagem_de "$1") || return 1
    versao=${imagem%@*}
    versao=${versao##*:}
    id=$(compose "$1" ps -q api) && [ -n "$id" ] || return 1
    [ "$(docker inspect -f '{{.Config.Image}}' "$id")" = "$imagem" ] || return 1
    [ "$(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$id")" = "$versao" ] || return 1
    tentativa=1
    while ! compose "$1" exec -T api python -c \
        "import urllib.request as u; u.urlopen('http://127.0.0.1:5000/health?full=1', timeout=20)"; do
        [ "$tentativa" -lt 3 ] || return 1
        tentativa=$((tentativa + 1))
        sleep 3
    done
}

# O Compose encerra o contêiner antigo antes de iniciar o novo: nunca há duas cópias usando o SQLite.
subir() {
    compose "$1" up -d --no-build --remove-orphans --wait --wait-timeout "$espera" && verificar "$1"
}

# Troca para o compose $1; se falhar, devolve o que estava no ar.
trocar() {
    dizer "Trocando o contêiner..."
    if subir "$1" >>"$log" 2>&1; then
        return 0
    fi
    { echo "--- contêiner que falhou"; compose "$1" logs --no-log-prefix --tail 80 api; } >>"$log" 2>&1 || true
    tail -n 60 "$log" >&2 || true
    if [ ! -f "$pasta/compose.yaml" ]; then
        compose "$1" stop api >>"$log" 2>&1 || true
        falhar "a primeira versão não ficou saudável e foi parada. Log: $log"
    fi
    dizer "A nova versão falhou; voltando para a que estava no ar..."
    if subir compose.yaml >>"$log" 2>&1; then
        falhar "versão recusada; a anterior continua no ar. Log: $log"
    fi
    falhar "A VERSÃO ANTERIOR TAMBÉM NÃO SUBIU: a API está fora do ar. Log: $log"
}

# Mantém só a imagem no ar e a do rollback; as outras continuam no registro.
limpar_imagens() {
    repositorio=${1%@*}
    repositorio=${repositorio%:*}
    manter=$(docker image inspect -f '{{.Id}}' "$@" 2>/dev/null || true)
    for id in $(docker image ls --no-trunc -q "$repositorio" | sort -u); do
        case "$manter" in *"$id"*) ;; *) docker image rm -f "$id" >/dev/null 2>&1 || true ;; esac
    done
}

conferir() {
    command -v docker >/dev/null || falhar "Docker não encontrado na VPS"
    docker compose version >/dev/null 2>&1 || falhar "Docker Compose não encontrado na VPS"
    command -v flock >/dev/null || falhar "flock não encontrado na VPS"
    [ -d "$pasta" ] || falhar "crie a pasta $pasta na VPS"
    [ -s "$pasta/.env" ] || falhar "crie $pasta/.env na VPS a partir do .envTemplate"
    [ "$(stat -c %a "$pasta/.env")" = 600 ] || falhar "$pasta/.env precisa de permissão 600 (chmod 600)"
}

# Baixa a imagem pedida (repositório:etiqueta) e tira dela o compose, já com a referência exata.
preparar() {
    repositorio=${1%:*}
    dizer "Baixando $1..."
    docker pull --quiet "$1" >/dev/null </dev/null ||
        falhar "não foi possível baixar a imagem; confira se a versão foi publicada e o docker login na VPS"
    commit=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$1")
    digest=$(docker image inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' "$1" | grep "^$repositorio@sha256:" | head -n 1)
    [ -n "$commit" ] && [ -n "$digest" ] || falhar "a imagem não informa o commit ou o digest"
    rm -rf "$pasta/.nova"
    id=$(docker create "$1")
    docker cp -q "$id:/deploy" "$pasta/.nova" 2>>"$log" || true
    docker rm "$id" >/dev/null
    [ -s "$pasta/.nova/compose.yaml" ] || falhar "esta imagem é anterior ao make up; para voltar a ela, use o rollback"
    sed "s|\${UNBOT_IMAGE:-unbot-server:local}|$repositorio:$commit@${digest#*@}|" "$pasta/.nova/compose.yaml" >"$pasta/compose.novo.yaml"
}

atualizar() {
    preparar "$1"
    docker network inspect edge-unbot >/dev/null 2>&1 || docker network create edge-unbot >/dev/null
    compose compose.novo.yaml config --quiet || falhar "compose.yaml ou .env inválido"
    nova=$(imagem_de compose.novo.yaml)
    case "$nova" in "$repositorio:$commit@"*) ;; *) falhar "o compose.yaml da imagem não tem o lugar da imagem" ;; esac
    compose compose.novo.yaml pull --quiet || falhar "não foi possível baixar a imagem"
    trocar compose.novo.yaml
    atual=
    [ ! -f "$pasta/compose.yaml" ] || atual=$(imagem_de compose.yaml)
    # Repetir o deploy do mesmo commit não pode apagar o caminho de volta. O digest fica fora da comparação:
    # refazer a imagem do mesmo commit gera outro.
    if [ -n "$atual" ] && [ "${atual%@*}" != "${nova%@*}" ]; then
        mv "$pasta/compose.yaml" "$pasta/compose.anterior.yaml"
    fi
    mv "$pasta/compose.novo.yaml" "$pasta/compose.yaml"
    if [ -f "$pasta/compose.anterior.yaml" ]; then
        limpar_imagens "$nova" "$(imagem_de compose.anterior.yaml)"
    fi
    # Só depois de dar certo, e com mv, que não altera o script em execução.
    for arquivo in vps.sh Makefile; do
        mv "$pasta/.nova/$arquivo" "$pasta/$arquivo"
    done
    rm -rf "$pasta/.nova"
    dizer "No ar: ${nova%@*}"
}

voltar() {
    [ -f "$pasta/compose.yaml" ] && [ -f "$pasta/compose.anterior.yaml" ] || falhar "não há versão anterior para voltar"
    saindo=$(imagem_de compose.yaml)
    volta=$(imagem_de compose.anterior.yaml)
    dizer "Voltando de ${saindo%@*} para ${volta%@*}..."
    docker image inspect "$volta" >/dev/null 2>&1 || compose compose.anterior.yaml pull --quiet ||
        falhar "não foi possível baixar a imagem anterior"
    trocar compose.anterior.yaml
    # A versão que saiu vira a anterior: repetir o rollback desfaz o rollback.
    mv "$pasta/compose.yaml" "$pasta/compose.saindo.yaml"
    mv "$pasta/compose.anterior.yaml" "$pasta/compose.yaml"
    mv "$pasta/compose.saindo.yaml" "$pasta/compose.anterior.yaml"
    dizer "No ar: ${volta%@*}"
}

principal() {
    acao=$1
    pasta=$2
    espera=${3:-90}
    log=$pasta/deploy.log
    conferir
    [ "$acao" != conferir ] || return 0
    exec 9>"$pasta/.trava"
    flock -n 9 || falhar "outro deploy está em andamento"
    umask 077
    : >"$log"
    trap '' HUP PIPE
    case "$acao" in
        atualizar) atualizar "$4" ;;
        voltar) voltar ;;
        *) falhar "ação desconhecida: $acao" ;;
    esac
}

principal "$@"
exit
