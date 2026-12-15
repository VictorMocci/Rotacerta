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

# Banco: no Docker o host é "db"; rodando no Windows é "localhost".
BANCO = {
    "host": os.environ.get("POSTGRES_HOST", "localhost"),
    "port": int(os.environ.get("POSTGRES_PORTA", "5432")),
    "dbname": obrigatoria("POSTGRES_DB"),
    "user": obrigatoria("POSTGRES_USER"),
    "password": obrigatoria("POSTGRES_PASSWORD"),
}

# Ritmo do ciclo: a cada quantos segundos buscar o que mudou no portal.
INTERVALO_CICLO = int(os.environ.get("INTERVALO_CICLO", "30"))
