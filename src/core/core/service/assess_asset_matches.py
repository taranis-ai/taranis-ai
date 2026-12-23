"""Restrict article matches to the analyst's assets and current story visibility."""

from core.managers.db_manager import db
from core.model.asset import Asset, AssetGroup, AssetTag
from core.model.asset_intelligence import AssetArticleMatch, AssetTrigger, SoftwareMatchRule
from core.model.asset_sbom import AssetSbomComponent, AssetSbomImport
from core.model.filter_data import FilterData
from core.model.news_item import NewsItem
from core.model.story import Story
from core.model.user import User
from core.service.asset_intelligence import article_fields, match_evidence


def matching_articles(user: User | None, filters: dict):
    query = (
        db.select(AssetArticleMatch)
        .join(NewsItem)
        .join(AssetTrigger, AssetArticleMatch.trigger_id == AssetTrigger.id)
        .join(SoftwareMatchRule)
        .join(AssetSbomComponent, AssetSbomComponent.id == AssetTrigger.component_id)
        .join(AssetSbomImport)
        .join(Asset, Asset.id == AssetSbomImport.asset_id)
        .where(AssetTrigger.enabled.is_(True))
    )
    if not user or "ASSETS_ACCESS" not in user.get_permissions():
        return query.where(False)
    visible = Asset.accessible_query(user.organization).with_only_columns(Asset.id)
    query = query.where(
        Asset.id.in_(visible),
        SoftwareMatchRule.organization_id == user.organization_id,
        AssetSbomImport.organization_id == user.organization_id,
    )
    if asset_id := filters.get("asset_id"):
        query = query.where(Asset.id == asset_id)
    if group_id := filters.get("asset_group_id"):
        query = query.where(Asset.asset_group_id == group_id)
    if tag := filters.get("asset_tag"):
        query = query.where(Asset.asset_tags.any(AssetTag.name == tag))
    return query


def asset_filter_lists(user: User) -> dict:
    query = Asset.accessible_query(user.organization)
    assets = query.with_only_columns(Asset.id, Asset.name, Asset.asset_group_id.label("group_id")).order_by(Asset.name, Asset.id)
    groups = query.with_only_columns(AssetGroup.id, AssetGroup.name).distinct().order_by(AssetGroup.name, AssetGroup.id)
    tags = query.join(AssetTag).with_only_columns(AssetTag.name).distinct().order_by(AssetTag.name)
    return {
        "assets": [dict(row) for row in db.session.execute(assets.limit(FilterData.LIST_LIMIT)).mappings()],
        "groups": [dict(row) for row in db.session.execute(groups.limit(FilterData.LIST_LIMIT)).mappings()],
        "tags": list(db.session.scalars(tags.limit(FilterData.LIST_LIMIT))),
    }


def story_asset_evidence(user: User, story_id: str, filters: dict) -> list[dict]:
    visible = Story.visible_query(user).where(Story.id == story_id).with_only_columns(Story.id)
    query = (
        matching_articles(user, filters)
        .where(NewsItem.story_id.in_(visible))
        .with_only_columns(Asset.id, Asset.name, NewsItem, SoftwareMatchRule, AssetSbomComponent.inventory)
        .order_by(Asset.name, NewsItem.id, SoftwareMatchRule.phrase)
    )
    evidence = []
    fields = {}
    for asset_id, name, item, rule, component in db.session.execute(query):
        if item.id not in fields:
            fields[item.id] = article_fields(item)
        evidence.append(
            {
                "asset_id": asset_id,
                "asset": name,
                "article_id": item.id,
                "article": item.title,
                "component": component["name"],
                "version": component["version"],
                "purl": component["purl"],
                "phrase": rule.phrase,
                "sources": rule.sources,
                "reasons": match_evidence(rule, fields[item.id]),
            }
        )
    return evidence
