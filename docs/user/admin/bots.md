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
| Image2Text | Describes stored News Item images using Media Miner or an assigned vision model. |
| Sentiment Analysis Bot | Adds a sentiment category and score to News Items using realtime Decisions. |
| Topic Classifier | Assigns a topic to each News Item and derives the most common topic for the Story. |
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

Configure providers and feature assignments in **Admin Settings → LLM Endpoints**. A bot’s **LLM endpoint** overrides its feature assignment and the shared default. See [LLM-backed bots](../getting-started/08_llm-bot.md).

## Image descriptions

Create an **Image2Text** bot and choose its **Captioning API**. The default **llm-bot** sends saved images to the vision model assigned to **Image descriptions**. For **Media Miner API**, enter the service URL, username, and password. Use HTTPS across untrusted networks.

**Maximum image TLP** limits which stories can send images to that provider. The default allows CLEAR and GREEN. Select **Run after collector** to fill missing descriptions after collection. Analysts can also [regenerate captions in Assess](../assess/_index.md#news-item-images).

## Sentiment output

The Sentiment Analysis Bot writes these News Item attributes:

- `sentiment_score`
- `sentiment_category`

The story editor displays the sentiment status when these attributes are present.

## IntelOwl enrichment

The [IntelOwl enrichment guide](intelowl.md) covers required analyzers, bot configuration, and viewing CTI results.
