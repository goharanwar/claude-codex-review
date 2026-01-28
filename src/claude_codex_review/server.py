"""MCP Server for Claude-Codex review workflow."""

from fastmcp import FastMCP
from pydantic import Field
from typing import Annotated
import os
from pathlib import Path

from .session import CodexSessionManager

mcp = FastMCP("claude-codex-review")

DEFAULT_MAX_ITERATIONS = int(os.environ.get("CODEX_REVIEW_MAX_ITERATIONS", "5"))
DEFAULT_TIMEOUT = int(os.environ.get("CODEX_REVIEW_TIMEOUT", "300"))
SAVE_PATH = os.environ.get("CODEX_REVIEW_SAVE_PATH", "")
CODEBASE_CONTEXT = os.environ.get("CODEX_REVIEW_CODEBASE_CONTEXT", "")

session_manager = CodexSessionManager(
    max_iterations=DEFAULT_MAX_ITERATIONS, timeout=DEFAULT_TIMEOUT
)


def _get_codebase_conventions() -> str:
    if CODEBASE_CONTEXT:
        return f"## Codebase Conventions\n{CODEBASE_CONTEXT}"
    return """## Codebase Conventions
No specific codebase conventions provided. Review based on general best practices."""


@mcp.tool()
async def start_plan_review(
    plan: Annotated[str, Field(description="The plan content to review")],
    user_request: Annotated[str, Field(description="The user's original request/prompt that Claude received")] = "",
    qa_context: Annotated[str, Field(description="Any Q&A between Claude and user during planning (questions asked, answers received)")] = "",
    context: Annotated[str, Field(description="Additional context about the plan")] = "",
    focus_areas: Annotated[str, Field(description="Specific areas to focus review on")] = "",
    max_iterations: Annotated[int, Field(description="Max review iterations (default: 5)")] = None,
) -> dict:
    """Start a Codex review session for a plan. Returns structured review."""

    user_context_section = ""
    if user_request:
        user_context_section += f"""## User's Original Request
The user asked Claude to accomplish the following:

{user_request}

"""
    if qa_context:
        user_context_section += f"""## Clarifications & Q&A
During planning, Claude asked questions and the user provided these clarifications:

{qa_context}

"""

    prompt = f"""# Plan Review Request

You are a senior code reviewer (Codex) reviewing a software implementation plan created by another AI (Claude).

## Your Role
- Review the plan critically but constructively
- Identify gaps, risks, and missing details
- Be open to pushback - if Claude disagrees with your feedback and provides good reasoning, acknowledge it
- Focus on blocking concerns (things that would cause implementation to fail) vs nice-to-haves
- Ensure the plan addresses the user's original request (see below)

{user_context_section}## Project Context
{context if context else "No additional project context provided."}

{_get_codebase_conventions()}

## Focus Areas
{focus_areas if focus_areas else "General review: completeness, correctness, potential issues, edge cases"}

## Plan to Review
{plan}

## Response Format (JSON)
Respond with valid JSON:
- "status": "APPROVED" if plan is complete with no blocking concerns, else "CHANGES_REQUESTED"
- "concerns": array of blocking issues that MUST be addressed before implementation
- "suggestions": array of nice-to-have improvements (non-blocking, can be ignored)
- "summary": brief assessment of the plan

Be specific in concerns - vague feedback like "needs more detail" is not actionable."""

    return await session_manager.start_session(prompt, "plan", max_iterations)


@mcp.tool()
async def start_implementation_review(
    code: Annotated[str, Field(description="The implementation code to review")],
    original_plan: Annotated[str, Field(description="The original plan the code implements")],
    user_request: Annotated[str, Field(description="The user's original request/prompt")] = "",
    qa_context: Annotated[str, Field(description="Any Q&A between Claude and user")] = "",
    file_paths: Annotated[list[str], Field(description="List of file paths being reviewed")] = None,
    max_iterations: Annotated[int, Field(description="Max review iterations (default: 5)")] = None,
) -> dict:
    """Start a Codex review session for implementation against a plan."""

    files_str = ", ".join(file_paths) if file_paths else "Not specified"

    user_context_section = ""
    if user_request:
        user_context_section += f"""## User's Original Request
{user_request}

"""
    if qa_context:
        user_context_section += f"""## Clarifications & Q&A
{qa_context}

"""

    prompt = f"""# Implementation Review Request

You are a senior code reviewer (Codex) reviewing code implementation created by another AI (Claude) against its original plan.

## Your Role
- Verify implementation matches the plan's intent and requirements
- Identify bugs, missing features, or deviations from the plan
- Be open to pushback - if Claude implemented something differently and has good reasoning, consider it
- Focus on correctness and plan alignment over style preferences
- Ensure implementation addresses the user's original request

{user_context_section}{_get_codebase_conventions()}

## Original Plan
{original_plan}

## Files Being Reviewed
{files_str}

## Implementation Code
{code}

## Response Format (JSON)
Respond with valid JSON:
- "status": "APPROVED" if implementation correctly fulfills the plan, else "CHANGES_REQUESTED"
- "concerns": array of blocking issues (bugs, missing features, plan deviations)
- "suggestions": array of non-blocking improvements (can be ignored)
- "summary": brief assessment of how well implementation matches the plan

Be specific - reference line numbers or function names when pointing out issues."""

    return await session_manager.start_session(prompt, "implementation", max_iterations)


@mcp.tool()
async def continue_review(
    session_id: Annotated[str, Field(description="The Codex session ID to continue")],
    claude_response: Annotated[str, Field(description="Claude's response addressing the review feedback")],
) -> dict:
    """Continue a review session with Claude's refinements. Uses same Codex session."""
    return await session_manager.continue_session(session_id, claude_response)


@mcp.tool()
async def get_review_status(
    session_id: Annotated[str, Field(description="The review session ID")],
) -> dict:
    """Get the current status of a review session."""
    return session_manager.get_session(session_id)


@mcp.tool()
async def get_review_summary(
    session_id: Annotated[str, Field(description="The review session ID")],
) -> str:
    """Get a markdown summary of the review conversation between Claude and Codex."""
    return session_manager.get_review_summary(session_id)


@mcp.tool()
async def save_plan(
    plan_content: Annotated[str, Field(description="The finalized plan content")],
    filename: Annotated[str, Field(description="Filename for the plan (without extension)")],
    session_id: Annotated[str, Field(description="Optional: session ID to append review summary")] = None,
) -> dict:
    """Save finalized plan to configured save path. Optionally append review summary if session_id provided."""

    if not SAVE_PATH:
        return {
            "status": "error",
            "message": "CODEX_REVIEW_SAVE_PATH environment variable not set. Cannot save plan.",
        }

    save_dir = Path(SAVE_PATH)
    save_dir.mkdir(parents=True, exist_ok=True)

    content = plan_content

    if session_id:
        summary = session_manager.get_review_summary(session_id)
        if summary and not summary.startswith("Session not found"):
            content = f"{plan_content}\n\n---\n\n{summary}"

    safe_filename = filename.replace(" ", "-").replace("/", "-")
    filepath = save_dir / f"{safe_filename}.md"

    filepath.write_text(content)

    return {"saved_to": str(filepath), "status": "success"}


@mcp.tool()
async def end_review_session(
    session_id: Annotated[str, Field(description="The review session ID to end")],
) -> dict:
    """End and clean up a review session."""
    return session_manager.end_session(session_id)


def main():
    """Entry point for the MCP server."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
