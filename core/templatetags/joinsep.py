from django import template

register = template.Library()


@register.filter
def joinsep(lst, sep):
    return sep.join(lst)
