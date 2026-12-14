import contextlib
import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

import config
from telemetria import logger, HORA_ATUALIZACAO_OFERTA, monitorar_dependencia

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None


SIGAA_PUBLIC_HOME_URL = os.getenv(
    "SIGAA_PUBLIC_HOME_URL", "https://sigaa.unb.br/sigaa/public/home.jsf"
)
SIGAA_TURMAS_URL = os.getenv(
    "SIGAA_TURMAS_URL",
    "https://sigaa.unb.br/sigaa/public/turmas/listar.jsf?aba=p-ensino",
)
SIGAA_CONNECT_TIMEOUT = float(os.getenv("SIGAA_CONNECT_TIMEOUT", "5"))
PAUSA_ENTRE_DEPARTAMENTOS = float(os.getenv("OFERTA_PAUSA_DEPARTAMENTO", "0.2"))
MAX_TENTATIVAS_DEPARTAMENTO = 2

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
nome_arquivo = os.path.join(_BASE_DIR, "oferta.json")

_HEADERS_PADRAO = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}

_LOCK_DIR = (
    "/dev/shm"
    if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK)
    else tempfile.gettempdir()
)
_LOCK_ARQUIVO = os.path.join(_LOCK_DIR, "unbot_oferta_coleta.lock")
_SCHEDULER_LOCK_ARQUIVO = os.path.join(_LOCK_DIR, "unbot_oferta_scheduler.lock")
_STATUS_ARQUIVO = os.path.join(_LOCK_DIR, "unbot_oferta_status.json")

_coleta_lock_local = threading.Lock()
_status_lock_local = threading.Lock()
_thread_iniciada_lock = threading.Lock()
_thread_oferta_iniciada = False
_parar_thread = threading.Event()

_RE_VIEWSTATE = re.compile(
    r'name=["\']javax\.faces\.ViewState["\'][^>]*value=["\']([^"\']+)["\']',
    flags=re.IGNORECASE,
)
_RE_VIEWSTATE_ALT = re.compile(
    r'value=["\']([^"\']+)["\'][^>]*name=["\']javax\.faces\.ViewState["\']',
    flags=re.IGNORECASE,
)
_RE_PARENTESES = re.compile(r"\(.*?\)")
_RE_ESPACOS = re.compile(r"\s+")

_PADROES_SESSAO_EXPIRADA = (
    "não está mais ativa",
    "n\\u00e3o est\\u00e1 mais ativa",
    "nao esta mais ativa",
    "sessão expirada",
    "sessao expirada",
)


def _semear_metrica_oferta():
    """Preenche o gauge com a data de modificação do arquivo ao subir.

    Sem isso o gauge nasce em 0 depois de todo restart, e o alerta
    OfertaDesatualizada dispara falsamente até a próxima coleta.
    """
    try:
        if os.path.exists(nome_arquivo):
            HORA_ATUALIZACAO_OFERTA.set(os.path.getmtime(nome_arquivo))
    except Exception as erro:
        logger.warning(
            "Não foi possível semear a métrica de atualização da oferta: %s",
            erro,
            extra={"componente": "oferta"},
        )


_semear_metrica_oferta()


# ---------------------------------------------------------------------------
# Cálculo de Ano e Semestre
# ---------------------------------------------------------------------------
def obter_ano_e_semestre_automatico(data: datetime = None) -> dict:
    """Calcula ano e semestre automaticamente conforme o calendário da UnB.

    Regras:
    - Fevereiro a Maio (meses 2..5): 1º semestre, ano atual
    - Junho a Outubro (meses 6..10): 2º semestre, ano atual
    - Novembro a Janeiro (meses 11, 12, 1): semestre 4 (verão), ano de menor valor
      (em nov/dez usa o ano atual; em janeiro usa ano_atual - 1).
    """
    ref = data or datetime.now()
    mes = ref.month
    ano = ref.year

    if 2 <= mes <= 5:
        return {"ano": ano, "semestre": 1}
    if 6 <= mes <= 10:
        return {"ano": ano, "semestre": 2}

    ano_verao = ano - 1 if mes == 1 else ano
    return {"ano": ano_verao, "semestre": 4}


def obter_periodo_efetivo(data: datetime = None) -> dict:
    """Retorna o período efetivo considerando OFERTA_MODO (AUTO ou MANUAL)."""
    modo = config.getOfertaModo()
    auto = obter_ano_e_semestre_automatico(data)
    ano_cfg = config.getOfertaAno()
    sem_cfg = config.getOfertaSemestre()

    if modo == "MANUAL":
        ano = ano_cfg
        semestre = sem_cfg
    else:
        ano = auto["ano"]
        semestre = auto["semestre"]

    return {
        "modo": modo,
        "ano": ano,
        "semestre": semestre,
        "ano_automatico": auto["ano"],
        "semestre_automatico": auto["semestre"],
        "ano_config": ano_cfg,
        "semestre_config": sem_cfg,
    }


