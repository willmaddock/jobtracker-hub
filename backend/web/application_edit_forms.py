"""Native edit presentation; override validation and field semantics stay shared."""
from django import forms
from rest_framework.exceptions import ValidationError

from applications.models import Application, Override
from applications.serializers import EditRevisionField, OverrideWriteSerializer
from applications.services import compute_override_fields


class ApplicationEditForm(forms.Form):
    expected_revision = forms.Field(required=False, widget=forms.HiddenInput)
    notes = forms.Field(required=False, widget=forms.Textarea(attrs={"rows": 6}))
    next_action = forms.CharField(required=False, strip=False, max_length=255, label="Next action")
    next_action_date = forms.Field(required=False, label="Next action date",
        widget=forms.DateInput(format='%Y-%m-%d', attrs={"placeholder": "YYYY-MM-DD"}))
    status_action = forms.ChoiceField(label="Status change", required=False, choices=[
        ("keep", "Keep existing status"), ("manual", "Set a manual status"), ("automatic", "Use automatic status")])
    manual_status = forms.Field(required=False, label="Manual status", widget=forms.Select)
    date_action = forms.ChoiceField(label="Application date change", required=False, choices=[
        ("keep", "Keep existing application date"), ("manual", "Set a manual date"),
        ("clear", "Clear the application date"), ("automatic", "Use automatic application date")])
    date_applied = forms.Field(required=False, label="Manual application date",
        widget=forms.DateInput(format='%Y-%m-%d', attrs={"placeholder": "YYYY-MM-DD"}))
    review_confirmed = forms.BooleanField(required=False, label="I reviewed the saved values and want to prepare another save with my entered values.")

    def __init__(self, *args, application, projection, **kwargs):
        self.application = application
        self.override = getattr(application, "override", None)
        o = self.override
        initial = dict(expected_revision=application.edit_revision,
            notes=o.notes if o and o.notes is not None else '', next_action=o.next_action if o else '',
            next_action_date=o.next_action_date if o else None, status_action='keep',
            manual_status=o.manual_status if o and o.manual_status else projection['effective_status'],
            date_action='keep', date_applied=projection['date_applied'])
        super().__init__(*args, initial=initial, **kwargs)
        choices = dict(Application.STATUS_CHOICES)
        choices['ghosted'] = 'Ghosted'  # Existing Pipeline vocabulary; no backend policy change.
        if initial['manual_status'] not in choices:
            choices[initial['manual_status']] = initial['manual_status']
        self.fields['manual_status'].widget.choices = list(choices.items())
        self.fields['manual_status'].widget.attrs['maxlength'] = Override._meta.get_field('manual_status').max_length
        for name, field in self.fields.items():
            if not field.widget.is_hidden:
                field.widget.attrs['aria-describedby'] = f'id_{name}_help id_{name}_errors'

    def add_backend_errors(self, detail):
        if not isinstance(detail, dict):
            self.add_error(None, str(detail))
            return
        for name, errors in detail.items():
            self.add_error(name if name in self.fields else None,
                [str(x) for x in errors] if isinstance(errors, list) else str(errors))

    def clean(self):
        data = super().clean()
        try:
            self.loaded_revision = EditRevisionField().run_validation(data.get('expected_revision'))
        except ValidationError:
            self.add_error(None, 'The loaded edit revision is missing or invalid. Review the saved application and open a fresh edit form.')
        payload = {}
        # Only changed, explicitly submitted ordinary fields are passed on. A
        # blank date next to Keep must never suppress an automatic application date.
        for name in ['notes', 'next_action', 'next_action_date']:
            if name in self.data and name in data:
                current = getattr(self.override, name, None)
                current = current.isoformat() if hasattr(current, 'isoformat') else current or ''
                attempted = data[name] or ''
                if name == 'notes':
                    # HTML textarea submissions use CRLF; storage can contain LF.
                    # Compare their displayed text without rewriting untouched notes.
                    attempted = attempted.replace('\r\n', '\n').replace('\r', '\n')
                    current = current.replace('\r\n', '\n').replace('\r', '\n')
                if attempted != current:
                    payload[name] = data[name] or (None if name == 'next_action_date' else '')
        action = data.get('status_action') or 'keep'
        if action == 'manual':
            value = data.get('manual_status') or ''
            if not value.strip():
                self.add_error('manual_status', 'Choose a manual status, or select Use automatic status.')
            elif len(value.strip()) > Override._meta.get_field('manual_status').max_length:
                self.add_error('manual_status', 'Use at most 16 characters for a manual status.')
            else:
                payload['manual_status'] = value
        elif action == 'automatic':
            payload['reset_status'] = True
        action = data.get('date_action') or 'keep'
        if action == 'manual':
            if not data.get('date_applied'):
                self.add_error('date_applied', 'Enter a date, or choose Keep, Clear or Automatic.')
            else:
                payload['date_applied'] = data['date_applied']
        elif action == 'clear':
            payload['date_applied'] = None
        elif action == 'automatic':
            payload['reset_date_applied'] = True
        serializer = OverrideWriteSerializer(data=payload)
        if not serializer.is_valid():
            self.add_backend_errors(serializer.errors)
        if not self.errors:
            values = dict(serializer.validated_data)
            reset = values.pop('reset_status', False)
            self.override_fields = compute_override_fields(set(values), values, reset)
        return data
