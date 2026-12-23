import os
import threading

import caminhos
from telemetria import logger

ARQUIVO_CONFIG = caminhos.config()
try:
    _chaves_novas = caminhos.preparar_config()
    if _chaves_novas:
        logger.info(
            "config.txt em %s recebeu %s chave(s): %s",
            ARQUIVO_CONFIG, len(_chaves_novas), ", ".join(_chaves_novas),
            extra={"componente": "configuracao"},
        )
except OSError as _erro_config:
    logger.error(
        "Não foi possível preparar o config.txt em %s: %s", ARQUIVO_CONFIG, _erro_config,
        extra={"componente": "configuracao"},
    )

_config_lock = threading.Lock()
_config_cache = {"chave": None, "dados": None}


def _invalidar_cache_config():
    _config_cache["chave"] = None
    _config_cache["dados"] = None


def read_config():
    try:
        st = os.stat(ARQUIVO_CONFIG)
        chave_cache = (ARQUIVO_CONFIG, st.st_mtime_ns, st.st_size)
    except OSError:
        chave_cache = None

    if chave_cache is not None and _config_cache["chave"] == chave_cache and _config_cache["dados"] is not None:
        return dict(_config_cache["dados"])

    config = {}
    try:
        # Caminho absoluto: com "./config.txt" bastava o processo rodar de
        # outro diretório para toda a configuração vir vazia e os endpoints
        # quebrarem com KeyError sem explicação.
        with open(ARQUIVO_CONFIG, "r", encoding="utf-8") as file:
            for numero, line in enumerate(file, start=1):
                # Ignorar linhas em branco e comentários
                line = line.strip()
                if line and not line.startswith("#"):
                    if "=" not in line:
                        logger.warning(
                            "config.txt linha %s ignorada (sem '='): %r", numero, line,
                            extra={"componente": "configuracao"},
                        )
                        continue
                    key, value = line.split("=", 1)  # Divide em chave e valor
                    config[key.strip()] = value.strip()
        if chave_cache is not None:
            _config_cache["chave"] = chave_cache
            _config_cache["dados"] = dict(config)
    except FileNotFoundError:
        _invalidar_cache_config()
        logger.error(
            "Arquivo de configuração não encontrado em %s", ARQUIVO_CONFIG,
            extra={"componente": "configuracao"},
        )
    except Exception as e:
        logger.exception(
            "ERRO config.py: não foi possível ler %s (%s): %s",
            ARQUIVO_CONFIG, type(e).__name__, e,
            extra={"componente": "configuracao"},
        )
    return config


def _obter(chave, conversor, padrao):
    """Lê uma chave do config.txt dizendo exatamente o que está errado quando
    ela falta ou tem valor inválido, em vez de estourar KeyError/ValueError
    dentro do endpoint."""
    valor = read_config().get(chave)
    if valor is None:
        logger.error(
            "Chave '%s' ausente em %s — usando o padrão %r",
            chave, ARQUIVO_CONFIG, padrao, extra={"componente": "configuracao", "chave": chave},
        )
        return padrao
    try:
        return conversor(valor)
    except (TypeError, ValueError) as e:
        logger.error(
            "Chave '%s' com valor inválido (%r) em %s: %s — usando o padrão %r",
            chave, valor, ARQUIVO_CONFIG, e, padrao,
            extra={"componente": "configuracao", "chave": chave},
        )
        return padrao


def getValorBot():
    return _obter("BOT_VALUE", float, 0.0)


def getSoftwareVersion():
    return _obter("VERSION_SOFTWARE", str, "desconhecida")


def getTimeCool():
    return _obter("TIME_COOLDOWN", int, 0)


def getNumIndicacoesPremium():
    return _obter("INDICACOES", int, 0)


def getLimiteBotsPremium():
    return _obter("LIMITE_BOTS_PREMIUM", int, 100)


def getBotsPremium():
    return _obter("BOTS_PREMIUM", int, 10000)


def getBotsIniciais():
    return _obter("numeroDeBotsIniciais", int, 1)


def getIndicacaoPremioBots():
    return _obter("indicacaoPremioBots", int, 10000)


def getSigaaMaxConcorrencia():
    return max(1, _obter("SIGAA_MAX_CONCORRENCIA", int, 3))


def getSigaaFilaTimeout():
    return max(0, _obter("SIGAA_FILA_TIMEOUT", int, 5))


def getSigaaHttpTimeout():
    return max(3, _obter("SIGAA_HTTP_TIMEOUT", int, 15))


def getOfertaModo():
    modo = str(_obter("OFERTA_MODO", str, "AUTO")).strip().upper()
    return modo if modo in ("AUTO", "MANUAL") else "AUTO"


