# Server SSO tiruan (pengujian lokal)

Server kecil yang meniru SSO Kementerian PU (OAuth 2.0 Authorization Code, Pedoman Teknis SSO PU v1.0)
untuk menguji login SSO PASPOR di komputer sendiri.

- **Hanya localhost.** Server hanya mendengarkan alamat loopback `127.0.0.1` dan `::1` (bila tersedia), dan tidak pernah menghubungi `sso.pu.go.id`. Alamat `::1` dibutuhkan karena di Windows klien Python mencoba IPv6 lebih dulu untuk `localhost`; tanpanya setiap permintaan tertunda sekitar 2 detik.
- **Hanya data fiktif.** Daftar pegawai ada di [pegawai_fiktif.json](pegawai_fiktif.json). Jangan isi dengan data pegawai asli.
- **Tanpa dependensi.** Hanya pustaka standar Python.
- Code, token, dan sesi disimpan di memori, jadi semuanya hilang saat server dimatikan.

## Endpoint

| Endpoint | Perilaku |
|---|---|
| `GET /connect/authorize` | Memeriksa `client_id`, `redirect_uri` (harus sama persis dengan yang terdaftar), dan `response_type=code`, lalu menampilkan pilihan pegawai fiktif. Setelah dipilih, browser diarahkan ke `redirect_uri?code=...&state=...`. Tombol **Batal** mengembalikan `error=access_denied`. |
| `POST /connect/token` | Form `application/x-www-form-urlencoded`: `grant_type=authorization_code`, `code`, `redirect_uri`, `client_id`, `client_secret` (atau HTTP Basic). `code` hanya bisa ditukar **sekali** dan berlaku **60 detik**. Respons: `access_token`, `token_type` (`Bearer`), `expires_in` (3600), `scope`, `refresh_token`. |
| `GET` atau `POST /connect/userinfo` | Header `Authorization: Bearer <access_token>`. Respons JSON datar seperti di pedoman, **termasuk field sensitif palsu** (`noktp`, `npwp`, `agama`, `scan_ktp`, `password`) yang nilainya diawali `FIKTIF-`. Aplikasi tidak boleh menyimpan atau mencatat field ini. |
| `GET /connect/logout?post_logout_redirect_uri=...` | URI harus sama dengan yang terdaftar. Setelah konfirmasi, sesi SSO tiruan dihapus. Bila dibuka sebagai popup, halaman mengirim `postMessage("LogoutSSO")` ke jendela pembuka lalu menutup diri. Bila dibuka biasa, browser diarahkan ke URI tersebut. |
| `GET /` | Halaman status: klien terdaftar, sesi SSO di browser ini, dan daftar pegawai fiktif. |

Galat `client_id` atau `redirect_uri` ditampilkan di halaman SSO tiruan dan tidak dikirim ke aplikasi, sesuai RFC 6749 §4.1.2.1.

PKCE (`code_challenge_method=S256`) didukung bila aplikasi mengirimnya. Pedoman SSO PU tidak menyebut PKCE.

## Pegawai fiktif

| id | Nama | Skenario |
|---|---|---|
| 99901 | Dewi Kartika | Sudah punya akun PASPOR (data demo `pegawai.setjen1`) |
| 99902 | Rudi Hartono | Sudah punya akun, `email` dan `email_pu` bernilai `null` (`pegawai.setjen2`) |
| 99903 | Citra Lestari | Belum punya akun: akun Pegawai dibuat otomatis |
| 99904 | Pegawai Contoh | Tidak terdaftar di PASPOR maupun e-HRM: akun Pegawai dibuat dari User Info |
| 99905 | Tenaga Pendukung Contoh | Non-ASN tanpa NIP: ditolak |

NIP 99901 dan 99902 adalah NIP fiktif dari data demo (`seed_pegawai_org_units`). NIP 99903 berasal dari stub e-HRM (`paspor/integrasi/ehrm.py`).

## Konfigurasi

Server membaca klien yang terdaftar dari environment variable, lalu dari `.env` proyek sebagai cadangan. Nama variabelnya sama dengan yang dibaca aplikasi:

| Variabel | Contoh | Keterangan |
|---|---|---|
| `SSO_CLIENT_ID` | `PasporLokal` | |
| `SSO_CLIENT_SECRET` | (bebas, khusus lokal) | Wajib. Jangan pakai secret sungguhan |
| `SSO_REDIRECT_URI` | `http://127.0.0.1:8023/auth/callback/sso` | Boleh beberapa, dipisah koma |
| `SSO_POST_LOGOUT_REDIRECT_URI` | `http://127.0.0.1:8023/auth/callback/sso/logout` | Boleh beberapa, dipisah koma |
| `SSO_TIRUAN_PORT` | `9000` | Opsional; bisa juga `--port` |

Aplikasi memakai `SSO_BASE_URL=http://localhost:9000`. Nama host `localhost` dipakai, bukan `127.0.0.1` seperti aplikasi, supaya browser menganggap SSO dan aplikasi sebagai situs berbeda, seperti `sso.pu.go.id` dan PASPOR sungguhan.

## Menjalankan

Dari folder proyek:

```bash
./venv/Scripts/python.exe tools/sso_tiruan/server.py            # Windows (Git Bash)
python tools/sso_tiruan/server.py --port 9000                   # umum
```

Buka `http://localhost:9000/` untuk melihat status. Hentikan dengan `Ctrl+C`.

Bila variabel wajib belum diisi, server tidak berjalan dan menyebutkan nama variabel yang kurang. Nilai secret tidak pernah ditampilkan.

## Mencoba login dari PASPOR

Pakai database demo SQLite (`settings_demo_lokal`), jangan database MySQL tim. Di `.env`, biarkan `SSO_ENABLED=False` dan isi variabel `SSO_*` lainnya sesuai `.env.example`. Aktifkan SSO hanya saat menjalankan demo:

```bash
# terminal 1: server SSO tiruan
./venv/Scripts/python.exe tools/sso_tiruan/server.py

# terminal 2: aplikasi demo
SSO_ENABLED=True DJANGO_SETTINGS_MODULE=settings_demo_lokal ./venv/Scripts/python.exe manage.py runserver 127.0.0.1:8023
```

Buka `http://127.0.0.1:8023/login/`, klik **Masuk dengan SSO**, lalu pilih pegawai fiktif di popup. Popup tertutup dan halaman login berpindah ke dasbor. Login pertama menautkan akun lewat NIP (`pegawai.setjen1` dan `setjen2` menjadi akun SSO), dan memilih Citra membuat akun baru. Kedua perubahan itu tersimpan di database demo.

Untuk keluar, klik **Keluar** di PASPOR. Halaman logout SSO terbuka di popup; setelah Anda mengonfirmasi di sana, popup tertutup dan sesi PASPOR berakhir. Bila popup diblokir browser, sesi PASPOR diakhiri lebih dulu, lalu jendela yang sama dialihkan ke halaman logout SSO.

## Pengujian

Perilaku server ini diuji oleh `accounts/tests/test_sso_tiruan.py`. Tes menyalakan server di port acak pada `127.0.0.1`.
