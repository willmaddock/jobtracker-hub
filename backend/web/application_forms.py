"""HTML adapters for the existing application-creation serializer."""
from django import forms
from rest_framework.exceptions import ValidationError

from applications.creation import validate_request_key
from applications.models import Application
from applications.serializers import ApplicationCreateSerializer
from documents.models import Category


class ApplicationCreationForm(forms.Form):
    company = forms.Field(label="Company", required=False, widget=forms.TextInput)
    role_label = forms.Field(label="Job title", required=False, widget=forms.TextInput)
    status = forms.Field(label="Initial status", required=False, widget=forms.Select(
        choices=[("", "Automatic"), *Application.STATUS_CHOICES]))
    category_id = forms.ModelChoiceField(label="Category", required=False,
        queryset=Category.objects.none(), empty_label="No category")
    request_key = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args, workspace, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category_id"].queryset = Category.objects.live().filter(workspace=workspace).order_by("name", "pk")
        serializer = ApplicationCreateSerializer()
        for name in ("company", "role_label"):
            self.fields[name].widget.attrs["maxlength"] = serializer.fields[name].max_length
        self.fields["company"].widget.attrs.update(required=True, **{"aria-required": "true"})
        for name, field in self.fields.items():
            if not field.widget.is_hidden:
                field.widget.attrs["aria-describedby"] = f"id_{name}_help id_{name}_errors"

    def add_backend_errors(self, detail):
        if not isinstance(detail, dict):
            self.add_error(None, "The application could not be created. Review this submission before trying again.")
            return
        for name, errors in detail.items():
            self.add_error(name if name in self.fields else None,
                           [str(x) for x in errors] if isinstance(errors, list) else str(errors))

    def clean(self):
        data = super().clean()
        try:
            validate_request_key(data.get("request_key"))
        except ValidationError:
            self.add_error(None, "This submission reference is invalid. Return to Applications and start a new form.")
        if self.errors:
            return data
        category = data.get("category_id")
        # The native Applications form always creates an application, never another section.
        serializer = ApplicationCreateSerializer(data={
            "company": data.get("company", ""), "role_label": data.get("role_label", ""),
            "status": data.get("status", ""), "section": "applications",
            "category_id": category.pk if category else None,
        })
        if not serializer.is_valid():
            self.add_backend_errors(serializer.errors)
        else:
            self.payload = dict(serializer.validated_data)
        return data
