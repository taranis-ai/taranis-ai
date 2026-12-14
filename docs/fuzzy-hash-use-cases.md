# Fuzzy hashes: collection updates and story clustering

## Shared fingerprint, separate decisions

CTPH measures textual similarity, not semantic equivalence or the importance of a correction. Reuse fingerprints across collection and story clustering, with independent candidate scopes, thresholds, and actions.

## Use case 1: implemented collection behavior

Article identity is the URL within its OSINT source. Use the sanitized URL as stored; do not strip tracking parameters, fragments, or infer canonical URLs. Changed URLs therefore identify different items. A reused live-page URL represents successive versions of one item.

| Incoming item | Action |
| --- | --- |
| Known URL, unchanged normalized source fields | Skip without a revision |
| Known URL, changed content/title/author/language | Update the existing item; preserve before/after story revisions |
| Known URL, title only or body only | Update the supplied field and preserve the other saved field |
| Strictly older publication date for a known item | Skip as stale |
| Different URL, strongest same-source score at least the grouping threshold | Keep both items in the same story |
| No qualifying match, tied strongest matches across stories, or ineligible target | Create a separate story |

Known URLs bypass fuzzy scoring, even for short bodies. Equal dates allow updates. A newer date alone advances the publication date without a revision. Story snapshots show item-level differences and last only as long as the story. Grouping appends the item in display order and records a `collection_grouped` revision. Active analyst review queues keep their snapshots.

See [collection settings and limits](osint-sources.md#collection-updates-and-fuzzy-grouping) and [image capture](osint-sources.md#news-item-images). [CollectionService](../src/core/core/service/collection.py) handles ingestion and [revision diffs](../src/models/models/revision_diff.py) compare fields.

## Use case 2: proposed cross-source story clustering

The existing Story Bot sends stories to an external NLP service and submits returned event clusters to Core. Fuzzy evidence can supplement it for copied, syndicated, or lightly rewritten coverage across sources.

Use an independent clustering threshold and bounded event window; do not inherit the collection threshold automatically. Start with evaluated suggestions before enabling automatic grouping. Keep each source item, link, attribution, and publication time, even at score 100.

A low fuzzy score must not veto a semantic match: independently written or translated reports can concern the same event. Conversely, shared boilerplate can give unrelated articles high scores. Preserve the semantic path for unmatched items, including short bodies without fingerprints.

Avoid unrestricted similarity chains: A matching B and B matching C does not establish that A and C belong together. Initially compare with a representative article and measure missed coverage before adding more complex clustering. Respect Core grouping restrictions and avoid repeatedly undoing analyst decisions.

Evaluate unchanged fetches, typo fixes, meaningful single-word/number corrections, large stable-URL updates, syndicated copies, unrelated boilerplate, short summaries, and independently written coverage. Measure lost meaningful updates separately from incorrect grouping. This cross-source extension remains unimplemented.
