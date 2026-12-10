"""Small JSON API so other local tools (e.g. the ForvitniFusi recon report) can look up users and queue pipelines.

GET  /api/users/?tag=<name>&usernames=a,b,c
     Users that have the tag OR whose username is in the list, with tags, scan state and match counts.
POST /api/scan/   body: {"username": "...", "tag": "..."}   (tag optional)
     Creates the user if needed (one GitHub API call), adds the tag, and queues a full pipeline for them.
     If a pipeline for that user is already queued or running, that job is returned instead of a new one.

Protection, since this is called from a local HTML file (Origin: null) on a dev server:
- CORS is only granted to the origins in API_ALLOWED_ORIGINS (default: null, localhost, 127.0.0.1, any port).
- POST must be application/json, which forces a CORS preflight, so other websites cannot fire it blind.
- If GIT_GUD_API_KEY is set, every request must send it in the X-API-Key header.
"""
import json
from urllib.parse import urlsplit

from django.conf import settings
from django.db.models import Q
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from apps.git_data.models import Tag, User, UserStatus
from apps.task_queue.backends import enqueue
from apps.task_queue.models import TaskJob, TaskJobStatus

PIPELINE_TASK = "apps.task_queue.tasks.pipeline_task"
MAX_USERNAMES = 200


def _origin_allowed(origin: str) -> bool:
    if not origin:
        return True  # not a browser cross-origin request (curl, Python)
    allowed = getattr(settings, "API_ALLOWED_ORIGINS", ["null", "http://localhost", "http://127.0.0.1"])
    if origin in allowed:
        return True
    parts = urlsplit(origin)
    base = f"{parts.scheme}://{parts.hostname}" if parts.hostname else origin
    return base in allowed  # same host on any port


