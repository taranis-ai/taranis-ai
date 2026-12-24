"""RQ Collector Tasks

Functions for collecting news from OSINT sources.
"""

from contextlib import contextmanager
from typing import Any

from models.queue_suspension import read_queue_state
from models.task import COLLECTION_STOPPED_MESSAGE, FAILURE_MESSAGES
from models.worker_parameters import effective_parameter_values
from niquests.exceptions import RequestException
from redis.exceptions import RedisError
from rq import Retry, get_current_job
from rq.job import Job
from rq.timeouts import JobTimeoutException

import worker.collectors
from worker.collectors.base_collector import (
    DIGEST_ARTICLE_FETCH_FAILED,
    RSS_ARTICLE_FETCH_FAILED,
    BaseCollector,
    CollectionPublishError,
    LinkedArticleFetchError,
    NoChangeError,
)
from worker.collectors.base_web_collector import BaseWebCollector, CollectorRequestError, HTTPNotModifiedError
from worker.collectors.mastodon_collector import MastodonCollectorError
from worker.collectors.rss_collector import (
    RSS_ALTERNATE_FEED_MESSAGE,
    RSS_INVALID_FEED_MESSAGE,
    EmptyRSSFeedError,
    RSSCollector,
    RSSCollectorError,
)
from worker.core_api import CoreApi, build_failure_task_result, build_success_task_result
from worker.http_client import http_session_scope
from worker.log import TaranisLogFormatter, TaranisLogger, logger
from worker.task_events import task_started
from worker.telemetry import instrument_job


@contextmanager
def collector_log_fmt(logger: TaranisLogger, collector_formatter: TaranisLogFormatter):
    stream_handler = logger.get_stream_handler()
    if stream_handler is None:
        yield
        return

    old_fmt = stream_handler.formatter
    stream_handler.setFormatter(collector_formatter)
    try:
        yield
    finally:
        stream_handler.setFormatter(old_fmt)


def collection_skip(job: Job | None) -> tuple[dict[str, str], int] | None:
    try:
        state = read_queue_state(job.connection, "collectors") if job else None
    except (RedisError, ValueError):
        logger.warning("Collector queue state could not be read")
        state = None
    if state is None or job is None:
        return {"error": "Collector queue unavailable. Collection was skipped."}, 503
    if state.stopped:
        return {"error": COLLECTION_STOPPED_MESSAGE}, 409
    if state.resumed_at != job.meta.get("collector_resumed_at", 0):
        return {"error": "Collector job predates the last resume and was skipped."}, 409
    return None


class Collector:
    def __init__(self):
        self.core_api = CoreApi()
        self.collectors = {
            "rss_collector": worker.collectors.RSSCollector(),
            "mastodon_collector": worker.collectors.MastodonCollector(),
            "simple_web_collector": worker.collectors.SimpleWebCollector(),
            "rt_collector": worker.collectors.RTCollector(),
            "misp_collector": worker.collectors.MispCollector(),
            "ppn_collector": worker.collectors.PPNCollector(),
        }

    def get_source(self, osint_source_id: str) -> dict[str, Any]:
        if source := self.core_api.get_osint_source(osint_source_id):
            return source
        raise LookupError(f"Source with id {osint_source_id} not found")

    def get_collector(self, source: dict[str, Any]) -> BaseCollector:
        if collector_type := source.get("type"):
            if collector := self.collectors.get(collector_type):
                return collector
            raise ValueError(f"Collector of type {collector_type} not implemented")
        raise ValueError(f"Source {source['id']} has no collector_type")


def _collector_result_data(osint_source_id: str, manual: bool, collector: BaseCollector) -> dict[str, Any]:
    data: dict[str, Any] = {"source_id": osint_source_id, "manual": manual}
    if http_validators := getattr(collector, "http_validators", None):
        data["http_validators"] = http_validators.copy()
    if mastodon_cursor := getattr(collector, "mastodon_cursor", None):
        data["mastodon_cursor"] = mastodon_cursor.copy()
    return data


def _persist_and_return_result(
    job,
    core_api: CoreApi,
    result_message: str,
    worker_id: str | None = None,
    worker_type: str | None = None,
    meta_status: str | None = None,
    reason: str | None = None,
    data: Any = None,
    retryable: bool = False,
) -> str:
    if not job:
        return result_message

    persisted_status = meta_status or "SUCCESS"

    if meta_status is not None:
        job.meta["status"] = meta_status
        job.meta["message"] = result_message
        job.save_meta()

    core_api.save_task_result(
        job.id,
        "collector_task",
        persisted_status,
        worker_id=worker_id,
        worker_type=worker_type,
        result=build_failure_task_result(
            result_message,
            reason=reason,
            retryable=retryable,
            data=data,
        ),
    )
    return result_message


