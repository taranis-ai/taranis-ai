from collections import defaultdict
from collections.abc import Iterable
from itertools import batched
from math import ceil
from typing import Any, Literal

from models.cti import CanonicalIOCType, CTIItem, CTIResponse, normalize_ioc_type, normalize_ioc_value
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import selectinload

from core.managers.db_manager import db
from core.model.asset_sbom import AssetSbomComponent, AssetSbomFinding, AssetSbomImport
from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.report_item import ReportItem
from core.model.story import Story
from core.model.user import User
from core.service.asset_findings import cve_tag_matches, cve_tag_query, finding_response


ASSET_CTI_PAGE_SIZE = 50


class CTIService:
    @classmethod
    def get_news_item_cti(cls, news_item_id: str, user: User | None) -> tuple[dict, int]:
        item = NewsItem.get(news_item_id)
        if not item:
            return {"error": "NewsItem not found"}, 404
        if user and not item.allowed_with_acl(user, require_write_access=False):
            return {"error": "User does not have access to this news item"}, 403
        return cls._response("news_item", news_item_id, [item]), 200

    @classmethod
    def get_story_cti(cls, story_id: str, user: User | None) -> tuple[dict, int]:
        _, status = Story.get_for_api(story_id, user)
        if status != 200:
            return {"error": "Story not found" if status == 404 else "User is not allowed to read story"}, status
        item = Story.get(story_id)
        if not item:
            return {"error": "Story not found"}, 404
        return cls._response("story", story_id, item.news_items), 200

    @classmethod
    def get_report_cti(cls, report_id: str, user: User | None) -> tuple[dict, int]:
        _, status = ReportItem.get_for_api(report_id, user)
        if status != 200:
            return {"error": "Report Item not found" if status == 404 else "User is not allowed to read report"}, status
        report = ReportItem.get(report_id)
        if not report:
            return {"error": "Report Item not found"}, 404
        news_items = [news_item for story in report.get_visible_stories(user) for news_item in story.news_items]
        return cls._response("report", report_id, news_items), 200

    @classmethod
    def get_asset_cti(cls, asset_id: str, user: User | None, page: int = 1, search: str = "") -> tuple[dict, int]:
        from core.model.asset import Asset

        if not user or Asset.get_for_api(asset_id, user.organization)[1] != 200:
            return {"error": "Asset not found"}, 404
        asset = Asset.get(asset_id)
        if not asset:
            return {"error": "Asset not found"}, 404

        return cls._asset_response(asset_id, [asset], user, page, search), 200

    @classmethod
    def get_assets_cti(cls, user: User | None, page: int = 1, search: str = "") -> tuple[dict, int]:
        from core.model.asset import Asset, AssetVulnerability

        if not user:
            return {"error": "Asset not found"}, 404
        asset_reports = selectinload(Asset.vulnerabilities).selectinload(AssetVulnerability.report_item)
        query = Asset.get_filter_query({"organization": user.organization}).options(
            selectinload(Asset.asset_observables),
            asset_reports.selectinload(ReportItem.attributes),
            asset_reports.selectinload(ReportItem.stories).selectinload(Story.news_items).selectinload(NewsItem.tags),
        )
        assets = Asset.get_filtered(query) or []
        return cls._asset_response("all", assets, user, page, search), 200

    @classmethod
    def _asset_response(cls, item_id: str, assets: Iterable[Any], user: User, page: int, search: str) -> dict:
        from core.service.asset_intelligence import article_visible

        assets_by_id = {asset.id: asset for asset in assets}
        seen_report_ids: set[str] = set()
        story_ids: set[str] = set()
        extra_iocs: set[tuple[CanonicalIOCType, str]] = set()
        can_assess = "ASSESS_ACCESS" in user.get_permissions()
        for asset in assets_by_id.values():
            for observable in asset.asset_observables:
                if ioc_type := normalize_ioc_type(observable.ioc_type):
                    extra_iocs.add((ioc_type, normalize_ioc_value(observable.value, ioc_type)))
            if not can_assess:
                continue
            for vulnerability in asset.vulnerabilities:
                report = vulnerability.report_item
                if not report or report.id in seen_report_ids:
                    continue
                seen_report_ids.add(report.id)
                if report.access_allowed(user, False):
                    story_ids.update(story.id for story in report.stories)

        news_items_by_id: dict[str, NewsItem] = {}
        for batch in batched(story_ids, 500):
            visible_stories, _ = Story.get_visible_bulk(list(batch), user)
            for story in visible_stories:
                news_items_by_id.update((item.id, item) for item in story.news_items if article_visible(item, user))
        articles_by_ioc = cls._tagged_articles(news_items_by_id.values())
        for key in extra_iocs:
            if key[1]:
                articles_by_ioc.setdefault(key, set())
        if search:
            articles_by_ioc = {key: ids for key, ids in articles_by_ioc.items() if search.casefold() in key[1].casefold()}
        records = {r.id: r for r in db.session.scalars(db.select(AssetSbomImport).where(AssetSbomImport.asset_id.in_(assets_by_id)))}
        kind = case((AssetSbomFinding.cve_id != "", "cve"), else_="vulnerability")
        identifier = func.coalesce(func.nullif(AssetSbomFinding.cve_id, ""), AssetSbomFinding.identifier)
        catalog = select(kind, identifier).where(AssetSbomFinding.import_id.in_(records))
        if search:
            pattern = f"%{search}%"
            catalog = catalog.where(
                or_(
                    AssetSbomFinding.identifier.ilike(pattern),
                    AssetSbomFinding.components.any(
                        or_(
                            AssetSbomComponent.inventory["name"].as_string().ilike(pattern),
                            AssetSbomComponent.inventory["purl"].as_string().ilike(pattern),
                        )
                    ),
                )
            )
        keys = sorted(articles_by_ioc.keys() | {tuple(row) for row in db.session.execute(catalog.distinct())})
        pages = max(1, ceil(len(keys) / ASSET_CTI_PAGE_SIZE))
        page = min(pages, max(1, page))
        selected = keys[(page - 1) * ASSET_CTI_PAGE_SIZE : page * ASSET_CTI_PAGE_SIZE]
        selected_ids = catalog.with_only_columns(AssetSbomFinding.id).where(
            or_(
                AssetSbomFinding.cve_id.in_([value for key, value in selected if key == "cve"]),
                (AssetSbomFinding.cve_id == "")
                & AssetSbomFinding.identifier.in_([value for key, value in selected if key == "vulnerability"]),
            )
        )
        findings = db.session.scalars(
            db.select(AssetSbomFinding).where(AssetSbomFinding.id.in_(selected_ids)).options(selectinload(AssetSbomFinding.components))
        )
        page_findings = defaultdict(list)
        for finding in findings:
            record = records[finding.import_id]
            key = ("cve" if finding.cve_id else "vulnerability", finding.cve_id or finding.identifier)
            page_findings[key].append(finding_response(finding, record, assets_by_id[record.asset_id].name))
        if can_assess:
            visible = Story.visible_query(user).with_only_columns(Story.id)
            associations = cve_tag_query(list(records)).where(
                AssetSbomFinding.cve_id.in_([value for kind, value in selected if kind == "cve"]), NewsItem.story_id.in_(visible)
            )
            for article, finding in cve_tag_matches(associations, user):
                articles_by_ioc.setdefault(("cve", finding.cve_id), set()).add(article.id)
        enrichments = IOC.get_for_iocs(set(selected))
        return CTIResponse(
            item_type="asset",
            item_id=item_id,
            iocs=[
                CTIItem(
                    ioc_type=kind,
                    value=value,
                    news_item_ids=sorted(articles_by_ioc.get((kind, value), ())) if kind != "vulnerability" else [],
                    findings=page_findings[(kind, value)],
                    enrichment=enrichments[value].to_cti_model() if value in enrichments else None,
                )
                for kind, value in selected
            ],
            pagination={"page": page, "pages": pages, "total": len(keys), "search": search},
        ).model_dump(mode="json")

    @staticmethod
    def _tagged_articles(news_items: Iterable[NewsItem]) -> dict[tuple[CanonicalIOCType, str], set[str]]:
        news_item_ids_by_ioc: dict[tuple[CanonicalIOCType, str], set[str]] = defaultdict(set)
        for news_item in news_items:
            for tag in news_item.tags:
                if not (ioc_type := normalize_ioc_type(tag.tag_type)):
                    continue
                value = normalize_ioc_value(tag.name, ioc_type)
                if value:
                    news_item_ids_by_ioc[(ioc_type, value)].add(news_item.id)
        return news_item_ids_by_ioc

    @classmethod
    def _response(cls, item_type: Literal["news_item", "story", "report"], item_id: str, news_items: Iterable[NewsItem]) -> dict:
        news_item_ids_by_ioc = cls._tagged_articles(news_items)
        enrichments = IOC.get_for_iocs(set(news_item_ids_by_ioc))
        response = CTIResponse(
            item_type=item_type,
            item_id=item_id,
            iocs=[
                CTIItem(
                    ioc_type=ioc_type,
                    value=value,
                    news_item_ids=sorted(news_item_ids),
                    enrichment=enrichments[value].to_cti_model() if value in enrichments else None,
                )
                for (ioc_type, value), news_item_ids in sorted(news_item_ids_by_ioc.items())
            ],
        )
        return response.model_dump(mode="json", exclude_none=False, exclude={"pagination": True, "iocs": {"__all__": {"findings"}}})