def getOfertaAno():
    return max(2000, _obter("OFERTA_ANO", int, 2026))


def getOfertaSemestre():
    sem = _obter("OFERTA_SEMESTRE", int, 1)
    return sem if sem in (1, 2, 4) else 1


def getOfertaIntervaloHoras():
    return max(1, _obter("OFERTA_INTERVALO_HORAS", int, 12))


def getPixGateway():
    gateway = str(_obter("PIX_GATEWAY", str, "PAGBANK")).strip().upper()
    return gateway if gateway in ("STRIPE", "PAGBANK") else "PAGBANK"


def usuario_eh_premium(dados):
    """Retorna True se o saldo do usuário indica status Premium.

    Usa a flag explícita `premium` quando presente (desacoplada do saldo de
    bots); mantém fallback para `bot >= LIMITE_BOTS_PREMIUM` apenas para
    estruturas legadas que não carregam o campo `premium`.
    """
    if not isinstance(dados, dict):
        return False
    if "premium" in dados and dados["premium"] is not None:
        return bool(dados["premium"])
    return dados.get("bot", 0) >= getLimiteBotsPremium()


# Metadados das chaves conhecidas do config.txt para validação e exibição no painel admin
CAMPOS_CONFIG = [
    {
        "chave": "BOT_VALUE",
        "tipo": "float",
        "min": 0.0,
        "descricao": "Valor em reais (R$) cobrado por unidade de bot / pacote",
    },
    {
        "chave": "VERSION_SOFTWARE",
        "tipo": "str",
        "descricao": "Versão atual do software cliente para verificação de atualização",
    },
    {
        "chave": "TIME_COOLDOWN",
        "tipo": "int",
        "min": 0,
        "descricao": "Tempo de cooldown (em segundos) entre execuções do bot",
    },
    {
        "chave": "numeroDeBotsIniciais",
        "tipo": "int",
        "min": 0,
        "descricao": "Quantidade inicial de bots que todo usuário recebe ao se cadastrar",
    },
    {
        "chave": "LIMITE_BOTS_PREMIUM",
        "tipo": "int",
        "min": 1,
        "descricao": "Quantidade mínima de bots para o usuário ser considerado Premium",
    },
    {
        "chave": "BOTS_PREMIUM",
        "tipo": "int",
        "min": 1,
        "descricao": "Quantidade de bots creditada ao adquirir o plano Premium via pagamento",
    },
    {
        "chave": "indicacaoPremioBots",
        "tipo": "int",
        "min": 0,
        "descricao": "Quantidade de bots creditada ao atingir a meta de indicações",
    },
    {
        "chave": "INDICACOES",
        "tipo": "int",
        "min": 0,
        "descricao": "Número de indicações necessárias para ganhar o prêmio",
    },
    {
        "chave": "TYPE_BOT_VERSION",
        "tipo": "int",
        "min": 1,
        "descricao": "Tipo/versão de operação do bot (/bot-version)",
    },
    {
        "chave": "SIGAA_MAX_CONCORRENCIA",
        "tipo": "int",
        "min": 1,
        "descricao": "Máximo de validações simultâneas de senha no SIGAA/CAS",
    },
    {
        "chave": "SIGAA_FILA_TIMEOUT",
        "tipo": "int",
        "min": 0,
        "descricao": "Tempo máximo (segundos) aguardando vaga na fila de validação do SIGAA",
    },
    {
        "chave": "SIGAA_HTTP_TIMEOUT",
        "tipo": "int",
        "min": 3,
        "descricao": "Timeout (segundos) de leitura das requisições HTTP ao SIGAA/CAS",
    },
    {
        "chave": "OFERTA_MODO",
        "tipo": "str",
        "opcoes": ["AUTO", "MANUAL"],
        "maiusculo": True,
        "descricao": "Modo de escolha do período da oferta do SIGAA (AUTO ou MANUAL)",
    },
    {
        "chave": "OFERTA_ANO",
        "tipo": "int",
        "min": 2000,
        "max": 2100,
        "descricao": "Ano da oferta usado quando OFERTA_MODO=MANUAL",
    },
    {
        "chave": "OFERTA_SEMESTRE",
        "tipo": "int",
        "opcoes": [1, 2, 4],
        "descricao": "Semestre da oferta usado quando OFERTA_MODO=MANUAL (1, 2 ou 4 para verão)",
    },
    {
        "chave": "OFERTA_INTERVALO_HORAS",
        "tipo": "int",
        "min": 1,
        "max": 168,
        "descricao": "Intervalo (em horas) entre coletas automáticas da oferta no SIGAA",
    },
    {
        "chave": "PIX_GATEWAY",
        "tipo": "str",
        "opcoes": ["STRIPE", "PAGBANK"],
        "maiusculo": True,
        "descricao": "Gateway ativo para geração de novos pagamentos PIX (STRIPE ou PAGBANK)",
    },
]