# ---------------------------------------------------------------------------
# Controle de Lock e Estado Compartilhado entre Workers
# ---------------------------------------------------------------------------
def _estado_inicial_coleta() -> dict:
    return {
        "em_andamento": False,
        "origem": None,
        "ano": None,
        "semestre": None,
        "departamento_atual": 0,
        "total_departamentos": 0,
        "departamento_nome": "",
        "disciplinas_coletadas": 0,
        "departamentos_com_erro": 0,
        "iniciada_em": None,
        "atualizada_em": None,
        "finalizada_em": None,
        "ultimo_sucesso": None,
        "ultimo_erro": None,
    }


def _ler_estado_coleta() -> dict:
    estado = _estado_inicial_coleta()
    try:
        if os.path.exists(_STATUS_ARQUIVO):
            with open(_STATUS_ARQUIVO, "r", encoding="utf-8") as f:
                salvo = json.load(f)
            if isinstance(salvo, dict):
                estado.update(salvo)
    except Exception:
        pass
    return estado


def _salvar_estado_coleta(parcial: dict):
    with _status_lock_local:
        estado = _ler_estado_coleta()
        estado.update(parcial)
        estado["atualizada_em"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tmp = f"{_STATUS_ARQUIVO}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(estado, f, ensure_ascii=False)
            os.replace(tmp, _STATUS_ARQUIVO)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass


@contextlib.contextmanager
def _adquirir_lock_coleta():
    """Tenta adquirir lock exclusivo de coleta (threads + processos) sem bloquear."""
    if not _coleta_lock_local.acquire(blocking=False):
        yield False
        return

    arquivo_lock = None
    try:
        if fcntl is not None:
            try:
                arquivo_lock = open(_LOCK_ARQUIVO, "a+")
                fcntl.flock(arquivo_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if arquivo_lock is not None:
                    arquivo_lock.close()
                    arquivo_lock = None
                yield False
                return
            except OSError as erro:
                logger.warning(
                    "Falha ao abrir lock de arquivo da oferta (%s): %s",
                    _LOCK_ARQUIVO,
                    erro,
                    extra={"componente": "oferta"},
                )
                if arquivo_lock is not None:
                    arquivo_lock.close()
                    arquivo_lock = None
        yield True
    finally:
        if arquivo_lock is not None:
            try:
                fcntl.flock(arquivo_lock.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                arquivo_lock.close()
            except OSError:
                pass
        _coleta_lock_local.release()


def coletaEmAndamento() -> bool:
    """Verifica com precisão se existe alguma coleta rodando neste ou em outro worker."""
    with _adquirir_lock_coleta() as livre:
        return not livre


# ---------------------------------------------------------------------------
# Parser HTML e Extrator HTTP do SIGAA
# ---------------------------------------------------------------------------
def _remover_e_final(texto: str) -> str:
    if texto.endswith(" e"):
        return texto[:-2].strip()
    if texto == "e":
        return ""
    return texto


def _extrair_viewstate(html: str) -> str:
    match = _RE_VIEWSTATE.search(html) or _RE_VIEWSTATE_ALT.search(html)
    return match.group(1) if match else ""


def _sessao_expirada(html: str) -> bool:
    baixo = html.lower()
    if any(padrao in baixo for padrao in _PADROES_SESSAO_EXPIRADA):
        return True
    if "formTurma" not in html:
        return True
    return False


def extrair_disciplinas_html(html: str) -> dict:
    """Extrai disciplinas e turmas do HTML de resultado do SIGAA.

    Mantém o formato compatível com oferta.json:
    {
        "CIC0004": {
            "Nome da Disciplina": "ALGORITMOS E PROGRAMAÇÃO",
            "Turma 01": {"Professor": "...", "Horario": "..."}
        }
    }
    """
    lista_materias = {}
    soup = BeautifulSoup(html, "html.parser")
    container = soup.find("div", id="turmasAbertas") or soup

    disciplinas = container.find_all("tr", class_="agrupador")
    for disc in disciplinas:
        titulo_el = disc.find("span", class_="tituloDisciplina")
        if not titulo_el:
            continue

        titulo = _RE_ESPACOS.sub(" ", titulo_el.get_text(" ", strip=True)).strip()
        if " - " in titulo:
            codigo, nome_disciplina = [x.strip() for x in titulo.split(" - ", 1)]
        else:
            codigo = titulo
            nome_disciplina = ""

        if not codigo:
            continue

        if codigo not in lista_materias:
            lista_materias[codigo] = {"Nome da Disciplina": nome_disciplina}

        turma_row = disc.find_next_sibling("tr")
        while turma_row and any(
            cls in (turma_row.get("class") or [])
            for cls in ("linhaPar", "linhaImpar")
        ):
            turma_td = turma_row.find("td", class_="turma")
            nome_td = turma_row.find("td", class_="nome")
            tds = turma_row.find_all("td")

            if turma_td is not None:
                numero_turma = _RE_ESPACOS.sub(" ", turma_td.get_text(strip=True))

                nome_prof_raw = nome_td.get_text(" ", strip=True) if nome_td else ""
                nome_professor = _RE_PARENTESES.sub(" e ", nome_prof_raw)
                nome_professor = _RE_ESPACOS.sub(" ", nome_professor).strip()
                nome_professor = _remover_e_final(nome_professor)

                if len(tds) > 3:
                    horario_td = tds[3]
                    for tag in horario_td.find_all(["img", "span"]):
                        tag.decompose()
                    horario_raw = horario_td.get_text(" ", strip=True)
                else:
                    horario_raw = ""

                horario_text = _RE_PARENTESES.sub("", horario_raw)
                horario_text = _RE_ESPACOS.sub(" ", horario_text).strip()

                if numero_turma:
                    lista_materias[codigo][f"Turma {numero_turma}"] = {
                        "Professor": nome_professor,
                        "Horario": horario_text,
                    }

            turma_row = turma_row.find_next_sibling("tr")

    return lista_materias


def _mesclar_ofertas(destino: dict, novas: dict):
    """Mescla disciplinas evitando sobrescrever turmas de um mesmo código."""
    for codigo, dados in novas.items():
        if codigo not in destino:
            destino[codigo] = dict(dados)
        else:
            if not destino[codigo].get("Nome da Disciplina") and dados.get("Nome da Disciplina"):
                destino[codigo]["Nome da Disciplina"] = dados["Nome da Disciplina"]
            for chave, valor in dados.items():
                if chave.startswith("Turma"):
                    destino[codigo][chave] = valor


def _abrir_sessao_sigaa(session: requests.Session, http_timeout: float) -> dict:
    """Inicializa sessão JSF no SIGAA e lê formulário, ViewState e departamentos."""
    timeout = (SIGAA_CONNECT_TIMEOUT, http_timeout)
    resp_home = session.get(SIGAA_PUBLIC_HOME_URL, timeout=timeout)
    resp_home.raise_for_status()

    resp_turmas = session.get(SIGAA_TURMAS_URL, timeout=timeout)
    resp_turmas.raise_for_status()

    soup = BeautifulSoup(resp_turmas.text, "html.parser")
    form = soup.find("form", id="formTurma") or soup.find("form", attrs={"name": "formTurma"})
    if not form:
        raise RuntimeError("Formulário 'formTurma' não encontrado na página do SIGAA.")

    view_state = ""
    vs_input = form.find("input", attrs={"name": "javax.faces.ViewState"})
    if vs_input and vs_input.get("value"):
        view_state = vs_input["value"]
    else:
        view_state = _extrair_viewstate(resp_turmas.text)
    if not view_state:
        raise RuntimeError("Campo javax.faces.ViewState ausente no formulário do SIGAA.")

    action_url = urljoin(resp_turmas.url, form.get("action") or "/sigaa/public/turmas/listar.jsf")

    nivel_grad = "G"
    select_nivel = form.find("select", id="formTurma:inputNivel")
    if select_nivel:
        for opt in select_nivel.find_all("option"):
            if "GRAD" in opt.get_text(strip=True).upper() and opt.get("value"):
                nivel_grad = opt["value"]
                break

    departamentos = []
    select_depto = form.find("select", id="formTurma:inputDepto")
    if select_depto:
        for opt in select_depto.find_all("option"):
            val = (opt.get("value") or "").strip()
            rotulo = _RE_ESPACOS.sub(" ", opt.get_text(" ", strip=True)).strip()
            if val and val != "0":
                departamentos.append((val, rotulo))

    submit_name = "formTurma:j_id_jsp_1370969402_11"
    submit_val = "Buscar"
    for inp in form.find_all("input", attrs={"type": "submit"}):
        val = (inp.get("value") or "").strip()
        name = (inp.get("name") or "").strip()
        if name and "buscar" in val.lower():
            submit_name = name
            submit_val = val
            break

    if not departamentos:
        raise RuntimeError("Nenhum departamento encontrado no formulário do SIGAA.")

    return {
        "action_url": action_url,
        "view_state": view_state,
        "nivel_grad": nivel_grad,
        "departamentos": departamentos,
        "submit_name": submit_name,
        "submit_val": submit_val,
    }


def coletarOfertaSIGAA(origem: str = "manual", _evento_iniciado: threading.Event = None) -> dict:
    """Executa a coleta completa e sequencial de ofertas diretamente no SIGAA."""
    with _adquirir_lock_coleta() as adquirido:
        if not adquirido:
            if _evento_iniciado is not None:
                _evento_iniciado.set()
            logger.info(
                "Coleta de oferta ignorada (%s): já existe outra coleta em andamento.",
                origem,
                extra={"componente": "oferta"},
            )
            return {"ok": True, "atualizado": False, "ja_em_andamento": True}

        periodo = obter_periodo_efetivo()
        ano = periodo["ano"]
        semestre = periodo["semestre"]
        http_timeout = float(config.getSigaaHttpTimeout())
        inicio_ts = time.perf_counter()
        iniciada_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        _salvar_estado_coleta({
            "em_andamento": True,
            "origem": origem,
            "ano": ano,
            "semestre": semestre,
            "departamento_atual": 0,
            "total_departamentos": 0,
            "departamento_nome": "Conectando ao SIGAA...",
            "disciplinas_coletadas": 0,
            "departamentos_com_erro": 0,
            "iniciada_em": iniciada_str,
            "finalizada_em": None,
            "ultimo_erro": None,
        })
        if _evento_iniciado is not None:
            _evento_iniciado.set()

        logger.info(
            "Iniciando coleta de oferta no SIGAA: %s.%s (modo=%s, origem=%s)",
            ano,
            semestre,
            periodo["modo"],
            origem,
            extra={"componente": "oferta", "ano": ano, "semestre": semestre},
        )

        ofertas = {}
        deptos_com_erro = 0
        total_deptos = 0

        try:
            with monitorar_dependencia("sigaa", "coletar_oferta"):
                session = requests.Session()
                session.headers.update(_HEADERS_PADRAO)
                try:
                    ctx = _abrir_sessao_sigaa(session, http_timeout)
                    departamentos = ctx["departamentos"]
                    total_deptos = len(departamentos)
                    view_state = ctx["view_state"]
                    timeout = (SIGAA_CONNECT_TIMEOUT, http_timeout)

                    _salvar_estado_coleta({
                        "total_departamentos": total_deptos,
                        "departamento_nome": "Iniciando varredura dos departamentos...",
                    })

                    for idx, (depto_id, depto_nome) in enumerate(departamentos, start=1):
                        sucesso_depto = False
                        ultimo_erro_depto = None

                        for tentativa in range(1, MAX_TENTATIVAS_DEPARTAMENTO + 1):
                            try:
                                payload = {
                                    "formTurma": "formTurma",
                                    "formTurma:inputNivel": ctx["nivel_grad"],
                                    "formTurma:inputDepto": depto_id,
                                    "formTurma:inputAno": str(ano),
                                    "formTurma:inputPeriodo": str(semestre),
                                    ctx["submit_name"]: ctx["submit_val"],
                                    "javax.faces.ViewState": view_state,
                                }
                                resp = session.post(ctx["action_url"], data=payload, timeout=timeout)
                                resp.raise_for_status()

                                if _sessao_expirada(resp.text):
                                    logger.warning(
                                        "Sessão JSF expirada no SIGAA no depto %s (%s) — renovando sessão",
                                        depto_id,
                                        depto_nome,
                                        extra={"componente": "oferta"},
                                    )
                                    session.cookies.clear()
                                    ctx = _abrir_sessao_sigaa(session, http_timeout)
                                    view_state = ctx["view_state"]
                                    continue

                                novo_vs = _extrair_viewstate(resp.text)
                                if novo_vs:
                                    view_state = novo_vs

                                if (
                                    "Não foram encontrados resultados" not in resp.text
                                    and "turmasAbertas" in resp.text
                                ):
                                    parcial = extrair_disciplinas_html(resp.text)
                                    _mesclar_ofertas(ofertas, parcial)

                                sucesso_depto = True
                                break
                            except requests.exceptions.RequestException as err_req:
                                ultimo_erro_depto = err_req
                                if tentativa < MAX_TENTATIVAS_DEPARTAMENTO:
                                    try:
                                        session.cookies.clear()
                                        ctx = _abrir_sessao_sigaa(session, http_timeout)
                                        view_state = ctx["view_state"]
                                    except Exception:
                                        pass
                            except Exception as err_parse:
                                ultimo_erro_depto = err_parse
                                break

                        if not sucesso_depto:
                            deptos_com_erro += 1
                            logger.warning(
                                "Falha ao coletar departamento %s (%s): %s",
                                depto_id,
                                depto_nome,
                                ultimo_erro_depto,
                                extra={"componente": "oferta"},
                            )

                        if idx == 1 or idx % 5 == 0 or idx == total_deptos:
                            _salvar_estado_coleta({
                                "departamento_atual": idx,
                                "total_departamentos": total_deptos,
                                "departamento_nome": depto_nome,
                                "disciplinas_coletadas": len(ofertas),
                                "departamentos_com_erro": deptos_com_erro,
                            })

                        if PAUSA_ENTRE_DEPARTAMENTOS > 0 and idx < total_deptos:
                            time.sleep(PAUSA_ENTRE_DEPARTAMENTOS)
                finally:
                    session.close()

            if not ofertas:
                msg_erro = (
                    f"Nenhuma disciplina encontrada no SIGAA para {ano}.{semestre} "
                    "(arquivo anterior mantido)."
                )
                logger.warning(msg_erro, extra={"componente": "oferta"})
                _salvar_estado_coleta({
                    "em_andamento": False,
                    "departamento_atual": total_deptos,
                    "disciplinas_coletadas": 0,
                    "departamentos_com_erro": deptos_com_erro,
                    "finalizada_em": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "ultimo_erro": msg_erro,
                })
                return {
                    "ok": False,
                    "atualizado": False,
                    "ano": ano,
                    "semestre": semestre,
                    "erro": msg_erro,
                }

            # Protege o oferta.json anterior contra sobrescrita por coleta degradada/parcial
            taxa_erro = (deptos_com_erro / total_deptos) if total_deptos > 0 else 0.0
            if total_deptos >= 5 and taxa_erro > 0.30:
                msg_erro = (
                    f"Coleta parcial abortada para {ano}.{semestre}: "
                    f"{deptos_com_erro}/{total_deptos} departamentos falharam "
                    "(arquivo anterior mantido)."
                )
                logger.error(msg_erro, extra={"componente": "oferta"})
                _salvar_estado_coleta({
                    "em_andamento": False,
                    "departamento_atual": total_deptos,
                    "disciplinas_coletadas": len(ofertas),
                    "departamentos_com_erro": deptos_com_erro,
                    "finalizada_em": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "ultimo_erro": msg_erro,
                })
                return {
                    "ok": False,
                    "atualizado": False,
                    "ano": ano,
                    "semestre": semestre,
                    "disciplinas": len(ofertas),
                    "departamentos_com_erro": deptos_com_erro,
                    "erro": msg_erro,
                }

            if deptos_com_erro > 0 and os.path.exists(nome_arquivo):
                anterior = carregarOferta()
                if isinstance(anterior, dict) and len(anterior) >= 50 and len(ofertas) < int(len(anterior) * 0.30):
                    msg_erro = (
                        f"Coleta suspeita para {ano}.{semestre}: apenas {len(ofertas)} disciplina(s) "
                        f"contra {len(anterior)} no arquivo anterior com {deptos_com_erro} depto(s) em erro "
                        "(arquivo anterior mantido)."
                    )
                    logger.error(msg_erro, extra={"componente": "oferta"})
                    _salvar_estado_coleta({
                        "em_andamento": False,
                        "departamento_atual": total_deptos,
                        "disciplinas_coletadas": len(ofertas),
                        "departamentos_com_erro": deptos_com_erro,
                        "finalizada_em": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "ultimo_erro": msg_erro,
                    })
                    return {
                        "ok": False,
                        "atualizado": False,
                        "ano": ano,
                        "semestre": semestre,
                        "disciplinas": len(ofertas),
                        "departamentos_com_erro": deptos_com_erro,
                        "erro": msg_erro,
                    }

            tmp_arquivo = f"{nome_arquivo}.tmp.{os.getpid()}"
            with open(tmp_arquivo, "w", encoding="utf-8") as arquivo:
                json.dump(ofertas, arquivo, ensure_ascii=False, indent=4)
            os.replace(tmp_arquivo, nome_arquivo)

            HORA_ATUALIZACAO_OFERTA.set_to_current_time()
            duracao = round(time.perf_counter() - inicio_ts, 1)
            fim_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            _salvar_estado_coleta({
                "em_andamento": False,
                "departamento_atual": total_deptos,
                "total_departamentos": total_deptos,
                "departamento_nome": "Concluído",
                "disciplinas_coletadas": len(ofertas),
                "departamentos_com_erro": deptos_com_erro,
                "finalizada_em": fim_str,
                "ultimo_sucesso": fim_str,
                "ultimo_erro": None,
            })

            logger.info(
                "Oferta %s.%s coletada do SIGAA com sucesso: %s disciplinas em %.1fs (%s depto(s) com erro)",
                ano,
                semestre,
                len(ofertas),
                duracao,
                deptos_com_erro,
                extra={
                    "componente": "oferta",
                    "disciplinas": len(ofertas),
                    "ano": ano,
                    "semestre": semestre,
                },
            )
            return {
                "ok": True,
                "atualizado": True,
                "ano": ano,
                "semestre": semestre,
                "disciplinas": len(ofertas),
                "departamentos_com_erro": deptos_com_erro,
                "duracao_segundos": duracao,
            }

        except Exception as erro:
            logger.exception(
                "Erro ao coletar oferta %s.%s no SIGAA: %s",
                ano,
                semestre,
                erro,
                extra={"componente": "oferta"},
            )
            _salvar_estado_coleta({
                "em_andamento": False,
                "departamento_nome": "Falha na coleta",
                "departamentos_com_erro": deptos_com_erro,
                "finalizada_em": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "ultimo_erro": str(erro),
            })
            return {
                "ok": False,
                "atualizado": False,
                "ano": ano,
                "semestre": semestre,
                "erro": str(erro),
            }


def dispararAtualizacaoOferta(origem: str = "admin") -> dict:
    """Dispara uma coleta assíncrona em background sem bloquear a requisição HTTP."""
    if coletaEmAndamento():
        return {
            "ok": True,
            "iniciada": False,
            "ja_em_andamento": True,
            "mensagem": "Já existe uma coleta de oferta em andamento.",
        }

    periodo = obter_periodo_efetivo()
    iniciou_evt = threading.Event()

    def _executar():
        coletarOfertaSIGAA(origem=origem, _evento_iniciado=iniciou_evt)

    t = threading.Thread(target=_executar, name="coletaOfertaManual", daemon=True)
    t.start()
    # Aguarda brevemente o lock e a gravação de em_andamento=True para evitar race no statusOferta()
    iniciou_evt.wait(timeout=1.0)
    return {
        "ok": True,
        "iniciada": True,
        "ja_em_andamento": False,
        "ano": periodo["ano"],
        "semestre": periodo["semestre"],
        "mensagem": f"Coleta da oferta {periodo['ano']}.{periodo['semestre']} iniciada em segundo plano.",
    }


# ---------------------------------------------------------------------------
# Thread Periódica em Background
# ---------------------------------------------------------------------------
def _idade_arquivo_segundos():
    if not os.path.exists(nome_arquivo):
        return None
    try:
        return max(0.0, time.time() - os.path.getmtime(nome_arquivo))
    except OSError:
        return None


def _adquirir_lideranca_scheduler():
    """Garante que apenas 1 worker Gunicorn rode o loop periódico da oferta."""
    if fcntl is None:
        return None
    f = None
    try:
        f = open(_SCHEDULER_LOCK_ARQUIVO, "a+")
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        if f is not None:
            f.close()
        return False
    except OSError:
        if f is not None:
            f.close()
        return None


def threadAtualizarOferta():
    """Loop periódico em background que mantém oferta.json atualizado (com backoff em falhas)."""
    logger.info(
        "Thread periódica de oferta iniciada (intervalo atual: %sh)",
        config.getOfertaIntervaloHoras(),
        extra={"componente": "oferta"},
    )
    arquivo_lider = None
    falhas_consecutivas = 0
    proxima_tentativa_ts = 0.0

    while not _parar_thread.is_set():
        if arquivo_lider is None and fcntl is not None:
            res = _adquirir_lideranca_scheduler()
            if res is False:
                # Outro worker já é o líder do agendamento; recheca a cada 60s
                _parar_thread.wait(60)
                continue
            arquivo_lider = res

        try:
            agora = time.monotonic()
            intervalo_horas = config.getOfertaIntervaloHoras()
            intervalo_seg = intervalo_horas * 3600
            idade = _idade_arquivo_segundos()

            if (idade is None or idade >= intervalo_seg) and agora >= proxima_tentativa_ts:
                res = coletarOfertaSIGAA(origem="automatica")
                if res.get("ok"):
                    falhas_consecutivas = 0
                    proxima_tentativa_ts = 0.0
                else:
                    falhas_consecutivas += 1
                    backoff_seg = min(3600, 300 * (2 ** (falhas_consecutivas - 1)))
                    proxima_tentativa_ts = time.monotonic() + backoff_seg
                    logger.warning(
                        "Coleta automática da oferta falhou (%s falha(s) seguida(s)); próxima tentativa em %ss",
                        falhas_consecutivas,
                        backoff_seg,
                        extra={"componente": "oferta"},
                    )
        except Exception as erro:
            falhas_consecutivas += 1
            backoff_seg = min(3600, 300 * (2 ** (falhas_consecutivas - 1)))
            proxima_tentativa_ts = time.monotonic() + backoff_seg
            logger.exception(
                "Erro inesperado no loop periódico de oferta (backoff %ss): %s",
                backoff_seg,
                erro,
                extra={"componente": "oferta"},
            )

        # Dorme em fatias curtas (30s) para reagir rapidamente a mudanças no config.txt
        _parar_thread.wait(30)


def iniciar_thread_oferta():
    """Inicia a thread daemon de coleta periódica (idempotente por processo)."""
    global _thread_oferta_iniciada

    if os.getenv("DESATIVAR_THREAD_OFERTA", "").strip().lower() in ("1", "true", "yes"):
        return None

    with _thread_iniciada_lock:
        if _thread_oferta_iniciada:
            return None
        _thread_oferta_iniciada = True
        t = threading.Thread(
            target=threadAtualizarOferta,
            name="threadOferta",
            daemon=True,
        )
        t.start()
        return t


# ---------------------------------------------------------------------------
# Consulta, Status e Busca no Cache Local (oferta.json)
# ---------------------------------------------------------------------------
def statusOferta() -> dict:
    """Retorna metadados sobre oferta.json, período efetivo e estado da coleta."""
    periodo = obter_periodo_efetivo()
    intervalo_horas = config.getOfertaIntervaloHoras()
    coleta = _ler_estado_coleta()

    em_execucao_real = coletaEmAndamento()
    if coleta.get("em_andamento") and not em_execucao_real:
        coleta["em_andamento"] = False

    base = {
        "modo": periodo["modo"],
        "ano_efetivo": periodo["ano"],
        "semestre_efetivo": periodo["semestre"],
        "ano_automatico": periodo["ano_automatico"],
        "semestre_automatico": periodo["semestre_automatico"],
        "ano_config": periodo["ano_config"],
        "semestre_config": periodo["semestre_config"],
        "intervalo_horas": intervalo_horas,
        "cache_minutos": intervalo_horas * 60,
        "coleta": coleta,
    }

    if not os.path.exists(nome_arquivo):
        return {
            **base,
            "existe": False,
            "ultima_atualizacao": None,
            "idade_minutos": None,
            "total_disciplinas": 0,
            "tamanho_kb": 0,
        }

    mtime = os.path.getmtime(nome_arquivo)
    dt_mod = datetime.fromtimestamp(mtime)
    idade_min = int(max(0, (datetime.now() - dt_mod).total_seconds()) // 60)
    tamanho_kb = round(os.path.getsize(nome_arquivo) / 1024, 1)

    dados = carregarOferta()
    total = len(dados) if isinstance(dados, dict) else 0
    return {
        **base,
        "existe": True,
        "ultima_atualizacao": dt_mod.strftime("%Y-%m-%d %H:%M:%S"),
        "idade_minutos": idade_min,
        "total_disciplinas": total,
        "tamanho_kb": tamanho_kb,
    }


def buscarNaOferta(termo: str, limite: int = 50) -> list:
    """Busca disciplinas e turmas no oferta.json por código, nome, professor ou horário."""
    dados = carregarOferta()
    if not isinstance(dados, dict):
        return []

    q = (termo or "").strip().upper()
    resultados = []
    for codigo, info in dados.items():
        if not isinstance(info, dict):
            continue
        nome_disc = str(info.get("Nome da Disciplina", ""))
        turmas = []
        match_turma = False
        for chave, t_info in info.items():
            if chave.startswith("Turma") and isinstance(t_info, dict):
                prof = str(t_info.get("Professor", ""))
                horario = str(t_info.get("Horario", ""))
                turma_num = chave.replace("Turma", "").strip()
                turmas.append({
                    "turma": turma_num,
                    "professor": prof,
                    "horario": horario,
                })
                if q and (q in prof.upper() or q in horario.upper()):
                    match_turma = True

        if not q or q in codigo.upper() or q in nome_disc.upper() or match_turma:
            resultados.append({
                "codigo": codigo,
                "nome": nome_disc,
                "total_turmas": len(turmas),
                "turmas": turmas,
            })
            if len(resultados) >= limite:
                break

    return resultados


def carregarOferta():
    """Lê o oferta.json com log explicativo em caso de ausência ou corrupção."""
    try:
        with open(nome_arquivo, "r", encoding="utf-8") as arquivo:
            return json.load(arquivo)
    except FileNotFoundError:
        logger.error(
            "Arquivo de oferta '%s' não existe (cwd=%s) — aguarde a coleta do SIGAA",
            nome_arquivo,
            os.getcwd(),
            extra={"componente": "oferta"},
        )
    except json.JSONDecodeError as err:
        logger.error(
            "Arquivo de oferta '%s' está corrompido (linha %s, coluna %s): %s",
            nome_arquivo,
            err.lineno,
            err.colno,
            err.msg,
            exc_info=True,
            extra={"componente": "oferta"},
        )
    except OSError as err:
        logger.exception(
            "Erro de leitura do arquivo de oferta '%s': %s",
            nome_arquivo,
            err,
            extra={"componente": "oferta"},
        )
    return None


def verifyMateria(codDisciplina: str, horario: str, professor: str):
    """Valida disciplina/turma/professor/horário usando o cache local oferta.json."""
    if codDisciplina is None or horario is None or professor is None:
        logger.warning(
            "verifyMateria recebeu campo nulo: codDisciplina=%r horario=%r professor=%r",
            codDisciplina,
            horario,
            professor,
            extra={"componente": "oferta"},
        )
        return False

    OFERTAS_SEMESTRE = carregarOferta()
    if OFERTAS_SEMESTRE is None:
        return False

    codDisciplina = str(codDisciplina).upper().strip()
    if codDisciplina not in OFERTAS_SEMESTRE:
        return False

    professor = str(professor).upper().strip()
    horario = str(horario).upper()
    while "  " in horario:
        horario = horario.replace("  ", " ")

    for i in range(2):
        if i == 1:
            if " " in horario:
                horario = horario.replace(" ", "  ")
            else:
                continue

        horario = horario.strip()

        if professor != "" and horario != "":
            for chave, info in OFERTAS_SEMESTRE[codDisciplina].items():
                if chave.startswith("Turma"):
                    if (
                        professor.upper() in str(info.get("Professor")).upper()
                        and info.get("Horario") == horario
                    ):
                        turma_numero = chave.replace("Turma", "").strip()
                        return {
                            "codigo": codDisciplina,
                            "Nome_disciplina": OFERTAS_SEMESTRE[codDisciplina]["Nome da Disciplina"],
                            "Turma": turma_numero,
                            "Professor": normalizarNomeProf(info.get("Professor")),
                            "Horario": info.get("Horario"),
                        }

        elif professor == "" and horario == "":
            return {
                "codigo": codDisciplina,
                "Nome_disciplina": OFERTAS_SEMESTRE[codDisciplina]["Nome da Disciplina"],
                "Professor": "",
                "Horario": "",
            }

        elif professor == "" and horario != "":
            list_turmas = ""
            for chave, info in OFERTAS_SEMESTRE[codDisciplina].items():
                if chave.startswith("Turma"):
                    if info.get("Horario") == horario:
                        turma_numero = chave.replace("Turma", "").strip()
                        list_turmas += f", {turma_numero}"
                        horario = info.get("Horario")

            if list_turmas == "":
                continue

            if list_turmas[0] == ",":
                list_turmas = list_turmas[1:].strip()
            return {
                "codigo": codDisciplina,
                "Nome_disciplina": OFERTAS_SEMESTRE[codDisciplina]["Nome da Disciplina"],
                "Professor": "",
                "Turma": list_turmas,
                "Horario": horario,
            }

        elif professor != "" and horario == "":
            list_turmas = ""
            for chave, info in OFERTAS_SEMESTRE[codDisciplina].items():
                if chave.startswith("Turma"):
                    if professor in str(info.get("Professor")).upper():
                        turma_numero = chave.replace("Turma", "").strip()
                        list_turmas += f", {turma_numero}"

            if list_turmas == "":
                continue

            if list_turmas[0] == ",":
                list_turmas = list_turmas[1:].strip()
            return {
                "codigo": codDisciplina,
                "Nome_disciplina": OFERTAS_SEMESTRE[codDisciplina]["Nome da Disciplina"],
                "Professor": professor,
                "Turma": list_turmas,
                "Horario": "",
            }

    return False


def normalizarNomeProf(nome):
    """Retorna o nome do primeiro professor antes do separador ' e '."""
    nome = str(nome)
    pos_e = nome.find(" e ")
    if pos_e != -1:
        return nome[:pos_e].strip()
    return nome.strip()
