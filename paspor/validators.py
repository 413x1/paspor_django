"""
Validasi unggahan "hanya PDF" — dipakai di SEMUA tempat pengguna mengunggah dokumen
(dokumen pengajuan, dokumen pendukung, laporan PDLN, dokumen kepegawaian, dan
halaman demo `fileupload`).

Lima pemeriksaan di server (validasi di browser hanya kenyamanan, mudah dilewati):
1. ekstensi nama berkas harus `.pdf`;
2. MIME type kiriman klien harus `application/pdf`;
3. isi berkas harus diawali tanda tangan PDF (`%PDF-`), sehingga berkas lain yang
   hanya diganti nama menjadi `.pdf` tetap ditolak;
4. ukuran berkas maksimal **2 MB** (`MAKS_UKURAN`), kecuali Laporan PDLN **10 MB**
   (`MAKS_UKURAN_LAPORAN`, lewat `validate_pdf_laporan`);
5. tidak memuat konten aktif (JavaScript, aksi otomatis, berkas tertanam, dst.) dan
   tidak terenkripsi — lihat `paspor.pdf_aman` dan
   wiki/instructions/UPLOAD_PDF_BUGFIX_PLAN.MD.

Template Dokumen (pdf/docx) dan impor kalender libur (xlsx/csv) sengaja TIDAK memakai
validator PDF: keduanya bukan dokumen pengajuan, dan formatnya memang bukan PDF. Batas
ukuran 2 MB tetap berlaku lewat `validate_ukuran`; Template Dokumen memakai
`validate_template` (isi sesuai ekstensi, PDF ikut diperiksa konten aktifnya).
"""

import logging
import os

from django.core.exceptions import ValidationError

from .pdf_aman import TEMUAN_TERENKRIPSI, cari_objek_aktif

logger = logging.getLogger("paspor.keamanan")

PDF_MIME = "application/pdf"
PDF_ACCEPT = ".pdf,application/pdf"  # untuk atribut `accept` pada <input type="file">
_PDF_MAGIC = b"%PDF-"
_ZIP_MAGIC = b"PK\x03\x04"  # .docx = arsip ZIP

PESAN_BUKAN_PDF = "Hanya berkas PDF (.pdf) yang diperbolehkan."
PESAN_ISI_BUKAN_PDF = "Isi berkas tidak dikenali sebagai PDF yang valid."
PESAN_PDF_AKTIF = (
    "Berkas PDF memuat konten aktif (skrip, aksi otomatis, atau berkas tertanam) dan tidak "
    "dapat diterima. Cetak ulang dokumen ke PDF (Print → Save as PDF) lalu unggah kembali."
)
PESAN_PDF_TERENKRIPSI = (
    "Berkas PDF terproteksi/terenkripsi sehingga tidak dapat diperiksa. Hapus proteksi kata "
    "sandi atau cetak ulang dokumen ke PDF (Print → Save as PDF) lalu unggah kembali."
)
PESAN_ISI_TIDAK_SESUAI = "Isi berkas tidak sesuai dengan ekstensinya."

KODE_BUKAN_PDF = "bukan_pdf"
KODE_PDF_AKTIF = "pdf_aktif"
KODE_TERLALU_BESAR = "terlalu_besar"
# Kode error yang membuat response unggah berstatus 400 (lihat UnggahDitolakMiddleware).
KODE_DITOLAK = frozenset({KODE_BUKAN_PDF, KODE_PDF_AKTIF})

MB = 1024 * 1024
MAKS_UKURAN = 2 * MB            # semua unggahan
MAKS_UKURAN_LAPORAN = 10 * MB   # khusus Dokumen Laporan PDLN


def _label_mb(maks):
    return f"{maks // MB} MB"


def error_ukuran(berkas, maks=MAKS_UKURAN):
    """Pesan error bila `berkas` melebihi `maks` byte; None bila tidak (atau kosong)."""
    if berkas and (getattr(berkas, "size", 0) or 0) > maks:
        return f"Ukuran berkas maksimal {_label_mb(maks)}."
    return None


def validate_ukuran(berkas, maks=MAKS_UKURAN):
    """Validator Django batas ukuran (default 2 MB) untuk berkas non-PDF."""
    pesan = error_ukuran(berkas, maks)
    if pesan:
        raise ValidationError(pesan, code=KODE_TERLALU_BESAR)


