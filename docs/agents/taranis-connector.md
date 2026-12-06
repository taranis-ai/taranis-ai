# Taranis AI Connector

Load for provider publication, subscriber pulls, initial history, source mappings or Assess synchronization. The operator workflow is in [Connectors](../user/admin/connectors.md).

- Core owns the provider journal, subscriber credentials and mirror mappings. The connectors worker reads provider pages over verified HTTPS. RQ contains only the pull task, never its credential or cursor.
- A locked instance row orders published changes by commit. Initial paging fixes a baseline, filters whole stories using latest article collection, and transfers sources before groups before stories. After bootstrap the subscriber applies every later record with its cursor in one transaction. Overlapping pulls compare the previous position and configuration generation.
- Collection records a pending generation in the ingest transaction. Only successful completion of the matching post-collection chain releases publication. Partial tag uploads must remain private until completion. Bulk SQL writes that bypass ORM change tracking must register affected story IDs before commit.
- Imported source and group identities, ordered items, original UTC timestamps and IOC enrichment feed ordinary Assess queries. Received stories use ordinary Assess permissions and mutations. Later snapshots refresh provider content while preserving locally added articles, votes, read and important flags, report links and revisions. Detect identity and name conflicts before adopting existing records. Built-in source/group identities are the only exceptions.
- Core coverage lives in `test_taranis_connector.py`. The admin connector browser workflow covers mode selection and credential management.
