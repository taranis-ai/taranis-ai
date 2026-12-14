---
title: "Connectors"
description: "Share stories with MISP or exchange articles between Taranis AI instances."
weight: 6
---

[Push stories to MISP](#misp-connector) or [pull articles from Taranis AI](#taranis-ai-connector).

Open **Admin → Processing and integrations → Connector**. Select a connector to edit it or choose **New Connector**, enter a name and select its type. Grant **Config connector access** and the appropriate **create**, **update** or **delete** permissions explicitly, including for admins.

![Connector configuration](../images/admin_connectors.png)

## MISP Connector

The experimental [MISP connector](https://github.com/taranis-ai/taranis-ai/blob/master/src/worker/worker/connectors/misp_connector.py) publishes stories as events with an [Event Report](https://www.circl.lu/doc/misp/create-event-report/) containing the description and summary. To edit stories and articles in MISP, [import](https://www.misp-project.org/2021/03/17/MISP-Objects-101.html/) the [Taranis object definitions](https://github.com/taranis-ai/taranis-ai/tree/master/src/worker/worker/connectors/definitions/objects).

- Set `URL`, [`API_KEY`](https://www.circl.lu/doc/misp/automation/#automation-api) and your MISP `ORGANISATION_ID`. Verify the ID before sharing.
- Enable `SSL_CHECK` for certificate verification. It defaults to off.
- Set [`DISTRIBUTION`](https://www.circl.lu/doc/misp/best-practices/#setting-distribution) and [`SHARING_GROUP_ID`](https://www.circl.lu/doc/misp/using-the-system/#create-and-manage-sharing-groups) as needed.
- Optional settings include `REQUEST_TIMEOUT` (5 seconds), `USER_AGENT`, `PROXY_SERVER`, `USE_GLOBAL_PROXY`, `ADDITIONAL_HEADERS` and `REFRESH_INTERVAL`.

### Usage of the MISP Connector

With **Connector user access**, choose **Share to Connector** in a story’s Assess menu. Resolve pending proposals before sharing updates to avoid overwriting the original event. For another organization’s event, sharing submits a proposal for the owner to review. For your own events, you can enable [MISP auto-update](../assess/misp-auto-update.md).

![Share a story from Assess](../images/assess_share_to_connector.png)

## Taranis AI Connector

Each instance supports one Taranis AI connector, initially **Off**. It requires **Admin Operations**. Issuing or revoking credentials and setting the provider URL also require **Config connector update**.

### Provider

Drain pre-upgrade jobs before publishing. The first snapshot cannot be replaced.

1. Choose **Provider**, select a non-default OSINT source group and save. **Credentials grant access to all published content, including restricted TLP material.** Check MISP events and Request Tracker tickets for private data and potential duplicates.
2. Reopen the connector and **Issue credential** for each named subscriber. Copy it once and deliver it privately. Without JavaScript, Redis holds it for 60 seconds. Reload within that minute on error. If the page expires, revoke and reissue the credential.

Every article in a story must belong to the group at publication and download. Removing a source or grouping with private articles withholds affected snapshots until eligible again. Deleting the group pauses downloads. Revoking access never recalls downloaded copies.

### Subscriber

1. Enable the `connectors` worker queue and RQ cron. Choose **Subscriber** and enter the credential and final HTTPS base URL, including any deployment path. Workers verify certificates and reject redirects. HTTP exposes credentials and content in plain text.
2. Set **Initial history in days**. Blank includes all history. A number selects stories with any article collected in that window. Zero starts at the first pull, so it can miss articles collected after saving. The first pull fixes the URL and history setting.
3. Set **Sync interval in minutes** and save to start pulling. Reopen the connector to check **Last successful sync** or run **Sync now**.

### What arrives

The group and sources accompany every history selection. Imported sources are read-only. Manual articles use the local Manual source and its existing permissions.

The provider publishes new articles on the next pull after enrichment ends, even if it fails. The wait expires after 24 hours. Articles published together retain their order, dates, tags and enrichment. Later additions arrive separately. Provider edits and deletions leave local copies intact. Snapshots omit collector URLs, integration controls and tags with names or types over 255 characters.

### Recovery and removal

- **Sync stopped** — Resolve the reported ID, source/group name, key or article hash conflict. For a single oversized record, raise the limiting proxy or Core request size. **Sync now** resumes from the last saved position.
- **Schedule removal failed** — Restore the queue and save **Off** or **Provider** again.
- **Removal** — Save **Off** before deleting. Deletion revokes issued credentials and clears the subscriber secret. Copies, publication history, provider URL and progress survive. Protect databases and backups. The provider stores a digest. The subscriber stores the credential itself.
