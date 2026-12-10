from django import template

register = template.Library()


@register.filter
def mask_phone(value):
    """Show 2547****123 instead of a full customer phone number."""
    digits = "".join(char for char in str(value or "") if char.isdigit())
    if len(digits) < 7:
        return "hidden"
    return f"{digits[:4]}****{digits[-3:]}"
