"""What a user does with the Canary Todo, in one table.

Each route that does something has one name. The App uses that name in the metric, in the log line
and in the product event, and `check.py` reads each of them back.
"""

from __future__ import annotations

OPERATIONS: dict[tuple[str, str], str] = {
    ("POST", "/api/todos"): "canary_todo_created",
    ("PATCH", "/api/todos/{todo_id}"): "canary_todo_updated",
    ("DELETE", "/api/todos/{todo_id}"): "canary_todo_deleted",
    ("POST", "/api/todos/summary"): "canary_report_generated",
    ("POST", "/api/todos/{todo_id}/remind"): "canary_reminder_requested",
    ("POST", "/api/users/register"): "canary_user_registered",
    ("POST", "/api/users/login"): "canary_user_signed_in",
    ("POST", "/api/users/logout"): "canary_user_signed_out",
    ("POST", "/api/users/request-verify-token"): "canary_verify_token_requested",
    ("POST", "/api/users/verify"): "canary_user_verified",
    ("POST", "/api/users/forgot-password"): "canary_password_reset_requested",
    ("POST", "/api/users/reset-password"): "canary_password_reset",
    ("GET", "/api/users/oauth/google/callback"): "canary_oauth_signed_in",
    ("POST", "/api/users/bearer/login"): "canary_user_signed_in",
    ("POST", "/api/users/bearer/logout"): "canary_user_signed_out",
    ("POST", "/api/users/logout-all"): "canary_user_signed_out_everywhere",
    ("POST", "/api/users/api-keys"): "canary_api_key_created",
    ("DELETE", "/api/users/api-keys/{key_id}"): "canary_api_key_revoked",
    ("POST", "/api/users/me/password"): "canary_password_changed",
    ("PATCH", "/api/users/me"): "canary_user_updated",
    ("DELETE", "/api/users/me"): "canary_user_deleted",
    ("PUT", "/api/users/me/avatar"): "canary_avatar_uploaded",
    ("GET", "/api/users/{user_id}/avatar/link"): "canary_avatar_linked",
    ("DELETE", "/api/users/me/avatar"): "canary_avatar_deleted",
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
