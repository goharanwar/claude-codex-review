"""Codex CLI session manager for iterative reviews."""

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ReviewExchange:
    """Record of a single review iteration."""
    iteration: int
    codex_status: str
    codex_concerns: list
    codex_suggestions: list
    codex_summary: str
    claude_response: str = ""


@dataclass
class ReviewSession:
    """Active review session state."""
    codex_session_id: str
    iteration: int
    max_iterations: int
    review_type: str
    converged: bool
    last_response: dict = field(default_factory=dict)
    history: list = field(default_factory=list)


class CodexSessionManager:
    """Manages Codex CLI sessions for iterative reviews."""

    CODEX_FLAGS = [
        "--search",
        "-s", "read-only",
        "-a", "never",
        "-c", 'sandbox_permissions=["disk-full-read-access"]',
    ]

    def __init__(self, max_iterations: int = 5, timeout: int = 300):
        self.sessions: dict[str, ReviewSession] = {}
        self.max_iterations = max_iterations
        self.timeout = timeout
        self.schema_path = Path(__file__).parent / "review_schema.json"

    async def start_session(
        self, initial_prompt: str, review_type: str, max_iterations: int = None
    ) -> dict:
        """Start a new Codex review session."""
        cmd = [
            "codex",
            *self.CODEX_FLAGS,
            "exec",
            "--output-schema", str(self.schema_path),
            "--json",
            "-",
        ]

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        stdout, stderr = await asyncio.wait_for(
            process.communicate(input=initial_prompt.encode()),
            timeout=self.timeout,
        )

        stdout_str = stdout.decode()
        stderr_str = stderr.decode()

        if process.returncode != 0:
            raise RuntimeError(
                f"Codex CLI failed with returncode {process.returncode}. "
                f"stdout: {stdout_str[:500]}, stderr: {stderr_str[:500]}"
            )

        response_data = self._parse_initial_output(stdout_str)
        codex_session_id = response_data.get("session_id")

        if not codex_session_id:
            raise RuntimeError(
                f"Failed to capture session_id from Codex. "
                f"stdout: {stdout_str[:500]}, stderr: {stderr_str[:500]}"
            )

        review = response_data.get("review", {})
        if not review.get("status"):
            raise RuntimeError(
                f"Codex did not return a valid review with status. "
                f"stdout: {stdout_str[:500]}, stderr: {stderr_str[:500]}"
            )

        is_approved = review.get("status") == "APPROVED"

        initial_exchange = ReviewExchange(
            iteration=1,
            codex_status=review.get("status", ""),
            codex_concerns=review.get("concerns", []),
            codex_suggestions=review.get("suggestions", []),
            codex_summary=review.get("summary", ""),
        )

        session = ReviewSession(
            codex_session_id=codex_session_id,
            iteration=1,
            max_iterations=max_iterations or self.max_iterations,
            review_type=review_type,
            converged=is_approved,
            last_response=review,
            history=[initial_exchange],
        )

        self.sessions[codex_session_id] = session

        return {
            "session_id": codex_session_id,
            "iteration": 1,
            "max_iterations": session.max_iterations,
            "review": review,
            "converged": is_approved,
        }

    async def continue_session(self, session_id: str, claude_response: str) -> dict:
        """Continue an existing review session with Claude's response."""
        session = self.sessions.get(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found")

        if session.converged:
            return {
                "session_id": session_id,
                "iteration": session.iteration,
                "review": session.last_response,
                "converged": True,
                "message": "Session already converged",
            }

        if session.iteration >= session.max_iterations:
            return {
                "session_id": session_id,
                "iteration": session.iteration,
                "review": session.last_response,
                "converged": False,
                "message": f"Max iterations ({session.max_iterations}) reached",
            }

        follow_up_prompt = f"""Claude has responded to your feedback:

{claude_response}

## Instructions
Review Claude's response. Claude may have:
1. **Addressed your concerns** - updated the plan/code
2. **Pushed back with reasoning** - disagreed and explained why

If Claude pushed back:
- Consider their reasoning objectively
- If their argument is valid, accept it and move on
- If you still disagree, explain why specifically

Start your response with:
STATUS: APPROVED - if all blocking concerns are resolved (including valid pushbacks)
STATUS: CHANGES_REQUESTED - if blocking concerns remain

Then list any remaining concerns OR acknowledge what was resolved."""

        cmd = [
            "codex",
            *self.CODEX_FLAGS,
            "exec",
            "resume",
            session.codex_session_id,
            "--json",
            "-",
        ]

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        stdout, stderr = await asyncio.wait_for(
            process.communicate(input=follow_up_prompt.encode()),
            timeout=self.timeout,
        )

        stdout_str = stdout.decode()
        stderr_str = stderr.decode()

        if process.returncode != 0:
            raise RuntimeError(
                f"Codex CLI resume failed with returncode {process.returncode}. "
                f"stdout: {stdout_str[:500]}, stderr: {stderr_str[:500]}"
            )

        response_text = self._extract_assistant_message(stdout_str)
        review = self._parse_text_response(response_text)

        if session.history:
            session.history[-1].claude_response = claude_response

        session.iteration += 1
        session.converged = review.get("status") == "APPROVED"
        session.last_response = review

        exchange = ReviewExchange(
            iteration=session.iteration,
            codex_status=review.get("status", ""),
            codex_concerns=review.get("concerns", []),
            codex_suggestions=review.get("suggestions", []),
            codex_summary=review.get("summary", ""),
        )
        session.history.append(exchange)

        return {
            "session_id": session_id,
            "iteration": session.iteration,
            "max_iterations": session.max_iterations,
            "remaining_iterations": session.max_iterations - session.iteration,
            "review": review,
            "converged": session.converged,
        }

    def _parse_initial_output(self, output: str) -> dict:
        """Parse JSONL output from initial Codex exec call."""
        result = {"session_id": None, "review": {}}

        last_content = None
        for event in self._iter_events(output):
            if result["session_id"] is None and event.get("type") == "thread.started":
                result["session_id"] = event.get("thread_id")

            if event.get("type") == "item.completed":
                item = event.get("item", {})
                if item.get("type") == "agent_message":
                    content = item.get("text", "")
                    last_content = content
                    try:
                        review = json.loads(content)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(review, dict) and "status" in review:
                        result["review"] = review

        if not result["review"] and last_content:
            raise RuntimeError(
                f"Initial review is not valid JSON. Response: {last_content[:500]}"
            )

        return result

    def _iter_events(self, output: str):
        """Iterate over JSONL events in output."""
        for line in output.strip().split("\n"):
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            yield event

    def _extract_assistant_message(self, output: str) -> str:
        """Extract the last assistant message from JSONL output."""
        last_message = ""
        for event in self._iter_events(output):
            if event.get("type") == "item.completed":
                item = event.get("item", {})
                if item.get("type") == "agent_message":
                    last_message = item.get("text", "")
        return last_message

    def _parse_text_response(self, text: str) -> dict:
        """Parse text response from Codex resume (supports JSON or STATUS: prefix)."""
        if not text or not text.strip():
            raise RuntimeError("Empty response from Codex resume")

        text = text.strip()

        try:
            review = json.loads(text)
            if isinstance(review, dict) and review.get("status") in ("APPROVED", "CHANGES_REQUESTED"):
                return {
                    "status": review["status"],
                    "concerns": review.get("concerns", []),
                    "suggestions": review.get("suggestions", []),
                    "summary": review.get("summary", text[:200]),
                }
        except json.JSONDecodeError:
            pass

        lines = text.split("\n")
        status = None
        concerns = []
        summary = text[:200]

        for line in lines:
            line_upper = line.strip().upper()
            if line_upper.startswith("STATUS:"):
                status_part = line_upper.replace("STATUS:", "").strip()
                if "APPROVED" in status_part:
                    status = "APPROVED"
                elif "CHANGES" in status_part or "REQUESTED" in status_part:
                    status = "CHANGES_REQUESTED"
                break

        if status is None:
            raise RuntimeError(
                f"No STATUS: line found in Codex response. Response: {text[:500]}"
            )

        if status == "CHANGES_REQUESTED":
            for line in lines[1:]:
                line = line.strip()
                if line.startswith("-") or line.startswith("*") or line.startswith("•"):
                    concerns.append(line.lstrip("-*• "))

        return {
            "status": status,
            "concerns": concerns,
            "suggestions": [],
            "summary": summary,
        }

    def get_session(self, session_id: str) -> dict:
        """Get current session status."""
        session = self.sessions.get(session_id)
        if not session:
            return {"error": "Session not found"}
        return {
            "session_id": session_id,
            "iteration": session.iteration,
            "max_iterations": session.max_iterations,
            "converged": session.converged,
            "review_type": session.review_type,
        }

    def get_review_summary(self, session_id: str) -> str:
        """Generate markdown summary of the review conversation."""
        session = self.sessions.get(session_id)
        if not session:
            return "Session not found"

        lines = [
            "# Review Summary",
            "",
            f"**Review Type:** {session.review_type}",
            f"**Total Iterations:** {session.iteration}",
            f"**Final Status:** {'Approved' if session.converged else 'Not Converged'}",
            "",
            "---",
            "",
        ]

        for exchange in session.history:
            lines.append(f"## Iteration {exchange.iteration}")
            lines.append("")
            lines.append(f"**Codex Status:** {exchange.codex_status}")
            lines.append("")

            if exchange.codex_concerns:
                lines.append("**Codex Concerns:**")
                for concern in exchange.codex_concerns:
                    lines.append(f"- {concern}")
                lines.append("")

            if exchange.codex_suggestions:
                lines.append("**Codex Suggestions:**")
                for suggestion in exchange.codex_suggestions:
                    lines.append(f"- {suggestion}")
                lines.append("")

            if exchange.codex_summary:
                lines.append(f"**Codex Summary:** {exchange.codex_summary}")
                lines.append("")

            if exchange.claude_response:
                lines.append("**Claude's Response:**")
                lines.append("")
                for resp_line in exchange.claude_response.strip().split("\n"):
                    lines.append(f"> {resp_line}")
                lines.append("")

            lines.append("---")
            lines.append("")

        return "\n".join(lines)

    def end_session(self, session_id: str) -> dict:
        """End and clean up a session."""
        session = self.sessions.pop(session_id, None)
        if session:
            return {"status": "ended", "total_iterations": session.iteration}
        return {"status": "not_found"}
