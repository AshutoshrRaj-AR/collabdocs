from django.db import IntegrityError, transaction
import uuid

from django.db.models import Count, Max, OuterRef, Q, Subquery
from django.utils.dateparse import parse_date
from rest_framework import mixins, status, viewsets
from rest_framework.authtoken.models import Token
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .exceptions import error_response
from .models import AuditLog, Comment, Document, Tag, User, Workspace, WorkspaceMember
from .permissions import CAN_EDIT, Role, admin_workspace_ids, member_workspace_ids, require_role
from .serializers import (
    AddMemberSerializer, AddTagsSerializer, AuditLogSerializer, CommentSerializer, DocumentSerializer,
    DocumentVersionSerializer, LoginSerializer, MeSerializer, TagSerializer, UserSerializer,
    WorkspaceMemberSerializer, WorkspaceSerializer,
)


def date_param(request, name):
    raw = request.query_params.get(name)
    if not raw:
        return None
    value = parse_date(raw)
    if value is None:
        raise ValidationError({name: "Use the format YYYY-MM-DD."})
    return value


def uuid_param(request, name):
    raw = request.query_params.get(name)
    if not raw:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ValidationError({name: "Must be a valid UUID."})


def csv_param(request, name):
    raw = request.query_params.get(name)
    return [v.strip() for v in raw.split(",") if v.strip()] if raw else []


# =============================================================================== Users
class UserViewSet(viewsets.ModelViewSet):
    """
    POST /api/users/          register (public) -> returns the user + auth token
    POST /api/users/login/    log in -> token
    GET  /api/users/me/       current user with activity counts
    (list/retrieve/update also available; ?search= filters by username/email)
    """
    serializer_class = UserSerializer

    def get_permissions(self):
        if self.action in ("create", "login"):
            return [AllowAny()]
        return super().get_permissions()

    def get_queryset(self):
        qs = User.objects.all()
        search = self.request.query_params.get("search")
        if search:
            qs = qs.filter(Q(username__icontains=search) | Q(email__icontains=search))
        if self.action in ("update", "partial_update", "destroy"):
            qs = qs.filter(pk=self.request.user.pk)  # users may only change themselves
        return qs

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                user = serializer.save()
                token = Token.objects.create(user=user)
        except IntegrityError:
            return error_response("A user with this username or email already exists.", status.HTTP_409_CONFLICT)
        return Response({"user": UserSerializer(user).data, "token": token.key}, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["post"])
    def login(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]
        token, _ = Token.objects.get_or_create(user=user)
        return Response({"token": token.key, "user": UserSerializer(user).data})

    @action(detail=False, methods=["get"])
    def me(self, request):
        # annotate with Count: aggregation endpoint #1
        user = User.objects.annotate(
            workspace_count=Count("memberships", distinct=True),
            documents_created=Count("documents_created", distinct=True),
            comment_count=Count("comments", distinct=True),
        ).get(pk=request.user.pk)
        return Response(MeSerializer(user).data)


