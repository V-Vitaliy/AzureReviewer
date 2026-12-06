import logging
import os
import re
import sys
from uuid import uuid4

from openai import OpenAI
from pydantic import ValidationError

from .errors import ReviewerError
from .git_diff import Changes
from .models import Chunk, Review
from .prompt import instructions, review_input

LOG = logging.getLogger(__name__)
ATTEMPTS = 2
MAX_DEBUG_CHARS = 20_000
MAX_PROBLEM_CHARS = 300
MAX_VALIDATION_ERRORS = 3
SAFE_ID = re.compile(r"[\w.:-]{1,128}")


def review_changes(llm: OpenAI, deployment: str, structured: bool, changes: Changes, chunks: list[Chunk],
                   max_output_tokens: int, project_instructions: str = "", debug: bool = False) -> Review:
    problems: list[str] = []
    for attempt in range(1, ATTEMPTS + 1):
        response = llm.responses.create(
            model=deployment,
            instructions=instructions(structured, project_instructions),
            input=review_input(changes, chunks, retry=attempt > 1),
            text={"format": response_format(structured)},
            max_output_tokens=max_output_tokens,
            store=False,
        )
        LOG.info("Attempt %d/%d: %s", attempt, ATTEMPTS, describe_response(response))
        if debug:
            dump_output(attempt, response)
        problem = response_problem(response)
        if problem is None:
            try:
                return validate(response.output_text, changes, chunks)
            except ReviewerError as error:
                problem = str(error)
            except ValidationError as error:
                problem = describe_validation(error)
        # One line: model text in the problem must not start a workflow command in the log.
        problem = " ".join(problem.split())[:MAX_PROBLEM_CHARS]
        LOG.warning("Attempt %d/%d rejected: %s", attempt, ATTEMPTS, problem)
        problems.append(f"attempt {attempt}: {problem}")
    raise ReviewerError(f"Model returned an invalid review {ATTEMPTS} times "
                        f"({'; '.join(problems)}); no findings accepted")


def response_format(structured: bool) -> dict:
    if structured:
        return {"type": "json_schema", "name": "code_review", "schema": Review.model_json_schema(), "strict": True}
    return {"type": "json_object"}


def validate(raw: str, changes: Changes, chunks: list[Chunk]) -> Review:
    review = Review.model_validate_json(raw)
    known = {chunk.id for chunk in chunks}
    for finding in review.findings:
        if finding.file not in changes.lines:
            raise ReviewerError(f"Model referenced {finding.file}, which is outside the diff")
        if finding.line is not None and finding.line not in changes.lines[finding.file]:
            raise ReviewerError(f"Model referenced {finding.file}:{finding.line}, which is not an added line")
        unknown = sorted(set(finding.documentation_ids) - known)
        if unknown:
            raise ReviewerError(f"Model referenced unknown documentation {', '.join(unknown)}")
    return review


def response_problem(response) -> str | None:
    """Why a response cannot be used, from its metadata only, or None if it completed."""
    status = getattr(response, "status", None)
    if status == "completed":
        return None
    reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
    code = getattr(getattr(response, "error", None), "code", None)
    detail = ", ".join(safe(value) for value in (reason, code) if value)
    return f"response {safe(status)}" + (f" ({detail})" if detail else "")


def describe_response(response) -> str:
    """Response metadata that is safe to log: no model text."""
    parts = [f"status {safe(getattr(response, 'status', None))}"]
    reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
    if reason:
        parts.append(f"reason {safe(reason)}")
    usage = getattr(response, "usage", None)
    if usage is not None:
        parts.append(f"tokens {safe(getattr(usage, 'input_tokens', None))} in / "
                     f"{safe(getattr(usage, 'output_tokens', None))} out")
    request_id = getattr(response, "_request_id", None)
    if request_id:
        parts.append(f"request {safe(request_id)}")
    return ", ".join(parts)


def describe_validation(error: ValidationError) -> str:
    """Schema errors without the offending input, which is model text."""
    errors = error.errors(include_url=False, include_input=False)
    invalid_json = next((e for e in errors if e["type"] == "json_invalid"), None)
    if invalid_json:
        # The message gives the position, e.g. "EOF while parsing ... at line 1 column 3800".
        return "Model output is not valid JSON: " + invalid_json["msg"].removeprefix("Invalid JSON: ")
    details = [f"{'.'.join(str(part) for part in e['loc']) or 'answer'}: {e['msg']}"
               for e in errors[:MAX_VALIDATION_ERRORS]]
    more = error.error_count() - len(details)
    return "Model output does not match the schema: " + "; ".join(details) + (f" (+{more} more)" if more else "")


def dump_output(attempt: int, response) -> None:
    """Print the raw model output to the job log, never to stdout (the step summary).

    stop-commands keeps text in the output from being run as workflow commands.
    """
    text = getattr(response, "output_text", "") or ""
    if len(text) > MAX_DEBUG_CHARS:
        text = text[:MAX_DEBUG_CHARS] + f"\n[truncated, {len(text)} characters in total]"
    if os.getenv("GITHUB_ACTIONS") == "true":
        token = uuid4().hex
        print(f"::group::Model output, attempt {attempt}\n::stop-commands::{token}\n{text}\n"
              f"::{token}::\n::endgroup::", file=sys.stderr, flush=True)
    else:
        print(f"--- Model output, attempt {attempt} ---\n{text}\n--- end ---", file=sys.stderr, flush=True)


def safe(value) -> str:
    text = str(value)
    return text if SAFE_ID.fullmatch(text) else "?"
