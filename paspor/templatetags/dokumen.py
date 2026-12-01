"""Filter template URL berkas unggahan — `{% load dokumen %}`.

    data-doc-preview="{{ dok.file|url_pratinjau }}" data-doc-unduh="{{ dok.file|url_unduh }}"
    <a href="{{ t.file|url_unduh:t.nama }}">⬇ Unduh</a>

Lihat `paspor.unduhan` dan wiki/instructions/UPLOAD_PDF_BUGFIX_PLAN.MD §4.3.
"""

from django import template

from paspor import unduhan

register = template.Library()


@register.filter
def url_pratinjau(fieldfile):
    return unduhan.url_pratinjau(fieldfile)


@register.filter
def url_unduh(fieldfile, nama=None):
    return unduhan.url_unduh(fieldfile, nama)
