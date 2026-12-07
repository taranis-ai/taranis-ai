# Taranis AI Connector

Load for provider publication, subscriber pulls and initial history. The operator workflow is in [Connectors](../user/admin/connectors.md).

- The provider indexes new article IDs under the connector row lock on pull. One immutable publication contains the ordered, previously unpublished articles of a ready story. A pending collection generation blocks first publication until its post-collection chain succeeds. Published article IDs survive regrouping and deletion.
- Check provenance at publication and again before serving a page. Every article must have a known source outside MISP and RT. MISP or RT markers on the story or any article exclude the entire story. Publish groups only when they have eligible sources.
- A subscriber imports each publication in the transaction that advances its cursor. Provider edits, regrouping and deletion leave existing local records alone. Catalog IDs map the built-in Manual source and default group to their local equivalents. Credentials and cursors stay out of RQ.
- HTTP 413 retries the same cursor with 10 records, then one. An oversized single record leaves the cursor in place and sets an operator-visible error.
- Core coverage lives in `test_taranis_connector.py`. Worker coverage exercises the HTTP retry path.
