import fakeredis
import pytest

from core.service.cache_invalidation import (
    SCOPE_ASSESS_VIEWS,
    SCOPE_SCHEDULE,
    SCOPE_SCHEDULE_STATUS,
    SCOPE_USER_VIEWS,
    FrontendCacheInvalidationService,
)


def _build_service(keys: list[str]) -> FrontendCacheInvalidationService:
    client = fakeredis.FakeRedis(decode_responses=True)
    for key in keys:
        client.set(key, "1")

    service = FrontendCacheInvalidationService()
    service._client = client
    return service


def test_invalidate_model_clears_keys_across_all_user_namespaces(monkeypatch):
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_ENABLED", True)
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_KEY_PREFIX", "taranis_frontend")
    service = _build_service(
        [
            "taranis_frontend:user:alice:model:story:list:one",
            "taranis_frontend:user:alice:model:story:detail:1",
            "taranis_frontend:user:bob:model:story:detail:2",
            "taranis_frontend:user:bob:model:product:detail:7",
        ]
    )

    deleted = service.invalidate_model("story")

    assert deleted == 3
    assert set(service._client.scan_iter(match="*")) == {"taranis_frontend:user:bob:model:product:detail:7"}


def test_invalidate_model_for_object_clears_detail_and_lists_only(monkeypatch):
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_ENABLED", True)
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_KEY_PREFIX", "taranis_frontend")
    service = _build_service(
        [
            "taranis_frontend:user:alice:model:story:list:one",
            "taranis_frontend:user:alice:model:story:detail:1",
            "taranis_frontend:user:alice:model:story:detail:2",
            "taranis_frontend:user:bob:model:story:list:two",
        ]
    )

    deleted = service.invalidate_model("story", object_id="1")

    assert deleted == 3
    assert set(service._client.scan_iter(match="*")) == {"taranis_frontend:user:alice:model:story:detail:2"}


def test_invalidate_scope_schedule_clears_scheduler_related_models(monkeypatch):
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_ENABLED", True)
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_KEY_PREFIX", "taranis_frontend")
    service = _build_service(
        [
            "taranis_frontend:user:alice:model:job:list:one",
            "taranis_frontend:user:alice:model:task_history_response:detail:singleton",
            "taranis_frontend:user:alice:model:story:list:one",
        ]
    )

    deleted = service.invalidate_scope(SCOPE_SCHEDULE)

    assert deleted == 2
    assert set(service._client.scan_iter(match="*")) == {"taranis_frontend:user:alice:model:story:list:one"}


def test_invalidate_scope_schedule_status_keeps_queue_runtime_models(monkeypatch):
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_ENABLED", True)
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_KEY_PREFIX", "taranis_frontend")
    service = _build_service(
        [
            "taranis_frontend:user:alice:model:job:list:one",
            "taranis_frontend:user:alice:model:task_history_response:detail:singleton",
            "taranis_frontend:user:alice:model:active_job:list:one",
            "taranis_frontend:user:alice:model:failed_job:list:one",
            "taranis_frontend:user:alice:model:queue_status:list:one",
            "taranis_frontend:user:alice:model:worker_stats:detail:singleton",
        ]
    )

    deleted = service.invalidate_scope(SCOPE_SCHEDULE_STATUS)

    assert deleted == 2
    assert set(service._client.scan_iter(match="*")) == {
        "taranis_frontend:user:alice:model:active_job:list:one",
        "taranis_frontend:user:alice:model:failed_job:list:one",
        "taranis_frontend:user:alice:model:queue_status:list:one",
        "taranis_frontend:user:alice:model:worker_stats:detail:singleton",
    }


def test_invalidate_scope_uses_object_ids_for_scoped_models(monkeypatch):
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_ENABLED", True)
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_KEY_PREFIX", "taranis_frontend")
    service = _build_service(
        [
            "taranis_frontend:user:alice:model:story:list:one",
            "taranis_frontend:user:alice:model:news_item:list:one",
            "taranis_frontend:user:alice:model:news_item:detail:1",
            "taranis_frontend:user:alice:model:news_item:detail:2",
            "taranis_frontend:user:alice:model:filter_lists:detail:singleton",
        ]
    )

    deleted = service.invalidate_scope(SCOPE_ASSESS_VIEWS, object_ids={"news_item": "1"})

    assert deleted == 4
    assert set(service._client.scan_iter(match="*")) == {"taranis_frontend:user:alice:model:news_item:detail:2"}


def test_invalidate_scope_user_views_clears_user_facing_content_models(monkeypatch):
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_ENABLED", True)
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_KEY_PREFIX", "taranis_frontend")
    service = _build_service(
        [
            "taranis_frontend:user:alice:model:dashboard:detail:singleton",
            "taranis_frontend:user:alice:model:trending_clusters:list:one",
            "taranis_frontend:user:alice:model:clusters:list:one",
            "taranis_frontend:user:alice:model:story_conflicts:list:one",
            "taranis_frontend:user:alice:model:news_item_conflict:list:one",
            "taranis_frontend:user:alice:model:story:list:one",
            "taranis_frontend:user:alice:model:news_item:list:one",
            "taranis_frontend:user:alice:model:report_item:list:one",
            "taranis_frontend:user:alice:model:filter_lists:detail:singleton",
            "taranis_frontend:user:alice:model:report:list:one",
            "taranis_frontend:user:alice:model:product:list:one",
            "taranis_frontend:user:alice:model:asset:list:one",
        ]
    )

    deleted = service.invalidate_scope(SCOPE_USER_VIEWS)

    assert deleted == 11
    assert set(service._client.scan_iter(match="*")) == {"taranis_frontend:user:alice:model:asset:list:one"}


@pytest.mark.parametrize("scope", ["publish_views", "report_views", "story_views", "story_report_views", "user_views"])
def test_product_metadata_cache_is_cleared_with_product_choices(monkeypatch, scope):
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_ENABLED", True)
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_KEY_PREFIX", "taranis_frontend")
    models = ["product", "product_metadata"]
    if scope != "publish_views":
        models += ["report_editor", "product_type"]
    keys = [f"taranis_frontend:user:{user}:model:{model}:detail:one" for user in ("alice", "bob") for model in models]
    untouched = "taranis_frontend:user:alice:model:asset:list:one"
    service = _build_service([*keys, untouched])

    assert service.invalidate_scope(scope, object_ids={"report": "one"}) == len(keys)
    assert list(service._client.scan_iter()) == [untouched]


@pytest.mark.parametrize("scope", ["story_views", "story_report_views"])
def test_story_scopes_clear_cached_reports(monkeypatch, scope):
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_ENABLED", True)
    monkeypatch.setattr("core.service.cache_invalidation.Config.CACHE_KEY_PREFIX", "taranis_frontend")
    # The frontend caches report detail under the "report" model.
    keys = [f"taranis_frontend:user:alice:model:{model}:detail:one" for model in ("report", "report_editor", "product")]
    untouched = "taranis_frontend:user:alice:model:asset:list:one"
    service = _build_service([*keys, untouched])

    assert service.invalidate_scope(scope) == len(keys)
    assert list(service._client.scan_iter()) == [untouched]
