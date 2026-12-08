"""Validation for the self-service ISP signup form."""
from __future__ import annotations

from django import forms
from django.contrib.auth import get_user_model, password_validation
from django.core.exceptions import ValidationError
from django.db.models import Q


class SignupForm(forms.Form):
    business_name = forms.CharField(
        max_length=120,
        label="Network name",
        widget=forms.TextInput(attrs={"placeholder": "Kondele Fibre", "autofocus": True}),
    )
    contact_name = forms.CharField(
        max_length=120,
        required=False,
        label="Your name",
        widget=forms.TextInput(attrs={"autocomplete": "name"}),
    )
    county = forms.CharField(
        max_length=60,
        required=False,
        label="County or town",
        widget=forms.TextInput(
            attrs={"placeholder": "Kisumu", "autocomplete": "address-level2"}
        ),
    )
    email = forms.EmailField(
        max_length=254,
        label="Email",
        help_text="This becomes your sign-in name.",
        widget=forms.EmailInput(
            attrs={"placeholder": "ops@yourisp.co.ke", "autocomplete": "email"}
        ),
    )
    recovery_email = forms.EmailField(
        max_length=254,
        required=False,
        label="Backup email (optional)",
        help_text="Your sign-in email is also where router outage alerts go. If that address lives on the network you serve, give us another one so alerts still reach you during an outage.",
        widget=forms.EmailInput(attrs={"placeholder": "you@gmail.com", "autocomplete": "email"}),
    )
    phone = forms.CharField(
        max_length=24,
        label="Phone",
        help_text="Used for support and account questions.",
        widget=forms.TextInput(
            attrs={"placeholder": "0712 345 678", "autocomplete": "tel"}
        ),
    )
    password1 = forms.CharField(
        label="Password",
        strip=False,
        help_text="At least 8 characters. Avoid common words.",
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    password2 = forms.CharField(
        label="Confirm password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    routers = forms.IntegerField(
        min_value=1,
        max_value=500,
        initial=1,
        label="Routers at the start",
    )
    note = forms.CharField(
        max_length=400,
        required=False,
        label="Anything we should know",
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": "Estate hotspot, three access points, guests pay KES 20 for four hours.",
            }
        ),
    )

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        User = get_user_model()
        if User.objects.filter(
            Q(username__iexact=email) | Q(email__iexact=email)
        ).exists():
            raise forms.ValidationError(
                "An account with this email already exists. Sign in instead."
            )
        return email

    def clean(self):
        cleaned = super().clean()
        password = cleaned.get("password1")
        confirmation = cleaned.get("password2")
        if password and confirmation and password != confirmation:
            self.add_error("password2", "The two passwords do not match.")
        elif password:
            try:
                password_validation.validate_password(password)
            except ValidationError as exc:
                self.add_error("password1", exc)
        return cleaned
