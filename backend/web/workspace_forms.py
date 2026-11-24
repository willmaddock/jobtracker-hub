"""Presentation only; WorkspaceWriteSerializer remains authoritative for writes."""
from django import forms

from accounts.models import Workspace


class WorkspaceNameForm(forms.Form):
    name = forms.CharField(label='Workspace name', required=False, strip=False)
    confirmed = forms.BooleanField(label='I reviewed this workspace change.', required=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['name'].widget.attrs.update(maxlength=Workspace._meta.get_field('name').max_length,
            **{'aria-required':'true', 'autocomplete':'off'})
        for name, field in self.fields.items():
            field.widget.attrs['aria-describedby'] = f'id_{name}_help id_{name}_errors'
