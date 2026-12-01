"""
URL penyajian berkas unggahan (presigned URL S3) — lihat
wiki/instructions/UPLOAD_PDF_BUGFIX_PLAN.MD §4.3.

- `url_pratinjau`: `inline`, untuk `<iframe>` modal pratinjau (`data-doc-preview`).
- `url_unduh`: `attachment`, untuk semua tombol/tautan unduh.

Keduanya memaksa `Content-Type` sesuai whitelist ekstensi, sehingga berkas tidak
pernah ditafsirkan browser sebagai HTML/SVG meski metadata objek di S3 salah.
Nama berkas di header `Content-Disposition` disanitasi (tanpa kutip, CR/LF, atau
karakter kontrol) dan dikirim dalam dua bentuk: `filename` (ASCII) dan
`filename*` (UTF-8, RFC 6266).
"""

import os
import re
import unicodedata
from urllib.parse import quote

TIPE_KONTEN = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
}
TIPE_DEFAULT = "application/octet-stream"
NAMA_DEFAULT = "dokumen"

_KARAKTER_TERLARANG = re.compile(r'[\x00-\x1f\x7f"\\/:*?<>|;]')
_ASCII_TERLARANG = re.compile(r"[^A-Za-z0-9._ ()\-]")


def tebak_tipe(nama):
    return TIPE_KONTEN.get(os.path.splitext(nama or "")[1].lower(), TIPE_DEFAULT)


def nama_aman(nama, ext=""):
    """Nama berkas tanpa path dan karakter berbahaya; `ext` ditambahkan bila belum ada."""
    nama = os.path.basename((nama or "").replace("\\", "/"))
    nama = " ".join(_KARAKTER_TERLARANG.sub(" ", nama).split()).strip(" .")
    if not nama:
        nama = NAMA_DEFAULT
    if ext and not nama.lower().endswith(ext.lower()):
        nama += ext
    return nama[:150]


def content_disposition(nama, jenis="attachment"):
    """Nilai header `Content-Disposition` yang aman untuk `nama`."""
    nama = nama_aman(nama)
    ascii_ = unicodedata.normalize("NFKD", nama).encode("ascii", "ignore").decode()
    ascii_ = " ".join(_ASCII_TERLARANG.sub("_", ascii_).split()) or NAMA_DEFAULT
    return f"{jenis}; filename=\"{ascii_}\"; filename*=UTF-8''{quote(nama, safe='')}"


def _url(fieldfile, jenis, nama=None):
    if not fieldfile or not getattr(fieldfile, "name", None):
        return ""
    ext = os.path.splitext(fieldfile.name)[1].lower()
    parameter = {
        "ResponseContentType": tebak_tipe(fieldfile.name),
        "ResponseContentDisposition": content_disposition(nama_aman(nama or fieldfile.name, ext), jenis),
    }
    storage = fieldfile.storage
    try:
        return storage.url(fieldfile.name, parameters=parameter)
    except TypeError:  # storage selain S3 (mis. InMemoryStorage saat test) tidak menerima parameter
        return storage.url(fieldfile.name)


def url_pratinjau(fieldfile):
    """Presigned URL `inline` (untuk iframe pratinjau). "" bila tidak ada berkas."""
    return _url(fieldfile, "inline")


def url_unduh(fieldfile, nama=None):
    """Presigned URL `attachment`. `nama` = nama berkas unduhan (ekstensi ditambahkan
    otomatis); default nama objek di storage. "" bila tidak ada berkas."""
    return _url(fieldfile, "attachment", nama)
