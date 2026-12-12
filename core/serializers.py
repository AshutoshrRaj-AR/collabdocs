import re

from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from .models import AuditLog, Comment, Document, DocumentVersion, Tag, User, Workspace, WorkspaceMember
from .permissions import CAN_EDIT, get_role, require_role


# --------------------------------------------------------------------------- users
class UserMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "username", "email"]


class UserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, style={"input_type": "password"})

    class Meta:
        model = User
        fields = ["id", "username", "email", "password", "first_name", "last_name", "bio", "created_at"]
        read_only_fields = ["id", "created_at"]

    # custom validation #1
    def validate_email(self, value):
        value = value.strip().lower()
        qs = User.objects.filter(email__iexact=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return value

    def validate(self, attrs):
        password = attrs.get("password")
        if password:
            candidate = User(username=attrs.get("username", ""), email=attrs.get("email", ""))
            try:
                validate_password(password, user=candidate)
            except Exception as exc:  # django.core.exceptions.ValidationError
                raise serializers.ValidationError({"password": list(getattr(exc, "messages", [str(exc)]))})
        return attrs

    def create(self, validated_data):
        return User.objects.create_user(**validated_data)

    def update(self, instance, validated_data):
        password = validated_data.pop("password", None)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        if password:
            instance.set_password(password)
        instance.save()
        return instance


class MeSerializer(serializers.ModelSerializer):
    workspace_count = serializers.IntegerField(read_only=True)
    documents_created = serializers.IntegerField(read_only=True)
    comment_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = User
        fields = ["id", "username", "email", "first_name", "last_name", "bio", "created_at",
                  "workspace_count", "documents_created", "comment_count"]


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        user = authenticate(username=attrs["username"], password=attrs["password"])
        if user is None:
            raise serializers.ValidationError("Invalid username or password.")
        attrs["user"] = user
        return attrs


# ----------------------------------------------------------------------- workspaces
class InitialMemberSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    role = serializers.ChoiceField(choices=WorkspaceMember.Role.choices, default=WorkspaceMember.Role.VIEWER)


class WorkspaceSerializer(serializers.ModelSerializer):
    owner = UserMiniSerializer(read_only=True)
    member_count = serializers.IntegerField(read_only=True)
    document_count = serializers.IntegerField(read_only=True)
    my_role = serializers.SerializerMethodField()
    # Optional: members to add in the SAME transaction as the workspace (used for the rollback demo).
    initial_members = InitialMemberSerializer(many=True, write_only=True, required=False)

    class Meta:
        model = Workspace
        fields = ["id", "name", "description", "owner", "is_active", "created_at", "updated_at",
                  "member_count", "document_count", "my_role", "initial_members"]
        read_only_fields = ["id", "owner", "created_at", "updated_at"]

    def get_my_role(self, obj):
        annotated = getattr(obj, "current_user_role", None)  # set by a Subquery in the view: no extra query
        if annotated is not None:
            return annotated
        request = self.context.get("request")
        return get_role(request.user, obj.id) if request else None

    # custom validation #2
    def validate_name(self, value):
        value = value.strip()
        if len(value) < 3:
            raise serializers.ValidationError("Workspace name must be at least 3 characters.")
        request = self.context.get("request")
        if request and not self.instance:
            if Workspace.objects.filter(owner=request.user, name__iexact=value, is_active=True).exists():
                raise serializers.ValidationError("You already own an active workspace with this name.")
        return value


    def update(self, instance, validated_data):
        validated_data.pop("initial_members", None)  # only used at creation time
        return super().update(instance, validated_data)


class AddMemberSerializer(serializers.Serializer):
    user_id = serializers.UUIDField(required=False)
    email = serializers.EmailField(required=False)
    role = serializers.ChoiceField(choices=WorkspaceMember.Role.choices, default=WorkspaceMember.Role.VIEWER)

    # custom validation #3
    def validate(self, attrs):
        if bool(attrs.get("user_id")) == bool(attrs.get("email")):
            raise serializers.ValidationError("Provide exactly one of 'user_id' or 'email'.")
        return attrs


class WorkspaceMemberSerializer(serializers.ModelSerializer):
    user = UserMiniSerializer(read_only=True)
    workspace = serializers.UUIDField(source="workspace_id", read_only=True)

    class Meta:
        model = WorkspaceMember
        fields = ["id", "workspace", "user", "role", "joined_at"]


# ------------------------------------------------------------------------ documents
class DocumentVersionSerializer(serializers.ModelSerializer):
    edited_by = UserMiniSerializer(read_only=True)

    class Meta:
        model = DocumentVersion
        fields = ["id", "version_number", "title", "content", "status", "edited_by", "created_at"]


class DocumentSerializer(serializers.ModelSerializer):
    workspace = serializers.PrimaryKeyRelatedField(queryset=Workspace.objects.all())
    workspace_name = serializers.CharField(source="workspace.name", read_only=True)
    created_by = UserMiniSerializer(read_only=True)
    updated_by = UserMiniSerializer(read_only=True)
    tags = serializers.SlugRelatedField(many=True, read_only=True, slug_field="name")
    comment_count = serializers.SerializerMethodField()
    latest_version = serializers.SerializerMethodField()

    class Meta:
        model = Document
        fields = ["id", "workspace", "workspace_name", "title", "content", "status", "tags",
                  "created_by", "updated_by", "created_at", "updated_at", "comment_count", "latest_version"]
        read_only_fields = ["id", "created_by", "updated_by", "created_at", "updated_at"]

    def get_comment_count(self, obj):
        annotated = getattr(obj, "comment_count", None)
        return annotated if annotated is not None else obj.comments.count()

    def get_latest_version(self, obj):
        annotated = getattr(obj, "version_count", None)
        return annotated if annotated is not None else obj.versions.count()

    # custom validation #4
    def validate_title(self, value):
        value = value.strip()
        if len(value) < 3:
            raise serializers.ValidationError("Title must be at least 3 characters.")
        return value

    def validate(self, attrs):
        request = self.context["request"]
        workspace = attrs.get("workspace") or (self.instance.workspace if self.instance else None)
        if self.instance and "workspace" in attrs and attrs["workspace"] != self.instance.workspace:
            raise serializers.ValidationError({"workspace": "A document cannot be moved to another workspace."})
        if not workspace.is_active:
            raise serializers.ValidationError({"workspace": "This workspace is archived (is_active=false)."})
        require_role(request.user, workspace.id, CAN_EDIT, "create or edit documents")
        if self.instance and self.instance.status == Document.Status.ARCHIVED and attrs.get("status", "archived") == "archived":
            raise serializers.ValidationError({"status": "Archived documents are read-only. Set status to draft or published to edit."})
        return attrs

    def _snapshot(self, doc, user):
        # version_number = per-document count + 1, computed inside the atomic block
        return DocumentVersion.objects.create(
            document=doc,
            version_number=doc.versions.count() + 1,
            title=doc.title,
            content=doc.content,
            status=doc.status,
            edited_by=user,
        )

    def create(self, validated_data):
        user = self.context["request"].user
        with transaction.atomic():
            doc = Document.objects.create(created_by=user, **validated_data)  # post_save -> AuditLog 'created'
            self._snapshot(doc, user)                                        # version 1
        return doc

    def update(self, instance, validated_data):
        user = self.context["request"].user
        with transaction.atomic():
            # lock the row so two simultaneous edits can't both compute the same version_number
            doc = Document.objects.select_for_update().get(pk=instance.pk)
            for field, value in validated_data.items():
                setattr(doc, field, value)
            doc.updated_by = user
            doc.save()                                                       # post_save -> AuditLog 'updated'
            self._snapshot(doc, user)                                        # version n+1
        return doc


class AddTagsSerializer(serializers.Serializer):
    tags = serializers.ListField(child=serializers.CharField(max_length=50), min_length=1, max_length=20)

    def validate_tags(self, value):
        cleaned = []
        for raw in value:
            name = raw.strip().lower()
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,49}", name):
                raise serializers.ValidationError(f"'{raw}' is not a valid tag (letters, numbers, - and _ only).")
            if name not in cleaned:
                cleaned.append(name)
        return cleaned


