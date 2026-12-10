"""Public enquiry form. No authentication, no tenant context."""
from django import forms

from .models import Enquiry


class EnquiryForm(forms.ModelForm):
    website = forms.CharField(
        required=False,
        label="",
        widget=forms.HiddenInput(attrs={"tabindex": "-1", "autocomplete": "off"}),
    )

    class Meta:
        model = Enquiry
        fields = ("name", "email", "company", "phone", "message")
        widgets = {
            "name": forms.TextInput(
                attrs={"placeholder": "Your name", "autocomplete": "name"}
            ),
            "email": forms.EmailInput(
                attrs={"placeholder": "you@yourisp.co.ke", "autocomplete": "email"}
            ),
            "company": forms.TextInput(
                attrs={"placeholder": "Network or company", "autocomplete": "organization"}
            ),
            "phone": forms.TextInput(
                attrs={"placeholder": "0712 345 678", "autocomplete": "tel"}
            ),
            "message": forms.Textarea(
                attrs={
                    "rows": 5,
                    "placeholder": "How many routers, what you want to bill, and where you are.",
                }
            ),
        }

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if len(name) < 2:
            raise forms.ValidationError("Enter your name so we know who to reply to.")
        return name

    def clean_message(self):
        message = (self.cleaned_data.get("message") or "").strip()
        if len(message) < 15:
            raise forms.ValidationError("Add a little more detail so we can reply usefully.")
        return message
