"""Views of the Django certification app."""

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from sqlalchemy import text

from cert_app_django_engine import engine
from tokensafe_python.core.sandbox_session import current_sandbox_session


def health(request):
    """Liveness probe the certification reads as a plain route."""
    return JsonResponse({"status": "ok"})


@csrf_exempt
def orders(request):
    """One view for both methods, which is what Django's default dispatcher does."""
    if request.method == "POST":
        return JsonResponse({"id": 1, "order": {}}, status=201)
    with engine.connect() as connection:
        rows = connection.execute(text("SELECT id, v FROM cert_probe")).all()
    return JsonResponse({"orders": [{"id": row[0], "v": row[1]} for row in rows]})


@csrf_exempt
def sandbox_probe(request):
    if request.headers.get("X-TokenSafe-Dry-Run") != "true":
        return JsonResponse({"error": "dry-run header required"}, status=400)
    session = current_sandbox_session()
    if session is None:
        return JsonResponse({"error": "sandbox session is not bound"}, status=409)
    session.execute(text("UPDATE cert_probe SET v = 1 WHERE id = 1"))
    return JsonResponse({"ok": True})
