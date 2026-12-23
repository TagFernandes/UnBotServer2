# Plano: contêiner e deploy do UnBot

Escrito em 23/12/2026, sobre o commit `56788b7`. **Status: etapas 1 a 5 implementadas e validadas no Mac em 23/12/2026; etapas 6 e 7 pendentes. O deploy foi ensaiado com uma VPS falsa e ainda não rodou na VPS nem no GHCR.**

Este repositório é público: não registrar aqui IPs, senhas, tokens nem dados de usuários.

## 1. Objetivo

Rodar a API do UnBot em contêiner numa VPS compartilhada com outros projetos, com imagem gerada no Mac e baixada pela VPS.

**Fora deste plano:** Caddy, monitoração central e proteção da VPS (repositório de infra, próxima etapa); My UnB; o site `unbot.com.br`, que continua onde está.

## 2. Decisões

| Tema | Decisão |
|---|---|
| Ordem | UnBot, depois infra, depois My UnB |
| Build e testes | No Mac, em `linux/amd64`; sem GitHub Actions por enquanto |
| Registro | GHCR, imagem privada: `ghcr.io/tagfernandes/unbot-server:<commit>` |
| VPS | Só `compose.yaml`, `.env` e volume; sem o código |
| Backup do SQLite | **Sem backup automático nem cópia fora da VPS.** Se o disco se perder, saldos, pedidos, cupons e tasks se perdem. O botão manual do `/admin` continua, gravando no mesmo disco |
| Dados iniciais | O SQLite começa vazio, sem migração (23/12/2026). O que precisa existir já está no Firestore |
| Processo | 1 contêiner, 1 worker do Gunicorn e 8 threads, como hoje |
| Domínio | Só `api.unbot.com.br` vai para a VPS; DNS na Hostinger, sem Cloudflare |
| Repositório | Continua público por enquanto |

## 3. Situação encontrada

| Fato | Consequência |
|---|---|
| `config.txt` e `oferta.json` ficam junto do código | O que o `/admin` grava se perderia a cada deploy |
| `config.txt` é salvo com arquivo temporário e `os.replace` | Não dá para montar só o arquivo; é preciso montar a pasta |
| Os backups do `/admin` vão para `data/backups` junto do código, sem seguir `SQLITE_PATH` | Também se perderiam |
| A aba Logs do `/admin` lê `LOG_DIR/unbot-server.log` | O arquivo de log também precisa persistir |
| `requirements.txt` aceita faixas de versão | Duas imagens do mesmo commit podem ter bibliotecas diferentes |
| Os locks da coleta e da fila do SIGAA ficam em `/dev/shm`, próprio de cada contêiner | Dois contêineres não se enxergam: nunca rodar versão antiga e nova juntas |
| `/metrics` não pede senha e `/health?full=1` consulta o Firestore | Fechar os dois para a internet |
| `ProxyFix` confia em `X-Forwarded-Prefix` | Um proxy que não limpe esse cabeçalho deixa o cliente escolhê-lo |
| Logs trazem matrícula, IP e até 300 caracteres da resposta de erros 4xx | Mascarar antes de enviar à monitoração central |
| A escolha automática do semestre usa a hora local | O contêiner precisa de `TZ=America/Sao_Paulo` |
| `testar_premium.py` falha sem `JWT_SECRET_KEY` no ambiente (20 erros) | O teste precisa definir a própria chave |

**Medido em 23/12/2026, em Python 3.12:** com uma chave de teste definida, passaram os 72 testes das cinco suítes e a regressão `testar_siloc.py`. As dependências instalaram em x86 emulado em 15 s.

## 4. Etapas

### Etapa 1: dados fora do código

1. Criar `DATA_DIR`. Sem ela, todos os caminhos ficam como hoje.
2. Com ela, passam a ficar em `DATA_DIR`: `config.txt`, `oferta.json`, `unbot.db`, `backups/`, `logs/` e o estado do último boot. `SQLITE_PATH` e `LOG_DIR`, se definidas, continuam valendo.
3. Um único módulo resolve os caminhos para `config.py`, `ListaOferta.py`, `bd.py`, `admin.py`, `telemetria.py`, `reset_Data.py` e `startup_check.py`. A checagem de boot precisa olhar os mesmos arquivos que o app usa.
4. No primeiro boot, copiar o `config.txt` da imagem para `DATA_DIR`. Nos seguintes, só acrescentar chaves novas, sem alterar valores existentes.

**Pronto quando:** testes cobrem o padrão atual, `DATA_DIR` vazia, valor editado preservado e chave nova acrescentada.

### Etapa 2: proxy e logs

1. `ProxyFix` com `x_prefix=0`; manter `x_for`, `x_proto` e `x_host` em 1, pois haverá exatamente um proxy.
2. Saída do contêiner em JSON (`LOG_CONSOLE_JSON=true`), com matrícula, CPF e IP mascarados nos campos, na mensagem, na resposta e no traceback. O arquivo local lido pelo `/admin` mantém os dados completos, com a rotação atual.
3. Desligar no contêiner o log de acesso do Gunicorn, que repete o do app e inclui o IP.
4. `LOKI_ENABLED=false`: a infra lerá a saída do contêiner. `OTEL_ENABLED=false` até a infra existir.

