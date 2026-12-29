# A Ponte: um agente A2A com MCP por dentro

*Onde termina a profundidade e começa o alcance*

Desafio do módulo **Desenvolvimento de Agentes com IA** (MBA Full Cycle).

Duas fronteiras, dois processos, e uma costura no meio:

- **`servidor-mcp/`** — servidor MCP sobre Streamable HTTP stateless, na porta `7301`. Expõe as três tools das salas, um resource com a política de uso, e implementa o ciclo de MRTR na reserva.
- **`agente/`** — o agente. Por dentro é **host MCP**: descobre as tools em runtime e chama o servidor por HTTP. Por fora é **servidor A2A v1.0** na porta `7300`: publica o Agent Card, aceita `SendMessage` e `GetTask` e mantém Tasks com identidade, estado e produto.

Não há LLM no caminho de execução. O agente interpreta um pedido em formato fixo e decide por regra, então o mesmo pedido produz sempre o mesmo resultado.

---

## Como rodar

A partir de um clone limpo, na raiz do repositório:

```bash
# 1. Dependências (as versões estão travadas no pyproject.toml)
python3 -m venv .venv
.venv/bin/pip install .
```

Gere a chave de integridade do `requestState` (nunca comite este valor):

```bash
export REQUEST_STATE_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
```

A chave precisa ter no mínimo 32 bytes. Sem ela o servidor MCP recusa subir, de propósito — o `requestState` não pode ser assinado com um segredo que esteja no código.

Suba os dois processos, **cada um em um terminal** (o `REQUEST_STATE_SECRET` precisa estar exportado no terminal do servidor MCP):

```bash
# terminal 1 — servidor MCP, porta 7301
.venv/bin/python servidor-mcp/servidor.py

# terminal 2 — agente A2A, porta 7300
.venv/bin/python agente/agente.py
```

Deixe o **stderr do terminal 1 visível**: é por ele que se conferem a propagação do `traceparent`, a ordem `tools/list` → `tools/call` e o par de ids do retry.

Com os dois no ar, rode o validador (terminal 3):

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Conferência rápida do Agent Card:

```bash
curl http://localhost:7300/.well-known/agent-card.json
```

### Portas e variáveis

| Variável | Padrão | Para quê |
| --- | --- | --- |
| `REQUEST_STATE_SECRET` | — (obrigatória, ≥ 32 bytes) | Chave que sela o `requestState` |
| `REQUEST_STATE_TTL_SECONDS` | `900` | Validade do `requestState` (15 min) |
| `MCP_PORT` / `MCP_PATH` | `7301` / `/mcp` | Endpoint Streamable HTTP |
| `AGENTE_PORT` | `7300` | Porta do agente |
| `MCP_URL` | `http://127.0.0.1:7301/mcp` | Para onde o agente fala |
| `AGENTE_URL_PUBLICA` | `http://127.0.0.1:7300` | URL publicada no card |

> Rode o validador sempre com **os dois processos recém-iniciados**: as reservas criadas durante uma execução mudam o resultado da seguinte, e o validador avisa isso.

---

## Onde a ponte acontece

A ponte é a costura entre duas formas de estado que não se conhecem: o `requestState` do MCP e a `Task` do A2A. Nenhum dos dois protocolos tem sessão, então nada é lembrado por conexão — só o que é passado explicitamente.

O primeiro lado da ponte está em **`servidor-mcp/servidor.py`, no resolver `escolha_de_sala`**. Ele roda antes do corpo da tool e decide se este pedido precisa de uma pergunta: se o intervalo conflita e existem alternativas, devolve um `Elicit(...)` com um JSON Schema que restringe a escolha às alternativas calculadas; caso contrário devolve `None` e a tool segue o fluxo normal (inclusive para produzir os erros de execução). Isso importa porque o servidor **não inicia um request**: ele termina a resposta pedindo informação, com `resultType: input_required`.

