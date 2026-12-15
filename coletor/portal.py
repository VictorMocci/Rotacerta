"""Cliente HTTP do portal RotaCerta.

Cuida de: login, renovação do token, ritmo (~1 req/s), limite do portal
(x-ratelimit-* e Retry-After), retry em falhas temporárias e checagem do
content-type antes de ler JSON.
"""

import logging
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

import httpx

log = logging.getLogger("portal")

X_RC_CLIENT = "portal-web/3.4.1"   # sem esse cabeçalho o portal responde 400
INTERVALO_MIN = 1.1                # segundos mínimos entre duas requisições
ESPERAS_RETRY = [2, 4, 8, 16, 30]  # espera crescente em 500/503/timeout
ESPERA_MANUTENCAO = 60             # 503 em HTML = portal em manutenção
MAX_429 = 5                        # quantos 429 seguidos aceitamos esperar
SALDO_MINIMO = 2                   # abaixo disso, espera o reset da janela


class PortalErro(Exception):
    """Falha que o coletor não deve tentar resolver sozinho."""

    def __init__(self, status, erro, mensagem):
        super().__init__(f"{status} {erro}: {mensagem}")
        self.status = status
        self.erro = erro
        self.mensagem = mensagem


class Portal:
    def __init__(self, url_base, login, senha, timeout=30):
        self._login = login.strip()
        self._senha = senha
        self._token = None
        self._ultima = 0.0      # quando saiu a última requisição (relógio monotônico)
        self._pausa_ate = 0.0   # se o saldo do limite acabou, esperar até aqui
        # O Client guarda sozinho o cookie HttpOnly que o /auth/renovar usa.
        self._http = httpx.Client(
            base_url=url_base.rstrip("/"),
            headers={"X-RC-Client": X_RC_CLIENT, "Accept": "application/json"},
            timeout=timeout,
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._http.close()

    # ---------------------------------------------------------------- público

    def login(self):
        """Faz login. Qualquer recusa do portal para o coletor (sem repetir)."""
        log.info("login no portal")
        resp = self._enviar(
            "POST", "/auth/sessao",
            json={"login": self._login, "senha": self._senha},
            com_token=False, repetir_429=False,
        )
        if resp.status_code != 200:
            erro, mensagem = self._ler_erro(resp)
            # credenciais_invalidas, limite_excedido, acesso_expirado, conta_nao_ativada...
            raise PortalErro(resp.status_code, erro, mensagem)
        token = self._json(resp).get("access_token")
        if not token:
            raise PortalErro(resp.status_code, "sem_token", "login sem access_token")
        self._token = token

    def get(self, caminho, params=None):
        """GET autenticado. Devolve o JSON já lido."""
        if self._token is None:
            self.login()

        resp = self._enviar("GET", caminho, params=params)

        if resp.status_code == 401:
            erro, _ = self._ler_erro(resp)
            # 1) token vencido: renova uma vez e repete
            if erro == "token_expirado" and self._renovar():
                resp = self._enviar("GET", caminho, params=params)
            # 2) ainda 401 (ou outro motivo): um login novo e repete
            if resp.status_code == 401:
                log.warning("401 (%s): fazendo login de novo", erro)
                self.login()
                resp = self._enviar("GET", caminho, params=params)
            # 3) 401 depois de login novo: desiste (nada de login em laço)
            if resp.status_code == 401:
                erro, mensagem = self._ler_erro(resp)
                raise PortalErro(401, erro, mensagem)

        if resp.status_code >= 400:
            erro, mensagem = self._ler_erro(resp)
            raise PortalErro(resp.status_code, erro, mensagem)
        return self._json(resp)

    # ---------------------------------------------------------------- sessão

    def _renovar(self):
        """Pede token novo usando o cookie. Devolve True se deu certo."""
        log.info("renovando token")
        resp = self._enviar("POST", "/auth/renovar", com_token=False, repetir_429=False)
        if resp.status_code == 200:
            try:
                token = self._json(resp).get("access_token")
            except PortalErro:
                token = None
            if token:
                self._token = token
                return True
        log.warning("renovação falhou (status %s)", resp.status_code)
        return False

    # ---------------------------------------------------------------- envio

    def _enviar(self, metodo, caminho, *, com_token=True, repetir_429=True, **kwargs):
        """Manda uma requisição respeitando ritmo, limite e retry.

        Devolve a resposta final (2xx, 401, 4xx...). Só levanta erro quando
        as tentativas em falhas temporárias acabam.
        """
        falhas = 0
        vezes_429 = 0
        while True:
            self._esperar_ritmo()
            headers = {}
            if com_token and self._token:
                headers["Authorization"] = f"Bearer {self._token}"

            inicio = time.monotonic()
            try:
                resp = self._http.request(metodo, caminho, headers=headers, **kwargs)
            except httpx.TransportError as e:  # timeout, conexão recusada/caída
                self._ultima = time.monotonic()
                motivo, espera_extra = type(e).__name__, None
            else:
                self._ultima = time.monotonic()
                ms = (self._ultima - inicio) * 1000
                # sucesso só aparece com log em DEBUG; o resto aparece sempre
                nivel = logging.DEBUG if resp.status_code < 300 else logging.INFO
                log.log(nivel, "%s %s %s -> %s (%.0f ms)", metodo, caminho,
                        kwargs.get("params") or "", resp.status_code, ms)
                self._ler_limite(resp)

                if resp.status_code == 429:
                    if not repetir_429:
                        return resp
                    vezes_429 += 1
                    if vezes_429 > MAX_429:
                        raise PortalErro(429, "limite", "429 repetido; parando para não insistir")
                    espera = self._espera_429(resp)
                    log.warning("429: o portal pediu para esperar; esperando %.0f s", espera)
                    time.sleep(espera)
                    continue

                if resp.status_code not in (500, 502, 503, 504):
                    return resp

                manutencao = (resp.status_code == 503
                              and "text/html" in resp.headers.get("content-type", ""))
                motivo = "manutenção (503 HTML)" if manutencao else f"status {resp.status_code}"
                espera_extra = ESPERA_MANUTENCAO if manutencao else None

            # chegou aqui = falha temporária
            if falhas >= len(ESPERAS_RETRY):
                raise PortalErro(0, "falha_temporaria",
                                 f"{metodo} {caminho}: {motivo} após {falhas + 1} tentativas")
            espera = espera_extra or ESPERAS_RETRY[falhas]
            falhas += 1
            log.warning("%s %s: %s; tentativa %d em %d s", metodo, caminho, motivo, falhas + 1, espera)
            time.sleep(espera)

    # ---------------------------------------------------------------- ritmo e limite

    def _esperar_ritmo(self):
        agora = time.monotonic()
        espera = max(self._ultima + INTERVALO_MIN - agora, self._pausa_ate - agora)
        if espera > 0:
            time.sleep(espera)

    def _ler_limite(self, resp):
        """Lê x-ratelimit-*; se o saldo está acabando, pausa até o reset."""
        try:
            saldo = int(resp.headers["x-ratelimit-remaining"])
            reset = float(resp.headers.get("x-ratelimit-reset", 1))
        except (KeyError, ValueError):
            return
        if saldo <= SALDO_MINIMO:
            log.info("saldo do limite em %d; pausando %.0f s", saldo, reset)
            self._pausa_ate = time.monotonic() + reset + 0.5

    @staticmethod
    def _espera_429(resp):
        """Retry-After (segundos ou data); senão x-ratelimit-reset; senão 30 s."""
        valor = resp.headers.get("retry-after")
        if valor:
            try:
                return float(valor) + 0.5
            except ValueError:
                try:
                    quando = parsedate_to_datetime(valor)
                    return max((quando - datetime.now(timezone.utc)).total_seconds(), 1) + 0.5
                except (TypeError, ValueError):
                    pass
        try:
            return float(resp.headers["x-ratelimit-reset"]) + 0.5
        except (KeyError, ValueError):
            return 30

    # ---------------------------------------------------------------- leitura

    @staticmethod
    def _json(resp):
        """Só lê JSON se o portal disse que é JSON."""
        tipo = resp.headers.get("content-type", "")
        if "application/json" not in tipo:
            raise PortalErro(resp.status_code, "resposta_nao_json", f"content-type '{tipo}'")
        return resp.json()

    @staticmethod
    def _ler_erro(resp):
        """Tira (erro, mensagem) do corpo; aguenta corpo que não é JSON."""
        if "application/json" in resp.headers.get("content-type", ""):
            try:
                corpo = resp.json()
                if isinstance(corpo, dict):
                    return (corpo.get("erro") or corpo.get("detail") or "erro",
                            corpo.get("mensagem") or str(corpo.get("detail", "")))
            except ValueError:
                pass
        return "erro", f"Erro {resp.status_code}"
