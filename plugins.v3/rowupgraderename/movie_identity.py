"""Normalize MP names for episode and series matching."""
import re
import unicodedata


def name(value):
    return re.sub(r'[\W_]', '', unicodedata.normalize('NFKC', value or '').casefold())


def labels(info):
    labels = [getattr(info, field, '') for field in ('title', 'original_title', 'en_title')]
    return labels + list(getattr(info, 'names', None) or [])


def titles(info):
    return {name(t) for t in labels(info)} - {''}
