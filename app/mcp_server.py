# -*- coding: utf-8 -*-
"""FastMCP server exposing code review capabilities as reusable MCP tools.

Tools:
- review_code:    dual-engine review of a source code snippet   [LLM]
- review_diff:    dual-engine review of a unified diff / PR     [LLM]
- review_files:   dual-engine review of multiple files          [LLM]
- review_pr:      fetch a GitHub PR/commit diff and review it   [LLM]
- suggest_fix:    generate corrected code for known issues      [LLM]
- detect_security: fast rule-only security scan (instant, free)
- analyze_metrics: deterministic quality metrics (instant, free)
- export_sarif:   deterministic findings as SARIF 2.1.0 (free)
- list_rules:     list all built-in rule engine rules (instant)
- explain_issue:  explain a rule in detail (instant, free)

Usage guidance for agents:
1. Start cheap: use detect_security / analyze_metrics / list_rules /
   explain_issue first (no LLM cost, millisecond latency).
2. For a full analysis call review_code / review_diff / review_files with
   detail="brief" (default) to save context tokens; use detail="full" when
   the user needs every fix suggestion.
3. When the user wants the problem fixed, call suggest_fix with the code.

Run via stdio (default) for Claude Code / Codex / Cursor, or mount
`mcp` onto a FastAPI app for remote streamable HTTP transport
(see app.main: `app.mount("/mcp", mcp.http_app())`).
"""
import json

from fastmcp import FastMCP

from .config import PROJECT_SLUG, get_settings
from .github_fetch import FetchError, fetch_diff
from .metrics import compute_metrics
from .sarif import sarif_from_code
from .reviewer import (
    ReviewError,
    _build_brief_report,
    explain_issue as _explain_issue,
    review_code,
    review_diff,
    review_files,
    suggest_fix_for_code,
)
from .rules_engine import RULES, run_rules

mcp = FastMCP(
    PROJECT_SLUG,
    instructions=(
        "Dual-engine code review assistant. Rule engine + AST analysis + LLM "
        "semantic review with cross-validation. Free instant tools (no LLM "
        "call): detect_security, analyze_metrics, list_rules, explain_issue. "
        "LLM tools: review_code, review_diff, review_files (use "
        "detail='brief' to save context unless the user needs full details), "
        "suggest_fix. Workflow: quick scan with detect_security and "
        "analyze_metrics first, then deep review, then explain_issue/"
        "suggest_fix as needed."
    ),
)