def _with_cors(request, resp: JsonResponse) -> JsonResponse:
    origin = request.headers.get("Origin", "")
    if origin and _origin_allowed(origin):
        resp["Access-Control-Allow-Origin"] = origin
        resp["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp["Access-Control-Allow-Headers"] = "Content-Type, X-API-Key"
        resp["Access-Control-Max-Age"] = "600"
        resp["Vary"] = "Origin"
        # Chrome Private Network Access: allow a file:// / public page to reach this local server
        if request.headers.get("Access-Control-Request-Private-Network"):
            resp["Access-Control-Allow-Private-Network"] = "true"
    return resp


def _guard(request):
    """None if the request may proceed, otherwise the error response to send."""
    if not _origin_allowed(request.headers.get("Origin", "")):
        return JsonResponse({"error": "origin not allowed"}, status=403)
    key = getattr(settings, "GIT_GUD_API_KEY", "")
    if key and request.headers.get("X-API-Key", "") != key:
        return JsonResponse({"error": "missing or wrong X-API-Key"}, status=401)
    return None


def _admin_url(request, path: str) -> str:
    return request.build_absolute_uri(path)


def _match_counts(user: User) -> dict:
    from apps.search.models import Match, MatchStatus

    rows = dict(Match.objects
                .filter(Q(commit__author=user) | Q(gist__author=user) | Q(commit__repo__owner=user))
                .values_list("id", "status").distinct())
    statuses = list(rows.values())
    return {
        "total": len(statuses),
        "interesting": statuses.count(MatchStatus.INTERESTING),
        "false_positive": statuses.count(MatchStatus.FALSE_POSITIVE),
    }


def _active_job(username: str):
    return (TaskJob.objects
            .filter(status__in=[TaskJobStatus.READY, TaskJobStatus.RUNNING])
            .filter(Q(task_path=PIPELINE_TASK, kwargs__username=username)
                    | Q(task_path="apps.task_queue.tasks.multi_pipeline_task", kwargs__usernames__contains=[username]))
            .order_by("-enqueued_at").first())


def _user_json(request, user: User) -> dict:
    job = _active_job(user.username)
    return {
        "username": user.username,
        "name": user.name or "",
        "avatar": user.avatar or "",
        "bio": user.bio or "",
        "company": user.company or "",
        "location": user.location or "",
        "email": user.email or "",
        "url": user.url,
        "status": user.status,
        "tags": [t.name for t in user.tags.all()],
        "scanned_at": user.scanned_at.isoformat() if user.scanned_at else None,
        "matches": _match_counts(user),
        "admin_url": _admin_url(request, f"/admin/git_data/user/{user.pk}/change/"),
        "active_job": {"id": str(job.id), "status": job.status,
                       "url": _admin_url(request, f"/admin/task_queue/taskjob/{job.id}/change/")} if job else None,
    }


@csrf_exempt
def users(request):
    if request.method == "OPTIONS":
        return _with_cors(request, JsonResponse({}))
    if request.method != "GET":
        return _with_cors(request, JsonResponse({"error": "GET only"}, status=405))
    if (err := _guard(request)):
        return _with_cors(request, err)
    tag = request.GET.get("tag", "").strip()
    names = [u.strip() for u in request.GET.get("usernames", "").split(",") if u.strip()][:MAX_USERNAMES]
    if not tag and not names:
        return _with_cors(request, JsonResponse({"error": "give ?tag= and/or ?usernames="}, status=400))
    q = Q()
    if tag:
        q |= Q(tags__name=tag)
    for n in names:
        q |= Q(username__iexact=n)
    qs = User.objects.filter(q).distinct().prefetch_related("tags").order_by("username")
    return _with_cors(request, JsonResponse({
        "tag": tag, "tag_exists": Tag.objects.filter(name=tag).exists() if tag else False,
        "users": [_user_json(request, u) for u in qs],
    }))


@csrf_exempt
def scan(request):
    if request.method == "OPTIONS":
        return _with_cors(request, JsonResponse({}))
    if request.method != "POST":
        return _with_cors(request, JsonResponse({"error": "POST only"}, status=405))
    if (err := _guard(request)):
        return _with_cors(request, err)
    if request.content_type != "application/json":
        return _with_cors(request, JsonResponse({"error": "send Content-Type: application/json"}, status=415))
    try:
        body = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _with_cors(request, JsonResponse({"error": "invalid JSON"}, status=400))
    username = str(body.get("username") or "").strip()
    tag_name = str(body.get("tag") or "").strip()[:100]
    if not username or "/" in username:
        return _with_cors(request, JsonResponse({"error": "username is required"}, status=400))

    user = User.objects.filter(username__iexact=username).first()
    created = False
    if not user:
        from clients.github import GitHubAPIClient
        from apps.task_queue.tasks.utils.users.processing import create_or_update_discovered_user

        try:
            data = GitHubAPIClient().get_user_info(username)
        except Exception as exc:
            return _with_cors(request, JsonResponse({"error": f"GitHub lookup failed: {exc}"}, status=502))
        if not data or not data.get("login"):
            return _with_cors(request, JsonResponse({"error": f"GitHub has no user '{username}'"}, status=404))
        user, created, _ = create_or_update_discovered_user(full_user_data=data, set_user_status=UserStatus.CONFIRMED)
        if not user:
            return _with_cors(request, JsonResponse({"error": "could not create the user"}, status=500))

    tag_created = False
    if tag_name:
        tag, tag_created = Tag.objects.get_or_create(name=tag_name)
        user.tags.add(tag)

    job = _active_job(user.username)
    already = job is not None
    if not job:
        job = enqueue(PIPELINE_TASK, priority=0, name=f"full user scan - {user.username}", username=user.username)

    return _with_cors(request, JsonResponse({
        "ok": True, "username": user.username, "user_created": created,
        "tag": tag_name or None, "tag_created": tag_created,
        "already_queued": already, "job_id": str(job.id), "job_status": job.status,
        "job_url": _admin_url(request, f"/admin/task_queue/taskjob/{job.id}/change/"),
        "user_url": _admin_url(request, f"/admin/git_data/user/{user.pk}/change/"),
    }, status=200 if already else 201))
