#!/usr/bin/env python3
"""O agente da Central de Salas: host MCP por dentro, servidor A2A por fora.

O agente nao sabe nada sobre salas, politica ou conflito: isso e decisao do
servidor MCP. Ele so traduz protocolo.

A PONTE, em um paragrafo: quando o servidor MCP responde `input_required`
(dentro de `_aplicar`, no ramo `_pausar`), o agente NAO responde a pergunta -
ele guarda o `requestState` opaco ligado aquela Task e coloca a Task em
`TASK_STATE_INPUT_REQUIRED`, devolvendo ao cliente A2A apenas a linha
`alternativas: <ids>`. Quando o cliente responde, `_continuar` le o
`requestState` que ficou guardado na Task e o ecoa, sem modificar, no retry do
`tools/call` - que vai com arguments originais e um id de JSON-RPC novo. O
`requestState` nunca e interpretado nem devolvido ao cliente: ele so atravessa.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from dataclasses import dataclass, field
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from host_mcp import HostMCP, json_do_artifact, texto_do_resultado

# ---------------------------------------------------------------------------
# Configuracao
# ---------------------------------------------------------------------------

PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
URL_MCP = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
URL_PUBLICA = os.environ.get("AGENTE_URL_PUBLICA", f"http://127.0.0.1:{PORTA}")
CAMINHO_A2A = "/a2a"

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
CANCELED = "TASK_STATE_CANCELED"
FAILED = "TASK_STATE_FAILED"
TERMINAIS = frozenset({COMPLETED, CANCELED, FAILED})

ID_SKILL = "reservar-sala"


def _registrar(texto: str) -> None:
    print(f"[agente] {texto}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Agent Card (v1.0)
# ---------------------------------------------------------------------------

AGENT_CARD: dict[str, Any] = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
    "version": "1.0.0",
    "supportedInterfaces": [
        {
            "url": f"{URL_PUBLICA}{CAMINHO_A2A}",
            "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0",
        }
    ],
    "capabilities": {
        "streaming": False,
        "pushNotifications": False,
        "extendedAgentCard": False,
    },
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": ID_SKILL,
            "name": "Reservar sala",
            "description": (
                "Reserva uma sala em um intervalo. Se houver conflito, pergunta "
                "qual alternativa usar."
            ),
            "tags": ["salas", "agenda"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
            "examples": [
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        }
    ],
}


# ---------------------------------------------------------------------------
# Task: identidade, estado e produto
# ---------------------------------------------------------------------------


def _mensagem(
    texto: str,
    *,
    task_id: str | None = None,
    context_id: str | None = None,
    papel: str = "ROLE_AGENT",
) -> dict[str, Any]:
    mensagem: dict[str, Any] = {
        "messageId": f"msg-{secrets.token_hex(6)}",
        "role": papel,
        "parts": [{"text": texto}],
    }
    if task_id:
        mensagem["taskId"] = task_id
    if context_id:
        mensagem["contextId"] = context_id
    return mensagem


def _linha_alternativas(alternativas: list[str]) -> str:
    """A pausa e comparada byte a byte: sem prefixo, sem saudacao."""
    return "alternativas: " + ", ".join(alternativas)


@dataclass
class Tarefa:
    """O estado nomeado do lado A2A. O `requestState` vive aqui, e so aqui."""

    id: str
    context_id: str
    estado: str = SUBMITTED
    historico: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    mensagem_status: dict[str, Any] | None = None
    # -- os campos da ponte -------------------------------------------------
    argumentos: dict[str, Any] | None = None
    chave: str | None = None
    request_state: str | None = None
    alternativas: list[str] = field(default_factory=list)
    traceparent: str | None = None

    def para_wire(self) -> dict[str, Any]:
        """A Task como o cliente A2A a ve.

        O `request_state` e deliberadamente omitido: ele e opaco para o agente e
        nao pode aparecer em nenhuma resposta A2A.
        """
        status: dict[str, Any] = {"state": self.estado}
        if self.mensagem_status is not None:
            status["message"] = self.mensagem_status
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": self.historico,
            "artifacts": self.artifacts,
        }


TAREFAS: dict[str, Tarefa] = {}
HOST = HostMCP(URL_MCP)


# ---------------------------------------------------------------------------
# Ponte: MCP input_required  <->  Task INPUT_REQUIRED
# ---------------------------------------------------------------------------


def _pausar(tarefa: Tarefa, resultado: Any) -> Tarefa:
    """O `input_required` do MCP vira a pausa da Task A2A.

    E aqui que a profundidade vira alcance: o requestState fica guardado ligado a
    esta Task e a pergunta sobe como a linha de alternativas.
    """
    pedidos = resultado.input_requests or {}
    if not pedidos:
        tarefa.estado = FAILED
        tarefa.mensagem_status = _mensagem(
            "O servidor pediu entrada mas nao formulou pergunta.",
            task_id=tarefa.id,
            context_id=tarefa.context_id,
        )
        tarefa.historico.append(tarefa.mensagem_status)
        return tarefa

    chave = next(iter(pedidos))
    pedido = pedidos[chave]
    schema = (getattr(pedido, "params", None) and pedido.params.requested_schema) or {}
    campo = (schema.get("properties") or {}).get("sala", {})
    alternativas = list(campo.get("enum") or ([campo["const"]] if "const" in campo else []))

    tarefa.chave = chave
    tarefa.request_state = resultado.request_state
    tarefa.alternativas = alternativas
    tarefa.estado = INPUT_REQUIRED
    tarefa.mensagem_status = _mensagem(
        _linha_alternativas(alternativas), task_id=tarefa.id, context_id=tarefa.context_id
    )
    tarefa.historico.append(tarefa.mensagem_status)
    _registrar(
        f"task={tarefa.id} pausada em INPUT_REQUIRED com alternativas={alternativas}"
    )
    return tarefa


def _concluir(tarefa: Tarefa, resultado: Any) -> Tarefa:
    """Resultado completo do MCP vira o artifact da Task."""
    if getattr(resultado, "is_error", False):
        texto = texto_do_resultado(resultado)
        tarefa.estado = FAILED
        tarefa.mensagem_status = _mensagem(
            texto, task_id=tarefa.id, context_id=tarefa.context_id
        )
        tarefa.historico.append(tarefa.mensagem_status)
        _registrar(f"task={tarefa.id} FAILED: {texto}")
        return tarefa

    estruturado = getattr(resultado, "structured_content", None) or {}
    tarefa.artifacts = [
        {
            "artifactId": f"art-{secrets.token_hex(6)}",
            "name": "reserva",
            "parts": [{"text": json_do_artifact(estruturado)}],
        }
    ]
    tarefa.estado = COMPLETED
    sala = estruturado.get("sala")
    reserva = estruturado.get("reserva")
    tarefa.mensagem_status = _mensagem(
        f"Reserva {reserva} confirmada na {sala}.",
        task_id=tarefa.id,
        context_id=tarefa.context_id,
    )
    tarefa.historico.append(tarefa.mensagem_status)
    _registrar(f"task={tarefa.id} COMPLETED com {reserva} em {sala}")
    return tarefa


def _aplicar(tarefa: Tarefa, resultado: Any) -> Tarefa:
    if getattr(resultado, "result_type", None) == "input_required":
        return _pausar(tarefa, resultado)
    return _concluir(tarefa, resultado)


# ---------------------------------------------------------------------------
# Interpretacao do pedido (formato fixo, por regra - sem LLM)
# ---------------------------------------------------------------------------


def _campos(texto: str) -> dict[str, str]:
    campos: dict[str, str] = {}
    for parte in texto.split():
        if "=" in parte:
            chave, valor = parte.split("=", 1)
            campos[chave] = valor
    return campos


def _texto_da_mensagem(mensagem: dict[str, Any]) -> str:
    return " ".join(p.get("text", "") for p in (mensagem.get("parts") or []))


async def _iniciar(tarefa: Tarefa, texto: str) -> Tarefa:
    campos = _campos(texto)
    faltando = [c for c in ("sala", "inicio", "fim", "responsavel") if c not in campos]
    if faltando:
        tarefa.estado = FAILED
        tarefa.mensagem_status = _mensagem(
            "Pedido invalido: esperado "
            "`reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>`.",
            task_id=tarefa.id,
            context_id=tarefa.context_id,
        )
        tarefa.historico.append(tarefa.mensagem_status)
        return tarefa

    argumentos = {c: campos[c] for c in ("sala", "inicio", "fim", "responsavel")}
    tarefa.argumentos = argumentos

    # Descobre as tools e le a politica antes do primeiro tools/call.
    await HOST.descobrir(tarefa.traceparent)
    tarefa.estado = WORKING
    resultado = await HOST.chamar_reserva(argumentos, tarefa.traceparent)
    return _aplicar(tarefa, resultado)


async def _continuar(tarefa: Tarefa, texto: str) -> Tarefa:
    escolha = _campos(texto).get("escolha")

    if escolha is None:
        return _repetir_pausa(tarefa)

    if escolha == "recusar":
        resultado = await HOST.retomar_reserva(
            tarefa.argumentos,
            tarefa.chave,
            {"action": "decline"},
            tarefa.request_state,
            tarefa.traceparent,
        )
        if getattr(resultado, "result_type", None) == "input_required":
            return _pausar(tarefa, resultado)
        tarefa.estado = CANCELED
        tarefa.mensagem_status = _mensagem(
            "Reserva recusada pelo cliente.", task_id=tarefa.id, context_id=tarefa.context_id
        )
        tarefa.historico.append(tarefa.mensagem_status)
        _registrar(f"task={tarefa.id} CANCELED por recusa")
        return tarefa

    if escolha not in tarefa.alternativas:
        # Escolha fora do enum nao consome o estado: a Task continua pausada.
        return _repetir_pausa(tarefa)

    tarefa.estado = WORKING
    resultado = await HOST.retomar_reserva(
        tarefa.argumentos,
        tarefa.chave,
        {"action": "accept", "content": {"sala": escolha}},
        tarefa.request_state,
        tarefa.traceparent,
    )
    return _aplicar(tarefa, resultado)


def _repetir_pausa(tarefa: Tarefa) -> Tarefa:
    tarefa.estado = INPUT_REQUIRED
    tarefa.mensagem_status = _mensagem(
        _linha_alternativas(tarefa.alternativas),
        task_id=tarefa.id,
        context_id=tarefa.context_id,
    )
    tarefa.historico.append(tarefa.mensagem_status)
    return tarefa


async def processar_send_message(
    mensagem: dict[str, Any], traceparent: str | None
) -> tuple[Tarefa | None, dict[str, Any] | None]:
    """Devolve (task, erro). O erro, quando presente, e um erro de JSON-RPC."""
    task_id = mensagem.get("taskId")
    texto = _texto_da_mensagem(mensagem)

    if not task_id:
        tarefa = Tarefa(id=f"task-{secrets.token_hex(6)}", context_id=f"ctx-{secrets.token_hex(6)}")
        tarefa.traceparent = traceparent
        TAREFAS[tarefa.id] = tarefa
        tarefa.historico.append(mensagem)
        return await _iniciar(tarefa, texto), None

    tarefa = TAREFAS.get(task_id)
    if tarefa is None:
        return None, {"code": -32001, "message": f"Task nao encontrada: {task_id}"}
    if tarefa.estado in TERMINAIS:
        # Estado terminal e definitivo.
        return None, {
            "code": -32002,
            "message": f"Task {task_id} ja terminou em {tarefa.estado}",
        }
    if traceparent:
        tarefa.traceparent = traceparent
    tarefa.historico.append(mensagem)
    return await _continuar(tarefa, texto), None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


async def card(_request: Request) -> JSONResponse:
    return JSONResponse(AGENT_CARD)


async def a2a(request: Request) -> JSONResponse:
    try:
        corpo = await request.json()
    except Exception:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON invalido"}}
        )

    identificador = corpo.get("id")
    metodo = corpo.get("method")
    params = corpo.get("params") or {}
    traceparent = request.headers.get("traceparent")
    _registrar(f"a2a method={metodo} id={identificador} traceparent={traceparent or '-'}")

    def erro(conteudo: dict[str, Any]) -> JSONResponse:
        return JSONResponse({"jsonrpc": "2.0", "id": identificador, "error": conteudo})

    try:
        if metodo == "SendMessage":
            tarefa, falha = await processar_send_message(
                params.get("message") or {}, traceparent
            )
            if falha:
                return erro(falha)
            return JSONResponse(
                {"jsonrpc": "2.0", "id": identificador, "result": {"task": tarefa.para_wire()}}
            )

        if metodo == "GetTask":
            tarefa = TAREFAS.get(params.get("id"))
            if tarefa is None:
                return erro(
                    {"code": -32001, "message": f"Task nao encontrada: {params.get('id')}"}
                )
            return JSONResponse(
                {"jsonrpc": "2.0", "id": identificador, "result": {"task": tarefa.para_wire()}}
            )

        return erro({"code": -32601, "message": f"Metodo nao suportado: {metodo}"})
    except Exception as exc:  # falha inesperada vira erro JSON-RPC, nao 500
        _registrar(f"erro em {metodo}: {exc!r}")
        return erro({"code": -32603, "message": f"Erro interno: {exc}"})


app = Starlette(
    routes=[
        Route("/.well-known/agent-card.json", card, methods=["GET"]),
        Route(CAMINHO_A2A, a2a, methods=["POST"]),
    ]
)


async def principal() -> None:
    _registrar(f"A2A em {URL_PUBLICA}{CAMINHO_A2A} | card em {URL_PUBLICA}/.well-known/agent-card.json")
    _registrar(f"host MCP apontando para {URL_MCP}")
    config = uvicorn.Config(app, host="127.0.0.1", port=PORTA, log_level="info")
    await uvicorn.Server(config).serve()


if __name__ == "__main__":
    try:
        asyncio.run(principal())
    except KeyboardInterrupt:
        pass