@instrument_job
@http_session_scope()
@task_started
def collector_task(osint_source_id: str, manual: bool = False):
    """Collect news from an OSINT source.

    Args:
        osint_source_id: ID of the OSINT source to collect from
        manual: Whether this is a manual collection (not scheduled)

    Returns:
        str: Collection result message

    Raises:
        ValueError: If source or collector not found
        RuntimeError: If collection fails
    """
    job = get_current_job()
    if skipped := collection_skip(job):
        if not manual and job is not None and skipped[1] == 503:
            # The delayed-job scheduler checks the original resume generation before promotion.
            return Retry(max=(job.number_of_retries or 0) + 1, interval=15)
        return skipped
    core_api = CoreApi()
    collector = Collector()

    try:
        source = collector.get_source(osint_source_id)
        source["parameters"] = effective_parameter_values(source["type"], source.get("parameters", {}))
    except LookupError:
        result_message = f"Error: Source with id {osint_source_id} not found"
        logger.error(result_message)
        return _persist_and_return_result(
            job,
            core_api,
            result_message,
            worker_id=osint_source_id,
            worker_type="collector_task",
            meta_status="FAILURE",
            reason="source_not_found",
            data={"source_id": osint_source_id, "manual": manual},
        )

    collector_impl = collector.get_collector(source)
    worker_type = source.get("type") or "collector_task"
    formatter = TaranisLogFormatter(logger.module, custom_prefix=f"{collector_impl.name} {job.id if job else 'preview'}")
    task_description = (
        f"Collect: source '{source.get('name')}' with id {source.get('id')} using collector: '{collector_impl.name}' "
        f"with job id {job.id if job else 'preview'}"
    )

    dispatch_unconfirmed = False
    task_status = None
    reason = None

    logger.info(f"Starting collector task: {task_description}")
    with collector_log_fmt(logger, formatter):
        try:
            collection_result = collector_impl.collect(source, manual)
            result_message = f"'{source.get('name')}': {collection_result if collection_result is not None else 'Collection completed'}"
        except EmptyRSSFeedError as e:
            result_message = e.public_message
            logger.info(result_message)
            return _persist_and_return_result(
                job,
                core_api,
                result_message,
                worker_id=osint_source_id,
                worker_type=worker_type,
                meta_status="NOT_MODIFIED",
                reason="rss_feed_empty",
                data=_collector_result_data(osint_source_id, manual, collector_impl),
            )
        except NoChangeError as e:
            result_message = f"No changes: {e.message}"
            task_status = "NOT_MODIFIED"
            reason = "collector_not_modified"
            previous_status = source.get("status")
            if isinstance(e, HTTPNotModifiedError) and e.primary_resource and isinstance(previous_status, dict):
                previous_result = previous_status.get("result")
                previous_result = previous_result if isinstance(previous_result, dict) else {}
                previous_task_status = previous_status.get("status")
                preserve_http_failure = previous_task_status == "FAILURE" and bool(getattr(collector_impl, "http_validators", None))
                preserve_empty_feed = previous_task_status == "NOT_MODIFIED" and previous_result.get("reason") == "rss_feed_empty"
                previous_data = previous_result.get("data")
                previous_data = previous_data if isinstance(previous_data, dict) else {}
                previous_validators = previous_data.get("http_validators")
                preserve_warning = (
                    previous_task_status == "WARNING"
                    and previous_result.get("reason")
                    in (
                        "bot_scheduling_unconfirmed",
                        "rss_entry_limit",
                        "rss_empty_entries",
                        RSS_ARTICLE_FETCH_FAILED,
                        DIGEST_ARTICLE_FETCH_FAILED,
                    )
                    and isinstance(previous_validators, dict)
                    and previous_validators.get("url") == e.url
                )
                preserve_previous_result = preserve_http_failure or preserve_empty_feed or preserve_warning
                if preserve_previous_result and not (isinstance(collector_impl, BaseWebCollector) and collector_impl.collection_outcome):
                    result_data = dict(previous_data)
                    result_data.update(_collector_result_data(osint_source_id, manual, collector_impl))
                    previous_message = str(previous_result.get("message") or result_message)
                    unprefixed_message = previous_message.removeprefix("Error: ")
                    if preserve_empty_feed:
                        previous_message = EmptyRSSFeedError.public_message
                    elif isinstance(collector_impl, RSSCollector) and unprefixed_message.startswith(f"{RSS_INVALID_FEED_MESSAGE} at "):
                        alternate_detected = ". Suggested feed URL: " in unprefixed_message
                        previous_message = RSS_INVALID_FEED_MESSAGE + (RSS_ALTERNATE_FEED_MESSAGE if alternate_detected else "")
                    elif (
                        preserve_http_failure
                        and previous_result.get("reason") == "collection_failed"
                        and previous_message != unprefixed_message
                    ):
                        previous_message = FAILURE_MESSAGES["collection_failed"]
                    return _persist_and_return_result(
                        job,
                        core_api,
                        previous_message,
                        worker_id=osint_source_id,
                        worker_type=worker_type,
                        meta_status=previous_task_status,
                        reason=previous_result.get("reason"),
                        data=result_data,
                        retryable=previous_result.get("retryable") is True,
                    )
        except CollectionPublishError as exc:
            data = _collector_result_data(osint_source_id, manual, collector_impl)
            if validators := data.get("http_validators"):
                validators.update(etag=None, last_modified=None)
            data.update(story_ids=exc.story_ids, news_item_ids=exc.news_item_ids)
            message = f"Collection stopped after saving {len(exc.story_ids)} stories."
            if exc.timed_out:
                message = f"{FAILURE_MESSAGES['job_timeout']} {message}"
            _persist_and_return_result(
                job,
                core_api,
                message,
                worker_id=osint_source_id,
                worker_type=worker_type,
                meta_status="FAILURE",
                reason="job_timeout" if exc.timed_out else "collection_failed",
                data=data,
                retryable=exc.timed_out,
            )
            if exc.story_ids:
                core_api.run_post_collection_bots(osint_source_id, exc.story_ids)
            if exc.timed_out:
                raise JobTimeoutException(message) from None
            raise
        except JobTimeoutException:
            raise
        except Exception as exc:
            logger.error(f"Collector task failed ({type(exc).__name__}): {task_description}")
            if not isinstance(exc, (RequestException, MastodonCollectorError, LinkedArticleFetchError, RSSCollectorError)):
                logger.exception()
            reason = exc.reason if isinstance(exc, (MastodonCollectorError, LinkedArticleFetchError)) else "collection_failed"
            message = (
                exc.public_message
                if isinstance(exc, (MastodonCollectorError, LinkedArticleFetchError, RSSCollectorError, CollectorRequestError))
                else FAILURE_MESSAGES[reason]
            )

            # Save failure to database
            if job:
                core_api.save_task_result(
                    job.id,
                    "collector_task",
                    "FAILURE",
                    worker_id=osint_source_id,
                    worker_type=worker_type,
                    result=build_failure_task_result(
                        message,
                        reason=reason,
                        data=_collector_result_data(osint_source_id, manual, collector_impl),
                    ),
                )

            raise RuntimeError(message) from None

        else:
            if collector_impl.affected_story_ids:
                dispatch_unconfirmed = core_api.run_post_collection_bots(osint_source_id, sorted(collector_impl.affected_story_ids)) is None

    if isinstance(collector_impl, BaseWebCollector) and (outcome := collector_impl.collection_outcome):
        task_status, reason, message = outcome
        if task_status == "FAILURE":
            result_message = f"'{source.get('name')}': {message}"
        else:
            result_message = f"{result_message} {message}"

    data = _collector_result_data(osint_source_id, manual, collector_impl)
    if dispatch_unconfirmed:
        task_status = task_status or "WARNING"
        reason = reason or "bot_scheduling_unconfirmed"
        result_message += " Could not confirm post-collection bot scheduling."
        data["story_ids"] = sorted(collector_impl.affected_story_ids)

    return _persist_and_return_result(
        job,
        core_api,
        result_message,
        worker_id=osint_source_id,
        worker_type=worker_type,
        meta_status=task_status,
        reason=reason,
        data=data,
    )


