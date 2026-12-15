---
title: "Connectors"
description: "Push stories to MISP or pull articles from another Taranis AI instance."
weight: 6
---

Open **Admin → Processing and integrations → Connector**. Choose **New Connector**, enter a name and select a type. Even admins need **Config connector access** and the relevant **create**, **update** or **delete** permissions.

![Connector configuration](../images/admin_connectors.png)

## MISP Connector

This experimental connector publishes stories as MISP events. The [Event Report](https://www.circl.lu/doc/misp/create-event-report/) contains the story description. To edit stories and articles in MISP, [import](https://www.misp-project.org/2021/03/17/MISP-Objects-101.html/) the [Taranis object definitions](https://github.com/taranis-ai/taranis-ai/tree/master/src/worker/worker/connectors/definitions/objects).

- Set `URL`, [`API_KEY`](https://www.circl.lu/doc/misp/automation/#automation-api) and `ORGANISATION_ID`. Verify the organization before sharing.
- Enable `SSL_CHECK` for certificate verification. It defaults to off.
- Configure [`DISTRIBUTION`](https://www.circl.lu/doc/misp/best-practices/#setting-distribution) and [`SHARING_GROUP_ID`](https://www.circl.lu/doc/misp/using-the-system/#create-and-manage-sharing-groups) as needed.
- Optional settings include `REQUEST_TIMEOUT` (5 seconds), `USER_AGENT`, `PROXY_SERVER`, `USE_GLOBAL_PROXY`, `ADDITIONAL_HEADERS` and `REFRESH_INTERVAL`.

### Usage of the MISP Connector

With **Connector user access**, select **Share to Connector** in Assess. Resolve pending proposals before sharing updates. Other organizations receive proposals for review. For your own events, you can enable [MISP auto-update](../assess/misp-auto-update.md).

![Share a story from Assess](../images/assess_share_to_connector.png)

## Taranis AI Connector

You can create one Taranis AI connector per instance. It starts **Off** and requires **Admin Operations**. Setting the provider URL or managing credentials also requires **Config connector update**.

### Provider

1. Select **Provider** and save a non-default OSINT source group. **Every credential grants access to the entire published group, including restricted TLP material.** Check MISP events and Request Tracker tickets for sensitive or duplicate content.
2. Reopen the connector and **Issue credential** for each subscriber. Copy it once and share it privately. Without JavaScript, retry a failed display within 60 seconds. After that, revoke and reissue.

Use a dedicated provider. Subscribers can see report titles and IDs stored on shared stories. These labels do not create reports or link stories to local reports.

Every article’s source must belong to the group at publication and download. Regrouping or deleting an article can hide the entire snapshot from later downloads. Deleting the group pauses downloads. Revocation leaves downloaded copies intact.

Pulling MISP content is **best effort**. MISP synchronization and recovery are outside the scope of this connector. MISP articles may arrive incomplete or fail to transfer.

### Subscriber

1. Enable the `connectors` worker queue and RQ cron. Select **Subscriber** and enter the credential and final base URL, including any deployment path. Both HTTP (plaintext) and HTTPS (TLS) are supported. Redirects fail.
2. Leave **Initial history in days** blank for all history, enter a positive number for whole stories with an article collected in that window, or enter zero to start at the first pull. That pull fixes the URL and history setting.
3. Set **Sync interval in minutes** and save. Reopen to check **Last successful sync** or run **Sync now**. You can follow the initial and manual pulls in **My Tasks** while they are queued or running.

### What arrives

Delivery is **best effort**. With post-collection bots enabled, the provider gives each story up to five minutes after collection or an update for enrichment. Other stories can go out immediately. Slow or missed jobs can leave a copy partially enriched. The history window still uses collection dates.

Articles published together keep their order and dates. Later additions arrive separately. Provider edits and deletions leave local copies intact. Snapshots keep HTTP and HTTPS article links. They omit captured images, collector URLs, integration controls, invalid enrichment records and tags with names or types over 255 characters.

The provider skips stories it cannot validate. The subscriber skips a whole story if a source is missing or if its ID or an article’s ID or hash already exists locally. Both log skipped story IDs and continue the pull.

All history settings include the group and read-only sources. If a name is taken, the subscriber appends the provider’s ID and, if needed, a number. Subscribers cannot delete a mirrored group. Manual articles use local Manual permissions.

### Recovery and removal

- After a queue outage, restore the queue and use **Sync now** for subscribers or save **Off** or **Provider** again.
- If **My Tasks** reports that the subscription changed during a pull, use **Sync now** to retry with the latest settings.
- If another write interrupts a pull, the next pull resumes from the last saved position. Oversized pages retry with 10 records, then one. After a successful retry, the worker requests 50 records again. If a single record is still too large, raise the limiting proxy or Core request size.
- Save **Off** before deleting. Deletion revokes credentials and clears the subscriber secret but retains copies, publication history, URL and progress. Protect backups. Subscribers store the credential itself and providers store a digest.
