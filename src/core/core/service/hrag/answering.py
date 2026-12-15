"""Stream only the answer field, then validate the complete grounded response."""

import re
from dataclasses import replace
from typing import TYPE_CHECKING

from llm_bot.schemas import HragRequest, HragResponse, ImageInput
from llm_bot.tasks.hrag import prepare_hrag
from llm_bot.tasks.llm_utils import InvalidLLMOutputError, MissingOutputTextError
from pydantic_core import from_json

from core.service.hrag.retrieval import run_inference


if TYPE_CHECKING:
    from models.hrag import HragResult

    from core.service.chat import ChatClient, ChatTurnStream


class AnswerClient:
    def __init__(self, client: "ChatClient", stream: "ChatTurnStream"):
        self.client = client
        self.stream = stream

    async def create_response(self, system_input: str, user_input: str | ImageInput, response_format: dict | None = None) -> dict:
        if not isinstance(user_input, str):
            raise TypeError("HRAG requires text input")
        buffer = ""
        self.stream.retract()

        def receive(delta: str) -> None:
            nonlocal buffer
            buffer += delta
            try:
                partial = from_json(buffer, allow_partial="trailing-strings")
            except ValueError:
                return
            answer = partial.get("answer") if isinstance(partial, dict) else None
            if isinstance(answer, str) and len(answer) > len(self.stream.content) and answer.startswith(self.stream.content):
                self.stream.add(answer[len(self.stream.content) :])

        return self.client.create_response(
            [{"role": "user", "content": user_input}], receive, prompt=system_input, response_format=response_format
        )


def synthesize(question: str, history: list[dict], result: "HragResult", client: "ChatClient", stream: "ChatTurnStream") -> str:
    if not result.evidence:
        message = (
            "Die indexierten Belege reichen nicht aus, um diese Frage zu beantworten."
            if client.language == "de"
            else "Insufficient indexed evidence to answer this question."
        )
        stream.add(message)
        return message
    request = HragRequest.model_validate(
        {
            "question": question,
            "conversation": history,
            "notices": result.notices,
            "passages": [
                {"id": evidence.citation, "source": evidence.news_item_id, "text": evidence.quote}
                for evidence in result.evidence
                if evidence.branch == "vector"
            ],
            "graph_facts": [
                {
                    "id": evidence.citation,
                    "source": evidence.news_item_id,
                    "fact": f"{evidence.description} ({evidence.assertion or 'mention'}): {evidence.quote}",
                }
                for evidence in result.evidence
                if evidence.branch == "graph"
            ],
        }
    )
    task = prepare_hrag(request)
    # ChatClient adds the analyst's profile language; drop the library's question-language directive.
    prompt = task.system_input.replace(" and in the question's language", "")
    prompt += (
        "\nReturn an object with answer, citations and insufficient_evidence. "
        "Use one ID per bracket in the answer, for example [G1][V1]. "
        'In citations, list the distinct IDs used inline in answer as bare strings, for example ["G1", "V1"].'
    )
    parse_response = task.parse_response

    def parse(body: dict) -> HragResponse:
        answer = parse_response(body)
        # The library validates the structured IDs. The renderer requires exactly one ID per bracket.
        inline_ids = {group for group in re.findall(r"\[([^\[\]]+)\]", answer.answer) if re.search(r"\b[GV]\d+\b", group)}
        if inline_ids != set(answer.citations):
            raise InvalidLLMOutputError("Answer citations do not match supplied evidence")
        return answer

    task = replace(task, system_input=prompt, parse_response=parse)
    try:
        answer = run_inference(task.run(AnswerClient(client, stream)), client.deadline)
    except (ValueError, MissingOutputTextError):
        from core.service.chat import ChatProviderError

        raise ChatProviderError("HRAG provider returned an invalid grounded answer") from None
    if not answer.answer.startswith(stream.content):
        stream.content = ""
    stream.add(answer.answer[len(stream.content) :])
    return answer.answer
