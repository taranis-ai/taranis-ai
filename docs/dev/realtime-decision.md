# Realtime Architecture Decision

- Status: implemented (PR #980). Report locks were later removed in [#1291](https://github.com/taranis-ai/taranis-ai/pull/1291).
- Original date: 2026-07-22
- Revised date: 2026-12-23
- Decision: replace the custom `sse-broker` with Centrifugo OSS, using its unidirectional SSE transport and the existing Redis.

The current contracts live in [Realtime Events](realtime-events.md). This page keeps the reasoning behind them.

## Decision

Realtime events are deliberately lossy hints. They tell the browser that authoritative state may have changed; they do not replace REST responses, PostgreSQL state or authorization checks. Clients tolerate missed, duplicate, delayed and reordered events and recover by fetching current state.

The previous broker sent every event to every connection, kept state in memory, could not share publications across replicas, accepted JWTs in the URL and permanently stopped publishing after repeated errors. The redesign reuses the existing Redis, ingress and deployment boundaries instead of adding Kafka, NATS or an event store.

## Options considered

| Option | Advantages | Disadvantages | Decision |
|---|---|---|---|
| Centrifugo OSS | Redis-backed horizontal scaling, channel routing, connect proxy, graceful shutdown, connection limits, Prometheus metrics, later WebSocket, presence and history | Another product and protocol to operate; Core keeps a bounded HTTP publication call | **Selected**, because richer realtime collaboration was expected within 12–18 months |
| Extend the Go broker | Small, efficient, plain SSE, fully controlled | Taranis would build Redis fan-out, routing, authorization, slow-client handling, metrics and collaboration itself | Fallback only if the roadmap returns to one-way invalidations |
| Python ASGI sidecar | Same language and release as Core | Still a custom realtime platform with its own async runtime | Rejected |
| Stream from Flask Core | No extra service | Long-lived connections compete with API capacity; WSGI fan-out fits poorly | Rejected |
| Mercure | SSE-native, standard browser API | Community hub is single-node; clustering is commercial | Rejected under the OSS-only baseline |
| Polling and HTMX only | Few moving parts | More backend load and latency; weak fit for collaboration | Kept only as degraded fallback |
| WebSocket-first Centrifugo | Matches future bidirectional collaboration | Bidirectional protocol and SDK before they are needed | Deferred |

## Targets

- 1,000 concurrent browser connections per deployment.
- 5 domain events per second sustained, bursts of 25 per second.
- Sub-second delivery under healthy conditions.
- No application workflow fails when realtime is unavailable.

Measurements, not speculative sharding, decide when more Centrifugo replicas or a dedicated Redis are needed.

## Non-goals

- Guaranteed or exactly-once delivery, an offline notification inbox, event sourcing, a transactional outbox or change-data capture.
- Channel history, client subscriptions or publishing, RPC, and presence outside the admin-only `global:events` count.
- Bidirectional collaboration, live cursors or cross-tab leader election.
- Using event payloads as authorization evidence or authoritative state.

## Failure behavior

| Failure | Required behavior |
|---|---|
| Publish timeout or error | Business transaction succeeds; event is dropped; warning logged; clients recover on a later event or reconnect |
| One Centrifugo replica exits | Clients reconnect with jitter to another replica; Redis fan-out continues |
| All replicas unavailable | REST keeps working; degraded notice after 15 seconds; no global polling |
| Redis unavailable to Centrifugo | Publications fail; readiness turns unhealthy; Core behaves as on publish failure |
| Missed or duplicate event | Handler refetches or coalesces; final state comes from REST |
| Expired or revoked authentication | Connection rejected or disconnected; no anonymous downgrade |
| Organization or role change while connected | Best-effort disconnect; channels recalculated on reconnect |
| Unsupported event schema version | Client logs once and resynchronizes |

## Deferred evolution

- Bidirectional collaboration: enable Centrifugo WebSockets and its JavaScript SDK as a separate architecture change with its own threat model. Do not send editing commands through the invalidation envelope.
- Redis Streams or a PostgreSQL outbox only if realtime becomes a correctness requirement or publication latency harms Core.
- Centrifugo history only for a channel whose product behavior needs bounded replay.
- The Go broker remains the fallback if collaboration is abandoned and Centrifugo's operating cost proves disproportionate, based on production measurements.
