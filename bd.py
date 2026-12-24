import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from dotenv import load_dotenv
import firebase_admin
from firebase_admin import credentials, firestore

from telemetria import logger, monitorar_dependencia
import caminhos
import config

# Garante leitura do .env mesmo quando bd.py é importado diretamente (scripts/testes)
load_dotenv()


def _carregar_credenciais_firebase() -> dict:
    """Monta o dicionário de Service Account do Firebase a partir do .env."""
    project_id = (os.getenv("FIREBASE_PROJECT_ID") or "").strip()
    client_email = (os.getenv("FIREBASE_CLIENT_EMAIL") or "").strip()
    private_key_raw = os.getenv("FIREBASE_PRIVATE_KEY") or ""
    private_key = private_key_raw.replace("\\n", "\n").strip()

    faltando = [
        nome
        for nome, valor in (
            ("FIREBASE_PROJECT_ID", project_id),
            ("FIREBASE_CLIENT_EMAIL", client_email),
            ("FIREBASE_PRIVATE_KEY", private_key),
        )
        if not valor
    ]
    if faltando:
        raise ValueError(
            "Variáveis de ambiente do Firebase ausentes no .env: "
            + ", ".join(faltando)
        )

    return {
        "type": "service_account",
        "project_id": project_id,
        "client_email": client_email,
        "private_key": private_key,
        "token_uri": "https://oauth2.googleapis.com/token",
    }


# Configuração do Firebase (coleções permanentes: 'alunos' e 'xpaths')
# Se o Firestore não conectar, o processo precisa morrer com uma mensagem clara
# em vez de estourar um traceback cru que ninguém vê.
try:
    cred = credentials.Certificate(_carregar_credenciais_firebase())
    firebase_admin.initialize_app(cred)
    db = firestore.client()
    logger.info("DataBase: Conectado ao Firestore com sucesso", extra={"componente": "firestore"})
except Exception as erro_firebase:
    logger.critical(
        "DataBase: falha ao inicializar o Firestore (%s): %s — verifique FIREBASE_PROJECT_ID, FIREBASE_CLIENT_EMAIL e FIREBASE_PRIVATE_KEY no .env",
        type(erro_firebase).__name__, erro_firebase,
        exc_info=True, extra={"componente": "firestore"},
    )
    raise

# Configuração do SQLite (dados semestrais, transacionais e cache local de XPaths)
SQLITE_PATH = caminhos.sqlite()

XPATH_COLECAO_FIRESTORE = "xpaths"
XPATH_DESCRICOES = {
    "xpaths": "XPaths do Bot v1",
    "xpaths_bot2": "XPaths do Bot v2",
    "xpaths_bot2_metadados": "Metadados dos XPaths do Bot v2",
}
XPATH_CHAVES = tuple(XPATH_DESCRICOES.keys())
XPATH_TTL_SEGUNDOS = int(os.getenv("XPATH_TTL_SEGUNDOS", "86400"))

_CAMPOS_TASK_PERMITIDOS = frozenset({
    "NomeDisciplina",
    "matricula",
    "codDisciplina",
    "horario",
    "professor",
    "complete",
    "run",
})


def _novo_id() -> str:
    """Gera identificador aleatório curto em string (compatível com IDs do Firestore)."""
    return secrets.token_urlsafe(15)


