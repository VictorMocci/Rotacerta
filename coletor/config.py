import os

from dotenv import load_dotenv

load_dotenv()  # procura o .env subindo as pastas; no Docker, usa as variáveis do ambiente


def obrigatoria(nome):
    valor = os.environ.get(nome)
    if not valor:
        raise SystemExit(f"Falta a variável {nome} no .env")
    return valor


PORTAL_URL = obrigatoria("PORTAL_URL")
PORTAL_LOGIN = obrigatoria("PORTAL_LOGIN")
PORTAL_SENHA = obrigatoria("PORTAL_SENHA")
