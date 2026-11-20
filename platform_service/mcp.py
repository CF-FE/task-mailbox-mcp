"""Expose observation operations through the authenticated MCP facade."""

from uuid import uuid4

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from sqlalchemy.exc import SQLAlchemyError

from mailbox_store import _json
from .database import retry_storage_operation
from .http import APIError
from .models import Cursor, Id
from .storage_diagnostics import log_storage_failure


def add_tools(server, service, access, read, write):
    def login():
        token = get_access_token()
        return (token.claims or {}).get("login") if token else None

    def invoke(tool_name, operation, *args):
        try:
            return retry_storage_operation(tool_name, operation, *args).model_dump(mode="json")
        except APIError as error:
            raise ToolError(f"{error.code}: {error.message}") from None
        except (ValueError, TypeError, RecursionError):
            raise ToolError("INVALID_REQUEST: invalid observation data") from None
        except SQLAlchemyError as error:
            log_storage_failure(tool_name, uuid4().hex, error)
            raise ToolError("STORAGE_UNAVAILABLE: reconcile using the original IDs") from None

    def query(tool_name, operation, *args, project_id):
        caller = login()
        return invoke(tool_name, lambda: operation(access.mcp_viewer_projects(caller, project_id), *args))

    @server.tool(annotations=read)
    def get_project_overview(project_id: Id, cursor: Cursor = "0", limit: int = 50) -> dict:
        """Get project metrics and task summaries for an authorized project."""
        return query("get_project_overview", service.overview, project_id, cursor, limit, project_id=project_id)

    @server.tool(annotations=read)
    def list_role_activity(project_id: Id, cursor: Cursor = "0", limit: int = 50) -> dict:
        """Read observed role activity and its evidence."""
        return query("list_role_activity", service.roles, project_id, cursor, limit, project_id=project_id)

    @server.tool(annotations=read)
    def get_task_trace(task_id: Id, project_id: Id | None = None,
                       cursor: Cursor = "0", limit: int = 50, execution_id: Id | None = None) -> dict:
        """Read reported, accepted and formal states with a paginated evidence timeline."""
        return query("get_task_trace", service.trace, task_id, project_id, cursor, limit, execution_id,
                     project_id=project_id)

    @server.tool(annotations=read)
    def get_workflow_run(run_id: Id, project_id: Id | None = None) -> dict:
        """Read the declared workflow nodes and dependencies."""
        return query("get_workflow_run", service.workflow, run_id, project_id, project_id=project_id)

    @server.tool(annotations=read)
    def list_blockers(project_id: Id, cursor: Cursor = "0", limit: int = 50) -> dict:
        """Read observed blockers, handoff information, and evidence."""
        return query("list_blockers", service.blockers, project_id, cursor, limit, project_id=project_id)

    @server.tool(annotations=write)
    def publish_observation_batch(batch: dict) -> dict:
        """Persist a self-reported observation batch using the caller's configured source grant."""
        def publish():
            source = access.mcp_source(login(), batch.get("source_id"))
            return service.ingest(source, _json(batch).encode("utf-8"))
        return invoke("publish_observation_batch", publish)

    @server.tool(annotations=read)
    def get_observation_receipt(batch_id: Id, source_id: Id) -> dict:
        """Reconcile an observation batch by the original source and batch IDs."""
        def read_receipt():
            return service.receipt(access.mcp_source(login(), source_id), batch_id)
        return invoke("get_observation_receipt", read_receipt)
