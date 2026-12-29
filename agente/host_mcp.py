"""O agente como host MCP: cliente HTTP do servidor de salas.

Esta camada e a profundidade do agente. Ela descobre as tools em runtime
(`tools/list`), le o resource da politica para saber a versao vigente, e chama a
tool de reserva.

O detalhe que sustenta a ponte: as chamadas usam
`session.call_tool(..., allow_input_required=True)`, que devolve o
`InputRequiredResult` CRU. O alto nivel `client.call_tool()` resolveria a
elicitation sozinho, com o callback, e o ciclo fecharia aqui dentro - a Task A2A
nunca pausaria e nao haveria ponte nenhuma. Por isso o callback de elicitation
existe apenas para declarar a capability exigida pela spec, e falha alto se
alguma vez for chamado.
"""

from __future__ import annotations

import json
from contextlib import AsyncExitStack
from typing import Any, Callable, Coroutine

from mcp import Client
from mcp_types import (
    CallToolResult,
    ElicitationCapability,
    Implementation,
    InputRequiredResult,
    PaginatedRequestParams,
)

PROTOCOLO = "2026-07-28"
URI_POLITICA = "politica://uso"
NOME_CLIENTE = "agente-central-de-salas"
VERSAO_CLIENTE = "1.0.0"


class ElicitacaoNaoEsperada(RuntimeError):
    """Sinaliza que o caminho automatico de elicitation foi acionado por engano.

    O agente dirige o MRTR a mao: ele precisa ver o `input_required` para pausar a
    Task. Se este erro aparecer, alguma chamada usou o `call_tool` de alto nivel em
    vez do `session.call_tool(..., allow_input_required=True)`.
    """


async def _recusar_elicitation(_context: Any, _params: Any) -> Any:
    raise ElicitacaoNaoEsperada(
        "O agente nao responde elicitation pelo callback: ele devolve a pergunta "
        "ao cliente A2A e pausa a Task."
    )


def _meta(traceparent: str | None) -> dict[str, Any]:
    """O trace context viaja reservado no _meta de cada request (M6 aula 4)."""
    return {"traceparent": traceparent} if traceparent else {}


def versao_da_politica(conteudo: str) -> str:
    """A primeira linha da politica declara a versao: `versao: 2026-11-01`."""
    return conteudo.splitlines()[0].split(":", 1)[1].strip()


