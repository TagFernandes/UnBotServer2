"""Onde ficam os arquivos que o servidor grava.

Sem DATA_DIR, tudo fica junto do código, como sempre foi. Com DATA_DIR (contêiner), tudo vai para essa
pasta, que é um volume: o código da imagem pode ser trocado sem perder banco, config.txt, oferta e logs.
SQLITE_PATH e LOG_DIR, quando definidas, continuam valendo sobre as duas opções.

Os caminhos são funções, e não constantes, porque o .env pode ser carregado depois deste import.
"""

import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_ORIGINAL = os.path.join(BASE_DIR, "config.txt")


def pasta_dados():
    """DATA_DIR absoluta, ou None quando os arquivos ficam junto do código."""
    valor = (os.getenv("DATA_DIR") or "").strip()
    return os.path.abspath(valor) if valor else None


def _em_dados(nome, padrao):
    pasta = pasta_dados()
    return os.path.join(pasta, nome) if pasta else os.path.join(BASE_DIR, padrao)


def config():
    return _em_dados("config.txt", "config.txt")


def oferta():
    return _em_dados("oferta.json", "oferta.json")


def sqlite():
    return (os.getenv("SQLITE_PATH") or "").strip() or _em_dados("unbot.db", os.path.join("data", "unbot.db"))


def backups():
    return _em_dados("backups", os.path.join("data", "backups"))


def logs():
    return (os.getenv("LOG_DIR") or "").strip() or _em_dados("logs", "logs")


def _ler(caminho):
    with open(caminho, "r", encoding="utf-8") as arquivo:
        return arquivo.read()


def _chave(linha):
    texto = linha.strip()
    return texto.split("=", 1)[0].strip() if "=" in texto and not texto.startswith("#") else None


def _blocos_por_chave(texto):
    """{chave: comentários acima dela + a própria linha}, na ordem do arquivo."""
    blocos, pendentes = {}, []
    for linha in texto.splitlines():
        chave = _chave(linha)
        if chave:
            blocos[chave] = "\n".join(pendentes + [linha])
            pendentes = []
        elif linha.strip():
            pendentes.append(linha)
        else:
            pendentes = []
    return blocos


def preparar_config():
    """Cria o config.txt de DATA_DIR a partir do original e, depois, só acrescenta as chaves que faltam.

    Valores existentes nunca mudam: são os editados pelo /admin. Retorna as chaves acrescentadas.
    """
    destino = config()
    if pasta_dados() is None or destino == CONFIG_ORIGINAL:
        return []
    original = _ler(CONFIG_ORIGINAL)
    if os.path.exists(destino):
        atual = _ler(destino)
        existentes = {_chave(linha) for linha in atual.splitlines()}
        faltando = {c: bloco for c, bloco in _blocos_por_chave(original).items() if c not in existentes}
        if not faltando:
            return []
        novo = atual.rstrip("\n") + "\n\n" + "\n\n".join(faltando.values()) + "\n"
    else:
        faltando = _blocos_por_chave(original)
        novo = original
    os.makedirs(os.path.dirname(destino), exist_ok=True)
    temporario = f"{destino}.tmp.{os.getpid()}"
    with open(temporario, "w", encoding="utf-8") as arquivo:
        arquivo.write(novo)
    os.replace(temporario, destino)
    return list(faltando)