# ========================================================================== Workspaces
class WorkspaceViewSet(viewsets.ModelViewSet):
    """
    POST /api/workspaces/                  create (workspace + admin membership + audit log, one atomic block)
    GET  /api/workspaces/                  list mine (?search, ?is_active, ?created_after, ?created_before)
    POST /api/workspaces/{id}/members/     add a member (admin only; 409 on duplicate)
    GET  /api/workspaces/{id}/stats/       aggregated statistics
    """
    serializer_class = WorkspaceSerializer

    def get_queryset(self):
        user = self.request.user
        qs = (
            Workspace.objects.filter(id__in=member_workspace_ids(user))
            .select_related("owner")
            .annotate(
                member_count=Count("members", distinct=True),
                document_count=Count("documents", distinct=True),
                current_user_role=Subquery(
                    WorkspaceMember.objects.filter(workspace=OuterRef("pk"), user=user).values("role")[:1]
                ),
            )
        )
        p = self.request.query_params
        if p.get("search"):
            qs = qs.filter(Q(name__icontains=p["search"]) | Q(description__icontains=p["search"]))
        if p.get("is_active") in ("true", "false"):
            qs = qs.filter(is_active=p["is_active"] == "true")
        if date_param(self.request, "created_after"):
            qs = qs.filter(created_at__date__gte=date_param(self.request, "created_after"))
        if date_param(self.request, "created_before"):
            qs = qs.filter(created_at__date__lte=date_param(self.request, "created_before"))
        return qs

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        initial_members = data.pop("initial_members", [])

        try:
            # ONE transaction: workspace + owner-as-admin + optional members + audit log.
            # If anything fails (unknown user, duplicate member), everything is rolled back.
            with transaction.atomic():
                workspace = Workspace.objects.create(owner=request.user, **data)
                WorkspaceMember.objects.create(workspace=workspace, user=request.user, role=Role.ADMIN)
                for m in initial_members:
                    member_user = User.objects.get(pk=m["user_id"])  # may raise DoesNotExist -> rollback
                    WorkspaceMember.objects.create(workspace=workspace, user=member_user, role=m["role"])  # may raise IntegrityError -> rollback
                AuditLog.objects.create(
                    actor=request.user, action=AuditLog.Action.CREATED, model_name="Workspace",
                    object_id=workspace.id, workspace=workspace,
                    details={"name": workspace.name, "initial_members": len(initial_members)},
                )
        except User.DoesNotExist:
            return error_response(
                "One of the initial members does not exist. Nothing was saved (transaction rolled back).",
                status.HTTP_404_NOT_FOUND,
            )
        except IntegrityError:
            return error_response(
                "The same user was listed twice (or is the owner). Nothing was saved (transaction rolled back).",
                status.HTTP_409_CONFLICT,
            )

        workspace = self.get_queryset().get(pk=workspace.pk)  # re-read with annotations
        return Response(self.get_serializer(workspace).data, status=status.HTTP_201_CREATED)

    def perform_update(self, serializer):
        require_role(self.request.user, serializer.instance.id, {Role.ADMIN}, "edit workspace settings")
        with transaction.atomic():
            workspace = serializer.save()
            AuditLog.objects.create(
                actor=self.request.user, action=AuditLog.Action.UPDATED, model_name="Workspace",
                object_id=workspace.id, workspace=workspace,
                details={k: str(v) for k, v in serializer.validated_data.items()},
            )

    def perform_destroy(self, instance):
        require_role(self.request.user, instance.id, {Role.ADMIN}, "delete the workspace")
        instance.delete()

    @action(detail=True, methods=["post"])
    def members(self, request, pk=None):
        workspace = self.get_object()  # 404 if not found / not a member
        require_role(request.user, workspace.id, {Role.ADMIN}, "add members")
        serializer = AddMemberSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            if data.get("user_id"):
                new_user = User.objects.get(pk=data["user_id"])
            else:
                new_user = User.objects.get(email__iexact=data["email"])
        except User.DoesNotExist:
            return error_response("No user found with that id/email.", status.HTTP_404_NOT_FOUND)

        try:
            with transaction.atomic():
                member = WorkspaceMember.objects.create(workspace=workspace, user=new_user, role=data["role"])
                AuditLog.objects.create(
                    actor=request.user, action=AuditLog.Action.MEMBER_ADDED, model_name="WorkspaceMember",
                    object_id=member.id, workspace=workspace,
                    details={"user": new_user.username, "role": member.role},
                )
        except IntegrityError:
            return error_response(
                f"{new_user.username} is already a member of this workspace.", status.HTTP_409_CONFLICT
            )
        member = WorkspaceMember.objects.select_related("user", "workspace").get(pk=member.pk)
        return Response(WorkspaceMemberSerializer(member).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"])
    def stats(self, request, pk=None):
        workspace = self.get_object()
        docs = Document.objects.filter(workspace=workspace)

        # aggregation endpoint #2: aggregate() + annotate() with Count
        totals = docs.aggregate(
            total_documents=Count("id", distinct=True),
            total_versions=Count("versions", distinct=True),
            total_comments=Count("comments", distinct=True),
            last_activity=Max("updated_at"),
        )
        by_status = {s: 0 for s in Document.Status.values}
        by_status.update(dict(docs.values_list("status").annotate(n=Count("id"))))
        by_role = {r: 0 for r in Role.values}
        by_role.update(dict(workspace.members.values_list("role").annotate(n=Count("id"))))
        top_contributors = list(
            User.objects.filter(documents_created__workspace=workspace)
            .annotate(documents=Count("documents_created", filter=Q(documents_created__workspace=workspace), distinct=True))
            .order_by("-documents")
            .values("id", "username", "documents")[:5]
        )
        most_discussed = list(
            docs.annotate(comments_total=Count("comments")).filter(comments_total__gt=0)
            .order_by("-comments_total").values("id", "title", "comments_total")[:5]
        )
        return Response({
            "workspace": {"id": workspace.id, "name": workspace.name, "is_active": workspace.is_active},
            **totals,
            "members_total": sum(by_role.values()),
            "documents_by_status": by_status,
            "members_by_role": by_role,
            "top_contributors": top_contributors,
            "most_discussed_documents": most_discussed,
        })


# =========================================================================== Documents
class DocumentViewSet(viewsets.ModelViewSet):
    """
    POST /api/documents/                 create (document + version 1 + audit log, one atomic block)
    GET  /api/documents/                 list (?search uses Q OR on title/content/tag, ?status=a,b, ?workspace,
                                         ?tag, ?created_by, ?updated_after, ?updated_before)
    PUT  /api/documents/{id}/            update (new version + audit log, one atomic block)
    GET  /api/documents/summary/         aggregated summary across my workspaces
    GET  /api/documents/{id}/versions/   version history
    POST /api/documents/{id}/tags/       add tags
    """
    serializer_class = DocumentSerializer

    def get_queryset(self):
        user = self.request.user
        qs = (
            Document.objects.filter(workspace_id__in=member_workspace_ids(user))
            .select_related("workspace", "created_by", "updated_by")
            .prefetch_related("tags")
            .annotate(
                comment_count=Count("comments", distinct=True),
                version_count=Count("versions", distinct=True),
            )
        )
        p = self.request.query_params
        if p.get("search"):
            term = p["search"]
            # Q objects: OR across title, content and tag names
            qs = qs.filter(Q(title__icontains=term) | Q(content__icontains=term) | Q(tags__name__icontains=term)).distinct()
        statuses = csv_param(self.request, "status")
        if statuses:
            invalid = set(statuses) - set(Document.Status.values)
            if invalid:
                raise ValidationError({"status": f"Unknown status: {', '.join(sorted(invalid))}."})
            qs = qs.filter(status__in=statuses)
        if uuid_param(self.request, "workspace"):
            qs = qs.filter(workspace_id=uuid_param(self.request, "workspace"))
        if p.get("tag"):
            qs = qs.filter(tags__name=p["tag"].lower())
        if p.get("created_by"):
            qs = qs.filter(created_by__username__iexact=p["created_by"])
        if date_param(self.request, "updated_after"):
            qs = qs.filter(updated_at__date__gte=date_param(self.request, "updated_after"))
        if date_param(self.request, "updated_before"):
            qs = qs.filter(updated_at__date__lte=date_param(self.request, "updated_before"))
        return qs

    def update(self, request, *args, **kwargs):
        super().update(request, *args, **kwargs)
        # re-read so the response carries fresh annotations (version/comment counts)
        return Response(self.get_serializer(self.get_queryset().get(pk=kwargs["pk"])).data)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        doc = serializer.save()
        return Response(self.get_serializer(self.get_queryset().get(pk=doc.pk)).data, status=status.HTTP_201_CREATED)

    def perform_destroy(self, instance):
        require_role(self.request.user, instance.workspace_id, {Role.ADMIN}, "delete documents")
        with transaction.atomic():
            AuditLog.objects.create(
                actor=self.request.user, action=AuditLog.Action.DELETED, model_name="Document",
                object_id=instance.id, workspace_id=instance.workspace_id, details={"title": instance.title},
            )
            instance.delete()

    @action(detail=False, methods=["get"])
    def summary(self, request):
        docs = Document.objects.filter(workspace_id__in=member_workspace_ids(request.user))
        # aggregation endpoint #3
        totals = docs.aggregate(
            total_documents=Count("id", distinct=True),
            total_versions=Count("versions", distinct=True),
            total_comments=Count("comments", distinct=True),
            tagged_documents=Count("id", filter=Q(tags__isnull=False), distinct=True),
        )
        by_status = {s: 0 for s in Document.Status.values}
        by_status.update(dict(docs.values_list("status").annotate(n=Count("id"))))
        per_workspace = list(
            Workspace.objects.filter(id__in=member_workspace_ids(request.user))
            .annotate(
                documents=Count("documents", distinct=True),
                published=Count("documents", filter=Q(documents__status=Document.Status.PUBLISHED), distinct=True),
            )
            .values("id", "name", "documents", "published")
        )
        top_tags = list(
            Tag.objects.filter(documents__in=docs).annotate(uses=Count("documents", distinct=True))
            .order_by("-uses", "name").values("name", "uses")[:5]
        )
        return Response({**totals, "by_status": by_status, "per_workspace": per_workspace, "top_tags": top_tags})

    @action(detail=True, methods=["get"])
    def versions(self, request, pk=None):
        document = self.get_object()
        versions = document.versions.select_related("edited_by").all()
        return Response({
            "document": document.id,
            "count": len(versions),
            "versions": DocumentVersionSerializer(versions, many=True).data,
        })

    @action(detail=True, methods=["post"])
    def tags(self, request, pk=None):
        document = self.get_object()
        require_role(request.user, document.workspace_id, CAN_EDIT, "tag documents")
        serializer = AddTagsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        names = serializer.validated_data["tags"]
        with transaction.atomic():
            existing = set(document.tags.values_list("name", flat=True))
            for name in names:
                tag, _ = Tag.objects.get_or_create(name=name)
                document.tags.add(tag)  # ManyToMany add
            added = [n for n in names if n not in existing]
            AuditLog.objects.create(
                actor=request.user, action=AuditLog.Action.TAGGED, model_name="Document",
                object_id=document.id, workspace_id=document.workspace_id, details={"added": added},
            )
        return Response(
            {"document": document.id, "added": added, "tags": sorted(document.tags.values_list("name", flat=True))},
            status=status.HTTP_200_OK,
        )


# ============================================================================ Comments
class CommentViewSet(viewsets.ModelViewSet):
    """
    POST /api/comments/                     add a comment or reply (set "parent")
    GET  /api/comments/?document=<id>       threaded: top-level comments with nested replies
    (?author, ?created_after, ?search also supported)
    """
    serializer_class = CommentSerializer

    def get_queryset(self):
        qs = (
            Comment.objects.filter(document__workspace_id__in=member_workspace_ids(self.request.user))
            .select_related("author", "document", "document__workspace")
            .prefetch_related("replies__author", "replies__replies__author")
        )
        p = self.request.query_params
        if self.action == "list":
            document_id = uuid_param(self.request, "document")
            if not document_id:
                raise ValidationError({"document": "Pass ?document=<document id> to list its comments."})
            if not Document.objects.filter(pk=document_id).exists():
                raise Document.DoesNotExist("Document not found.")
            qs = qs.filter(document_id=document_id, parent__isnull=True)  # top level; replies nest inside
            if p.get("author"):
                qs = qs.filter(author__username__iexact=p["author"])
            if p.get("search"):
                qs = qs.filter(body__icontains=p["search"])
            if date_param(self.request, "created_after"):
                qs = qs.filter(created_at__date__gte=date_param(self.request, "created_after"))
        return qs

    def perform_create(self, serializer):
        serializer.save(author=self.request.user)

    def perform_update(self, serializer):
        if serializer.instance.author_id != self.request.user.id:
            raise PermissionDenied("You can only edit your own comments.")
        serializer.save()

    def perform_destroy(self, instance):
        role = require_role(self.request.user, instance.document.workspace_id, set(Role.values), "delete comments")
        if instance.author_id != self.request.user.id and role != Role.ADMIN:
            raise PermissionDenied("Only the author or a workspace admin can delete this comment.")
        instance.delete()


# ===================================================================== Tags & Audit Logs
class TagViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """GET /api/tags/  tags with document counts (?search, ?min_documents)"""
    serializer_class = TagSerializer

    def get_queryset(self):
        visible = Document.objects.filter(workspace_id__in=member_workspace_ids(self.request.user)).values_list("id", flat=True)
        qs = Tag.objects.annotate(
            document_count=Count("documents", filter=Q(documents__id__in=visible), distinct=True)
        ).filter(document_count__gt=0)  # only tags used in workspaces I can see
        p = self.request.query_params
        if p.get("search"):
            qs = qs.filter(name__icontains=p["search"])
        if p.get("min_documents"):
            try:
                qs = qs.filter(document_count__gte=int(p["min_documents"]))
            except ValueError:
                raise ValidationError({"min_documents": "Must be a whole number."})
        return qs.order_by("-document_count", "name")


class AuditLogViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """
    GET /api/audit-logs/  read-only, admins see logs of their workspaces
    (?action=created,updated  ?model_name  ?workspace  ?object_id  ?from  ?to)
    """
    serializer_class = AuditLogSerializer

    def get_queryset(self):
        qs = AuditLog.objects.filter(workspace_id__in=admin_workspace_ids(self.request.user)).select_related("actor", "workspace")
        p = self.request.query_params
        actions = csv_param(self.request, "action")
        if actions:
            qs = qs.filter(action__in=actions)
        if p.get("model_name"):
            qs = qs.filter(model_name__iexact=p["model_name"])
        if uuid_param(self.request, "workspace"):
            qs = qs.filter(workspace_id=uuid_param(self.request, "workspace"))
        if uuid_param(self.request, "object_id"):
            qs = qs.filter(object_id=uuid_param(self.request, "object_id"))
        if date_param(self.request, "from"):
            qs = qs.filter(created_at__date__gte=date_param(self.request, "from"))
        if date_param(self.request, "to"):
            qs = qs.filter(created_at__date__lte=date_param(self.request, "to"))
        return qs
