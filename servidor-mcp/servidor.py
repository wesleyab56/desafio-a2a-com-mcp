#!/usr/bin/env python3
"""Servidor MCP da Central de Salas da Hill Valley Tech.

Transporte Streamable HTTP stateless, endpoint unico em /mcp (porta 7301).
Expoe tres tools e um resource, e implementa o ciclo de MRTR da tool de reserva:
quando o intervalo pedido conflita com uma reserva existente, a tool nao responde
sozinha nem trava esperando - ela termina a resposta pedindo informacao
(resultType=input_required) com uma elicitation em form mode e um requestState
opaco, que o cliente devolve no retry.

O requestState e selado pelo RequestStateBoundary do SDK (AES-256-GCM), cuja
chave vem de REQUEST_STATE_SECRET. O servidor nao guarda nada em memoria entre o
input_required e o retry: o estado viaja no proprio requestState.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
from datetime import datetime
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.elicitation import (
    AcceptedElicitation,
    CancelledElicitation,
    DeclinedElicitation,
)
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity
from pydantic import BaseModel, Field, create_model

# ---------------------------------------------------------------------------
# Configuracao
# ---------------------------------------------------------------------------

RAIZ = pathlib.Path(__file__).resolve().parent.parent
DIR_DADOS = RAIZ / "dados"

PORTA = int(os.environ.get("MCP_PORT", "7301"))
CAMINHO_MCP = os.environ.get("MCP_PATH", "/mcp")
NOME_SERVIDOR = "central-de-salas"
VERSAO_SERVIDOR = "1.0.0"

# O enunciado exige uma expiracao entre 5 e 30 minutos. 15 minutos.
TTL_REQUEST_STATE = float(os.environ.get("REQUEST_STATE_TTL_SECONDS", "900"))


def _segredo() -> str:
    """Le a chave de integridade do requestState do ambiente, nunca do codigo."""
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(segredo.encode()) < 32:
        raise SystemExit(
            "REQUEST_STATE_SECRET ausente ou curto demais (minimo 32 bytes).\n"
            'Gere uma com: python3 -c "import secrets; print(secrets.token_hex(32))"\n'
            "e exporte antes de subir o servidor: export REQUEST_STATE_SECRET=..."
        )
    return segredo


# ---------------------------------------------------------------------------
# Dominio: salas, politica e reservas (tudo em memoria, sem banco)
# ---------------------------------------------------------------------------

SALAS: dict[str, dict[str, Any]] = {
    s["id"]: s for s in json.loads((DIR_DADOS / "salas.json").read_text(encoding="utf-8"))
}

TEXTO_POLITICA: str = (DIR_DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
URI_POLITICA = "politica://uso"


def _versao_politica(texto: str) -> str:
    """A primeira linha da politica declara a versao: `versao: 2026-11-01`."""
    primeira = texto.splitlines()[0]
    return primeira.split(":", 1)[1].strip()


VERSAO_POLITICA = _versao_politica(TEXTO_POLITICA)

RESERVAS: list[dict[str, str]] = [
    dict(r) for r in json.loads((DIR_DADOS / "reservas.json").read_text(encoding="utf-8"))
]
_sequencia_reserva = len(RESERVAS)

JANELA_ABRE_MIN = 8 * 60
JANELA_FECHA_MIN = 20 * 60
DURACAO_MAXIMA_MIN = 120
MAX_ALTERNATIVAS = 3

MSG_SALA = "Sala inexistente: {sala}"
MSG_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
MSG_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
MSG_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
MSG_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"

MSG_ELICITATION = "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."
MOTIVO_RECUSA = "recusado"


class ErroDeUso(ToolError):
    """Violacao das regras de negocio, devolvida como erro de execucao da tool.

    Herda de `ToolError` para que o SDK propague a mensagem da politica em vez de
    substitui-la pelo generico "Error executing tool <nome>".
    """


def _instante(valor: str) -> datetime:
    return datetime.fromisoformat(valor)


def _validar_pedido(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Aplica as regras da politica. A ordem define qual mensagem sai primeiro."""
    if sala not in SALAS:
        raise ErroDeUso(MSG_SALA.format(sala=sala))
    try:
        ini = _instante(inicio)
        fim = _instante(fim)
    except ValueError as exc:
        raise ErroDeUso(f"Intervalo invalido: {exc}") from exc
    if fim <= ini:
        raise ErroDeUso(MSG_INTERVALO)
    if ini.hour * 60 + ini.minute < JANELA_ABRE_MIN or fim.hour * 60 + fim.minute > JANELA_FECHA_MIN:
        raise ErroDeUso(MSG_JANELA)
    if (fim - ini).total_seconds() > DURACAO_MAXIMA_MIN * 60:
        raise ErroDeUso(MSG_DURACAO)
    return ini, fim


