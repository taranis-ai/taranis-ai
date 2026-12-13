---
title: "Connectors"
description: "Share stories with MISP or exchange articles between Taranis AI instances."
weight: 6
---

Supported options:

- [Taranis AI Connector](#taranis-ai-connector)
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

Open **Admin → Processing and integrations → Connector → New Connector**. Enter a name and select **Taranis AI Connector** under **Connector Type**. You need the usual connector permissions and **Admin Operations**. Each instance supports one Taranis AI connector. If one already exists, click its name to edit it. The provider serves read requests. Only subscribers open connections.

Before enabling Provider on an existing installation, upgrade every collecting Core instance and let all pre-upgrade collection and bot jobs finish. Otherwise the first pull can permanently publish a snapshot before enrichment finishes.

1. On the gathering instance, add the sources you want to share to an OSINT source group. Select **Provider**, choose that group and save. The automatically populated default group cannot be selected. Reopen the saved connector from the list. Issue a named credential for each subscriber and deliver it privately. Each credential grants access to everything published from that group, including restricted TLP content. Revoke a credential here to stop future downloads.
2. On each receiving instance, select **Subscriber**. Enter the provider’s HTTP or HTTPS base URL, including any deployment base path, and its credential. Use HTTPS on untrusted networks. HTTP sends the credential and feed data without encryption and displays a warning in the form. Setting or changing the URL requires **Config connector update** in addition to **Admin Operations**. Workers resolve hostnames normally and verify certificates for HTTPS. Enter the final URL because workers do not follow redirects.
3. Choose **Initial history in days**. Leave it blank for all eligible history or enter a lookback. With 0, the window starts when the provider receives the first pull. Articles collected between saving and that request may be missed. If any article falls within the window, the subscriber receives all eligible articles in its story, possibly in separate publications. Every selection includes the publishing group and its member sources.
4. Choose **Sync interval in minutes** and save. Saving queues the first pull. Enable the connectors worker queue and the deployment’s RQ cron process for recurring pulls. Reopen the saved connector to check sync status or run **Sync now**. If removing a schedule fails, restore the queue and save **Off** or **Provider** again.

Copy each credential when it appears. Without JavaScript, the frontend needs its Redis cache to hold the credential until the redirected page reads it once, for at most 60 seconds. If the page reports a temporary error, reload it within that minute. If the result expires, revoke that credential and issue a replacement.

Every article in a story must have a known source in the selected group. Grouping a published article with a private article withholds its snapshot. If it becomes shareable again, subscribers can receive the original snapshot within their chosen history window. Removing a source immediately withholds its stories from future downloads. Deleting the selected group stops downloads until an administrator selects another. Changes leave copies already downloaded on subscribers intact.

Selecting or updating a publishing group containing MISP or Request Tracker (RT) sources shows a warning. Their events and tickets can contain private information or conflict with data on a subscriber. Collector feed URLs and integration control attributes are omitted from snapshots.

The provider publishes each eligible article once. The next pull publishes available content when the post-collection pipeline finishes, even if enrichment failed or was incomplete. If no final result arrives, the wait expires after 24 hours. Moving the article to another story preserves that wait. Articles first published together arrive as one story with their original order, timestamps, tags and enrichment. A new article that later joins an already published cluster arrives in a separate story.

Imported stories belong to the subscriber. Analysts can edit, group, bookmark, discuss or delete them locally. Later edits, merges and deletions on the provider leave these local decisions intact. In **OSINT Sources**, imported sources are marked **Connector managed** and are read-only. Use **Sync now** on the connector to fetch articles. The provider omits legacy tags whose name or type exceeds 255 characters.

Pulls resume from a durable cursor, including after a temporary disable. After a subscription starts, its provider URL is fixed. If a transfer exceeds the request size limit, the worker retries the same position with 10 records, then one. A single oversized record pauses progress and appears in connector status. After increasing the limiting proxy or Core request size, use **Sync now**.

A collision with an existing local ID, source/group name or article hash stops the page. Resolve the local conflict and use **Sync now**. The built-in Manual source maps to its local equivalent and keeps its local group memberships so imported groups cannot grant access to existing manual articles. If a provider recreates a previously imported catalog name under a new ID, the new local name includes that ID.

The provider stores first-publication snapshots and subscriber credential digests. The receiving instance stores its progress and the credential it uses to pull. Restrict access to the database and backups. Turning the connector off keeps downloaded content. To delete the connector, save **Off** first. Deleting it revokes issued credentials and clears the stored credential. Publication history, the original provider URL and sync progress survive deletion.
