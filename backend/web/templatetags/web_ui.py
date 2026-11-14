"""Encode the same normalized Pipeline state in links and GET form fields."""
from django import template
from django.utils.html import format_html_join


register = template.Library()


@register.simple_tag(takes_context=True)
def pipeline_query(context, **changes):
    return context["query_state"].url(**changes)


@register.simple_tag(takes_context=True)
def pipeline_fields(context, exclude=""):
    return format_html_join("", '<input type="hidden" name="{}" value="{}">',
                            context["query_state"].items(exclude=exclude.split(",")))
