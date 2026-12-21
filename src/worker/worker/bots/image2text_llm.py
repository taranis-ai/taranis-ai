from collections.abc import Callable
from itertools import batched
from json import JSONDecodeError

from llm_bot.client import LLMClient
from llm_bot.schemas import Image2TextRequest, Image2TextResponse
from llm_bot.tasks.image2text import parse_image2text_response, prepare_image2text
from llm_bot.tasks.llm_utils import InvalidLLMOutputError, LLMTask, MissingOutputTextError
from pydantic import ValidationError
from rq import Retry

from worker.llm import get_llm_client, run_llm_task
from worker.llm_batch import BatchProcessor
from worker.log import logger


# llm-bot 0.2.0 can raise TypeError or AttributeError for malformed provider envelopes.
INVALID_CAPTION = (JSONDecodeError, InvalidLLMOutputError, MissingOutputTextError, ValidationError, TypeError, AttributeError)


async def _realtime_caption(task: LLMTask[Image2TextResponse], client: LLMClient) -> str | None:
    try:
        return (await task.run(client)).description
    except INVALID_CAPTION:
        return None


def _image_task(image_id: str, mime_type: str, read_image: Callable[[str], bytes | None]) -> LLMTask[Image2TextResponse] | None:
    if not (data := read_image(image_id)):
        return None
    try:
        request = Image2TextRequest.model_validate({"data": data, "mime_type": mime_type})
    except ValidationError:
        logger.warning(f"Invalid stored image for Image2Text: {image_id}")
        return None
    task = prepare_image2text(request)
    # Without alt text, llm-bot prepares the vision caption task directly.
    if isinstance(task, LLMTask):
        return task
    raise TypeError("llm-bot returned an alt text review task for an image without alt text")


def describe_with_llm(
    parameters: dict, images: dict[str, str], read_image: Callable[[str], bytes | None], descriptions: dict[str, str]
) -> Retry | None:
    client = get_llm_client(parameters)
    save = parameters.get("_save_llm_batch_state") or (lambda: None)
    # The bot task reports this list as the stage's token usage; invalid captions count too.
    usage = parameters.get("_llm_batch_state", {}).setdefault("usage", [])
    if parameters["llm_endpoint"].get("processing_mode") != "openrouter_batch":
        for image_id, mime_type in images.items():
            if image_id in descriptions or not (task := _image_task(image_id, mime_type, read_image)):
                continue
            caption = run_llm_task(_realtime_caption(task, client))
            usage.extend(client.usage)
            client.usage.clear()
            if caption:
                descriptions[image_id] = caption
                save()
        return None

    batches = parameters["_llm_batch_state"].setdefault("image_batches", {})
    waiting = False
    # Bound base64 uploads in memory. A saved batch needs only image IDs to poll and parse its results.
    for group in batched(images.items(), 4):
        state = batches.setdefault(group[0][0], {})
        if state.get("done"):
            continue
        processor = BatchProcessor(client, state, save)
        if "batches" in state:
            if (responses := processor.poll()) is None:
                waiting = True
                continue
            for index, image_id in enumerate(state["image_ids"]):
                body = responses[str(index)]
                usage.append(body.get("usage"))
                try:
                    if client.api_mode == "chat_completions":
                        body = client._normalize_chat_completions_response(body)
                    descriptions[image_id] = parse_image2text_response(body).description
                except INVALID_CAPTION:
                    logger.warning(f"Invalid batch caption for image {image_id}")
        else:
            tasks = {image_id: task for image_id, mime_type in group if (task := _image_task(image_id, mime_type, read_image))}
            if tasks:
                state["image_ids"] = list(tasks)
                processor.submit(list(tasks.values()))
                waiting = True
                continue
        state.clear()
        state["done"] = True
        save()
    return Retry(max=600, interval=300) if waiting else None
