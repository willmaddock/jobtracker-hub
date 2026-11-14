"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.conf import settings
from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.conf import settings
from django.urls import include, path
from core.frontend import index, asset

_foundation_urlpatterns = [
    path('auth/', include('web.auth_urls')),
    path('app/', include('web.urls')),
    path('', index, name='frontend'),
    path('<str:name>', asset, name='frontend-asset'),
    path('admin/', admin.site.urls),
    path('api/', include('core.urls')),
    path('api/', include('accounts.urls')),
    path('api/', include('postings.urls')),
    path('api/', include('applications.urls')),
    path('api/', include('documents.urls')),
    path('api/', include('email_sync.urls')),
]

if settings.JTH_GATEWAY:
    from gateway.views import index as gateway_index
    urlpatterns = [
        path('auth/', include('web.auth_urls')),
        path('app/', include('web.urls')),
        path('', gateway_index, name='frontend'),
        path('<str:name>', asset, name='frontend-asset'),
        path('admin/', admin.site.urls),
        path('', include('gateway.urls')),
    ]
else:
    urlpatterns = _foundation_urlpatterns
