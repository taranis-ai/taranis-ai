---
title: Run a local model with llama.cpp
description: Mount a GGUF model in a CPU container and connect Taranis to it.
weight: 8
---

Run a model on your CPU for a Taranis development instance. The commands assume Core and the workers run on the host. Docker users can substitute `docker` for `podman`.

## Download a model

In the directory where you want to keep the model, download [Qwen2.5 1.5B Instruct](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF) (1.12 GB).

```bash
curl -fL -o qwen2.5-1.5b.gguf \
  https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/91cad51170dc346986eccefdc2dd33a9da36ead9/qwen2.5-1.5b-instruct-q4_k_m.gguf
```

## Start the server

From the same directory, start the container with your model mounted read-only. Podman downloads the server image on first use. To use another GGUF model, change the filename after `$PWD/`. [llama.cpp container images](https://github.com/ggml-org/llama.cpp/blob/master/docs/docker.md)

If Core and the workers run in containers, replace the port mapping below with `--network <shared-network>`, using their private network name. Use `http://taranis-local-llm:8000/v1` as the provider URL and check health in Taranis.

```bash
podman run --rm --name taranis-local-llm \
  -p 127.0.0.1:8000:8000 \
  -v "$PWD/qwen2.5-1.5b.gguf:/models/chat.gguf:ro,Z" \
  ghcr.io/ggml-org/llama.cpp:server-b12949 \
  -m /models/chat.gguf --alias local-chat --ctx-size 8192 --jinja --host 0.0.0.0 --port 8000
```

For the host setup, run `curl -fsS http://127.0.0.1:8000/health` in another terminal. Once it returns `{"status":"ok"}`, connect Taranis.

## Connect Taranis

1. Open **Admin Settings > LLM Endpoints > Add LLM Endpoint**. Name it `Local`, set **Endpoint state** to **Enabled**, and enter `http://127.0.0.1:8000/v1` as the **Provider base URL**.
2. Select only **Chat Completions**, enter `local-chat` as its model, and click **Add Endpoint**.
3. Assign **Local** to **Summarization and titles**, or choose it as the **Default endpoint** for features that inherit the default. Click **Save Assignments** and check the health indicator for **Local** once a worker has run the probe.

To use analyst Chat, also set `CHAT_ENABLED=true` in the Core and frontend `.env` files, restart both services, and select **Local** for **Chat**.

When you finish, disable **Local** to pause its checks and assigned jobs, then press Ctrl+C in the server terminal. The downloaded model stays on disk for the next run.
