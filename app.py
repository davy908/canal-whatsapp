"""Serviço da VPS: recebe o aviso do Evolution, guarda o mínimo, e envia para o dono, o Instinct, os contatos da lista ou qualquer número, sempre a pedido do dono.

Três credenciais, três portas: o Evolution só escreve em /webhook, o Claude lê e pede envios em
/api, e só o dono desconecta ou apaga, em /painel. O Claude escolhe o destino pelo nome (o nome do
dono, "instinct" ou um nome de CANAL_CONTATOS); o número vem da configuração, então nenhum texto consegue mandar mensagem para outra
pessoa. Conteúdo de mensagem recebida nunca decide nada aqui e nunca aparece em log. Sem limite de
tentativas de senha porque as chaves têm 32+ caracteres aleatórios: adivinhar não é viável.

Várias pessoas (config.carregar_servico): cada uma tem o próprio `Canal`, com instância, banco e
credenciais próprias. A credencial apresentada escolhe o canal, e nada daqui cruza de um canal para outro.

Convites (CANAL_ADMIN_CHAVE_HASH): o administrador gera um link de uso único por pessoa; o instalador
resgata o link e recebe a chave daquela pessoa. Sem a variável, nenhuma rota de convite existe.
"""
import base64
import binascii
import hmac
import json
import logging
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from config import Config, ConfigConvites, carregar_servico, resumo_do_segredo
from convites import ConviteRecusado, Convites
from evolution import ChaveGeralRecusada, Evolution, EvolutionFora
from loja import ENVIADA, FALHOU, Loja
from mensagem import (
    ORIGEM_CLAUDE,
    ORIGEM_DAVY,
    TAMANHO_MAXIMO_TEXTO,
    MensagemRecebida,
    _so_digitos,
    extrair_recebida,
    limpar_texto,
    numeros_iguais,
)
from painel_html import PAGINA_PAINEL

log = logging.getLogger("canal-whatsapp")

TAMANHO_MAXIMO_AVISO = 1_000_000
TAMANHO_MAXIMO_PEDIDO = 32_000
LIMITE_PADRAO = 20
LIMITE_MAXIMO = 50
INTERVALO_FILA_SEGUNDOS = 15
INTERVALO_LIMPEZA_SEGUNDOS = 3600
ATRASO_MAXIMO_SEGUNDOS = 86400  # desconectado por mais de um dia: o aviso agendado vira "falhou"
AGENDAMENTO_MAXIMO_SEGUNDOS = 366 * 86400


_NUMERO_SOLTO = re.compile(r"\+?\d{12,15}")  # DDI + DDD + número, só dígitos (com + opcional)
_PEDIDO = re.compile(r"\s*claude\b", re.IGNORECASE)  # o resto da conversa "Você" é anotação, não pedido


class PedidoInvalido(ValueError):
    """Pedido de envio fora do combinado. A mensagem é curta e segura para devolver."""


class _CabecalhosDeSeguranca(BaseHTTPMiddleware):
    async def dispatch(self, pedido: Request, seguinte) -> Response:
        resposta = await seguinte(pedido)
        resposta.headers["Cache-Control"] = "no-store"
        resposta.headers["X-Content-Type-Options"] = "nosniff"
        resposta.headers["Referrer-Policy"] = "no-referrer"
        return resposta


def _segredo_confere(apresentado: str, esperado: str) -> bool:
    return hmac.compare_digest(apresentado.encode(), esperado.encode())


def _bearer(pedido: Request) -> str | None:
    cabecalho = pedido.headers.get("authorization", "")
    return cabecalho[len("Bearer "):] if cabecalho.startswith("Bearer ") else None


