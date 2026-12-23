# Comandos da VPS, em /opt/apps/unbot. Vem dentro da imagem e é atualizado a cada deploy: não edite aqui.
.PHONY: up rollback

VERSAO ?= ultima
UNBOT_REPOSITORIO ?= ghcr.io/tagfernandes/unbot-server
UNBOT_ESPERA ?= 90

# Põe no ar a última imagem publicada; make up VERSAO=<commit completo> escolhe outra.
up:
	@sh vps.sh atualizar "$(CURDIR)" "$(UNBOT_ESPERA)" "$(UNBOT_REPOSITORIO):$(VERSAO)"

# Volta à versão anterior; repetir desfaz o rollback. O SQLite não volta.
rollback:
	@sh vps.sh voltar "$(CURDIR)" "$(UNBOT_ESPERA)"
