# Mekanisme Login PASPOR

Dokumen ini menjelaskan cara pengguna masuk ke PASPOR. Isinya meliputi metode login, peran aktif, logout, pembatas percobaan login (anti *password guessing*), pencatatan log, dan konfigurasinya.

Dokumen terkait:
- [SSO_PROFIL_ROLE_GANDA_IMPLEMENTATION_PLAN.MD](SSO_PROFIL_ROLE_GANDA_IMPLEMENTATION_PLAN.MD): rancangan SSO dan role ganda.
- [SYSTEM_LOGGING.MD](SYSTEM_LOGGING.MD): Log Sistem.
- [DEPLOY_SYNOLOGY.MD](DEPLOY_SYNOLOGY.MD): deployment.
- [`tools/sso_tiruan/README.md`](../../tools/sso_tiruan/README.md): server SSO tiruan untuk pengujian lokal.

---

## 1. Ringkasan

| Aspek | Ringkasan |
|---|---|
| Halaman login | Satu halaman untuk semua peran: `/login/` (`accounts.views.login_view`) |
| Metode | (a) Username & password; (b) SSO Kementerian PU (`/login/sso/`, OAuth 2.0 Authorization Code) |
| Setelah login | `/` (`role_redirect`) mengarahkan ke beranda/dasbor sesuai **peran aktif** |
| Role ganda | Peran aktif disimpan di sesi dan dapat diganti tanpa login ulang (`/akun/peran/`) |
| Pembatas login | 5x gagal per **IP + username** atau 20x gagal per **IP** membuat login diblokir 10 menit (HTTP 429) |
| Log | Login berhasil, gagal, SSO, blokir, dan logout dicatat di Log Sistem (`ActivityLog`) |

### Alur umum

```
POST /login/
  │
  ├─ PembatasLoginMiddleware ── IP / IP+username sedang diblokir? ── ya ──► 429 + pesan "coba lagi dalam N menit"
  │                                                                          (kredensial tidak diperiksa)
  ▼ tidak
login_view → authenticate(username, password)
  │
  ├─ berhasil & aktif ──► login() ──► signal user_logged_in
  │                                     ├─ Log Sistem: "Login berhasil"
  │                                     └─ reset hitungan gagal IP+username
  │                       redirect "/" ──► role_redirect ──► beranda sesuai peran aktif
  │
  └─ gagal ──► signal user_login_failed
                 ├─ Log Sistem: "Login gagal" (username saja, password TIDAK dicatat)
                 └─ catat_gagal(): hitung pada 2 lapis; blokir bila mencapai batas
               ──► halaman login + pesan error (429 bila percobaan ini memicu blokir)
```

---

## 2. Login username & password

**Rute:** `GET/POST /login/` (nama URL `login`), view `accounts.views.login_view`. Template: `templates/registration/login.html`.

1. User yang sudah login dan membuka `/login/` langsung diarahkan ke `home`.
2. POST membaca `username` (spasi tepi dibuang) dan `password`, lalu memanggil `authenticate()`. Backend yang memeriksa adalah `django.contrib.auth.backends.ModelBackend`.
3. Bila user ditemukan dan `is_active`, view memanggil `login()` lalu redirect ke `home`.
4. Bila gagal, halaman login tampil lagi dengan pesan umum *"Username atau password salah. Silakan coba lagi."* Pesan ini sengaja tidak membedakan username salah dan password salah.
   - **Pengecualian AB-04:** bila username milik akun aktif yang **tidak memiliki password** (akun khusus SSO), pesannya menjadi *"Akun ini belum memiliki password. Masuk dengan SSO, lalu atur password di menu Profil."*
5. Akun **nonaktif** (`is_active=False`) ditolak oleh `ModelBackend` dan diperlakukan sebagai login gagal, termasuk dihitung oleh pembatas login.

**Password**
- Disimpan sebagai hash (hasher bawaan Django, PBKDF2). Password asli tidak pernah disimpan atau dicatat.
- Validator `AUTH_PASSWORD_VALIDATORS`: kemiripan dengan atribut user, panjang minimum, password umum, dan password yang seluruhnya angka.
- Password diatur oleh Admin Biro PAKLN di Manajemen User (tambah akun, edit user: password baru atau hapus password). Pengguna yang masuk lewat SSO dapat mengatur password sendiri di menu **Profil**.

## 3. Login SSO

**Rute:** `/login/sso/` (nama URL `sso_login`), `/auth/callback/sso` (`sso_callback`), dan `/auth/callback/sso/logout` (`sso_logout_callback`, §5). Kedua rute callback sengaja tanpa garis miring di akhir agar sama persis dengan URI yang terdaftar di SSO PU: `https://paspor.pu.go.id/auth/callback/sso` dan `https://paspor.pu.go.id/auth/callback/sso/logout`. Protokolnya OAuth 2.0 Authorization Code sesuai *Pedoman Teknis SSO Kementerian PU v1.0*. Adaptor protokol ada di `accounts/sso_pu.py`; alur inti (cari, tautkan, atau buat akun) ada di `accounts/sso.py`. Tombol **"Masuk dengan SSO"** tampil bila `SSO_ENABLED=True`, atau bila `DEBUG=True` (stub).

