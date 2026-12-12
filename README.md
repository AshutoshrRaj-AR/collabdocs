# CollabDocs API

Backend API for a collaborative documents platform: workspaces, role-based members, versioned documents, threaded comments, tags and an audit trail. Built with Django REST Framework and PostgreSQL. Postman is the client; there is no frontend.

**Demo video:** _add your Loom / Google Drive link here_

## Tech stack

- Python 3.12 or 3.13, Django 5.2, Django REST Framework 3.16
- PostgreSQL 14+ (credentials from `.env`, never hardcoded)
- Token authentication (`Authorization: Token <key>`)

## Setup

```bash
# 1. Clone and create a virtual environment
git clone <your-repo-url> collabdocs && cd collabdocs
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# 2. Install pinned dependencies
pip install -r requirements.txt

# 3. Create the PostgreSQL database and user
psql -U postgres -c "CREATE USER collabdocs WITH PASSWORD 'change-me';"
psql -U postgres -c "CREATE DATABASE collabdocs OWNER collabdocs;"

# 4. Configure environment variables
cp .env.example .env               # then edit .env with your values
```

## Apply migrations

```bash
python manage.py migrate                          # applies all migrations from scratch
python manage.py makemigrations --check --dry-run # should print "No changes detected"
python manage.py createsuperuser                  # optional, for /admin/
```

## Run the server

```bash
python manage.py runserver
```

The API is at `http://127.0.0.1:8000/api/`. Every request prints a log line from the custom middleware:

```
[REQUEST] POST /api/documents/ -> 201 (41.27 ms)
```

## Postman

Import `CollabDocs.postman_collection.json` from the repository root. Run the folders top to bottom: each request saves the token and IDs it creates into collection variables.

## Endpoints (17)

| # | Method | Path | Purpose |
|---|---|---|---|
| 1 | POST | `/api/users/` | Register (public); returns a token |
| 2 | POST | `/api/users/login/` | Log in (public); returns a token |
| 3 | GET | `/api/users/me/` | Current user with workspace / document / comment counts |
| 4 | POST | `/api/workspaces/` | Create workspace + admin membership (+ optional `initial_members`) in one transaction |
| 5 | GET | `/api/workspaces/` | My workspaces with member and document counts |
| 6 | POST | `/api/workspaces/{id}/members/` | Add a member (admin only; 409 if already a member) |
| 7 | GET | `/api/workspaces/{id}/stats/` | Workspace statistics |
| 8 | POST | `/api/documents/` | Create document + version 1 |
| 9 | GET | `/api/documents/` | List / search / filter documents |
| 10 | PUT | `/api/documents/{id}/` | Update document + next version |
| 11 | GET | `/api/documents/summary/` | Summary across my workspaces |
| 12 | GET | `/api/documents/{id}/versions/` | Version history |
| 13 | POST | `/api/documents/{id}/tags/` | Add tags |
| 14 | POST | `/api/comments/` | Comment, or reply with `parent` |
| 15 | GET | `/api/comments/?document={id}` | Threaded comments |
| 16 | GET | `/api/tags/` | Tags with document counts |
| 17 | GET | `/api/audit-logs/` | Audit trail (workspace admins) |

`ModelViewSet` also provides retrieve, partial update and delete for users, workspaces, documents and comments.

### Filters

| Endpoint | Query parameters |
|---|---|
| `/api/documents/` | `search` (Q OR across title, content, tag), `status=draft,published` (`__in`), `workspace`, `tag`, `created_by`, `updated_after` (`__gte`), `updated_before` (`__lte`) |
| `/api/workspaces/` | `search` (`__icontains`), `is_active`, `created_after`, `created_before` |
| `/api/comments/` | `document` (required), `author`, `search`, `created_after` |
| `/api/tags/` | `search`, `min_documents` |
| `/api/audit-logs/` | `action=created,updated` (`__in`), `model_name`, `workspace`, `object_id`, `from`, `to` |
| `/api/users/` | `search` |

## Roles

