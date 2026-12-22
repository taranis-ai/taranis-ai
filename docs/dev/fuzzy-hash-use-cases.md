# Fuzzy hashes: collection updates and story clustering

## Use case 1: implemented collection behavior

[CollectionService](../../src/core/core/service/collection.py) checks URL identity before text similarity. It keeps query parameters and fragments. See [source settings and matching rules](../user/admin/osint-sources.md#collection-updates-and-fuzzy-grouping).

- A revised live page updates the same item. [Revision diffs](../../src/models/models/revision_diff.py) show corrections while the story exists. Pending reviews keep their snapshots.
- A tracking parameter change creates a distinct item even with identical text. A unique matching story receives it at the end with a `collection_grouped` revision.
- A changed image alone triggers no [capture](../user/admin/osint-sources.md#news-item-images).

## Use case 2: proposed cross-source story clustering

Use text similarity to suggest syndicated copies across sources alongside [semantic clustering](story-clustering.md). Evaluate a separate threshold and event window before automating. Preserve each article, link, attribution and publication date.

Compare against a representative article to avoid chaining unrelated matches. Test boilerplate, short summaries, translations, independent reporting and small but meaningful corrections. Measure missed updates separately from false groups and respect analyst decisions.