| Kondisi | Perilaku `/login/sso/` |
|---|---|
| `SSO_ENABLED=True`, konfigurasi lengkap | Dialihkan ke `SSO_BASE_URL/connect/authorize` |
| `SSO_ENABLED=True`, ada variabel wajib yang kosong | Kembali ke `/login/` dengan pesan "Login SSO belum dikonfigurasi". `manage.py check` juga memberi error `accounts.E001` (lihat §8) |
| `SSO_ENABLED=False`, `DEBUG=True` | **Stub pengembangan:** pilih NIP dari data stub e-HRM, lalu alur inti dijalankan seolah SSO mengembalikan NIP tersebut |
| `SSO_ENABLED=False`, `DEBUG=False` | 404. `/auth/callback/sso` selalu 404 bila `SSO_ENABLED=False` |

### 3.1 Alur

```
Klik "Masuk dengan SSO"
  │  /login/sso/: buat state acak, simpan di sesi (+ code_verifier bila SSO_PKCE=True)
  ▼
SSO  GET /connect/authorize?client_id&redirect_uri&response_type=code&scope&state[&code_challenge]
  │  pengguna login di halaman SSO
  ▼
GET /auth/callback/sso?code&state
  │  1. ada parameter error dari SSO     → ditolak (access_denied = dibatalkan pengguna)
  │  2. state cocok dan umurnya < 10 mnt → state dihapus dari sesi (sekali pakai)
  │  3. POST /connect/token  (dari server, dengan client_secret)  → access_token
  │  4. GET  /connect/userinfo (Authorization: Bearer)             → id, nip
  │  5. masuk_dari_sso(sub=id, nip=nip, klaim=userinfo) → login(); sesi ditandai sso_pu_login
  ▼
redirect "/" ──► role_redirect ──► beranda sesuai peran aktif
```

- **Popup:** tombol di `/login/` membuka `/login/sso/?popup=1` di jendela popup. Callback lalu menampilkan `sso_popup_selesai.html`, yang mengirim `berhasil` atau `gagal` ke halaman login lewat `BroadcastChannel("paspor_login_sso")` dan menutup diri. Halaman login berpindah ke beranda, atau dimuat ulang dengan pesan gagal. Bila popup diblokir atau JavaScript mati, login berjalan di jendela yang sama seperti alur di atas.
- **Data yang disimpan:** `id` userinfo (sebagai `User.sso_sub`), respons userinfo di tabel `response_sso` (§3.5), dan penanda sesi `sso_pu_login` untuk logout SSO (§5). Access token dan refresh token tidak disimpan di sesi, database, maupun log. Respons userinfo tidak pernah ditulis ke sesi atau log.
- **ID sesi** dibuat ulang oleh `login()` setelah login berhasil.
- **Pencocokan state** memakai `hmac.compare_digest`. State hanya berlaku sekali dan selama 10 menit (`sso_pu.UMUR_STATE`).
- **Batas waktu** permintaan token dan userinfo: `SSO_TIMEOUT` detik.

### 3.2 Pencocokan akun: `masuk_dari_sso(request, sub, nip, klaim)`

Fungsi ini tidak bergantung pada protokol. Stub pengembangan dan adaptor SSO PU sama-sama memanggilnya.

1. Cari user berdasarkan `sso_sub`. Bila ada, lanjut ke langkah 4.
2. Bila tidak ada, cari user berdasarkan `profile__nip`. Bila ada, akun lama **ditautkan** (`sso_sub` diisi, `sumber_akun=SSO`) dan password lama tetap berlaku. Bila NIP itu sudah tertaut ke `sso_sub` lain, login ditolak.
3. Bila belum ada sama sekali, user baru dibuat dengan peran Pegawai (`buat_user_dari_ehrm`, tanpa password). Datanya dari e-HRM; bila e-HRM dimatikan (`EHRM_ENABLED=False`), belum dikonfigurasi, terganggu, atau tidak memuat NIP tersebut, dari User Info SSO (§3.5). Hanya stub pengembangan (tanpa User Info) yang ditolak dalam keadaan itu.
4. Akun admin Django (`is_staff` atau `is_superuser`) **ditolak**, dan penautan di langkah 2 dibatalkan. Pedoman menyatakan SSO tidak mencakup login admin/superuser, jadi akun ini tetap masuk dengan username & password. Peran aplikasi (Admin Unor, Admin Biro PAKLN, dan lainnya) bukan admin Django, sehingga tetap boleh masuk lewat SSO.
5. Akun nonaktif ditolak.
6. Profil user lama diperbarui dari sumber yang sama. Gangguan e-HRM dicatat di Log Sistem. Nilai kosong tidak menimpa data lama, dan kontak yang dikunci tidak diubah.
7. `login()` dipanggil dengan backend `accounts.sso.SsoBackend`, lalu Log Sistem mencatat *"Login lewat SSO"*.

