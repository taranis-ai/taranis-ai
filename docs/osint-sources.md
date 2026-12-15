# OSINT Source Collection Activity

Source details show lifetime totals and items collected in the last 24 hours, 7 days (default) or 30 days. Changing the period leaves the total unchanged.

## Deleting sources

Deleting a source also discards pending story and article reviews that contain incoming articles from it. This removes the whole review, even when it includes other sources. If the source has saved articles, deletion requires **Force** and removes those articles and any stories left empty.

## Collection updates and fuzzy grouping

For worker collection, Core matches the sanitized URL within a source regardless of age or text length. The newest collected legacy duplicate wins. Without a URL, only exact source, title and body matches count as repeats. Manual entry, file imports and MISP/RT sync use separate rules.

- **Known URL** — Update changed title, body, author or language. Keep omitted fields, item ID, collection date, analyst edits, tags and memberships. Supply at least a title or body. History shows before and after values.
- **Publication date** — Skip older versions and process equal dates in arrival order. A newer date alone changes only the publication date.
- **New item** — Keep distinct URLs even at 100% similarity. Append to the strongest qualifying same-source story. Ties across stories start a new one. RT-managed stories cannot receive updates or automatic additions.

Changes and grouping record revisions, mark stories unread and refresh MISP. Shift uses publication dates. Published products stay unchanged. Items commit individually. Results include created, updated, grouped, unchanged and stale counts plus saved IDs on partial failure. Bots run once for affected stories. Check scheduling warnings. Unchanged or stale runs return `NOT_MODIFIED`.

Set these controls in **Admin Settings → Collection Similarity Matching**, the settings API or `PRE_SEED_SETTINGS`. Changes apply on the next collection.

| Setting | Default | Range |
| --- | --- | --- |
| `collection_group_threshold` | 85 | 1–100 |
| `collection_lookback_days` | 30 | 1–36500 |

Core compares fingerprints of normalized bodies of at least 256 UTF-8 bytes within the collection window. Short summaries and boilerplate can mislead. The PostgreSQL upgrade backfills only the initial window. Increasing it later leaves older items unindexed.

Only fetched articles are checked. Feed validators apply to the feed alone. A 304 or entry limit can prevent revisits. See [fuzzy hash examples](fuzzy-hash-use-cases.md).

## News-item images

Enable **Collect images (experimental)** on RSS, Simple Web, or Mastodon sources. Only new or changed articles trigger capture. Image-only changes are skipped.

- Collectors try up to eight candidates per item. RSS tries enclosures first, then images in article order. On decode failure the collector tries any fallback, reports skipped images, and saves the article.
- **Admin Settings → Limits & retention → Images per news item** keeps 1–8 distinct files (default 8). Lowering it preserves existing images. Static JPEG, PNG, and WebP files may each use up to 5 MiB and 20 megapixels.
- Requests use source proxies and applicable cookies and can reach private hosts. Restrict worker egress. Database backups include original attachments. Story JSON exports omit file bytes.

See [Assess image search](user/assess/_index.md#news-item-images) and [Image2Text captioning](user/admin/bots.md#image-descriptions).
