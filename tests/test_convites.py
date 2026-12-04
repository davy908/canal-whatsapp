"""Instalação por convite: o administrador gera um link de uso único, o instalador resgata e recebe a chave.

Cada teste tenta um jeito de o link ou a chave servirem mais do que deviam: duas vezes, depois de vencer,
para outra pessoa, sem ser o administrador, ou deixando rastro em banco e log.
"""
import dataclasses
import logging
import sqlite3
import threading

import httpx
import pytest
from starlette.testclient import TestClient

from app import criar_app_de_varias
from config import ConfigConvites, ConfiguracaoInvalida, carregar_servico, resumo_do_segredo
from convites import VALIDADE_SEGUNDOS, ConviteRecusado, Convites
from evolution import Evolution
from test_varias_pessoas import AGORA, Pessoa, ambiente_de_duas_pessoas

URL = "https://canal.exemplo.com"
CHAVE_ADMIN = "Z" * 48
ADMIN = {"Authorization": f"Bearer {CHAVE_ADMIN}"}


class Relogio:
    def __init__(self):
        self.agora = AGORA

    def __call__(self):
        return self.agora


@pytest.fixture
def davy():
    return Pessoa("davy", "canal-ia", "5511988887777", "A")


@pytest.fixture
def danilo():
    return Pessoa("danilo", "canal-danilo", "5521977776666", "B")


@pytest.fixture
def relogio():
    return Relogio()


def _evolution(pessoa):
    return Evolution("http://evolution", pessoa.token, httpx.MockTransport(pessoa.evolution), instancia=pessoa.instancia)


@pytest.fixture
def banco_convites(tmp_path):
    return str(tmp_path / "convites.db")


@pytest.fixture
def cliente(tmp_path, davy, danilo, relogio, banco_convites):
    """O Davy tem chave no Ambiente; o Danilo só tem o que o convite der (nem chave, nem senha de painel)."""
    pessoas = [
        (davy.config(tmp_path), _evolution(davy)),
        (dataclasses.replace(danilo.config(tmp_path), hash_chave="", hash_senha=""), _evolution(danilo)),
    ]
    convites = ConfigConvites(hash_admin=resumo_do_segredo(CHAVE_ADMIN), url_publica=URL, caminho_banco=banco_convites)
    with TestClient(criar_app_de_varias(pessoas, relogio=relogio, convites=convites)) as c:
        yield c


def convidar(cliente, pessoa="danilo"):
    resposta = cliente.post("/api/convites", json={"pessoa": pessoa}, headers=ADMIN)
    assert resposta.status_code == 201, resposta.text
    return resposta.json()


def token_de(link):
    return link.rsplit("/", 1)[1]


def resgatar(cliente, token):
    return cliente.post("/api/convites/resgatar", json={"convite": token})


def com_chave(chave):
    return {"Authorization": f"Bearer {chave}"}


# --- o caminho feliz ---

def test_convite_vira_chave_que_le_so_a_caixa_da_pessoa(cliente, davy):
    convite = convidar(cliente)
    assert convite["pessoa"] == "danilo"
    assert convite["link"].startswith(URL + "/convite/") and len(token_de(convite["link"])) >= 43
    assert convite["expira_em"] == "2027-01-17T08:00:00+00:00"  # AGORA + 48h

    resgate = resgatar(cliente, token_de(convite["link"]))
    assert resgate.status_code == 200
    dados = resgate.json()
    assert dados["pessoa"] == "danilo" and dados["url"] == URL
    assert len(dados["chave"]) == 64 and int(dados["chave"], 16) >= 0
    assert resgate.headers["cache-control"] == "no-store"

    status = cliente.get("/api/status", headers=com_chave(dados["chave"]))
    assert status.status_code == 200 and status.json()["pessoa"] == "danilo"
    assert cliente.get("/api/status", headers=davy.leitura).json()["pessoa"] == "davy"


def test_pagina_do_convite_ensina_a_instalar_e_nao_gasta_o_convite(cliente):
    link = convidar(cliente)["link"]
    pagina = cliente.get("/convite/" + token_de(link))
    assert pagina.status_code == 200 and pagina.headers["content-type"].startswith("text/plain")
    assert "irm https://raw.githubusercontent.com/davy908/canal-whatsapp-equipe/main/instalar.ps1" in pagina.text
    assert "-Convite " + link in pagina.text
    assert cliente.get("/convite/" + token_de(link)).status_code == 200  # ver de novo não gasta
    assert resgatar(cliente, token_de(link)).status_code == 200


# --- uma vez só ---

