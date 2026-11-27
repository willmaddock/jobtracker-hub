from django.urls import path

from . import account_views, application_create_views, application_edit_views, application_views, attention_views, browse_views, category_views, company_views, document_mutation_views, document_views, upload_views, views, workspace_views

app_name = "web"

urlpatterns = [
    path("", views.home, name="home"),
    path("sign-out/", views.sign_out, name="sign-out"),
    path("workspaces/", workspace_views.library, name="workspaces"),
    path("workspaces/<int:workspace_id>/rename/", workspace_views.rename, name="workspace-rename"),
    path("account/profile/", account_views.profile, name="profile"),
    path("account/preferences/", account_views.preferences, name="preferences"),
    path("w/<int:workspace_id>/pipeline/", views.pipeline, name="pipeline"),
    path("w/<int:workspace_id>/attention/", attention_views.attention, name="attention"),
    path("w/<int:workspace_id>/browse/", browse_views.browse, name="browse"),
    path("w/<int:workspace_id>/companies/", company_views.library, name="companies"),
    path("w/<int:workspace_id>/companies/records/<int:application_id>/", company_views.detail, name="company-detail"),
    path("w/<int:workspace_id>/companies/records/<int:application_id>/alias/", company_views.alias, name="company-alias"),
    path("w/<int:workspace_id>/categories/", category_views.library, name="categories"),
    path("w/<int:workspace_id>/categories/new/", category_views.manage, name="category-create"),
    path("w/<int:workspace_id>/categories/<int:category_id>/", category_views.detail, name="category-detail"),
    path("w/<int:workspace_id>/categories/<int:category_id>/edit/", category_views.manage, name="category-edit"),
    path("w/<int:workspace_id>/categories/<int:category_id>/records/<int:application_id>/organize/", category_views.membership, name="category-member"),
    path("w/<int:workspace_id>/applications/<int:application_id>/category/", category_views.membership, name="application-category"),
    path("w/<int:workspace_id>/records/<int:application_id>/category/", category_views.membership, name="record-category"),
    path("w/<int:workspace_id>/documents/", document_views.library, name="documents"),
    path("w/<int:workspace_id>/documents/upload/", upload_views.choose, name="document-upload-choose"),
    path("w/<int:workspace_id>/applications/<int:application_id>/documents/upload/", upload_views.upload, name="document-upload"),
    path("w/<int:workspace_id>/documents/<int:document_id>/", document_views.detail, name="document-detail"),
    path("w/<int:workspace_id>/documents/<int:document_id>/rename/", document_mutation_views.rename, name="document-rename"),
    path("w/<int:workspace_id>/documents/<int:document_id>/classification/", document_mutation_views.classification, name="document-classification"),
    path("w/<int:workspace_id>/applications/new/", application_create_views.create,
         name="application-create"),
    path("w/<int:workspace_id>/applications/<int:application_id>/", application_views.detail,
         name="application-detail"),
    path("w/<int:workspace_id>/applications/<int:application_id>/edit/", application_edit_views.edit,
         name="application-edit"),
    path("w/<int:workspace_id>/applications/<int:application_id>/<str:action>/", views.application_action,
         name="application-action"),
]
