import binascii
import hashlib
import json
import mimetypes
from base64 import b64decode
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, case, cast, false, func, null
from sqlalchemy.orm import Mapped, contains_eager, deferred, joinedload, lazyload, load_only, relationship, selectinload
from sqlalchemy.sql import Select

from core.log import logger
from core.managers import queue_manager
from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.product_type import ProductType
from core.model.report_item import ReportItem
from core.model.report_item_type import ReportItemType
from core.model.role_based_access import ItemType
from core.model.story import ReportItemStory, Story
from core.model.user import User
from core.service.role_based_access import RBACQuery, RoleBasedAccessService


class Product(BaseModel):
    __tablename__ = "product"

    RESTRICTED_REPORTS_MESSAGE = "Some linked reports are restricted; only title and description can be edited."
    RESTRICTED_STORIES_MESSAGE = "Some linked reports contain stories you are not allowed to read; only title and description can be edited."
    RESTRICTED_RENDER_MESSAGE = "Some linked reports or stories are restricted, so the render can't be shown or downloaded."
    NO_ACCESS_MESSAGE = "User is not allowed to access product"
    AUTO_PUBLISH_RESTRICTED_MESSAGE = (
        "Automatic publishing was turned off because the user who triggered it can't read all linked reports or stories. "
        "A user with access to all linked content can turn automatic publishing back on or publish this product manually."
    )

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    title: Mapped[str] = db.Column(db.String(), nullable=False)
    description: Mapped[str] = db.Column(db.String())

    created: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow)
    auto_publish: Mapped[bool] = db.Column(db.Boolean, default=False)
    # Set when auto-publish was turned off because the acting user couldn't read all linked content.
    auto_publish_restricted: Mapped[bool] = db.Column(db.Boolean, default=False, nullable=False, server_default=false())

    product_type_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("product_type.id"))
    product_type: Mapped["ProductType"] = relationship("ProductType")

    report_items: Mapped[list["ReportItem"]] = relationship("ReportItem", secondary="product_report_item")
    story_count: int | None = None
    default_publisher: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("publisher_preset.id"), nullable=True)
    last_rendered: Mapped[datetime | None] = db.Column(db.DateTime)
    last_published_url: Mapped[str | None] = db.Column(db.Text, nullable=True)
    render_result = deferred(db.Column(db.Text))

    def __init__(
        self,
        title: str,
        product_type_id: str,
        description: str = "",
        auto_publish: bool = False,
        report_items: list[str] | None = None,
        default_publisher: str | None = None,
        id: str | None = None,
    ):
        self.id = self.normalize_uuid_id(id)
        self.title = title
        self.description = description
        self.product_type_id = product_type_id
        self.auto_publish = auto_publish
        self.default_publisher = default_publisher
        if report_items is not None:
            self.report_items = ReportItem.get_bulk(report_items)

    @classmethod
    def add(cls, data: dict[str, Any], user_id: str | None = None) -> "Product":
        product = cls.from_dict(data)
        db.session.add(product)
        db.session.flush()
        restricted = user_id is not None and product.get_access_restriction(User.get(user_id)) is not None
        if restricted and product.auto_publish:
            product.disable_auto_publish_for_restricted_content()
        db.session.commit()
        if data.get("report_items") is not None and not restricted:
            queue_manager.queue_manager.generate_product(product.id, countdown=5, user_id=user_id)
        return product

    @classmethod
    def get_filter_query_with_acl(cls, filter_args: dict, user: User) -> Select:
        query = cls.get_filter_query(filter_args)
        rbac = RBACQuery(user=user, resource_type=ItemType.PRODUCT_TYPE)
        return RoleBasedAccessService.filter_query_with_acl(query, rbac)

    def get_supported_reports(self, user: User | None = None) -> list[ReportItem]:
        """Return readable linked reports and compatible choices for the product editor."""
        allowed_type_ids = [rt.id for rt in self.product_type.report_types] if self.product_type else []
        linked_report_ids = [report.id for report in self.report_items]
        query = ReportItem.visible_query(user) if user else db.select(ReportItem)
        query = (
            query.where(db.or_(ReportItem.id.in_(linked_report_ids), ReportItem.report_item_type_id.in_(allowed_type_ids)))
            .order_by(ReportItem.title, ReportItem.id)
            .options(
                lazyload(ReportItem.attributes),
                load_only(ReportItem.id, ReportItem.title, ReportItem.created, ReportItem.report_item_type_id),
                joinedload(ReportItem.report_item_type).load_only(ReportItemType.title),
                selectinload(ReportItem.stories).load_only(Story.id),
            )
        )
        return list(db.session.execute(query).scalars().all())

    def has_restricted_reports(self, user: User | None) -> bool:
        if user is None or not self.report_items:
            return False
        report_ids = {report.id for report in self.report_items}
        query = db.select(ReportItem.id).outerjoin(ReportItemType).where(ReportItem.id.in_(report_ids))
        query = RoleBasedAccessService.filter_query_with_acl(query, RBACQuery(user=user, resource_type=ItemType.REPORT_ITEM_TYPE))
        query = RoleBasedAccessService.filter_report_query_with_tlp(query, user)
        return report_ids != set(db.session.execute(query).scalars())

    def has_hidden_stories(self, user: User | None) -> bool:
        """Whether a linked Report the user can read contains stories they can't read; restricted Reports are checked separately."""
        if user is None or not self.report_items:
            return False
        return db.session.execute(self._hidden_story_product_ids_query(user, [self.id]).limit(1)).first() is not None

    def get_access_restriction(self, user: User | None) -> str | None:
        """Why the user may only edit title and description: restricted linked Reports, or hidden Stories in readable ones."""
        if self.has_restricted_reports(user):
            return self.RESTRICTED_REPORTS_MESSAGE
        if self.has_hidden_stories(user):
            return self.RESTRICTED_STORIES_MESSAGE
        return None

    def get_visible_render(self, user: User | None) -> tuple[str | None, str | None]:
        if user is None:
            return self.render_result, None

        # Check current links and select the blob in one snapshot, independent of loaded ORM relationships.
        query = (
            self.get_filter_query_with_acl({}, user)
            .with_only_columns(Product.render_result)
            .where(
                Product.id == self.id,
                Product.product_type_id == self.product_type_id,
                Product.id.not_in(self._restricted_product_ids_query(user, [self.id])),
            )
        )
        row = db.session.execute(query).one_or_none()
        if row is None:
            return None, self.get_access_restriction(user) or self.RESTRICTED_RENDER_MESSAGE
        return row[0], None

    def get_action_error(self, user_id: str | None) -> str | None:
        """Why the user may not act on this product."""
        if user_id is None:
            return None
        user = User.get(user_id)
        if not user or not self.product_type.allowed_with_acl(user, require_write_access=False):
            return self.NO_ACCESS_MESSAGE
        if restriction := self.get_access_restriction(user):
            logger.info("Blocked product action for user %s: product %s has restricted report content", user_id, self.id)
            return restriction
        return None

    def get_auto_publish_error(self, user_id: str | None) -> str | None:
        """Why auto-publish can't run for the user. Restricted linked content also turns auto-publish off on the product."""
        error = self.get_action_error(user_id)
        if error and error != self.NO_ACCESS_MESSAGE:
            self.disable_auto_publish_for_restricted_content()
            db.session.commit()
            return self.AUTO_PUBLISH_RESTRICTED_MESSAGE
        return error

    def disable_auto_publish_for_restricted_content(self) -> None:
        """Turn auto-publish off instead of rendering content the acting user can't read; the product shows a notice to everyone."""
        logger.info("Turned off auto-publish for product %s: the acting user can't read all linked content", self.id)
        self.auto_publish = False
        self.auto_publish_restricted = True

    @classmethod
    def get_filter_query(cls, filter_args: dict) -> Select:
        query = db.select(cls).join(ProductType, cls.product_type_id == ProductType.id)

        if search := filter_args.get("search"):
            query = query.filter(
                db.or_(Product.title.ilike(f"%{search}%"), Product.description.ilike(f"%{search}%"), ProductType.title.ilike(f"%{search}%"))
            )

        if filter_range := filter_args.get("range"):
            filter_range = filter_range.upper()
            date_limit = BaseModel.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)

            if filter_range == "WEEK":
                date_limit -= timedelta(days=date_limit.weekday())

            elif filter_range == "MONTH":
                date_limit = date_limit.replace(day=1)

            query = query.filter(Product.created >= date_limit)

        return query

    @classmethod
    def default_sort_column(cls) -> str:
        return "created_desc"

    @classmethod
    def _add_sorting_to_query(cls, filter_args: dict[str, Any], query: Select, *, user: User | None = None) -> Select:
        """Order products by the requested column; story counts only include reports the user can access."""
        order = filter_args.get("order") or filter_args.get("sort") or cls.default_sort_column()
        order = {"DATE_DESC": "created_desc", "DATE_ASC": "created_asc"}.get(order, order)
        descending = order.endswith("_desc")
        if order in {"report_items_asc", "report_items_desc"}:
            column = db.select(func.count()).where(ProductReportItem.product_id == cls.id).correlate(cls).scalar_subquery()
        elif order in {"type_asc", "type_desc"}:
            column = cast(ProductType.type, String)
        elif order in {"story_count_asc", "story_count_desc"}:
            story_count_query = cls._accessible_story_query(
                db.select(func.count(func.distinct(ReportItemStory.story_id))).select_from(ProductReportItem), user
            )
            column = story_count_query.where(ProductReportItem.product_id == cls.id).correlate(cls).scalar_subquery()
            if user is not None:
                # Restricted products have no story count; sorting by the hidden count would reveal it.
                column = case((cls.id.in_(cls._restricted_product_ids_query(user)), null()), else_=column)
                sort_key = column.desc() if descending else column.asc()
                return query.order_by(None).order_by(sort_key.nulls_last(), cls.id.desc() if descending else cls.id.asc())
        else:
            return super()._add_sorting_to_query({"order": order}, query).order_by(cls.id.desc() if descending else cls.id.asc())
        return query.order_by(None).order_by(column.desc() if descending else column.asc(), cls.id.desc() if descending else cls.id.asc())

    @classmethod
    def get_all_for_api(cls, filter_args: dict[str, Any] | None, with_count: bool = False, user=None) -> tuple[dict[str, Any], int]:
        """List products with their distinct story counts, limited to reports the user can access."""
        filter_args = filter_args or {}
        base_query = cls.get_filter_query_with_acl(filter_args, user) if user else cls.get_filter_query(filter_args)
        query = base_query if cls._should_fetch_all(filter_args) else cls._add_paging_to_query(filter_args, base_query)
        query = cls._add_sorting_to_query(filter_args, query, user=user).options(
            contains_eager(cls.product_type).load_only(ProductType.type),
            selectinload(cls.report_items).load_only(ReportItem.id).lazyload(ReportItem.attributes),
        )
        products = cls.get_filtered(query) or []
        items = cls.to_list(products)
        product_ids = [product.id for product in products]
        story_counts = cls.get_story_counts(product_ids, user)
        restricted_ids = cls.get_restricted_ids(product_ids, user)
        for item in items:
            # Users who can't read every linked report and story get no story count at all.
            item["story_count"] = None if item["id"] in restricted_ids else story_counts.get(item["id"], 0)

        response: dict[str, Any] = {"items": items}
        if with_count:
            response["total_count"] = cls.get_filtered_count(base_query)
        return response, 200

    @classmethod
    def get_for_api(cls, item_id: str, user: User | None = None, include_render: bool = True) -> tuple[dict[str, Any], int]:
        query = (
            cls.get_filter_query({})
            .where(cls.id == item_id)
            .options(
                contains_eager(cls.product_type).selectinload(ProductType.report_types).load_only(ReportItemType.id),
                selectinload(cls.report_items).load_only(ReportItem.id).lazyload(ReportItem.attributes),
            )
        )
        item = cls.get_first(query)
        if item is None:
            return {"error": "Product not found"}, 404
        if user and not item.product_type.allowed_with_acl(user, require_write_access=False):
            return {"error": "User is not allowed to read product"}, 403
        return item.to_detail_dict(user=user, include_render=include_render), 200

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict(exclude={"render_result"})
        data["type"] = self.product_type.type
        data["report_items"] = [report_item.id for report_item in self.report_items if report_item]
        return data

    @classmethod
    def get_choices_for_api(cls, user: User) -> tuple[dict[str, Any], int]:
        query = (
            cls.get_filter_query_with_acl({}, user)
            .with_only_columns(cls.id, cls.title, ProductType.title.label("product_type_title"))
            .order_by(cls.title, cls.id)
        )
        return {"items": [dict(row) for row in db.session.execute(query).mappings()]}, 200

    def to_detail_dict(self, user: User | None = None, include_render: bool = True) -> dict[str, Any]:
        data = self.to_dict()
        if include_render:
            data["render_result"], restriction = self.get_visible_render(user)
            data["render_access_warning"] = self.RESTRICTED_RENDER_MESSAGE if restriction else None
        else:
            restriction = self.get_access_restriction(user)
        data["report_access_warning"] = restriction
        data["supported_reports"] = [r.to_supported_products_dict() for r in self.get_supported_reports(user)]
        data["mime_type"] = self.product_type.get_mimetype() if self.product_type else None
        return data

    def to_worker_dict(self) -> dict[str, Any]:
        data = {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "type": self.product_type.type,
            "type_id": self.product_type.id,
            "mime_type": self.product_type.get_mimetype(),
            "report_items": [report_item.to_product_dict() for report_item in self.report_items if report_item],
            "parameters": self.product_type.to_worker_dict()["parameters"],
        }
        data["render_revision"] = hashlib.sha256(json.dumps(data, separators=(",", ":"), default=str).encode()).hexdigest()
        return data

    @classmethod
    def test_if_valid_render_result(cls, render_result: str) -> bool:
        """
        Test if render_result is a valid base64 string
        :return: True if valid, False otherwise
        """
        try:
            b64decode(render_result)
            return True
        except (binascii.Error, TypeError, ValueError):
            logger.exception()
            return False

    def update_render(self, render_result: str) -> bool:
        if self.test_if_valid_render_result(render_result):
            self.last_rendered = self.utcnow()
            self.render_result = render_result
            db.session.commit()
            return True

        return False

    @classmethod
    def update_render_for_id(cls, product_id: str, render_result: str, render_revision: str):
        # Report invalidation updates this same row. SQLite needs a write to acquire the lock.
        if db.engine.dialect.name == "sqlite":
            db.session.execute(db.update(cls).where(cls.id == product_id).values(last_rendered=cls.last_rendered))
        db.session.expire_all()
        if not (product := db.session.get(cls, product_id, with_for_update=True)):
            db.session.rollback()
            return {"error": "Product not found"}, 404
        if render_revision != product.to_worker_dict()["render_revision"]:
            db.session.rollback()
            logger.warning("Discarded stale render result for Product %s", product_id)
            return {"error": "Stale product render"}, 409
        if product.update_render(render_result):
            logger.debug(f"Render result for Product {product_id} updated")
            return {"message": "Product updated"}, 200
        db.session.rollback()
        return {"error": "Product not updated"}, 500

    def get_file_name(self) -> str:
        product_title = self.title
        mime_type = self.product_type.get_mimetype()

        file_extension = mimetypes.guess_extension(mime_type, strict=False)
        if file_extension == ".stix":
            file_extension = ".json"
        return f"{product_title}_{datetime.now(UTC).strftime('%d-%m-%Y_%H-%M')}{file_extension}"

    @classmethod
    def get_render(cls, product_id: str):
        if (product := cls.get(product_id)) and product.render_result:
            return {"mime_type": product.product_type.get_mimetype(), "blob": product.render_result, "filename": product.get_file_name()}
        return None

    @classmethod
    def update(cls, product_id: str, data, user: User | None = None) -> tuple[dict, int]:
        product = Product.get(product_id)
        if product is None:
            return {"error": "Product not found"}, 404
        if user and not product.product_type.allowed_with_acl(user, require_write_access=False):
            return {"error": "User is not allowed to access product"}, 403

        from core.service.report_story_sync import ReportStorySyncService

        # Lock Reports before the first Product write, the order every Report write uses.
        ReportStorySyncService.lock_reports([report.id for report in product.report_items] + list(data.get("report_items") or []))
        # A relink may have committed while we waited; check access against the current links.
        db.session.expire(product, ["report_items"])
        ReportStorySyncService.lock_reports(report.id for report in product.report_items)

        if restriction := product.get_access_restriction(user):
            locked_values = {
                "product_type_id": product.product_type_id,
                "auto_publish": product.auto_publish,
                "default_publisher": product.default_publisher,
            }
            submitted = dict(data)
            if "default_publisher" in submitted:
                # The editor submits "" for no publisher; compare it as None.
                submitted["default_publisher"] = submitted["default_publisher"] or None
            changed_reports = "report_items" in data and set(data["report_items"] or []) != {report.id for report in product.report_items}
            if changed_reports or any(key in submitted and submitted[key] != value for key, value in locked_values.items()):
                return {"error": restriction}, 403
            if title := data.get("title"):
                product.title = title
            if "description" in data:
                product.description = data["description"]
            db.session.commit()
            return {
                "message": "Product details updated. Rendering was skipped because of restricted report content.",
                "id": product.id,
                "product": product.to_detail_dict(user=user),
            }, 200

        product_type = ProductType.get(data.get("product_type_id", product.product_type_id))
        if product_type is None:
            return {"error": "Product type not found"}, 404
        if user and not product_type.allowed_with_acl(user, require_write_access=False):
            return {"error": "User does not have access to this product type"}, 403

        report_item_ids = data.get("report_items")
        if user and report_item_ids:
            response, status = ProductType.get_choices_for_api(user, report_item_ids)
            if status != 200:
                return response, status
        report_items = product.report_items if report_item_ids is None else ReportItem.get_bulk(report_item_ids)
        selected_report_type_ids = {report_item.report_item_type_id for report_item in report_items if report_item.report_item_type_id}
        if not product_type.supports_report_types(selected_report_type_ids):
            logger.warning(
                "Rejected product type %s for product %s; selected report types: %s",
                product_type.id,
                product.id,
                sorted(selected_report_type_ids),
            )
            return {"error": "Selected product type does not support the selected reports"}, 400

        mime_type_changed = product_type.get_mimetype() != product.product_type.get_mimetype()

        if title := data.get("title"):
            product.title = title

        product.description = data.get("description")
        product.product_type = product_type
        product.render_result = None
        product.last_rendered = None
        if mime_type_changed:
            product.last_published_url = None
        if report_item_ids is not None:
            product.report_items = report_items

        if "auto_publish" in data:
            product.auto_publish = data.get("auto_publish")
        if product.auto_publish:
            product.auto_publish_restricted = False
        if "default_publisher" in data:
            product.default_publisher = data.get("default_publisher") or None

        db.session.commit()
        queue_manager.queue_manager.generate_product(product.id, user_id=user.id if user else None)
        return {"message": "Product updated", "id": product.id, "product": product.to_detail_dict(user=user)}, 200

    @classmethod
    def get_for_worker(cls, item_id: str) -> tuple[dict[str, Any], int]:
        if item := cls.get(item_id):
            return item.to_worker_dict(), 200
        return {"error": f"{cls.__name__} not found"}, 404

    @classmethod
    def get_story_counts(cls, product_ids: list[str], user: User | None = None) -> dict[str, int]:
        """Number of distinct stories across all reports linked to each product that the user can access."""
        if not product_ids:
            return {}
        query = cls._accessible_story_query(
            db.select(ProductReportItem.product_id, func.count(func.distinct(ReportItemStory.story_id))), user
        )
        query = query.where(ProductReportItem.product_id.in_(product_ids)).group_by(ProductReportItem.product_id)
        return dict(db.session.execute(query).tuples().all())

    @classmethod
    def get_restricted_ids(cls, product_ids: list[str], user: User | None) -> set[str]:
        """Products with a linked Report the user can't access, or a Story they can't read in an accessible one."""
        if user is None or not product_ids:
            return set()
        return set(db.session.execute(cls._restricted_product_ids_query(user, product_ids)).scalars())

    @classmethod
    def _restricted_product_ids_query(cls, user: User, product_ids: list[str] | None = None):
        """IDs of products that are restricted for the user, optionally limited to `product_ids`."""
        readable_reports = db.select(ReportItem.id).outerjoin(ReportItemType)
        readable_reports = RoleBasedAccessService.filter_query_with_acl(
            readable_reports, RBACQuery(user=user, resource_type=ItemType.REPORT_ITEM_TYPE)
        )
        readable_reports = RoleBasedAccessService.filter_report_query_with_tlp(readable_reports, user)
        restricted_reports = db.select(ProductReportItem.product_id).where(ProductReportItem.report_item_id.not_in(readable_reports))
        if product_ids is not None:
            restricted_reports = restricted_reports.where(ProductReportItem.product_id.in_(product_ids))
        return restricted_reports.union(cls._hidden_story_product_ids_query(user, product_ids))

    @classmethod
    def _hidden_story_product_ids_query(cls, user: User, product_ids: list[str] | None = None) -> Select:
        """Products whose accessible linked Reports contain a Story the user can't read."""
        query = cls._accessible_story_query(db.select(ProductReportItem.product_id).select_from(ProductReportItem), user).where(
            ReportItemStory.story_id.not_in(Story.visible_query(user, db.select(Story.id)))
        )
        return query.where(ProductReportItem.product_id.in_(product_ids)) if product_ids is not None else query

    @staticmethod
    def _accessible_story_query(query: Select, user: User | None) -> Select:
        """Join product reports to their stories, excluding reports hidden from the user by report type ACL or TLP."""
        query = query.join(ReportItemStory, ReportItemStory.report_item_id == ProductReportItem.report_item_id)
        if user is None:
            return query
        query = query.join(ReportItem, ReportItem.id == ProductReportItem.report_item_id).outerjoin(
            ReportItemType, ReportItemType.id == ReportItem.report_item_type_id
        )
        query = RoleBasedAccessService.filter_query_with_acl(query, RBACQuery(user=user, resource_type=ItemType.REPORT_ITEM_TYPE))
        return RoleBasedAccessService.filter_report_query_with_tlp(query, user)


class ProductReportItem(BaseModel):
    product_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("product.id", ondelete="CASCADE"), primary_key=True)
    report_item_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("report_item.id", ondelete="CASCADE"), primary_key=True)

    @classmethod
    def assigned(cls, report_id) -> bool:
        query = db.select(db.exists().where(cls.report_item_id == report_id))
        return db.session.execute(query).scalar_one()
