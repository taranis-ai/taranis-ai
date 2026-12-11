---
title: Chat settings
description: Configure the LLM provider used by analyst Chat.
weight: 9
---

Enable [Chat in the deployment](../getting-started/09_chat.md), then configure its provider in **Admin Settings → LLM Endpoints**.

## Configure the provider

1. Enable a realtime endpoint with a Responses or Chat Completions model that supports function calling.
2. Assign that endpoint to **Chat**, or choose **Use default** to inherit the shared endpoint. Save the assignments.
3. Under **Admin Settings → Chat**, set **Maximum stories per answer** (1–20, default 5). This limits how many story summaries the provider receives for one answer.

See [LLM-backed bots](../getting-started/08_llm-bot.md) for endpoint setup.

## Verify setup

1. Open **Chat** and confirm that the setup warning is gone.
2. Ask a general question to check that the provider returns an answer.
3. Ask for Stories on a topic present in your collection. Confirm that the answer includes **View N matching stories in Assess**, and open that link to check the filters and results.
4. Reopen the conversation from the history sidebar to check persistence.

If a request fails, check that the selected API format and model support function calling, that core can reach the base URL, and that the credentials are valid. See [Chat troubleshooting](../chat/_index.md#if-a-message-fails) for user-visible errors and [deployment requirements](../getting-started/09_chat.md#runtime-and-proxy-requirements) for Redis and timeout checks.

## Privacy and storage

Core sends the provider the current prompt, up to the latest 10 saved messages, the analyst-visible filter catalog, and accessible references to recent results. For search answers, it also sends up to the configured number of bounded Story summaries, including Story IDs, titles, and creation times. Searches enforce the analyst's source ACL and TLP restrictions.

Choose a provider and transport appropriate for this data. Responses requests set `store: false`; Chat Completions requests omit that option. The provider may still apply its own retention or abuse-monitoring policy.

Taranis stores conversations and answers in its database until the owner deletes them. Search metadata stores filters, the total count, and selected Story IDs; it does not store a separate copy of raw News Item content. Generated answers can themselves contain Story information.

Provider API keys are stored in the application database and omitted from serialized settings responses. Protect database access and backups. Disabling Chat preserves conversation history; it does not delete it.
