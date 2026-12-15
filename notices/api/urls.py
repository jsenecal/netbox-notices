from netbox.api.routers import NetBoxRouter

from . import views

app_name = "notices"

router = NetBoxRouter()
router.register("maintenances", views.MaintenanceViewSet)
router.register("outages", views.OutageViewSet)
router.register("impacts", views.ImpactViewSet)
router.register("event-notifications", views.EventNotificationViewSet)
router.register("notification-templates", views.NotificationTemplateViewSet)
router.register("prepared-notifications", views.PreparedNotificationViewSet)
router.register("sent-notifications", views.SentNotificationViewSet)

# Deprecated aliases for the pre-1.5 paths, named after the model instead of pluralised; remove
# in 2.0. Each gets its own basename so `<model>-list` / `<model>-detail` (and every serializer
# `url`) keep resolving to the plural path above.
DEPRECATED_PATHS = {
    "maintenance": views.MaintenanceViewSet,
    "outage": views.OutageViewSet,
    "impact": views.ImpactViewSet,
    "eventnotification": views.EventNotificationViewSet,
}
for _path, _viewset in DEPRECATED_PATHS.items():
    router.register(_path, _viewset, basename=f"{_path}-deprecated")

urlpatterns = router.urls
