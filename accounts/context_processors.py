def logout_sso(request):
    """Data logout SSO (url halaman logout SSO + origin-nya) untuk script Keluar di base.html."""
    from .sso_pu import logout_sso as data

    return {"logout_sso": data(request) if hasattr(request, "session") else None}


def status_profil(request):
    """Banner "Nomor HP belum tercatat" (AB-19) di semua halaman."""
    user = getattr(request, "user", None)
    return {"no_hp_kosong": bool(user and user.is_authenticated and not user.no_hp)}
