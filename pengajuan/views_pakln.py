import base64
from datetime import datetime, timedelta

from django.contrib import messages
from django.contrib.staticfiles import finders
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import date as filter_tanggal
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_POST

from accounts.ehrm_sync import buat_user_dari_ehrm, sinkron_profil
from accounts.forms import EditUserForm, KelolaPeranForm, PraDaftarForm, TambahPegawaiForm, TambahUserForm
from accounts.models import URUTAN_PERAN, PeranUser, User
from paspor.integrasi import ehrm
from logs.models import ActivityLog
from paspor.unduhan import url_unduh
from paspor.validators import periksa_pdf
from logs.utils import catat_riwayat, log_aktivitas, record_activity
from notifications import services as notif
from notifications.services import notify_complete_pkln, notify_reject_pakln_to_unor
from paspor.impor_libur import ImporError, baca_berkas, buat_template_xlsx, simpan
from paspor.kalender import AKHIR_PEKAN, hitung_hari_kalender
from paspor.models import HariLibur, KategoriPerjalanan, Negara, SumberPembiayaan

from . import alur, bko, pembatalan, persyaratan, report, riwayat, surat_tugas, tahap
from .decorators import role_required, tolak_pengajuan_sendiri
from .forms import (
    DokumenTemplateForm, HariLiburForm, ImporHariLiburForm, KategoriPerjalananForm,
    NegaraForm, PengaturanDokumenForm, SumberPembiayaanForm, TambahHariLiburForm,
)
from .models import (
    DokumenGenerateLog, DokumenPaklnPendukung, DokumenTemplate, LaporanPdln, Pengajuan,
    PengaturanDokumen, PermohonanPembatalan, RiwayatPengajuan,
)
from .surat_tugas import SuratTugasError
from .views_unor import status_html

_BULAN_ID = [
    "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
]


def _tanggal_indonesia(tanggal):
    return f"{tanggal.day} {_BULAN_ID[tanggal.month - 1]} {tanggal.year}"


def _label_kabag_paraf(jabatan_kabag):
    """Label kotak paraf kedua pada ND Karo ("Kabag KLN") — mengikuti
    status Plt./definitif jabatan Kabag KLN yang berlaku saat ini (Setting
    > Jabatan Pejabat Penandatangan ND Kabag), bukan teks statis."""
    if jabatan_kabag and jabatan_kabag.strip().lower().startswith("plt"):
        return "Plt. Kabag KLN"
    return "Kabag KLN"


def _split_jabatan_dua_baris(jabatan):
    """Pecah teks "Jabatan Pejabat Penandatangan" jadi 2 baris di titik
    yang wajar secara bahasa (sebelum frasa "(dan) Kerja Sama Luar
    Negeri") supaya blok tanda tangan tidak melebar panjang ke kiri pada
    dokumen — meniru pola judul jabatan Kementerian PU ("<struktur> /
    Kerja Sama Luar Negeri"). Kalau frasa itu tidak ditemukan (jabatan
    lain di luar pola ini), dikembalikan sebagai satu baris saja."""
    if not jabatan:
        return jabatan or "", ""
    lower = jabatan.lower()
    idx = lower.find("dan kerja sama luar negeri")
    if idx == -1:
        idx = lower.find("kerja sama luar negeri")
    if idx == -1:
        return jabatan, ""
    return jabatan[:idx].strip(), jabatan[idx:].strip()


def _prefill_nd_dari_pengajuan(kode_terpilih):
    """Ambil data pegawai + detail perjalanan dari satu Pengajuan terpilih
    di Dasbor untuk mengisi awal form Generate ND — hanya dipakai saat
    persis satu pengajuan yang dicentang, karena ND Kabag/Karo ditujukan
    untuk satu pegawai. Field tetap bisa diedit manual di form."""
    if len(kode_terpilih) != 1:
        return None
    pengajuan = (
        Pengajuan.objects
        .select_related("pegawai", "pegawai__profile", "sumber_pembiayaan")
        .prefetch_related("tujuan_negara")
        .filter(kode=kode_terpilih[0])
        .first()
    )
    if not pengajuan:
        return None
    profile = getattr(pengajuan.pegawai, "profile", None)
    return {
        "nama": profile.nama if profile else pengajuan.pegawai.get_full_name(),
        "nip": profile.nip if profile else "",
        "pangkat_golongan": profile.pangkat_golongan if profile else "",
        "jabatan": profile.jabatan if profile else "",
        "unit_kerja": profile.unit_kerja if profile else pengajuan.pegawai.unit_kerja,
        "negara_tujuan": pengajuan.tujuan_negara_display,
        "maksud_perjalanan": pengajuan.maksud,
        "sumber_pembiayaan": pengajuan.sumber_pembiayaan.nama if pengajuan.sumber_pembiayaan else "",
        "tgl_berangkat": pengajuan.tgl_berangkat.isoformat() if pengajuan.tgl_berangkat else "",
        "tgl_kembali": pengajuan.tgl_kembali.isoformat() if pengajuan.tgl_kembali else "",
        "rentang_tanggal": _rentang_tanggal_indonesia(pengajuan.tgl_berangkat, pengajuan.tgl_kembali),
        "jumlah_hari_kerja": pengajuan.jumlah_hari_kerja,
        "jumlah_hari_kalender": _hitung_hari_kalender(
            pengajuan.tgl_berangkat.isoformat() if pengajuan.tgl_berangkat else "",
            pengajuan.tgl_kembali.isoformat() if pengajuan.tgl_kembali else "",
        ),
    }


