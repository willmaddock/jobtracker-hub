"""Native presentation for the existing single-alias API operations."""
from django import forms

from applications.models import CompanyAlias


class CompanyAliasForm(forms.Form):
    canonical = forms.CharField(label='Canonical display name', required=False, strip=False)
    confirmed = forms.BooleanField(label='I reviewed this workspace-wide display change.', required=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['canonical'].widget.attrs.update(
            maxlength=CompanyAlias._meta.get_field('canonical').max_length,
            **{'aria-required':'true'})
        for name, field in self.fields.items():
            field.widget.attrs['aria-describedby'] = f'id_{name}_help id_{name}_errors'
