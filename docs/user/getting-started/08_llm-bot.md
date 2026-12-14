---
title: "LLM-backed bots"
description: Choose an inference provider and model for each bot.
weight: 8
---

Workers send selected content to the configured provider through the bundled llm-bot library. Use HTTPS across untrusted networks.

| Feature | Required API |
| --- | --- |
| Summaries, titles, named-entity recognition, clustering | Responses or Chat Completions |
| [Image descriptions](../admin/bots.md#image-descriptions) with llm-bot | Responses or Chat Completions with vision support |
| Sentiment and topic classification | Realtime Decisions, even on a batch endpoint |

## Configure a provider

1. In **Admin Settings → LLM Endpoints**, enter a URL reachable from workers and an optional API key. Choose a model per enabled format. OpenRouter batch images require both batch and vision support.
2. Enable and save the endpoint. Workers use the bot’s **LLM endpoint** first, then its feature assignment, then the shared default.
3. Check endpoint health, run the bot on a story, and verify the result in Assess.

For **Decisions**, select **OpenRouter** (automatic URL), **System One (vLLM / llama.cpp)** (`/systemone`), or **OpenAI** (`/decisions`). For a custom path on the latter two, override the full inference URL.