| Role | Can |
|---|---|
| admin | Everything: add members, edit workspace, delete documents, read audit logs |
| editor | Create and update documents, add tags, comment |
| viewer | Read documents and comment |

## Data model

```
User ──< WorkspaceMember >── Workspace ──< Document ──< DocumentVersion
                                              │──< Comment ──< Comment (replies, self-FK)
                                              └──>< Tag (ManyToMany)
AuditLog  (actor → User, workspace → Workspace, object_id = UUID of the changed object)
```

All 8 models use `UUIDField(primary_key=True, default=uuid.uuid4, editable=False)`. `Document.status`, `WorkspaceMember.role` and `AuditLog.action` are `TextChoices`. `WorkspaceMember` has `UniqueConstraint(fields=["workspace", "user"], name="unique_workspace_member")`, and `DocumentVersion` is unique on `(document, version_number)`.

## How the requirements are met

| Requirement | Where |
|---|---|
| Workspace + owner-as-admin in one `transaction.atomic()` | `WorkspaceViewSet.create` (`core/views.py`) |
| Document save + new `DocumentVersion` in one `transaction.atomic()` | `DocumentSerializer.create` / `.update` (`core/serializers.py`) |
| `version_number = document.versions.count() + 1` inside the atomic block | `DocumentSerializer._snapshot`; the row is locked with `select_for_update()` on update so concurrent edits can't clash |
| AuditLog written in the same atomic block | The signal runs inside the serializer's atomic block; member, tag, workspace and delete logs are created inside the same `atomic()` as their action |
| 409 on duplicate member | `IntegrityError` caught in `WorkspaceViewSet.members` |
| Explicit `DoesNotExist` handling | `User.DoesNotExist` in `members` and `create`; `Document.DoesNotExist` in comment listing; a global handler in `core/exceptions.py` as a safety net |
| `post_save` signal on Document | `core/signals.py`, connected in `CoreConfig.ready()` |
| Custom middleware | `core/middleware.py`, registered in `settings.MIDDLEWARE` |
| `select_related` | Every list or detail queryset with nested user, workspace or document data |
| `Q` objects | Document `search` (title OR content OR tag) |
| `aggregate()` / `annotate()` with `Count` | `users/me`, `workspaces` list, `workspaces/{id}/stats`, `documents` list, `documents/summary`, `tags` |
| `values_list()` for IDs | `member_workspace_ids()` / `admin_workspace_ids()` in `core/permissions.py`, existing tag names, visible document IDs |
| `SerializerMethodField` | `WorkspaceSerializer.my_role`, `DocumentSerializer.comment_count` / `latest_version`, `CommentSerializer.replies` |
| Custom validation | User email/password, workspace name, add-member (exactly one of `user_id`/`email`), document title and role/archived rules, tags format, comment parent belongs to the same document |

### A note on `_state.adding` in the signal

Django sets `instance._state.adding = False` just *before* it sends `post_save`, so reading it inside `post_save` always looks like an update. The project reads the flag in a `pre_save` handler, stores it on the instance, and uses it in `post_save` to choose `created` or `updated`.

### Error format

```json
{"error": {"status_code": 409, "message": "bob is already a member of this workspace."}}
```

Status codes used: 400 (validation), 401 (no or invalid token), 403 (role not allowed), 404 (not found or not a member), 409 (duplicate / integrity conflict).

## Project structure

```
collabdocs/
├── config/            settings.py (env-driven), urls.py, wsgi.py, asgi.py
├── core/
│   ├── models.py      8 models
│   ├── serializers.py validation + atomic document/version logic
│   ├── views.py       ModelViewSets + @action endpoints
│   ├── permissions.py role helpers (values_list for IDs)
│   ├── signals.py     pre_save/post_save → AuditLog
│   ├── middleware.py  request logging
│   ├── exceptions.py  uniform error responses
│   └── migrations/
├── CollabDocs.postman_collection.json
├── requirements.txt
├── .env.example
└── manage.py
```
