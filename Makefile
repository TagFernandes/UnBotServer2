.PHONY: lock test image check dev publicar deploy rollback deploy-ensaio

PLATFORM := linux/amd64
REVISION := $(shell git rev-parse HEAD)

# Regera requirements.lock a partir de requirements.txt, na plataforma da VPS.
lock:
	docker run --rm --platform $(PLATFORM) -v "$(CURDIR):/src" -w /src python:3.12-slim sh -c \
		'pip install -q --root-user-action=ignore pip-tools && pip-compile -q --upgrade --generate-hashes --strip-extras --no-emit-index-url --output-file requirements.lock requirements.txt'

# Todas as suítes, dentro da imagem x86 e sem rede.
test:
	docker build --platform $(PLATFORM) --target test -t unbot-server:test .
	docker run --rm --platform $(PLATFORM) --network none unbot-server:test

# A mesma imagem que vai para a VPS.
image:
	docker build --platform $(PLATFORM) --target production --build-arg BUILD_REVISION=$(REVISION) -t unbot-server:local .

# Tudo o que uma versão precisa passar antes de ir para produção.
check: test image
	python3 ops/testar_imagem.py unbot-server:local

dev:
	docker compose -f compose.yaml -f compose.dev.yaml up --build

# Testa o commit atual e envia a imagem ao GHCR, sem acessar a VPS. Lá, make up põe no ar.
publicar:
	@python3 ops/deploy.py publicar

# O mesmo que publicar e, em seguida, troca a versão na VPS. Se a imagem já foi publicada, só troca.
deploy:
	@python3 ops/deploy.py deploy

# Volta à versão anterior na VPS, sem novo build. O SQLite não volta.
rollback:
	@python3 ops/deploy.py rollback

# Ensaia deploy e rollback neste computador, sem conectar na VPS.
deploy-ensaio:
	python3 ops/ensaiar_deploy.py