@instrument_job
@http_session_scope()
@task_started
def collector_preview(osint_source_id: str):
    """Preview collection from an OSINT source without saving.

    Args:
        osint_source_id: ID of the OSINT source to preview

    Returns:
        Preview data from the collector
    """
    job = get_current_job()
    if skipped := collection_skip(job):
        return skipped
    collector = Collector()
    task_description = f"source {osint_source_id}, job {job.id if job else 'preview'}"
    try:
        source = collector.get_source(osint_source_id)
        source["parameters"] = effective_parameter_values(source["type"], source.get("parameters", {}))
        collector_impl = collector.get_collector(source)
        formatter = TaranisLogFormatter(logger.module, custom_prefix=f"{collector_impl.name} preview")
        with collector_log_fmt(logger, formatter):
            logger.info(f"Starting preview for {task_description}")
            preview_result = collector_impl.preview_collector(source)
    except NoChangeError:
        logger.info("No changes detected during preview")
        preview_result = []
    except JobTimeoutException:
        raise
    except Exception as exc:
        reason = exc.reason if isinstance(exc, (MastodonCollectorError, LinkedArticleFetchError)) else "preview_failed"
        message = FAILURE_MESSAGES[reason]
        logger.error(f"Collector preview failed for {task_description} ({type(exc).__name__})")
        if job:
            collector.core_api.save_task_result(
                job.id,
                "collector_preview",
                "FAILURE",
                worker_id=osint_source_id,
                result=build_failure_task_result(message, reason=reason, data={"source_id": osint_source_id}),
            )
        raise RuntimeError(message) from None

    if job:
        collector.core_api.save_task_result(
            job.id,
            "collector_preview",
            "PREVIEW",
            worker_id=osint_source_id,
            result=build_success_task_result(
                default_message=f"Preview for source {osint_source_id} collected",
                data=preview_result,
            ),
        )

    return preview_result


