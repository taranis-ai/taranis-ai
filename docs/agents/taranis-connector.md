# Taranis AI Connector

Load for provider publication, subscriber pulls and initial history. The operator workflow is in [Connectors](../user/admin/connectors.md).

- The provider indexes at most one page of publications under the connector row lock per request. One immutable publication contains the ordered, previously unpublished articles of a ready story. An article’s pending generation follows it through regrouping and blocks publication until successful enrichment or a 24-hour expiry on pull. Published article IDs survive regrouping and deletion.
- Require a non-default publishing group. All articles in a story must belong to member sources at publication and download. A membership change replays eligible history through the idempotent subscriber. Publish only that group and its sources. Warn on selection and edits involving MISP/RT. Omit collector URLs and integration control attributes.
- A subscriber imports each publication in the transaction that advances its cursor. Provider edits, regrouping and deletion leave existing local records alone. The built-in Manual source maps to its local equivalent. Credentials and cursors stay out of RQ.
- HTTP 413 retries the same cursor with 10 records, then one. An oversized single record leaves the cursor in place and sets an operator-visible error.
- Core coverage lives in `test_taranis_connector.py`. Worker coverage exercises the HTTP retry path.
