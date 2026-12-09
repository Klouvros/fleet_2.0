from django.db import DatabaseError, connection
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from apps.core.permissions import staff_required
from apps.pos_mirror.models import PosDriver, PosMedallion


@require_GET
def healthz(request):
    """Unauthenticated liveness/readiness check verifying PostgreSQL connectivity."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1;")
            cursor.fetchone()
    except DatabaseError:
        return JsonResponse({"status": "error"}, status=503)
    return JsonResponse({"status": "ok"}, status=200)


@staff_required
def ops_dashboard(request):
    query = request.GET.get("q", "").strip()

    medallions = PosMedallion.objects.all()
    if query:
        medallions = medallions.filter(
            Q(medallion_no__icontains=query)
            | Q(plate__icontains=query)
            | Q(owner_name__icontains=query)
            | Q(company_name__icontains=query)
            | Q(owner_email__icontains=query)
            | Q(status__icontains=query)
        )

    context = {
        "query": query,
        "medallions": medallions,
        "active_medallions_count": PosMedallion.objects.filter(
            status__iexact="ACTIVE"
        ).count(),
        "total_medallions_count": PosMedallion.objects.count(),
        "active_drivers_count": PosDriver.objects.filter(status_id=1).count(),
        "total_drivers_count": PosDriver.objects.count(),
    }

    if request.headers.get("HX-Request") == "true":
        return render(request, "ops/_medallions_table.html", context)

    return render(request, "ops/dashboard.html", context)