Pengguna tanpa NIP di userinfo (mis. tenaga pendukung non-ASN) ditolak sebelum langkah 1. Email tidak dipakai untuk mencocokkan akun, sehingga `email: null` tidak menimbulkan masalah.

`SsoBackend.authenticate()` selalu mengembalikan `None`. Backend ini hanya ada agar sesi user SSO dikenali (`get_user`); verifikasi identitas dilakukan oleh adaptor.

### 3.3 Penolakan dan pesan

Setiap penolakan mengembalikan pengguna ke `/login/` dengan pesan berikut, dan dicatat di Log Sistem (§7). Kegagalan SSO **tidak** dihitung oleh pembatas login (§6), karena tidak melewati `authenticate()`.

| Kondisi | Pesan |
|---|---|
| `state` salah, kedaluwarsa, sudah dipakai, atau tidak ada | Sesi login SSO tidak valid atau sudah kedaluwarsa. Silakan klik "Masuk dengan SSO" lagi. |
| Pengguna menekan Batal di SSO (`error=access_denied`) | Login SSO dibatalkan. |
| SSO mengembalikan error lain | SSO menolak permintaan login. Silakan coba lagi atau hubungi Admin Biro PAKLN. |
| `code` tidak valid, kedaluwarsa, atau dipakai ulang (`invalid_grant`) | Kode login SSO tidak valid, sudah kedaluwarsa, atau sudah dipakai. Silakan klik "Masuk dengan SSO" lagi. |
| `client_id`/`client_secret` salah (`invalid_client`, HTTP 401) | Aplikasi PASPOR ditolak oleh SSO (konfigurasi client tidak cocok). Hubungi Admin Biro PAKLN. |
| SSO tidak dapat dihubungi atau melewati `SSO_TIMEOUT` | Server SSO tidak dapat dihubungi. Coba lagi beberapa saat lagi. |
| Respons bukan JSON, tanpa `access_token` Bearer, atau userinfo tanpa `id` | Respons SSO tidak valid. Coba lagi atau hubungi Admin Biro PAKLN. |
| Userinfo tanpa NIP | Akun SSO Anda tidak memuat NIP, sehingga tidak dapat masuk lewat SSO. Silakan masuk dengan username dan password, atau hubungi Admin Biro PAKLN. |
| NIP tidak terdaftar di PASPOR maupun e-HRM (hanya stub pengembangan) | NIP Anda tidak ditemukan di e-HRM. Hubungi Admin Biro PAKLN. |
| e-HRM tidak tersedia saat membuat akun baru (hanya stub pengembangan) | Data kepegawaian tidak dapat diambil, coba lagi nanti. |
| NIP sudah tertaut ke identitas SSO lain | Akun dengan NIP ini sudah tertaut ke identitas SSO lain. Hubungi Admin Biro PAKLN. |
| Akun admin/superuser | Akun admin tidak dapat masuk lewat SSO. Silakan masuk dengan username dan password. |
| Akun nonaktif | Akun Anda dinonaktifkan. Hubungi Admin Biro PAKLN. |

Detail teknis (langkah, kode HTTP, kode error OAuth) ditulis sebagai `WARNING` di log teknis `accounts.sso_pu`, tanpa token, `code`, secret, atau isi respons.

### 3.4 Pengujian lokal dengan SSO tiruan

