"""URLs of the Django certification app (one route per shape the fixture needs)."""

from django.urls import path

from cert_app_django_views import health, orders, sandbox_probe

urlpatterns = [
    path("health", health),
    path("api/v1/orders", orders),
    path("__oumv_sandbox_probe", sandbox_probe),
]
