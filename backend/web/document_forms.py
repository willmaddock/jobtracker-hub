"""HTML inputs for the existing document services; no document writes here."""
from django import forms

from documents.models import Document


class DocumentMetadataForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            field.widget.attrs['aria-describedby'] = f'id_{name}_help id_{name}_errors'

    def add_backend_errors(self, detail):
        if not isinstance(detail, dict):
            self.add_error(None, 'The change could not be saved. Review the document before trying again.')
            return
        for name, errors in detail.items():
            self.add_error(name if name in self.fields else None,
                           [str(value) for value in errors] if isinstance(errors, list) else str(errors))


class DocumentRenameForm(DocumentMetadataForm):
    # Filename rules belong to DocumentRenameSerializer in the shared service.
    # Retain the original input rather than replacing it with a normalized value.
    new_filename = forms.CharField(label='Filename', required=False, strip=False)

    @property
    def payload(self):
        return {'new_filename': self.cleaned_data['new_filename']}


class DocumentClassificationForm(DocumentMetadataForm):
    AUTOMATIC = '__automatic__'
    doc_type_override = forms.ChoiceField(label='Classification correction', choices=[
        ('', 'Choose a correction'), (AUTOMATIC, 'Clear correction — use automatic classification'),
        *Document.DOC_TYPE_CHOICES,
    ])

    @property
    def payload(self):
        value = self.cleaned_data['doc_type_override']
        return {'doc_type_override': None if value == self.AUTOMATIC else value}
