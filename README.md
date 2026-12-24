# UnBot Server

Backend RESTful do **UnBot**, desenvolvido em **Python (Flask + Gunicorn)**. Responsável por autenticação de usuários, gerenciamento de tarefas dos bots, processamento de pagamentos (PIX e Cartão), coleta automática de ofertas do SIGAA/UnB, painel administrativo (`/admin`) e observabilidade.

---

## Configuração e Execução

### 1. Variáveis de Ambiente (`.env`)

1. Copie o arquivo `.envTemplate` na raiz do projeto para `.env`.
2. Preencha as variáveis obrigatórias:
   * `JWT_SECRET_KEY`: segredo para assinatura dos tokens JWT (clientes e painel `/admin`).
   * `ADMIN_PASSWORD` (e opcionalmente `ADMIN_USER`, padrão `admin`): credenciais do painel `/admin`.
   * `FIREBASE_PROJECT_ID`, `FIREBASE_CLIENT_EMAIL` e `FIREBASE_PRIVATE_KEY`: campos do JSON de Service Account do Firebase (não é necessário manter o arquivo `.json` no servidor).
   * `AUTH_TOKEN_PAGSEGURO`: token da API do PagBank/PagSeguro (usado no pagamento por cartão e no PIX via PagBank).
   * `STRIPE_SECRET_KEY` e `STRIPE_WEBHOOK_SECRET`: obrigatórias quando `PIX_GATEWAY=STRIPE` (ou opcionais como gateway secundário alternável pelo `/admin`).

### 2. Mapeamento do Selenium (XPaths no Firestore + Cache SQLite)

Os seletores que guiam os bots (`/bot-xpaths` e `/bot2-xpaths`) ficam armazenados na coleção `xpaths` do **Firestore** (documentos `xpaths`, `xpaths_bot2` e `xpaths_bot2_metadados`, cada um com `{ "dados": ..., "atualizado_em": ... }`):

* O servidor mantém cache local no SQLite (`xpaths_cache`) renovado automaticamente a cada 24h (configurável via `XPATH_TTL_SEGUNDOS`).
* Em caso de indisponibilidade momentânea do Firestore, há fallback automático para o último valor válido em cache.
* Pelo painel `/admin` (**Config & XPaths**), é possível editar os JSONs (gravando no Firestore e atualizando o cache imediatamente) e forçar sincronização via **Sincronizar do Firebase**.

### 3. Parâmetros de Negócio (`config.txt`)

Os parâmetros dinâmicos de operação ficam em `config.txt` (lidos por `config.py` e editáveis em tempo real pelo painel `/admin`):

* **Precificação e planos:** `BOT_VALUE`, `numeroDeBotsIniciais`, `LIMITE_BOTS_PREMIUM`, `BOTS_PREMIUM`, `INDICACOES`, `indicacaoPremioBots`.
* **Cliente / Bot:** `VERSION_SOFTWARE`, `TYPE_BOT_VERSION`, `TIME_COOLDOWN`.
* **Validação SIGAA/CAS:** `SIGAA_MAX_CONCORRENCIA`, `SIGAA_FILA_TIMEOUT`, `SIGAA_HTTP_TIMEOUT`.
* **Coleta de oferta do SIGAA:** `OFERTA_MODO` (`AUTO` ou `MANUAL`), `OFERTA_ANO`, `OFERTA_SEMESTRE` (`1`, `2` ou `4` para verão), `OFERTA_INTERVALO_HORAS`.
* **Gateway PIX ativo:** `PIX_GATEWAY` (`PAGBANK` ou `STRIPE`).

### 4. Instalação e Execução

1. Crie um ambiente virtual e instale as dependências:
   ```bash
   pip install -r requirements.txt
   ```
2. Inicie o servidor com Gunicorn:
   ```bash
   gunicorn -c gunicorn.conf.py app:app
   ```

Em produção (Linux/systemd), o serviço pode ser gerenciado via `systemctl`:
```bash
sudo systemctl status unbotServer
sudo systemctl restart unbotServer
sudo journalctl -u unbotServer -f
```

#### Contêiner

É assim que o servidor roda na VPS. Requer Docker e um `.env` na raiz; use nele credenciais de **desenvolvimento**, porque um `.env` de produção mexe em dados e cobranças reais.