@instrument_job
@http_session_scope()
@task_started
def fetch_single_news_item(parameters: dict[str, Any]):
    job = get_current_job()
    if skipped := collection_skip(job):
        return skipped
    collector = worker.collectors.SimpleWebCollector()
    worker_type = "simple_web_collector"
    collector_parameters = parameters["parameters"]
    web_url = collector_parameters.get("WEB_URL")
    worker_id = str(web_url or (job.id if job else "preview"))
    formatter = TaranisLogFormatter(logger.module, custom_prefix=f"{collector.name} {job.id if job else 'preview'}")
    task_description = f"Fetching news item from {web_url} ({job.id if job else 'preview'})"
    logger.info(f"Starting collector task: {task_description}")
    core_api = CoreApi()
    result: dict[str, Any]
    with collector_log_fmt(logger, formatter):
        try:
            parameters = {**parameters, "parameters": effective_parameter_values(worker_type, collector_parameters)}
            try:
                with collector.open_source(parameters):
                    collector.configure_primary_http_resource(parameters, collector.web_url, manual=True)
                    result = collector.publish_articles(collector.collect_news(), parameters, parameters["parameters"].get("TLP_LEVEL"))
            except CollectionPublishError as exc:
                if not exc.story_ids:
                    raise
                warning = "Collection stopped before all articles were saved."
                result = {
                    "message": f"Collected {len(exc.story_ids)} stories. {warning}",
                    "warning": warning,
                    "story_ids": exc.story_ids,
                    "news_item_ids": exc.news_item_ids,
                }
            if outcome := collector.collection_outcome:
                _, _, warning = outcome
                result["warning"] = f"{result['warning']} {warning}" if result.get("warning") else warning
                result["message"] += f" {warning}"
            if (
                collector.collect_images
                and result["story_ids"]
                and core_api.run_post_collection_bots(parameters["id"], result["story_ids"]) is None
            ):
                warning = "Could not confirm post-collection bot scheduling."
                result["warning"] = f"{result['warning']} {warning}" if result.get("warning") else warning
                result["message"] += f" {warning}"
        except NoChangeError as e:
            logger.info(f"No changes detected: {e}")
            result_message = "No changes detected."
            if job:
                job.meta["status"] = "NOT_MODIFIED"
                job.meta["message"] = result_message
                job.save_meta()

            # Save task result to database
            if job:
                core_api.save_task_result(
                    job.id,
                    "collector_task",
                    "NOT_MODIFIED",
                    worker_id=worker_id,
                    worker_type=worker_type,
                    result=build_failure_task_result(
                        result_message,
                        reason="collector_not_modified",
                        data={"source_id": worker_id},
                    ),
                )

            return {"message": result_message}
        except Exception as exc:
            logger.exception("Failed to fetch news items from URL")
            message = "Failed to fetch news items. Check the URL and collection settings, or see worker logs for details."
            reason = "collection_failed"
            if isinstance(exc, LinkedArticleFetchError):
                reason, message = exc.reason, exc.public_message
            if job:
                core_api.save_task_result(
                    job.id,
                    "collector_task",
                    "FAILURE",
                    worker_id=worker_id,
                    worker_type=worker_type,
                    result=build_failure_task_result(
                        message,
                        reason=reason,
                        data={"source_id": worker_id},
                    ),
                )
            raise RuntimeError(message) from None
    if job:
        core_api.save_task_result(
            job.id,
            "collector_task",
            "WARNING" if result.get("warning") else "SUCCESS",
            worker_id=worker_id,
            worker_type=worker_type,
            result=build_success_task_result(
                default_message=result["message"],
                data=result,
            ),
        )
    return result