def test_convite_serve_uma_vez_so(cliente):
    token = token_de(convidar(cliente)["link"])
    assert resgatar(cliente, token).status_code == 200
    segunda = resgatar(cliente, token)
    assert (segunda.status_code, segunda.json()) == (410, {"erro": "convite_usado"})
    pagina = cliente.get("/convite/" + token)
    assert pagina.status_code == 410 and "já foi usado" in pagina.text and "convite novo" in pagina.text


def test_dois_resgates_ao_mesmo_tempo_so_um_leva_a_chave(banco_convites):
    banco = Convites(banco_convites)
    token, _ = banco.criar("danilo", AGORA)
    resultados, largada = [], threading.Barrier(8)

    def tentar():
        largada.wait()
        try:
            resultados.append(banco.resgatar(token, AGORA, ("danilo",)))
        except ConviteRecusado as recusa:
            resultados.append(recusa.codigo)

    linhas = [threading.Thread(target=tentar) for _ in range(8)]
    for linha in linhas:
        linha.start()
    for linha in linhas:
        linha.join()
    assert sum(isinstance(r, tuple) for r in resultados) == 1
    assert sorted(r for r in resultados if isinstance(r, str)) == ["convite_usado"] * 7


def test_convite_desconhecido(cliente):
    convidar(cliente)
    for token in ("x" * 43, ""):
        resposta = resgatar(cliente, token)
        assert (resposta.status_code, resposta.json()) == (404, {"erro": "convite_desconhecido"})
    assert cliente.get("/convite/" + "x" * 43).status_code == 404


def test_convite_vence_em_48_horas(cliente, relogio):
    token = token_de(convidar(cliente)["link"])
    relogio.agora = AGORA + VALIDADE_SEGUNDOS
    resposta = resgatar(cliente, token)
    assert (resposta.status_code, resposta.json()) == (410, {"erro": "convite_vencido"})


def test_convite_novo_cancela_o_que_estava_pendente(cliente):
    antigo = token_de(convidar(cliente)["link"])
    novo = token_de(convidar(cliente)["link"])
    assert resgatar(cliente, antigo).json() == {"erro": "convite_vencido"}
    assert resgatar(cliente, novo).status_code == 200


def test_convite_de_uma_pessoa_nao_cancela_o_de_outra(cliente):
    do_danilo = token_de(convidar(cliente, "danilo")["link"])
    convidar(cliente, "davy")
    assert resgatar(cliente, do_danilo).json()["pessoa"] == "danilo"


def test_pessoa_tirada_da_lista_perde_o_convite(banco_convites):
    banco = Convites(banco_convites)
    token, _ = banco.criar("ana", AGORA)
    with pytest.raises(ConviteRecusado) as recusa:
        banco.resgatar(token, AGORA, ("davy", "danilo"))
    assert recusa.value.codigo == "convite_desconhecido"


# --- a chave ---

def test_resgate_novo_troca_a_chave_e_a_antiga_morre(cliente):
    primeira = resgatar(cliente, token_de(convidar(cliente)["link"])).json()["chave"]
    segunda = resgatar(cliente, token_de(convidar(cliente)["link"])).json()["chave"]
    assert primeira != segunda
    assert cliente.get("/api/status", headers=com_chave(primeira)).status_code == 401
    assert cliente.get("/api/status", headers=com_chave(segunda)).status_code == 200


def test_chave_do_convite_e_chave_do_ambiente_valem_juntas(cliente, davy):
    chave = resgatar(cliente, token_de(convidar(cliente, "davy")["link"])).json()["chave"]
    assert cliente.get("/api/status", headers=com_chave(chave)).json()["pessoa"] == "davy"
    assert cliente.get("/api/status", headers=davy.leitura).json()["pessoa"] == "davy"


def test_revogar_mata_a_chave_e_o_convite_pendente(cliente, davy):
    chave = resgatar(cliente, token_de(convidar(cliente)["link"])).json()["chave"]
    pendente = token_de(convidar(cliente)["link"])
    resposta = cliente.delete("/api/chaves/danilo", headers=ADMIN)
    assert resposta.json() == {"pessoa": "danilo", "revogada": True}
    assert cliente.get("/api/status", headers=com_chave(chave)).status_code == 401
    assert resgatar(cliente, pendente).json() == {"erro": "convite_vencido"}
    assert cliente.get("/api/status", headers=davy.leitura).status_code == 200  # o resto da equipe segue
    assert cliente.delete("/api/chaves/danilo", headers=ADMIN).json()["revogada"] is False
    assert cliente.delete("/api/chaves/ana", headers=ADMIN).status_code == 404


def test_pessoa_sem_chave_nem_senha_nao_entra_com_credencial_vazia(cliente):
    for cabecalho in ("Bearer ", "Basic Og==", "Basic ZGFuaWxvOg=="):  # chave vazia, ":" e "danilo:"
        assert cliente.get("/api/status", headers={"Authorization": cabecalho}).status_code == 401
        assert cliente.get("/painel", headers={"Authorization": cabecalho}).status_code == 401


