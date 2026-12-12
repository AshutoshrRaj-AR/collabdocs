"""
Document signals: write an AuditLog entry on every Document save.

Why there is a pre_save handler too: Django sets instance._state.adding = False
*before* it sends post_save (see Model.save_base), so reading _state.adding inside
post_save would always say "updated". We capture the flag in pre_save, while it
is still accurate, and read it back in post_save.

Both handlers run synchronously inside the caller's transaction.atomic() block,
so if the request rolls back, the AuditLog row rolls back with it.
"""
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from .models import AuditLog, Document


@receiver(pre_save, sender=Document)
def remember_if_new(sender, instance, **kwargs):
    instance._was_adding = instance._state.adding


@receiver(post_save, sender=Document)
def write_document_audit_log(sender, instance, created, **kwargs):
    was_adding = getattr(instance, "_was_adding", created)
    action = AuditLog.Action.CREATED if was_adding else AuditLog.Action.UPDATED
    # Actor = created_by (as the brief specifies); the user who made the edit
    # is also kept in details so an update by someone else stays traceable.
    AuditLog.objects.create(
        actor_id=instance.created_by_id,
        action=action,
        model_name="Document",
        object_id=instance.pk,
        workspace_id=instance.workspace_id,
        details={
            "title": instance.title,
            "status": instance.status,
            "edited_by": str(instance.updated_by_id) if instance.updated_by_id else str(instance.created_by_id),
        },
    )
