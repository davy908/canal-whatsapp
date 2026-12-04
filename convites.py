"""Convites de uso único e as chaves que eles entregam.

O administrador gera um link para uma pessoa da lista; a pessoa (o instalador do kit, na verdade)
resgata o link uma vez e recebe a própria chave. A pessoa nunca vê nem digita chave nenhuma.

Aqui só ficam resumos (SHA-256) do link e da chave: quem copiar o arquivo do volume não consegue
usar nenhum dos dois. Banco separado dos bancos de mensagens, que são um por pessoa.
"""
import hashlib
import os
import secrets
import sqlite3

VALIDADE_SEGUNDOS = 48 * 3600
PENDENTE, USADO, CANCELADO = "pendente", "usado", "cancelado"
DESCONHECIDO, JA_USADO, VENCIDO = "convite_desconhecido", "convite_usado", "convite_vencido"

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS convites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pessoa TEXT NOT NULL,
    resumo_token TEXT NOT NULL UNIQUE,
    criado_em INTEGER NOT NULL,
    expira_em INTEGER NOT NULL,
    estado TEXT NOT NULL DEFAULT 'pendente',
    atualizado_em INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chaves (
    pessoa TEXT PRIMARY KEY,
    resumo_chave TEXT NOT NULL,
    criada_em INTEGER NOT NULL
);
"""


class ConviteRecusado(Exception):
    """O convite não serve. `codigo` é seguro para devolver: nunca leva o token."""

    def __init__(self, codigo: str):
        super().__init__(codigo)
        self.codigo = codigo


def _resumo(segredo: str) -> str:
    return hashlib.sha256(segredo.encode()).hexdigest()


class Convites:
    def __init__(self, caminho: str):
        self._caminho = caminho
        pasta = os.path.dirname(caminho)
        if pasta:
            os.makedirs(pasta, exist_ok=True)
        with self._conexao() as banco:
            banco.executescript(_ESQUEMA)
        os.chmod(caminho, 0o600)

    def _conexao(self) -> sqlite3.Connection:
        banco = sqlite3.connect(self._caminho, timeout=10)
        banco.row_factory = sqlite3.Row
        banco.execute("PRAGMA secure_delete = ON")
        return banco

    def criar(self, pessoa: str, agora: int) -> tuple[str, int]:
        """Devolve o token (só desta vez) e quando vence. O convite pendente anterior da pessoa morre."""
        token = secrets.token_urlsafe(32)
        expira_em = agora + VALIDADE_SEGUNDOS
        with self._conexao() as banco:
            banco.execute("BEGIN IMMEDIATE")
            banco.execute(
                "UPDATE convites SET estado = ?, atualizado_em = ? WHERE pessoa = ? AND estado = ?",
                (CANCELADO, agora, pessoa, PENDENTE),
            )
            banco.execute(
                "INSERT INTO convites (pessoa, resumo_token, criado_em, expira_em, estado, atualizado_em) VALUES (?, ?, ?, ?, ?, ?)",
                (pessoa, _resumo(token), agora, expira_em, PENDENTE, agora),
            )
        return token, expira_em

    def _conferir(self, linha: sqlite3.Row | None, agora: int, pessoas: tuple[str, ...]) -> None:
        if linha is None or linha["pessoa"] not in pessoas:
            raise ConviteRecusado(DESCONHECIDO)  # pessoa tirada da lista: o convite dela não vale mais
        if linha["estado"] == USADO:
            raise ConviteRecusado(JA_USADO)
        if linha["estado"] != PENDENTE or linha["expira_em"] <= agora:
            raise ConviteRecusado(VENCIDO)  # cancelado por um convite mais novo conta como vencido

    def consultar(self, token: str, agora: int, pessoas: tuple[str, ...]) -> tuple[str, int]:
        """Pessoa e vencimento de um convite que ainda vale. Não gasta o convite."""
        with self._conexao() as banco:
            linha = banco.execute(
                "SELECT pessoa, estado, expira_em FROM convites WHERE resumo_token = ?", (_resumo(token),)
            ).fetchone()
        self._conferir(linha, agora, pessoas)
        return linha["pessoa"], linha["expira_em"]

    def resgatar(self, token: str, agora: int, pessoas: tuple[str, ...]) -> tuple[str, str]:
        """Gasta o convite e devolve a pessoa e a chave nova, na mesma transação: dois resgates
        ao mesmo tempo nunca recebem chave os dois. A chave anterior da pessoa deixa de valer."""
        chave = secrets.token_hex(32)
        with self._conexao() as banco:
            banco.execute("BEGIN IMMEDIATE")
            linha = banco.execute(
                "SELECT id, pessoa, estado, expira_em FROM convites WHERE resumo_token = ?", (_resumo(token),)
            ).fetchone()
            self._conferir(linha, agora, pessoas)
            banco.execute("UPDATE convites SET estado = ?, atualizado_em = ? WHERE id = ?", (USADO, agora, linha["id"]))
            banco.execute(
                "INSERT INTO chaves (pessoa, resumo_chave, criada_em) VALUES (?, ?, ?)"
                " ON CONFLICT(pessoa) DO UPDATE SET resumo_chave = excluded.resumo_chave, criada_em = excluded.criada_em",
                (linha["pessoa"], _resumo(chave), agora),
            )
        return linha["pessoa"], chave

    def resumos_das_chaves(self) -> dict[str, str]:
        with self._conexao() as banco:
            return {linha["pessoa"]: linha["resumo_chave"] for linha in banco.execute("SELECT pessoa, resumo_chave FROM chaves")}

    def revogar(self, pessoa: str, agora: int) -> bool:
        """Alguém saiu da equipe: a chave dela e o convite pendente param de valer."""
        with self._conexao() as banco:
            banco.execute("BEGIN IMMEDIATE")
            apagou = banco.execute("DELETE FROM chaves WHERE pessoa = ?", (pessoa,)).rowcount == 1
            banco.execute(
                "UPDATE convites SET estado = ?, atualizado_em = ? WHERE pessoa = ? AND estado = ?",
                (CANCELADO, agora, pessoa, PENDENTE),
            )
        return apagou