class TagSerializer(serializers.ModelSerializer):
    document_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Tag
        fields = ["id", "name", "document_count", "created_at"]


# ------------------------------------------------------------------------- comments
class CommentSerializer(serializers.ModelSerializer):
    author = UserMiniSerializer(read_only=True)
    document = serializers.PrimaryKeyRelatedField(queryset=Document.objects.select_related("workspace"))
    parent = serializers.PrimaryKeyRelatedField(queryset=Comment.objects.all(), required=False, allow_null=True)
    replies = serializers.SerializerMethodField()

    class Meta:
        model = Comment
        fields = ["id", "document", "parent", "author", "body", "created_at", "updated_at", "replies"]
        read_only_fields = ["id", "author", "created_at", "updated_at"]

    def get_replies(self, obj):
        # threaded: replies are serialised recursively (prefetched in the view)
        return CommentSerializer(obj.replies.all(), many=True, context=self.context).data

    def validate_body(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Comment cannot be empty.")
        return value

    # custom validation #5
    def validate(self, attrs):
        document = attrs.get("document") or self.instance.document
        parent = attrs.get("parent")
        if parent is not None and parent.document_id != document.id:
            raise serializers.ValidationError({"parent": "A reply must belong to the same document as its parent."})
        if get_role(self.context["request"].user, document.workspace_id) is None:
            raise PermissionDenied("You must be a member of this document's workspace to comment.")
        return attrs


# ------------------------------------------------------------------------ audit logs
class AuditLogSerializer(serializers.ModelSerializer):
    actor = UserMiniSerializer(read_only=True)
    workspace = serializers.UUIDField(source="workspace_id", read_only=True)

    class Meta:
        model = AuditLog
        fields = ["id", "actor", "action", "model_name", "object_id", "workspace", "details", "created_at"]