def _baca(berkas, n=None):
    berkas.seek(0)
    data = berkas.read() if n is None else berkas.read(n)
    berkas.seek(0)
    return data


def _periksa_konten_aktif(berkas):
    """(kode, pesan) bila PDF memuat konten aktif / terenkripsi; None bila aman.
    Ukuran berkas harus sudah dibatasi sebelum fungsi ini dipanggil."""
    try:
        temuan = cari_objek_aktif(_baca(berkas))
    except Exception:  # noqa: BLE001 - berkas tak terbaca = tidak valid
        return KODE_BUKAN_PDF, PESAN_ISI_BUKAN_PDF
    if not temuan:
        return None
    logger.warning("Unggahan PDF ditolak (%s): %s", getattr(berkas, "name", "?"), ", ".join(temuan))
    if temuan == [TEMUAN_TERENKRIPSI]:
        return KODE_PDF_AKTIF, PESAN_PDF_TERENKRIPSI
    return KODE_PDF_AKTIF, PESAN_PDF_AKTIF


def _galat_pdf(berkas, maks=MAKS_UKURAN):
    """(kode, pesan) bila `berkas` bukan PDF yang sah; None bila sah (atau kosong)."""
    if not berkas:
        return None
    nama = (getattr(berkas, "name", "") or "").lower()
    if not nama.endswith(".pdf"):
        return KODE_BUKAN_PDF, PESAN_BUKAN_PDF
    if (getattr(berkas, "content_type", "") or "").lower() != PDF_MIME:
        return KODE_BUKAN_PDF, PESAN_BUKAN_PDF
    try:
        kepala = _baca(berkas, len(_PDF_MAGIC))
    except Exception:  # noqa: BLE001 - berkas tak terbaca = tidak valid
        return KODE_BUKAN_PDF, PESAN_ISI_BUKAN_PDF
    if kepala != _PDF_MAGIC:
        return KODE_BUKAN_PDF, PESAN_ISI_BUKAN_PDF
    pesan = error_ukuran(berkas, maks)
    if pesan:  # ukuran dibatasi DULU sebelum seluruh isi dibaca
        return KODE_TERLALU_BESAR, pesan
    return _periksa_konten_aktif(berkas)


def error_pdf(berkas, maks=MAKS_UKURAN):
    """Pesan error bila `berkas` bukan PDF yang sah, memuat konten aktif, atau melebihi
    `maks` byte; None bila sah (atau kosong)."""
    galat = _galat_pdf(berkas, maks)
    return galat[1] if galat else None


def validate_pdf(berkas, maks=MAKS_UKURAN):
    """Validator Django untuk field berkas PDF (form/serializer), maks. 2 MB."""
    galat = _galat_pdf(berkas, maks)
    if galat:
        kode, pesan = galat
        raise ValidationError(pesan, code=kode)


def validate_pdf_laporan(berkas):
    """Validator Dokumen Laporan PDLN — PDF, maks. 10 MB."""
    validate_pdf(berkas, MAKS_UKURAN_LAPORAN)


def validate_template(berkas):
    """Validator Template Dokumen (.pdf/.docx), maks. 2 MB: isi harus sesuai ekstensi,
    dan PDF tidak boleh memuat konten aktif."""
    validate_ukuran(berkas)
    ext = os.path.splitext(getattr(berkas, "name", "") or "")[1].lower()
    magic = {".pdf": _PDF_MAGIC, ".docx": _ZIP_MAGIC}.get(ext)
    if magic is None:
        return  # ekstensi ditangani FileExtensionValidator pada model
    try:
        kepala = _baca(berkas, len(magic))
    except Exception:  # noqa: BLE001
        kepala = b""
    if kepala != magic:
        raise ValidationError(PESAN_ISI_TIDAK_SESUAI, code=KODE_BUKAN_PDF)
    if ext == ".pdf":
        galat = _periksa_konten_aktif(berkas)
        if galat:
            raise ValidationError(galat[1], code=galat[0])


def periksa_pdf(request, berkas):
    """Untuk view yang membaca `request.FILES` langsung (tanpa form): kembalikan
    pesan error (atau None). Bila ditolak, request ditandai agar
    `paspor.middleware.UnggahDitolakMiddleware` mengubah status response menjadi 400."""
    pesan = error_pdf(berkas)
    if pesan:
        tandai_ditolak(request)
    return pesan


def tandai_ditolak(request):
    request.unggah_ditolak = True