def _error(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _check_text(text: object, field: str = "code") -> str | None:
    """Return an error string when text is missing or over the size cap."""
    settings = get_settings()
    if not isinstance(text, str) or not text.strip():
        return f"{field} 不能为空"
    if len(text) > settings.max_code_chars:
        return f"{field} 过长（限制 {settings.max_code_chars} 字符）"
    return None


def _validate_files(files: object) -> str | None:
    """Validate the review_files payload before any LLM work happens."""
    settings = get_settings()
    if not isinstance(files, list) or not files:
        return "files 不能为空"
    if len(files) > settings.max_files:
        return f"文件数过多（限制 {settings.max_files} 个）"
    total = 0
    for item in files:
        if not isinstance(item, dict):
            return "files 每项必须是包含 filename/content 的对象"
        filename = item.get("filename")
        content = item.get("content")
        if not isinstance(filename, str) or not filename.strip():
            return "files 每项必须包含非空 filename"
        if not isinstance(content, str) or not content.strip():
            return f"{filename} 的 content 不能为空"
        total += len(content)
    if total > settings.max_code_chars:
        return f"文件内容总长过长（限制 {settings.max_code_chars} 字符）"
    return None


def _wrap_review(report: dict, detail: str, extra: dict | None = None) -> str:
    """Serialize a review report, applying brief/full detail control."""
    out = {"ok": True}
    if extra:
        out.update(extra)
    if detail == "full":
        report_with_meta = dict(report)
        report_with_meta["detail"] = "full"
        out["report"] = report_with_meta
    else:
        brief = _build_brief_report(report)
        brief["detail"] = "brief"
        out["report"] = brief
    return json.dumps(out, ensure_ascii=False)


@mcp.tool(name="review_code")
def review_code_tool(
    code: str,
    language: str = "",
    context: str = "",
    detail: str = "brief",
) -> str:
    """Review a source code snippet with dual-engine analysis (rules + LLM).

    Use this when you have a piece of code (not a diff) you want reviewed
    for security, correctness, performance, maintainability issues.

    Args:
        code: source code to review.
        language: programming language hint (python, java, js, go, ...).
        context: optional description of what the code is supposed to do.
        detail: "brief" (default, trimmed issues to save context) or "full"
            (complete report with every description/suggestion/fix_code).

    Returns:
        JSON string with summary, score, grade, dimension scores, issues
        (source-attributed) and engine stats.
    """
    err = _check_text(code)
    if err:
        return _error(err)
    try:
        report = review_code(code=code, language=language, context=context)
    except ReviewError as exc:
        return _error(str(exc))
    return _wrap_review(report, detail)


@mcp.tool(name="review_diff")
def review_diff_tool(
    diff: str,
    language: str = "",
    context: str = "",
    detail: str = "brief",
) -> str:
    """Review a unified diff (git diff / PR change) for change-level risks.

    Use this when the user shares a diff or asks you to check a PR / commit
    change, not full source files.

    Args:
        diff: unified diff text.
        language: programming language hint.
        context: optional description of the change purpose.
        detail: "brief" (default) or "full".

    Returns:
        JSON string with diff metadata (files_changed, added/deleted lines)
        and a structured review report.
    """
    err = _check_text(diff, "diff")
    if err:
        return _error(err)
    try:
        result = review_diff(diff=diff, language=language, context=context)
    except ReviewError as exc:
        return _error(str(exc))
    diff_meta = result.pop("diff_meta", {})
    return _wrap_review(result, detail, extra={"diff_meta": diff_meta})


@mcp.tool(name="review_pr")
def review_pull_request(
    url: str,
    language: str = "",
    context: str = "",
    detail: str = "brief",
) -> str:
    """Fetch a GitHub PR/commit diff by URL and run dual-engine review.

    Accepts GitHub PR or commit URLs (public repos need no token; private
    repos read GITHUB_TOKEN from the environment). Use this when the user
    shares a GitHub link and wants it reviewed.

    Args:
        url: GitHub PR or commit URL.
        language: programming language hint.
        context: optional description of the change purpose.
        detail: "brief" (default) or "full".

    Returns:
        JSON string with diff metadata and a structured review report.
    """
    try:
        diff_text, source = fetch_diff(url)
    except FetchError as exc:
        return _error(str(exc))
    err = _check_text(diff_text, "diff")
    if err:
        return _error(err)
    try:
        result = review_diff(
            diff=diff_text, language=language, context=context or source
        )
    except ReviewError as exc:
        return _error(str(exc))
    diff_meta = result.pop("diff_meta", {})
    return _wrap_review(
        result, detail, extra={"diff_meta": diff_meta, "source": source}
    )


@mcp.tool(name="review_files")
def review_files_tool(
    files: list[dict],
    context: str = "",
    detail: str = "brief",
) -> str:
    """Review multiple files (entire module/project change) with dual-engine analysis.

    Use this when reviewing a whole set of files at once, e.g. before committing
    or when several files changed together. Detects per-file rule hits plus
    cross-file architecture problems.

    Args:
        files: array of file objects, each {"filename": str, "content": str,
            "language": str (optional)}.
        context: optional project/task context description.
        detail: "brief" (default) or "full".

    Returns:
        JSON string with per-file reports and an overall cross-file report.
    """
    err = _validate_files(files)
    if err:
        return _error(err)
    normalized = [
        {
            "filename": f["filename"],
            "content": f["content"],
            "language": str(f.get("language") or ""),
        }
        for f in files
    ]
    try:
        result = review_files(files=normalized, context=context)
    except ReviewError as exc:
        return _error(str(exc))
    if detail == "full":
        out = result
    else:
        overall = result.get("overall_report", {})
        out = {
            "file_count": len(result.get("file_reports", [])),
            "overall_report": _build_brief_report(overall, max_issues=8),
        }
    out["detail"] = detail
    return json.dumps({"ok": True, "result": out}, ensure_ascii=False)


@mcp.tool(name="explain_issue")
def explain_issue_tool(rule_id: str) -> str:
    """Explain a rule-engine rule in detail (no LLM call, instant, free).

    Use this to understand why a rule fired or to explain a finding to the
    user. Args: rule_id, e.g. PY-S001, JS-S002, AI-H003.

    Returns:
        JSON string with rule definition, severity, category and guidance.
    """
    return json.dumps(_explain_issue(rule_id), ensure_ascii=False)


@mcp.tool(name="suggest_fix")
def suggest_fix(
    code: str,
    language: str = "",
    context: str = "",
) -> str:
    """Generate a full corrected version of code with known issues (LLM).

    Use this when the user wants the code actually fixed, not just reviewed.
    Rules engine runs first to surface deterministic findings, then the LLM
    produces a complete fixed_code block that can replace the original.

    Args:
        code: source code to fix.
        language: programming language hint (python, java, js, go, ...).
        context: optional description of what the code is supposed to do.

    Returns:
        JSON string with fixed_code, explanation, and list of changes.
    """
    err = _check_text(code)
    if err:
        return _error(err)
    try:
        result = suggest_fix_for_code(code=code, language=language, context=context)
    except ReviewError as exc:
        return _error(str(exc))
    return json.dumps({"ok": True, "result": result}, ensure_ascii=False)


@mcp.tool(name="detect_security")
def detect_security(code: str, language: str = "") -> str:
    """Fast rule-only security scan — no LLM call, returns instantly.

    Use this for a quick cheap security check while coding; call review_code
    for deeper semantic analysis.

    Args:
        code: source code to scan.
        language: programming language hint.

    Returns:
        JSON string with detected security issues and their rule IDs.
    """
    err = _check_text(code)
    if err:
        return _error(err)
    findings = run_rules(code, language)
    security_findings = [
        f for f in findings if f.category in ("security", "ai_pattern")
    ]
    return json.dumps(
        {
            "ok": True,
            "total_findings": len(security_findings),
            "findings": [
                {
                    "rule_id": f.rule_id,
                    "severity": f.severity,
                    "category": f.category,
                    "line": f.line,
                    "title": f.title,
                    "description": f.description,
                    "suggestion": f.suggestion,
                    "confidence": f.confidence,
                }
                for f in security_findings
            ],
        },
        ensure_ascii=False,
    )


@mcp.tool(name="analyze_metrics")
def analyze_metrics(code: str, language: str = "") -> str:
    """Compute deterministic code quality metrics — instant and free, no LLM.

    Use this for a quantitative health check while coding: lines, function
    length distribution, cyclomatic complexity, comment ratio, long lines.

    Args:
        code: source code to measure.
        language: programming language hint.

    Returns:
        JSON string with the metrics object.
    """
    err = _check_text(code)
    if err:
        return _error(err)
    return json.dumps(
        {"ok": True, "metrics": compute_metrics(code, language)},
        ensure_ascii=False,
    )


@mcp.tool(name="export_sarif")
def export_sarif(code: str, language: str = "", uri: str = "snippet.py") -> str:
    """Export deterministic findings as SARIF 2.1.0 — instant, free, CI-ready.

    The output is consumable by VS Code (Sarif Viewer), GitHub Code Scanning
    and any SARIF-aware pipeline tool. Runs rules + AST analysis only (no LLM).

    Args:
        code: source code to analyze.
        language: programming language hint.
        uri: artifact URI to attach findings to (e.g. 'src/main.py').

    Returns:
        JSON string of the SARIF 2.1.0 document.
    """
    err = _check_text(code)
    if err:
        return _error(err)
    return json.dumps(
        sarif_from_code(code, language, uri=str(uri)[:500] or "snippet.py"),
        ensure_ascii=False,
    )


@mcp.tool(name="list_rules")
def list_rules() -> str:
    """List all built-in rule engine rules with their metadata (instant, free).

    Returns:
        JSON string with all rules (id, language, severity, category, title).
    """
    return json.dumps(
        {
            "total": len(RULES),
            "rules": [
                {
                    "id": r.id,
                    "language": r.language,
                    "severity": r.severity,
                    "category": r.category,
                    "confidence": r.confidence,
                    "title": r.title,
                }
                for r in RULES
            ],
        },
        ensure_ascii=False,
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()