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

1. In **Admin Settings > LLM Endpoints**, add a provider base URL reachable from the worker. Enable the API format you need, enter the model and optional API key, then enable and save the endpoint.
2. Select the endpoint for the feature and save the assignments. A blank assignment inherits a compatible default endpoint. If the default supports only Decisions, explicitly assign a vision-capable endpoint for **Image descriptions**. A bot’s **LLM endpoint** selection takes precedence over both.
3. **Image2Text** defaults to **llm-bot** and sends stored images to the assigned vision model. To use **Media Miner API**, select it under **Captioning API** and enter its base URL and account credentials.
4. Check the endpoint health in Admin, then run the bot on a selected story. Verify the generated image description or sentiment attributes in Assess.

For sentiment, enable **Decisions** and select **System One (vLLM / llama.cpp)**, **OpenRouter**, or **OpenAI** and a supported Decisions model. An endpoint can also enable generative formats with separate models. Sentiment always runs in realtime.

When upgrading from generative sentiment, finish pending jobs and pipelines on the previous workers, including outstanding OpenRouter batches. Assign a compatible Decisions endpoint to sentiment and check any per-bot override before starting new runs. Restart interrupted work as a fresh run.

See [Bots](../admin/bots.md) for scheduling and bot settings.
