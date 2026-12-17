"""Opt-in MCP tool registration on a host authenticated for one project."""

from .agents import Advice


def register_runtime_tools(mcp, grok, authorize, *, assets=None):
    """authorize reads the current authenticated session, never a tool argument."""

    def project():
        identity = authorize()
        if not isinstance(identity, str) or not identity.strip():
            raise PermissionError("project access denied")
        return identity

    def check(job):
        scope = project()
        with grok.jobs.store.tx() as c:
            row = grok.jobs.row(c, job)
            if row["provider"] != "grokbot" or row["context"].project_id != scope:
                raise PermissionError("job access denied")

    @mcp.tool()
    def runtime_pending() -> list[str]:
        """List pending advisory jobs for this session."""
        return grok.pending(project())

    @mcp.tool()
    def runtime_claim(job_id: str) -> dict:
        """Claim an advisory job. This does not grant edit or export authority."""
        check(job_id)
        result = grok.claim(job_id)
        if not result:
            return {"claimed": False}
        lease, context = result
        return {"claimed": True, "lease": lease, "context": context.model_dump()}

    @mcp.tool()
    def runtime_report(job_id: str, lease: str, answer: Advice) -> bool:
        """Return one allowed action and a reason for local validation."""
        check(job_id)
        return grok.report(job_id, lease, answer)

    @mcp.tool()
    def runtime_fail(job_id: str, lease: str, unknown: bool) -> bool:
        """Report failure or an uncertain outcome without resubmitting."""
        check(job_id)
        return grok.fail(job_id, lease, unknown)

    if assets is not None:

        @mcp.tool()
        def runtime_claim_assets() -> dict:
            """Claim one asset search. Use the job_id as candidate_set_id."""
            return assets.claim(project())

        @mcp.tool()
        def runtime_report_assets(job_id: str, lease: str, candidates: list[dict]) -> bool:
            """Submit catalog identifiers and hashes. Human selection remains mandatory."""
            return assets.report(project(), job_id, lease, candidates)
