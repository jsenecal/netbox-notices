from netbox.api.routers import NetBoxRouter

from . import views

app_name = "notices"

router = NetBoxRouter()
router.register("maintenance", views.MaintenanceViewSet)
router.register("outages", views.OutageViewSet)
# Deprecated alias for the pre-1.5 singular path; remove in 2.0. Its own basename keeps
# `outage-list` / `outage-detail` (and every serializer `url`) pointing at `outages/`.
router.register("outage", views.OutageViewSet, basename="outage-deprecated")
router.register("impact", views.ImpactViewSet)
router.register("eventnotification", views.EventNotificationViewSet)
router.register("notification-templates", views.NotificationTemplateViewSet)
router.register("prepared-notifications", views.PreparedNotificationViewSet)
router.register("sent-notifications", views.SentNotificationViewSet)

urlpatterns = router.urls
