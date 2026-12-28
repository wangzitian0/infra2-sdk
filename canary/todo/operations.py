"""What a user does with the Canary Todo, in one table.

Each route that does something has one name. The App uses that name in the metric, in the log line
and in the product event, and `stack_check.py` asks the stand-ins for each of them.
"""

from __future__ import annotations

OPERATIONS: dict[tuple[str, str], str] = {
    ("POST", "/api/todos"): "canary_todo_created",
    ("PATCH", "/api/todos/{todo_id}"): "canary_todo_updated",
    ("DELETE", "/api/todos/{todo_id}"): "canary_todo_deleted",
    ("POST", "/api/todos/summary"): "canary_report_generated",
    ("POST", "/api/todos/{todo_id}/remind"): "canary_reminder_requested",
    ("PUT", "/api/attachments/{name}"): "canary_attachment_uploaded",
    ("GET", "/api/attachments/presign"): "canary_attachment_linked",
    ("GET", "/api/attachments/download"): "canary_attachment_downloaded",
    ("DELETE", "/api/attachments"): "canary_attachment_deleted",
    ("GET", "/api/session"): "canary_session_read",
    ("PUT", "/api/session"): "canary_session_changed",
    ("DELETE", "/api/session"): "canary_session_ended",
}
# The reminder flow does this one, not a route.
REMINDER_DELIVERED = "canary_reminder_delivered"
EVERY_OPERATION = frozenset(OPERATIONS.values()) | {REMINDER_DELIVERED}

OPERATION_METRIC = "canary.todo.operations"
OPERATION_LOG = "todo operation %s outcome=%s"
# The Prefect flow of the reminder. Its deployment has the service name of the slot.
REMINDER_FLOW = "todo-remind"
