from netbox.api.routers import NetBoxRouter

from . import views

app_name = "notices"

router = NetBoxRouter()
router.register("maintenance", views.MaintenanceViewSet)
router.register("outages", views.OutageViewSet)
router.register("impact", views.ImpactViewSet)
router.register("eventnotification", views.EventNotificationViewSet)
router.register("notification-templates", views.NotificationTemplateViewSet)
router.register("prepared-notifications", views.PreparedNotificationViewSet)
router.register("sent-notifications", views.SentNotificationViewSet)

urlpatterns = router.urls
