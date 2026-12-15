---
title: "OSINT workflow"
description: General usage of Taranis AI
weight: 2
---

## Functionalities

1. [Create OSINT Sources](#1-create-osint-sources)
1. [Add word lists](#2-add-word-lists)
1. [Adapt word list's functionality](#3-adapt-word-lists-functionality)
1. [Enable include/exclude list filtering](#4-enable-includeexclude-list-filtering)
1. [Bot selection](#5-bot-selection)
1. [Collect Sources](#6-collect-sources)

## 1. Create OSINT Sources

Create a source by choosing a collector, URL and content location, or import sources from JSON. See [initial setup](../getting-started/01_deployment.md#initial-setup) for starter feeds.

Enable **Optional settings → Collect images (experimental)** on RSS, Simple Web or Mastodon to [view and search images in Assess](../assess/_index.md#news-item-images).

![osint_sources](../images/osint/osint-sources.png)

## 2. Add word lists

Create word lists or import them from JSON.

![wordlists](../images/osint/wordlists.png)

## 3. Adapt word list's functionality

Choose **Collector Includelist** to accept matches, **Collector Excludelist** to reject them or **Tagging Bot** to tag them. The combined option both includes and tags matches.

![wordlist_usage](../images/osint/wordlist_usage.png)

## 4. Enable include/exclude list filtering

Add lists to the default source group. Collectors store only items that pass the filters.

![source_groups](../images/osint/source_groups.png)

## 5. Bot selection

Choose [bots](bots.md) to enrich collected stories. Enable **Run after collector** and set the order in the run-order editor. For example, run IOC before [IntelOwl](intelowl.md) so it has indicators to enrich.

![bot_selection](../images/osint/bot_selection.png)

## 6. Collect Sources

Collect one source or choose **Collect All**.

![collect_sources](../images/osint/collect-sources.png)
