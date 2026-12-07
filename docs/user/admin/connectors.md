---
title: "Connectors"
description: "Connectors are used to push information out of Taranis AI (experimental)"
weight: 6
---

Supported options:

- [MISP Connector](https://github.com/taranis-ai/taranis-ai/blob/master/src/worker/worker/connectors/misp_connector.py)
  - [Usage of the MISP Connector](#usage-of-the-misp-connector)

## MISP Connector

*The MISP connector is currently in an experimental stage. Please submit issues when you discover any problems or need support with its usage.*

> Until the [definitions of our MISP Objects](https://github.com/taranis-ai/taranis-ai/tree/master/src/worker/worker/connectors/definitions/objects) are not officially part of the MISP platform, feel free to import them manually (see [MISP Objects](https://www.misp-project.org/2021/03/17/MISP-Objects-101.html/)). This enables you to edit the objects of News Items and Story data directly in you MISP instances without Taranis AI.

MISP Connector enables Taranis AI to push Stories to [MISP](https://www.misp-project.org/) in the representation of MISP Events.

The created events contain automatically an [Event Report](https://www.circl.lu/doc/misp/create-event-report/) based on the Story content (currently it encompasses the Story description and Story summary, if you feel the Event Report would benefit extending with more information, please open a feature request for it [here](https://github.com/taranis-ai/taranis-ai/issues)).

First the user with administrative privileges needs to make sure, the permissions connected to Connectors usage are assigned appropriately, by default, they are not assigned to any user, not even the admins themselves. Then the Connector needs to be setup in the Admin section under the Connectors tab.

Explanation of individual permissions:

- Connector user access - ability to share a story to a Connector
- Config connector access - ability to access admin Connector configuration
- Config connector create - ability to create a Connector
- Config connector delete - ability to delete a Connector
- Config connector update - ability to update a Connector configuration

![admin_connectors](../images/admin_connectors.png)

- Required parameters:
  - URL: Base URL to the MISP instance (e.g. ```https://localhost```)
  - API_KEY: API key to access the instance (see [MISP Automation API](https://www.circl.lu/doc/misp/automation/#automation-api))
  - ORGANISATION_ID: ID of your organisation, usually starts with ID=1 (*It is very important that this value is correct, otherwise the tool will not work properly!*)

- Optional parameters:
  - SSL_CHECK: if enabled, the SSL certificate will be validated
  - SHARING_GROUP_ID: set to the ID of a sharing group, if you want to collect only one sharing group (see [Create and manage Sharing Groups](https://www.circl.lu/doc/misp/using-the-system/#create-and-manage-sharing-groups))
  - DISTRIBUTION: Integer value of the distribution of the created events (see [Setting distribution](https://www.circl.lu/doc/misp/best-practices/#setting-distribution) and [Creating an event](https://www.circl.lu/doc/misp/using-the-system/#creating-an-event))
  - REQUEST_TIMEOUT
  - USER_AGENT
  - PROXY_SERVER
  - ADDITIONAL_HEADERS
  - REFRESH_INTERVAL

  ### Usage of the MISP Connector

  To send a story to MISP, use the button "Share to Connector" in Story options in Assess. When an update to the Story is later on made, it is recommended to share the change immediately, you need to do this manually like the first time.

  > Before a Story is pushed repeatedly to update the MISP event, it is important to check if any proposals are pending in the MISP event, as it would override the original content of it and would make it difficult to resolve the proposals correctly.

  ![assess_share_to_connector](../images/assess_share_to_connector.png)

  When a Story is collected, that is not owned by your configured organisation, it is possible to update it in Taranis AI and by using the same "Share to Connector" button in the Story options a proposal to the event is created. Then the owning organisation should review this proposal, and approve or reject the changes.

## Taranis AI Connector

An administrator with **Admin Operations** opens **Admin → Connectors → Taranis AI Connector**. Select one mode per instance. The provider serves read requests. Only subscribers open connections.

1. On the gathering instance, select **Provider** and save. Issue a named credential for each subscriber and deliver it privately. Each credential grants access to the entire feed, including restricted TLP content. Revoke a credential here to stop future downloads.
2. On each receiving instance, select **Subscriber**. Enter the provider’s HTTPS base URL, including any deployment base path, and its credential. The subscriber worker must trust the provider’s TLS certificate.
3. Choose **Initial history in days**. Leave it blank for all eligible history, use 0 for newly published articles, or enter a lookback. If any article was collected within the window, the subscriber receives its complete story. Every selection includes the source and group catalog.
4. Choose **Sync interval in minutes** and save. The first pull starts immediately. Enable the connectors worker queue and the deployment’s RQ cron process for recurring pulls. **Sync now** also runs on demand. Check the last successful sync or the error displayed on this page.

The feed excludes MISP and Request Tracker (RT) sources. A story containing any MISP or RT article or integration marker is excluded in full, including its summary, tags and enrichment. A story is also withheld if an article's source has been deleted and its provenance can no longer be verified. Source groups list only eligible members.

The provider publishes each eligible article once, after successful post-collection enrichment when bots are configured. Articles first published together arrive as one story with their original order, timestamps, tags and enrichment. A new article that later joins an already published cluster arrives in a separate story.

Imported stories belong to the subscriber. Analysts can edit, group, bookmark, discuss or delete them locally. Later edits, merges and deletions on the provider leave these local decisions intact.

Pulls resume from a durable cursor, including after a temporary disable. If a transfer exceeds the request size limit, the worker retries the same position with 10 records, then one. A single oversized record pauses progress and appears in connector status. After increasing the limiting proxy or Core request size, use **Sync now**.

A collision with an existing local ID, source/group name or article hash stops the page. Resolve the local conflict and use **Sync now**. The built-in Manual source and default group map to their local equivalents. If a provider recreates a previously imported catalog name under a new ID, the new local name includes that ID.

The Core database stores first-publication snapshots, progress and usable credentials. Restrict access to the database and backups. Turning the connector off keeps downloaded content.