_CAMPOS_POR_CHAVE = {c["chave"]: c for c in CAMPOS_CONFIG}


def get_config_estruturado():
    """Retorna lista de campos conhecidos com valores atuais + eventuais chaves extras."""
    atual = read_config()
    itens = []
    for meta in CAMPOS_CONFIG:
        itens.append({
            **meta,
            "valor": atual.get(meta["chave"], ""),
        })
    extras = {k: v for k, v in atual.items() if k not in _CAMPOS_POR_CHAVE}
    return {"campos": itens, "extras": extras, "raw": atual}


def salvar_config(novos_valores: dict) -> dict:
    """Valida e salva alterações em config.txt preservando comentários e ordem.

    Usa arquivo temporário + os.replace para escrita atômica entre workers.
    Retorna um dicionário {chave: (antigo, novo)} com as chaves modificadas.
    """
    if not isinstance(novos_valores, dict) or not novos_valores:
        raise ValueError("Nenhum valor informado para salvar.")

    validados = {}
    for chave, valor_bruto in novos_valores.items():
        if chave not in _CAMPOS_POR_CHAVE:
            raise ValueError(f"Chave de configuração não permitida: {chave!r}")

        meta = _CAMPOS_POR_CHAVE[chave]
        tipo = meta["tipo"]
        if valor_bruto is None or str(valor_bruto).strip() == "":
            raise ValueError(f"Valor obrigatório para '{chave}'.")

        texto = str(valor_bruto).strip()
        if "\n" in texto or "\r" in texto:
            raise ValueError(f"Valor inválido para '{chave}' (quebra de linha não permitida).")

        if tipo == "float":
            try:
                num = float(texto.replace(",", "."))
            except ValueError:
                raise ValueError(f"'{chave}' deve ser um número decimal válido.")
            if "min" in meta and num < meta["min"]:
                raise ValueError(f"'{chave}' deve ser >= {meta['min']}.")
            if "max" in meta and num > meta["max"]:
                raise ValueError(f"'{chave}' deve ser <= {meta['max']}.")
            validados[chave] = f"{num:g}"
        elif tipo == "int":
            try:
                num = int(texto)
            except ValueError:
                raise ValueError(f"'{chave}' deve ser um número inteiro válido.")
            if "min" in meta and num < meta["min"]:
                raise ValueError(f"'{chave}' deve ser >= {meta['min']}.")
            if "max" in meta and num > meta["max"]:
                raise ValueError(f"'{chave}' deve ser <= {meta['max']}.")
            if "opcoes" in meta and num not in meta["opcoes"]:
                opcoes_str = ", ".join(str(o) for o in meta["opcoes"])
                raise ValueError(f"'{chave}' deve ser um dos valores: {opcoes_str}.")
            validados[chave] = str(num)
        else:
            if meta.get("maiusculo"):
                texto = texto.upper()
            if "opcoes" in meta and texto not in meta["opcoes"]:
                opcoes_str = ", ".join(str(o) for o in meta["opcoes"])
                raise ValueError(f"'{chave}' deve ser um dos valores: {opcoes_str}.")
            validados[chave] = texto

    with _config_lock:
        atual = read_config()
        alteracoes = {}
        for chave, novo in validados.items():
            antigo = atual.get(chave)
            if antigo != novo:
                alteracoes[chave] = {"antes": antigo, "depois": novo}

        linhas_existentes = []
        if os.path.exists(ARQUIVO_CONFIG):
            with open(ARQUIVO_CONFIG, "r", encoding="utf-8") as f:
                linhas_existentes = f.readlines()

        chaves_escritas = set()
        novas_linhas = []
        for linha in linhas_existentes:
            stripped = linha.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, _ = stripped.split("=", 1)
                k_clean = k.strip()
                if k_clean in validados:
                    novas_linhas.append(f"{k_clean}={validados[k_clean]}\n")
                    chaves_escritas.add(k_clean)
                    continue
            novas_linhas.append(linha)

        for chave, valor in validados.items():
            if chave not in chaves_escritas:
                if novas_linhas and not novas_linhas[-1].endswith("\n"):
                    novas_linhas[-1] += "\n"
                novas_linhas.append(f"{chave}={valor}\n")

        tmp_path = f"{ARQUIVO_CONFIG}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.writelines(novas_linhas)
            os.replace(tmp_path, ARQUIVO_CONFIG)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise
        finally:
            _invalidar_cache_config()

    logger.info(
        "config.txt atualizado via admin (%s campo(s) alterado(s))",
        len(alteracoes),
        extra={"componente": "configuracao"},
    )
    return alteracoes
