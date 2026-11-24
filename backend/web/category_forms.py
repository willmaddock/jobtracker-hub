"""HTML inputs validated by the existing category API input contracts."""
from django import forms
from rest_framework.exceptions import ValidationError

from applications.creation import validate_request_key
from applications.models import Application
from documents.category_views import CategoryCreateInput, CategoryUpdateInput, MembershipInput
from documents.models import CATEGORY_SECTIONS


class OrganizationForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if not field.widget.is_hidden:
                field.widget.attrs['aria-describedby'] = f'id_{name}_help id_{name}_errors'

    def add_backend_errors(self, detail):
        if not isinstance(detail, dict):
            self.add_error(None, 'This change could not be saved. Review the current information.')
            return
        for name, errors in detail.items():
            field = 'request_key' if name == 'Idempotency-Key' else name
            self.add_error(field if field in self.fields else None,
                           [str(x) for x in errors] if isinstance(errors, list) else str(errors))


class CategoryForm(OrganizationForm):
    name = forms.CharField(label='Category name', required=False, strip=False)
    section = forms.ChoiceField(label='Organization section', choices=[])
    archived = forms.BooleanField(label='Archive category', required=False)
    expected_revision = forms.CharField(widget=forms.HiddenInput, required=False)
    request_key = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args, category=None, personal=False, **kwargs):
        self.category = category
        super().__init__(*args, **kwargs)
        labels = dict(Application.SECTION_CHOICES)
        self.fields['section'].choices = [(key, labels[key]) for key in CATEGORY_SECTIONS if personal or key != 'personal']
        self.fields['name'].widget.attrs.update(maxlength=255, required=True, **{'aria-required':'true'})
        if category is None:
            del self.fields['archived']
            del self.fields['expected_revision']

    def clean(self):
        data = super().clean()
        try:
            validate_request_key(data.get('request_key'))
        except ValidationError as exc:
            self.add_backend_errors(exc.detail)
        if self.errors:
            return data
        payload = {'name':data.get('name', ''), 'section':data['section']}
        if self.category:
            payload.update(archived=data['archived'], expected_revision=data.get('expected_revision'))
        serializer = (CategoryUpdateInput if self.category else CategoryCreateInput)(data=payload)
        if not serializer.is_valid():
            self.add_backend_errors(serializer.errors)
        else:
            self.payload = dict(serializer.validated_data)
        return data


class CategoryMembershipForm(OrganizationForm):
    category_id = forms.ChoiceField(label='Destination category', choices=[])
    expected_revision = forms.CharField(widget=forms.HiddenInput, required=False)
    confirmed = forms.BooleanField(label='I reviewed the current membership and intended destination.', required=True)

    def __init__(self, *args, categories, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category_id'].choices = [('', 'Choose a destination'), ('clear', 'Clear category membership'),
            *[(str(c['id']), f"{c['name']} — {c['section_label']}" + (' — Archived' if c['archived'] else '')) for c in categories]]

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        category = data['category_id']
        serializer = MembershipInput(data={'category_id':None if category == 'clear' else category,
                                          'expected_revision':data.get('expected_revision')})
        if not serializer.is_valid():
            self.add_backend_errors(serializer.errors)
        else:
            self.payload = dict(serializer.validated_data)
        return data
