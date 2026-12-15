import json
import logging

from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from .services.errors import RoutingError
from .services.planner import plan_trip
from .services.station_index import get_station_index

logger = logging.getLogger(__name__)


def _params(request) -> dict:
    if request.method == "POST":
        if request.content_type == "application/json":
            try:
                data = json.loads(request.body or b"{}")
            except json.JSONDecodeError as exc:
                raise RoutingError(f"Invalid JSON body: {exc.msg}.") from exc
            if not isinstance(data, dict):
                raise RoutingError("JSON body must be an object.")
        else:
            data = request.POST.dict()
    else:
        data = request.GET.dict()

    def number(name, default, lo, hi):
        raw = data.get(name, default)
        if raw in ("", None):
            raw = default
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise RoutingError(f"'{name}' must be a number.") from None
        if not lo <= value <= hi:
            raise RoutingError(f"'{name}' must be between {lo:g} and {hi:g}.")
        return value

    def flag(name):
        raw = data.get(name, False)
        if isinstance(raw, bool):
            return raw
        value = str(raw).strip().lower()
        if value in ("", "0", "false", "no", "off"):
            return False
        if value in ("1", "true", "yes", "on"):
            return True
        raise RoutingError(f"'{name}' must be true or false.")

    return {
        "start": str(data.get("start", "")),
        "finish": str(data.get("finish", "")),
        "start_fuel_percent": number("start_fuel_percent", 100, 0, 100),
        "corridor_miles": number("corridor_miles", 10, 0.5, 50),
        "stop_penalty": number("stop_penalty", 5, 0, 100),
        "compare_routes": flag("compare_routes"),
    }


@csrf_exempt
@require_http_methods(["GET", "POST"])
def route_plan(request):
    """Plan a trip: route, optimal fuel stops, total fuel cost, and a GeoJSON map."""
    try:
        params = _params(request)
        result = plan_trip(**params)
    except RoutingError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    except Exception:  # last-resort guard: never leak a traceback to API clients
        logger.exception("Unexpected error planning route")
        return JsonResponse({"error": "Internal server error."}, status=500)

    query = {k: v for k, v in params.items() if k != "compare_routes" or v}  # keep default URLs short
    result["map"]["html_url"] = request.build_absolute_uri(reverse("route-map") + "?" + urlencode(query))
    return JsonResponse(result)


@require_GET
def route_map(request):
    """The same plan on an interactive Leaflet map. The route is cached, so this adds no routing call."""
    plan, error = None, None
    if request.GET.get("start") or request.GET.get("finish"):
        try:
            plan = plan_trip(**_params(request))
        except RoutingError as exc:
            error = exc.message
    return render(request, "routing/map.html", {"plan": plan, "error": error, "params": request.GET.dict()},
                  status=400 if error else 200)


@require_GET
def health(request):
    return JsonResponse({"status": "ok", "stations_loaded": len(get_station_index())})
