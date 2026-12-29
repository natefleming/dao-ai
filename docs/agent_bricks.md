# Agent Bricks Integration

dao-ai builds on the `databricks-agentbricks` package (Agent Bricks 2.0) for
managed conversation state, long-term memory, memory distillation, and the
durable invocation runtime. Each piece is opt-in and configured in YAML.

| Feature | Config | Targets |
|---|---|---|
| Session Store checkpointer | `memory.checkpointer.session_store` | Apps, Model Serving |
| Memory tools (`remember`, `recall`, `forget`, `list_memories`) | tool `type: agentbricks_memory` | Apps, Model Serving |
| Memory distillation pipeline | `session_store.memory_pipeline` | provisioned at deploy |
| Store provisioning and grants | automatic at deploy | Apps, Model Serving |
| Durable runtime (`DurableAgentServer`) | `app.durable_runtime` | Apps |

Examples: [`examples/05_memory/session_store_persistence.yaml`](https://github.com/natefleming/dao-ai/blob/main/examples/05_memory/session_store_persistence.yaml)
and [`examples/18_background_agents/durable_runtime.yaml`](https://github.com/natefleming/dao-ai/blob/main/examples/18_background_agents/durable_runtime.yaml).

## Session Store checkpointer

```yaml
memory:
  checkpointer:
    name: sessions
    session_store:
      name: my-agent-sessions        # 3-55 chars: lowercase letters, digits, hyphens
      create_if_missing: true        # default
```

Thread state is persisted in a Databricks Session Store. Each new session records
an owner, which a memory pipeline uses to decide whose memory to distill it into.
On Databricks Apps the owner is the Apps-authenticated caller (by email); on Model
Serving and wherever no verified caller exists it falls back to the thread id. A
`user_id` / `actor_id` in the request body sets the owner only for local runs.

## Memory tools

```yaml
tools:
  memory:
    name: memory
    function:
      type: agentbricks_memory
      store: my-agent-memory
      tools: [remember, recall]      # optional subset; omit to bind all four
      # actor: team-memory           # optional: one partition shared by all callers
```

`remember` stores a fact, `recall` searches (BM25 full text), `forget` removes a
fact, and `list_memories` lists what is stored. Memories belong to an *actor*.
Setting `actor` makes one partition that every caller shares. With `actor`
omitted, each request uses the caller's **verified** identity, so every user of
a multi-user app has their own memories:

| Runtime | Identity used |
|---|---|
| Databricks Apps | the user the Apps proxy authenticated, by email (`x-forwarded-email`) |
| Model Serving | the OBO user (the endpoint needs an on-behalf-of resource) |
| Local / notebook | `user_id` / `actor_id` from the request, else the current identity |

A `user_id` / `actor_id` sent in the request body is ignored on Apps and Model
Serving, because any caller can put any value there. When no verified identity
exists (for example Model Serving without OBO), the memory tools refuse the call
instead of using a shared partition. Set `allow_client_identity: true` to accept
the request's `user_id` in that case; only do this when every caller is a trusted
backend, since any caller can then read and write any user's memories.

## Memory distillation pipeline

```yaml
session_store:
  name: my-agent-sessions
  memory_pipeline:
    memory_store: my-agent-memory
    trigger: always-on               # always-on | scheduled (~24h) | manual
    model: system.ai.claude-sonnet-5-5   # optional; service default otherwise
    instructions: |
      Keep durable user preferences only. Never store secrets.
```

A server-side Agent Bricks ("Dreamer") pipeline distills the Session Store's
conversations into the Memory Store, so `recall` finds facts the user never
explicitly asked the agent to remember. The LangGraph checkpointer stores opaque
checkpoint data that pipelines cannot read, so when a store has a
`memory_pipeline` dao-ai also appends each turn's user and assistant text to the
session as plain message items (tool calls and results are not copied). At
deploy dao-ai creates the pipeline,
or reconciles the trigger, model and instructions of the pipeline that already
links the two stores. Fields left unset are not changed on the server.

## Store provisioning and grants

At deploy time, for every Session Store and Memory Store the config references,
dao-ai:

1. creates the store when it does not exist (`create_if_missing: false` opts out),
2. grants the runtime identity WRITE (the App's service principal, or the Model
   Serving endpoint's `app.service_principal`), and
3. creates or reconciles declared memory pipelines.

This needs `app.manage_permissions: true` (the default). The deploying identity
must have created the stores or be a workspace admin to grant. Every step is
best effort: failures are logged with a fix and never fail the deploy. A memory
tool without `store` resolves `AGENT_MEMORY_STORE` at runtime and is not
provisioned.

## Durable runtime

```yaml
resources:
  databases:
    runtime_db: &runtime_db
      name: durable-runtime-db
      project: my-lakebase-project   # autoscaling Lakebase

app:
  durable_runtime:
    runtime_store: *runtime_db       # omit for in-memory (development only)
    schema_name: my_agent_runtime    # optional; default agentbricks_runtime_<app name>
    recovery: true
    allowed_origins: []              # exact browser origins for CORS
```

The App is served through the Agent Bricks `DurableAgentServer`. The standard
`/invocations` route, chat UI and dao-ai routes are unchanged, and the durable API
is added alongside them:

| Route | Purpose |
|---|---|
| `POST /api/invocations` | Run an invocation: synchronous, `stream: true` (SSE), or `background: true` (202 + `status_url`) |
| `GET /api/invocations/{id}` | Status and result |
| `GET /api/invocations/{id}/events?after=N` | Replay or reconnect to the event stream |

```json
{"id": "6f1c2a9e-0c55-4c2a-9a52-2b5d2f6b8a10",
 "session_id": "case-123",
 "input": {"input": [{"role": "user", "content": "Summarize the open issues"}]},
 "background": true}
```

- **Idempotency.** The client-chosen `id` is an idempotency key. Resending it
  returns the stored result; resending it with a different body returns 409. A
  failed invocation stays failed under its id, so retry with a new id.
- **Sessions.** `session_id` is the dao-ai `thread_id`. Invocations sharing it run
  in order.
- **Schema.** Runtime tables live in `schema_name`, by default
  `agentbricks_runtime_<app name>`. A Postgres schema and its tables belong to
  the identity that created them, so apps sharing a database each need their
  own, and changing the identity the runtime connects as (for example adding
  service-principal credentials to `runtime_store`) needs a new `schema_name`.
- **Durability.** With `runtime_store`, results and events survive restarts and
  redeploys, and any replica can serve polling and replay. Without it, state is
  kept in process memory and the App runs a single worker.
- **Recovery.** With `recovery: true`, interrupted service-principal invocations
  are replayed on another worker. Replay is at-least-once: tools with side
  effects should be idempotent, and with a persistent checkpointer the
  interrupted user turn can appear twice in the thread history.
- **On-behalf-of-user.** When the config uses OBO resources, every request must
  carry the forwarded user token (Apps does this). The token is held in memory for
  the first attempt only and never written to the runtime store, so OBO
  invocations are not recovered (`MCP_USER_AUTH_RECOVERY_UNSUPPORTED`). Event
  replay is scoped to the user who made the request.
- **Tracing.** Each invocation runs under a `durable_invocation` span tagged with
  `agentbricks.invocation_id` and `agentbricks.attempt`, so recovery attempts are
  visible in MLflow traces.

`app.background` is a different feature: it adds kickoff, poll and cancel to
`/invocations` and works on Model Serving too. See
[Background Agents](background_agents.md).
