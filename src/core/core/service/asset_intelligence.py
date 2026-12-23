"""Compile software rules and track article mentions for installed components."""

import hashlib
import json
import re
from collections import defaultdict
from datetime import timedelta
from functools import lru_cache
from itertools import batched

from cpe.cpe2_3_fs import CPE2_3_FS
from cpe.cpe2_3_uri import CPE2_3_URI
from models.asset_intelligence import TriggerCreate
from packageurl import PackageURL
from sqlalchemy import select
from sqlalchemy.orm import load_only

from core.managers import queue_manager
from core.managers.db_manager import db
from core.model.asset_intelligence import AssetArticleMatch, AssetMatchRun, AssetTrigger, SoftwareMatchRule, matching_words
from core.model.asset_sbom import AssetSbomComponent, AssetSbomImport
from core.model.base_model import BaseModel
from core.model.news_item import NewsItem
from core.model.organization import Organization
from core.model.story import Story
from core.model.user import User


ARTICLES_PER_BATCH = 200
# These package names also occur frequently as ordinary words or license labels.
AMBIGUOUS_PRODUCT_NAMES = {"common", "core", "data", "file", "files", "main", "mit", "test", "tests", "unknown", "update"}


def article_fields(item: NewsItem) -> dict[str, str]:
    # The shared NewsItem input contract already strips markup before persistence.
    return {"title": NewsItem.normalized_content(item.title), "content": NewsItem.normalized_content(item.content)}


@lru_cache(maxsize=32768)
def phrase_pattern(phrase: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + r"\s+".join(re.escape(word) for word in phrase.split()) + r"(?!\w)", re.IGNORECASE)


def trigger_suggestions(inventory: dict) -> list[dict]:
    suggestions: dict[str, dict] = {}

    def suggest(phrase, source, product=False):
        phrase = " ".join(phrase.split())
        if not phrase or len(phrase) > 200 or phrase in ("*", "-"):
            return
        row = suggestions.setdefault(phrase.casefold(), {"phrase": phrase, "sources": [], "context": [], "enabled": False})
        if source not in row["sources"]:
            row["sources"].append(source)
        if product and len(phrase) >= 3 and phrase.casefold() not in AMBIGUOUS_PRODUCT_NAMES and re.search(r"[^\W\d_]", phrase):
            row["enabled"] = True
        if phrase.casefold() == "requests" and inventory.get("purl", "").startswith("pkg:pypi/"):
            row["context"] = ["Python"]

    suggest(inventory["name"], "sbom", product="/" not in inventory["name"] and "\\" not in inventory["name"])
    if inventory.get("purl"):
        suggest(PackageURL.from_string(inventory["purl"]).name, "sbom", product=True)
    for cpe in inventory["cpes"]:
        try:
            parsed = CPE2_3_FS(cpe) if cpe.startswith("cpe:2.3:") else CPE2_3_URI(cpe)
        except (ValueError, NotImplementedError):
            continue
        for product in parsed.get_product():
            suggest(re.sub(r"\\(.)", r"\1", product).replace("_", " "), "cpe", product=True)
        for vendor in parsed.get_vendor():
            suggest(re.sub(r"\\(.)", r"\1", vendor).replace("_", " "), "cpe")
    for supplier in inventory.get("suppliers", []):
        suggest(supplier, "supplier")
    return list(suggestions.values())


def asset_components(asset_id: str):
    return db.select(AssetSbomComponent).join(AssetSbomImport).where(AssetSbomImport.asset_id == asset_id)


def asset_triggers(asset_id: str):
    return (
        db.select(AssetTrigger)
        .join(AssetSbomComponent)
        .join(AssetSbomImport)
        .join(SoftwareMatchRule, AssetTrigger.rule_id == SoftwareMatchRule.id)
        .where(AssetSbomImport.asset_id == asset_id, SoftwareMatchRule.organization_id == AssetSbomImport.organization_id)
    )


def product_identity(inventory: dict) -> tuple:
    """Share review across versions of a package without merging different ecosystems."""
    if inventory.get("purl"):
        package = PackageURL.from_string(inventory["purl"])
        return inventory["type"], package.type, package.namespace, package.name
    return inventory["type"], inventory.get("group", ""), inventory["name"], tuple(sorted(inventory.get("suppliers", [])))