def _conflitos(sala: str, ini: datetime, fim: datetime) -> list[dict[str, str]]:
    """Reservas daquela sala que se sobrepoem ao intervalo. Sobrepor e ini < outro_fim e fim > outro_ini."""
    return [
        r
        for r in RESERVAS
        if r["sala"] == sala
        and _instante(r["inicio"]) < fim
        and _instante(r["fim"]) > ini
    ]


def _alternativas(sala: str, ini: datetime, fim: datetime) -> list[str]:
    """Salas livres no intervalo com capacidade >= a pedida.

    Ordenadas por capacidade crescente e, no empate, por id; no maximo tres.
    """
    capacidade = SALAS[sala]["capacidade"]
    candidatas = [
        s
        for sid, s in SALAS.items()
        if sid != sala and s["capacidade"] >= capacidade and not _conflitos(sid, ini, fim)
    ]
    candidatas.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in candidatas][:MAX_ALTERNATIVAS]


def _criar_reserva(sala: str, inicio: str, fim: str, responsavel: str) -> str:
    global _sequencia_reserva
    _sequencia_reserva += 1
    identificador = f"res-{_sequencia_reserva:04d}"
    RESERVAS.append(
        {"id": identificador, "sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    )
    return identificador


# ---------------------------------------------------------------------------
# Contratos de saida (viram structuredContent e o mesmo JSON em bloco de texto)
# ---------------------------------------------------------------------------


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


# ---------------------------------------------------------------------------
# O resolver: e aqui que a ponte comeca no lado do servidor
# ---------------------------------------------------------------------------


def escolha_de_sala(sala: str, inicio: str, fim: str) -> Elicit[Any] | None:
    """Decide se este pedido precisa de uma pergunta ao cliente.

    Roda antes do corpo da tool, em toda rodada. Devolve `Elicit(...)` quando o
    intervalo conflita E existem alternativas - o framework transforma isso em
    `resultType: input_required`. Nos demais casos (livre, pedido invalido, ou
    conflito sem alternativa) devolve `None` e o corpo da tool segue o fluxo
    normal, inclusive para produzir os erros de execucao.
    """
    if sala not in SALAS:
        return None
    try:
        ini, fim_dt = _instante(inicio), _instante(fim)
    except ValueError:
        return None
    if fim_dt <= ini:
        return None
    if not _conflitos(sala, ini, fim_dt):
        return None
    alternativas = _alternativas(sala, ini, fim_dt)
    if not alternativas:
        return None
    # O schema e plano e restringe a escolha as alternativas calculadas.
    ModeloEscolha = create_model(
        "EscolhaDaSala",
        sala=(Literal[tuple(alternativas)], Field(description="Sala alternativa escolhida")),
    )
    return Elicit(MSG_ELICITATION, ModeloEscolha)


# ---------------------------------------------------------------------------
# Servidor
# ---------------------------------------------------------------------------

class RegistrarRequests:
    """Registra cada request no stderr: metodo, id e o traceparent recebido no _meta.

    O A2A nao tem sessao, entao o trace context viaja reservado no _meta de cada
    request - e este log e a unica prova de que o trace-id do cliente A2A
    atravessou a ponte ate aqui.
    """

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        # O SDK extrai o `_meta` do corpo para `ctx.meta`; o fallback cobre o caso
        # de o parametro nao ter sido tipado na fronteira.
        meta = ctx.meta or (ctx.params or {}).get("_meta") or {}
        traceparent = meta.get("traceparent", "-")
        # O alvo (nome da tool ou URI do resource) deixa o par tools/call -> retry
        # legivel no stderr sem precisar de mais contexto.
        params = ctx.params or {}
        alvo = params.get("name") or params.get("uri") or "-"
        print(
            f"[central-de-salas] method={ctx.method} id={ctx.request_id} "
            f"alvo={alvo} traceparent={traceparent}",
            file=sys.stderr,
            flush=True,
        )
        return await call_next(ctx)


def construir_servidor() -> MCPServer:
    servidor: MCPServer = MCPServer(
        name=NOME_SERVIDOR,
        version=VERSAO_SERVIDOR,
        request_state_security=RequestStateSecurity(
            keys=[_segredo()], ttl=TTL_REQUEST_STATE
        ),
        middleware=[RegistrarRequests()],
    )

    @servidor.tool(
        description="Lista todas as salas com capacidade e recursos."
    )
    def listar_salas() -> ListaDeSalas:
        return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS.values()])

    @servidor.tool(
        description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam."
    )
    def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
        ini, fim_dt = _validar_pedido(sala, inicio, fim)
        conflitos = _conflitos(sala, ini, fim_dt)
        return Disponibilidade(
            sala=sala,
            livre=not conflitos,
            conflitos=[
                ConflitoOut(
                    id=r["id"],
                    inicio=r["inicio"],
                    fim=r["fim"],
                    responsavel=r["responsavel"],
                )
                for r in conflitos
            ],
        )

    @servidor.tool(
        description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."
    )
    async def reservar_sala(
        sala: str,
        inicio: str,
        fim: str,
        responsavel: str,
        escolha: Annotated[
            AcceptedElicitation | DeclinedElicitation | CancelledElicitation,
            Resolve(escolha_de_sala),
        ],
    ) -> ReservaOut:
        # Recusa do usuario: conclui sem reservar, e nao e erro.
        if isinstance(escolha, DeclinedElicitation | CancelledElicitation):
            return ReservaOut(reservado=False, motivo=MOTIVO_RECUSA)

        # O resolver so elicita quando ha conflito, entao `data is None` significa
        # que o intervalo esta livre e a sala pedida e a propria escolhida.
        alvo = sala
        if isinstance(escolha, AcceptedElicitation) and escolha.data is not None:
            alvo = escolha.data.sala

        ini, fim_dt = _validar_pedido(sala, inicio, fim)

        if _conflitos(alvo, ini, fim_dt):
            # Defensivo: o resolver ja garantiu que alvo estava livre.
            raise ErroDeUso(MSG_SEM_ALTERNATIVA)

        identificador = _criar_reserva(alvo, inicio, fim, responsavel)
        return ReservaOut(
            reserva=identificador,
            reservado=True,
            sala=alvo,
            inicio=inicio,
            fim=fim,
            responsavel=responsavel,
            politica=VERSAO_POLITICA,
            motivo=None,
        )

    @servidor.resource(
        URI_POLITICA,
        name="politica-de-uso",
        description="Politica de uso das salas de reuniao.",
        mime_type="text/markdown",
    )
    def politica_de_uso() -> str:
        return TEXTO_POLITICA

    return servidor


async def principal() -> None:
    servidor = construir_servidor()
    print(
        f"[central-de-salas] Streamable HTTP em http://127.0.0.1:{PORTA}{CAMINHO_MCP} "
        f"(politica {VERSAO_POLITICA}, requestState ttl {int(TTL_REQUEST_STATE)}s)",
        file=sys.stderr,
        flush=True,
    )
    await servidor.run_streamable_http_async(
        host="127.0.0.1",
        port=PORTA,
        streamable_http_path=CAMINHO_MCP,
        stateless_http=True,
        json_response=True,
    )


if __name__ == "__main__":
    try:
        asyncio.run(principal())
    except KeyboardInterrupt:
        pass
