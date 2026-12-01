"""Ordinary-Django presentation routes; authentication mutations stay in existing APIs."""
from django.urls import path
from . import auth_views

app_name = 'auth'
urlpatterns = [
    path('disclosure/', auth_views.disclosure, name='disclosure'),
    path('sign-in/', auth_views.sign_in, name='sign-in'),
    path('email/', auth_views.email_sign_in, name='email-sign-in'),
    path('continue/', auth_views.continue_auth, name='continue'),
    path('existing/', auth_views.existing, name='existing'),
    path('verify/', auth_views.verify, name='verify'),
    path('recovery/', auth_views.recovery, name='recovery'),
    path('verify/email/', auth_views.email_mfa, name='email-mfa'),
    path('help/', auth_views.help_page, name='help'),
    path('enrollment-required/', auth_views.enrollment_required, name='enrollment-required'),
]