**Pronto quando:** um teste procura matrícula, CPF e IP conhecidos na saída e não encontra nenhum.

### Etapa 3: dependências e testes

1. Manter `requirements.txt` como lista de intenção e gerar `requirements.lock` com versões exatas e hashes, em Linux x86.
2. Corrigir `testar_premium.py` para definir a própria `JWT_SECRET_KEY`.
3. Criar um comando que roda cada suíte em seu processo, ao mesmo tempo, e falha se qualquer uma falhar.

### Etapa 4: imagem e Compose

**Dockerfile**
- Python 3.12 slim fixado por digest, com estágios `test` e `production`; os testes não vão para produção.
- Usuário sem privilégios, com UID fixo. Commit gravado em `org.opencontainers.image.revision`.
- `.dockerignore` por lista de permissão, para `.env`, bancos, logs e credenciais nunca entrarem.

**`compose.yaml` (produção)**
- Projeto `unbot`, serviço `api`, imagem por `UNBOT_IMAGE`, **sem portas publicadas**.
- Rede externa `edge-unbot`, com o nome `unbot-api` para o Caddy.
- Volume nomeado em `/data`. Sistema de arquivos somente leitura, com `/tmp` em memória.
- `cap_drop: ALL`, `no-new-privileges`, `init`, reinício automático e rotação dos logs do Docker.
- Limite inicial de 512 MB, a confirmar na etapa 6 com medição durante a coleta de oferta. Parado, em x86 emulado, usou cerca de 100 MB.
- `stop_grace_period: 40s`, acima dos 30 s que o Gunicorn usa para terminar requisições.
- Verificação de saúde em `/health`, sem `full=1`: uma falha do Firestore não deve marcar o contêiner como quebrado.
- `CORS_ORIGINS` só com os endereços de produção, sem `localhost`.

**`compose.dev.yaml`:** porta em `127.0.0.1:5001` (o AirPlay do macOS ocupa a 5000) e build local.

**`.env`:** testar a leitura da chave do Firebase e de valores com `$`, que o Compose pode interpretar.

**Pronto quando:** a imagem x86 passa em todas as suítes; sobe sem rede, com credenciais falsas e as checagens externas desligadas, e responde em `/health`; e um valor editado no `config.txt` sobrevive à recriação do contêiner.

### Etapa 5: comando de deploy

`make deploy`, no Mac:

1. Recusar alterações sem commit ou commit que não esteja no GitHub.
2. Gerar a imagem x86, rodar as suítes nela e fazer o teste de subida.
3. Enviar ao GHCR com a tag do commit.
4. Por SSH: enviar o `compose.yaml`, baixar a imagem, trocar o contêiner e esperar ficar saudável.
5. Conferir `/health?full=1` por dentro do contêiner e o commit em execução.
6. Se falhar, voltar à imagem anterior e terminar com erro.

A VPS guarda o `compose.yaml` no ar e o anterior, cada um com a imagem exata (tag e digest). As imagens mais antigas são apagadas da VPS e continuam no GHCR.

`make rollback` volta à versão anterior. Isso troca só a imagem: mudanças no SQLite precisam continuar compatíveis com a versão anterior.

A troca encerra o contêiner antigo antes de iniciar o novo, então a API fica fora por alguns segundos. Um webhook PIX perdido nesse intervalo é coberto pela varredura periódica, a cada 25 minutos.

### Etapa 6: primeira subida na VPS, sem acesso público

1. Criar `/opt/apps/unbot`, a rede `edge-unbot` e o `.env` com permissão 600.
2. Fazer o primeiro deploy e conferir por dentro da VPS: boot aprovado, Firestore, SQLite, coleta da oferta, memória e reinício da máquina.
3. Remover o clone `/opt/apps/UnBotServer2` só depois de conferir que nada foi criado nele e com o seu aval.

### Etapa 7: abertura ao público, depois da infra

1. O Caddy da infra atende `api.unbot.com.br` e emite o certificado sozinho. O DNS já aponta para a VPS. As portas 80 e 443 precisam estar abertas a todos, porque não há Cloudflare na frente.
2. Bloquear `/metrics` e `/health?full=1` e limitar o tamanho das requisições.
3. Conferir o IP real do cliente, o cookie seguro do `/admin` e o CORS a partir do site.
4. Conferir os webhooks no PagBank e na Stripe e fazer um pagamento PIX real de valor baixo, feito por você.

## 5. O que depende de você

| O quê | Quando |
|---|---|
| Autorizar o Mac a publicar no GHCR (a permissão atual do `gh` não inclui pacotes) | Etapa 5 |
| Criar um token só de leitura de pacotes e fazer o login na VPS | Etapa 6 |
| Preencher o `.env` de produção na VPS | Etapa 6 |
| Pagamento de teste | Etapa 7 |
