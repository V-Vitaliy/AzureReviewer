import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from azure.ai.documentintelligence import DocumentIntelligenceClient
from azure.core.credentials import AzureKeyCredential
from azure.search.documents import SearchClient
from openai import OpenAI

from .config import Settings
from .documents import collect, instructions_path
from .errors import ReviewerError
from .git_diff import from_refs
from .levels import Level
from .models import Report
from .review import review_changes, safe
from .search import RunSearch, search_queries

LOG = logging.getLogger(__name__)
SDK_RETRIES = 2


def run_review(repo: Path, base: str, head: str, project_id: str, doc_patterns: list[str],
               level: Level, env_file: Path | None = None,
               instructions: str = instructions_path(), debug: bool = False) -> Report:
    report = Report(level=level.name)
    stage = "diff"
    try:
        changes = from_refs(repo, base, head, level.max_diff_chars)
        report.base, report.head, report.skipped = changes.base, changes.head, changes.skipped
        if not changes.text.strip():
            report.status, report.summary = "empty", "No reviewable changes; Azure was not called."
            return report
        stage = "configuration"
        settings = Settings.load(level.name, env_file)
        report.deployment = settings.deployment
        with azure_clients(settings) as (di, search_client, llm):
            stage = "documentation"
            docs = collect(repo, changes.base, doc_patterns, di, instructions)
            report.skipped += docs.skipped
            report.warnings += docs.warnings
            stage = "search"
            run_id = uuid4().hex
            LOG.info("Indexing %d documentation chunks (run %s)", len(docs.chunks), run_id)
            search = RunSearch(search_client, project_id, run_id)
            with search.temporary(docs.chunks, report.warnings):
                if docs.chunks:
                    report.context = search.retrieve(search_queries(changes), docs.chunks, level.context_chars)
                    if not report.context:
                        report.warnings.append("Search found no relevant documentation.")
                stage = "model review"
                LOG.info("Reviewing changes at %s level with %s and %d documentation chunks",
                         level.name, settings.deployment, len(report.context))
                review = review_changes(llm, settings.deployment, settings.structured_outputs, changes,
                                        report.context, level.max_output_tokens, docs.instructions, debug)
        report.summary, report.findings = review.summary, review.findings
    except Exception as error:
        detail = describe_error(error)
        LOG.error("Review failed during %s: %s", stage, detail)
        report.status, report.summary = "failed", f"Review failed during {stage}: {detail}"
    return report


def describe_error(error: Exception) -> str:
    """Our own messages in full; for SDK errors only the type, HTTP status and request id,
    because their messages can echo request payloads."""
    if isinstance(error, ReviewerError):
        return str(error)
    parts = [type(error).__name__]
    status = getattr(error, "status_code", None)
    if isinstance(status, int):
        parts.append(f"HTTP {status}")
    request_id = getattr(error, "request_id", None)
    if isinstance(request_id, str) and request_id:
        parts.append(f"request {safe(request_id)}")
    return ", ".join(parts)


@contextmanager
def azure_clients(settings: Settings) -> Iterator[tuple[DocumentIntelligenceClient, SearchClient, OpenAI]]:
    options = dict(connection_timeout=10, read_timeout=settings.timeout, retry_total=SDK_RETRIES)
    with (
        DocumentIntelligenceClient(settings.di_endpoint, AzureKeyCredential(settings.di_key.get_secret_value()),
                                   **options) as di,
        SearchClient(settings.search_endpoint, settings.search_index,
                     AzureKeyCredential(settings.search_key.get_secret_value()), **options) as search,
        OpenAI(base_url=settings.openai_endpoint, api_key=settings.openai_key.get_secret_value(),
               timeout=settings.timeout, max_retries=SDK_RETRIES) as llm,
    ):
        yield di, search, llm
