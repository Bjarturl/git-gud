from django.contrib import admin
from django.urls import path
from django.conf import settings
from django.conf.urls.static import static

from apps.core import api

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/users/', api.users, name='api_users'),
    path('api/scan/', api.scan, name='api_scan'),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL,
                          document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL,
                          document_root=settings.STATIC_ROOT)