def package_rule_key(inventory: dict) -> str:
    return hashlib.sha256(json.dumps(product_identity(inventory), ensure_ascii=False).encode()).hexdigest()


def lock_rule_catalog(organization_id: str) -> None:
    # Serialize first imports/aliases as well as edits; SQLite ignores FOR UPDATE.
    db.session.execute(db.update(Organization).where(Organization.id == organization_id).values(name=Organization.name))


def install_triggers(record: AssetSbomImport, previous: AssetSbomImport | None, enable_new: bool) -> None:
    """Keep local decisions across upgrades and reuse organization-wide aliases."""
    org = record.organization_id
    lock_rule_catalog(org)
    decisions = {}
    if previous and previous.asset_id and previous.organization_id == org:
        db.session.execute(
            db.update(AssetMatchRun)
            .where(AssetMatchRun.asset_id == previous.asset_id, AssetMatchRun.status.in_(("QUEUED", "RUNNING")))
            .values(status="SUPERSEDED")
        )
        old = asset_triggers(previous.asset_id).with_only_columns(AssetTrigger.rule_id, AssetTrigger.enabled)
        decisions = dict(db.session.execute(old).all())
    rows = db.select(AssetSbomComponent.id, AssetSbomComponent.inventory).filter_by(import_id=record.id)
    for batch in db.session.execute(rows.execution_options(yield_per=500)).partitions(500):
        installed = [(item.id, package_rule_key(item.inventory), item.inventory) for item in batch]
        rules = defaultdict(dict)
        query = (
            db.select(SoftwareMatchRule)
            .filter_by(organization_id=org)
            .where(SoftwareMatchRule.package_key.in_({key for _, key, _ in installed}))
        )
        for rule in db.session.scalars(query):
            rules[rule.package_key][rule.key] = rule
        suggestions = defaultdict(set)
        for component_id, package, inventory in installed:
            for suggestion in trigger_suggestions(inventory):
                key = suggestion["phrase"].casefold()
                suggestions[component_id].add(key)
                if key not in rules[package]:
                    rule = SoftwareMatchRule(
                        org, package, key, suggestion["phrase"], suggestion["context"], suggestion["sources"], suggestion["enabled"]
                    )
                    db.session.add(rule)
                    rules[package][key] = rule
        db.session.flush()
        # A CPE or supplier on a different version is not evidence for this component.
        aliases = {package: {key for key, rule in group.items() if "analyst" in rule.sources} for package, group in rules.items()}
        triggers = []
        for component_id, package, _ in installed:
            for key in suggestions[component_id] | aliases[package]:
                rule = rules[package][key]
                enabled = decisions.get(rule.id, enable_new and rule.default_enabled)
                triggers.append({"component_id": component_id, "rule_id": rule.id, "enabled": enabled})
        if triggers:
            db.session.execute(db.insert(AssetTrigger), triggers)


def add_shared_rule(asset_id: str, component: AssetSbomComponent, data: TriggerCreate, organization_id: str) -> list[AssetTrigger]:
    package = package_rule_key(component.inventory)
    existing = select(SoftwareMatchRule).filter_by(organization_id=organization_id, package_key=package)
    for saved in db.session.scalars(existing):
        if saved.phrase.casefold() == data.phrase.casefold() and set(saved.context) == set(data.context):
            return []
    rule = SoftwareMatchRule(organization_id, package, f"analyst:{BaseModel.uuid7_str()}", data.phrase, data.context, ["analyst"], False)
    # Share the phrase across installations. Adding an alias must not opt another asset in.
    installations = (
        select(AssetSbomComponent.id, AssetSbomImport.asset_id)
        .join(AssetSbomImport)
        .join(AssetTrigger, AssetTrigger.component_id == AssetSbomComponent.id)
        .join(SoftwareMatchRule)
        .where(
            SoftwareMatchRule.organization_id == organization_id,
            AssetSbomImport.organization_id == organization_id,
            SoftwareMatchRule.package_key == package,
        )
        .distinct()
    )
    current = []
    components = dict(db.session.execute(installations).all())
    components[component.id] = asset_id
    for component_id, installed_asset in components.items():
        trigger = AssetTrigger(component_id, rule, installed_asset == asset_id and data.enabled)
        db.session.add(trigger)
        if installed_asset == asset_id:
            current.append(trigger)
    return current


