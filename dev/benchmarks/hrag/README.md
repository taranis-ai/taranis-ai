# FalkorDB and Neo4j on an HRAG chat turn

The runner signs in to Core and times an HTTP `POST /api/chat/conversations` in HRAG mode, from request to the complete persisted, cited answer. Each backend receives the same accepted extraction revisions, pgvector chunks, user, prompts and result limits. The timer includes HTTP model calls, Assess filters, source permissions and TLP checks, content fingerprints, graph traversal, vector ranking, synthesis, citation reauthorization and serialization. A second timer measures the production graph search including parameter preparation, network and decoding.

## Results on Apple M4 Pro

The [raw samples](results-m4-pro.json) cover 110,000 stories, 111,358 NewsItems and 82,439 projected relationships. This run used the scripted HTTP provider. Each cell is the median of five sequential warm requests, with one warm-up per case and backend. Both engines returned exactly the same ordered citation references on every turn.

| Prompt scope | Neo4j complete turn | FalkorDB complete turn | Neo4j graph call | FalkorDB graph call |
| --- | ---: | ---: | ---: | ---: |
| Unread ransomware stories (550 stories) | 2,164 ms | 2,221 ms | 59 ms | 74 ms |
| All ransomware stories (110,000 stories) | 23,158 ms | 23,951 ms | 323 ms | 283 ms |

FalkorDB took 56 ms longer (2.6%) on the narrow scope and 793 ms longer (3.4%) on the broad scope. Sample ranges overlap. The broad graph lookup was 40 ms faster on FalkorDB and occupied about 1.2% of its complete turn. Both engines spend most of the broad request outside the graph call, including walking authorized index records separately for extraction and embeddings.

The FalkorDB container reached readiness in 0.48 s and used 277 MB after the timed turns. Neo4j reached readiness in 5.45 s and used 787 MB. These are Podman container memory snapshots, including each configured cache. The application, pgvector, queue and provider are separate. On this workload FalkorDB saved about 510 MB of graph-service memory.

### Gemma answering in the same Podman VM

With local Gemma synthesis, **FalkorDB reduced the median complete turn from 32.38 s to 5.09 s (6.37×, 84.3% lower latency)**. The narrow request asked for one vulnerability and used one graph fact and one vector chunk. The filter, graph plan and embedding were fixed. llama.cpp used temperature zero with thinking disabled. The answer text and ordered evidence had identical digests on all 12 timed calls.

| Engine order | Neo4j complete turn | FalkorDB complete turn |
| --- | ---: | ---: |
| Neo4j first, three warm calls per engine | 32.59 s | 5.07 s |
| FalkorDB first, three warm calls per engine | 32.37 s | 5.10 s |

Across both orders, median graph time was 108 ms on Neo4j and 94 ms on FalkorDB. Median synthesis time was 29.90 s and 2.55 s respectively. The model shared the 7.7 GB Podman VM with the databases. In the first run, llama.cpp generated the same 59 tokens at about 2 tokens/s alongside Neo4j and 15–26 tokens/s alongside FalkorDB. The measurements locate the difference in inference. The smaller graph footprint plausibly reduced memory pressure. The scripted-provider run above measures the application with inference cost removed. Both result files include individual graph and synthesis timings and content digests. [Neo4j-first samples](results-m4-pro-gemma.json) · [FalkorDB-first samples](results-m4-pro-gemma-reverse.json)

With the local Gemma model and its default sampling and thinking settings, the first valid turn took 103 s on FalkorDB and 435 s on Neo4j. The two timed FalkorDB turns took 45 s and 84 s. The first timed Neo4j turn needed a citation repair and reached Core’s 540 s deadline (HTTP 504). The runner used for that exploratory attempt stopped there. Successful outputs used identical retrieved evidence. llama.cpp and the databases shared a 7.7 GB Podman VM with other development workloads. During the Neo4j warm-up the model cgroup counted 183,383 file-page refaults in a 21 s sample. This run cannot establish a typical database speed ratio.

## Reproduce

Run from the checkout root with Podman running. Use PostgreSQL's `pg_restore` when reading a backup. The runner starts and removes its own PostgreSQL/pgvector, Redis and graph containers using random passwords and loopback ports. It runs each graph with two CPUs and 2 GiB. The live Taranis services are independent.

```bash
work=$(mktemp -d)
bench=dev/benchmarks/hrag
uv sync --project src/core --frozen --all-extras
uv run --project src/core --frozen python "$bench/corpus.py" --stories 110000 \
  --backup "$HOME/taranis_stuff/dev_backup/database_backup.tar" "$work/items"
uv run --project src/core --frozen python "$bench/bench.py" "$work/items" --order falkordb neo4j > "$work/results.json"
```

Omit `--backup` to generate a deterministic synthetic corpus. Use `--order neo4j falkordb` to reverse the measured engine order. Use `--cases narrow` or `--cases broad` to run a single scope. For a smoke test, generate 600 synthetic stories and pass `--repeats 1`.

To measure a real answer model against identical evidence, use `--answer-url` with a Responses-compatible model. Core calls the same HTTP provider for filters, planning and three-dimensional embeddings. For synthesis the fixture passes the complete request and streamed response through to the model. This workload asks for one vulnerability using one graph reference and one vector chunk.

```bash
uv run --project src/core --frozen python "$bench/bench.py" "$work/items" \
  --cases narrow --order neo4j falkordb --repeats 3 --llama-no-thinking \
  --answer-url http://127.0.0.1:8000/v1 --model unsloth/gemma-4-E4B-it-GGUF
```

The llama.cpp flag sets temperature to zero, disables thinking and caps output at 256 tokens for this paired run. Omit it to exercise the model’s defaults. The runner records each synthesis call, including citation repairs, and the digest of each returned answer.

For fully model-generated filters, graph plans and answers, use `--chat-url` with a Chat Completions endpoint supporting tool calls and structured output. Embeddings still use the fixed fixture. Compare evidence digests before interpreting timings. The local Gemma model produced invalid filters or citation metadata on several such attempts, which Core rejected. The runner records failed live calls separately with their elapsed time and HTTP status where available. Medians use successful timed turns. Compare failure counts alongside latency.

## Workload and interpretation

- The backup supplies story membership and anonymized tag frequencies. The runner generates the article text, names, CVEs, extractions and one three-dimensional vector per item. One in 200 stories is unread. A common group called Demo appears in roughly one in 17 items. Edges connect document-scoped groups to shared CVEs using Core's entity identity rules.
- The controlled provider is the project's HTTP E2E fixture. It resolves the Assess filter, generates a one-hop graph plan, returns a query embedding and synthesizes citations. It makes both backends perform equivalent work. Absolute production response time will also depend on inference, chunk count and embedding dimensions.
- The stores load before the timer starts. FalkorDB 6.2.1 runs with AOF every second and its browser disabled. Neo4j Community 2026.10.2 uses a 256–512 MiB heap and a 256 MiB page cache. PostgreSQL 18 with pgvector 0.8.7 serves vectors and application records in both runs. All indexing settings apply to the disposable Core.
- The runner fails a controlled comparison on degraded retrieval, a missing cited answer, or a difference in ordered evidence. Raw JSON includes individual wall and graph-call times and evidence digests. The single-client run measures warm interactive latency.