Tahap lokal tidak menghubungi `sso.pu.go.id`. Server SSO tiruan di `tools/sso_tiruan/` meniru keempat endpoint pedoman dengan pegawai fiktif. Cara menjalankannya bersama aplikasi demo ada di [README-nya](../../tools/sso_tiruan/README.md#mencoba-login-dari-paspor). Gunakan database demo SQLite (`settings_demo_lokal`), bukan database MySQL tim.

### 3.5 Data User Info dan sinkron e-HRM

**Tabel `response_sso`** (`accounts.ResponseSso`): satu baris per user, dibuat saat login SSO pertama dan diperbarui pada login berikutnya. Kolom `data` (JSON) memuat semua field User Info, kecuali `password` (hash password e-HRM). Isinya data pribadi (NIK, NPWP, alamat, dan lainnya), sehingga tidak ditampilkan di aplikasi maupun Django Admin. Batasi akses database dan cadangannya.

**Tabel `response_ehrm`** (`clients.ResponseEhrm`): satu baris per NIP, berisi respons API e-HRM (juga tanpa `password`) dan waktu pengambilannya. Berelasi ke user; kosong bila akunnya belum dibuat (pratinjau Pra-daftar). **NIP yang sudah tersimpan tidak diminta lagi ke e-HRM**, termasuk saat login SSO berikutnya. Data diminta ulang hanya lewat tombol **Sinkronkan dengan e-HRM** (Profil), tombol **Sinkron ulang dari e-HRM** dan kembalikan kontak ke data e-HRM (Edit User, Admin Biro PAKLN), atau `manage.py sinkron_ehrm --segarkan`. Bila permintaan ulang gagal, data lama dipertahankan.

**API e-HRM** (`paspor/integrasi/ehrm.py`): `POST EHRM_LOGIN_URL` menghasilkan `session_token` (disimpan di cache 23 jam, login ulang sekali bila ditolak 401), lalu `GET EHRM_PEGAWAI_API_URL/<NIP>` dengan header `X-DreamFactory-Session-Token` dan `X-DreamFactory-Api-Key`. Hanya NIP 18 digit yang diminta, dan respons dengan NIP berbeda ditolak.

**Pemetaan ke akun** (`ehrm.petakan`, sama untuk User Info SSO dan e-HRM):

| Kolom PASPOR | Field User Info |
|---|---|
| Nama | `nama`, cadangan `nama_lengkap` |
| Jabatan | `jabatan_lengkap`, cadangan `jabatan` (juga bila `jabatan_lengkap` lebih dari 150 karakter) |
| Pangkat/golongan | `deskripsi_gol` |
| Unit kerja | `nama_unit`, cadangan `unker` |
| Unit organisasi | nama `unor` yang sama dengan `org_units`, cadangan kode `kdunor` |
| Email | `email_pu`, cadangan `email` |
| Nomor HP | `telphp` |
| Username | `username` (lihat di bawah) |

**Username:** akun baru memakai `username` dari e-HRM/User Info. NIP dipakai bila nilainya kosong, tidak valid, berupa 18 digit yang bukan NIP pegawai itu, atau sudah dipakai akun lain. Akun lama yang username-nya masih NIP bawaan dan belum memiliki password diganti saat sinkron berikutnya (login SSO, tombol sinkron, atau `sinkron_ehrm`). Akun yang sudah memiliki password tidak diganti otomatis, agar login password tidak terputus.

**Username terkunci** (`User.username_terkunci`): untuk akun SSO/e-HRM, username yang bukan lagi NIP bawaan sudah ditetapkan dan tidak dapat diubah, baik oleh sinkronisasi, di Profil, maupun di Edit User (Admin Biro PAKLN). Selama masih NIP bawaan, pemilik akun dapat menetapkannya satu kali di Profil. Akun lokal tidak terpengaruh.

**Sinkron dari Profil:** akun yang tertaut SSO dan memiliki NIP mendapat tombol **Sinkronkan dengan e-HRM**. Tombol nonaktif selama `EHRM_ENABLED=False` atau konfigurasi `EHRM_*` belum lengkap. Permintaan diantrekan ke task Celery `accounts.sinkron_ehrm_user` (antrean `default`), jadi `celery-worker` harus berjalan; ini tidak bergantung pada `MAIL_USE_CELERY`. Gangguan e-HRM diulang 3 kali dengan jeda 30 detik. Statusnya ada di `User.ehrm_sinkron_status`; permintaan yang belum selesai setelah 10 menit boleh diulang.

Metode login yang dimiliki sebuah akun ditampilkan sebagai `User.metode_login_display`, misalnya "SSO + Username & Password".

## 4. Setelah login: peran aktif & role ganda

- **Landing `/`** (`role_redirect`) mengarahkan sesuai peran aktif:

  | Peran | Tujuan |
  |---|---|
  | Pegawai | `pegawai:beranda` |
  | Admin Unor | `unor:dashboard` |
  | Admin BPSDM | `bpsdm:dashboard` |
  | Admin Biro PAKLN | `pakln:dashboard` |
  | Admin BKO | `bko:dashboard` |

- **Role ganda:** satu user dapat memiliki beberapa peran (`PeranUser`). `PeranAktifMiddleware` menentukan peran aktif di tiap request dengan urutan berikut:
  1. peran di sesi (`session["peran_aktif"]`) bila masih dimiliki;
  2. bila tidak, peran terakhir (`User.role`);
  3. bila tidak, peran pertama menurut `URUTAN_PERAN` (PAKLN → Unor → BKO → BPSDM → Pegawai).

  Peran ini ditimpakan ke `request.user.role` **hanya di memori**, sehingga `role_required`, sidebar, dan Log Sistem otomatis mengikutinya.
- **Ganti peran:** `POST /akun/peran/` (`ganti_peran`) tanpa login ulang. Peran yang dipilih menjadi default pada login berikutnya dan dicatat di Log Sistem.
- **Hak akses halaman:** decorator `pengajuan.decorators.role_required(*roles)` (menyertakan `login_required`). Peran yang tidak sesuai mendapat 403. User yang belum login diarahkan ke `LOGIN_URL = "login"`.

## 5. Logout

`/logout/` (`logout_view`) memanggil `logout()` (sesi dihapus). Log Sistem mencatat "Logout" bila sebelumnya ada user yang login. Tombol **Keluar** di sidebar dan menu profil mengirim form POST ke `/logout/` setelah dialog konfirmasi.

Sesi yang masuk lewat SSO PU (penanda `sso_pu_login`) juga harus keluar dari SSO. Pedoman membuka halaman logout SSO di popup, yang mengirim `postMessage` ke jendela pembuka lalu menutup diri. Pedoman menyebut pesannya `SSOWindowClose`, tetapi `sso.pu.go.id` (diperiksa 31 Desember 2026) mengirim `LogoutSSO` untuk "Ya" dan `NotLogoutSSO` untuk "Tidak". PASPOR menerima `LogoutSSO` dan `SSOWindowClose`.

| Sesi dan keadaan | Perilaku tombol Keluar |
|---|---|
| Login username & password | Sesi berakhir, kembali ke `/login/` |
| Login SSO, popup terbuka | Popup `SSO_BASE_URL/connect/logout?post_logout_redirect_uri=...` dibuka. Setelah pengguna mengonfirmasi di popup dan pesan `LogoutSSO` diterima, form dikirim dengan `sso_selesai=1`: sesi berakhir, kembali ke `/login/` |
| Login SSO, "Tidak" di popup atau popup ditutup | Logout dibatalkan. Pengguna tetap masuk di PASPOR dan SSO |
| Login SSO, popup diblokir atau JavaScript mati | Form dikirim biasa: sesi PASPOR berakhir lebih dulu, lalu jendela dialihkan ke halaman logout SSO. Setelah dikonfirmasi, SSO kembali ke `SSO_POST_LOGOUT_REDIRECT_URI` (`/auth/callback/sso/logout`), yang mengakhiri sesi SSO yang masih tersisa lalu mengarahkan ke `/login/` |

- **Data logout:** `accounts.context_processors.logout_sso` menaruh `{"url", "origin"}` di `<script id="data-logout-sso" type="application/json">` pada `base.html`, hanya untuk sesi SSO.
- **Pemeriksaan pesan:** pesan diterima hanya bila `event.origin` sama dengan origin `SSO_BASE_URL`, `event.source` adalah popup yang dibuka PASPOR (atau kosong, karena popup sudah menutup diri), dan isinya `"LogoutSSO"` atau `"SSOWindowClose"`.
- **COOP:** saat `SSO_ENABLED=True`, header `Cross-Origin-Opener-Policy` menjadi `same-origin-allow-popups` (bawaan Django `same-origin`). Dengan `same-origin`, popup lintas situs terputus dari jendela PASPOR sehingga pesan tidak pernah sampai, dan pengguna tetap login di PASPOR walaupun sudah keluar dari SSO. `same-origin-allow-popups` tetap mengisolasi PASPOR dari jendela yang membukanya.
- Bila `SSO_ENABLED` dimatikan saat sesi SSO masih aktif, logout hanya mengakhiri sesi PASPOR.

---

## 6. Pembatas percobaan login (anti password guessing)

**Latar belakang (temuan keamanan):** sebelumnya tidak ada lapisan pembatas di depan proses autentikasi, sehingga *password guessing online* bisa dijalankan terus-menerus. Pembatas ini dibangun dengan **django-ratelimit 4.1.0**.

**Berkas:**

| Berkas | Isi |
|---|---|
| `accounts/pembatas_login.py` | Logika: hitung gagal, cek blokir, reset, pesan |
| `accounts/signals.py` | `user_login_failed` → `catat_gagal()`; `user_logged_in` → `reset_gagal()` |
| `accounts/middleware.py` | `PembatasLoginMiddleware`: menolak POST login dari pihak yang diblokir |
| `accounts/views.py` | Menampilkan pesan blokir pada percobaan yang memicunya |
| `accounts/tests/test_pembatas_login.py` | Test perilaku pembatas |

### 6.1 Dua lapis penghitung

| Lapis | Kunci | Batas (bawaan) | Yang diblokir | Direset saat login berhasil? |
|---|---|---|---|---|
| **IP + username** | `IP\|username` | `LOGIN_BATAS_GAGAL` = **5** | username itu dari IP itu | **Ya**, hanya untuk username yang berhasil login |
| **IP** | IP klien | `LOGIN_BATAS_GAGAL_IP` = **20** | seluruh IP (semua username) | **Tidak** |

- Hitungan berlaku dalam jendela `LOGIN_DURASI_BLOKIR` detik (bawaan 600 = 10 menit).
- Begitu batas tercapai, blokir berlaku **10 menit sejak kegagalan yang memicunya**.
- Username dinormalkan (huruf kecil, tanpa spasi tepi), sehingga `budi`, `BUDI`, dan ` Budi` dihitung sebagai satu username.
- Kegagalan dari halaman login aplikasi **dan** `/admin/login/` sama-sama dihitung, karena penghitungan memakai signal `user_login_failed`.

**Mengapa dua lapis?**
- Lapis **IP + username** menahan tebakan berulang ke satu akun. Lapis ini tidak mengganggu pengguna lain di jaringan yang sama, misalnya satu kantor di balik NAT.
- Lapis **IP** menutup dua celah:
  1. **Penyerang yang punya akun.** Tanpa lapis ini, penyerang bisa menebak 4x ke akun korban, login dengan akunnya sendiri untuk mereset hitungan, lalu mengulang. Dengan dua lapis, login berhasil hanya mereset kombinasi IP + akun yang dipakai login, sedangkan hitungan per IP tidak pernah direset.
  2. **Password spraying.** Tebakan yang disebar ke banyak username tetap terkumpul di hitungan per IP.

### 6.2 Selama diblokir

- Setiap **POST** ke `/login/` atau `/admin/login/` dari IP yang diblokir, atau dari IP + username yang diblokir, langsung ditolak oleh `PembatasLoginMiddleware`. Penolakannya berupa:
  - status **429 Too Many Requests**;
  - header `Retry-After: <detik>`;
  - halaman login dengan pesan *"Terlalu banyak percobaan login yang gagal dari perangkat/jaringan Anda. Silakan coba lagi dalam N menit."*
- `authenticate()` **tidak dipanggil**, jadi password yang benar pun ditolak sampai blokir berakhir.
- `GET /login/` tetap bisa dibuka.
- Bila yang diblokir hanya IP + username, username lain dari IP yang sama tetap bisa login.

### 6.3 Contoh skenario (bawaan 5 / 20 / 10 menit)

| Skenario | Hasil |
|---|---|
| Salah password 4x, lalu benar | Login berhasil; hitungan IP + username kembali 0 |
| Salah password 5x untuk `budi` | Percobaan ke-5 langsung 429; `budi` dari IP ini diblokir 10 menit |
| `budi` diblokir, user lain di IP yang sama login | Berhasil |
| 4x salah ke `budi`, login akun sendiri, 1x salah ke `budi` | 429 (hitungan `budi` tidak direset oleh akun lain) |
| 20x gagal ke username yang berbeda-beda dari satu IP | Seluruh IP diblokir 10 menit, termasuk akun milik penyerang |
| Login dari IP lain | Tidak terdampak |

### 6.4 Penyimpanan & ketahanan

- Penghitung dan daftar blokir disimpan di **cache Django** (`RATELIMIT_USE_CACHE = "default"`).
  - **Produksi:** Redis (`django.core.cache.backends.redis.RedisCache`) di DB `CACHE_REDIS_DB` (bawaan 1), terpisah dari broker Celery (`REDIS_DB`).
  - **Produksi WAJIB Redis.** LocMem bersifat per proses, sehingga dengan 3 worker Gunicorn batasnya menjadi sekitar 3x lipat.
- Kunci blokir: `login-blokir:<grup>:<sha256(nilai)>`, dengan TTL = durasi blokir.
- **Fail open:** bila Redis tidak dapat dihubungi, pembatas tidak aktif sementara. Login tetap berjalan dan error dicatat di log teknis (`accounts.pembatas_login`). Tujuannya agar gangguan Redis tidak mengunci seluruh pengguna.
- `reset_gagal()` membentuk kunci cache dengan fungsi internal django-ratelimit (`_make_cache_key`, `_get_window`). Versi paket dipin di `requirements.txt`. **Bila django-ratelimit di-upgrade, jalankan ulang `accounts.tests.test_pembatas_login`.**

### 6.5 IP klien & reverse proxy

IP diambil dengan `logs.utils._ambil_ip`, fungsi yang sama dengan Log Sistem:

- `ACTIVITY_LOG_TRUST_PROXY=False` (bawaan): memakai `REMOTE_ADDR`.
- `ACTIVITY_LOG_TRUST_PROXY=True`: memakai alamat pertama `X-Forwarded-For`.

> **Penting:** bila aplikasi diakses lewat reverse proxy (mis. Reverse Proxy Synology DSM), set `ACTIVITY_LOG_TRUST_PROXY=True`. Tanpa itu, semua pengguna terlihat dengan IP proxy, dan 20 kegagalan dari siapa pun akan memblokir login **semua orang**. Sebaliknya, jangan aktifkan bila aplikasi diakses langsung, karena header `X-Forwarded-For` bisa dipalsukan untuk mengakali pembatas.

### 6.6 Membuka blokir secara manual

Blokir berakhir sendiri setelah 10 menit. Untuk membukanya lebih cepat, hapus kunci blokir dan penghitung dari cache. Membersihkan seluruh cache aplikasi juga ikut menghapus semua penghitung:

```bash
python manage.py shell -c "from django.core.cache import cache; cache.clear()"
```

---

## 7. Pencatatan (Log Sistem)

Receiver ada di `logs/signals.py` dan `accounts/pembatas_login.py`:

| Kejadian | Aktivitas | Keterangan |
|---|---|---|
| Login password berhasil | `auth.login` | "Login berhasil" |
| Login SSO berhasil | `auth.login_sso` | "Login lewat SSO" |
| Login gagal | `auth.login_failed` | Hanya **username** yang dicatat; password tidak pernah disimpan |
| Blokir IP + username | `auth.login_failed` | "Username diblokir sementara 10 menit dari IP ini setelah 5 kali login gagal" |
| Blokir IP | `auth.login_failed` | "IP diblokir sementara 10 menit setelah 20 kali login gagal" |
| SSO ditolak (akun nonaktif) | `auth.login_failed` | "Login SSO ditolak: akun nonaktif" |
| SSO ditolak (akun admin/superuser) | `auth.login_failed` | "Login SSO ditolak: akun admin/superuser" |
| SSO gagal (penolakan lain di §3.3) | `auth.login_failed` | "Login SSO gagal: <pesan yang ditampilkan>"; tanpa username, karena akunnya belum tentu diketahui |
| Ganti peran | `akun.ganti_peran` | "Ganti peran: X → Y" |
| Logout | `auth.logout` | "Logout" |

Setiap blokir juga ditulis sebagai `WARNING` di log teknis, lengkap dengan IP dan username.

## 8. Konfigurasi

Variabel ini ada di `paspor_project/settings.py` dan dapat diatur lewat `.env`; contohnya ada di `.env.example`.

| Variabel | Bawaan | Fungsi |
|---|---|---|
| `LOGIN_BATAS_GAGAL` | `5` | Batas gagal per IP + username |
| `LOGIN_BATAS_GAGAL_IP` | `20` | Batas gagal per IP (semua username) |
| `LOGIN_DURASI_BLOKIR` | `600` | Jendela hitung & lama blokir (detik) |
| `DJANGO_CACHE_BACKEND` | `redis` bila `DEBUG=False`, `locmem` bila `DEBUG=True` | Backend cache |
| `CACHE_REDIS_DB` | `1` | Nomor DB Redis untuk cache |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` | — | Koneksi Redis (dipakai bersama Celery) |
| `ACTIVITY_LOG_TRUST_PROXY` | `False` | Percayai `X-Forwarded-For` untuk IP klien |
| `SSO_ENABLED` | `False` | Aktifkan login SSO |
| `SSO_BASE_URL` | — | Alamat server SSO PU, tanpa garis miring di akhir (mis. `https://sso.pu.go.id`). Tahap lokal: server SSO tiruan |
| `SSO_CLIENT_ID` / `SSO_CLIENT_SECRET` | — | Kredensial aplikasi di SSO PU. Secret **hanya** lewat environment/`.env` |
| `SSO_REDIRECT_URI` | — | URL callback login; harus sama persis dengan yang didaftarkan di SSO PU |
| `SSO_POST_LOGOUT_REDIRECT_URI` | — | Tujuan setelah logout dari SSO; harus sama dengan yang didaftarkan |
| `SSO_SCOPES` | `email profile roles offline_access` | Scope permintaan login (contoh di Pedoman Teknis SSO PU v1.0) |
| `SSO_TIMEOUT` | `10` | Batas waktu (detik) permintaan token & userinfo |
| `SSO_PKCE` | `False` | Kirim PKCE (`code_challenge`); aktifkan bila didukung SSO PU |
| `EHRM_ENABLED` | `False` | Aktifkan e-HRM (persis `True`). `False` = e-HRM tidak dihubungi walaupun variabel `EHRM_*` lain terisi |
| `EHRM_LOGIN_URL` / `EHRM_PEGAWAI_API_URL` | — | Alamat login dan data pegawai e-HRM (API Gateway PU) |
| `EHRM_EMAIL` / `EHRM_PASSWORD` / `EHRM_API_KEY` | — | Kredensial e-HRM, **hanya** lewat environment/`.env` |
| `EHRM_TIMEOUT` | `10` | Batas waktu (detik) tiap permintaan e-HRM |
| `DJANGO_BEHIND_HTTPS_PROXY` | `False` | Cookie sesi & CSRF hanya lewat HTTPS (`*_COOKIE_SECURE`) |

Bila `SSO_ENABLED=True`, `manage.py check` memeriksa konfigurasi SSO (`accounts/checks.py`): `accounts.E001` bila ada variabel wajib (`SSO_BASE_URL`, `SSO_CLIENT_ID`, `SSO_CLIENT_SECRET`, `SSO_REDIRECT_URI`, `SSO_POST_LOGOUT_REDIRECT_URI`) yang kosong, `accounts.E002` bila sebuah URL tidak lengkap, dan `accounts.W001` bila memakai `http` selain ke localhost. Pesannya hanya menyebut nama variabel, tidak pernah nilainya. Header COOP juga mengikuti `SSO_ENABLED` (§5).

Bila `EHRM_ENABLED=True`, `manage.py check` memberi peringatan `clients.W001` bila ada variabel `EHRM_*` wajib yang kosong (e-HRM lalu dianggap belum tersedia) dan `clients.W002` bila alamatnya memakai `http`.

Untuk pengembangan dengan LocMem, peringatan *system check* django-ratelimit (`E003`, `W001`) dibungkam. Untuk Redis, hanya `W001` yang dibungkam: backend Redis bawaan Django mendukung `incr` atomik, tetapi tidak tercantum di daftar resmi django-ratelimit.

## 9. Pengujian

```bash
python manage.py test accounts.tests.test_pembatas_login   # pembatas login
python manage.py test accounts.tests.test_sso              # alur inti SSO & stub
python manage.py test accounts.tests.test_sso_pu           # login & logout SSO PU melawan server SSO tiruan
python manage.py test accounts.tests.test_sso_tiruan       # perilaku server SSO tiruan
python manage.py test accounts.tests.test_sso_konfigurasi  # pemeriksaan konfigurasi SSO
python manage.py test accounts.tests.test_sinkron_mandiri  # User Info SSO, response_sso, sinkron e-HRM dari Profil
python manage.py test clients                             # API e-HRM & response_ehrm
python manage.py test accounts.tests.test_peran            # role ganda & peran aktif
```

Test SSO PU menyalakan server SSO tiruan di port acak pada `127.0.0.1`, tanpa jaringan luar. Test-nya juga memastikan token, secret, `code`, dan field sensitif userinfo tidak masuk ke log, database, maupun sesi.

Test pembatas login memakai cache LocMem tersendiri (`override_settings(CACHES=...)`) dan membersihkannya di setiap test, sehingga tidak bergantung pada Redis.

## 10. Catatan & pengembangan lanjutan

- **SSO PU** baru diuji dengan server SSO tiruan. Sebelum memakai `sso.pu.go.id`: daftarkan client (RedirectUri dan PostLogoutRedirectUri) ke Pusdatin, isi `SSO_*` di `.env` produksi dengan alamat HTTPS, lalu jawab pertanyaan di §10.1.
- **Access log** (`runserver`, Gunicorn `accesslog`, reverse proxy) mencatat URL callback lengkap, termasuk `code`. Risikonya kecil karena `code` hanya berlaku sekali, singkat, dan butuh `client_secret`. Perlu diputuskan apakah access log produksi perlu disamarkan.
- **Refresh token** tidak dipakai, karena token tidak disimpan. Sesi PASPOR berjalan sendiri setelah login.
- Pembatas hanya melindungi **halaman login**. Form lain yang memeriksa password, misalnya ganti password di Profil, hanya bisa diakses user yang sudah login dan tidak dihitung.
- `/logout/` menerima GET. Pertimbangkan menjadikannya POST saja untuk mencegah logout paksa lewat tautan (CSRF logout).
- Sesi memakai pengaturan bawaan Django: masa berlaku cookie sesi 2 minggu, dan sesi tidak berakhir saat browser ditutup. Sesuaikan `SESSION_COOKIE_AGE` / `SESSION_EXPIRE_AT_BROWSER_CLOSE` bila kebijakan keamanan mensyaratkan batas sesi.

### 10.1 Pertanyaan untuk Pusdatin

Hal-hal yang belum jelas di Pedoman Teknis SSO PU v1.0, atau yang perlu dipastikan sebelum memakai `sso.pu.go.id`. Nilai yang dipakai saat ini ditulis di kolom terakhir.

| # | Pertanyaan | Dipakai saat ini |
|---|---|---|
| 1 | Scope: tabel pedoman hanya menulis `offline_access`, tetapi contoh URL menulis `email profile roles offline_access`. Mana yang benar? | `SSO_SCOPES=email profile roles offline_access` |
| 2 | Userinfo: teks menyebut GET, diagram menyebut POST. | GET dengan `Authorization: Bearer` |
| 3 | Apakah `state` dikembalikan apa adanya di callback? Apakah PKCE (S256) didukung? | `state` selalu dikirim; PKCE mati (`SSO_PKCE=False`) |
| 4 | Apakah `id` di userinfo tetap (tidak berubah) dan unik per pegawai? | Dipakai sebagai `User.sso_sub` |
| 5 | Apa pengenal untuk pegawai non-ASN yang tidak punya NIP? | Ditolak, diminta login dengan username & password |
| 6 | Format error endpoint token: apakah memakai kode OAuth standar (`invalid_grant`, `invalid_client`)? | Diasumsikan standar |
| 7 | Bila halaman logout dibuka tanpa popup, apakah SSO kembali ke `post_logout_redirect_uri`? | Dipakai saat popup diblokir |
| 8 | Apakah halaman logout `sso.pu.go.id` mengirim header COOP yang memutus `window.opener`? Ke origin mana `postMessage` dikirim? | Terjawab (31 Desember 2026): tanpa header COOP; dikirim ke semua origin (`*`) |
| 9 | Apakah `http://localhost` / `http://127.0.0.1` boleh didaftarkan sebagai RedirectUri, dan apakah tersedia server SSO khusus pengujian? | Belum didaftarkan; pengujian memakai server SSO tiruan |
| 10 | Refresh token disebut berlaku 30 menit, tetapi cara memperbaruinya tidak dijelaskan. Apakah aplikasi wajib memakainya? | Tidak dipakai |
| 11 | Apakah kode `kdunor` sama dengan kode `00`–`10` di tabel `org_units` PASPOR? | Nama `unor` dicocokkan dulu, `kdunor` sebagai cadangan |
