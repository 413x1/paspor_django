from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from logs.models import ActivityLog
from logs.utils import record_activity
from paspor.integrasi import ehrm

from . import checks, pembatas_login, sso, sso_pu
from .middleware import SESSION_KEY
from .models import User

PESAN_LOGIN_GAGAL = "Username atau password salah. Silakan coba lagi."
PESAN_TANPA_PASSWORD = "Akun ini belum memiliki password. Masuk dengan SSO, lalu atur password di menu Profil."


def sso_tersedia():
    """Tombol "Masuk dengan SSO" tampil bila SSO aktif, atau stub saat DEBUG."""
    return settings.SSO_ENABLED or settings.DEBUG


def konteks_login(error=None):
    """Konteks `registration/login.html`. Popup hanya untuk SSO PU, bukan stub."""
    return {"error": error, "sso_tersedia": sso_tersedia(), "sso_popup": settings.SSO_ENABLED}


def login_view(request):
    """Halaman login tunggal untuk seluruh role. Setelah berhasil login,
    pengguna diarahkan otomatis ke beranda/dasbor sesuai peran aktif oleh
    `role_redirect`."""
    if request.user.is_authenticated:
        return redirect("home")

    error = None
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        user = authenticate(request, username=username, password=password)
        if user is not None and user.is_active:
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
            return redirect("home")
        error = PESAN_LOGIN_GAGAL
        # AB-04: akun tanpa password (SSO saja) diarahkan ke SSO.
        akun = User.objects.filter(username__iexact=username).first() if username else None
        if akun is not None and akun.is_active and not akun.has_usable_password():
            error = PESAN_TANPA_PASSWORD
        # Kegagalan ini (dihitung signal user_login_failed) bisa jadi yang ke-5:
        # langsung beri tahu bahwa IP kini diblokir sementara.
        sisa = pembatas_login.sisa_blokir(request, username)
        if sisa:
            error = pembatas_login.pesan_blokir(sisa)
            return render(request, "registration/login.html", konteks_login(error), status=429)

    return render(request, "registration/login.html", konteks_login(error))


def logout_view(request):
    """Akhiri sesi aplikasi. Sesi yang masuk lewat SSO PU juga perlu keluar dari SSO:
    - lewat popup (base.html): popup logout SSO mengirim "LogoutSSO", lalu form ini dikirim
      dengan `sso_selesai=1` sehingga cukup kembali ke halaman login;
    - tanpa JavaScript atau popup diblokir: setelah sesi lokal berakhir, jendela ini dialihkan ke
      halaman logout SSO, yang lalu kembali ke SSO_POST_LOGOUT_REDIRECT_URI."""
    data_sso = sso_pu.logout_sso(request)  # dibaca sebelum logout() mengosongkan sesi
    logout(request)
    if data_sso and request.POST.get("sso_selesai") != "1":
        return redirect(data_sso["url"])
    return redirect("login")


def _akhiri_login_sso(request, popup, berhasil):
    """Tujuan akhir login SSO. Di popup: halaman kecil yang memberi tahu halaman login lalu menutup
    diri; halaman login itulah yang berpindah ke dasbor (atau menampilkan pesan gagal)."""
    if not popup:
        return redirect("home" if berhasil else "login")
    respons = render(request, "registration/sso_popup_selesai.html", {"berhasil": berhasil})
    # COOP yang berbeda dari halaman SSO memutus popup dari pembukanya, sehingga browser dapat
    # menolak window.close(). Halaman ini tidak memuat data apa pun.
    respons["Cross-Origin-Opener-Policy"] = "unsafe-none"
    return respons


def sso_login(request):
    """`/login/sso/` — mengarahkan ke halaman login SSO PU (`accounts.sso_pu`), atau stub
    pilih-NIP saat `DEBUG=True` dan `SSO_ENABLED=False`. `?popup=1` = dibuka di popup."""
    if settings.SSO_ENABLED:
        popup = request.GET.get("popup") == "1"
        if request.user.is_authenticated:
            return _akhiri_login_sso(request, popup, berhasil=True)
        if any(not getattr(settings, nama, "") for nama in checks.WAJIB):
            messages.error(request, "Login SSO belum dikonfigurasi. Silakan masuk dengan username & password.")
            return _akhiri_login_sso(request, popup, berhasil=False)
        return redirect(sso_pu.mulai(request, popup=popup))
    if not settings.DEBUG:
        raise Http404
    return sso_stub(request)