def start_match_run(asset_id: str, user: User, days: int = 30) -> AssetMatchRun:
    """Persist the run before enqueueing so a queue failure never loses an imported asset."""
    run = AssetMatchRun(asset_id, user.id, days)
    db.session.add(run)
    db.session.commit()
    manager = queue_manager.queue_manager
    if manager.queue_action_error() or not manager.enqueue_task(
        "misc",
        "asset_match_task",
        run.id,
        job_id=run.id,
        job_timeout=1800,
        meta={"task": "asset_match_task", "user_id": user.id, "worker_id": asset_id, "worker_type": "asset_match_task"},
    ):
        run.status, run.error = "FAILED", "Unable to queue the scan. Please try again."
        db.session.commit()
    return run


def match_evidence(rule: SoftwareMatchRule, fields: dict[str, str]) -> list[dict]:
    context = [phrase for phrase in rule.context if any(phrase_pattern(phrase).search(text) for text in fields.values())]
    if rule.context and not context:
        return []
    reasons = []
    for field, text in fields.items():
        if match := phrase_pattern(rule.phrase).search(text):
            start = max(0, match.start() - 80)
            end = match.end() + 80
            excerpt = ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
            reasons.append(
                {
                    "field": field,
                    "matched_text": match.group(),
                    "excerpt": excerpt,
                    "context": context,
                }
            )
    return reasons


def match_news_items(item_ids: list[str], asset_id: str | None = None) -> None:
    """Replace the affected article links in the same transaction as the article or scan batch."""
    if not item_ids or not db.session.scalar(select(AssetTrigger.id).where(AssetTrigger.enabled.is_(True)).limit(1)):
        return
    items = db.select(NewsItem).where(NewsItem.id.in_(item_ids)).order_by(NewsItem.id).with_for_update()
    items = items.options(load_only(NewsItem.title, NewsItem.content)).execution_options(populate_existing=True)
    fields = {}
    candidates = defaultdict(set)
    for item in db.session.scalars(items):
        fields[item.id] = article_fields(item)
        for text in fields[item.id].values():
            for word in matching_words(text):
                candidates[word].add(item.id)
    if not fields:
        return
    candidates[""] = set(fields)
    remove = db.delete(AssetArticleMatch).where(AssetArticleMatch.news_item_id.in_(list(fields)))
    rules = select(SoftwareMatchRule, AssetTrigger.id).join(AssetTrigger).where(AssetTrigger.enabled.is_(True))
    if asset_id:
        selected = asset_triggers(asset_id).with_only_columns(AssetTrigger.id)
        rules = rules.where(AssetTrigger.id.in_(selected))
        remove = remove.where(AssetArticleMatch.trigger_id.in_(selected))
    db.session.execute(remove.execution_options(synchronize_session=False))
    for words in batched(candidates, 2000):
        for rule, trigger_id in db.session.execute(rules.where(SoftwareMatchRule.anchor.in_(words)).with_for_update(read=True)):
            for item_id in candidates[rule.anchor]:
                if match_evidence(rule, fields[item_id]):
                    db.session.add(AssetArticleMatch(trigger_id, item_id))


def scan_batch(run: AssetMatchRun) -> None:
    from core.model.asset import Asset

    user = User.get(run.user_id)
    if (
        not user
        or not {"ASSETS_CREATE", "ASSETS_ACCESS", "ASSESS_ACCESS"}.issubset(user.get_permissions())
        or not db.session.scalar(Asset.accessible_query(user.organization).where(Asset.id == run.asset_id))
    ):
        run.status, run.error = "FAILED", "Access to the asset or intelligence is no longer available."
        return
    visible = Story.visible_query(user).with_only_columns(Story.id)
    query = select(NewsItem.id).where(NewsItem.story_id.in_(visible), NewsItem.id > run.cursor, NewsItem.collected <= run.created)
    if run.days:
        query = query.where(NewsItem.collected >= run.created - timedelta(days=run.days))
    ids = list(db.session.scalars(query.order_by(NewsItem.id).limit(ARTICLES_PER_BATCH)))
    if ids:
        match_news_items(ids, run.asset_id)
        run.processed += len(ids)
        run.cursor = ids[-1]
    run.status = "COMPLETED" if len(ids) < ARTICLES_PER_BATCH else "RUNNING"