```bash
make dev     # sobe em http://localhost:5001
make check   # suítes, imagem x86 e teste de subida sem internet
make lock    # regera requirements.lock depois de mudar requirements.txt
```

* A imagem instala `requirements.lock` (versões exatas e com hash), não `requirements.txt`.
* `config.txt`, `oferta.json`, banco, backups e logs ficam no volume `/data`. No primeiro boot, o `config.txt` do repositório é copiado para lá; depois disso, os valores são editados pelo `/admin` e o arquivo do repositório só acrescenta chaves novas.
* No `.env`, coloque entre aspas simples valores com `$` ou `#` e a `FIREBASE_PRIVATE_KEY`, com `\n` escapado.
* O stdout sai em JSON com matrícula, CPF, e-mail, nome e IP mascarados. O arquivo exibido no `/admin` continua completo.
* Rode sempre uma única cópia: o SQLite e os locks não são compartilhados entre contêineres.

#### Infraestrutura do servidor

Em produção, este projeto divide uma VPS com outros. O que é comum a todos fica no repositório privado [VPS-Infra](https://github.com/TagFernandes/VPS-Infra); comece pelo `README.md` e pelo `docs/planos/PLANO_INFRA.md` de lá.

| Assunto | Onde fica |
|---|---|
| Domínio, HTTPS, rotas bloqueadas e tamanho máximo das requisições | Infra, em `apps/unbot/site.caddy` |
| Métricas coletadas, sondas, alertas e painéis | Infra, em `apps/unbot/` |
| Logs | A infra lê a saída do contêiner e guarda por 7 dias |
| Código, imagem, `.env`, SQLite e deploy | Aqui |

O que a infra espera deste projeto; ao mudar um destes pontos, ajuste os dois repositórios:

- a API atende na porta 5000, com o nome `unbot-api`, na rede Docker `edge-unbot`, sem publicar portas;
- há um único proxy na frente, o Caddy, que informa o IP real do cliente;
- `/health` responde sem consultar o Firestore, e `/metrics` e `/health?full=1` são bloqueados para fora;
- nomes de métricas, eventos de `registrar_evento` e o intervalo da checagem de PIX (5 min): os alertas dependem deles. O intervalo da oferta é livre no `/admin`: o alerta só dispara depois de 2 semanas sem coleta concluída.

#### Deploy

```bash
make check          # testa o código e gera a imagem, só neste computador
make publicar       # testa o commit atual e envia a imagem ao GHCR; a produção não muda
make deploy         # o mesmo e, em seguida, troca a versão na VPS; se já foi publicada, só troca
make rollback       # volta à versão anterior; repetir desfaz o rollback
make deploy-ensaio  # ensaia tudo neste computador, sem conectar na VPS
```

Na VPS, em `/opt/apps/unbot`:

```bash
make up                            # põe no ar a última imagem publicada
make up VERSAO=<commit completo>   # põe no ar uma versão específica
make rollback                      # volta à versão anterior
```

O `Makefile` e o script da VPS vêm dentro da imagem e são atualizados a cada troca; o primeiro `make deploy` os instala. A VPS não precisa do repositório. Depois de um rollback, `make up` volta a pôr no ar a última publicada.

O `make publicar` e o `make deploy` só aceitam um commit que já esteja no GitHub, sem alterações pendentes. Eles testam a própria imagem x86 que será enviada. Na VPS, o contêiner antigo é encerrado antes de o novo iniciar, então a API fica fora por alguns segundos. Se a versão nova não responder em `/health?full=1`, a anterior volta sozinha.

O rollback troca a imagem e o `compose.yaml`, mas **não desfaz mudanças no SQLite**: alterações no banco precisam funcionar também com a versão anterior.

Preparo, uma única vez:

1. **No Mac**, autorizar o envio ao GHCR:
   ```bash
   gh auth refresh -h github.com -s write:packages
   gh auth token | docker login ghcr.io -u SEU_USUARIO --password-stdin
   ```
2. **Na VPS**, fazer `docker login ghcr.io` com um token que só tenha `read:packages`.
3. **Na VPS**, criar `/opt/apps/unbot` e nela o `.env`, com permissão 600.

O SSH usa o atalho `vps` do `~/.ssh/config`. Atalho, pasta e registro podem ser trocados pelas variáveis descritas em `ops/deploy.py`. Depois de editar o `.env` na VPS, aplique com `docker compose up -d` em `/opt/apps/unbot`.

### 5. Checagem de Inicialização e Diagnóstico (`startup_check.py`)

Ao subir pelo Gunicorn (`gunicorn.conf.py` → `on_starting`) ou diretamente pelo `app.py`, `startup_check.py` executa uma validação **fail-fast**: o servidor só inicia se dependências, variáveis obrigatórias do `.env`, credenciais do Firebase (com 1 leitura real no Firestore), `config.txt` e diretórios locais (SQLite, `LOG_DIR`, `PROMETHEUS_MULTIPROC_DIR`) estiverem válidos.

Também pode ser executado via CLI:
```bash
# Mesma checagem do boot (local + 1 leitura no Firestore)
.venv/bin/python startup_check.py

# Somente checagens locais/offline (0 leituras no Firestore e 0 chamadas externas)
.venv/bin/python startup_check.py --local

# Checagem completa incluindo APIs externas (Firestore, PagBank, Stripe, SIGAA e Loki/OTel)
.venv/bin/python startup_check.py --online

# Saída estruturada em JSON (para scripts/CI)
.venv/bin/python startup_check.py --online --json
```

No painel `/admin`, a aba **Diagnóstico** exibe o relatório do último boot, executa checagens locais automaticamente e oferece **Checagem Completa (Online)** sob demanda.

### 6. Testes Automatizados (Offline)

Todos os testes em `testes/` rodam **100% offline** usando Firestore mockado em memória e SQLite temporário, sem tocar em produção nem em APIs externas. Execute cada suíte em seu próprio processo (para isolar os mocks de módulo):

```bash
python testes/rodar_todos.py   # todas ao mesmo tempo

python -m unittest testes/testar_premium.py -v
python -m unittest testes/testar_admin.py -v
python -m unittest testes/testar_pix_dual.py -v
python -m unittest testes/testar_oferta.py -v
python -m unittest testes/testar_startup_check.py -v
python -m unittest testes/testar_conteiner.py -v
python -m unittest testes/testar_metricas.py -v

# Regressão da validação local de senha no CAS/SIGAA (offline)
python testes/testar_siloc.py
```

### 7. Limpeza Semestral (`reset_Data.py`)

Para virada de semestre, o reset pode ser feito pelo painel `/admin` (**Manutenção**, com backup automático pré-reset) ou via CLI com `reset_Data.py`:

1. Exige confirmação manual e validação de senha via `RESET_PASSWORD` (ou `ADMIN_PASSWORD`, como fallback) definida no `.env`.
2. Opera exclusivamente no SQLite local (`SQLITE_PATH`), preservando os cadastros permanentes de `alunos` no Firestore.
3. Permite limpar individualmente as tabelas `tasks`, `pedidos`, `cupons` e `saldos` (novos acessos recriam o saldo inicial automaticamente) e executa `VACUUM` ao final.

---

## Documentação Técnica

### Stack Tecnológico

* **Linguagem / Framework:** Python 3.x + Flask + Gunicorn (`gthread`)
* **Persistência Híbrida:**
  * **Google Firebase Firestore:** dados permanentes (`alunos`: `matricula`, `senha`, `cpf`, `nascimento`; e coleção `xpaths`: `xpaths`, `xpaths_bot2`, `xpaths_bot2_metadados`).
  * **SQLite (modo WAL):** dados semestrais e transacionais (`saldos`, `tasks`, `pedidos`, `cupons`, `controle_jobs`) e cache local de XPaths (`xpaths_cache`).
* **Autenticação:** JWT (`Flask-JWT-Extended`) para API cliente (header Bearer) e painel `/admin` (cookie `HttpOnly` restrito ao path `/admin`), com validação de credenciais acadêmicas diretamente no CAS/SIGAA da UnB.
* **Pagamentos:**
  * **Cartão de Crédito:** PagBank (PagSeguro).
  * **PIX (Dual Gateway):** PagBank e Stripe, com alternância dinâmica via `PIX_GATEWAY` e ambos os webhooks ativos em paralelo.
* **Observabilidade:** Logs (stdout + arquivo rotativo + Loki opcional), Métricas (Prometheus multiprocess) e Tracing (OpenTelemetry OTLP opcional).

---

### Arquitetura de Módulos

#### 1. Core e API Gateway (`app.py`)
Ponto de entrada da aplicação Flask. Configura CORS, `ProxyFix`, JWT, middlewares de observabilidade, rate limiting de endpoints públicos e inicializa as threads de background (verificação de PIX e atualização de oferta).
* **Endpoints de Bot:** `/bot-*`, `/bot-xpaths`, `/bot2-xpaths`, `/bot-version`, `/checkUpdateSoftware`, `/GetTimeCoolDown`.
* **Endpoints de Conta:** `/login`, `/cadastro`, `/reset_pass`, `/Update_userData`, `/deleteAccount`, `/verifyLogin`, `/mainView`, `/userData`, `/indicacoes`, `/verifyPremium`.
* **Endpoints de Pagamento:** `/getPrice`, `/verifyCupom`, `/getPublicKey`, `/CardPaymentController`, `/PixPaymentController`, `/PixGetData`, `/GetOpenPix`, `/webhook/pagbank`, `/webhook/stripe`.

#### 2. Painel Administrativo (`admin.py`, `templates/admin/index.html`, `static/admin/admin.js`)
Blueprint registrado em `/admin` com autenticação dedicada (cookie `HttpOnly` + claim `role=admin`, sem CORS cross-origin e com bloqueio temporário por IP após tentativas inválidas).
* **Funcionalidades:** dashboard operacional, gestão de usuários/saldos/dados, consulta/aprovação/cancelamento de pedidos PIX nos gateways, CRUD de cupons, gerenciamento de tasks, editor de `config.txt` e XPaths (com sincronização Firestore), controle/busca da oferta SIGAA, backups consistentes via SQLite `.backup()`, reset semestral, visualização de logs e diagnóstico do servidor.

#### 3. Camada de Persistência (`bd.py`)
Abstrai a arquitetura híbrida Firestore + SQLite (WAL com `busy_timeout`). Implementa transações atômicas (`BEGIN IMMEDIATE`) para criação/remoção de tasks, débito/crédito de saldo, consumo de cupons, bonificação por indicações e confirmação idempotente de pagamentos.

#### 4. Validação de Credenciais Acadêmicas (`verificadorSenha.py`)
Valida matrícula e senha diretamente no fluxo HTTP do **CAS/SIGAA da UnB** (`SIGAA_LOGIN_URL`), sem dependência de navegador externo nem serviço intermediário.
* **Controle de Concorrência:** limita autenticações simultâneas entre threads e workers (`fcntl.flock` no Linux / `Condition` no Windows) com parâmetros dinâmicos lidos de `config.txt` (`SIGAA_MAX_CONCORRENCIA`, `SIGAA_FILA_TIMEOUT`, `SIGAA_HTTP_TIMEOUT`).

#### 5. Pagamentos PIX Dual Gateway (`pixCode.py` e `pixCode_stripe.py`)
`pixCode.py` atua como roteador entre **PagBank** e **Stripe** (`pixCode_stripe.py`), alternável em tempo real via `PIX_GATEWAY`:
* **Roteamento consistente:** novos pedidos usam o gateway ativo em `config.txt`, mas consultas, webhooks e varredura periódica sempre roteiam cada pedido ao seu gateway de origem (`ORDE_...` → PagBank; `pi_...` → Stripe).
* **Confirmação em duas camadas (idempotente):**
  * **Webhooks:** `/webhook/pagbank` (reconsulta autenticada em `GET /orders/{id}` como fonte da verdade) e `/webhook/stripe` (validação criptográfica HMAC via `Stripe-Signature`).
  * **Varredura periódica:** `threadVerifyPaymentPix` / `checkPixTimeControl` reconfere pedidos pendentes em ambos os gateways caso algum webhook falhe.
* **QR Code:** entrega a imagem PNG em base64 padrão pronta para `data:image/png;base64,...`.

#### 6. Coleta de Ofertas do SIGAA (`ListaOferta.py`)
Coleta as disciplinas ofertadas na UnB diretamente do portal público do SIGAA via HTTP + BeautifulSoup4, mantendo o cache local `oferta.json` atualizado em background.
* **Período automático (`OFERTA_MODO=AUTO`):** Fev–Mai (`1`), Jun–Out (`2`) e Nov–Jan (`4` — verão).
* **Consulta:** normaliza nomes de professores, códigos e horários para validação rápida sem bloquear requisições.

#### 7. Diagnóstico de Boot (`startup_check.py`)
Valida dependências Python, variáveis de ambiente, integridade de `config.txt`, SQLite, diretórios graváveis e conectividade externa (`--online`), persistindo o resumo do último boot para exibição no painel `/admin`.

#### 8. Observabilidade (`telemetria.py`)
Centraliza logs estruturados (stdout + arquivo rotativo em `logs/unbot-server.log` + Loki opcional), métricas Prometheus multiprocess e correlação com traces OpenTelemetry (`trace_id` + `request_id`). Mascaramento automático de campos sensíveis (senhas, cartões, tokens, CPF/matrícula) antes de gravar logs.

---

### Endpoints Operacionais e Webhooks

| Rota | Descrição |
|---|---|
| `GET /admin` | Interface web do painel administrativo (autenticação via `/admin/api/login`). |
| `GET /health` | Liveness/readiness. `?full=1` verifica também Firestore (com cache TTL), SQLite e `oferta.json`. |
| `GET /metrics` | Métricas Prometheus agregadas dos workers Gunicorn (recomenda-se restringir acesso no proxy reverso). |
| `POST /webhook/pagbank` | Notificações de pagamento PagBank (revalidadas via API). |
| `POST /webhook/stripe` | Notificações assinadas da Stripe (`Stripe-Signature`). |
| `POST /ReciveAppmax` | Rota legada mantida por compatibilidade; dispara varredura de PIX pendentes. |
| `POST /deleteAccount` | Exclui permanentemente a conta (Firestore + SQLite) após validar matrícula e senha no SIGAA/CAS. |
| `POST /verifyPremium` | Retorna `free` (HTTP 200) ou `premium` (HTTP 401), conforme contrato do frontend. |

---

### Variáveis de Ambiente

| Variável | Padrão | Descrição |
|---|---|---|
| `JWT_SECRET_KEY` | *(obrigatória)* | Segredo de assinatura JWT |
| `ADMIN_USER` | `admin` | Usuário do painel `/admin` |
| `ADMIN_PASSWORD` | *(obrigatória)* | Senha do painel `/admin` |
| `RESET_PASSWORD` | `ADMIN_PASSWORD` | Senha opcional dedicada ao script CLI `reset_Data.py` |
| `FIREBASE_PROJECT_ID` | *(obrigatória)* | `project_id` da Service Account do Firebase |
| `FIREBASE_CLIENT_EMAIL` | *(obrigatória)* | `client_email` da Service Account do Firebase |
| `FIREBASE_PRIVATE_KEY` | *(obrigatória)* | `private_key` PEM da Service Account (com `\n` escapado) |
| `AUTH_TOKEN_PAGSEGURO` | *(obrigatória)* | Token da API PagBank/PagSeguro (cartão e PIX) |
| `PAGBANK_BASE_URL` | `https://api.pagseguro.com` | URL base da API PagBank |
| `STRIPE_SECRET_KEY` | *(opcional)* | Chave secreta/restrita da Stripe (obrigatória se `PIX_GATEWAY=STRIPE`) |
| `STRIPE_WEBHOOK_SECRET` | *(opcional)* | Signing secret `whsec_...` do webhook Stripe |
| `PIX_NOTIFICATION_URL` | `https://api.unbot.com.br/webhook/pagbank` | URL de webhook enviada nos pedidos PagBank |
| `PIX_EXPIRACAO_SEGUNDOS` | `3600` | Validade do QR Code PIX em segundos |
| `PIX_TOLERANCIA_EXPIRACAO_SEGUNDOS` | `600` | Carência antes de cancelar PIX vencido na varredura automática |
| `CORS_ORIGINS` | `https://unbot.com.br,https://www.unbot.com.br,http://localhost:5173` | Origens permitidas para a API cliente (não aplicado ao `/admin`) |
| `DATA_DIR` | *(junto do código)* | Pasta de `config.txt`, `oferta.json`, banco, backups e logs (`/data` no contêiner) |
| `SQLITE_PATH` | `./data/unbot.db` | Caminho do banco SQLite local |
| `XPATH_TTL_SEGUNDOS` | `86400` | TTL do cache local de XPaths antes de reconsultar o Firestore |
| `SIGAA_LOGIN_URL` | `https://sigaa.unb.br/` | URL inicial do login SIGAA/CAS |
| `SIGAA_CONNECT_TIMEOUT` | `5` | Timeout de conexão (segundos) para chamadas ao SIGAA |
| `SIGAA_TURMAS_URL` | `https://sigaa.unb.br/sigaa/public/turmas/listar.jsf?aba=p-ensino` | URL da consulta pública de turmas |
| `OFERTA_PAUSA_DEPARTAMENTO` | `0.2` | Pausa em segundos entre consultas de departamentos na coleta |
| `DESATIVAR_THREAD_OFERTA` | `false` | `1`/`true` desativa a thread de coleta periódica (útil em testes) |
| `GUNICORN_WORKER_CLASS` | `gthread` | Classe de worker do Gunicorn |
| `GUNICORN_WORKERS` | `1` | Número de workers Gunicorn |
| `GUNICORN_THREADS` | `8` | Número de threads por worker |
| `GUNICORN_BIND` | `0.0.0.0:5000` | Endereço e porta de escuta |
| `GUNICORN_TIMEOUT` | `60` | Timeout do worker (loga stack trace em caso de abort) |
| `ENVIRONMENT` | `production` | Ambiente reportado em telemetria e checagens |
| `LOG_LEVEL` | `INFO` | Nível de log (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `LOG_CONSOLE_JSON` | `false` | `true` emite o stdout em JSON com dados pessoais mascarados (ligado no contêiner) |
| `GUNICORN_ACCESSLOG` | `-` | Destino do log de acesso do Gunicorn; vazio desliga (desligado no contêiner) |
| `LOG_DIR` | `./logs` | Diretório do arquivo rotativo `unbot-server.log` |
| `LOKI_ENABLED` / `LOKI_URL` | `false` / `http://localhost:3100/loki/api/v1/push` | Envio opcional de logs para Grafana Loki |
| `OTEL_ENABLED` / `OTEL_EXPORTER_OTLP_ENDPOINT` | `false` / `localhost:4317` | Exportação opcional de traces OpenTelemetry |
| `SKIP_STARTUP_CHECK` | `false` | `1`/`true` pula o fail-fast na inicialização (apenas depuração) |

---

### Fluxos Principais

1. **Cadastro / Login:**
   * No cadastro (`/cadastro`), redefinição (`/reset_pass`) ou exclusão (`/deleteAccount`), `verificadorSenha.py` valida a matrícula e senha diretamente no CAS/SIGAA da UnB.
   * O cadastro permanente (`alunos`) é salvo no Firestore com hash da senha e o saldo semestral (`saldos`) no SQLite.
   * No `/login`, a senha é comparada com o hash salvo e um token JWT é emitido.
2. **Criação e Execução de Tasks:**
   * Usuário solicita monitoramento de uma disciplina; `ListaOferta.py` valida a turma em `oferta.json`.
   * `bd.py` cria a task e debita 1 crédito atomicamente no SQLite.
   * O bot cliente busca suas tasks e os seletores (`/bot-xpaths` ou `/bot2-xpaths`).
3. **Compra de Créditos / Premium:**
   * Usuário inicia compra via PIX (`/PixPaymentController`) ou Cartão (`/CardPaymentController`).
   * Para PIX, `pixCode.py` gera a cobrança no gateway ativo (`PAGBANK` ou `STRIPE`) e confirma via webhook + varredura periódica de redundância.
   * Para cartão, cada usuário tem no máximo uma cobrança em aberto: uma nova tentativa é recusada (HTTP 409) até o PagBank aprovar ou recusar a anterior, ou por 30 minutos se ele não respondeu.
   * Cada usuário tem no máximo um pagamento pagável: um PIX aberto na Stripe é cancelado antes de gerar outro (valor ou cupom diferente) ou de cobrar um cartão. Se a Stripe não confirmar o cancelamento, nada novo é cobrado. O PagBank não oferece esse cancelamento: um PIX aberto nele bloqueia outro PIX até expirar, mas não o cartão. Com cartão em aberto, nenhum PIX é gerado.
   * Se ainda assim alguém pagar de novo já sendo Premium por outro pagamento, o evento `pago_em_duplicidade` registra o caso para reembolso.
   * Ao confirmar, `bd.py` ativa o status Premium / credita os bots atomicamente no SQLite.