def _senha_basic(pedido: Request) -> str | None:
    cabecalho = pedido.headers.get("authorization", "")
    if not cabecalho.startswith("Basic "):
        return None
    try:
        decodificado = base64.b64decode(cabecalho[len("Basic "):], validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
    return decodificado.partition(":")[2]


def _erro(status: int, titulo: str) -> JSONResponse:
    return JSONResponse({"title": titulo, "status": status}, status_code=status, media_type="application/problem+json")


class Canal:
    """As regras do canal de UMA pessoa, sem HTTP: quem pode ser guardado e o que cada estado significa."""

    def __init__(self, config: Config, evolution: Evolution, loja: Loja, relogio=time.time):
        self._config = config
        self._evolution = evolution
        self._loja = loja
        self._relogio = relogio
        self._ja_preparou = False
        self._segredo_webhook: str | None = None
        self._trava_envio = threading.Lock()  # a fila roda numa thread e no pedido de envio imediato

    @property
    def config(self) -> Config:
        return self._config

    def agora(self) -> int:
        return int(self._relogio())

    def segredo_webhook(self) -> str:
        if self._segredo_webhook is None:
            self._segredo_webhook = self._loja.segredo_webhook()
        return self._segredo_webhook

    def _origem_para_fora(self, origem: str) -> str:
        """No banco o que o dono digita é sempre 'davy'; para fora sai o nome do dono deste canal."""
        return self._config.nome if origem == ORIGEM_DAVY else origem

    def _estado_e_numero(self) -> tuple[str, str | None]:
        """A checagem do número desconecta quem não é o esperado: é a trava, por isso mora na leitura."""
        try:
            estado = self._evolution.estado()
            if estado is None:
                return "instancia_nao_criada", None
            if estado == "connecting":
                return "aguardando_qr", None
            if estado != "open":
                return "desconectado", None
            dono = self._evolution.numero_conectado()
            if dono is None:
                return "conferindo_numero", None
            if not numeros_iguais(dono, self._config.numero_esperado):
                self._desconectar_numero_errado()
                return "numero_errado_desconectado", None
            return "conectado", _so_digitos(dono)[-4:]
        except ChaveGeralRecusada:
            log.error("chave_geral_recusada pessoa=%s", self._config.nome)
            return "chave_geral_recusada", None
        except EvolutionFora:
            log.warning("evolution_indisponivel pessoa=%s", self._config.nome)
            return "evolution_indisponivel_ou_chave_errada", None

    def situacao(self) -> dict:
        estado, numero_final = self._estado_e_numero()
        return {
            "pessoa": self._config.nome,
            "instancia": self._config.instancia,
            "estado": estado,
            "numero_final": numero_final,
            "dias_guarda": self._config.dias_guarda,
            **self._loja.resumo(self.agora()),
        }

    def qr(self) -> dict:
        estado, _ = self._estado_e_numero()
        if estado not in ("desconectado", "aguardando_qr"):
            return {"estado": estado, "qr": None}
        try:
            if not self._ja_preparou:
                self._evolution.preparar(self._config.url_webhook, self.segredo_webhook())
                self._ja_preparou = True
            return {"estado": "aguardando_qr", "qr": self._evolution.pedir_qr()}
        except ChaveGeralRecusada:
            log.error("chave_geral_recusada pessoa=%s", self._config.nome)
            return {"estado": "chave_geral_recusada", "qr": None}
        except EvolutionFora:
            log.warning("evolution_indisponivel pessoa=%s", self._config.nome)
            return {"estado": "evolution_indisponivel_ou_chave_errada", "qr": None}

    def receber_aviso(self, aviso: dict) -> None:
        if aviso.get("instance") != self._config.instancia:
            return
        dono = aviso.get("sender")
        if not isinstance(dono, str) or not _so_digitos(dono):
            return  # sem saber de quem é a conexão, não guarda
        if not numeros_iguais(dono, self._config.numero_esperado):
            self._desconectar_numero_errado()
            return
        mensagem = extrair_recebida(
            aviso,
            self.agora(),
            numero_do_davy=self._config.numero_esperado,
            conversas_do_davy=tuple(numero for numero in self._config.destinos().values() if numero),
            instancia=self._config.instancia,
            nome_do_dono=self._config.nome.capitalize(),
        )
        if mensagem is not None:
            self._loja.guardar(mensagem)

    def _desconectar_numero_errado(self) -> None:
        log.error("numero_nao_esperado_desconectando pessoa=%s", self._config.nome)
        try:
            self._evolution.desconectar()
        except EvolutionFora:
            log.warning("evolution_indisponivel pessoa=%s", self._config.nome)

    def mensagens(self, limite: int, antes_de: int | None) -> dict:
        pagina, proxima = self._loja.listar(self.agora(), limite, antes_de)
        return {
            "mensagens": [
                {
                    "id": linha["seq"],
                    "recebida_em": datetime.fromtimestamp(linha["recebida_em"], timezone.utc).isoformat(),
                    "remetente": linha["remetente"],
                    "tipo": linha["tipo"],
                    "nome_informado": linha["nome_informado"],
                    "texto": linha["texto"],
                    "origem": self._origem_para_fora(linha["origem"]),
                    "conversa": linha["conversa"],
                }
                for linha in pagina
            ],
            "proxima_pagina": proxima,
        }

    # --- pedidos ---

    def pegar_pedidos(self) -> dict:
        """O que acorda o canal. Do dono: só na conversa dele com ele mesmo e começando com "Claude".
        Dos contatos de CANAL_CONTATOS_WEBHOOK: toda mensagem, com `de` = nome e `comando` = começa com
        "Claude". Qualquer outra pessoa só fica guardada para leitura."""
        pedidos = []
        for linha in self._loja.pegar_depois_do_cursor():
            de = self._quem_acorda_o_canal(linha)
            if de is None:
                continue
            pedidos.append(
                {
                    "id": linha["seq"],
                    "recebida_em": datetime.fromtimestamp(linha["recebida_em"], timezone.utc).isoformat(),
                    "tipo": linha["tipo"],
                    "texto": linha["texto"],
                    "de": de,
                    "comando": bool(_PEDIDO.match(linha["texto"])),
                }
            )
        if pedidos:
            log.info("pedidos_entregues pessoa=%s quantidade=%s", self._config.nome, len(pedidos))
        return {"pedidos": pedidos}

    def _quem_acorda_o_canal(self, linha: dict) -> str | None:
        if linha["origem"] == ORIGEM_DAVY:
            conversa_voce = numeros_iguais(linha["conversa"], self._config.numero_esperado)
            return self._config.nome if conversa_voce and _PEDIDO.match(linha["texto"]) else None
        for nome, numero in self._config.numeros_webhook().items():
            if numeros_iguais(linha["conversa"], numero):
                return nome
        return None

    def responder_contato(self, para: object, texto: object) -> dict:
        """Envio que o canal faz sozinho: só para os nomes de CANAL_CONTATOS_WEBHOOK, nunca para o resto
        da lista de contatos (esses continuam só por pedido do dono, em /api/enviar)."""
        liberados = self._config.contatos_webhook
        if not isinstance(para, str) or para not in liberados:
            raise PedidoInvalido("para precisa ser um destes: " + (", ".join(liberados) or "nenhum (CANAL_CONTATOS_WEBHOOK vazio)"))
        return self.enviar(para, texto, None)

    # --- envio ---

    def enviar(self, para: object, texto: object, enviar_em: object) -> dict:
        """Agenda o envio; sem hora (ou hora já passada), envia agora e devolve o resultado."""
        destinos = self._config.destinos_de_envio()
        if isinstance(para, str) and _NUMERO_SOLTO.fullmatch(para.strip()):
            # Número solto (pedido do Davy, 2026-12): o Claude pode enviar a qualquer um quando o dono manda.
            digitos = _so_digitos(para)
            para = next((nome for nome, numero in destinos.items() if numero and numeros_iguais(numero, digitos)), "+" + digitos)
        elif not isinstance(para, str) or not destinos.get(para):
            raise PedidoInvalido("para precisa ser um nome da lista (" + ", ".join(sorted(nome for nome, numero in destinos.items() if numero)) + ") ou um número com DDI e DDD")
        limpo = limpar_texto(texto, TAMANHO_MAXIMO_TEXTO)
        if not limpo or not isinstance(texto, str) or len(texto.strip()) > TAMANHO_MAXIMO_TEXTO:
            raise PedidoInvalido(f"texto vazio ou com mais de {TAMANHO_MAXIMO_TEXTO} caracteres")
        if para == self._config.nome and _PEDIDO.match(limpo):
            limpo = "🤖 " + limpo  # resposta do Claude nunca pode parecer um pedido novo do dono
        agora = self.agora()
        if enviar_em is None:
            quando = agora
        elif isinstance(enviar_em, int) and not isinstance(enviar_em, bool):
            quando = enviar_em
        else:
            raise PedidoInvalido("enviar_em precisa ser a hora UNIX em segundos")
        if quando < agora - 60 or quando > agora + AGENDAMENTO_MAXIMO_SEGUNDOS:
            raise PedidoInvalido("enviar_em no passado ou mais de um ano à frente")
        id_agendada = self._loja.agendar(para, limpo, max(quando, agora), agora)
        if quando <= agora:
            self.processar_fila()
        return _agendada_para_fora(self._loja.agendada(id_agendada))

    def processar_fila(self) -> None:
        with self._trava_envio:
            agora = self.agora()
            if not self._loja.ha_vencida(agora):
                return  # sem nada para enviar, não incomoda o Evolution
            estado, _ = self._estado_e_numero()  # nunca envia de um número que não seja o do dono
            if estado != "conectado":
                if self._loja.desistir_das_atrasadas(agora - ATRASO_MAXIMO_SEGUNDOS, agora):
                    log.warning("envios_atrasados_desistidos pessoa=%s", self._config.nome)
                return
            destinos = self._config.destinos_de_envio()
            for item in self._loja.pegar_para_enviar(agora):
                numero = item["para"][1:] if item["para"].startswith("+") else destinos.get(item["para"])
                try:
                    if not numero:
                        raise EvolutionFora("destino sem número")
                    id_mensagem = self._evolution.enviar_texto(numero, item["texto"])
                except EvolutionFora:
                    log.warning("envio_falhou pessoa=%s id=%s", self._config.nome, item["id"])
                    self._loja.marcar(item["id"], FALHOU, agora)
                    continue
                self._loja.marcar(item["id"], ENVIADA, agora)
                self._loja.guardar_enviada(
                    MensagemRecebida(
                        id_evolution=(id_mensagem or f"canal-{item['id']}")[:128],
                        recebida_em=agora,
                        remetente="+" + self._config.numero_esperado,
                        nome_informado="Claude",
                        tipo="texto",
                        texto=item["texto"],
                        origem=ORIGEM_CLAUDE,
                        conversa="+" + numero,
                    )
                )
                nome_no_log = "numero" if item["para"].startswith("+") else item["para"]  # número nunca vai para log
                log.info("envio_feito pessoa=%s id=%s para=%s", self._config.nome, item["id"], nome_no_log)

    def agendadas(self) -> dict:
        return {"agendadas": [_agendada_para_fora(linha) for linha in self._loja.listar_agendadas()]}

    def cancelar(self, id_agendada: object) -> dict:
        if not isinstance(id_agendada, int) or isinstance(id_agendada, bool):
            raise PedidoInvalido("id precisa ser um número")
        return {"cancelada": self._loja.cancelar(id_agendada, self.agora())}

    def desconectar(self) -> bool:
        try:
            self._evolution.desconectar()
            return True
        except EvolutionFora:
            log.warning("evolution_indisponivel pessoa=%s", self._config.nome)
            return False

    def apagar_mensagens(self) -> int:
        return self._loja.apagar_tudo()

    def apagar_vencidas(self) -> int:
        return self._loja.apagar_vencidas(self.agora())


def _agendada_para_fora(linha: dict | None) -> dict:
    if linha is None:
        return {}
    return {
        "id": linha["id"],
        "para": linha["para"],
        "texto": linha["texto"],
        "enviar_em": datetime.fromtimestamp(linha["enviar_em"], timezone.utc).isoformat(),
        "estado": linha["estado"],
    }


async def _ler_json(pedido: Request) -> dict:
    corpo = bytearray()
    async for pedaco in pedido.stream():
        corpo.extend(pedaco)
        if len(corpo) > TAMANHO_MAXIMO_PEDIDO:
            raise PedidoInvalido("pedido grande demais")
    try:
        dados = json.loads(corpo)
    except ValueError:
        raise PedidoInvalido("pedido não é JSON") from None
    if not isinstance(dados, dict):
        raise PedidoInvalido("pedido não é um objeto JSON")
    return dados


def _inteiro(pedido: Request, nome: str, minimo: int, maximo: int, padrao: int | None) -> int | None:
    bruto = pedido.query_params.get(nome)
    if bruto is None:
        return padrao
    if not bruto.isascii() or not bruto.isdigit():
        raise ValueError(nome)
    valor = int(bruto)
    if not minimo <= valor <= maximo:
        raise ValueError(nome)
    return valor


def _mesma_origem(pedido: Request) -> bool:
    """A senha do painel vai sozinha em todo pedido do navegador: outro site não pode apertar os botões."""
    origem = pedido.headers.get("origin")
    return bool(origem) and urlsplit(origem).netloc == pedido.headers.get("host")


def _canal_que_confere(canais: list[Canal], apresentado: str | None, esperados) -> Canal | None:
    """O canal cuja credencial confere com a apresentada. Compara com todos, sem parar no primeiro.
    `esperados(canal)` devolve as credenciais aceitas daquele canal; vazia nunca confere (pessoa sem chave)."""
    if apresentado is None:
        return None
    achado = None
    for canal in canais:
        for esperado in esperados(canal):
            if esperado and _segredo_confere(apresentado, esperado):
                achado = canal
    return achado


def _quando(instante: int) -> str:
    return datetime.fromtimestamp(instante, timezone.utc).isoformat()


def _instrucoes_do_convite(link: str) -> str:
    return (
        "Convite do canal de WhatsApp.\n\n"
        "Para instalar, cole no PowerShell:\n\n"
        "& ([scriptblock]::Create((irm https://raw.githubusercontent.com/davy908/canal-whatsapp-equipe/main/instalar.ps1))) -Convite "
        + link
        + "\n\nO convite vale uma vez só. Não mande este link para outra pessoa.\n"
    )


_MOTIVO_DA_RECUSA = {
    "convite_desconhecido": "Este convite não existe.",
    "convite_usado": "Este convite já foi usado.",
    "convite_vencido": "Este convite venceu ou foi trocado por um mais novo.",
}


def criar_app(config: Config, evolution: Evolution, relogio=time.time) -> Starlette:
    """Uma pessoa só: o modo de sempre."""
    return criar_app_de_varias([(config, evolution)], relogio)


def criar_app_de_varias(
    pessoas: list[tuple[Config, Evolution]], relogio=time.time, convites: ConfigConvites | None = None
) -> Starlette:
    canais = [Canal(config, evolution, Loja(config.caminho_banco, config.dias_guarda), relogio) for config, evolution in pessoas]
    nomes = tuple(canal.config.nome for canal in canais)
    banco_convites = Convites(convites.caminho_banco) if convites is not None else None

    def pela_chave(pedido: Request) -> Canal | None:
        apresentado = _bearer(pedido)
        resumo = resumo_do_segredo(apresentado) if apresentado is not None else None
        if resumo is None:
            return None
        do_convite = banco_convites.resumos_das_chaves() if banco_convites is not None else {}
        return _canal_que_confere(
            canais, resumo, lambda canal: (canal.config.resumo_da_chave(), do_convite.get(canal.config.nome, ""))
        )

    def pela_senha(pedido: Request) -> Canal | None:
        apresentada = _senha_basic(pedido)
        resumo = resumo_do_segredo(apresentada) if apresentada is not None else None
        return _canal_que_confere(canais, resumo, lambda canal: (canal.config.resumo_da_senha(),))

    def pelo_segredo_do_webhook(pedido: Request) -> Canal | None:
        return _canal_que_confere(canais, _bearer(pedido), lambda canal: (canal.segredo_webhook(),))

    def e_o_admin(pedido: Request) -> bool:
        apresentado = _bearer(pedido)
        return apresentado is not None and _segredo_confere(resumo_do_segredo(apresentado), convites.hash_admin)

    def agora() -> int:
        return int(relogio())

    def saude(_: Request) -> Response:
        return JSONResponse({"ok": True})

    async def webhook(pedido: Request) -> Response:
        canal = pelo_segredo_do_webhook(pedido)
        if canal is None:
            return _erro(401, "Não autorizado")
        corpo = bytearray()
        async for pedaco in pedido.stream():  # autentica antes de ler; lê com teto
            corpo.extend(pedaco)
            if len(corpo) > TAMANHO_MAXIMO_AVISO:
                return _erro(413, "Aviso grande demais")
        try:
            aviso = json.loads(corpo)
        except ValueError:
            return _erro(400, "Aviso inválido")
        if not isinstance(aviso, dict):
            return _erro(400, "Aviso inválido")
        await run_in_threadpool(canal.receber_aviso, aviso)  # aviso de outra instância é ignorado lá dentro
        return JSONResponse({"ok": True})

    def _so_leitura(funcao):
        def rota(pedido: Request) -> Response:
            canal = pela_chave(pedido)
            if canal is None:
                return _erro(401, "Não autorizado")
            return funcao(pedido, canal)
        return rota

    def api_status(_: Request, canal: Canal) -> Response:
        return JSONResponse(canal.situacao())

    def api_qr(_: Request, canal: Canal) -> Response:
        return JSONResponse(canal.qr())

    def api_mensagens(pedido: Request, canal: Canal) -> Response:
        try:
            limite = _inteiro(pedido, "limite", 1, LIMITE_MAXIMO, LIMITE_PADRAO)
            antes_de = _inteiro(pedido, "antes_de", 1, 2**62, None)
        except ValueError:
            return _erro(422, "Parâmetro inválido")
        return JSONResponse(canal.mensagens(limite, antes_de))

    def _pedido_json(funcao, quem_pede):
        """Rota POST com corpo JSON: acha o canal de quem pede antes de ler o corpo, e responde 422 se fora do combinado."""
        async def rota(pedido: Request) -> Response:
            canal = quem_pede(pedido)
            if canal is None:
                return _erro(401, "Não autorizado")
            try:
                dados = await _ler_json(pedido)
                return JSONResponse(await run_in_threadpool(funcao, dados, canal))
            except PedidoInvalido as erro:
                return _erro(422, str(erro))
        return rota

    def _do_claude(funcao):
        return _pedido_json(funcao, pela_chave)

    def _do_dono(funcao):
        return _pedido_json(funcao, lambda pedido: pela_senha(pedido) if _mesma_origem(pedido) else None)

    def enviar(dados: dict, canal: Canal) -> dict:
        return canal.enviar(dados.get("para"), dados.get("texto"), dados.get("enviar_em"))

    def cancelar(dados: dict, canal: Canal) -> dict:
        return canal.cancelar(dados.get("id"))

    def responder(dados: dict, canal: Canal) -> dict:
        return canal.responder_contato(dados.get("para"), dados.get("texto"))

    def agendadas(_: Request, canal: Canal) -> Response:
        return JSONResponse(canal.agendadas())

    def pegar_pedidos(_: Request, canal: Canal) -> Response:
        return JSONResponse(canal.pegar_pedidos())

    def _so_dono(funcao):
        def rota(pedido: Request) -> Response:
            canal = pela_senha(pedido)
            if canal is None:
                return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Canal WhatsApp", charset="UTF-8"'})
            return funcao(pedido, canal)
        return rota

    def _botao_do_dono(acao):
        def rota(pedido: Request, canal: Canal) -> Response:
            if not _mesma_origem(pedido):
                return _erro(403, "Origem recusada")
            acao(canal)
            return RedirectResponse("/painel", status_code=303)
        return _so_dono(rota)

    def painel(_: Request, __: Canal) -> Response:
        nonce = secrets.token_urlsafe(16)
        politica = (
            f"default-src 'none'; img-src data:; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        )
        return HTMLResponse(PAGINA_PAINEL.replace("__NONCE__", nonce), headers={"Content-Security-Policy": politica})

    def painel_situacao(_: Request, canal: Canal) -> Response:
        return JSONResponse(canal.situacao())

    def painel_qr(_: Request, canal: Canal) -> Response:
        return JSONResponse(canal.qr())

    # --- convites (só existem com CANAL_ADMIN_CHAVE_HASH) ---

    async def criar_convite(pedido: Request) -> Response:
        if not e_o_admin(pedido):
            return _erro(401, "Não autorizado")
        try:
            dados = await _ler_json(pedido)
        except PedidoInvalido as erro:
            return _erro(422, str(erro))
        pessoa = dados.get("pessoa")
        if not isinstance(pessoa, str) or pessoa not in nomes:
            return _erro(422, "pessoa precisa ser uma destas: " + ", ".join(nomes))
        token, expira_em = await run_in_threadpool(banco_convites.criar, pessoa, agora())
        log.info("convite_criado pessoa=%s", pessoa)
        return JSONResponse(
            {"pessoa": pessoa, "link": f"{convites.url_publica}/convite/{token}", "expira_em": _quando(expira_em)},
            status_code=201,
        )

    def ver_convite(pedido: Request) -> Response:
        token = pedido.path_params["token"]
        try:
            banco_convites.consultar(token, agora(), nomes)
        except ConviteRecusado as recusa:
            texto = _MOTIVO_DA_RECUSA[recusa.codigo] + " Peça um convite novo para quem administra o canal.\n"
            return PlainTextResponse(texto, status_code=404 if recusa.codigo == "convite_desconhecido" else 410)
        return PlainTextResponse(_instrucoes_do_convite(f"{convites.url_publica}/convite/{token}"))

    async def resgatar_convite(pedido: Request) -> Response:
        try:
            dados = await _ler_json(pedido)
        except PedidoInvalido as erro:
            return _erro(422, str(erro))
        token = dados.get("convite")
        if not isinstance(token, str) or not token or len(token) > 256:
            return JSONResponse({"erro": "convite_desconhecido"}, status_code=404)
        try:
            pessoa, chave = await run_in_threadpool(banco_convites.resgatar, token, agora(), nomes)
        except ConviteRecusado as recusa:
            log.info("convite_recusado motivo=%s", recusa.codigo)
            return JSONResponse({"erro": recusa.codigo}, status_code=404 if recusa.codigo == "convite_desconhecido" else 410)
        log.info("convite_resgatado pessoa=%s", pessoa)
        return JSONResponse({"pessoa": pessoa, "chave": chave, "url": convites.url_publica})

    def revogar_chave(pedido: Request) -> Response:
        if not e_o_admin(pedido):
            return _erro(401, "Não autorizado")
        pessoa = pedido.path_params["pessoa"]
        if pessoa not in nomes:
            return _erro(404, "Pessoa fora da lista")
        revogada = banco_convites.revogar(pessoa, agora())
        log.info("chave_revogada pessoa=%s havia_chave=%s", pessoa, revogada)
        return JSONResponse({"pessoa": pessoa, "revogada": revogada})

    rotas_de_convite = (
        [
            Route("/api/convites", criar_convite, methods=["POST"]),
            Route("/api/convites/resgatar", resgatar_convite, methods=["POST"]),
            Route("/convite/{token}", ver_convite),
            Route("/api/chaves/{pessoa}", revogar_chave, methods=["DELETE"]),
        ]
        if banco_convites is not None
        else []
    )

    @asynccontextmanager
    async def ciclo_de_vida(_: Starlette):
        parar = threading.Event()

        def trabalhar_de_tempos_em_tempos() -> None:
            ultima_limpeza = 0.0
            while True:
                limpar = time.monotonic() - ultima_limpeza >= INTERVALO_LIMPEZA_SEGUNDOS
                if limpar:
                    ultima_limpeza = time.monotonic()
                for canal in canais:  # erro no canal de uma pessoa não para o das outras
                    try:
                        canal.processar_fila()
                    except Exception as erro:  # a fila tenta de novo na próxima volta
                        log.error("fila_falhou pessoa=%s %s", canal.config.nome, type(erro).__name__)
                    if limpar:
                        try:
                            canal.apagar_vencidas()
                        except Exception as erro:  # a limpeza tenta de novo; a listagem já esconde o vencido
                            log.error("limpeza_falhou pessoa=%s %s", canal.config.nome, type(erro).__name__)
                if parar.wait(INTERVALO_FILA_SEGUNDOS):
                    return

        threading.Thread(target=trabalhar_de_tempos_em_tempos, daemon=True).start()
        yield
        parar.set()

    aplicacao = Starlette(
        middleware=[Middleware(_CabecalhosDeSeguranca)],
        routes=[
            Route("/saude", saude),
            Route("/webhook/evolution", webhook, methods=["POST"]),
            Route("/api/status", _so_leitura(api_status)),
            Route("/api/qr", _so_leitura(api_qr)),
            Route("/api/mensagens", _so_leitura(api_mensagens)),
            Route("/api/agendadas", _so_leitura(agendadas)),
            Route("/api/pedidos/pegar", _so_leitura(pegar_pedidos), methods=["POST"]),
            Route("/api/enviar", _do_claude(enviar), methods=["POST"]),
            Route("/api/cancelar", _do_claude(cancelar), methods=["POST"]),
            Route("/api/responder", _do_claude(responder), methods=["POST"]),
            Route("/painel", _so_dono(painel)),
            Route("/painel/situacao", _so_dono(painel_situacao)),
            Route("/painel/qr", _so_dono(painel_qr)),
            Route("/painel/agendadas", _so_dono(agendadas)),
            Route("/painel/cancelar", _do_dono(cancelar), methods=["POST"]),
            Route("/painel/desconectar", _botao_do_dono(lambda canal: canal.desconectar()), methods=["POST"]),
            Route("/painel/apagar", _botao_do_dono(lambda canal: canal.apagar_mensagens()), methods=["POST"]),
            *rotas_de_convite,
        ],
        lifespan=ciclo_de_vida,
    )
    aplicacao.state.canal = canais[0]  # para os testes rodarem a fila sem esperar a thread
    aplicacao.state.canais = canais
    return aplicacao


def fabrica() -> Starlette:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # cada chamada ao Evolution não precisa de registro
    pessoas, convites = carregar_servico()
    return criar_app_de_varias(
        [(config, Evolution(config.evolution_url, config.evolution_token, instancia=config.instancia)) for config in pessoas],
        convites=convites,
    )
