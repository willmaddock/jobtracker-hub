"""Ordinary-Django presentation routes; authentication mutations stay in existing APIs."""
from django.urls import path
from . import auth_views

app_name = 'auth'
urlpatterns = [
    path('sign-in/', auth_views.sign_in, name='sign-in'),
    path('continue/', auth_views.continue_auth, name='continue'),
    path('verify/', auth_views.verify, name='verify'),
    path('help/', auth_views.help_page, name='help'),
    path('enrollment-required/', auth_views.enrollment_required, name='enrollment-required'),
]
