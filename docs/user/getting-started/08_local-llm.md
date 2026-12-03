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
  https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf
```

## Start the server

From the same directory, start the container with your model mounted read-only. Podman downloads the server image on first use. To use another GGUF model, change the filename after `$PWD/`. [llama.cpp container images](https://github.com/ggml-org/llama.cpp/blob/master/docs/docker.md)

```bash
podman run --rm --name taranis-local-llm \
  -p 127.0.0.1:8000:8000 \
  -v "$PWD/qwen2.5-1.5b.gguf:/models/chat.gguf:ro,Z" \
  ghcr.io/ggml-org/llama.cpp:server \
  -m /models/chat.gguf --alias local-chat --ctx-size 8192 --jinja --host 0.0.0.0 --port 8000
```

In another terminal, run `curl -fsS http://127.0.0.1:8000/health`. Once it returns `{"status":"ok"}`, connect Taranis. Leave the server running until you are done, then press Ctrl+C to stop it.

## Connect Taranis

1. Open **Admin Settings > LLM Endpoints > Add LLM Endpoint**. Name it `Local`, set **Endpoint state** to **Enabled**, and enter `http://127.0.0.1:8000/v1` as the **Provider base URL**.
2. Select only **Chat Completions**, enter `local-chat` as its model, and click **Add Endpoint**.
3. Select **Local** as the **Default endpoint** or assign it to a feature such as **Summarization**. Click **Save Assignments**.

If Core and the workers run in containers, start the model server with `--network <shared-network>` in place of `-p 127.0.0.1:8000:8000`, using their private network name. Set the provider URL to `http://taranis-local-llm:8000/v1` and check the endpoint health in **LLM Endpoints**.
