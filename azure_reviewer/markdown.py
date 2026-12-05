import re

from .models import Finding, Report

# Characters that can start inline syntax anywhere in a line: links and images ([ ]),
# code spans, emphasis, strikethrough, raw HTML, HTML comments and autolinks (< >),
# and entities (&). Other punctuation is harmless mid-line and stays readable.
INLINE = re.compile(r"([\\`*_~\[\]<>&])")
# Block syntax that only matters at the start of a line: headings, list items,
# thematic breaks and ordered lists ("1." or "1)").
BLOCK_START = re.compile(r"^(\d+)([.)])|^([#+=-])")


def escape(text: str) -> str:
    """Neutralize untrusted model or repository text before it is rendered on GitHub.

    Only Markdown backslash escapes are used: mixing them with HTML entities broke
    the entities (an apostrophe became a visible &#x27;).
    """
    text = INLINE.sub(r"\\\1", " ".join(text.split()))
    return BLOCK_START.sub(lambda m: f"{m[1]}\\{m[2]}" if m[1] else f"\\{m[3]}", text)


def render(report: Report) -> str:
    details = [f"**Status:** {report.status}", f"**Level:** {report.level}"]
    if report.deployment:
        details.append(f"**Model:** {escape(report.deployment)}")
    if report.head:
        details.append(f"**Commit:** `{report.head[:12]}`")
    rows = ["## Azure code review", "", " · ".join(details)]
    rows += ["", escape(report.summary), "", "### Findings", ""]
    rows += [f"- **{f.severity}** {escape(location(f))}: {escape(f.explanation)} "
             f"*Suggestion:* {escape(f.suggestion)}" for f in report.findings]
    if not report.findings:
        rows.append("No findings. This is not proof of correctness.")
    sections = {
        "Warnings": [escape(w) for w in report.warnings],
        "Skipped files": [f"{escape(s.path)}: {escape(s.reason)}" for s in report.skipped],
        "Documentation used": [f"`{c.id}` {escape(c.source)}" + (f", page {c.page}" if c.page else "")
                               for c in report.context],
    }
    for title, items in sections.items():
        if items:
            rows += ["", f"### {title}", ""] + [f"- {item}" for item in items]
    return "\n".join(rows) + "\n"


def comment(finding: Finding) -> str:
    rows = [f"**{finding.severity}**: {escape(finding.explanation)}", "",
            f"**Suggestion:** {escape(finding.suggestion)}"]
    if finding.documentation_ids:
        rows += ["", "**Documentation:** " + ", ".join(f"`{i}`" for i in finding.documentation_ids)]
    return "\n".join(rows)


def location(finding: Finding) -> str:
    return finding.file if finding.line is None else f"{finding.file}:{finding.line}"
