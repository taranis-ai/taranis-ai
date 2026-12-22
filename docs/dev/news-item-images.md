# News item images

Read for image collection, captioning, and Assess access.

- [Capture](../../src/worker/worker/collectors/news_images.py) runs only for `needs_images` from `POST /worker/news-items/prepare`. Image or alt-text changes alone never qualify. For lazy and responsive images use original RSS markup, keeping article text sanitized. See [limits and priority](../user/admin/osint-sources.md#news-item-images) and [session rules](http-clients.md).
- Fully decode before upload to allow fallback. In isolated RQ jobs temporarily disable WeasyPrint’s global truncated-image setting. Core decodes independently. Both skip failures and log only exception type and URL stripped of credentials, query, and fragment.
- [Ingestion](../../src/core/core/service/collection.py) rechecks identity and story revision. If a manual import wins the race, distinguish invalid captures from duplicates. Deduplicate SHA-256 per item. Matching bytes can fill an empty caption from source alt text.
- [Attachments](../../src/core/core/model/news_item_attachment.py) belong to one news item. Assess details and revisions carry `attachments` metadata. Fetch bytes via `/api/assess/attachments/{id}`. Only supported image MIME types count toward the image limit, display inline, appear in worker `images`, or accept captions.
- [Image2Text](../../src/worker/worker/bots/image2text_bot.py) fills missing captions. Regeneration sends one `story_id` and `missing_image_description=false`, replaces captions on success and skips downstream bots. Match Media Miner results by filename. Checkpoint each realtime caption or finished batch. Revision-checked partial commits leave the stage incomplete.
- Check stored story and effective item TLPs at selection, every original member’s snapshot after grouping, and the current owning story at download. [Assess ACL and TLP rules](rbac-acl.md) protect caption search and authenticated attachment routes on both databases.
- Core applies captions but strips `image_descriptions` from standalone and pipeline task reads and writes. Task access alone grants no story access.