class HostMCP:
    """Cliente MCP de verdade: fala HTTP com o servidor, sem importar nada dele."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.tools: list[str] = []
        self.versao_politica: str | None = None
        self._pilha: AsyncExitStack | None = None
        self._cliente: Client | None = None
        self._descoberto = False

    # -- conexao ------------------------------------------------------------

    async def _conectar(self) -> Client:
        if self._cliente is not None:
            return self._cliente
        pilha = AsyncExitStack()
        cliente = await pilha.enter_async_context(
            Client(
                self.url,
                mode=PROTOCOLO,
                client_info=Implementation(name=NOME_CLIENTE, version=VERSAO_CLIENTE),
                # A capability de elicitation em form mode e declarada aqui. O
                # callback serve so para isso - ver o docstring do modulo.
                elicitation_callback=_recusar_elicitation,
                elicitation_capabilities=ElicitationCapability(),
                # Sem cache: todo request tem de chegar ao servidor, senao o log
                # do traceparent e a descoberta viram imprevisiveis.
                cache=None,
            )
        )
        self._pilha = pilha
        self._cliente = cliente
        return cliente

    async def _descartar_conexao(self) -> None:
        pilha, self._pilha, self._cliente = self._pilha, None, None
        if pilha is not None:
            try:
                await pilha.aclose()
            except Exception:  # a conexao ja morreu; nao ha o que fechar
                pass

    async def aclose(self) -> None:
        await self._descartar_conexao()

    @staticmethod
    def _parece_transporte(exc: BaseException) -> bool:
        """True quando a falha e de conexao, e nao do protocolo ou do dominio."""
        if isinstance(exc, (ConnectionError, OSError, TimeoutError)):
            return True
        # O SDK usa task groups, entao a causa real costuma vir embrulhada num
        # ExceptionGroup: e preciso descer nos filhos para classificar.
        if isinstance(exc, BaseExceptionGroup):
            return any(HostMCP._parece_transporte(filho) for filho in exc.exceptions)
        nome = type(exc).__module__
        return nome.startswith("httpx") or nome.startswith("httpcore")

    async def _executar(self, acao: Callable[[Client], Coroutine[Any, Any, Any]]) -> Any:
        """Roda a acao contra o servidor, reconectando uma vez se a conexao caiu."""
        try:
            return await acao(await self._conectar())
        except Exception as exc:
            if not self._parece_transporte(exc):
                raise
            await self._descartar_conexao()
            return await acao(await self._conectar())

    # -- descoberta ---------------------------------------------------------

    async def descobrir(self, traceparent: str | None = None) -> None:
        """Descobre as tools e le a politica. Uma vez, antes do primeiro tools/call.

        As tools vem de `tools/list`, nunca de uma lista fixa no codigo, e a versao
        da politica vem do resource - nao de uma constante.
        """
        if self._descoberto:
            return

        async def _fazer(cliente: Client) -> tuple[list[str], str]:
            listagem = await cliente.session.list_tools(
                params=PaginatedRequestParams(_meta=_meta(traceparent))
            )
            leitura = await cliente.session.read_resource(
                URI_POLITICA, meta=_meta(traceparent)
            )
            texto = "".join(
                bloco.text for bloco in leitura.contents if getattr(bloco, "text", None)
            )
            return [t.name for t in listagem.tools], texto

        nomes, texto_politica = await self._executar(_fazer)
        self.tools = nomes
        self.versao_politica = versao_da_politica(texto_politica)
        self._descoberto = True

    @property
    def descoberto(self) -> bool:
        return self._descoberto

    # -- a tool de reserva --------------------------------------------------

    async def chamar_reserva(
        self,
        argumentos: dict[str, Any],
        traceparent: str | None = None,
    ) -> CallToolResult | InputRequiredResult:
        """Primeira rodada. Devolve o `input_required` cru quando o servidor pausa."""

        async def _fazer(cliente: Client) -> Any:
            return await cliente.session.call_tool(
                "reservar_sala",
                argumentos,
                meta=_meta(traceparent),
                allow_input_required=True,
            )

        return await self._executar(_fazer)

    async def retomar_reserva(
        self,
        argumentos: dict[str, Any],
        chave: str,
        resposta: dict[str, Any],
        request_state: str,
        traceparent: str | None = None,
    ) -> CallToolResult | InputRequiredResult:
        """Retry: arguments originais + inputResponses + o requestState ecoado.

        O SDK abre um request JSON-RPC novo, com id novo - e este o request que o
        servidor retoma, e nao uma continuacao do anterior.
        """

        async def _fazer(cliente: Client) -> Any:
            return await cliente.session.call_tool(
                "reservar_sala",
                argumentos,
                input_responses={chave: resposta},
                request_state=request_state,
                meta=_meta(traceparent),
                allow_input_required=True,
            )

        return await self._executar(_fazer)


def texto_do_resultado(resultado: CallToolResult) -> str:
    """Concatena os blocos de texto de um resultado, como o cliente A2A os le."""
    return " ".join(
        getattr(bloco, "text", "") or "" for bloco in (resultado.content or [])
    )


def campos_do_artifact(structured: dict[str, Any]) -> dict[str, Any]:
    """O artifact da Task: so os campos da reserva, sem os auxiliares do servidor."""
    return {
        chave: structured.get(chave)
        for chave in ("reserva", "sala", "inicio", "fim", "responsavel", "politica")
    }


def json_do_artifact(structured: dict[str, Any]) -> str:
    return json.dumps(campos_do_artifact(structured), ensure_ascii=False)
