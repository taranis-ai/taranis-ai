import uuid
from contextlib import suppress

import pytest
from sqlalchemy.exc import SQLAlchemyError


@pytest.fixture
def assess_connector(app):
    with app.app_context():
        from core.model.connector import Connector

        connector_data = {
            "id": str(uuid.uuid4()),
            "name": f"Assess Connector {uuid.uuid4().hex[:8]}",
            "description": "Connector visible in the assess workspace",
            "type": "misp_connector",
            "parameters": {
                "URL": "https://misp.example.invalid",
                "API_KEY": "super-secret-api-key",
                "ORGANISATION_ID": "1",
            },
        }

        if not Connector.get(connector_data["id"]):
            Connector.add(connector_data)

        yield connector_data

        with suppress(SQLAlchemyError):
            if Connector.get(connector_data["id"]):
                Connector.delete(connector_data["id"])


@pytest.fixture
def subscriber_page():
    from tests.application.support.builders import naive_utc_now_iso

    stamp = naive_utc_now_iso()
    source, group, story, item, provider = (str(uuid.uuid4()) for _ in range(5))
    pos = {"scope": "", "initializing": False, "after": 3, "baseline": 3, "cutoff": None, "skip_history": False, "provider": provider}
    article = {
        "id": item,
        "hash": "provider-hash",
        "tlp_level": "clear",
        "title": "Original title",
        "review": "",
        "author": "Author",
        "link": "https://example.test/item",
        "language": "en",
        "content": "Use <main> &amp; examples",
        "last_change": "bot",
        "published": stamp,
        "collected": stamp,
        "updated": stamp,
        "osint_source_id": source,
        "attributes": [],
        "tags": [{"name": "CVE-123", "tag_type": "cve"}],
    }
    snapshot = {
        "kind": "story",
        "id": story,
        "title": "Story",
        "description": "",
        "summary": "Provider summary",
        "last_change": "bot",
        "created": stamp,
        "updated": stamp,
        "relevance_override": 2,
        "attributes": [{"key": "TLP", "value": "clear"}],
        "articles": [article],
        "enrichments": [{"ioc_type": "cve", "value": "CVE-123", "status": "success", "updated_at": stamp}],
    }
    return {
        "version": 1,
        "position": pos,
        "caught_up": True,
        "records": [
            {
                "kind": "source",
                "id": source,
                "manual": False,
                "name": "Provider Newsroom",
                "description": "",
                "rank": 4,
                "type": "rss_collector",
                "tlp": "clear",
                "icon": None,
            },
            {"kind": "group", "id": group, "name": "Provider Group", "description": "", "default": False, "sources": [source]},
            snapshot,
        ],
    }