def sso_callback(request):
    """`/auth/callback/sso` — `redirect_uri` yang didaftarkan di SSO PU. Kegagalan ditampilkan
    di halaman login dan dicatat di Log Sistem (tanpa token maupun isi respons SSO)."""
    if not settings.SSO_ENABLED:
        raise Http404
    popup = sso_pu.lewat_popup(request)  # dibaca sebelum selesaikan() menghapus state
    try:
        sso_pu.selesaikan(request)
    except sso.SsoGagal as exc:
        if not exc.dicatat:
            record_activity(
                request, ActivityLog.Aktivitas.LOGIN_GAGAL, f"Login SSO gagal: {exc}",
                status=ActivityLog.Status.GAGAL,
            )
        messages.error(request, str(exc))
        return _akhiri_login_sso(request, popup, berhasil=False)
    return _akhiri_login_sso(request, popup, berhasil=True)


def sso_logout_callback(request):
    """`/auth/callback/sso/logout` — `post_logout_redirect_uri` yang didaftarkan di SSO PU.
    Biasanya sesi PASPOR sudah diakhiri `logout_view`. Bila sesi SSO masih tersisa (mis. logout
    dilakukan langsung di SSO), sesi itu diakhiri di sini. Sesi login password tidak disentuh."""
    if request.session.get(sso_pu.SESI_LOGIN_SSO_PU):
        logout(request)
    return redirect("login")


def sso_stub(request):
    """Stub pengembangan: pilih NIP dari data stub e-HRM lalu jalankan alur
    `masuk_dari_sso` seolah penyedia SSO mengembalikan identitas tersebut."""
    if not settings.DEBUG or settings.SSO_ENABLED:
        raise Http404
    if request.method == "POST":
        nip = request.POST.get("nip", "").strip()
        try:
            sso.masuk_dari_sso(request, sub=f"stub-{nip}", nip=nip, klaim={})
        except sso.SsoGagal as exc:
            messages.error(request, str(exc))
            return redirect("sso_login")
        return redirect("home")
    return render(request, "registration/sso_stub.html", {"daftar_nip": ehrm.daftar_stub()})


@login_required
@require_POST
def ganti_peran(request):
    """Ganti peran aktif user ber-role ganda (AB-10) tanpa login ulang."""
    user = request.user
    peran = request.POST.get("peran", "")
    if not user.punya_peran(peran):
        messages.error(request, "Peran tidak tersedia untuk akun Anda.")
        return redirect("home")
    request.session[SESSION_KEY] = peran
    # Peran ini menjadi default pada login berikutnya.
    User.objects.filter(pk=user.pk).update(role=peran)
    user._role_db = peran
    sebelumnya, user.role = user.role, peran
    record_activity(
        request, ActivityLog.Aktivitas.GANTI_PERAN,
        f"Ganti peran: dari {User.Role(sebelumnya).label} menjadi {User.Role(peran).label}",
        target_type="user", target_id=user.pk,
    )
    return redirect("home")


@login_required
def role_redirect(request):
    """Landing page "/" mengarahkan pengguna ke halaman utama sesuai peran
    aktif."""
    role = request.user.role
    if role == User.Role.PEGAWAI:
        return redirect("pegawai:beranda")
    if role == User.Role.ADMIN_UNOR:
        return redirect("unor:dashboard")
    if role == User.Role.ADMIN_BPSDM:
        return redirect("bpsdm:dashboard")
    if role == User.Role.ADMIN_PAKLN:
        return redirect("pakln:dashboard")
    if role == User.Role.ADMIN_BKO:
        return redirect("bko:dashboard")
    return redirect("login")