@contextmanager
def _conectar_sqlite(transacao_escrita: bool = False):
    """Abre conexão SQLite configurada para múltiplos workers (WAL + busy_timeout).

    Quando `transacao_escrita=True`, inicia a transação com `BEGIN IMMEDIATE`
    para evitar deadlocks de upgrade de lock entre workers concorrentes.
    """
    conn = sqlite3.connect(SQLITE_PATH, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        if transacao_escrita:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if transacao_escrita and conn.in_transaction:
            conn.execute("COMMIT")
    except Exception:
        if transacao_escrita and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init_sqlite(db_path: str = None):
    """Inicializa o arquivo SQLite, PRAGMAs (WAL) e schema das tabelas semestrais."""
    global SQLITE_PATH
    if db_path is not None:
        SQLITE_PATH = db_path

    diretorio = os.path.dirname(os.path.abspath(SQLITE_PATH))
    if diretorio:
        os.makedirs(diretorio, exist_ok=True)

    conn = sqlite3.connect(SQLITE_PATH, timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS saldos (
                matricula TEXT PRIMARY KEY,
                bot INTEGER NOT NULL DEFAULT 1,
                indicacao INTEGER NOT NULL DEFAULT 0,
                premium INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                matricula TEXT NOT NULL,
                codDisciplina TEXT NOT NULL,
                NomeDisciplina TEXT NOT NULL DEFAULT '',
                horario TEXT NOT NULL,
                professor TEXT NOT NULL,
                complete INTEGER NOT NULL DEFAULT 0,
                run INTEGER NOT NULL DEFAULT 1
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_matricula ON tasks(matricula);

            CREATE TABLE IF NOT EXISTS pedidos (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                user TEXT NOT NULL,
                value REAL NOT NULL,
                pixID TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                numBots TEXT NOT NULL DEFAULT '0',
                cupom TEXT NOT NULL DEFAULT '',
                reference_id TEXT NOT NULL DEFAULT '',
                gateway TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_pedidos_type_pixid ON pedidos(type, pixID);
            CREATE INDEX IF NOT EXISTS idx_pedidos_type_user ON pedidos(type, user);
            CREATE INDEX IF NOT EXISTS idx_pedidos_type_status ON pedidos(type, status);

            CREATE TABLE IF NOT EXISTS cupons (
                codigo TEXT PRIMARY KEY,
                desconto INTEGER NOT NULL,
                quantidade INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS indicacoes_usadas (
                matricula TEXT PRIMARY KEY,
                indicado_por TEXT NOT NULL,
                criado_em REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rate_limits (
                chave TEXT PRIMARY KEY,
                falhas INTEGER NOT NULL DEFAULT 0,
                primeiro_ts REAL NOT NULL DEFAULT 0,
                bloqueado_ate REAL NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS xpaths_cache (
                chave TEXT PRIMARY KEY,
                conteudo_json TEXT NOT NULL,
                sincronizado_em REAL NOT NULL,
                atualizado_firestore TEXT
            );

            CREATE TABLE IF NOT EXISTS controle_jobs (
                job TEXT PRIMARY KEY,
                ultimo_ts REAL NOT NULL DEFAULT 0,
                rodando_desde REAL,
                worker_pid INTEGER
            );
            """
        )

        # Migrações idempotentes para bancos SQLite já existentes
        colunas_saldos = {r[1] for r in conn.execute("PRAGMA table_info(saldos)").fetchall()}
        if "premium" not in colunas_saldos:
            conn.execute("ALTER TABLE saldos ADD COLUMN premium INTEGER NOT NULL DEFAULT 0")
            limite_legado = config.getLimiteBotsPremium()
            conn.execute(
                "UPDATE saldos SET premium = 1 WHERE bot >= ?",
                (int(limite_legado),),
            )
            logger.info(
                "DataBase: migração aplicada em saldos (coluna premium criada; backfill bot >= %s)",
                limite_legado,
                extra={"componente": "sqlite"},
            )

        colunas_pedidos = {r[1] for r in conn.execute("PRAGMA table_info(pedidos)").fetchall()}
        if "cupom" not in colunas_pedidos:
            conn.execute("ALTER TABLE pedidos ADD COLUMN cupom TEXT NOT NULL DEFAULT ''")
            logger.info(
                "DataBase: migração aplicada em pedidos (coluna cupom criada)",
                extra={"componente": "sqlite"},
            )
        if "reference_id" not in colunas_pedidos:
            conn.execute("ALTER TABLE pedidos ADD COLUMN reference_id TEXT NOT NULL DEFAULT ''")
            logger.info(
                "DataBase: migração aplicada em pedidos (coluna reference_id criada)",
                extra={"componente": "sqlite"},
            )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pedidos_reference_id ON pedidos(reference_id)")
        if "gateway" not in colunas_pedidos:
            conn.execute("ALTER TABLE pedidos ADD COLUMN gateway TEXT NOT NULL DEFAULT ''")
            conn.execute(
                """
                UPDATE pedidos
                SET gateway = CASE
                    WHEN pixID LIKE 'pi_%' THEN 'stripe'
                    WHEN pixID != '' OR LOWER(type) = 'card' THEN 'pagbank'
                    ELSE ''
                END
                WHERE gateway = ''
                """
            )
            logger.info(
                "DataBase: migração aplicada em pedidos (coluna gateway criada e preenchida)",
                extra={"componente": "sqlite"},
            )
    finally:
        conn.close()

    logger.info(
        "DataBase: SQLite inicializado em %s", SQLITE_PATH,
        extra={"componente": "sqlite"},
    )


init_sqlite()


def verificar_saude_sqlite():
    """Checagem leve usada por /health?full=1."""
    with monitorar_dependencia("sqlite", "health"):
        with _conectar_sqlite() as conn:
            conn.execute("SELECT 1").fetchone()


##############################################################       Aux       ##################################################################

def criptografar(password: str) -> str:
    return hashlib.sha256(password.encode('utf-8')).hexdigest()


def _garantir_saldo_existente(matricula: str) -> bool:
    """Garante que um aluno cadastrado no Firestore possua linha em `saldos`.

    - Se já existe em `saldos`, retorna True sem tocar no Firestore.
    - Se não existe em `saldos`, verifica o Firestore; se existir lá, cria a
      linha inicial com `botsIniciais` e `indicacao=0` e retorna True.
    - Se não existir em nenhum dos dois, retorna False.
    """
    matricula_str = str(matricula)
    with _conectar_sqlite() as conn:
        row = conn.execute(
            "SELECT 1 FROM saldos WHERE matricula = ?",
            (matricula_str,),
        ).fetchone()
    if row is not None:
        return True

    # Verifica no Firestore fora de qualquer transação de escrita no SQLite
    with monitorar_dependencia("firestore", "verificarAlunoExistente", usuario=matricula_str):
        doc = db.collection('alunos').document(matricula_str).get()
    if not doc.exists:
        return False

    bots_iniciais = config.getBotsIniciais()
    with monitorar_dependencia("sqlite", "inicializarSaldo", usuario=matricula_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO saldos (matricula, bot, indicacao, premium) VALUES (?, ?, 0, 0)",
                (matricula_str, bots_iniciais),
            )
    logger.info(
        "DataBase: saldo inicial criado no SQLite para aluno existente %s (%s bots)",
        matricula_str, bots_iniciais,
        extra={"componente": "sqlite", "usuario": matricula_str},
    )
    return True


def _task_row_para_dict(row) -> dict:
    dados = {
        'matricula': row['matricula'],
        'codDisciplina': row['codDisciplina'],
        'horario': row['horario'],
        'professor': row['professor'],
        'complete': int(row['complete']),
        'run': bool(row['run']),
    }
    if row['NomeDisciplina']:
        dados['NomeDisciplina'] = row['NomeDisciplina']
    return dados


########################################################        Funções que acessam BD       ###################################################################

def adicionarPedidoBD(type, user, value, status='pending', pixID='', numBots="0", cupom='', reference_id='', gateway=''):
    pedido_id = _novo_id()
    pix_id_str = "" if pixID is None else str(pixID).strip()
    cupom_str = "" if not cupom else str(cupom).strip().upper()
    ref_str = "" if not reference_id else str(reference_id).strip()
    gateway_str = str(gateway or "").strip().lower()
    if gateway_str not in ("stripe", "pagbank"):
        if pix_id_str:
            gateway_str = inferirGatewayPedido(pix_id_str)
        elif str(type).strip().lower() == "card":
            gateway_str = "pagbank"
        else:
            gateway_str = ""

    with monitorar_dependencia("sqlite", "adicionarPedidoBD", usuario=user, tipo_pedido=type):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            conn.execute(
                """
                INSERT INTO pedidos (id, type, user, value, pixID, status, numBots, cupom, reference_id, gateway)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (pedido_id, str(type), str(user), float(value), pix_id_str, str(status), str(numBots), cupom_str, ref_str, gateway_str),
            )

    logger.info(
        'DataBase: Pedido adicionado com sucesso id: %s (gateway=%s)', pedido_id, gateway_str or "-",
        extra={"componente": "sqlite", "pedido_id": pedido_id, "usuario": user, "valor": value},
    )
    return pedido_id


def deleteTaskBD(task, matricula):
    if not task or not isinstance(task, str) or not task.strip():
        return "not_found"

    matricula_str = str(matricula).strip()
    devolveu_bot = False
    if not _garantir_saldo_existente(matricula_str):
        # Ainda verifica se a task existe para preservar códigos de retorno
        with monitorar_dependencia("sqlite", "deleteTaskBD", task_id=task, usuario=matricula_str):
            with _conectar_sqlite() as conn:
                row = conn.execute("SELECT matricula FROM tasks WHERE id = ?", (task,)).fetchone()
        if row is None:
            resultado = "not_found"
        elif str(row["matricula"]).strip() != matricula_str:
            resultado = "forbidden"
        else:
            resultado = "user_not_found"
    else:
        with monitorar_dependencia("sqlite", "deleteTaskBD", task_id=task, usuario=matricula_str):
            with _conectar_sqlite(transacao_escrita=True) as conn:
                row = conn.execute(
                    "SELECT matricula FROM tasks WHERE id = ?",
                    (task,),
                ).fetchone()
                if row is None:
                    resultado = "not_found"
                elif str(row["matricula"]).strip() != matricula_str:
                    resultado = "forbidden"
                else:
                    saldo_row = conn.execute(
                        "SELECT bot, premium FROM saldos WHERE matricula = ?",
                        (matricula_str,),
                    ).fetchone()
                    if saldo_row is None:
                        resultado = "user_not_found"
                    else:
                        conn.execute("DELETE FROM tasks WHERE id = ?", (task,))
                        if not bool(saldo_row["premium"]):
                            conn.execute(
                                "UPDATE saldos SET bot = bot + 1 WHERE matricula = ?",
                                (matricula_str,),
                            )
                            devolveu_bot = True
                        resultado = "ok"

    if resultado == "ok":
        logger.info(
            "DataBase: Task %s removida para %s (devolveu_bot=%s)",
            task, matricula_str, devolveu_bot,
            extra={"componente": "sqlite", "task_id": task, "usuario": matricula_str},
        )
    else:
        logger.warning(
            "DataBase: tentativa inválida de remover task %s pelo usuário %s (motivo: %s)",
            task, matricula_str, resultado,
            extra={"componente": "sqlite", "task_id": task, "usuario": matricula_str},
        )
    return resultado


def getTasksOfUser(matricula):
    matricula_str = str(matricula)
    with monitorar_dependencia("sqlite", "getTasksOfUser", usuario=matricula_str):
        with _conectar_sqlite() as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE matricula = ?",
                (matricula_str,),
            ).fetchall()
    return [row["id"] for row in rows]


def getSaldoUserBD(matricula):
    """Retorna saldo semestral (bot, indicacao e premium) a partir do SQLite.

    Se o aluno ainda não tiver linha em `saldos`, consulta o Firestore uma única
    vez para confirmar se ele existe e inicializa a linha com `botsIniciais`.
    """
    matricula_str = str(matricula).strip()
    with monitorar_dependencia("sqlite", "getSaldoUserBD", usuario=matricula_str):
        with _conectar_sqlite() as conn:
            row = conn.execute(
                "SELECT matricula, bot, indicacao, premium FROM saldos WHERE matricula = ?",
                (matricula_str,),
            ).fetchone()

    if row is not None:
        return {
            "matricula": row["matricula"],
            "bot": int(row["bot"]),
            "indicacao": int(row["indicacao"]),
            "premium": bool(row["premium"]),
        }

    if not _garantir_saldo_existente(matricula_str):
        logger.warning(
            'DataBase: Usuário não encontrado ao consultar saldo: %s', matricula_str,
            extra={"componente": "sqlite", "usuario": matricula_str},
        )
        return None

    with monitorar_dependencia("sqlite", "getSaldoUserBD.apos_init", usuario=matricula_str):
        with _conectar_sqlite() as conn:
            row = conn.execute(
                "SELECT matricula, bot, indicacao, premium FROM saldos WHERE matricula = ?",
                (matricula_str,),
            ).fetchone()

    if row is None:
        return None
    return {
        "matricula": row["matricula"],
        "bot": int(row["bot"]),
        "indicacao": int(row["indicacao"]),
        "premium": bool(row["premium"]),
    }


def getDadosUserBD(matricula):
    """Retorna dados cadastrais permanentes do aluno (Firestore: alunos)."""
    matricula_str = str(matricula)
    with monitorar_dependencia("firestore", "getDadosUserBD", usuario=matricula_str):
        doc_ref = db.collection('alunos').document(matricula_str)
        doc = doc_ref.get()

    if doc.exists:
        return doc.to_dict()

    logger.warning(
        'DataBase: Usuário não encontrado na coleção alunos: %s', matricula_str,
        extra={"componente": "firestore", "usuario": matricula_str},
    )
    return None


def getDadosTaskBD(id):
    with monitorar_dependencia("sqlite", "getDadosTaskBD", task_id=id):
        with _conectar_sqlite() as conn:
            row = conn.execute(
                """
                SELECT matricula, codDisciplina, NomeDisciplina, horario, professor, complete, run
                FROM tasks WHERE id = ?
                """,
                (str(id),),
            ).fetchone()

    if row is not None:
        return _task_row_para_dict(row)

    logger.warning(
        'DataBase: Task não encontrada: %s', id,
        extra={"componente": "sqlite", "task_id": str(id)},
    )
    return None


def updateBotUserBD(matricula, number_bots):
    matricula_str = str(matricula)
    if not _garantir_saldo_existente(matricula_str):
        logger.error(
            "DataBase: não foi possível atualizar bots — matrícula %s não existe", matricula_str,
            extra={"componente": "sqlite", "usuario": matricula_str},
        )
        return False

    with monitorar_dependencia("sqlite", "updateBotUserBD", usuario=matricula_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            cur = conn.execute(
                "UPDATE saldos SET bot = bot + ? WHERE matricula = ?",
                (int(number_bots), matricula_str),
            )
            if cur.rowcount == 0:
                logger.error(
                    "DataBase: não foi possível atualizar bots — matrícula %s não encontrada no SQLite",
                    matricula_str,
                    extra={"componente": "sqlite", "usuario": matricula_str},
                )
                return False

    logger.info(
        "DataBase: bots do usuário %s ajustados em %+d",
        matricula_str, number_bots,
        extra={"componente": "sqlite", "usuario": matricula_str, "delta_bots": number_bots},
    )
    return True


def ativarPremiumUserBD(matricula, ativo: bool = True) -> bool:
    """Ativa ou desativa o status Premium de um usuário no SQLite sem alterar seu saldo de bots."""
    matricula_str = str(matricula).strip()
    if not _garantir_saldo_existente(matricula_str):
        logger.error(
            "DataBase: não foi possível alterar premium — matrícula %s não existe",
            matricula_str,
            extra={"componente": "sqlite", "usuario": matricula_str},
        )
        return False

    valor_premium = 1 if ativo else 0
    with monitorar_dependencia("sqlite", "ativarPremiumUserBD", usuario=matricula_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            cur = conn.execute(
                "UPDATE saldos SET premium = ? WHERE matricula = ?",
                (valor_premium, matricula_str),
            )
            if cur.rowcount == 0:
                return False

    logger.info(
        "DataBase: status premium do usuário %s definido como %s",
        matricula_str, bool(valor_premium),
        extra={"componente": "sqlite", "usuario": matricula_str},
    )
    return True


def updateUserBD(matricula, senha=None, cpf=None, nascimento=None, bots=None, premium=None):
    matricula_str = str(matricula).strip()
    update_data = {}
    if senha is not None:
        update_data['senha'] = criptografar(str(senha))
    if cpf is not None:
        update_data['cpf'] = cpf
    if nascimento is not None:
        update_data['nascimento'] = nascimento

    if update_data:
        try:
            with monitorar_dependencia("firestore", "updateUserBD", usuario=matricula_str):
                doc_ref = db.collection('alunos').document(matricula_str)
                doc_ref.update(update_data)
        except Exception as erro:
            nome_erro = type(erro).__name__
            if nome_erro in ("NotFound", "KeyError"):
                logger.warning(
                    "DataBase: usuário %s não encontrado no Firestore ao atualizar",
                    matricula_str,
                    extra={"componente": "firestore", "usuario": matricula_str},
                )
                return False
            raise

    if bots is not None or premium is not None:
        if not _garantir_saldo_existente(matricula_str):
            return False
        sets = []
        params = []
        if bots is not None:
            sets.append("bot = ?")
            params.append(max(0, int(bots)))
        if premium is not None:
            sets.append("premium = ?")
            params.append(1 if premium else 0)
        params.append(matricula_str)
        with monitorar_dependencia("sqlite", "updateUserBD.saldo", usuario=matricula_str):
            with _conectar_sqlite(transacao_escrita=True) as conn:
                conn.execute(
                    f"UPDATE saldos SET {', '.join(sets)} WHERE matricula = ?",
                    params,
                )

    campos = sorted(
        list(update_data.keys())
        + (["bot"] if bots is not None else [])
        + (["premium"] if premium is not None else [])
    )
    logger.info(
        "DataBase: Usuario %s atualizado com sucesso (campos: %s)",
        matricula_str, ", ".join(campos) or "nenhum",
        extra={"componente": "firestore" if update_data else "sqlite", "usuario": matricula_str},
    )
    return True


def createUserBD(matricula, senha, cpf='', nascimento='', updatePassword=False):
    matricula_str = str(matricula).strip()
    if not matricula_str:
        return False

    with monitorar_dependencia("firestore", "createUserBD", usuario=matricula_str):
        doc_ref = db.collection('alunos').document(matricula_str)
        doc = doc_ref.get()

    if doc.exists:
        logger.info(
            "DataBase: Usuário com matrícula %s já existe.", matricula_str,
            extra={"componente": "firestore", "usuario": matricula_str},
        )
        if updatePassword:
            senhaCriptografada = criptografar(str(senha))
            senhaAntiga = (doc.to_dict() or {}).get('senha')
            if senhaCriptografada == senhaAntiga:
                logger.info(
                    "DataBase: senha enviada é igual à atual para %s — nada a fazer", matricula_str,
                    extra={"componente": "firestore", "usuario": matricula_str},
                )
                return False
            else:
                return updateUserBD(matricula_str, senha)
        return False

    senhaCriptografada = criptografar(str(senha))
    botsIniciais = config.getBotsIniciais()
    dados_novo_usuario = {
        'matricula': matricula_str,
        'senha': senhaCriptografada,
        'cpf': cpf,
        'nascimento': nascimento,
    }

    try:
        with monitorar_dependencia("firestore", "createUserBD.set", usuario=matricula_str):
            if hasattr(doc_ref, "create"):
                doc_ref.create(dados_novo_usuario)
            else:
                doc_ref.set(dados_novo_usuario)
    except Exception as erro:
        if type(erro).__name__ == "AlreadyExists":
            logger.info(
                "DataBase: criação concorrente evitada para matrícula %s (já existe no Firestore).",
                matricula_str,
                extra={"componente": "firestore", "usuario": matricula_str},
            )
            return False
        raise

    with monitorar_dependencia("sqlite", "createUserBD.saldo", usuario=matricula_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO saldos (matricula, bot, indicacao, premium) VALUES (?, ?, 0, 0)",
                (matricula_str, botsIniciais),
            )

    logger.info(
        "DataBase: Usuário %s inserido com sucesso (%s bots iniciais)", matricula_str, botsIniciais,
        extra={"componente": "firestore", "usuario": matricula_str},
    )
    return True


def deleteUserBD(matricula):
    """Remove permanentemente a conta do aluno no Firestore e limpa dados pessoais no SQLite.

    - Cancela eventuais PIX pendentes (devolvendo cupons reservados).
    - Anonimiza `pedidos.user` em vez de deletar os pedidos, preservando o
      histórico financeiro/receita sem manter PII vinculada ao registro.
    - Mantém `indicacoes_usadas` para impedir reuso de indicação após recadastro.
    """
    matricula_str = str(matricula).strip()
    if not matricula_str:
        return False

    with monitorar_dependencia("firestore", "deleteUserBD", usuario=matricula_str):
        doc_ref = db.collection('alunos').document(matricula_str)
        doc = doc_ref.get()
        if not doc.exists:
            logger.warning(
                "DataBase: tentativa de excluir conta inexistente no Firestore: %s",
                matricula_str,
                extra={"componente": "firestore", "usuario": matricula_str},
            )
            return False
        doc_ref.delete()

    anon_user = f"excluido_{hashlib.sha256(matricula_str.encode('utf-8')).hexdigest()[:10]}"
    with monitorar_dependencia("sqlite", "deleteUserBD", usuario=matricula_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            tasks_rem = conn.execute(
                "DELETE FROM tasks WHERE matricula = ?", (matricula_str,)
            ).rowcount

            pendentes_com_cupom = conn.execute(
                "SELECT cupom FROM pedidos WHERE user = ? AND type = 'pix' AND status = 'pending' AND cupom != ''",
                (matricula_str,),
            ).fetchall()
            for r in pendentes_com_cupom:
                conn.execute(
                    "UPDATE cupons SET quantidade = quantidade + 1 WHERE codigo = ?",
                    (r["cupom"],),
                )

            conn.execute(
                "UPDATE pedidos SET status = 'cancelado' WHERE user = ? AND type = 'pix' AND status = 'pending'",
                (matricula_str,),
            )
            pedidos_anon = conn.execute(
                "UPDATE pedidos SET user = ? WHERE user = ?",
                (anon_user, matricula_str),
            ).rowcount
            saldos_rem = conn.execute(
                "DELETE FROM saldos WHERE matricula = ?", (matricula_str,)
            ).rowcount

    logger.info(
        "DataBase: Conta %s excluída (Firestore + SQLite: tasks=%s, pedidos_anon=%s, saldos=%s)",
        matricula_str, tasks_rem, pedidos_anon, saldos_rem,
        extra={"componente": "usuario", "usuario": matricula_str},
    )
    return True


def getCupomDiscount(cupom):
    if cupom == '' or cupom is None:
        return 0

    cupom = str(cupom).upper()
    with monitorar_dependencia("sqlite", "getCupomDiscount", cupom=cupom):
        with _conectar_sqlite() as conn:
            row = conn.execute(
                "SELECT desconto, quantidade FROM cupons WHERE codigo = ?",
                (cupom,),
            ).fetchone()

    if row is not None:
        if int(row['quantidade']) >= 1:
            return int(row['desconto'])
        logger.info(
            'DataBase: Cupom %s esgotado (quantidade=%s)', cupom, row['quantidade'],
            extra={"componente": "sqlite", "cupom": cupom},
        )
        return 0

    logger.info(
        'DataBase: Cupom não encontrado: %s', cupom,
        extra={"componente": "sqlite", "cupom": cupom},
    )
    return 0


def updateCupomQuantity(cupom, value=1):
    if cupom == '' or cupom is None:
        return None

    cupom = str(cupom).strip().upper()
    delta = int(value)
    with monitorar_dependencia("sqlite", "updateCupomQuantity", cupom=cupom):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            if delta >= 0:
                cur = conn.execute(
                    "UPDATE cupons SET quantidade = quantidade - ? WHERE codigo = ? AND quantidade >= ?",
                    (delta, cupom, delta),
                )
            else:
                cur = conn.execute(
                    "UPDATE cupons SET quantidade = quantidade - ? WHERE codigo = ?",
                    (delta, cupom),
                )
            if cur.rowcount > 0:
                logger.info(
                    'DataBase: Cupom %s atualizado atomicamente (delta=%+d)', cupom, -delta,
                    extra={"componente": "sqlite", "cupom": cupom},
                )
                return True

    logger.warning(
        'DataBase: Cupom %s inexistente ou sem estoque suficiente ao decrementar (qtd=%s)',
        cupom, delta,
        extra={"componente": "sqlite", "cupom": cupom},
    )
    return False


def consumirCupomAtomicamenteBD(cupom, value=1) -> bool:
    """Decrementa o estoque de um cupom atomicamente apenas se quantidade >= value."""
    return bool(updateCupomQuantity(cupom, value=value))


def devolverCupomBD(cupom, value=1) -> bool:
    """Restaura unidades ao estoque de um cupom (ex.: PIX cancelado ou erro ao gerar PIX)."""
    if not cupom:
        return False
    cupom_norm = str(cupom).strip().upper()
    qtd = max(1, int(value))
    with monitorar_dependencia("sqlite", "devolverCupomBD", cupom=cupom_norm):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            cur = conn.execute(
                "UPDATE cupons SET quantidade = quantidade + ? WHERE codigo = ?",
                (qtd, cupom_norm),
            )
            devolvido = cur.rowcount > 0
    if devolvido:
        logger.info(
            "DataBase: Cupom %s devolvido (+%s)", cupom_norm, qtd,
            extra={"componente": "sqlite", "cupom": cupom_norm},
        )
    return devolvido


def ativarPremiumComCupom100BD(matricula: str, cupom: str, tipo_pagamento: str):
    """Consome cupom 100%, ativa Premium e registra pedido de auditoria na mesma transação."""
    matricula_str = str(matricula).strip()
    cupom_norm = str(cupom or "").strip().upper()
    if not cupom_norm:
        return (False, "cupom_invalido")
    if not _garantir_saldo_existente(matricula_str):
        return (False, "usuario_inexistente")

    pedido_id = _novo_id()
    with monitorar_dependencia("sqlite", "ativarPremiumComCupom100BD", usuario=matricula_str, cupom=cupom_norm):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            saldo_row = conn.execute(
                "SELECT premium FROM saldos WHERE matricula = ?",
                (matricula_str,),
            ).fetchone()
            if saldo_row is None:
                return (False, "usuario_inexistente")
            if bool(saldo_row["premium"]):
                return (False, "ja_premium")

            cur_cupom = conn.execute(
                "UPDATE cupons SET quantidade = quantidade - 1 WHERE codigo = ? AND desconto = 100 AND quantidade >= 1",
                (cupom_norm,),
            )
            if cur_cupom.rowcount == 0:
                return (False, "cupom_esgotado")

            conn.execute(
                "UPDATE saldos SET premium = 1 WHERE matricula = ?",
                (matricula_str,),
            )
            conn.execute(
                """
                INSERT INTO pedidos (id, type, user, value, pixID, status, numBots, cupom)
                VALUES (?, ?, ?, 0.0, '', 'pago', 'premium', ?)
                """,
                (pedido_id, str(tipo_pagamento), matricula_str, cupom_norm),
            )

    logger.info(
        "DataBase: Premium ativado atomicamente via cupom 100%% (%s) para %s (pedido=%s)",
        cupom_norm, matricula_str, pedido_id,
        extra={"componente": "sqlite", "usuario": matricula_str, "cupom": cupom_norm, "pedido_id": pedido_id},
    )
    return (True, pedido_id)


def updateTaskBD(id, value, campo, matricula=None) -> bool:
    if campo not in _CAMPOS_TASK_PERMITIDOS:
        raise ValueError(f"Campo inválido para updateTaskBD: {campo!r}")

    valor_db = int(bool(value)) if campo == "run" else (int(value) if campo == "complete" else value)
    with monitorar_dependencia("sqlite", "updateTaskBD", task_id=id, campo=campo):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            if matricula is not None:
                cur = conn.execute(
                    f"UPDATE tasks SET {campo} = ? WHERE id = ? AND matricula = ?",
                    (valor_db, str(id), str(matricula).strip()),
                )
            else:
                cur = conn.execute(
                    f"UPDATE tasks SET {campo} = ? WHERE id = ?",
                    (valor_db, str(id)),
                )
            return cur.rowcount > 0


def createTaskBD(matricula, codDisciplina, Horario, Professor, nome_dis=''):
    task_id = _novo_id()
    run_flag = 0 if nome_dis != '' else 1

    with monitorar_dependencia("sqlite", "createTaskBD", usuario=matricula):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            conn.execute(
                """
                INSERT INTO tasks (id, matricula, codDisciplina, NomeDisciplina, horario, professor, complete, run)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (task_id, str(matricula).strip(), str(codDisciplina), str(nome_dis or ''), str(Horario), str(Professor), run_flag),
            )

    logger.info(
        'Task adicionada com sucesso id: %s (usuário %s, disciplina %s)',
        task_id, matricula, codDisciplina,
        extra={"componente": "sqlite", "task_id": task_id, "usuario": str(matricula)},
    )
    return task_id


def createTaskAtomicoBD(matricula, codDisciplina, Horario, Professor, nome_dis=''):
    matricula_str = str(matricula).strip()
    if not _garantir_saldo_existente(matricula_str):
        return (False, "usuario_inexistente")

    task_id = _novo_id()
    run_flag = 0 if nome_dis != '' else 1

    with monitorar_dependencia("sqlite", "createTaskAtomicoBD", usuario=matricula_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            row = conn.execute(
                "SELECT bot, premium FROM saldos WHERE matricula = ?",
                (matricula_str,),
            ).fetchone()
            if row is None:
                ok, resultado = (False, "usuario_inexistente")
            else:
                eh_premium = bool(row["premium"])
                if not eh_premium and int(row["bot"]) <= 0:
                    ok, resultado = (False, "sem_bots")
                else:
                    conn.execute(
                        """
                        INSERT INTO tasks (id, matricula, codDisciplina, NomeDisciplina, horario, professor, complete, run)
                        VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                        """,
                        (task_id, matricula_str, str(codDisciplina), str(nome_dis or ''), str(Horario), str(Professor), run_flag),
                    )
                    if not eh_premium:
                        conn.execute(
                            "UPDATE saldos SET bot = bot - 1 WHERE matricula = ?",
                            (matricula_str,),
                        )
                    ok, resultado = (True, task_id)

    if ok:
        logger.info(
            'Task adicionada atomicamente id: %s (usuário %s, disciplina %s)',
            resultado, matricula_str, codDisciplina,
            extra={"componente": "sqlite", "task_id": resultado, "usuario": matricula_str},
        )
    return (ok, resultado)


def getPixCodesBD():
    with monitorar_dependencia("sqlite", "getPixCodesBD"):
        with _conectar_sqlite() as conn:
            rows = conn.execute(
                "SELECT pixID, status FROM pedidos WHERE type = 'pix'"
            ).fetchall()

    dados_filtrados = {}
    for row in rows:
        pix_id = row["pixID"]
        status = row["status"]
        if pix_id and status is not None:
            dados_filtrados[pix_id] = status
    return dados_filtrados


def inferirGatewayPedido(pix_id: str = "", gateway: str = "") -> str:
    """Identifica o gateway de origem de um pedido ('stripe' ou 'pagbank')."""
    gw = str(gateway or "").strip().lower()
    if gw in ("stripe", "pagbank"):
        return gw
    pid = normalizarPixID(pix_id)
    if pid.startswith("pi_"):
        return "stripe"
    return "pagbank"


def _row_para_pedido(row) -> dict:
    raw_gw = row["gateway"] if "gateway" in row.keys() else ""
    pix_id = row["pixID"]
    gw = inferirGatewayPedido(pix_id, raw_gw) if (raw_gw or pix_id) else ""
    return {
        "id": row["id"],
        "type": row["type"],
        "user": row["user"],
        "value": float(row["value"]),
        "pixID": pix_id,
        "status": row["status"],
        "numBots": row["numBots"],
        "cupom": row["cupom"] or "",
        "reference_id": row["reference_id"] or "",
        "gateway": gw,
    }


def getPixPendentesBD() -> list:
    """Retorna apenas os pixIDs com status 'pending' (evita carregar histórico inteiro)."""
    with monitorar_dependencia("sqlite", "getPixPendentesBD"):
        with _conectar_sqlite() as conn:
            rows = conn.execute(
                "SELECT pixID FROM pedidos WHERE type = 'pix' AND status = 'pending' AND pixID != ''"
            ).fetchall()
    return [row["pixID"] for row in rows]


def getPedidosPendentesComOrderIdBD() -> list:
    """Retorna pedidos pendentes (PIX e Cartão) que já possuem identificador no gateway."""
    with monitorar_dependencia("sqlite", "getPedidosPendentesComOrderIdBD"):
        with _conectar_sqlite() as conn:
            rows = conn.execute(
                """
                SELECT id, type, user, value, pixID, status, numBots, cupom, reference_id, gateway
                FROM pedidos
                WHERE type IN ('pix', 'card') AND status = 'pending' AND pixID != ''
                """
            ).fetchall()
    return [_row_para_pedido(r) for r in rows]


def getPixPendentesUsuarioBD(matricula: str) -> list:
    """Retorna pedidos PIX ainda pendentes de um usuário (mais recentes primeiro)."""
    matricula_str = str(matricula or "").strip()
    if not matricula_str:
        return []
    with monitorar_dependencia("sqlite", "getPixPendentesUsuarioBD", usuario=matricula_str):
        with _conectar_sqlite() as conn:
            rows = conn.execute(
                """
                SELECT id, type, user, value, pixID, status, numBots, cupom, reference_id, gateway
                FROM pedidos
                WHERE type = 'pix' AND user = ? AND status = 'pending' AND pixID != ''
                ORDER BY rowid DESC
                """,
                (matricula_str,),
            ).fetchall()
    return [_row_para_pedido(r) for r in rows]


# Cartão sem resposta do PagBank (timeout, 5xx): não há order_id para consultar, só o webhook
# resolve. Por este tempo o aluno não pode tentar de novo, pois a cobrança pode ter ocorrido.
CARTAO_SEM_RESPOSTA_BLOQUEIO_SEGUNDOS = 30 * 60


def _cartao_pendente_bloqueia(pedido) -> bool:
    """Com order_id, bloqueia até haver um desfecho; sem order_id, só durante a espera pelo webhook."""
    if pedido["pixID"]:
        return True
    try:
        # reference_id: unbot-card-<matrícula>-<unix>-<aleatório>
        criado_em = int(str(pedido["reference_id"]).rsplit("-", 2)[1])
    except (IndexError, ValueError):
        return False
    return time.time() - criado_em < CARTAO_SEM_RESPOSTA_BLOQUEIO_SEGUNDOS


def _tem_cartao_pendente(conn, matricula: str) -> bool:
    pendentes = conn.execute(
        "SELECT pixID, reference_id FROM pedidos WHERE type = 'card' AND user = ? AND status = 'pending'",
        (matricula,),
    ).fetchall()
    return any(_cartao_pendente_bloqueia(p) for p in pendentes)


def temCartaoPendenteBD(matricula: str) -> bool:
    """Há cobrança de cartão sem desfecho que impede outro pagamento do usuário?"""
    matricula_str = str(matricula or "").strip()
    with monitorar_dependencia("sqlite", "temCartaoPendenteBD", usuario=matricula_str):
        with _conectar_sqlite() as conn:
            return _tem_cartao_pendente(conn, matricula_str)


def getCartoesPendentesComOrderIdBD(matricula: str) -> list:
    """Cobranças de cartão ainda pendentes de um usuário que podem ser consultadas no PagBank."""
    matricula_str = str(matricula or "").strip()
    with monitorar_dependencia("sqlite", "getCartoesPendentesComOrderIdBD", usuario=matricula_str):
        with _conectar_sqlite() as conn:
            rows = conn.execute(
                """
                SELECT id, type, user, value, pixID, status, numBots, cupom, reference_id, gateway
                FROM pedidos
                WHERE type = 'card' AND user = ? AND status = 'pending' AND pixID != ''
                """,
                (matricula_str,),
            ).fetchall()
    return [_row_para_pedido(r) for r in rows]


def reservarPedidoCartaoBD(matricula: str, valor: float, reference_id: str, cupom: str = "") -> tuple:
    """Registra a tentativa de cartão antes da cobrança, no máximo uma em aberto por usuário.

    Conferir e gravar na MESMA transação impede que dois envios simultâneos cobrem duas vezes.
    Retorna (pedido_id, "ok"), (None, "ja_premium") ou (None, "cartao_pendente").
    """
    matricula_str = str(matricula).strip()
    pedido_id = _novo_id()
    with monitorar_dependencia("sqlite", "reservarPedidoCartaoBD", usuario=matricula_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            saldo = conn.execute(
                "SELECT premium FROM saldos WHERE matricula = ?", (matricula_str,)
            ).fetchone()
            if saldo is not None and bool(saldo["premium"]):
                return (None, "ja_premium")

            if _tem_cartao_pendente(conn, matricula_str):
                return (None, "cartao_pendente")

            conn.execute(
                """
                INSERT INTO pedidos (id, type, user, value, pixID, status, numBots, cupom, reference_id, gateway)
                VALUES (?, 'card', ?, ?, '', 'pending', 'premium', ?, ?, 'pagbank')
                """,
                (pedido_id, matricula_str, float(valor), str(cupom or "").strip().upper(), str(reference_id)),
            )

    logger.info(
        "DataBase: Pedido de cartão reservado com sucesso id: %s", pedido_id,
        extra={"componente": "sqlite", "pedido_id": pedido_id, "usuario": matricula_str, "valor": valor},
    )
    return (pedido_id, "ok")


def getPedidoPixPorIdBD(pix_id: str):
    """Busca um único pedido PIX pelo pixID (usado por webhook, /PixGetData e admin)."""
    pix_id_str = normalizarPixID(pix_id)
    if not pix_id_str:
        return None
    with monitorar_dependencia("sqlite", "getPedidoPixPorIdBD", pix_id=pix_id_str):
        with _conectar_sqlite() as conn:
            row = conn.execute(
                "SELECT id, type, user, value, pixID, status, numBots, cupom, reference_id, gateway FROM pedidos WHERE type = 'pix' AND pixID = ? LIMIT 1",
                (pix_id_str,),
            ).fetchone()
    if row is None:
        return None
    return _row_para_pedido(row)


def getPedidoPorOrderOuReferenceBD(order_id: str = None, reference_id: str = None):
    """Busca um pedido (PIX ou Cartão) pelo order_id (pixID) ou pelo reference_id."""
    order_str = normalizarPixID(order_id)
    ref_str = "" if not reference_id else str(reference_id).strip()
    if not order_str and not ref_str:
        return None

    with monitorar_dependencia("sqlite", "getPedidoPorOrderOuReferenceBD", pix_id=order_str or ref_str):
        with _conectar_sqlite() as conn:
            row = None
            if order_str:
                row = conn.execute(
                    "SELECT id, type, user, value, pixID, status, numBots, cupom, reference_id, gateway FROM pedidos WHERE pixID = ? LIMIT 1",
                    (order_str,),
                ).fetchone()
            if row is None and ref_str:
                row = conn.execute(
                    "SELECT id, type, user, value, pixID, status, numBots, cupom, reference_id, gateway FROM pedidos WHERE reference_id = ? LIMIT 1",
                    (ref_str,),
                ).fetchone()
    if row is None:
        return None
    return _row_para_pedido(row)


def vincularOrderIdPedidoBD(pedido_id: str, order_id: str) -> bool:
    """Associa o order_id do PagBank (ORDE_...) a um pedido já criado no SQLite."""
    pid = str(pedido_id or "").strip()
    oid = normalizarPixID(order_id)
    if not pid or not oid:
        return False
    with monitorar_dependencia("sqlite", "vincularOrderIdPedidoBD", pedido_id=pid, pix_id=oid):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            cur = conn.execute(
                "UPDATE pedidos SET pixID = ? WHERE id = ? AND (pixID = '' OR pixID IS NULL)",
                (oid, pid),
            )
            return cur.rowcount > 0


def normalizarPixID(pixID):
    """Normaliza o pixID para string limpa (compatível com pedidos PagBank, Stripe e legados)."""
    if pixID is None:
        return ""
    return str(pixID).strip()


def getPix_InfoBD(pixID):
    pix_id_str = normalizarPixID(pixID)

    with monitorar_dependencia("sqlite", "getPix_InfoBD", pix_id=pix_id_str):
        with _conectar_sqlite() as conn:
            rows = conn.execute(
                "SELECT numBots, user FROM pedidos WHERE type = 'pix' AND pixID = ?",
                (pix_id_str,),
            ).fetchall()

    dados_filtrados = {}
    for row in rows:
        dados_filtrados['numBots'] = row['numBots']
        dados_filtrados['user'] = row['user']

    if not dados_filtrados:
        logger.error(
            "Nenhum pedido encontrado no banco para o PIX %s — o pagamento não pôde ser creditado",
            pix_id_str, extra={"componente": "sqlite", "pix_id": pix_id_str},
        )

    return dados_filtrados


def getPix_openFromUserBD(matricula):
    matricula_str = str(matricula)
    with monitorar_dependencia("sqlite", "getPix_openFromUserBD", usuario=matricula_str):
        with _conectar_sqlite() as conn:
            rows = conn.execute(
                "SELECT value, pixID, status FROM pedidos WHERE type = 'pix' AND user = ?",
                (matricula_str,),
            ).fetchall()

    return [
        {
            'valor': row['value'],
            'pixID': row['pixID'],
            'status': row['status'],
        }
        for row in rows
    ]


def updatePixStatusBD(ID, action: int):
    pix_id_str = normalizarPixID(ID)
    novo_status = "cancelado" if action == 0 else "pago"

    with monitorar_dependencia("sqlite", "updatePixStatusBD", pix_id=pix_id_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            if action in (0, 1):
                cur = conn.execute(
                    "UPDATE pedidos SET status = ? WHERE type = 'pix' AND pixID = ?",
                    (novo_status, pix_id_str),
                )
                atualizados = cur.rowcount
            else:
                atualizados = 0

    if atualizados == 0:
        logger.error(
            "updatePixStatusBD não encontrou nenhum pedido com pixID=%s para marcar como %s",
            pix_id_str, novo_status, extra={"componente": "sqlite", "pix_id": pix_id_str},
        )
    else:
        logger.info(
            "PIX %s marcado como %s (%s pedido(s))", pix_id_str, novo_status, atualizados,
            extra={"componente": "sqlite", "pix_id": pix_id_str, "status": novo_status},
        )


def confirmarPixAtomicamenteBD(ID):
    """Transiciona o pedido PIX de 'pending' para 'pago' de forma atômica.

    Retorna True somente para o primeiro chamador que efetuar a transição;
    chamadas concorrentes ou repetidas (webhook + thread) recebem False.
    """
    pix_id_str = normalizarPixID(ID)

    with monitorar_dependencia("sqlite", "confirmarPixAtomicamenteBD", pix_id=pix_id_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            existe = conn.execute(
                "SELECT 1 FROM pedidos WHERE type = 'pix' AND pixID = ? LIMIT 1",
                (pix_id_str,),
            ).fetchone()
            if existe is None:
                logger.error(
                    "confirmarPixAtomicamenteBD não encontrou nenhum pedido com pixID=%s",
                    pix_id_str, extra={"componente": "sqlite", "pix_id": pix_id_str},
                )
                return False

            cur = conn.execute(
                "UPDATE pedidos SET status = 'pago' WHERE type = 'pix' AND pixID = ? AND status = 'pending'",
                (pix_id_str,),
            )
            confirmou = cur.rowcount > 0

    if confirmou:
        logger.info(
            "PIX %s confirmado atomicamente como pago", pix_id_str,
            extra={"componente": "sqlite", "pix_id": pix_id_str, "status": "pago"},
        )
    else:
        logger.info(
            "PIX %s já não estava pendente — crédito duplicado evitado", pix_id_str,
            extra={"componente": "sqlite", "pix_id": pix_id_str},
        )
    return confirmou


def confirmarEAtivarPremiumPedidoBD(
    pedido_id: str = None,
    order_id: str = None,
    reference_id: str = None,
    permitir_de_cancelado: bool = False,
) -> dict:
    """Confirma um pedido (PIX ou Cartão) como pago e ativa Premium na MESMA transação SQLite.

    Também cancela eventuais outros PIX ainda 'pending' do mesmo usuário (devolvendo
    cupons não utilizados), evitando pedidos órfãos após a ativação do Premium.
    """
    pid = str(pedido_id or "").strip()
    oid = normalizarPixID(order_id)
    ref = str(reference_id or "").strip()

    pedido = None
    if pid:
        with _conectar_sqlite() as conn:
            row = conn.execute(
                "SELECT id, type, user, value, pixID, status, numBots, cupom, reference_id, gateway FROM pedidos WHERE id = ? LIMIT 1",
                (pid,),
            ).fetchone()
            if row is not None:
                pedido = _row_para_pedido(row)
    if pedido is None:
        pedido = getPedidoPorOrderOuReferenceBD(order_id=oid, reference_id=ref)

    if pedido is None:
        logger.error(
            "confirmarEAtivarPremiumPedidoBD não encontrou pedido (id=%s, order_id=%s, ref=%s)",
            pid or "-", oid or "-", ref or "-",
            extra={"componente": "sqlite", "pix_id": oid or ref or pid},
        )
        return {"ok": False, "motivo": "nao_encontrado"}

    pedido_id_real = pedido["id"]
    tipo_pedido = str(pedido["type"] or "").lower()
    status_atual = str(pedido["status"] or "").lower()
    usuario = str(pedido["user"] or "").strip()
    cupom_pedido = str(pedido.get("cupom") or "").strip().upper()
    identificador_log = oid or pedido["pixID"] or ref or pedido_id_real

    if status_atual in ("pago", "paid"):
        logger.info(
            "Pedido %s (%s) já está pago — ativação duplicada evitada",
            identificador_log, tipo_pedido, extra={"componente": "sqlite", "pix_id": identificador_log},
        )
        return {"ok": False, "motivo": "ja_pago", "user": usuario, "type": tipo_pedido}

    status_aceitos = ("pending", "cancelado") if permitir_de_cancelado else ("pending",)
    if status_atual not in status_aceitos:
        logger.info(
            "Pedido %s (%s) em status '%s' não elegível para confirmação",
            identificador_log, tipo_pedido, status_atual, extra={"componente": "sqlite", "pix_id": identificador_log},
        )
        return {"ok": False, "motivo": "status_invalido", "status": status_atual, "user": usuario, "type": tipo_pedido}

    # Garante saldo no SQLite FORA da transação de escrita (pode consultar Firestore)
    if not _garantir_saldo_existente(usuario):
        logger.error(
            "Pedido %s (%s) pago mas usuário '%s' não existe mais — pedido mantido como '%s' sem crédito",
            identificador_log, tipo_pedido, usuario, status_atual,
            extra={"componente": "sqlite", "pix_id": identificador_log, "usuario": usuario},
        )
        return {"ok": False, "motivo": "usuario_inexistente", "user": usuario, "type": tipo_pedido}

    novo_status = "paid" if tipo_pedido == "card" else "pago"
    placeholders = ", ".join("?" for _ in status_aceitos)
    with monitorar_dependencia("sqlite", "confirmarEAtivarPremiumPedidoBD", pix_id=identificador_log, usuario=usuario):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            if oid and not pedido["pixID"]:
                cur = conn.execute(
                    f"UPDATE pedidos SET status = ?, pixID = ? WHERE id = ? AND LOWER(status) IN ({placeholders})",
                    (novo_status, oid, pedido_id_real, *status_aceitos),
                )
            else:
                cur = conn.execute(
                    f"UPDATE pedidos SET status = ? WHERE id = ? AND LOWER(status) IN ({placeholders})",
                    (novo_status, pedido_id_real, *status_aceitos),
                )
            if cur.rowcount == 0:
                return {"ok": False, "motivo": "ja_processado", "user": usuario, "type": tipo_pedido}

            # Se estava cancelado (cupom já devolvido) e foi pago depois, tenta re-consumir melhor-esforço
            if status_atual == "cancelado" and cupom_pedido:
                conn.execute(
                    "UPDATE cupons SET quantidade = quantidade - 1 WHERE codigo = ? AND quantidade >= 1",
                    (cupom_pedido,),
                )

            # Já era Premium por outro pagamento (value > 0 exclui cupom de 100%): foi cobrado em dobro
            em_duplicidade = conn.execute(
                """
                SELECT 1 FROM saldos s JOIN pedidos p ON p.user = s.matricula
                WHERE s.matricula = ? AND s.premium = 1
                  AND p.id != ? AND LOWER(p.status) IN ('pago', 'paid') AND p.value > 0
                LIMIT 1
                """,
                (usuario, pedido_id_real),
            ).fetchone() is not None

            cur_saldo = conn.execute(
                "UPDATE saldos SET premium = 1 WHERE matricula = ?",
                (usuario,),
            )
            if cur_saldo.rowcount == 0:
                raise RuntimeError(f"Linha em saldos ausente para {usuario} durante confirmação do pedido {identificador_log}")

            # Cancela eventuais outros PIX pendentes do mesmo usuário e devolve seus cupons
            outros_pix = conn.execute(
                "SELECT id, cupom FROM pedidos WHERE user = ? AND type = 'pix' AND status = 'pending' AND id != ?",
                (usuario, pedido_id_real),
            ).fetchall()
            for outro in outros_pix:
                conn.execute(
                    "UPDATE pedidos SET status = 'cancelado' WHERE id = ? AND status = 'pending'",
                    (outro["id"],),
                )
                cupom_outro = (outro["cupom"] or "").strip().upper()
                if cupom_outro:
                    conn.execute(
                        "UPDATE cupons SET quantidade = quantidade + 1 WHERE codigo = ?",
                        (cupom_outro,),
                    )

    logger.info(
        "Pedido %s (%s) confirmado atomicamente como '%s' e Premium ativado para %s",
        identificador_log, tipo_pedido, novo_status, usuario,
        extra={"componente": "sqlite", "pix_id": identificador_log, "usuario": usuario, "status": novo_status},
    )
    return {
        "ok": True, "motivo": "ok", "user": usuario, "type": tipo_pedido, "pedido_id": pedido_id_real,
        "em_duplicidade": em_duplicidade,
    }


def confirmarEAtivarPremiumPixBD(ID, permitir_de_cancelado: bool = False) -> dict:
    """Confirma o PIX como 'pago' e ativa Premium (saldos.premium = 1) na MESMA transação SQLite.

    - Garante a existência da linha em `saldos` ANTES de alterar o status do pedido,
      evitando que falhas temporárias no Firestore marquem o PIX como pago sem
      liberar o acesso do aluno.
    - Quando `permitir_de_cancelado=True` (webhook oficial confirmado `PAID` na API
      do PagBank), aceita transição tanto de 'pending' quanto de 'cancelado' (nunca de 'pago').
    """
    pix_id_str = normalizarPixID(ID)
    if not pix_id_str:
        return {"ok": False, "motivo": "nao_encontrado"}
    pedido = getPedidoPixPorIdBD(pix_id_str)
    if pedido is None:
        logger.error(
            "confirmarEAtivarPremiumPixBD não encontrou pedido com pixID=%s",
            pix_id_str, extra={"componente": "sqlite", "pix_id": pix_id_str},
        )
        return {"ok": False, "motivo": "nao_encontrado"}
    return confirmarEAtivarPremiumPedidoBD(
        pedido_id=pedido["id"],
        order_id=pix_id_str,
        permitir_de_cancelado=permitir_de_cancelado,
    )


def cancelarPedidoAtomicamenteBD(pedido_id: str = None, order_id: str = None, reference_id: str = None) -> bool:
    """Transiciona um pedido (PIX ou Cartão) de 'pending' para 'cancelado' e devolve eventual cupom reservado."""
    pid = str(pedido_id or "").strip()
    oid = normalizarPixID(order_id)
    ref = str(reference_id or "").strip()

    if not pid and not oid and not ref:
        return False

    cupom_devolvido = ""
    identificador_log = oid or ref or pid
    with monitorar_dependencia("sqlite", "cancelarPedidoAtomicamenteBD", pix_id=identificador_log):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            row = None
            if pid:
                row = conn.execute(
                    "SELECT id, cupom FROM pedidos WHERE id = ? AND status = 'pending' LIMIT 1",
                    (pid,),
                ).fetchone()
            if row is None and oid:
                row = conn.execute(
                    "SELECT id, cupom FROM pedidos WHERE pixID = ? AND status = 'pending' LIMIT 1",
                    (oid,),
                ).fetchone()
            if row is None and ref:
                row = conn.execute(
                    "SELECT id, cupom FROM pedidos WHERE reference_id = ? AND status = 'pending' LIMIT 1",
                    (ref,),
                ).fetchone()
            if row is None:
                return False

            cur = conn.execute(
                "UPDATE pedidos SET status = 'cancelado' WHERE id = ? AND status = 'pending'",
                (row["id"],),
            )
            if cur.rowcount == 0:
                return False

            cupom = (row["cupom"] or "").strip().upper()
            if cupom:
                conn.execute(
                    "UPDATE cupons SET quantidade = quantidade + 1 WHERE codigo = ?",
                    (cupom,),
                )
                cupom_devolvido = cupom

    logger.info(
        "Pedido %s cancelado atomicamente (cupom_devolvido=%s)",
        identificador_log, cupom_devolvido or "nenhum",
        extra={"componente": "sqlite", "pix_id": identificador_log, "status": "cancelado"},
    )
    return True


def cancelarPixAtomicamenteBD(ID) -> bool:
    """Transiciona um PIX de 'pending' para 'cancelado' e devolve eventual cupom reservado."""
    pix_id_str = normalizarPixID(ID)
    if not pix_id_str:
        return False
    pedido = getPedidoPixPorIdBD(pix_id_str)
    if pedido is None:
        return False
    return cancelarPedidoAtomicamenteBD(pedido_id=pedido["id"], order_id=pix_id_str)


def updateIndicacaoNumberBD(indicacao, indicado_matricula=None):
    matricula_str = str(indicacao).strip()
    indicado_str = str(indicado_matricula).strip() if indicado_matricula is not None else None

    if indicado_str and indicado_str == matricula_str:
        logger.warning(
            "Tentativa de auto-indicação ignorada para %s", matricula_str,
            extra={"componente": "negocio", "usuario": matricula_str},
        )
        return False

    if not _garantir_saldo_existente(matricula_str):
        logger.error(
            'Usuário %s não encontrado na indicacao', matricula_str,
            extra={"componente": "sqlite", "usuario": matricula_str},
        )
        return False

    meta = config.getNumIndicacoesPremium()

    with monitorar_dependencia("sqlite", "updateIndicacaoNumberBD", usuario=matricula_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            if indicado_str:
                cur_ind = conn.execute(
                    "INSERT OR IGNORE INTO indicacoes_usadas (matricula, indicado_por, criado_em) VALUES (?, ?, ?)",
                    (indicado_str, matricula_str, time.time()),
                )
                if cur_ind.rowcount == 0:
                    logger.warning(
                        "Matrícula %s já utilizou indicação anteriormente — crédito para %s ignorado",
                        indicado_str, matricula_str,
                        extra={"componente": "negocio", "usuario": matricula_str},
                    )
                    return False

            row = conn.execute(
                "SELECT bot, indicacao, premium FROM saldos WHERE matricula = ?",
                (matricula_str,),
            ).fetchone()
            if row is None:
                status, nova_indicacao, ganhou_premio = ("not_found", 0, False)
            else:
                nova_indicacao = int(row["indicacao"]) + 1
                ja_premium = bool(row["premium"])
                ganhou_premio = meta > 0 and nova_indicacao >= meta and not ja_premium
                if ganhou_premio:
                    conn.execute(
                        "UPDATE saldos SET indicacao = ?, premium = 1 WHERE matricula = ?",
                        (nova_indicacao, matricula_str),
                    )
                else:
                    conn.execute(
                        "UPDATE saldos SET indicacao = ? WHERE matricula = ?",
                        (nova_indicacao, matricula_str),
                    )
                status = "ok"

    if status == "not_found":
        logger.error(
            'Usuário %s não encontrado na indicacao', matricula_str,
            extra={"componente": "sqlite", "usuario": matricula_str},
        )
        return False

    logger.info(
        "Indicacao atualizada com sucesso para %s (total: %s)", matricula_str, nova_indicacao,
        extra={"componente": "sqlite", "usuario": matricula_str},
    )
    if ganhou_premio:
        logger.info(
            "Usuário %s atingiu a meta de %s indicações e recebeu acesso Premium",
            matricula_str, meta,
            extra={"componente": "negocio", "usuario": matricula_str},
        )
    return True


########################################################   Funções Administrativas (Painel /admin)   ########################################################


def admin_get_resumo_bd(limite_premium: int = None) -> dict:
    """Retorna estatísticas agregadas do SQLite para o dashboard administrativo."""
    with monitorar_dependencia("sqlite", "admin_get_resumo_bd"):
        with _conectar_sqlite() as conn:
            row_saldos = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_usuarios,
                    SUM(CASE WHEN premium != 0 THEN 1 ELSE 0 END) AS total_premium,
                    COALESCE(SUM(indicacao), 0) AS total_indicacoes
                FROM saldos
                """
            ).fetchone()

            row_tasks = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN complete = 0 AND run = 1 THEN 1 ELSE 0 END) AS ativas,
                    SUM(CASE WHEN complete = 0 AND run = 0 THEN 1 ELSE 0 END) AS pausadas,
                    SUM(CASE WHEN complete != 0 THEN 1 ELSE 0 END) AS concluidas
                FROM tasks
                """
            ).fetchone()

            top_disciplinas_rows = conn.execute(
                """
                SELECT
                    codDisciplina,
                    MAX(NomeDisciplina) AS nome,
                    COUNT(*) AS total,
                    SUM(CASE WHEN complete != 0 THEN 1 ELSE 0 END) AS concluidas
                FROM tasks
                GROUP BY codDisciplina
                ORDER BY total DESC
                LIMIT 10
                """
            ).fetchall()

            pedidos_rows = conn.execute(
                """
                SELECT
                    LOWER(type) AS tipo,
                    LOWER(status) AS status,
                    COUNT(*) AS qtd,
                    COALESCE(SUM(value), 0.0) AS total_valor
                FROM pedidos
                GROUP BY LOWER(type), LOWER(status)
                """
            ).fetchall()

            row_cupons = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN quantidade > 0 THEN 1 ELSE 0 END) AS ativos
                FROM cupons
                """
            ).fetchone()

    receita_total = 0.0
    receita_pix = 0.0
    receita_card = 0.0
    pix_total = 0
    pix_pagos = 0
    pix_pendentes = 0
    pix_cancelados = 0
    card_pagos = 0
    detalhamento_pedidos = []

    for r in pedidos_rows:
        tipo = r["tipo"] or ""
        status = r["status"] or ""
        qtd = int(r["qtd"] or 0)
        valor = round(float(r["total_valor"] or 0.0), 2)
        detalhamento_pedidos.append({
            "tipo": tipo,
            "status": status,
            "quantidade": qtd,
            "valor": valor,
        })
        if status in ("pago", "paid"):
            receita_total += valor
            if tipo == "pix":
                receita_pix += valor
                pix_pagos += qtd
            elif tipo == "card":
                receita_card += valor
                card_pagos += qtd
        if tipo == "pix":
            pix_total += qtd
            if status == "pending":
                pix_pendentes += qtd
            elif status == "cancelado":
                pix_cancelados += qtd

    conversao_pix = round((pix_pagos / pix_total) * 100, 1) if pix_total > 0 else 0.0
    total_pagos = pix_pagos + card_pagos
    ticket_medio = round(receita_total / total_pagos, 2) if total_pagos > 0 else 0.0

    return {
        "usuarios": {
            "total": int(row_saldos["total_usuarios"] or 0),
            "premium": int(row_saldos["total_premium"] or 0),
            "free": int((row_saldos["total_usuarios"] or 0) - (row_saldos["total_premium"] or 0)),
            "indicacoes": int(row_saldos["total_indicacoes"] or 0),
        },
        "tasks": {
            "total": int(row_tasks["total"] or 0),
            "ativas": int(row_tasks["ativas"] or 0),
            "pausadas": int(row_tasks["pausadas"] or 0),
            "concluidas": int(row_tasks["concluidas"] or 0),
            "top_disciplinas": [
                {
                    "codDisciplina": r["codDisciplina"],
                    "nome": r["nome"] or "",
                    "total": int(r["total"]),
                    "concluidas": int(r["concluidas"] or 0),
                }
                for r in top_disciplinas_rows
            ],
        },
        "financeiro": {
            "receita_total": round(receita_total, 2),
            "receita_pix": round(receita_pix, 2),
            "receita_card": round(receita_card, 2),
            "ticket_medio": ticket_medio,
            "pix_total": pix_total,
            "pix_pagos": pix_pagos,
            "pix_pendentes": pix_pendentes,
            "pix_cancelados": pix_cancelados,
            "card_pagos": card_pagos,
            "conversao_pix": conversao_pix,
            "detalhamento": detalhamento_pedidos,
        },
        "cupons": {
            "total": int(row_cupons["total"] or 0),
            "ativos": int(row_cupons["ativos"] or 0),
        },
    }


def admin_listar_saldos(
    busca: str = "",
    filtro_premium: str = "todos",
    limite_premium: int = 100,
    page: int = 1,
    per_page: int = 25,
) -> dict:
    """Lista usuários ativos no semestre direto do SQLite (sem leituras no Firestore)."""
    page = max(1, int(page))
    per_page = min(100, max(1, int(per_page)))
    offset = (page - 1) * per_page

    where = []
    params = []

    busca_limpa = (busca or "").strip()
    if busca_limpa:
        where.append("s.matricula LIKE ?")
        params.append(f"%{busca_limpa}%")

    if filtro_premium == "premium":
        where.append("s.premium != 0")
    elif filtro_premium == "free":
        where.append("s.premium = 0")

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    with monitorar_dependencia("sqlite", "admin_listar_saldos"):
        with _conectar_sqlite() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS total FROM saldos s {where_sql}",
                params,
            ).fetchone()["total"]

            rows = conn.execute(
                f"""
                SELECT
                    s.matricula,
                    s.bot,
                    s.indicacao,
                    s.premium,
                    (SELECT COUNT(*) FROM tasks t WHERE t.matricula = s.matricula) AS total_tasks,
                    (SELECT COUNT(*) FROM tasks t WHERE t.matricula = s.matricula AND t.complete = 0 AND t.run = 1) AS tasks_ativas,
                    (SELECT COUNT(*) FROM pedidos p WHERE p.user = s.matricula AND LOWER(p.status) IN ('pago', 'paid')) AS pedidos_pagos
                FROM saldos s
                {where_sql}
                ORDER BY s.premium DESC, s.bot DESC, s.matricula ASC
                LIMIT ? OFFSET ?
                """,
                [*params, per_page, offset],
            ).fetchall()

    itens = [
        {
            "matricula": r["matricula"],
            "bot": int(r["bot"]),
            "indicacao": int(r["indicacao"]),
            "premium": bool(r["premium"]),
            "total_tasks": int(r["total_tasks"]),
            "tasks_ativas": int(r["tasks_ativas"]),
            "pedidos_pagos": int(r["pedidos_pagos"]),
        }
        for r in rows
    ]
    return {
        "itens": itens,
        "total": int(total),
        "page": page,
        "per_page": per_page,
        "pages": max(1, (int(total) + per_page - 1) // per_page),
    }


def admin_detalhe_usuario(matricula: str, limite_premium: int = 100) -> dict:
    """Combina dados cadastrais do Firestore (1 leitura sob demanda) + SQLite."""
    matricula_str = str(matricula).strip()
    if not matricula_str:
        return None

    dados_fs = getDadosUserBD(matricula_str)

    with monitorar_dependencia("sqlite", "admin_detalhe_usuario", usuario=matricula_str):
        with _conectar_sqlite() as conn:
            saldo_row = conn.execute(
                "SELECT matricula, bot, indicacao, premium FROM saldos WHERE matricula = ?",
                (matricula_str,),
            ).fetchone()
            tasks_rows = conn.execute(
                """
                SELECT id, matricula, codDisciplina, NomeDisciplina, horario, professor, complete, run
                FROM tasks WHERE matricula = ?
                ORDER BY complete ASC, id DESC
                """,
                (matricula_str,),
            ).fetchall()
            pedidos_rows = conn.execute(
                """
                SELECT id, type, user, value, pixID, status, numBots, gateway
                FROM pedidos WHERE user = ?
                ORDER BY rowid DESC
                """,
                (matricula_str,),
            ).fetchall()

    if dados_fs is None and saldo_row is None:
        return None

    bot_atual = int(saldo_row["bot"]) if saldo_row else 0
    indicacao_atual = int(saldo_row["indicacao"]) if saldo_row else 0
    premium_atual = bool(saldo_row["premium"]) if saldo_row else False

    return {
        "matricula": matricula_str,
        "existe_firestore": dados_fs is not None,
        "existe_sqlite": saldo_row is not None,
        "cadastro": {
            "cpf": (dados_fs or {}).get("cpf", ""),
            "nascimento": (dados_fs or {}).get("nascimento", ""),
        },
        "saldo": {
            "bot": bot_atual,
            "indicacao": indicacao_atual,
            "premium": premium_atual,
        },
        "tasks": [
            {
                "id": r["id"],
                "codDisciplina": r["codDisciplina"],
                "NomeDisciplina": r["NomeDisciplina"] or "",
                "horario": r["horario"],
                "professor": r["professor"],
                "complete": int(r["complete"]),
                "run": bool(r["run"]),
            }
            for r in tasks_rows
        ],
        "pedidos": [
            {
                "id": r["id"],
                "type": r["type"],
                "value": float(r["value"]),
                "pixID": r["pixID"],
                "status": r["status"],
                "numBots": r["numBots"],
                "gateway": inferirGatewayPedido(r["pixID"], r["gateway"]) if (r["gateway"] or r["pixID"]) else "",
            }
            for r in pedidos_rows
        ],
    }


def admin_ajustar_saldo(matricula: str, bots=None, delta_bots=None, indicacao=None, premium=None):
    """Atualiza saldo de bots (absoluto ou delta), indicações e/ou status Premium no SQLite."""
    matricula_str = str(matricula).strip()
    if not matricula_str:
        return None

    # Se não existe em saldos, tenta inicializar via Firestore; se não existir lá, ainda permite erro limpo
    if not _garantir_saldo_existente(matricula_str):
        return None

    with monitorar_dependencia("sqlite", "admin_ajustar_saldo", usuario=matricula_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            row = conn.execute(
                "SELECT bot, indicacao, premium FROM saldos WHERE matricula = ?",
                (matricula_str,),
            ).fetchone()
            if row is None:
                return None

            novo_bot = int(row["bot"])
            nova_indicacao = int(row["indicacao"])
            novo_premium = 1 if bool(row["premium"]) else 0

            if bots is not None:
                if isinstance(bots, bool):
                    raise ValueError("Campo 'bots' deve ser um número inteiro.")
                novo_bot = max(0, int(bots))
            elif delta_bots is not None:
                if isinstance(delta_bots, bool):
                    raise ValueError("Campo 'delta_bots' deve ser um número inteiro.")
                novo_bot = max(0, novo_bot + int(delta_bots))

            if indicacao is not None:
                if isinstance(indicacao, bool):
                    raise ValueError("Campo 'indicacao' deve ser um número inteiro.")
                nova_indicacao = max(0, int(indicacao))

            if premium is not None:
                novo_premium = 1 if bool(premium) else 0

            conn.execute(
                "UPDATE saldos SET bot = ?, indicacao = ?, premium = ? WHERE matricula = ?",
                (novo_bot, nova_indicacao, novo_premium, matricula_str),
            )

    return {
        "matricula": matricula_str,
        "bot": novo_bot,
        "indicacao": nova_indicacao,
        "premium": bool(novo_premium),
    }


def admin_listar_pedidos(
    status: str = "",
    tipo: str = "",
    matricula: str = "",
    gateway: str = "",
    page: int = 1,
    per_page: int = 25,
) -> dict:
    """Lista pedidos paginados do SQLite com filtros opcionais."""
    page = max(1, int(page))
    per_page = min(100, max(1, int(per_page)))
    offset = (page - 1) * per_page

    where = []
    params = []

    if status:
        st = status.strip().lower()
        if st == "pago":
            where.append("LOWER(status) IN ('pago', 'paid')")
        else:
            where.append("LOWER(status) = ?")
            params.append(st)

    if tipo:
        where.append("LOWER(type) = ?")
        params.append(tipo.strip().lower())

    if gateway:
        gw = gateway.strip().lower()
        if gw == "stripe":
            where.append("(LOWER(gateway) = 'stripe' OR (gateway = '' AND pixID LIKE 'pi_%'))")
        elif gw == "pagbank":
            where.append("(LOWER(gateway) = 'pagbank' OR (gateway = '' AND pixID != '' AND pixID NOT LIKE 'pi_%'))")

    if matricula:
        where.append("(user LIKE ? OR pixID LIKE ?)")
        termo = f"%{matricula.strip()}%"
        params.extend([termo, termo])

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    with monitorar_dependencia("sqlite", "admin_listar_pedidos"):
        with _conectar_sqlite() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS total FROM pedidos {where_sql}",
                params,
            ).fetchone()["total"]

            rows = conn.execute(
                f"""
                SELECT id, type, user, value, pixID, status, numBots, gateway
                FROM pedidos
                {where_sql}
                ORDER BY rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*params, per_page, offset],
            ).fetchall()

    return {
        "itens": [
            {
                "id": r["id"],
                "type": r["type"],
                "user": r["user"],
                "value": float(r["value"]),
                "pixID": r["pixID"],
                "status": r["status"],
                "numBots": r["numBots"],
                "gateway": inferirGatewayPedido(r["pixID"], r["gateway"]) if (r["gateway"] or r["pixID"]) else "",
            }
            for r in rows
        ],
        "total": int(total),
        "page": page,
        "per_page": per_page,
        "pages": max(1, (int(total) + per_page - 1) // per_page),
    }


def admin_get_pedido_por_pix(pix_id: str):
    """Retorna um pedido PIX completo pelo pixID."""
    return getPedidoPixPorIdBD(pix_id)


def admin_listar_cupons() -> list:
    with monitorar_dependencia("sqlite", "admin_listar_cupons"):
        with _conectar_sqlite() as conn:
            rows = conn.execute(
                "SELECT codigo, desconto, quantidade FROM cupons ORDER BY quantidade DESC, codigo ASC"
            ).fetchall()
    return [
        {
            "codigo": r["codigo"],
            "desconto": int(r["desconto"]),
            "quantidade": int(r["quantidade"]),
        }
        for r in rows
    ]


def admin_criar_cupom(codigo: str, desconto: int, quantidade: int) -> dict:
    codigo_norm = str(codigo or "").strip().upper()
    if not codigo_norm:
        raise ValueError("Código do cupom é obrigatório.")
    desconto_int = int(desconto)
    quantidade_int = int(quantidade)
    if not (1 <= desconto_int <= 100):
        raise ValueError("Desconto deve estar entre 1 e 100%.")
    if quantidade_int < 0:
        raise ValueError("Quantidade não pode ser negativa.")

    ja_existe = False
    with monitorar_dependencia("sqlite", "admin_criar_cupom", cupom=codigo_norm):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            existe = conn.execute(
                "SELECT 1 FROM cupons WHERE codigo = ?",
                (codigo_norm,),
            ).fetchone()
            if existe is not None:
                ja_existe = True
            else:
                conn.execute(
                    "INSERT INTO cupons (codigo, desconto, quantidade) VALUES (?, ?, ?)",
                    (codigo_norm, desconto_int, quantidade_int),
                )
    if ja_existe:
        raise ValueError(f"Cupom '{codigo_norm}' já existe.")
    return {"codigo": codigo_norm, "desconto": desconto_int, "quantidade": quantidade_int}


def admin_atualizar_cupom(codigo: str, desconto: int, quantidade: int) -> bool:
    codigo_norm = str(codigo or "").strip().upper()
    desconto_int = int(desconto)
    quantidade_int = int(quantidade)
    if not (1 <= desconto_int <= 100):
        raise ValueError("Desconto deve estar entre 1 e 100%.")
    if quantidade_int < 0:
        raise ValueError("Quantidade não pode ser negativa.")

    with monitorar_dependencia("sqlite", "admin_atualizar_cupom", cupom=codigo_norm):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            cur = conn.execute(
                "UPDATE cupons SET desconto = ?, quantidade = ? WHERE codigo = ?",
                (desconto_int, quantidade_int, codigo_norm),
            )
            return cur.rowcount > 0


def admin_deletar_cupom(codigo: str) -> bool:
    codigo_norm = str(codigo or "").strip().upper()
    with monitorar_dependencia("sqlite", "admin_deletar_cupom", cupom=codigo_norm):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            cur = conn.execute("DELETE FROM cupons WHERE codigo = ?", (codigo_norm,))
            return cur.rowcount > 0


def admin_listar_tasks(
    matricula: str = "",
    cod_disciplina: str = "",
    complete: str = "",
    run: str = "",
    page: int = 1,
    per_page: int = 25,
) -> dict:
    page = max(1, int(page))
    per_page = min(100, max(1, int(per_page)))
    offset = (page - 1) * per_page

    where = []
    params = []

    if matricula:
        where.append("matricula LIKE ?")
        params.append(f"%{matricula.strip()}%")
    if cod_disciplina:
        where.append("(codDisciplina LIKE ? OR NomeDisciplina LIKE ?)")
        termo = f"%{cod_disciplina.strip()}%"
        params.extend([termo, termo])
    if complete in ("0", "1"):
        if complete == "0":
            where.append("complete = 0")
        else:
            where.append("complete != 0")
    if run in ("0", "1"):
        where.append("run = ?")
        params.append(int(run))

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    with monitorar_dependencia("sqlite", "admin_listar_tasks"):
        with _conectar_sqlite() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS total FROM tasks {where_sql}",
                params,
            ).fetchone()["total"]

            rows = conn.execute(
                f"""
                SELECT id, matricula, codDisciplina, NomeDisciplina, horario, professor, complete, run
                FROM tasks
                {where_sql}
                ORDER BY complete ASC, rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*params, per_page, offset],
            ).fetchall()

    return {
        "itens": [
            {
                "id": r["id"],
                "matricula": r["matricula"],
                "codDisciplina": r["codDisciplina"],
                "NomeDisciplina": r["NomeDisciplina"] or "",
                "horario": r["horario"],
                "professor": r["professor"],
                "complete": int(r["complete"]),
                "run": bool(r["run"]),
            }
            for r in rows
        ],
        "total": int(total),
        "page": page,
        "per_page": per_page,
        "pages": max(1, (int(total) + per_page - 1) // per_page),
    }


def admin_atualizar_task(task_id: str, campos: dict) -> bool:
    """Atualiza um ou mais campos permitidos de uma task."""
    if not campos:
        return False
    sets = []
    params = []
    for k, v in campos.items():
        if k not in _CAMPOS_TASK_PERMITIDOS:
            raise ValueError(f"Campo não permitido: {k!r}")
        valor_db = int(bool(v)) if k == "run" else (int(v) if k == "complete" else str(v))
        sets.append(f"{k} = ?")
        params.append(valor_db)
    params.append(str(task_id))

    with monitorar_dependencia("sqlite", "admin_atualizar_task", task_id=str(task_id)):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            cur = conn.execute(
                f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            return cur.rowcount > 0


def admin_deletar_task(task_id: str, devolver_bot: bool = False) -> str:
    """Remove uma task pelo painel admin, devolvendo +1 bot opcionalmente."""
    with monitorar_dependencia("sqlite", "admin_deletar_task", task_id=str(task_id)):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            row = conn.execute(
                "SELECT matricula FROM tasks WHERE id = ?",
                (str(task_id),),
            ).fetchone()
            if row is None:
                return "not_found"
            matricula_str = row["matricula"]
            conn.execute("DELETE FROM tasks WHERE id = ?", (str(task_id),))
            if devolver_bot:
                conn.execute(
                    "UPDATE saldos SET bot = bot + 1 WHERE matricula = ?",
                    (matricula_str,),
                )
    return "ok"


##############################################################     XPaths (Firestore + Cache SQLite)     ##################################################################

def _validar_chave_xpath(chave: str) -> str:
    chave_str = str(chave or "").strip()
    if chave_str not in XPATH_DESCRICOES:
        raise ValueError(f"Chave de XPath não permitida: {chave!r}")
    return chave_str


def _ler_cache_xpath_sqlite(chave: str):
    """Lê uma entrada de XPath no cache SQLite, ou None se não existir."""
    with monitorar_dependencia("sqlite", "ler_xpath_cache", chave=chave):
        with _conectar_sqlite() as conn:
            row = conn.execute(
                "SELECT chave, conteudo_json, sincronizado_em, atualizado_firestore "
                "FROM xpaths_cache WHERE chave = ?",
                (chave,),
            ).fetchone()
    if row is None:
        return None
    return {
        "chave": row["chave"],
        "dados": json.loads(row["conteudo_json"]),
        "conteudo_json": row["conteudo_json"],
        "sincronizado_em": float(row["sincronizado_em"]),
        "atualizado_firestore": row["atualizado_firestore"],
    }


def _gravar_cache_xpath_sqlite(
    chave: str,
    dados,
    atualizado_firestore: str = None,
    sincronizado_em: float = None,
) -> float:
    """Salva/atualiza uma entrada de XPath no cache SQLite."""
    ts = float(time.time() if sincronizado_em is None else sincronizado_em)
    conteudo_json = json.dumps(dados, ensure_ascii=False)
    with monitorar_dependencia("sqlite", "gravar_xpath_cache", chave=chave):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            conn.execute(
                """
                INSERT INTO xpaths_cache (chave, conteudo_json, sincronizado_em, atualizado_firestore)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chave) DO UPDATE SET
                    conteudo_json = excluded.conteudo_json,
                    sincronizado_em = excluded.sincronizado_em,
                    atualizado_firestore = excluded.atualizado_firestore
                """,
                (chave, conteudo_json, ts, atualizado_firestore),
            )
    return ts


def _buscar_xpath_firestore(chave: str):
    """Busca o documento de XPath no Firestore. Retorna (dados, atualizado_em) ou None."""
    with monitorar_dependencia("firestore", "obter_xpath", chave=chave):
        doc = db.collection(XPATH_COLECAO_FIRESTORE).document(chave).get()
    if not doc.exists:
        return None
    bruto = doc.to_dict() or {}
    if "dados" in bruto:
        return bruto["dados"], bruto.get("atualizado_em")
    # Fallback caso alguém edite um documento plano direto no Console do Firebase
    return bruto, None


def obter_xpath(chave: str, forcar_sync: bool = False):
    """Obtém o JSON de XPath do cache SQLite, atualizando do Firestore se ausente ou expirado (> TTL).

    Em caso de indisponibilidade temporária do Firestore, faz fallback para o cache local
    já existente em vez de falhar a requisição do bot.
    """
    chave = _validar_chave_xpath(chave)
    cache = None
    try:
        cache = _ler_cache_xpath_sqlite(chave)
    except Exception as err:
        logger.warning(
            "XPaths: falha ao ler cache SQLite para '%s' (%s): %s",
            chave, type(err).__name__, err, extra={"componente": "xpaths"},
        )

    agora = time.time()
    if (
        cache is not None
        and not forcar_sync
        and (agora - cache["sincronizado_em"]) < XPATH_TTL_SEGUNDOS
    ):
        return cache["dados"]

    try:
        remoto = _buscar_xpath_firestore(chave)
        if remoto is not None:
            dados, atualizado_firestore = remoto
            _gravar_cache_xpath_sqlite(chave, dados, atualizado_firestore=atualizado_firestore)
            logger.info(
                "XPaths: '%s' sincronizado do Firestore para o SQLite",
                chave, extra={"componente": "xpaths"},
            )
            return dados

        if cache is not None:
            logger.warning(
                "XPaths: documento '%s' ausente no Firestore; mantendo cache local do SQLite",
                chave, extra={"componente": "xpaths"},
            )
            return cache["dados"]

        raise FileNotFoundError(
            f"XPath '{chave}' não encontrado na coleção '{XPATH_COLECAO_FIRESTORE}' do Firestore nem no cache local"
        )
    except FileNotFoundError:
        raise
    except Exception as err:
        if cache is not None:
            logger.warning(
                "XPaths: falha ao consultar Firestore para '%s' (%s: %s); usando cache local",
                chave, type(err).__name__, err, extra={"componente": "xpaths"},
            )
            return cache["dados"]
        logger.exception(
            "XPaths: falha ao obter '%s' do Firestore sem cache local disponível",
            chave, extra={"componente": "xpaths"},
        )
        raise


def salvar_xpath(chave: str, dados) -> dict:
    """Grava XPath no Firestore (fonte da verdade) e atualiza imediatamente o cache SQLite."""
    chave = _validar_chave_xpath(chave)
    # Garante serialização JSON válida antes de tocar no Firestore
    json.dumps(dados, ensure_ascii=False)
    atualizado_em = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with monitorar_dependencia("firestore", "salvar_xpath", chave=chave):
        db.collection(XPATH_COLECAO_FIRESTORE).document(chave).set({
            "dados": dados,
            "atualizado_em": atualizado_em,
        })

    ts = _gravar_cache_xpath_sqlite(chave, dados, atualizado_firestore=atualizado_em)
    logger.info(
        "XPaths: '%s' salvo no Firestore e atualizado no cache SQLite",
        chave, extra={"componente": "xpaths"},
    )
    return {
        "chave": chave,
        "dados": dados,
        "atualizado_firestore": atualizado_em,
        "sincronizado_em": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
    }


def sincronizar_xpaths_firestore(chave: str = None) -> dict:
    """Força atualização imediata de uma ou todas as chaves de XPath a partir do Firestore."""
    chaves = [_validar_chave_xpath(chave)] if chave else list(XPATH_CHAVES)
    resultados = {}

    for k in chaves:
        try:
            remoto = _buscar_xpath_firestore(k)
            if remoto is None:
                resultados[k] = {
                    "ok": False,
                    "erro": f"Documento '{k}' não encontrado no Firestore",
                }
                continue
            dados, atualizado_firestore = remoto
            ts = _gravar_cache_xpath_sqlite(k, dados, atualizado_firestore=atualizado_firestore)
            resultados[k] = {
                "ok": True,
                "atualizado_firestore": atualizado_firestore,
                "sincronizado_em": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
            }
        except Exception as err:
            logger.warning(
                "XPaths: falha ao sincronizar '%s' do Firestore (%s): %s",
                k, type(err).__name__, err, extra={"componente": "xpaths"},
            )
            resultados[k] = {"ok": False, "erro": str(err)}

    return {
        "ok": all(item["ok"] for item in resultados.values()),
        "sincronizados": resultados,
    }


def listar_status_xpaths() -> list:
    """Retorna metadados de cache local (SQLite) para todas as chaves de XPath."""
    with monitorar_dependencia("sqlite", "listar_status_xpaths"):
        with _conectar_sqlite() as conn:
            rows = conn.execute(
                "SELECT chave, conteudo_json, sincronizado_em, atualizado_firestore FROM xpaths_cache"
            ).fetchall()

    por_chave = {r["chave"]: r for r in rows}
    agora = time.time()
    itens = []
    for chave, descricao in XPATH_DESCRICOES.items():
        row = por_chave.get(chave)
        if row is not None:
            ts = float(row["sincronizado_em"])
            itens.append({
                "nome": chave,
                "descricao": descricao,
                "existe": True,
                "tamanho_bytes": len(row["conteudo_json"].encode("utf-8")),
                "atualizado_em": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                "sincronizado_em": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                "atualizado_firestore": row["atualizado_firestore"],
                "expirado": (agora - ts) >= XPATH_TTL_SEGUNDOS,
            })
        else:
            itens.append({
                "nome": chave,
                "descricao": descricao,
                "existe": False,
                "tamanho_bytes": 0,
                "atualizado_em": None,
                "sincronizado_em": None,
                "atualizado_firestore": None,
                "expirado": True,
            })
    return itens


##############################################################     Controle de Jobs (SQLite)     ##################################################################

def adquirir_execucao_job(job: str, intervalo_segundos: float, lease_segundos: float = 600.0) -> bool:
    """Tenta adquirir o direito exclusivo de executar um job periódico via SQLite (BEGIN IMMEDIATE).

    Retorna True somente se:
    - nenhum outro worker detiver um lease ativo (`rodando_desde` dentro de `lease_segundos`), E
    - já tiver decorrido `intervalo_segundos` desde `ultimo_ts` (ou nunca tiver executado).
    """
    job_str = str(job)
    agora = time.time()
    pid = os.getpid()

    with monitorar_dependencia("sqlite", "adquirir_execucao_job", job=job_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            row = conn.execute(
                "SELECT ultimo_ts, rodando_desde FROM controle_jobs WHERE job = ?",
                (job_str,),
            ).fetchone()

            if row is not None:
                rodando_desde = row["rodando_desde"]
                if rodando_desde is not None and (agora - float(rodando_desde)) < lease_segundos:
                    return False
                if (agora - float(row["ultimo_ts"])) < intervalo_segundos:
                    return False

            conn.execute(
                """
                INSERT INTO controle_jobs (job, ultimo_ts, rodando_desde, worker_pid)
                VALUES (?, 0, ?, ?)
                ON CONFLICT(job) DO UPDATE SET
                    rodando_desde = excluded.rodando_desde,
                    worker_pid = excluded.worker_pid
                """,
                (job_str, agora, pid),
            )
    return True


def finalizar_execucao_job(job: str, sucesso: bool = True, timestamp: float = None) -> float:
    """Libera o lease do job no SQLite; em caso de sucesso, atualiza `ultimo_ts`.

    Verifica `worker_pid` para evitar que um worker lento libere o lease já
    assumido por outro worker após expiração do tempo máximo.
    """
    job_str = str(job)
    agora = float(time.time() if timestamp is None else timestamp)
    pid = os.getpid()

    with monitorar_dependencia("sqlite", "finalizar_execucao_job", job=job_str):
        with _conectar_sqlite(transacao_escrita=True) as conn:
            if sucesso:
                conn.execute(
                    """
                    INSERT INTO controle_jobs (job, ultimo_ts, rodando_desde, worker_pid)
                    VALUES (?, ?, NULL, NULL)
                    ON CONFLICT(job) DO UPDATE SET
                        ultimo_ts = excluded.ultimo_ts,
                        rodando_desde = NULL,
                        worker_pid = NULL
                    WHERE controle_jobs.worker_pid = ? OR controle_jobs.worker_pid IS NULL
                    """,
                    (job_str, agora, pid),
                )
            else:
                conn.execute(
                    "UPDATE controle_jobs SET rodando_desde = NULL, worker_pid = NULL WHERE job = ? AND (worker_pid = ? OR worker_pid IS NULL)",
                    (job_str, pid),
                )
    return agora


def obter_estado_job(job: str):
    """Retorna o estado persistido do job no SQLite, ou None se ainda não houver registro."""
    job_str = str(job)
    with monitorar_dependencia("sqlite", "obter_estado_job", job=job_str):
        with _conectar_sqlite() as conn:
            row = conn.execute(
                "SELECT job, ultimo_ts, rodando_desde, worker_pid FROM controle_jobs WHERE job = ?",
                (job_str,),
            ).fetchone()
    if row is None:
        return None
    return {
        "job": row["job"],
        "ultimo_ts": float(row["ultimo_ts"]),
        "rodando_desde": float(row["rodando_desde"]) if row["rodando_desde"] is not None else None,
        "worker_pid": int(row["worker_pid"]) if row["worker_pid"] is not None else None,
    }


##############################################################     Rate Limiting (SQLite)     ##################################################################

def verificar_rate_limit(chave: str, janela_segundos: float = 300.0) -> int:
    """Retorna segundos restantes de bloqueio (0 se liberado) compartilhado entre workers."""
    agora = time.time()
    chave_str = str(chave)
    with _conectar_sqlite(transacao_escrita=True) as conn:
        row = conn.execute(
            "SELECT falhas, primeiro_ts, bloqueado_ate FROM rate_limits WHERE chave = ?",
            (chave_str,),
        ).fetchone()
        if row is None:
            return 0
        bloqueado_ate = float(row["bloqueado_ate"] or 0.0)
        if bloqueado_ate > agora:
            return max(1, int(bloqueado_ate - agora))
        if bloqueado_ate > 0 or (agora - float(row["primeiro_ts"] or 0.0)) > janela_segundos:
            conn.execute("DELETE FROM rate_limits WHERE chave = ?", (chave_str,))
    return 0


def registrar_tentativa_rate_limit(
    chave: str,
    max_tentativas: int,
    janela_segundos: float,
    bloqueio_segundos: float,
) -> tuple:
    """Registra tentativa em janela deslizante; retorna (total_na_janela, bloqueio_restante_seg)."""
    agora = time.time()
    chave_str = str(chave)
    with _conectar_sqlite(transacao_escrita=True) as conn:
        row = conn.execute(
            "SELECT falhas, primeiro_ts, bloqueado_ate FROM rate_limits WHERE chave = ?",
            (chave_str,),
        ).fetchone()
        if row is not None:
            bloqueado_ate = float(row["bloqueado_ate"] or 0.0)
            if bloqueado_ate > agora:
                return (int(row["falhas"]), max(1, int(bloqueado_ate - agora)))
            primeiro_ts = float(row["primeiro_ts"] or 0.0)
            if (agora - primeiro_ts) > janela_segundos or bloqueado_ate > 0:
                falhas = 1
                primeiro_ts = agora
            else:
                falhas = int(row["falhas"]) + 1
        else:
            falhas = 1
            primeiro_ts = agora

        novo_bloqueio = (agora + bloqueio_segundos) if falhas >= max_tentativas else 0.0
        conn.execute(
            """
            INSERT INTO rate_limits (chave, falhas, primeiro_ts, bloqueado_ate)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chave) DO UPDATE SET
                falhas = excluded.falhas,
                primeiro_ts = excluded.primeiro_ts,
                bloqueado_ate = excluded.bloqueado_ate
            """,
            (chave_str, falhas, primeiro_ts, novo_bloqueio),
        )

        # Limpeza oportunista para evitar crescimento ilimitado da tabela
        if falhas == 1:
            conn.execute(
                "DELETE FROM rate_limits WHERE bloqueado_ate <= ? AND (? - primeiro_ts) > ?",
                (agora, agora, max(janela_segundos, 3600.0)),
            )

    restante = max(1, int(novo_bloqueio - agora)) if novo_bloqueio > agora else 0
    return (falhas, restante)


def limpar_rate_limit(chave: str):
    with _conectar_sqlite(transacao_escrita=True) as conn:
        conn.execute("DELETE FROM rate_limits WHERE chave = ?", (str(chave),))


def limpar_rate_limits_prefixo(prefixo: str = None):
    with _conectar_sqlite(transacao_escrita=True) as conn:
        if prefixo:
            conn.execute("DELETE FROM rate_limits WHERE chave LIKE ?", (f"{prefixo}%",))
        else:
            conn.execute("DELETE FROM rate_limits")
