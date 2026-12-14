import hmac
import os
import sqlite3
import sys

from dotenv import load_dotenv

from telemetria import logger

load_dotenv()

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SQLITE_PATH = os.getenv("SQLITE_PATH", os.path.join(_BASE_DIR, "data", "unbot.db"))

TABELAS_RESET = ("tasks", "pedidos", "cupons", "saldos")


def limpar_tabela(conn: sqlite3.Connection, tabela: str) -> int:
    """Apaga todos os registros de uma tabela do SQLite e retorna o total removido."""
    if tabela not in TABELAS_RESET:
        raise ValueError(f"Tabela inválida: {tabela!r}")

    cur = conn.execute(f"DELETE FROM {tabela}")
    return cur.rowcount


def resetar_tabelas_sqlite(db_path: str, tabelas=TABELAS_RESET) -> dict:
    """Limpa as tabelas informadas no SQLite e compacta o arquivo com VACUUM."""
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Banco SQLite não encontrado em {db_path}")

    removidos = {}
    conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        for tabela in tabelas:
            removidos[tabela] = limpar_tabela(conn, tabela)
        conn.execute("COMMIT")
        try:
            conn.execute("VACUUM")
        except sqlite3.OperationalError as err_vacuum:
            logger.warning(
                "Reset semestral concluído, mas VACUUM não pôde obter lock exclusivo agora: %s",
                err_vacuum,
                extra={"componente": "sqlite"},
            )
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    return removidos


def main():
    print(f"\nBanco SQLite alvo: {SQLITE_PATH}")
    if not os.path.exists(SQLITE_PATH):
        print(f"❌ Banco SQLite não encontrado em '{SQLITE_PATH}'.")
        sys.exit(1)

    print("\n🚨 ATENÇÃO: Este script irá apagar permanentemente os dados semestrais do SQLite. 🚨")
    print("Os dados cadastrais permanentes de 'alunos' no Firestore NÃO serão alterados.")
    confirmacao = input("Digite 'sim' para confirmar o reset semestral: ")
    if confirmacao.lower() != 'sim':
        print("\nOperação cancelada pelo usuário.")
        return

    senha_correta = os.getenv("RESET_PASSWORD") or os.getenv("ADMIN_PASSWORD") or ""
    if not senha_correta:
        print("❌ Defina ADMIN_PASSWORD (ou RESET_PASSWORD) no arquivo .env para executar o reset.")
        sys.exit(1)

    senha = input("Por favor, insira a senha de administrador para continuar: ")
    if not hmac.compare_digest(senha.encode("utf-8"), senha_correta.encode("utf-8")):
        print("❌ Senha incorreta. Operação cancelada.")
        sys.exit(1)

    logger.warning("Iniciando reset de dados semestrais no SQLite (%s)", SQLITE_PATH)

    tabelas_escolhidas = []
    for tabela in TABELAS_RESET:
        aceite = input(f"Deseja apagar TODOS os registros da tabela '{tabela}'? Digite 'sim' para confirmar: ")
        if aceite.lower() == 'sim':
            tabelas_escolhidas.append(tabela)
        else:
            print(f"Operação cancelada para a tabela '{tabela}'.")

    if not tabelas_escolhidas:
        print("\nNenhuma tabela selecionada. Nada foi alterado.")
        return

    removidos = resetar_tabelas_sqlite(SQLITE_PATH, tabelas_escolhidas)
    for tabela, total in removidos.items():
        if total > 0:
            print(f"✅ Total de {total} registro(s) apagado(s) da tabela '{tabela}'.")
        else:
            print(f"ℹ️ A tabela '{tabela}' já estava vazia.")

    print("\n✅ Processo concluído (saldos e indicações serão recriados automaticamente no próximo acesso).")


if __name__ == "__main__":
    main()