O centro da ponte está em **`agente/agente.py`, na função `_pausar`**. É onde o `input_required` do MCP deixa de ser detalhe do MCP: o agente extrai o enum das alternativas, guarda o `requestState` (opaco, sem interpretar) **ligado àquela Task**, e coloca a Task em `TASK_STATE_INPUT_REQUIRED`, devolvendo ao cliente A2A apenas a linha `alternativas: <ids>`. O agente não responde a pergunta por conta própria nem trava esperando: ele suspende a Task e devolve o controle.

O terceiro lado está em **`agente/agente.py`, na função `_continuar`**, com o retry em **`agente/host_mcp.py`, em `retomar_reserva`**. Quando o cliente responde `escolha=<id>`, o agente lê o `requestState` que ficou guardado na Task e o ecoa **sem modificação** no novo `tools/call`, junto dos argumentos originais e de `inputResponses` com a mesma chave que veio no `inputRequests`. O retry é um request JSON-RPC novo, com id novo — não uma continuação do anterior.

O `requestState` é opaco para o agente: ele é guardado, ecoado e nunca aberto. `Tarefa.para_wire` não o inclui, então ele não aparece no card, no artifact nem em nenhuma resposta ao cliente A2A.

---

## Decisões técnicas

### Como o `requestState` é protegido

O selo é feito pelo `RequestStateBoundary` do próprio SDK (MCP 2.4.1): **AES-256-GCM**, com a chave derivada do `REQUEST_STATE_SECRET` por HKDF-SHA256. O handler devolve o estado em texto claro e o boundary sela na saída e verifica na entrada — o servidor nunca chama a criptografia à mão.

Tokens são **cifrados, não apenas assinados**: o cliente não lê o conteúdo. O envelope carrega, sob a tag de autenticação, a versão do formato, o `kid` (fingerprint da chave, para rotação), o instante de emissão e o de expiração, além de três vínculos:

- **método** — o token só vale para o método que o emitiu;
- **alvo + digest dos argumentos** — o token só vale para a mesma tool com os **mesmos argumentos**;
- **audience** — o nome do serviço, para que estado emitido por outro serviço com as mesmas chaves não seja aceito.

O último vínculo é o que faz o critério "argumentos adulterados no retry não tomam efeito" sair de graça: se o cliente trocar qualquer argumento entre a pergunta e o retry, o digest não bate e o servidor rejeita com `-32602`, antes de qualquer lógica de domínio. O digest cobre apenas `arguments` (e não `inputResponses`), então o retry legítimo passa normalmente.

Um `requestState` adulterado, expirado ou selado com outra chave falha na verificação e vira `-32602` com a mensagem `Invalid or expired requestState`.

### Por quanto tempo ele vale

**15 minutos** (900 s), dentro da faixa exigida de 5 a 30 minutos. O TTL é o campo `exp` do envelope; passado ele, o servidor recusa. Ajustável por `REQUEST_STATE_TTL_SECONDS`.

### Onde fica o estado

- **Servidor MCP:** o `requestState` carrega tudo o que o servidor precisa para reconstruir o pedido — sala, início, fim, responsável, a pergunta feita e a resposta. **Nada é guardado em memória entre o `input_required` e o retry.** Por isso um retry apresentado depois de o processo ser reiniciado funciona: o estado viajou no token, não no processo. As reservas, sim, ficam em memória e não sobrevivem a um restart — o enunciado permite.
- **Agente:** o `requestState` fica guardado no campo `Tarefa.request_state`, indexado pelo id da Task, em memória. O agente **não** reconstrói o pedido a partir dele, apenas o devolve.

### Versão do Python: o SDK exige 3.11, não 3.10

O enunciado pede Python "3.10 ou superior" para o pacote `mcp`. Na versão alinhada à revisão `2026-07-28` (**2.4.1**), o SDK e seus pares exigem **3.11 ou superior**. Evidência, direto do campo `Requires-Python` dos metadados das distribuições instaladas:

```
mcp-2.4.1:        >=3.11
mcp_types-2.4.1:  >=3.11
starlette-1.11.2: >=3.11
uvicorn-0.58.0:   >=3.11
```

O `requires-python` do `pyproject.toml` reflete a realidade (`>=3.11`); fixá-lo em `>=3.10` faria o `pip` recusar a instalação num ambiente 3.10. Não é algo que se contorne reescrevendo o protocolo — a alternativa seria descer para uma linha do SDK que não expressa MRTR. A entrega foi verificada em **Python 3.11 e 3.14**.

### Outras decisões

- **A capability de elicitation é declarada com um callback que falha de propósito.** No SDK, `elicitation_capabilities` não tem efeito sem um `elicitation_callback`. Como o agente dirige o MRTR à mão (via `session.call_tool(..., allow_input_required=True)`, que devolve o `input_required` cru), o callback nunca deve ser chamado — e ele levanta `ElicitacaoNaoEsperada` se for, para que o ciclo jamais feche silenciosamente em vez de pausar a Task. O comentário no topo de `agente/host_mcp.py` registra o porquê.
- **`stateless_http=True` e `json_response=True`** no transporte: sem sessão e sem SSE, como o modelo exige. Todo request é auto-contido.
- **Streamable HTTP, não stdio:** o agente fala com o servidor por HTTP, como um cliente MCP de verdade. Nenhuma tool é importada entre os dois processos.
- **O agente não implementa regra de negócio de sala.** Conflito, política e cálculo de alternativas são decisão do servidor MCP; o agente apenas traduz protocolo.

---

## Saída do validador

Última execução, com os dois processos recém-iniciados, terminando com código de saída `0`:

```
trace-id desta execucao: f867d2cade21380732e75fd29108f421
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```

### Evidências no stderr do servidor MCP

Com o trace-id `f867d2ca...` da execução acima, o stderr mostra (recortado, com os ids truncados):

```
[central-de-salas] method=tools/list id=1 alvo=- traceparent=00-f867d2cade21380732e75fd29108f421-...-01
[central-de-salas] method=resources/read id=2 alvo=politica://uso traceparent=00-f867d2cade21380732e75fd29108f421-...-01
[central-de-salas] method=tools/call id=3 alvo=reservar_sala traceparent=00-f867d2cade21380732e75fd29108f421-...-01
[central-de-salas] method=tools/call id=4 alvo=reservar_sala traceparent=00-f867d2cade21380732e75fd29108f421-...-01
```

Três coisas se leem daí:

1. O **`tools/list` vem antes do primeiro `tools/call`** de uma Task — as tools são descobertas em runtime, não carregadas de uma lista fixa. Todos os requests do agente (descoberta, resource e chamadas) carregam o mesmo `trace-id`, que é o que o cliente A2A mandou no header.
2. O **`traceparent` do header A2A chega ao servidor MCP** com o mesmo `trace-id` que o validador imprimiu na primeira linha.
3. O **par da reserva que passou pela pausa** é `id=3` (pedido original, que voltou `input_required`) e `id=4` (retry, com `inputResponses` e o `requestState`): **ids diferentes**, porque são requests independentes.

Para localizar o par no seu próprio stderr:

```bash
grep -o "method=tools/call id=[0-9]* alvo=reservar_sala" <stderr-do-servidor-mcp>
```

---

## Estrutura da entrega

```
.
├── README.md              este arquivo
├── pyproject.toml         dependências travadas
├── dados/                 (do starter, não alterado)
├── validador/             (do starter, não alterado)
├── exemplos/              (do starter, não alterado)
├── servidor-mcp/
│   └── servidor.py        servidor MCP: tools, resource, MRTR e o resolver
└── agente/
    ├── agente.py          servidor A2A: card, SendMessage, GetTask, Tasks e a ponte
    └── host_mcp.py        host MCP: descoberta, resource e o retry do ciclo
```
