---
title: "LLM-backed bots"
description: Configure providers for summaries, titles, NER, clustering, image descriptions, sentiment, and topic classification.
weight: 8
---

Workers include the llm-bot library and call the inference provider selected in **Admin Settings > LLM Endpoints**. The worker sends the selected content to that provider.

| Feature | Required provider capabilities |
| --- | --- |
| Summarization and titles, named-entity recognition, story clustering | Responses or Chat Completions |
| Image descriptions with **llm-bot** | Responses or Chat Completions with a vision-capable model |
| Sentiment analysis, topic classification | Realtime Decisions with a supported model |

## Configure a provider

1. Open **Admin Settings → LLM Endpoints**. Enter a provider URL reachable from the worker, enable the required API format, and set its model and optional API key.
2. Enable and save the endpoint. Assign it to the feature or choose it as the shared default. A bot’s own **LLM endpoint** takes precedence.
3. Check endpoint health, run the bot on a story, and verify its output in Assess.

For OpenRouter batch image descriptions, choose a model that supports both images and batch requests. For sentiment and topic classification, enable **Decisions** and select a supported model. Both features run in realtime.

See [Bots](../admin/bots.md) for scheduling and captioning settings.