def _parse_tanggal_display(value):
    """String tanggal dari <input type="date"> (YYYY-MM-DD) -> 'd Bulan
    YYYY' berbahasa Indonesia, atau '' jika kosong/tidak valid."""
    try:
        tanggal = datetime.strptime(value, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return ""
    return _tanggal_indonesia(tanggal)


def _hitung_hari_kalender(tgl_berangkat, tgl_kembali):
    """Versi string (YYYY-MM-DD dari form) dari
    `paspor.kalender.hitung_hari_kalender`."""
    try:
        berangkat = datetime.strptime(tgl_berangkat, "%Y-%m-%d").date()
        kembali = datetime.strptime(tgl_kembali, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None
    return hitung_hari_kalender(berangkat, kembali)


def _rentang_tanggal_indonesia(berangkat, kembali):
    """Format ringkas rentang tanggal perjalanan (dipakai ND Karo, tabel
    "Periode Perjalanan"): "1 - 13 Agustus 2026" jika bulan & tahun sama,
    "30 Agustus - 10 September 2026" jika bulan beda (tahun sama), atau
    "d Bulan YYYY - d Bulan YYYY" penuh jika tahunnya beda."""
    if not berangkat or not kembali:
        return ""
    if berangkat.year == kembali.year and berangkat.month == kembali.month:
        return f"{berangkat.day} - {kembali.day} {_BULAN_ID[berangkat.month - 1]} {berangkat.year}"
    if berangkat.year == kembali.year:
        return (
            f"{berangkat.day} {_BULAN_ID[berangkat.month - 1]} - "
            f"{kembali.day} {_BULAN_ID[kembali.month - 1]} {berangkat.year}"
        )
    return f"{_tanggal_indonesia(berangkat)} - {_tanggal_indonesia(kembali)}"


def _parse_rentang_tanggal_display(tgl_berangkat, tgl_kembali):
    """Versi string YYYY-MM-DD (dari POST form) dari `_rentang_tanggal_indonesia`."""
    try:
        berangkat = datetime.strptime(tgl_berangkat, "%Y-%m-%d").date()
        kembali = datetime.strptime(tgl_kembali, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return ""
    return _rentang_tanggal_indonesia(berangkat, kembali)


def _logo_data_uri():
    """Logo sebagai data URI (base64) — dipakai di template PDF supaya
    WeasyPrint tidak perlu fetch balik ke server (menghindari risiko
    deadlock/lambat saat render PDF dari dalam request yang sedang berjalan)."""
    path = finders.find("images/logopu.png")
    if not path:
        return ""
    with open(path, "rb") as f:
        encoded = base64.b64encode(f.read()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _kode_terpilih(request):
    """Daftar kode Pengajuan yang diteruskan lewat query string
    `?pengajuan=KODE1,KODE2` dari tombol batch di Dasbor (lihat
    dashboard.html), dipakai untuk mengisi field tersembunyi di form
    generate supaya bisa dicatat ke riwayat saat PDF berhasil dibuat."""
    raw = request.GET.get("pengajuan", "")
    return [k.strip() for k in raw.split(",") if k.strip()]


def _simpan_log_generate(request, jenis, pdf_bytes, filename):
    """Catat satu baris Riwayat Generate Dokumen setiap kali PDF (ND
    Kabag/ND Karo) berhasil dibuat — dipanggil hanya setelah
    `HTML(...).write_pdf()` sukses."""
    kode_list = [k.strip() for k in request.POST.get("pengajuan_kodes", "").split(",") if k.strip()]
    pengajuan_qs = Pengajuan.objects.filter(kode__in=kode_list) if kode_list else Pengajuan.objects.none()

    log = DokumenGenerateLog(
        jenis=jenis,
        jumlah_pengajuan=pengajuan_qs.count() or 1,
        dibuat_oleh=request.user,
    )
    log.file.save(filename, ContentFile(pdf_bytes), save=False)
    log.save()
    if pengajuan_qs.exists():
        log.pengajuan.set(pengajuan_qs)
    record_activity(
        request, ActivityLog.Aktivitas.GENERATE_ND,
        f"Generate dokumen {log.get_jenis_display()} ({log.jumlah_pengajuan} pengajuan)",
        target_type="dokumen", target_id=filename,
    )


@role_required("admin_pakln")
def generate_nd_kabag(request):
    """Generate Dokumen — Nota Dinas Kepala Bagian (konsep ND dari Plt.
    Kepala Bagian Kerja Sama Luar Negeri ke Kepala Biro PAKLN). Halaman
    berisi form input + pratinjau langsung (live preview) yang diperbarui
    lewat jQuery di sisi klien. Tombol "Unduh PDF" men-submit form ini
    (POST biasa) ke `download_nd_kabag_pdf`."""
    kode_terpilih = _kode_terpilih(request)
    return render(request, "pakln/generate_nd_kabag.html", {
        "kode_terpilih": kode_terpilih,
        "kode_terpilih_csv": ",".join(kode_terpilih),
        "prefill": _prefill_nd_dari_pengajuan(kode_terpilih),
        "pengaturan": PengaturanDokumen.get_current(),
        "default_tanggal_nd": timezone.now().date().isoformat(),
    })


@role_required("admin_pakln")
@require_POST
def download_nd_kabag_pdf(request):
    """Cetak Nota Dinas Kepala Bagian jadi PDF (WeasyPrint) dari data form
    Generate ND Kabag. Dikirim lewat submit form biasa (bukan AJAX) supaya
    browser langsung menerima file unduhan dari response ini."""
    jabatan_raw = request.POST.get("jabatan_penandatangan", "").strip()
    jabatan_baris1, jabatan_baris2 = _split_jabatan_dua_baris(jabatan_raw) if jabatan_raw else ("[jabatan]", "")

    context = {
        "nama": request.POST.get("nama", "").strip() or "[nama]",
        "negara_tujuan": request.POST.get("negara_tujuan", "").strip() or "[negara tujuan]",
        "nip": request.POST.get("nip", "").strip(),
        "pangkat_golongan": request.POST.get("pangkat_golongan", "").strip(),
        "jabatan": request.POST.get("jabatan", "").strip(),
        "unit_kerja": request.POST.get("unit_kerja", "").strip(),
        "maksud_perjalanan": request.POST.get("maksud_perjalanan", "").strip(),
        "sumber_pembiayaan": request.POST.get("sumber_pembiayaan", "").strip(),
        "tgl_berangkat": request.POST.get("tgl_berangkat", "").strip(),
        "tgl_kembali": request.POST.get("tgl_kembali", "").strip(),
        "jabatan_baris1": jabatan_baris1,
        "jabatan_baris2": jabatan_baris2,
        "nama_pejabat": request.POST.get("nama_pejabat", "").strip() or "[Nama Pejabat]",
        "tanggal_nota_dinas": _parse_tanggal_display(request.POST.get("tanggal_nd", "")) or _tanggal_indonesia(timezone.now().date()),
        "tampilkan_paraf": request.POST.get("tampilkan_paraf") == "1",
        "logo_data_uri": _logo_data_uri(),
    }
    html_string = render_to_string("pakln/pdf_template_nd_kabag.html", context)

    try:
        from weasyprint import HTML
        pdf_bytes = HTML(string=html_string).write_pdf()
    except ImportError:
        messages.error(request, "Gagal membuat PDF: pustaka WeasyPrint belum terpasang di server ini.")
        return redirect("pakln:generate_nd_kabag")
    except OSError:
        messages.error(
            request,
            "Gagal membuat PDF: WeasyPrint memerlukan pustaka native GTK/Pango yang belum "
            "terpasang di server ini (lihat dokumentasi instalasi WeasyPrint untuk Windows/Linux).",
        )
        return redirect("pakln:generate_nd_kabag")

    _simpan_log_generate(request, DokumenGenerateLog.Jenis.ND_KABAG, pdf_bytes, "Nota_Dinas_Kabag.pdf")

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="Nota_Dinas_Kabag.pdf"'
    return response


@role_required("admin_pakln")
def generate_nd_karo(request):
    """Generate Dokumen — Nota Dinas Kepala Biro (permohonan Persetujuan
    Izin Perjalanan ke Luar Negeri dari Kepala Biro PAKLN ke Sekretaris
    Jenderal), meniru struktur `generate_nd_kabag` — form input + live
    preview jQuery, tombol "Unduh PDF" men-submit ke
    `download_nd_karo_pdf`."""
    kode_terpilih = _kode_terpilih(request)
    pengaturan = PengaturanDokumen.get_current()
    return render(request, "pakln/generate_nd_karo.html", {
        "kode_terpilih": kode_terpilih,
        "kode_terpilih_csv": ",".join(kode_terpilih),
        "prefill": _prefill_nd_dari_pengajuan(kode_terpilih),
        "pengaturan": pengaturan,
        "default_tanggal_nd": timezone.now().date().isoformat(),
        "label_paraf_kabag": _label_kabag_paraf(pengaturan.jabatan_penandatangan_kabag),
    })


@role_required("admin_pakln")
@require_POST
def download_nd_karo_pdf(request):
    """Cetak Nota Dinas Kepala Biro jadi PDF (WeasyPrint) dari data form
    Generate ND Karo."""
    tgl_berangkat = request.POST.get("tgl_berangkat", "").strip()
    tgl_kembali = request.POST.get("tgl_kembali", "").strip()
    hari_kalender = _hitung_hari_kalender(tgl_berangkat, tgl_kembali)
    pengaturan = PengaturanDokumen.get_current()
    jabatan_raw = request.POST.get("jabatan_penandatangan", "").strip()
    jabatan_baris1, jabatan_baris2 = _split_jabatan_dua_baris(jabatan_raw) if jabatan_raw else ("[jabatan]", "")

    context = {
        "nama": request.POST.get("nama", "").strip() or "[nama]",
        "negara_tujuan": request.POST.get("negara_tujuan", "").strip() or "[negara tujuan]",
        "nip": request.POST.get("nip", "").strip() or "[nip]",
        "pangkat_golongan": request.POST.get("pangkat_golongan", "").strip(),
        "jabatan": request.POST.get("jabatan", "").strip() or "[jabatan]",
        "unit_kerja": request.POST.get("unit_kerja", "").strip() or "[nama unor]",
        "maksud_perjalanan": request.POST.get("maksud_perjalanan", "").strip() or "[keperluan]",
        "sumber_pembiayaan": request.POST.get("sumber_pembiayaan", "").strip() or "[sumber biaya]",
        "rentang_tanggal": _parse_rentang_tanggal_display(tgl_berangkat, tgl_kembali) or "[periode perjalanan]",
        "jumlah_hari_kerja": request.POST.get("jumlah_hari_kerja", "").strip() or "[h_kerja]",
        "jumlah_hari_kalender": hari_kalender if hari_kalender is not None else "[h_kalender]",
        "jabatan_baris1": jabatan_baris1,
        "jabatan_baris2": jabatan_baris2,
        "nama_pejabat": request.POST.get("nama_pejabat", "").strip() or "[Nama Pejabat]",
        "tanggal_nota_dinas": _parse_tanggal_display(request.POST.get("tanggal_nd", "")) or _tanggal_indonesia(timezone.now().date()),
        "label_paraf_kabag": _label_kabag_paraf(pengaturan.jabatan_penandatangan_kabag),
        "tampilkan_paraf": request.POST.get("tampilkan_paraf") == "1",
        "logo_data_uri": _logo_data_uri(),
    }
    html_string = render_to_string("pakln/pdf_template_nd_karo.html", context)

    try:
        from weasyprint import HTML
        pdf_bytes = HTML(string=html_string).write_pdf()
    except ImportError:
        messages.error(request, "Gagal membuat PDF: pustaka WeasyPrint belum terpasang di server ini.")
        return redirect("pakln:generate_nd_karo")
    except OSError:
        messages.error(
            request,
            "Gagal membuat PDF: WeasyPrint memerlukan pustaka native GTK/Pango yang belum "
            "terpasang di server ini (lihat dokumentasi instalasi WeasyPrint untuk Windows/Linux).",
        )
        return redirect("pakln:generate_nd_karo")

    _simpan_log_generate(request, DokumenGenerateLog.Jenis.ND_KARO, pdf_bytes, "Nota_Dinas_Karo.pdf")

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="Nota_Dinas_Karo.pdf"'
    return response


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Mengubah setting dokumen (pejabat penandatangan)", target_type="pengaturan", sukses_redirect=True)
def pengaturan_dokumen(request):
    """Menu "Setting" — Admin Biro PAKLN mengatur default "Jabatan Pejabat
    Penandatangan" & "Nama Pejabat" yang dipakai form Generate ND Kabag
    (lihat `_prefill_nd_dari_pengajuan` / `generate_nd_kabag`). Disimpan di
    DB (bukan localStorage) supaya nilainya juga tersedia saat PDF
    dirender di server, bukan cuma di satu browser."""
    pengaturan = PengaturanDokumen.get_current()
    if request.method == "POST":
        form = PengaturanDokumenForm(request.POST, instance=pengaturan)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.updated_oleh = request.user
            obj.save()
            messages.success(request, "Pengaturan dokumen berhasil disimpan.")
            return redirect("pakln:pengaturan_dokumen")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = PengaturanDokumenForm(instance=pengaturan)

    return render(request, "pakln/pengaturan.html", {"form": form, "pengaturan": pengaturan})


@role_required("admin_pakln")
def histori_generate(request):
    """Histori Generate Dokumen — riwayat seluruh PDF (ND Kabag/ND Karo)
    yang pernah berhasil digenerate Admin Biro PAKLN, dengan tautan unduh
    ulang. Daftarnya ditampilkan sebagai Data Table Server-Side (lihat
    `histori_generate_data`)."""
    return render(
        request, "pakln/histori_generate.html",
        {"histori_count": DokumenGenerateLog.objects.count()},
    )


# Kolom tabel "Histori Generate Dokumen" (index sesuai urutan kolom pada
# histori_generate.html) -> field untuk pengurutan (ORDER BY) di endpoint
# server-side DataTables. Kolom No. (posisi baris) dan Aksi sengaja tidak
# disertakan — tidak diurutkan di JS (orderable:false).
_HISTORI_GENERATE_ORDER_FIELDS = {
    "1": "created_at",
    "2": "jenis",
    "3": "jumlah_pengajuan",
}


@role_required("admin_pakln")
def histori_generate_data(request):
    """Endpoint JSON server-side untuk tabel "Histori Generate Dokumen"
    (protokol DataTables: draw/start/length/search/order pada GET),
    mengikuti pola `users_data` (Manajemen User)."""
    qs = DokumenGenerateLog.objects.select_related("dibuat_oleh")
    records_total = qs.count()

    search_value = request.GET.get("search[value]", "").strip()
    if search_value:
        qs = qs.filter(
            Q(jenis__icontains=search_value) | Q(dibuat_oleh__username__icontains=search_value)
        )
    records_filtered = qs.count()

    order_col = request.GET.get("order[0][column]")
    order_field = _HISTORI_GENERATE_ORDER_FIELDS.get(order_col, "-created_at")
    if request.GET.get("order[0][dir]") == "desc":
        order_field = f"-{order_field}"
    qs = qs.order_by(order_field, "-created_at")

    try:
        start = int(request.GET.get("start", 0))
        length = int(request.GET.get("length", 10))
    except ValueError:
        start, length = 0, 10
    page = qs[start:] if length == -1 else qs[start:start + length]

    data = []
    for idx, log in enumerate(page):
        aksi_html = format_html(
            '<a href="{}" class="button is-small">⬇ Unduh</a>', url_unduh(log.file),
        ) if log.file else mark_safe('<span class="cell-muted">Berkas tidak tersedia</span>')

        data.append([
            start + idx + 1,
            log.created_at.strftime("%d %b %Y %H:%M"),
            log.get_jenis_display(),
            log.jumlah_pengajuan,
            aksi_html,
        ])

    return JsonResponse({
        "draw": int(request.GET.get("draw", 1)),
        "recordsTotal": records_total,
        "recordsFiltered": records_filtered,
        "data": data,
    })


def _tab(request):
    return "nondinas" if request.GET.get("tab") == "nondinas" else "pdln"


@role_required("admin_pakln")
def dashboard(request):
    """Dasbor — tab PDLN / Non-Kedinasan. Menampilkan seluruh pengajuan
    yang sudah dikirim pegawai supaya Admin Biro PAKLN dapat memantau
    progres lebih awal; tindak lanjut hanya untuk status proses_pakln."""
    tab = _tab(request)
    qs = report.queryset_untuk(request.user).filter(jenis_perjalanan=tab)
    return render(request, "pakln/dashboard.html", {
        "summary": report.ringkasan(request.user, qs),
        "tab": tab,
    })


# Kolom tabel "Tabel Rincian Pengajuan" (index sesuai urutan kolom pada
# pakln/dashboard.html) -> field untuk pengurutan (ORDER BY) di endpoint
# server-side DataTables. Kolom Checkbox (0, statis), Jenis (statis),
# Tujuan (M2M), dan Action sengaja tidak disertakan — tidak diurutkan di
# JS (orderable:false).
_PAKLN_DASHBOARD_ORDER_FIELDS = {
    "1": "pegawai__profile__nama",
    "2": "unit_organisasi__name",
    "3": "tipe_pdln",
    "4": "kategori__nama_kategori",
    "6": "tgl_berangkat",
    "7": "tgl_kembali",
    "8": "tgl_masuk_pakln",
    "9": "status",
}


@role_required("admin_pakln")
def dashboard_data(request):
    """Endpoint JSON server-side untuk "Tabel Rincian Pengajuan" pada
    Dasbor Admin Biro PAKLN (protokol DataTables: draw/start/length/
    search/order pada GET), mengikuti pola `users_data` (Manajemen User)."""
    tab = _tab(request)
    qs = (
        report.queryset_untuk(request.user)
        .filter(jenis_perjalanan=tab)
        .select_related("pegawai__profile__unit_organisasi", "unit_organisasi", "kategori")
    )

    def baris(p):
        pegawai_html = format_html(
            "<strong>{}</strong><br><span class=\"cell-muted\">{}</span>",
            p.pegawai.profile.nama, p.pegawai.profile.nip,
        )
        unit = p.unit_organisasi or p.pegawai.profile.unit_organisasi

        if p.pembatalan_terbuka:
            aksi_html = format_html('<a href="{}" class="button is-small">Lihat</a>', reverse("pakln:preview", args=[p.kode]))
        elif p.status in (Pengajuan.Status.PROSES, Pengajuan.Status.BELUM):
            aksi_html = mark_safe('<span class="cell-muted">Menunggu Admin Unor</span>')
        elif p.status == Pengajuan.Status.PROSES_BPSDM:
            aksi_html = mark_safe('<span class="cell-muted">Menunggu Admin BPSDM</span>')
        elif p.status == Pengajuan.Status.PROSES_PAKLN and not p.preview_pakln_agree:
            aksi_html = format_html(
                '<a href="{}" class="button is-warning is-small">TL →</a>',
                reverse("pakln:preview", args=[p.kode]),
            )
        elif p.status == Pengajuan.Status.PROSES_PAKLN:
            aksi_html = format_html(
                '<a href="{}" class="button is-warning is-small">TL →</a>',
                reverse("pakln:upload_dokumen", args=[p.kode]),
            )
        else:
            aksi_html = format_html(
                '<a href="{}" class="button is-small">Lihat</a>',
                reverse("pakln:preview", args=[p.kode]),
            )

        # Checkbox seleksi batch (untuk Generate ND Kabag/Karo — format
        # dokumen Non-Kedinasan) — hanya bisa dicentang saat pengajuan
        # Non-Kedinasan sedang "Dalam Proses Biro PAKLN".
        if p.status == Pengajuan.Status.PROSES_PAKLN and not p.is_pdln:
            checkbox_html = format_html(
                '<input type="checkbox" class="pengajuan-select-checkbox" value="{}">', p.kode,
            )
        else:
            checkbox_html = format_html(
                '<input type="checkbox" class="pengajuan-select-checkbox" value="{}" disabled>', p.kode,
            )

        return [
            checkbox_html,
            pegawai_html,
            escape(unit.name if unit else "—"),
            escape(p.jenis_label),
            escape(p.kategori.nama_kategori) if p.kategori else "—",
            escape(p.tujuan_negara_display or "—"),
            p.tgl_berangkat.strftime("%d %b %Y") if p.tgl_berangkat else "—",
            p.tgl_kembali.strftime("%d %b %Y") if p.tgl_kembali else "—",
            p.tgl_masuk_pakln.strftime("%d %b %Y") if p.tgl_masuk_pakln else "—",
            status_html(p),
            aksi_html,
        ]

    return report.datatable(request, qs, _PAKLN_DASHBOARD_ORDER_FIELDS, baris, report.search_pengajuan)


@role_required("admin_pakln")
def kelola_user(request):
    """Manajemen User — Admin Biro PAKLN membuat AKUN LOKAL (Admin Biro PAKLN
    dan akun admin darurat), mendaftarkan pegawai lebih dulu lewat NIP (data
    e-HRM), atau menambah Pegawai secara manual selagi e-HRM belum berfungsi."""
    form = TambahUserForm()
    pra_form = PraDaftarForm()
    pegawai_form = TambahPegawaiForm()
    pratinjau = None
    aksi = request.POST.get("aksi", "tambah") if request.method == "POST" else ""

    if aksi == "tambah":
        form = TambahUserForm(request.POST)
        if form.is_valid():
            user = form.save(diberikan_oleh=request.user)
            record_activity(
                request, ActivityLog.Aktivitas.UBAH_MASTER,
                f"Menambah user lokal {user.username} ({user.get_role_display()})",
                target_type="user", target_id=user.pk,
            )
            messages.success(request, f"User {user.username} ({user.get_role_display()}) berhasil dibuat.")
            return redirect("pakln:kelola_user")
        messages.error(request, "Periksa kembali isian formulir.")
    elif aksi == "tambah_pegawai":
        pegawai_form = TambahPegawaiForm(request.POST)
        if pegawai_form.is_valid():
            user = pegawai_form.save(diberikan_oleh=request.user)
            record_activity(
                request, ActivityLog.Aktivitas.UBAH_MASTER,
                f"Menambah pegawai manual {user.profile.nama} ({user.profile.nip})",
                target_type="user", target_id=user.pk,
            )
            messages.success(request, f"Pegawai {user.profile.nama} ({user.profile.nip}) berhasil ditambahkan.")
            return redirect("pakln:kelola_user")
        messages.error(request, "Periksa kembali isian formulir Tambah Pegawai Manual.")
    elif aksi in ("pra_daftar_cek", "pra_daftar_simpan"):
        pra_form = PraDaftarForm(request.POST)
        if pra_form.is_valid():
            nip = pra_form.cleaned_data["nip"]
            try:
                data = ehrm.ambil_pegawai(nip)
            except ehrm.EhrmTidakTersedia:
                data = None
                messages.error(request, "e-HRM tidak dapat dihubungi. Coba lagi nanti.")
            else:
                if data is None:
                    messages.error(request, f"NIP {nip} tidak ditemukan di e-HRM.")
            if data is not None and aksi == "pra_daftar_simpan":
                user = buat_user_dari_ehrm(data)
                record_activity(
                    request, ActivityLog.Aktivitas.PRA_DAFTAR, f"Pra-daftar pegawai {data.nama} ({nip})",
                    target_type="user", target_id=user.pk,
                )
                messages.success(request, f"Pegawai {data.nama} terdaftar. Tambahkan peran admin bila perlu.")
                return redirect("pakln:edit_user", user_id=user.pk)
            pratinjau = data

    # Tab yang dibuka saat halaman dirender: tab form yang baru dikirim (agar
    # error/pratinjau langsung terlihat), selain itu "Daftar User".
    tab_aktif = {
        "tambah": "lokal",
        "tambah_pegawai": "pegawai",
        "pra_daftar_cek": "pra",
        "pra_daftar_simpan": "pra",
    }.get(aksi, "")

    return render(request, "pakln/users.html", {
        "form": form,
        "pra_form": pra_form,
        "pegawai_form": pegawai_form,
        "pratinjau": pratinjau,
        "tab_aktif": tab_aktif,
        "users_count": User.objects.count(),
        "role_choices": User.Role.choices,
    })


# Kolom tabel "Daftar User" (index sesuai urutan kolom pada users.html) ->
# field untuk pengurutan (ORDER BY) di endpoint server-side DataTables.
_USERS_DATA_ORDER_FIELDS = {
    "0": "username",
    "1": "profile__nama",
    "2": "role",
    "3": "profile__nip",
    "4": "no_hp",
    "5": "unit_organisasi__name",
    "6": "sumber_akun",
    "7": "is_active",
}


def _badge_peran(u):
    peran = sorted(u.peran_aktif_list, key=lambda p: URUTAN_PERAN.index(p.role))
    return format_html_join(
        " ", '<span class="badge-peran">{}</span>',
        ((User.Role(p.role).label + (f" ({p.unit_organisasi.alias})" if p.unit_organisasi_id else ""),)
         for p in peran),
    ) or "—"


@role_required("admin_pakln")
def users_data(request):
    """Endpoint JSON server-side untuk tabel "Daftar User" (protokol
    DataTables: draw/start/length/search/order pada GET). Filter tambahan:
    `?role=<role>` (via PeranUser) dan `?tanpa_hp=1` (AB-19)."""
    qs = User.objects.select_related("profile", "unit_organisasi", "profile__unit_organisasi").prefetch_related(
        Prefetch(
            "peran_list", queryset=PeranUser.objects.filter(is_active=True).select_related("unit_organisasi"),
            to_attr="peran_aktif_list",
        )
    )
    records_total = qs.count()

    role = request.GET.get("role", "")
    if role in User.Role.values:
        qs = qs.filter(peran_list__role=role, peran_list__is_active=True).distinct()
    if request.GET.get("tanpa_hp") == "1":
        qs = qs.filter(no_hp="")

    search_value = request.GET.get("search[value]", "").strip()
    if search_value:
        qs = qs.filter(
            Q(username__icontains=search_value)
            | Q(first_name__icontains=search_value)
            | Q(last_name__icontains=search_value)
            | Q(email__icontains=search_value)
            | Q(no_hp__icontains=search_value)
            | Q(profile__nama__icontains=search_value)
            | Q(profile__nip__icontains=search_value)
            | Q(unit_organisasi__name__icontains=search_value)
            | Q(profile__unit_organisasi__name__icontains=search_value)
        ).distinct()
    records_filtered = qs.count()

    order_col = request.GET.get("order[0][column]")
    order_field = _USERS_DATA_ORDER_FIELDS.get(order_col, "username")
    if request.GET.get("order[0][dir]") == "desc":
        order_field = f"-{order_field}"
    qs = qs.order_by(order_field, "username")

    try:
        start = int(request.GET.get("start", 0))
        length = int(request.GET.get("length", 10))
    except ValueError:
        start, length = 0, 10
    page = qs[start:] if length == -1 else qs[start:start + length]

    data = []
    for u in page:
        profile = getattr(u, "profile", None)
        nama = (profile.nama if profile else None) or u.get_full_name() or "—"
        nip = (profile.nip if profile else "") or "—"
        unit = (profile.unit_organisasi if profile else None) or u.unit_organisasi
        if u.is_active:
            status_html = mark_safe(
                '<span class="tag paspor-status is-selesai"><span class="dot"></span>Aktif</span>'
            )
        else:
            status_html = mark_safe(
                '<span class="tag paspor-status is-belum"><span class="dot"></span>Nonaktif</span>'
            )
        aksi_html = format_html(
            '<a href="{}" class="button is-small">✎ Edit</a>',
            reverse("pakln:edit_user", args=[u.pk]),
        )
        data.append([
            format_html("<strong>{}</strong>", u.username),
            format_html(
                '{}<br><span class="cell-muted">{}</span>', nama, u.email or "email belum diisi",
            ),
            _badge_peran(u),
            escape(nip),
            render_to_string("partials/_kontak_wa.html", {"no_hp": u.no_hp}),
            escape(unit.name if unit else "—"),
            format_html('{}<br><small class="cell-muted">{}</small>', u.get_sumber_akun_display(),
                        u.metode_login_display()),
            status_html,
            aksi_html,
        ])

    return JsonResponse({
        "draw": int(request.GET.get("draw", 1)),
        "recordsTotal": records_total,
        "recordsFiltered": records_filtered,
        "data": data,
    })


def _ringkas_perubahan(perubahan):
    return "; ".join(f"{f}: {lama or '—'} → {baru or '—'}" for f, (lama, baru) in perubahan.items())


def _sinkron_ehrm(request, user_obj, buka_kunci=()):
    """Sinkron ulang data user dari e-HRM (opsional membuka kunci field kontak
    lebih dulu — "Kembalikan ke data e-HRM")."""
    profile = getattr(user_obj, "profile", None)
    if profile is None:
        messages.error(request, "User ini tidak memiliki data kepegawaian e-HRM.")
        return
    try:
        data = ehrm.ambil_pegawai(profile.nip)
    except ehrm.EhrmTidakTersedia:
        record_activity(
            request, ActivityLog.Aktivitas.SINKRON_EHRM_GAGAL, f"Sinkron e-HRM {user_obj.username} gagal",
            status=ActivityLog.Status.GAGAL, target_type="user", target_id=user_obj.pk,
        )
        messages.error(request, "e-HRM tidak dapat dihubungi. Coba lagi nanti.")
        return
    if data is None:
        messages.error(request, f"NIP {profile.nip} tidak ditemukan di e-HRM.")
        return
    for field in buka_kunci:
        setattr(user_obj, f"{field}_dikunci", False)
    if buka_kunci:
        user_obj.save(update_fields=[f"{f}_dikunci" for f in buka_kunci])
        record_activity(
            request, ActivityLog.Aktivitas.BUKA_KUNCI_KONTAK,
            f"Kembalikan {', '.join(buka_kunci)} {user_obj.username} ke data e-HRM",
            target_type="user", target_id=user_obj.pk,
        )
    berubah = sinkron_profil(user_obj, data)
    record_activity(
        request, ActivityLog.Aktivitas.SINKRON_EHRM, f"Sinkron e-HRM {user_obj.username}",
        target_type="user", target_id=user_obj.pk, detail=", ".join(berubah),
    )
    if berubah:
        messages.success(request, f"Data {user_obj.username} disinkronkan dari e-HRM: {', '.join(berubah)}.")
    else:
        messages.success(request, f"Data {user_obj.username} sudah sesuai dengan e-HRM.")


@role_required("admin_pakln")
def edit_user(request, user_id):
    """Sunting user: data akun & kontak (AB-17/AB-18), peran (AB-09), dan
    sinkronisasi e-HRM. Tiap bagian dikirim sebagai `aksi` terpisah."""
    user_obj = get_object_or_404(User.objects.select_related("profile", "unit_organisasi"), pk=user_id)
    profile = getattr(user_obj, "profile", None)
    form = peran_form = None
    aksi = request.POST.get("aksi", "simpan") if request.method == "POST" else ""

    if aksi == "simpan":
        form = EditUserForm(request.POST, instance=user_obj)
        if form.is_valid():
            perubahan, kunci_dibuka = form.save()
            record_activity(
                request, ActivityLog.Aktivitas.UBAH_MASTER, f"Mengubah user {user_obj.username}",
                target_type="user", target_id=user_obj.pk,
            )
            if perubahan:
                record_activity(
                    request, ActivityLog.Aktivitas.UBAH_KONTAK, f"Mengubah kontak {user_obj.username}",
                    target_type="user", target_id=user_obj.pk, detail=_ringkas_perubahan(perubahan),
                )
            if kunci_dibuka:
                record_activity(
                    request, ActivityLog.Aktivitas.BUKA_KUNCI_KONTAK,
                    f"Membuka kunci {', '.join(kunci_dibuka)} {user_obj.username}",
                    target_type="user", target_id=user_obj.pk,
                )
            messages.success(request, f"User {user_obj.username} berhasil diperbarui.")
            return redirect("pakln:edit_user", user_id=user_obj.pk)
        messages.error(request, "Periksa kembali isian formulir.")
    elif aksi == "simpan_peran":
        peran_form = KelolaPeranForm(request.POST, instance=user_obj, oleh=request.user)
        if peran_form.is_valid():
            diberikan, dicabut = peran_form.save()
            for label in diberikan:
                record_activity(
                    request, ActivityLog.Aktivitas.PERAN_DIBERIKAN,
                    f"Memberikan peran {label} ke {user_obj.username}",
                    target_type="user", target_id=user_obj.pk,
                )
            for label in dicabut:
                record_activity(
                    request, ActivityLog.Aktivitas.PERAN_DICABUT,
                    f"Mencabut peran {label} dari {user_obj.username}",
                    target_type="user", target_id=user_obj.pk,
                )
            messages.success(request, "Peran diperbarui." if diberikan or dicabut else "Tidak ada perubahan peran.")
            return redirect("pakln:edit_user", user_id=user_obj.pk)
        messages.error(request, "Periksa kembali isian peran.")
    elif aksi == "sinkron_ehrm":
        _sinkron_ehrm(request, user_obj)
        return redirect("pakln:edit_user", user_id=user_obj.pk)
    elif aksi == "kembalikan_ehrm":
        field = request.POST.get("field", "")
        if field in ("email", "no_hp"):
            _sinkron_ehrm(request, user_obj, buka_kunci=[field])
        return redirect("pakln:edit_user", user_id=user_obj.pk)

    if form is None:
        nama = (profile.nama if profile else user_obj.get_full_name()) or user_obj.username
        initial = {
            "username": user_obj.username,
            "nama": nama,
            "is_active": user_obj.is_active,
            "unit_organisasi": (profile.unit_organisasi_id if profile else None) or user_obj.unit_organisasi_id,
            "unit_kerja": (profile.unit_kerja if profile else "") or user_obj.unit_kerja,
            "email": user_obj.email,
            "no_hp": user_obj.no_hp,
        }
        if profile:
            initial.update({
                "nip": profile.nip,
                "jabatan": profile.jabatan,
                "pangkat_golongan": profile.pangkat_golongan,
                "sisa_cuti_tahun_berjalan": profile.sisa_cuti_tahun_berjalan,
            })
        form = EditUserForm(instance=user_obj, initial=initial)
    if peran_form is None:
        peran_form = KelolaPeranForm(None, instance=user_obj, oleh=request.user)

    return render(request, "pakln/edit_user.html", {
        "form": form,
        "peran_form": peran_form,
        "user_obj": user_obj,
        "profile": profile,
    })


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Menambah template dokumen", target_type="template", sukses_redirect=True)
def kelola_template(request):
    """Manajemen Template — Admin Biro PAKLN mengunggah berkas template
    (PDF/DOCX) yang dapat diunduh Pegawai dan/atau Admin Unor, dengan
    penargetan opsional (peran, unit organisasi, kategori perjalanan)."""
    if request.method == "POST":
        form = DokumenTemplateForm(request.POST, request.FILES)
        if form.is_valid():
            template = form.save(commit=False)
            template.diunggah_oleh = request.user
            template.save()
            form.save_m2m()
            messages.success(request, f"Template '{template.nama}' berhasil disimpan.")
            return redirect("pakln:kelola_template")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = DokumenTemplateForm()

    return render(
        request, "pakln/templates.html",
        {"form": form, "template_count": DokumenTemplate.objects.count()},
    )


# Kolom tabel "Daftar Template" (index sesuai urutan kolom pada
# templates.html) -> field untuk pengurutan (ORDER BY) di endpoint
# server-side DataTables. Kolom Target/Unit Organisasi (M2M/kombinasi
# boolean) sengaja tidak disertakan — tidak diurutkan di JS (orderable:false).
_TEMPLATES_DATA_ORDER_FIELDS = {
    "0": "nama",
    "3": "kategori__nama_kategori",
    "4": "aktif",
}


@role_required("admin_pakln")
def templates_data(request):
    """Endpoint JSON server-side untuk tabel "Daftar Template" (protokol
    DataTables: draw/start/length/search/order pada GET), mengikuti pola
    `users_data` (Manajemen User)."""
    qs = DokumenTemplate.objects.select_related("kategori").prefetch_related("unit_organisasi")
    records_total = qs.count()

    search_value = request.GET.get("search[value]", "").strip()
    if search_value:
        qs = qs.filter(
            Q(nama__icontains=search_value)
            | Q(keterangan__icontains=search_value)
            | Q(kategori__nama_kategori__icontains=search_value)
            | Q(unit_organisasi__name__icontains=search_value)
        ).distinct()
    records_filtered = qs.count()

    order_col = request.GET.get("order[0][column]")
    order_field = _TEMPLATES_DATA_ORDER_FIELDS.get(order_col, "nama")
    if request.GET.get("order[0][dir]") == "desc":
        order_field = f"-{order_field}"
    qs = qs.order_by(order_field, "nama")

    try:
        start = int(request.GET.get("start", 0))
        length = int(request.GET.get("length", 10))
    except ValueError:
        start, length = 0, 10
    page = qs[start:] if length == -1 else qs[start:start + length]

    data = []
    for t in page:
        nama_html = format_html("<strong>{}</strong>", t.nama)
        if t.keterangan:
            nama_html = format_html("{}<br><span class=\"cell-muted\">{}</span>", nama_html, t.keterangan)

        target_parts = []
        if t.untuk_pegawai:
            target_parts.append('<span class="badge-auto">Pegawai</span>')
        if t.untuk_admin_unor:
            target_parts.append('<span class="badge-auto">Admin Unor</span>')
        target_html = mark_safe("".join(target_parts))

        units = list(t.unit_organisasi.all())
        if units:
            unit_html = mark_safe("".join(
                format_html('<span class="badge-auto">{}</span>', u.alias) for u in units
            ))
        else:
            unit_html = mark_safe('<span class="cell-muted">Semua unit</span>')

        kategori_html = escape(t.kategori.nama_kategori) if t.kategori else mark_safe(
            '<span class="cell-muted">Semua kategori</span>'
        )

        if t.aktif:
            status_html = mark_safe(
                '<span class="tag paspor-status is-selesai"><span class="dot"></span>Aktif</span>'
            )
            toggle_label = "🙈 Sembunyikan"
        else:
            status_html = mark_safe(
                '<span class="tag paspor-status is-belum"><span class="dot"></span>Disembunyikan</span>'
            )
            toggle_label = "👁 Tampilkan"

        aksi_html = format_html(
            '<div class="table-actions">'
            '<a href="{}" class="button is-small">⬇ Unduh</a>'
            '<a href="{}" class="button is-small">✎ Edit</a>'
            '<button type="button" class="button is-small" data-template-toggle="{}">{}</button>'
            '<button type="button" class="button is-small is-danger" data-template-hapus="{}">🗑 Hapus</button>'
            '</div>',
            url_unduh(t.file, t.nama),
            reverse("pakln:edit_template", args=[t.pk]),
            reverse("pakln:toggle_template", args=[t.pk]),
            toggle_label,
            reverse("pakln:hapus_template", args=[t.pk]),
        )
        data.append([nama_html, target_html, unit_html, kategori_html, status_html, aksi_html])

    return JsonResponse({
        "draw": int(request.GET.get("draw", 1)),
        "recordsTotal": records_total,
        "recordsFiltered": records_filtered,
        "data": data,
    })


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Mengubah template dokumen", target_type="template", target_kwarg="template_id", sukses_redirect=True)
def edit_template(request, template_id):
    """Sunting template yang sudah ada."""
    template = get_object_or_404(DokumenTemplate, pk=template_id)

    if request.method == "POST":
        form = DokumenTemplateForm(request.POST, request.FILES, instance=template)
        if form.is_valid():
            form.save()
            messages.success(request, f"Template '{template.nama}' berhasil diperbarui.")
            return redirect("pakln:kelola_template")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = DokumenTemplateForm(instance=template)

    return render(request, "pakln/edit_template.html", {"form": form, "template": template})


@role_required("admin_pakln")
@require_POST
@log_aktivitas("master.ubah", "Menampilkan/menyembunyikan template dokumen", target_type="template", target_kwarg="template_id")
def toggle_template(request, template_id):
    """Tampilkan/sembunyikan template (AJAX, dipanggil dari tabel Data
    Table Server-Side) tanpa membuka form edit."""
    template = get_object_or_404(DokumenTemplate, pk=template_id)
    template.aktif = not template.aktif
    template.save(update_fields=["aktif"])
    return JsonResponse({"ok": True, "aktif": template.aktif})


@role_required("admin_pakln")
@require_POST
@log_aktivitas("master.ubah", "Menghapus template dokumen", target_type="template", target_kwarg="template_id")
def hapus_template(request, template_id):
    """Hapus template beserta berkasnya (AJAX)."""
    template = get_object_or_404(DokumenTemplate, pk=template_id)
    template.file.delete(save=False)
    template.delete()
    return JsonResponse({"ok": True})


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Menambah negara", target_type="negara", sukses_redirect=True)
def kelola_negara(request):
    """Manajemen Negara — Admin Biro PAKLN mengelola daftar negara yang
    menjadi sumber pilihan pada dropdown "Tujuan Negara" di Formulir
    Pengajuan (hanya negara `is_active=True` yang ditawarkan ke pegawai)."""
    if request.method == "POST":
        form = NegaraForm(request.POST)
        if form.is_valid():
            negara = form.save()
            messages.success(request, f"Negara '{negara.nama_negara}' berhasil ditambahkan.")
            return redirect("pakln:kelola_negara")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = NegaraForm()

    return render(
        request, "pakln/negara.html", {"form": form, "negara_count": Negara.objects.count()},
    )


# Kolom tabel "Daftar Negara" (index sesuai urutan kolom pada negara.html)
# -> field untuk pengurutan (ORDER BY) di endpoint server-side DataTables.
_NEGARA_DATA_ORDER_FIELDS = {
    "0": "nama_negara",
    "1": "kode_negara",
    "2": "is_active",
}


@role_required("admin_pakln")
def negara_data(request):
    """Endpoint JSON server-side untuk tabel "Daftar Negara" (protokol
    DataTables: draw/start/length/search/order pada GET), mengikuti pola
    `users_data` (Manajemen User)."""
    qs = Negara.objects.all()
    records_total = qs.count()

    search_value = request.GET.get("search[value]", "").strip()
    if search_value:
        qs = qs.filter(
            Q(nama_negara__icontains=search_value) | Q(kode_negara__icontains=search_value)
        )
    records_filtered = qs.count()

    order_col = request.GET.get("order[0][column]")
    order_field = _NEGARA_DATA_ORDER_FIELDS.get(order_col, "nama_negara")
    if request.GET.get("order[0][dir]") == "desc":
        order_field = f"-{order_field}"
    qs = qs.order_by(order_field, "nama_negara")

    try:
        start = int(request.GET.get("start", 0))
        length = int(request.GET.get("length", 10))
    except ValueError:
        start, length = 0, 10
    page = qs[start:] if length == -1 else qs[start:start + length]

    data = []
    for n in page:
        if n.is_active:
            status_html = mark_safe(
                '<span class="tag paspor-status is-selesai"><span class="dot"></span>Aktif</span>'
            )
            toggle_label = "🙏 Nonaktifkan"
        else:
            status_html = mark_safe(
                '<span class="tag paspor-status is-belum"><span class="dot"></span>Nonaktif</span>'
            )
            toggle_label = "👁 Aktifkan"

        aksi_html = format_html(
            '<div class="table-actions">'
            '<a href="{}" class="button is-small">✎ Edit</a>'
            '<button type="button" class="button is-small" data-negara-toggle="{}">{}</button>'
            '<button type="button" class="button is-small is-danger" data-negara-hapus="{}">🗑 Hapus</button>'
            '</div>',
            reverse("pakln:edit_negara", args=[n.pk]),
            reverse("pakln:toggle_negara", args=[n.pk]),
            toggle_label,
            reverse("pakln:hapus_negara", args=[n.pk]),
        )
        data.append([
            format_html(
                "<strong>{}</strong>{}", n.nama_negara,
                format_html('<br><span class="badge-auto">Perlu Visa</span>') if n.perlu_visa else "",
            ),
            escape(n.kode_negara or "—"),
            status_html,
            aksi_html,
        ])

    return JsonResponse({
        "draw": int(request.GET.get("draw", 1)),
        "recordsTotal": records_total,
        "recordsFiltered": records_filtered,
        "data": data,
    })


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Mengubah negara", target_type="negara", target_kwarg="negara_id", sukses_redirect=True)
def edit_negara(request, negara_id):
    """Sunting negara yang sudah ada."""
    negara = get_object_or_404(Negara, pk=negara_id)

    if request.method == "POST":
        form = NegaraForm(request.POST, instance=negara)
        if form.is_valid():
            form.save()
            messages.success(request, f"Negara '{negara.nama_negara}' berhasil diperbarui.")
            return redirect("pakln:kelola_negara")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = NegaraForm(instance=negara)

    return render(request, "pakln/edit_negara.html", {"form": form, "negara": negara})


@role_required("admin_pakln")
@require_POST
@log_aktivitas("master.ubah", "Mengaktifkan/menonaktifkan negara", target_type="negara", target_kwarg="negara_id")
def toggle_negara(request, negara_id):
    """Aktifkan/nonaktifkan negara (AJAX, dipanggil dari tabel Data Table
    Server-Side) tanpa membuka form edit. Negara nonaktif tidak lagi
    ditawarkan pada Formulir Pengajuan, tapi pengajuan lama yang sudah
    memilihnya tidak terpengaruh."""
    negara = get_object_or_404(Negara, pk=negara_id)
    negara.is_active = not negara.is_active
    negara.save(update_fields=["is_active"])
    return JsonResponse({"ok": True, "is_active": negara.is_active})


@role_required("admin_pakln")
@require_POST
@log_aktivitas("master.ubah", "Menghapus negara", target_type="negara", target_kwarg="negara_id")
def hapus_negara(request, negara_id):
    """Hapus permanen data negara (AJAX). Ditolak jika negara ini masih
    dipakai pada satu atau lebih pengajuan (riwayat/jejak audit) — gunakan
    nonaktifkan untuk kasus itu."""
    negara = get_object_or_404(Negara, pk=negara_id)
    if negara.pengajuan_list.exists():
        return JsonResponse({
            "ok": False,
            "error": (
                f"Negara '{negara.nama_negara}' tidak dapat dihapus karena masih dipakai pada "
                f"pengajuan yang sudah ada. Nonaktifkan saja agar tidak lagi ditawarkan."
            ),
        }, status=400)
    negara.delete()
    return JsonResponse({"ok": True})


_HARI_ID = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]


def _tahun_kalender(request):
    try:
        return int(request.GET.get("tahun", ""))
    except ValueError:
        return timezone.localdate().year


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Menambah hari libur", target_type="hari_libur", sukses_redirect=True)
def kelola_kalender(request):
    """Setting Kalender — Admin Biro PAKLN mengelola tanggal merah (libur
    nasional & cuti bersama) yang dikecualikan dari perhitungan Jumlah Hari
    Kerja (lihat `paspor.kalender`). Sabtu & Minggu tidak perlu diinput.
    Satu input bisa berupa rentang: dibuat satu baris per tanggal, tanggal
    yang sudah ada dilewati."""
    tahun = _tahun_kalender(request)

    if request.method == "POST":
        form = TambahHariLiburForm(request.POST)
        if form.is_valid():
            tanggal_list = form.daftar_tanggal()
            sudah_ada = set(
                HariLibur.objects.filter(tanggal__in=tanggal_list).values_list("tanggal", flat=True)
            )
            baru = [d for d in tanggal_list if d not in sudah_ada]
            with transaction.atomic():
                HariLibur.objects.bulk_create([
                    HariLibur(
                        tanggal=d,
                        keterangan=form.cleaned_data["keterangan"],
                        jenis=form.cleaned_data["jenis"],
                        dibuat_oleh=request.user,
                    )
                    for d in baru
                ])

            pesan = f"{len(baru)} tanggal libur ditambahkan."
            if sudah_ada:
                pesan += " {} dilewati karena sudah ada ({}).".format(
                    len(sudah_ada), ", ".join(f"{d:%d-%m-%Y}" for d in sorted(sudah_ada)),
                )
            messages.success(request, pesan)
            akhir_pekan = [d for d in baru if d.weekday() in AKHIR_PEKAN]
            if akhir_pekan:
                messages.info(
                    request,
                    "Tanggal {} jatuh pada akhir pekan sehingga tidak mengubah perhitungan hari kerja.".format(
                        ", ".join(f"{d:%d-%m-%Y}" for d in akhir_pekan)
                    ),
                )
            tahun_redirect = form.cleaned_data["tanggal"].year
            return redirect(f"{reverse('pakln:kelola_kalender')}?tahun={tahun_redirect}")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = TambahHariLiburForm()

    tahun_sekarang = timezone.localdate().year
    tahun_options = sorted(
        {d.year for d in HariLibur.objects.dates("tanggal", "year")}
        | {tahun_sekarang, tahun_sekarang + 1, tahun}
    )
    draft_terdampak = Pengajuan.objects.filter(
        Q(tgl_berangkat__year=tahun) | Q(tgl_kembali__year=tahun),
        status=Pengajuan.Status.BELUM,
    ).count()

    return render(request, "pakln/kalender.html", {
        "form": form,
        "impor_form": ImporHariLiburForm(),
        "tahun": tahun,
        "tahun_options": tahun_options,
        "libur_count": HariLibur.objects.filter(tanggal__year=tahun).count(),
        "draft_terdampak": draft_terdampak,
    })


# Kolom tabel "Daftar Hari Libur" (index sesuai urutan kolom pada
# kalender.html) -> field untuk pengurutan di endpoint server-side DataTables.
_KALENDER_DATA_ORDER_FIELDS = {
    "0": "tanggal",
    "2": "keterangan",
    "3": "jenis",
    "4": "is_active",
}


@role_required("admin_pakln")
def kalender_data(request):
    """Endpoint JSON server-side untuk tabel "Daftar Hari Libur" (protokol
    DataTables), difilter per tahun (`?tahun=`), mengikuti pola
    `negara_data`."""
    qs = HariLibur.objects.filter(tanggal__year=_tahun_kalender(request))
    records_total = qs.count()

    search_value = request.GET.get("search[value]", "").strip()
    if search_value:
        qs = qs.filter(keterangan__icontains=search_value)
    records_filtered = qs.count()

    order_col = request.GET.get("order[0][column]")
    order_field = _KALENDER_DATA_ORDER_FIELDS.get(order_col, "tanggal")
    if request.GET.get("order[0][dir]") == "desc":
        order_field = f"-{order_field}"
    qs = qs.order_by(order_field, "tanggal")

    try:
        start = int(request.GET.get("start", 0))
        length = int(request.GET.get("length", 25))
    except ValueError:
        start, length = 0, 25
    page = qs[start:] if length == -1 else qs[start:start + length]

    data = []
    for h in page:
        if h.is_active:
            status_html = mark_safe(
                '<span class="tag paspor-status is-selesai"><span class="dot"></span>Aktif</span>'
            )
            toggle_label = "🙏 Nonaktifkan"
        else:
            status_html = mark_safe(
                '<span class="tag paspor-status is-belum"><span class="dot"></span>Nonaktif</span>'
            )
            toggle_label = "👁 Aktifkan"

        hari = _HARI_ID[h.tanggal.weekday()]
        if h.tanggal.weekday() in AKHIR_PEKAN:
            hari_html = format_html('{} <span class="helptext">(akhir pekan)</span>', hari)
        else:
            hari_html = escape(hari)

        aksi_html = format_html(
            '<div class="table-actions">'
            '<a href="{}" class="button is-small">✎ Edit</a>'
            '<button type="button" class="button is-small" data-libur-toggle="{}">{}</button>'
            '<button type="button" class="button is-small is-danger" data-libur-hapus="{}">🗑 Hapus</button>'
            '</div>',
            reverse("pakln:edit_hari_libur", args=[h.pk]),
            reverse("pakln:toggle_hari_libur", args=[h.pk]),
            toggle_label,
            reverse("pakln:hapus_hari_libur", args=[h.pk]),
        )
        data.append([
            format_html("<strong>{}</strong>", _tanggal_indonesia(h.tanggal)),
            hari_html,
            escape(h.keterangan),
            escape(h.get_jenis_display()),
            status_html,
            aksi_html,
        ])

    return JsonResponse({
        "draw": int(request.GET.get("draw", 1)),
        "recordsTotal": records_total,
        "recordsFiltered": records_filtered,
        "data": data,
    })


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Mengubah hari libur", target_type="hari_libur", target_kwarg="libur_id", sukses_redirect=True)
def edit_hari_libur(request, libur_id):
    """Sunting satu tanggal libur."""
    libur = get_object_or_404(HariLibur, pk=libur_id)

    if request.method == "POST":
        form = HariLiburForm(request.POST, instance=libur)
        if form.is_valid():
            form.save()
            messages.success(request, f"Hari libur {libur.tanggal:%d-%m-%Y} berhasil diperbarui.")
            return redirect(f"{reverse('pakln:kelola_kalender')}?tahun={libur.tanggal.year}")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = HariLiburForm(instance=libur)

    return render(request, "pakln/edit_hari_libur.html", {"form": form, "libur": libur})


@role_required("admin_pakln")
@require_POST
@log_aktivitas("master.ubah", "Mengaktifkan/menonaktifkan hari libur", target_type="hari_libur", target_kwarg="libur_id")
def toggle_hari_libur(request, libur_id):
    """Aktifkan/nonaktifkan tanggal libur (AJAX) — mis. ada revisi SKB —
    tanpa kehilangan datanya. Pengajuan yang sudah dikirim tidak
    terpengaruh (jumlah hari kerjanya snapshot)."""
    libur = get_object_or_404(HariLibur, pk=libur_id)
    libur.is_active = not libur.is_active
    libur.save(update_fields=["is_active", "updated_at"])
    return JsonResponse({"ok": True, "is_active": libur.is_active})


@role_required("admin_pakln")
@require_POST
@log_aktivitas("master.ubah", "Menghapus hari libur", target_type="hari_libur", target_kwarg="libur_id")
def hapus_hari_libur(request, libur_id):
    """Hapus permanen satu tanggal libur (AJAX)."""
    get_object_or_404(HariLibur, pk=libur_id).delete()
    return JsonResponse({"ok": True})


# Jumlah maksimal pesan kesalahan per baris yang ditampilkan setelah impor
# gagal — sisanya diringkas agar halaman tidak dibanjiri pesan.
_MAKS_PESAN_IMPOR = 10


@role_required("admin_pakln")
@require_POST
def impor_kalender(request):
    """Impor tanggal libur dari Excel/CSV (lihat `paspor.impor_libur`).
    Semua-atau-tidak-sama-sekali: bila ada satu baris salah, tidak ada
    yang disimpan dan seluruh kesalahan per baris ditampilkan."""
    form = ImporHariLiburForm(request.POST, request.FILES)
    if not form.is_valid():
        for errors in form.errors.values():
            for e in errors:
                messages.error(request, f"Impor gagal: {e}")
        return redirect("pakln:kelola_kalender")

    try:
        baris = baca_berkas(form.cleaned_data["berkas"])
    except ImporError as e:
        record_activity(
            request, ActivityLog.Aktivitas.UBAH_MASTER, "Impor hari libur",
            status=ActivityLog.Status.GAGAL, target_type="hari_libur", detail=f"{len(e.errors)} kesalahan pada berkas",
        )
        messages.error(request, "Impor gagal — tidak ada data yang disimpan. Perbaiki berkas lalu unggah ulang.")
        for pesan in e.errors[:_MAKS_PESAN_IMPOR]:
            messages.error(request, pesan)
        if len(e.errors) > _MAKS_PESAN_IMPOR:
            messages.error(request, f"… dan {len(e.errors) - _MAKS_PESAN_IMPOR} kesalahan lainnya.")
        return redirect("pakln:kelola_kalender")

    if not baris:
        messages.warning(request, "Berkas tidak berisi data tanggal libur.")
        return redirect("pakln:kelola_kalender")

    hasil = simpan(baris, timpa=form.cleaned_data["timpa"], user=request.user)
    record_activity(
        request, ActivityLog.Aktivitas.UBAH_MASTER,
        f"Impor hari libur: {hasil['dibuat']} ditambahkan, {hasil['diperbarui']} diperbarui",
        target_type="hari_libur",
    )
    messages.success(
        request,
        f"Impor selesai: {hasil['dibuat']} ditambahkan, {hasil['diperbarui']} diperbarui, "
        f"{hasil['dilewati']} dilewati (sudah ada).",
    )
    # Tampilkan tahun yang paling banyak diimpor.
    tahun_list = [b.tanggal.year for b in baris]
    tahun = max(set(tahun_list), key=tahun_list.count)
    return redirect(f"{reverse('pakln:kelola_kalender')}?tahun={tahun}")


@role_required("admin_pakln")
def template_kalender(request):
    """Unduh template Excel untuk impor Setting Kalender."""
    response = HttpResponse(
        buat_template_xlsx(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="template_hari_libur.xlsx"'
    return response


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Menambah sumber pembiayaan", target_type="sumber_pembiayaan", sukses_redirect=True)
def kelola_sumber_pembiayaan(request):
    """Manajemen Sumber Pembiayaan — Admin Biro PAKLN mengelola daftar
    sumber pembiayaan yang menjadi pilihan pada dropdown "Sumber
    Pembiayaan" di Formulir Pengajuan (hanya `is_active=True` yang
    ditawarkan ke pegawai)."""
    if request.method == "POST":
        form = SumberPembiayaanForm(request.POST)
        if form.is_valid():
            sumber = form.save()
            messages.success(request, f"Sumber pembiayaan '{sumber.nama}' berhasil ditambahkan.")
            return redirect("pakln:kelola_sumber_pembiayaan")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = SumberPembiayaanForm()

    return render(
        request, "pakln/sumber_pembiayaan.html",
        {"form": form, "sumber_count": SumberPembiayaan.objects.count()},
    )


# Kolom tabel "Daftar Sumber Pembiayaan" (index sesuai urutan kolom pada
# sumber_pembiayaan.html) -> field untuk pengurutan (ORDER BY) di endpoint
# server-side DataTables.
_SUMBER_PEMBIAYAAN_DATA_ORDER_FIELDS = {
    "0": "nama",
    "1": "tipe_perjalanan",
    "2": "keterangan",
    "3": "is_active",
}


@role_required("admin_pakln")
def sumber_pembiayaan_data(request):
    """Endpoint JSON server-side untuk tabel "Daftar Sumber Pembiayaan"
    (protokol DataTables: draw/start/length/search/order pada GET),
    mengikuti pola `users_data` (Manajemen User)."""
    qs = SumberPembiayaan.objects.all()
    records_total = qs.count()

    search_value = request.GET.get("search[value]", "").strip()
    if search_value:
        qs = qs.filter(
            Q(nama__icontains=search_value)
            | Q(tipe_perjalanan__icontains=search_value)
            | Q(keterangan__icontains=search_value)
        )
    records_filtered = qs.count()

    order_col = request.GET.get("order[0][column]")
    order_field = _SUMBER_PEMBIAYAAN_DATA_ORDER_FIELDS.get(order_col, "nama")
    if request.GET.get("order[0][dir]") == "desc":
        order_field = f"-{order_field}"
    qs = qs.order_by(order_field, "nama")

    try:
        start = int(request.GET.get("start", 0))
        length = int(request.GET.get("length", 10))
    except ValueError:
        start, length = 0, 10
    page = qs[start:] if length == -1 else qs[start:start + length]

    data = []
    for s in page:
        if s.is_active:
            status_html = mark_safe(
                '<span class="tag paspor-status is-selesai"><span class="dot"></span>Aktif</span>'
            )
            toggle_label = "🙏 Nonaktifkan"
        else:
            status_html = mark_safe(
                '<span class="tag paspor-status is-belum"><span class="dot"></span>Nonaktif</span>'
            )
            toggle_label = "👁 Aktifkan"

        aksi_html = format_html(
            '<div class="table-actions">'
            '<a href="{}" class="button is-small">✎ Edit</a>'
            '<button type="button" class="button is-small" data-sumber-toggle="{}">{}</button>'
            '<button type="button" class="button is-small is-danger" data-sumber-hapus="{}">🗑 Hapus</button>'
            '</div>',
            reverse("pakln:edit_sumber_pembiayaan", args=[s.pk]),
            reverse("pakln:toggle_sumber_pembiayaan", args=[s.pk]),
            toggle_label,
            reverse("pakln:hapus_sumber_pembiayaan", args=[s.pk]),
        )
        data.append([
            format_html("<strong>{}</strong>", s.nama),
            s.get_tipe_perjalanan_display(),
            escape(s.keterangan or "—"),
            status_html,
            aksi_html,
        ])

    return JsonResponse({
        "draw": int(request.GET.get("draw", 1)),
        "recordsTotal": records_total,
        "recordsFiltered": records_filtered,
        "data": data,
    })


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Mengubah sumber pembiayaan", target_type="sumber_pembiayaan", target_kwarg="sumber_id", sukses_redirect=True)
def edit_sumber_pembiayaan(request, sumber_id):
    """Sunting sumber pembiayaan yang sudah ada."""
    sumber = get_object_or_404(SumberPembiayaan, pk=sumber_id)

    if request.method == "POST":
        form = SumberPembiayaanForm(request.POST, instance=sumber)
        if form.is_valid():
            form.save()
            messages.success(request, f"Sumber pembiayaan '{sumber.nama}' berhasil diperbarui.")
            return redirect("pakln:kelola_sumber_pembiayaan")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = SumberPembiayaanForm(instance=sumber)

    return render(request, "pakln/edit_sumber_pembiayaan.html", {"form": form, "sumber": sumber})


@role_required("admin_pakln")
@require_POST
@log_aktivitas("master.ubah", "Mengaktifkan/menonaktifkan sumber pembiayaan", target_type="sumber_pembiayaan", target_kwarg="sumber_id")
def toggle_sumber_pembiayaan(request, sumber_id):
    """Aktifkan/nonaktifkan sumber pembiayaan (AJAX, dipanggil dari tabel
    Data Table Server-Side) tanpa membuka form edit. Sumber nonaktif tidak
    lagi ditawarkan pada Formulir Pengajuan, tapi pengajuan lama yang
    sudah memilihnya tidak terpengaruh."""
    sumber = get_object_or_404(SumberPembiayaan, pk=sumber_id)
    sumber.is_active = not sumber.is_active
    sumber.save(update_fields=["is_active"])
    return JsonResponse({"ok": True, "is_active": sumber.is_active})


@role_required("admin_pakln")
@require_POST
@log_aktivitas("master.ubah", "Menghapus sumber pembiayaan", target_type="sumber_pembiayaan", target_kwarg="sumber_id")
def hapus_sumber_pembiayaan(request, sumber_id):
    """Hapus permanen data sumber pembiayaan (AJAX). Ditolak jika masih
    dipakai pada satu atau lebih pengajuan (riwayat/jejak audit) — gunakan
    nonaktifkan untuk kasus itu."""
    sumber = get_object_or_404(SumberPembiayaan, pk=sumber_id)
    if sumber.pengajuan_list.exists():
        return JsonResponse({
            "ok": False,
            "error": (
                f"Sumber pembiayaan '{sumber.nama}' tidak dapat dihapus karena masih dipakai pada "
                f"pengajuan yang sudah ada. Nonaktifkan saja agar tidak lagi ditawarkan."
            ),
        }, status=400)
    sumber.delete()
    return JsonResponse({"ok": True})


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Menambah kategori perjalanan", target_type="kategori", sukses_redirect=True)
def kelola_kategori(request):
    """Manajemen Kategori Perjalanan — Admin Biro PAKLN mengelola daftar
    kategori yang menjadi pilihan pada dropdown "Kategori Perjalanan" di
    Formulir Pengajuan (hanya `is_active=True` yang ditawarkan ke pegawai).
    Daftarnya ditampilkan sebagai Data Table Server-Side (lihat
    `kategori_data`)."""
    if request.method == "POST":
        form = KategoriPerjalananForm(request.POST)
        if form.is_valid():
            kategori = form.save()
            messages.success(request, f"Kategori '{kategori.nama_kategori}' berhasil ditambahkan.")
            return redirect("pakln:kelola_kategori")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = KategoriPerjalananForm()

    return render(
        request, "pakln/kategori.html",
        {"form": form, "kategori_count": KategoriPerjalanan.objects.count()},
    )


# Kolom tabel "Daftar Kategori Perjalanan" (index sesuai urutan kolom pada
# kategori.html) -> field untuk pengurutan (ORDER BY) di endpoint
# server-side DataTables.
_KATEGORI_DATA_ORDER_FIELDS = {
    "0": "nama_kategori",
    "1": "jenis_perjalanan",
    "2": "is_active",
}


@role_required("admin_pakln")
def kategori_data(request):
    """Endpoint JSON server-side untuk tabel "Daftar Kategori Perjalanan"
    (protokol DataTables: draw/start/length/search/order pada GET) —
    dipanggil oleh field dropdown Kategori Perjalanan pada Formulir
    Pengajuan secara tidak langsung (lewat `KategoriPerjalanan.objects
    .filter(is_active=True)` di form), dan langsung oleh tabel admin ini."""
    qs = KategoriPerjalanan.objects.all()
    records_total = qs.count()

    search_value = request.GET.get("search[value]", "").strip()
    if search_value:
        qs = qs.filter(
            Q(nama_kategori__icontains=search_value) | Q(jenis_perjalanan__icontains=search_value)
        )
    records_filtered = qs.count()

    order_col = request.GET.get("order[0][column]")
    order_field = _KATEGORI_DATA_ORDER_FIELDS.get(order_col, "nama_kategori")
    if request.GET.get("order[0][dir]") == "desc":
        order_field = f"-{order_field}"
    qs = qs.order_by(order_field, "nama_kategori")

    try:
        start = int(request.GET.get("start", 0))
        length = int(request.GET.get("length", 10))
    except ValueError:
        start, length = 0, 10
    page = qs[start:] if length == -1 else qs[start:start + length]

    data = []
    for k in page:
        if k.is_active:
            status_html = mark_safe(
                '<span class="tag paspor-status is-selesai"><span class="dot"></span>Aktif</span>'
            )
            toggle_label = "🙏 Nonaktifkan"
        else:
            status_html = mark_safe(
                '<span class="tag paspor-status is-belum"><span class="dot"></span>Nonaktif</span>'
            )
            toggle_label = "👁 Aktifkan"

        aksi_html = format_html(
            '<div class="table-actions">'
            '<a href="{}" class="button is-small">✎ Edit</a>'
            '<button type="button" class="button is-small" data-kategori-toggle="{}">{}</button>'
            '<button type="button" class="button is-small is-danger" data-kategori-hapus="{}">🗑 Hapus</button>'
            '</div>',
            reverse("pakln:edit_kategori", args=[k.pk]),
            reverse("pakln:toggle_kategori", args=[k.pk]),
            toggle_label,
            reverse("pakln:hapus_kategori", args=[k.pk]),
        )
        data.append([
            format_html("<strong>{}</strong>", k.nama_kategori),
            k.get_jenis_perjalanan_display(),
            status_html,
            aksi_html,
        ])

    return JsonResponse({
        "draw": int(request.GET.get("draw", 1)),
        "recordsTotal": records_total,
        "recordsFiltered": records_filtered,
        "data": data,
    })


@role_required("admin_pakln")
@log_aktivitas("master.ubah", "Mengubah kategori perjalanan", target_type="kategori", target_kwarg="kategori_id", sukses_redirect=True)
def edit_kategori(request, kategori_id):
    """Sunting kategori perjalanan yang sudah ada."""
    kategori = get_object_or_404(KategoriPerjalanan, pk=kategori_id)

    if request.method == "POST":
        form = KategoriPerjalananForm(request.POST, instance=kategori)
        if form.is_valid():
            form.save()
            messages.success(request, f"Kategori '{kategori.nama_kategori}' berhasil diperbarui.")
            return redirect("pakln:kelola_kategori")
        messages.error(request, "Periksa kembali isian formulir.")
    else:
        form = KategoriPerjalananForm(instance=kategori)

    return render(request, "pakln/edit_kategori.html", {"form": form, "kategori": kategori})


@role_required("admin_pakln")
@require_POST
@log_aktivitas("master.ubah", "Mengaktifkan/menonaktifkan kategori perjalanan", target_type="kategori", target_kwarg="kategori_id")
def toggle_kategori(request, kategori_id):
    """Aktifkan/nonaktifkan kategori perjalanan (AJAX, dipanggil dari
    tabel Data Table Server-Side) tanpa membuka form edit."""
    kategori = get_object_or_404(KategoriPerjalanan, pk=kategori_id)
    kategori.is_active = not kategori.is_active
    kategori.save(update_fields=["is_active"])
    return JsonResponse({"ok": True, "is_active": kategori.is_active})


@role_required("admin_pakln")
@require_POST
@log_aktivitas("master.ubah", "Menghapus kategori perjalanan", target_type="kategori", target_kwarg="kategori_id")
def hapus_kategori(request, kategori_id):
    """Hapus permanen data kategori perjalanan (AJAX). Ditolak jika masih
    dipakai pada satu atau lebih pengajuan/template dokumen (riwayat/jejak
    audit serta penargetan template) — gunakan nonaktifkan untuk kasus itu."""
    kategori = get_object_or_404(KategoriPerjalanan, pk=kategori_id)
    if kategori.pengajuan_list.exists() or kategori.dokumen_template_list.exists():
        return JsonResponse({
            "ok": False,
            "error": (
                f"Kategori '{kategori.nama_kategori}' tidak dapat dihapus karena masih dipakai pada "
                f"pengajuan atau template dokumen yang sudah ada. Nonaktifkan saja agar tidak lagi ditawarkan."
            ),
        }, status=400)
    kategori.delete()
    return JsonResponse({"ok": True})


@role_required("admin_pakln")
def preview(request, kode):
    """Pratinjau pengajuan (read-only) — dapat dibuka sejak diteruskan ke
    Biro PAKLN; tindak lanjut hanya saat status proses_pakln."""
    pengajuan = get_object_or_404(report.queryset_untuk(request.user), kode=kode)
    if request.method == "POST":
        tolak_pengajuan_sendiri(request, pengajuan)  # AB-12

    if request.method == "POST":
        pesan = alur.alasan_dibekukan(pengajuan)
        if pesan:
            messages.error(request, pesan)
            return redirect("pakln:preview", kode=kode)

    if request.method == "POST" and "lanjutkan" in request.POST and pengajuan.status == Pengajuan.Status.PROSES_PAKLN:
        pengajuan.preview_pakln_agree = True
        pengajuan.save(update_fields=["preview_pakln_agree"])
        return redirect("pakln:upload_dokumen", kode=pengajuan.kode)

    tujuan_kembali = "Admin BPSDM" if pengajuan.is_tipe2 else "Admin Unor"
    if request.method == "POST" and "kembalikan" in request.POST:
        catatan = request.POST.get("catatan", "").strip()
        if not catatan:
            messages.error(request, f"Isi catatan perbaikan untuk {tujuan_kembali} sebelum mengembalikan pengajuan.")
        elif pengajuan.status != Pengajuan.Status.PROSES_PAKLN:
            messages.error(request, "Pengajuan yang sudah selesai tidak dapat dikembalikan.")
        else:
            with transaction.atomic():
                p = alur.kunci(pengajuan)
                if p.status != Pengajuan.Status.PROSES_PAKLN or alur.alasan_dibekukan(p):
                    messages.error(request, "Pengajuan sudah diproses pihak lain atau sedang dibekukan.")
                    return redirect("pakln:preview", kode=kode)
                status_dari = p.status
                # Pengembalian selalu ke tahap tepat sebelumnya (BPSDM untuk Tipe 2).
                p.status = alur.tahap_sebelumnya(p)
                if p.status == Pengajuan.Status.PROSES_BPSDM:
                    p.preview_bpsdm_agree = False
                else:
                    p.preview_unor_agree = False
                p.preview_pakln_agree = False
                p.catatan_pakln = catatan
                p.save()
                riwayat.catat(p, RiwayatPengajuan.Aksi.DIKEMBALIKAN_PAKLN, request.user, status_dari, catatan=catatan)
                catat_riwayat(request, p, RiwayatPengajuan.Aksi.DIKEMBALIKAN_PAKLN)
            notify_reject_pakln_to_unor(p, catatan)
            messages.success(request, f"Pengajuan {p.kode} dikembalikan ke {tujuan_kembali} beserta catatan.")
            return redirect("pakln:dashboard")

    return render(request, "pakln/preview.html", {
        "pengajuan": pengajuan,
        "direktori": persyaratan.direktori(pengajuan, "pakln"),
        "tujuan_kembali": tujuan_kembali,
        "dibekukan": alur.alasan_dibekukan(pengajuan),
        "pembatalan_terbuka": pengajuan.pembatalan_terbuka,
        "alasan_menunggu_st": surat_tugas.alasan_menunggu_surat_tugas(pengajuan),
        **riwayat.konteks(pengajuan, request.user),
        "catatan_perbaikan": riwayat.catatan_perbaikan(pengajuan, RiwayatPengajuan.Aksi.DITERUSKAN_ULANG),
    })


@role_required("admin_pakln")
def upload_dokumen(request, kode):
    """Unggah Dokumen Administrasi Biro PAKLN sesuai registri per tipe
    (visa wajib bila negara tujuan memerlukan visa), lalu menyelesaikan
    proses (fungsi selesaikanProses pada mockup)."""
    pengajuan = get_object_or_404(Pengajuan, kode=kode)
    if request.method == "POST":
        tolak_pengajuan_sendiri(request, pengajuan)  # AB-12
    if not pengajuan.preview_pakln_agree:
        return redirect("pakln:preview", kode=kode)

    pendukung = None
    if not pengajuan.is_pdln:
        pendukung, _ = DokumenPaklnPendukung.objects.get_or_create(pengajuan=pengajuan)
    dapat_diubah = pengajuan.status == Pengajuan.Status.PROSES_PAKLN

    if request.method == "POST":
        if not dapat_diubah:
            messages.error(request, "Pengajuan tidak sedang diproses Biro PAKLN.")
            return redirect("pakln:upload_dokumen", kode=kode)
        if "selesaikan" in request.POST:
            hasil = _selesaikan(request, pengajuan)
            if hasil:
                return hasil
        elif "selesaikan_tanpa_sk_tubel" in request.POST:
            hasil = _selesaikan(request, pengajuan, tanpa_sk_tubel=True)
            if hasil:
                return hasil
        elif "kembalikan_surat_tugas" in request.POST:
            try:
                p = surat_tugas.kembalikan(pengajuan, request.user, request.POST.get("catatan", ""))
            except SuratTugasError as exc:
                messages.error(request, str(exc))
            else:
                catat_riwayat(request, p, RiwayatPengajuan.Aksi.SURAT_TUGAS_DIKEMBALIKAN)
                messages.success(request, f"Surat Tugas {p.kode} dikembalikan ke Admin Unor beserta catatan.")
                return redirect("pakln:upload_dokumen", kode=kode)
        elif "buka_kembali_bko" in request.POST:
            try:
                p = bko.buka_kembali(pengajuan, request.user, request.POST.get("catatan", ""))
            except bko.BkoError as exc:
                messages.error(request, str(exc))
            else:
                catat_riwayat(request, p, RiwayatPengajuan.Aksi.DIBUKA_ULANG_BKO)
                messages.success(request, f"Pemrosesan SK Tugas Belajar {p.kode} dibuka kembali untuk Admin BKO.")
                return redirect("pakln:upload_dokumen", kode=kode)
        elif "hentikan" in request.POST:
            try:
                pembatalan.hentikan_oleh_pakln(pengajuan, request.user, request.POST.get("alasan", ""))
            except pembatalan.PembatalanError as exc:
                messages.error(request, str(exc))
            else:
                catat_riwayat(request, pengajuan, RiwayatPengajuan.Aksi.DIBATALKAN)
                messages.success(request, f"Pengajuan {pengajuan.kode} dihentikan (dibatalkan).")
                return redirect("pakln:dashboard")
        elif "pendukung_upload" in request.POST and pendukung:
            file_obj = request.FILES.get("file")
            if not file_obj:
                messages.error(request, "Pilih berkas dokumen pendukung terlebih dahulu.")
            elif (galat := periksa_pdf(request, file_obj)):
                messages.error(request, galat)
            else:
                pendukung.file = file_obj
                pendukung.uploaded_at = timezone.now()
                pendukung.save(update_fields=["file", "uploaded_at"])
                record_activity(
                    request, ActivityLog.Aktivitas.UNGGAH_DOKUMEN, f"Mengunggah dokumen pendukung — {pengajuan.kode}",
                    target_type="pengajuan", target_id=pengajuan.kode,
                )
                messages.success(request, "Dokumen pendukung berhasil diunggah.")
                return redirect("pakln:upload_dokumen", kode=kode)
        elif "pendukung_hapus" in request.POST and pendukung:
            pendukung.file.delete(save=False)
            pendukung.file = ""
            pendukung.uploaded_at = None
            pendukung.save(update_fields=["file", "uploaded_at"])
            record_activity(
                request, ActivityLog.Aktivitas.HAPUS_DOKUMEN, f"Menghapus dokumen pendukung — {pengajuan.kode}",
                target_type="pengajuan", target_id=pengajuan.kode,
            )
            messages.success(request, "Berkas dokumen pendukung dihapus.")
            return redirect("pakln:upload_dokumen", kode=kode)
        elif "toggle_pendukung" in request.POST and pendukung:
            kategori = request.POST.get("kategori")
            if kategori not in DokumenPaklnPendukung.KATEGORI_LABELS:
                messages.error(request, "Jenis dokumen pendukung tidak valid.")
            else:
                setattr(pendukung, kategori, not getattr(pendukung, kategori))
                pendukung.save(update_fields=[kategori])
                return redirect("pakln:upload_dokumen", kode=kode)
        else:
            # Unggah dokumen PAKLN menunggu Surat Tugas Pimpinan Unor dikirim (PDLN Tipe 2).
            with transaction.atomic():
                p = alur.kunci(pengajuan)
                terkunci = surat_tugas.alasan_menunggu_surat_tugas(p)
                if terkunci:
                    messages.error(request, terkunci)
                else:
                    hasil = tahap.proses_unggah(request, p, "pakln", "pakln:upload_dokumen")
                    if hasil:
                        return hasil

    alasan_menunggu_st = surat_tugas.alasan_menunggu_surat_tugas(pengajuan)
    surat_tugas_berkas = None
    if pengajuan.status_surat_tugas in (Pengajuan.StatusSuratTugas.DIKIRIM, Pengajuan.StatusSuratTugas.DIKEMBALIKAN):
        surat_tugas_berkas = pengajuan.dokumen_unor.filter(jenis="surat_tugas").first()
    context = {
        "pengajuan": pengajuan,
        **tahap.konteks_dokumen(pengajuan, "pakln"),
        "pendukung": pendukung,
        "pendukung_kategori": list(DokumenPaklnPendukung.KATEGORI_LABELS.items()),
        "dapat_diubah": dapat_diubah,
        "readonly": not dapat_diubah or bool(alasan_menunggu_st),
        "dibekukan": alur.alasan_dibekukan(pengajuan),
        "alasan_menunggu_st": alasan_menunggu_st,
        "surat_tugas_berkas": surat_tugas_berkas,
        "bisa_kembalikan_st": (
            dapat_diubah and pengajuan.status_surat_tugas == Pengajuan.StatusSuratTugas.DIKIRIM
            and not alur.alasan_dibekukan(pengajuan)
        ),
        "sk_tubel": pengajuan.dokumen_bko.first() if pengajuan.pakai_bko else None,
        "alasan_selesai_bko": bko.alasan_tidak_bisa_selesai(pengajuan),
        **riwayat.konteks(pengajuan, request.user),
    }
    return render(request, "pakln/upload.html", context)


def _cek_bko_selesai(p, tanpa_sk_tubel):
    """Pesan bila track Admin BKO (T2P) belum mengizinkan Selesai, atau ''."""
    if tanpa_sk_tubel:
        if not p.pakai_bko or p.status_bko != Pengajuan.StatusBko.DITUTUP:
            return "Lanjutkan tanpa SK Tugas Belajar hanya tersedia bila pemrosesan BKO ditutup."
        return ""
    return bko.alasan_tidak_bisa_selesai(p)


def _selesaikan(request, pengajuan, tanpa_sk_tubel=False):
    kurang = tahap.konteks_dokumen(pengajuan, "pakln")["dokumen_kurang"]
    if kurang:
        messages.error(request, "Lengkapi dokumen wajib sebelum menyelesaikan proses: " + ", ".join(kurang) + ".")
        return None
    pesan_bko = _cek_bko_selesai(pengajuan, tanpa_sk_tubel)
    if pesan_bko:
        messages.error(request, pesan_bko)
        return None
    pesan_st = surat_tugas.alasan_menunggu_surat_tugas(pengajuan)
    if pesan_st:
        messages.error(request, pesan_st)
        return None
    # Catatan "Lanjutkan tanpa SK Tubel" wajib — hanya terlihat Admin PAKLN.
    catatan = request.POST.get("catatan", "").strip() if tanpa_sk_tubel else ""
    if tanpa_sk_tubel and not catatan:
        messages.error(request, "Isi catatan untuk melanjutkan tanpa SK Tugas Belajar.")
        return None
    if not request.POST.get("agree"):
        messages.error(request, "Centang pernyataan kelengkapan dokumen terlebih dahulu.")
        return None

    hari_terpakai = 0
    with transaction.atomic():
        p = alur.kunci(pengajuan)
        pesan = alur.alasan_dibekukan(p)
        if p.status != Pengajuan.Status.PROSES_PAKLN or pesan:
            # Sudah diselesaikan/diproses pihak lain — hindari potong cuti dua kali.
            if pesan:
                messages.error(request, pesan)
            return redirect("pakln:dashboard")
        # Periksa ulang di dalam lock — Admin BKO bisa mengubah track bersamaan.
        pesan_bko = _cek_bko_selesai(p, tanpa_sk_tubel)
        if pesan_bko:
            messages.error(request, pesan_bko)
            return redirect("pakln:upload_dokumen", kode=p.kode)
        pesan_st = surat_tugas.alasan_menunggu_surat_tugas(p)
        if pesan_st:
            messages.error(request, pesan_st)
            return redirect("pakln:upload_dokumen", kode=p.kode)
        if not p.is_pdln:
            # Cuti hanya terpakai untuk perjalanan Non-Kedinasan; PDLN adalah
            # penugasan dinas. Hari kerja = snapshot saat pengajuan dikirim.
            profile = getattr(p.pegawai, "profile", None)
            hari_terpakai = p.jumlah_hari_kerja or 0
            if profile and hari_terpakai:
                profile.sisa_cuti_tahun_berjalan = max(profile.sisa_cuti_tahun_berjalan - hari_terpakai, 0)
                profile.save(update_fields=["sisa_cuti_tahun_berjalan"])
        status_dari = p.status
        p.status = Pengajuan.Status.SELESAI
        p.tgl_selesai = timezone.now().date()
        p.save()
        aksi = RiwayatPengajuan.Aksi.SELESAI_TANPA_SK_TUBEL if tanpa_sk_tubel else RiwayatPengajuan.Aksi.SELESAI
        riwayat.catat(p, aksi, request.user, status_dari, catatan=catatan)
        catat_riwayat(request, p, aksi)

    notify_complete_pkln(p)
    if p.is_pdln:
        messages.success(request, f"Pengajuan {p.kode} telah diselesaikan. Pegawai selanjutnya mengunggah Laporan PDLN.")
    else:
        messages.success(
            request,
            f"Pengajuan {p.kode} telah diselesaikan. Sisa cuti tahun berjalan pegawai berkurang {hari_terpakai} hari.",
        )
    return redirect("pakln:dashboard")


@role_required("admin_pakln")
def hapus_dokumen(request, kode, jenis):
    """Hapus salah satu dokumen administrasi Biro PAKLN yang sudah diunggah."""
    pengajuan = get_object_or_404(Pengajuan, kode=kode)
    tolak_pengajuan_sendiri(request, pengajuan)  # AB-12
    if pengajuan.status == Pengajuan.Status.PROSES_PAKLN:
        with transaction.atomic():
            p = alur.kunci(pengajuan)
            terkunci = surat_tugas.alasan_menunggu_surat_tugas(p)
            if terkunci:
                messages.error(request, terkunci)
            else:
                tahap.hapus(request, p, "pakln", jenis)
    return redirect("pakln:upload_dokumen", kode=pengajuan.kode)


# ---------------------------------------------------------------------------
# Pelaporan PDLN — verifikasi (BISNIS_PROSES_PDLN.MD §4.4)
# ---------------------------------------------------------------------------

def _qs_pelaporan(user):
    """PDLN berstatus Selesai (wajib lapor) yang terlihat oleh `user` — dasar halaman Pelaporan PDLN."""
    return report.queryset_untuk(user).filter(
        jenis_perjalanan=Pengajuan.JenisPerjalanan.PDLN, status=Pengajuan.Status.SELESAI,
    )


def _hitung_pelaporan(qs):
    """Angka 6 kartu ringkasan lewat agregasi database (satu query) — aturannya sama dengan
    `views_unor._konteks_pelaporan`: laporan draft dihitung "belum melapor"; "terlambat" hanya untuk
    yang belum melapor dan sudah lewat `report.BATAS_HARI_LAPORAN` hari sejak tanggal kembali."""
    batas = timezone.localdate() - timedelta(days=report.BATAS_HARI_LAPORAN)
    belum_lapor = Q(laporan_pdln__isnull=True) | Q(laporan_pdln__status=LaporanPdln.Status.DRAFT)
    hitung = qs.aggregate(
        selesai=Count("pk"),
        menunggu=Count("pk", filter=Q(laporan_pdln__status=LaporanPdln.Status.MENUNGGU)),
        dikembalikan=Count("pk", filter=Q(laporan_pdln__status=LaporanPdln.Status.DIKEMBALIKAN)),
        disetujui=Count("pk", filter=Q(laporan_pdln__status=LaporanPdln.Status.DISETUJUI)),
        terlambat=Count("pk", filter=belum_lapor & Q(tgl_kembali__lt=batas)),
    )
    hitung["belum"] = hitung["selesai"] - hitung["menunggu"] - hitung["dikembalikan"] - hitung["disetujui"]
    return hitung


@role_required("admin_pakln")
def pelaporan(request):
    """Pelaporan PDLN — verifikasi laporan. Baris tabel dimuat server-side lewat `pelaporan_data`;
    halaman ini hanya membawa angka kartu ringkasan (total keseluruhan, tidak ikut pencarian)."""
    return render(request, "bersama/pelaporan.html", {
        "hitung": _hitung_pelaporan(_qs_pelaporan(request.user)),
        "serverside_url": reverse("pakln:pelaporan_data"),
        "dapat_verifikasi": True,
        "preview_url": "pakln:preview",
    })


# Kolom tabel Pelaporan PDLN (index sesuai urutan kolom pada pelaporan.html) -> field ORDER BY.
# Kolom Negara (many-to-many), Status Pelaporan (turunan), dan Aksi tidak dapat diurutkan.
_PELAPORAN_ORDER_FIELDS = {
    "0": "pegawai__profile__nama",
    "1": "unit_organisasi__alias",
    "2": "kode",
    "4": "tgl_kembali",
    "6": "laporan_pdln__uploaded_at",
}


def _cari_pelaporan(nilai):
    return (
        Q(kode__icontains=nilai)
        | Q(pegawai__profile__nama__icontains=nilai)
        | Q(pegawai__profile__nip__icontains=nilai)
        | Q(unit_organisasi__alias__icontains=nilai)
        | Q(unit_organisasi__name__icontains=nilai)
        | Q(tujuan_negara__nama_negara__icontains=nilai)
    )


@role_required("admin_pakln")
def pelaporan_data(request):
    """Endpoint JSON server-side untuk tabel Pelaporan PDLN (protokol DataTables: draw/start/length/
    search/order pada GET), mengikuti pola `dashboard_data`. Isi baris mengikuti `_konteks_pelaporan`."""
    qs = (
        _qs_pelaporan(request.user)
        .select_related("pegawai__profile", "unit_organisasi", "laporan_pdln")
        .prefetch_related("tujuan_negara")
    )
    hari_ini = timezone.localdate()

    def baris(p):
        profil = getattr(p.pegawai, "profile", None)
        laporan = p.laporan
        if laporan is not None and laporan.status == LaporanPdln.Status.DRAFT:
            laporan = None   # draft belum dilaporkan: dihitung "belum melapor"
        status = laporan.status if laporan else "belum"
        terlambat = bool(laporan is None and p.tgl_kembali and (hari_ini - p.tgl_kembali).days > report.BATAS_HARI_LAPORAN)
        uraian = [] if laporan is None else [
            ("Tujuan Kegiatan", laporan.tujuan_kegiatan), ("Materi Kegiatan", laporan.materi_kegiatan),
            ("Tindak Lanjut", laporan.tindak_lanjut), ("Dampak Rekomendasi", laporan.dampak_rekomendasi),
        ]
        pegawai_html = format_html(
            '{}<br><span class="cell-muted">{}</span>',
            profil.nama if profil else "", profil.nip if profil else "",
        )
        kode_html = format_html(
            '<a href="{}">{}</a><br><span class="cell-muted">{}</span>',
            reverse("pakln:preview", kwargs={"kode": p.kode}), p.kode, p.jenis_label,
        )
        status_html_ = format_html(
            "{}{}",
            laporan.get_status_display() if laporan else "Belum melapor",
            mark_safe('<br><span class="text-danger is-strong">Terlambat</span>') if terlambat else "",
        )
        aksi_html = render_to_string("partials/_pelaporan_aksi.html", {
            "p": p, "laporan": laporan, "status": status, "uraian": uraian,
            "verifikasi_url": reverse("pakln:verifikasi_laporan", kwargs={"kode": p.kode}),
        }).strip()
        return [
            pegawai_html,
            p.unit_organisasi.alias if p.unit_organisasi else "—",
            kode_html,
            # `.all()` memakai hasil prefetch (tanpa query per baris), berbeda dengan `tujuan_negara_display`.
            ", ".join(n.nama_negara for n in p.tujuan_negara.all()),
            filter_tanggal(p.tgl_kembali, "d M Y") if p.tgl_kembali else "",
            status_html_,
            filter_tanggal(laporan.uploaded_at, "d M Y") if laporan and laporan.uploaded_at else "—",
            aksi_html,
        ]

    return report.datatable(
        request, qs, _PELAPORAN_ORDER_FIELDS, baris, _cari_pelaporan, default_order="-tgl_selesai",
    )


@role_required("admin_pakln")
@require_POST
def verifikasi_laporan(request, kode):
    pengajuan = get_object_or_404(Pengajuan, kode=kode, jenis_perjalanan=Pengajuan.JenisPerjalanan.PDLN)
    if request.method == "POST":
        tolak_pengajuan_sendiri(request, pengajuan)  # AB-12
    keputusan = request.POST.get("keputusan")
    # `catatan_pakln` = nama kolom pada modal "Request Perbaikan"; `catatan` dipertahankan agar kompatibel.
    catatan = (request.POST.get("catatan_pakln") or request.POST.get("catatan") or "").strip()
    if keputusan not in ("setujui", "kembalikan"):
        messages.error(request, "Keputusan tidak valid.")
        return redirect("pakln:pelaporan")
    if keputusan == "kembalikan" and not catatan:
        messages.error(request, "Catatan wajib diisi bila mengembalikan laporan.")
        return redirect("pakln:pelaporan")

    with transaction.atomic():
        p = alur.kunci(pengajuan)
        laporan = LaporanPdln.objects.select_for_update().filter(pengajuan=p).first()
        if laporan is None or laporan.status != LaporanPdln.Status.MENUNGGU:
            messages.error(request, "Laporan tidak sedang menunggu verifikasi.")
            return redirect("pakln:pelaporan")
        if alur.alasan_dibekukan(p):
            messages.error(request, alur.alasan_dibekukan(p))
            return redirect("pakln:pelaporan")
        laporan.diverifikasi_oleh = request.user
        if keputusan == "setujui":
            laporan.status = LaporanPdln.Status.DISETUJUI
            laporan.tgl_disetujui = timezone.now()
            laporan.catatan_pakln = ""
            aksi = RiwayatPengajuan.Aksi.LAPORAN_DISETUJUI
        else:
            laporan.status = LaporanPdln.Status.DIKEMBALIKAN
            laporan.catatan_pakln = catatan
            aksi = RiwayatPengajuan.Aksi.LAPORAN_DIKEMBALIKAN
        laporan.save()
        riwayat.catat(p, aksi, request.user, p.status, catatan=catatan)
        catat_riwayat(request, p, aksi)

    if keputusan == "setujui":
        notif.notify_laporan_disetujui(p)
        messages.success(request, f"Laporan PDLN {p.kode} disetujui — pengajuan tuntas.")
    else:
        notif.notify_laporan_dikembalikan(p, catatan)
        messages.success(request, f"Laporan PDLN {p.kode} dikembalikan ke pegawai.")
    return redirect("pakln:pelaporan")


# ---------------------------------------------------------------------------
# Pembatalan — jenjang akhir (BISNIS_PROSES_PDLN.MD §4.5)
# ---------------------------------------------------------------------------

@role_required("admin_pakln")
def daftar_pembatalan(request):
    semua = request.GET.get("tampil") == "semua"
    qs = PermohonanPembatalan.objects.select_related("pengajuan__pegawai__profile", "diajukan_oleh")
    if not semua:
        qs = qs.filter(status=PermohonanPembatalan.Status.MENUNGGU_PAKLN)
    return render(request, "bersama/pembatalan.html", {
        "daftar": qs.order_by("-created_at"),
        "semua": semua,
        "menunggu": PermohonanPembatalan.Status.MENUNGGU_PAKLN,
        "putuskan_url": "pakln:putuskan_pembatalan",
        "preview_url": "pakln:preview",
        "jumlah_menunggu": report.pembatalan_menunggu(request.user).count(),
    })


@role_required("admin_pakln")
@require_POST
def putuskan_pembatalan(request, pk):
    permohonan = get_object_or_404(PermohonanPembatalan, pk=pk)
    try:
        pembatalan.putuskan(
            permohonan, request.user, request.POST.get("keputusan") == "setuju", request.POST.get("catatan", ""),
        )
    except pembatalan.PembatalanError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Keputusan pembatalan {permohonan.pengajuan.kode} tersimpan.")
    return redirect("pakln:pembatalan")
