# OSINT Source Collection Activity

Administrators can inspect recent collection activity on an OSINT source's detail page. The value appears next to the lifetime number of news items stored for that source.

Use the period control (**Day**, **Week**, **Month**) on the source's detail page to select:

- **Day**: the trailing 24 hours
- **Week**: the trailing 7 days, selected by default
- **Month**: the trailing 30 days

Changing the period does not change the lifetime total. Recent activity uses the time each news item was collected by Taranis, not the publication time supplied by the source.

## Collection updates and fuzzy grouping

Articles are identified by their sanitized URL within the same OSINT source. A repeated URL with changed title, body, author, or language updates the existing news item, preserving its ID, original collection date, analyst review, tags, and story/report membership. Story titles and analyst summaries remain unchanged. The history view shows before/after content and title differences. Unchanged normalized content and metadata create no revision.

Different URLs remain separate news items. Core compares normalized content fingerprints against the same source's items collected within the configured lookback window (UTC), selecting the strongest match at or above the configured grouping threshold. An unambiguous match appends the item to the existing story; equal strongest matches in different stories produce a separate story. RT-managed stories are excluded from automatic placement and cannot receive collection updates.

Both controls are saved in **Admin Settings → Collection Similarity Matching** and take effect on subsequent collection requests without a restart:

| Setting | Default | Range |
| --- | --- | --- |
| `collection_group_threshold` | 85 | 1–100 |
| `collection_lookback_days` | 30 | 1–36500 |

They can also be set through the settings API or `PRE_SEED_SETTINGS` for initial setup. The score cutoff replaces the former fixed threshold; it does not add a separate duplicate-discard policy.

A known URL is resolved regardless of its age, body length, or fuzzy score. A high score never discards a different URL's content: even score 100 can conceal a meaningful correction. No separate 95-point discard threshold is used. Without a URL, exact source/title/body repeats are skipped; changed content remains a separate item eligible for fuzzy grouping.

Core uses fuzzbite/ffuzzy CTPH scoring after NFC and whitespace normalization. Bodies shorter than 256 UTF-8 bytes have no fuzzy fingerprint, but URL-based update detection still works. RSS summaries and shared boilerplate can cause false grouping, so calibrate the grouping threshold against actual sources. Fingerprints remain internal and are recomputed on content changes.

Content changes and grouping mark stories unread, refresh `updated`, and record a revision. Shift still uses the publication date. Post-collection bots revisit affected stories and MISP auto-updates refresh. Published products stay unchanged.

Core skips an incoming item only when its `published` timestamp is strictly older than the stored value. Equal timestamps still allow content updates. Accepted newer publication dates are retained, even when the content is unchanged; a date-only advance does not create a revision, change the local edit timestamp, or mark the story unread. Missing dates use the existing collector/model fallback. Different source versions with equal publication timestamps cannot be ordered and are processed as delivered. Empty replacement bodies are rejected. Results report created, updated, grouped, unchanged, and stale counts. Update-only runs are successful; unchanged/stale-only runs report `NOT_MODIFIED`. Invalid input is an error.

Items commit individually. A later failure returns counts and saved IDs without automatic ingestion retries. The worker dispatches bots once for saved stories and warns if it cannot confirm scheduling after successful collection.

This applies to worker news-item ingestion. Manual items, explicit Assess creation, JSON imports, and MISP/RT synchronization retain their separate ingestion paths. Existing same-source URLs are recognized without a URL backfill; when legacy duplicates share a URL, the most recently collected item is selected and no existing item is deleted. New collection hashes are source/URL scoped; explicit title/URL identity checks also recognize collected items.

The PostgreSQL migration adds fingerprints and backfills them within the saved collection lookback window, using its default if not configured. It adds no collection timestamp columns and does not rewrite old article content or timestamps. Increasing the lookback after migration does not backfill previously excluded historical items.

Detection covers articles actually retrieved during collection. A feed returning 304, entries outside its configured limit, and articles no longer listed are not independently revisited. Feed validators apply only to the feed URL, not to linked article requests. See [Fuzzy hash use cases](fuzzy-hash-use-cases.md) for scope and the future cross-source clustering proposal.

## News-item images

Enable **Collect images (experimental)** on RSS, Simple Web, or Mastodon sources. Only new or changed articles trigger capture. Image-only changes are skipped.

- Collectors try up to eight candidates per item. RSS tries enclosures first, then images in article order. On decode failure the collector tries any fallback, reports skipped images, and saves the article.
- **Admin Settings → Limits & retention → Images per news item** keeps 1–8 distinct files (default 8). Lowering it preserves existing images. Static JPEG, PNG, and WebP files may each use up to 5 MiB and 20 megapixels.
- Requests use source proxies and applicable cookies and can reach private hosts. Restrict worker egress. Database backups include images. Story JSON exports omit them.

See [Assess image search](user/assess/_index.md#news-item-images) and [Image2Text captioning](user/admin/bots.md#image-descriptions).
