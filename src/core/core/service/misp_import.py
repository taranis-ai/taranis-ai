"""Inbound MISP batches replace membership only when the event supplies articles."""

from core.model.news_item_attribute import NewsItemAttribute
from core.model.story import Story
from core.service.story_import import reconcile_story


def import_event(event: dict, pending_enrichment: bool = False) -> tuple[dict, int]:
    if not isinstance(event, dict) or not isinstance(event.get("id"), str) or not event["id"]:
        return {"error": "Missing story ID"}, 400
    try:
        story_id = Story.normalize_uuid_id(event["id"])
    except ValueError:
        return {"error": "Invalid story ID"}, 400

    data = {**event, "id": story_id}
    data.pop("news_items_to_delete", None)
    story = Story.get(story_id)
    if story and (change := story.last_change) and change != "external" and not change.startswith(("collector_", "connector_")):
        data["conflict"] = True
    try:
        proposals = NewsItemAttribute.parse_attributes(event.get("attributes") or {}).get("has_proposals")
    except (TypeError, ValueError):
        return {"error": "Invalid event attributes"}, 400
    return reconcile_story(
        story,
        data,
        replace_membership="news_items" in data,
        proposal_url=proposals.value if proposals else None,
        pending_enrichment=pending_enrichment,
    )


def import_misp_stories(events: list[dict], pending_enrichment: bool = False) -> tuple[dict, int]:
    if not events:
        return {"error": "No data provided"}, 400
    errors = []
    story_ids = []
    status = 200
    for event in events:
        result, code = import_event(event, pending_enrichment=pending_enrichment)
        if code != 200:
            errors.append(result)
            status = max(status, code)
        else:
            story_ids.append(event["id"])
    if errors:
        return {"error": "Some stories could not be added", "details": {"errors": errors, "story_ids": story_ids}}, status
    return {"message": "Stories added or updated successfully", "details": {"story_ids": story_ids}}, 200
