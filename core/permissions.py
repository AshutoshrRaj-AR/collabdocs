"""
Role-based access.

    admin  : everything, including adding members and viewing audit logs
    editor : create/update documents, add tags, comment
    viewer : read documents, comment
"""
from rest_framework.exceptions import PermissionDenied

from .models import WorkspaceMember

Role = WorkspaceMember.Role
CAN_EDIT = {Role.ADMIN, Role.EDITOR}


def get_role(user, workspace_id):
    """Return the user's role in a workspace, or None if not a member."""
    return (
        WorkspaceMember.objects.filter(workspace_id=workspace_id, user=user)
        .values_list("role", flat=True)
        .first()
    )


def require_role(user, workspace_id, allowed, action="do this"):
    role = get_role(user, workspace_id)
    if role is None:
        raise PermissionDenied("You are not a member of this workspace.")
    if role not in allowed:
        raise PermissionDenied(f"Your role ({role}) is not allowed to {action}.")
    return role


def member_workspace_ids(user):
    """IDs of every workspace the user belongs to (values_list: IDs only)."""
    return WorkspaceMember.objects.filter(user=user).values_list("workspace_id", flat=True)


def admin_workspace_ids(user):
    return WorkspaceMember.objects.filter(user=user, role=Role.ADMIN).values_list("workspace_id", flat=True)