# --- só o administrador ---

@pytest.mark.parametrize("cabecalho", [{}, {"Authorization": "Bearer " + "A" * 40}, {"Authorization": "Bearer " + "z" * 48}])
def test_so_o_administrador_cria_convite_ou_revoga(cliente, cabecalho):
    assert cliente.post("/api/convites", json={"pessoa": "danilo"}, headers=cabecalho).status_code == 401
    assert cliente.delete("/api/chaves/danilo", headers=cabecalho).status_code == 401


def test_chave_de_administrador_nao_le_caixa_nenhuma(cliente):
    assert cliente.get("/api/status", headers=ADMIN).status_code == 401
    assert cliente.get("/api/mensagens", headers=ADMIN).status_code == 401


@pytest.mark.parametrize("corpo", [{"pessoa": "ana"}, {"pessoa": "instinct"}, {"pessoa": ["danilo"]}, {}])
def test_convite_so_para_pessoa_da_lista(cliente, corpo):
    assert cliente.post("/api/convites", json=corpo, headers=ADMIN).status_code == 422


def test_sem_administrador_as_rotas_de_convite_nao_existem(tmp_path, davy):
    with TestClient(criar_app_de_varias([(davy.config(tmp_path), _evolution(davy))], relogio=Relogio())) as c:
        assert c.post("/api/convites", json={"pessoa": "davy"}, headers=ADMIN).status_code == 404
        assert c.post("/api/convites/resgatar", json={"convite": "x" * 43}).status_code == 404
        assert c.get("/convite/" + "x" * 43).status_code == 404
        assert c.delete("/api/chaves/davy", headers=ADMIN).status_code == 404


# --- rastro ---

def test_banco_e_log_nao_guardam_link_nem_chave(cliente, banco_convites, caplog):
    caplog.set_level(logging.DEBUG)
    token = token_de(convidar(cliente)["link"])
    cliente.get("/convite/" + token)
    chave = resgatar(cliente, token).json()["chave"]
    resgatar(cliente, token)
    bruto = open(banco_convites, "rb").read()
    assert token.encode() not in bruto and chave.encode() not in bruto
    with sqlite3.connect(banco_convites) as banco:
        tudo = repr(banco.execute("SELECT * FROM convites").fetchall() + banco.execute("SELECT * FROM chaves").fetchall())
    assert token not in tudo and chave not in tudo
    assert resumo_do_segredo(chave) in tudo  # só o resumo
    # O que o serviço registra; o httpx é o cliente de teste (no contêiner o uvicorn roda com --no-access-log).
    do_servico = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith("httpx"))
    assert token not in do_servico and chave not in do_servico
    assert "convite_resgatado pessoa=danilo" in do_servico


# --- configuração ---

def ambiente_com_convites(**mudancas):
    base = {
        "CANAL_ADMIN_CHAVE_HASH": resumo_do_segredo(CHAVE_ADMIN),
        "CANAL_URL_PUBLICA": URL + "/",
        "CANAL_DANILO_CHAVE_HASH": None,
        "CANAL_DANILO_SENHA_PAINEL_HASH": None,
    }
    base.update(mudancas)
    return ambiente_de_duas_pessoas(**base)


def test_sem_administrador_nao_ha_convites():
    pessoas, convites = carregar_servico(ambiente_de_duas_pessoas())
    assert convites is None and [p.nome for p in pessoas] == ["davy", "danilo"]


def test_com_administrador_a_pessoa_pode_nao_ter_chave_nem_senha():
    (davy, danilo), convites = carregar_servico(ambiente_com_convites())
    assert convites == ConfigConvites(resumo_do_segredo(CHAVE_ADMIN), URL, "/data/convites.db")
    assert (danilo.resumo_da_chave(), danilo.resumo_da_senha()) == ("", "")
    assert davy.resumo_da_chave() == resumo_do_segredo("A" * 40)


@pytest.mark.parametrize(
    "mudanca",
    [
        {"CANAL_URL_PUBLICA": None},
        {"CANAL_URL_PUBLICA": "http://canal.exemplo.com"},
        {"CANAL_URL_PUBLICA": "https://canal.exemplo.com/caminho"},
        {"CANAL_ADMIN_CHAVE_HASH": "curta"},
        {"CANAL_ADMIN_CHAVE_HASH": resumo_do_segredo("A" * 40)},  # a chave do Davy
        {"CANAL_BANCO_CONVITES": "/data/canal.db"},  # o banco do Davy
        {"CANAL_PESSOAS": None},
    ],
)
def test_configuracao_de_convite_errada_nao_sobe(mudanca):
    with pytest.raises(ConfiguracaoInvalida):
        carregar_servico(ambiente_com_convites(**mudanca))
