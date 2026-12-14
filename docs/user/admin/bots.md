---
title: "Bots"
description: "Bots enrich collected Stories and News Items in the background."
weight: 5
---

Bots run as worker jobs. They can be triggered manually, scheduled with `REFRESH_INTERVAL`, or run after collection when `RUN_AFTER_COLLECTOR` is enabled.

## Available bots

| Bot | Purpose |
| --- | --- |
| Analyst Bot | Adds configured attributes based on regular expression matches. |
| Grouping Bot | Groups News Items by regular expression matches. |
| Tagging Bot | Adds tags based on regular expression matches. |
| Wordlist Bot | Tags News Items with configured word lists. |
| IOC Bot | Detects indicators of compromise in News Items. |
| NLP Bot | Sends text to an NLP endpoint for named entity tags. |
| Story Clustering Bot | Sends Stories to a clustering endpoint and groups related items. |
| Summary Bot | Generates Story summaries and, optionally, Story titles. |
| Image2Text | [Captions saved images](#image-descriptions). |
| Sentiment Analysis Bot | Saves `sentiment_category` and `sentiment_score` per item for the story editor. |
| Topic Classifier | Labels each item by topic and each story by its most common topic. |
| IntelOwl Bot | Enriches IOC tags through an IntelOwl instance. |

Implementation details are available in the [worker bot source](https://github.com/taranis-ai/taranis-ai/tree/master/src/worker/worker/bots).

## Common settings

| Setting | Purpose |
| --- | --- |
| Name | Display name in the admin UI. |
| Description | Operator-facing description. |
| Type | Bot implementation to run. |
| Index | Execution order when multiple bots run after collection. |
| `RUN_AFTER_COLLECTOR` | Runs the bot after collector jobs. |
| `RUN_AFTER_BOTS` | Optional configured bot instances that must finish before this bot runs. |
| `REFRESH_INTERVAL` | Cron-like schedule, for example `0 */8 * * *`. |
| `REQUESTS_TIMEOUT` | HTTP timeout for calls to external bot services. |

Scheduled bots are handled by Redis/RQ. See [Background Jobs](../getting-started/07_background-jobs.md) for worker and scheduler health checks.

Use the bot run-order editor instead of entering `RUN_AFTER_BOTS` manually. Bot dependencies refer to configured bot instances, not bot types. The IntelOwl Bot depends on the IOC Bot so it can enrich extracted indicators.

## LLM-backed bots

See [provider setup and model requirements](../getting-started/08_llm-bot.md) for **Admin Settings → LLM Endpoints**.

## Image descriptions

Set **Image2Text → Captioning API** to **llm-bot** (default) for the assigned vision model. For **Media Miner API**, enter its URL, username, and password. Both receive saved images. Use HTTPS across untrusted networks.

**Maximum image TLP** defaults to CLEAR and GREEN. If the story or any item exceeds the limit, the bot skips the whole story. **Run after collector** fills missing captions. Analysts can [replace captions in Assess](../assess/_index.md#news-item-images).

## IntelOwl enrichment

The [IntelOwl enrichment guide](intelowl.md) covers required analyzers, bot configuration, and viewing CTI results.
