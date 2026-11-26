"""
Deteksi konten aktif pada berkas PDF yang diunggah, hanya dengan stdlib (`re`, `zlib`).

Yang dideteksi (lihat wiki/instructions/UPLOAD_PDF_BUGFIX_PLAN.MD §4.1):
- aksi/objek berbahaya: `/JavaScript`, `/JS`, `/Launch`, `/EmbeddedFile(s)`, `/RichMedia`,
  `/Movie`, `/Sound`, `/Rendition`, `/3D`, `/XFA`, `/SubmitForm`, `/ImportData`,
  `/GoToR`, `/GoToE`;
- pemicu otomatis `/AA` (selalu ditolak) dan `/OpenAction` (ditolak kecuali berupa
  tujuan halaman `[ … ]` atau aksi `/GoTo`, bentuk yang lazim dibuat Word/LibreOffice);
- PDF terenkripsi (`/Encrypt`) — isinya tidak dapat diperiksa.

Cara kerja:
1. Berkas dipisah menjadi bagian di luar stream (dictionary/objek) dan isi stream.
   Isi stream biasa (gambar, isi halaman, font) TIDAK dipindai karena data biner acak
   mudah memicu false positive dan tidak memuat dictionary aksi.
2. Object Stream (`/Type /ObjStm`) — tempat dictionary bisa disembunyikan — didekompresi
   (FlateDecode, berbatas `MAKS_DEKOMPRESI` untuk mencegah zip bomb) lalu ikut dipindai.
3. Nama PDF ber-escape hex (`/J#61vaScript`) dinormalisasi sebelum dicocokkan.

Bersifat fail-closed: Object Stream yang tidak dapat dibaca, batas dekompresi
terlampaui, atau galat tak terduga dianggap temuan (berkas ditolak).
"""

import re
import zlib

MAKS_DEKOMPRESI = 50 * 1024 * 1024  # total hasil inflate seluruh Object Stream

# Penanda temuan non-nama (dikembalikan bersama nama objek berbahaya).
TEMUAN_TERENKRIPSI = "/Encrypt"
TEMUAN_OBJSTM_TAK_TERBACA = "ObjStm tidak dapat dibaca"
TEMUAN_BATAS_DEKOMPRESI = "batas dekompresi terlampaui"
TEMUAN_GALAT = "galat pemindaian"

_DELIM = rb"\s/<>\[\]()%{}"
_AKHIR_NAMA = rb"(?=[" + _DELIM + rb"]|$)"

NAMA_TERLARANG = (
    "JavaScript", "JS", "Launch", "EmbeddedFile", "EmbeddedFiles", "RichMedia", "Movie",
    "Sound", "Rendition", "3D", "XFA", "SubmitForm", "ImportData", "GoToR", "GoToE", "AA",
)
_RE_TERLARANG = re.compile(rb"/(" + b"|".join(n.encode() for n in NAMA_TERLARANG) + rb")" + _AKHIR_NAMA)
_RE_ENCRYPT = re.compile(rb"/Encrypt" + _AKHIR_NAMA)
_RE_NAMA_HEX = re.compile(rb"/[^" + _DELIM + rb"#]*#[^" + _DELIM + rb"]*")
_RE_HEX = re.compile(rb"#([0-9A-Fa-f]{2})")
_RE_AWAL_STREAM = re.compile(rb">>\s*stream(?:\r\n|\n|\r)")
# Angka dibatasi panjangnya + lookbehind agar deretan digit panjang tidak memicu backtracking kuadratik.
_RE_OBJ = re.compile(rb"(?<!\d)(\d{1,10})\s+(\d{1,5})\s+obj\b")
_RE_OPEN_ACTION = re.compile(rb"/OpenAction\s*(\[|<<|(\d{1,10})\s+(\d{1,5})\s+R)")
_RE_GOTO = re.compile(rb"/S\s*/GoTo" + _AKHIR_NAMA)


def _normalisasi_nama(data):
    """`/J#61vaScript` → `/JavaScript`."""
    return _RE_NAMA_HEX.sub(lambda m: _RE_HEX.sub(lambda h: bytes([int(h.group(1), 16)]), m.group(0)), data)


def _pisah_stream(data):
    """Kembalikan (bagian_luar, [(dictionary, isi_stream), ...])."""
    luar, stream = [], []
    pos = 0
    for m in _RE_AWAL_STREAM.finditer(data):
        if m.start() < pos:  # kecocokan di dalam isi stream sebelumnya
            continue
        akhir = data.find(b"endstream", m.end())
        if akhir == -1:
            akhir = len(data)
        luar.append(data[pos:m.end()])
        awal_dict = data.rfind(b"obj", pos, m.start())
        kamus = data[awal_dict if awal_dict != -1 else max(pos, m.start() - 4096):m.start() + 2]
        stream.append((kamus, data[m.end():akhir]))
        pos = akhir
    luar.append(data[pos:])
    return b"\n".join(luar), stream


class _BatasTerlampaui(Exception):
    pass


def _inflate(isi, sisa):
    d = zlib.decompressobj()
    hasil = d.decompress(isi, sisa + 1)
    if len(hasil) > sisa:
        raise _BatasTerlampaui
    return hasil


def _isi_objstm(kamus, isi, sisa):
    """Dekompresi isi Object Stream. None bila tidak dapat dibaca."""
    if b"/Filter" not in kamus:
        return isi
    if not re.search(rb"/FlateDecode" + _AKHIR_NAMA, kamus) or b"/DecodeParms" in kamus:
        return None  # filter lain / predictor: tidak didukung → fail-closed
    if re.search(rb"/Filter\s*\[[^\]]*/\w+[^\]]*/\w+", kamus):
        return None  # rantai filter
    try:
        return _inflate(isi.rstrip(b"\r\n"), sisa)
    except zlib.error:
        try:
            return _inflate(isi, sisa)
        except zlib.error:
            return None


def _objek_dalam_objstm(kamus, isi):
    """{nomor_objek: bytes} dari Object Stream yang sudah didekompresi."""
    m_first = re.search(rb"/First\s+(\d+)", kamus)
    if not m_first:
        return {}
    first = int(m_first.group(1))
    angka = [int(x) for x in re.findall(rb"\d+", isi[:first])]
    pasangan = list(zip(angka[0::2], angka[1::2]))
    hasil = {}
    for i, (nomor, offset) in enumerate(pasangan):
        akhir = pasangan[i + 1][1] if i + 1 < len(pasangan) else len(isi) - first
        hasil[nomor] = isi[first + offset:first + akhir]
    return hasil


def _objek_langsung(teks):
    """{nomor_objek: bytes} untuk objek `N G obj … endobj` di luar stream."""
    hasil = {}
    for m in _RE_OBJ.finditer(teks):
        akhir = teks.find(b"endobj", m.end())
        hasil[int(m.group(1))] = teks[m.end():akhir if akhir != -1 else len(teks)]
    return hasil


def _open_action_berbahaya(teks, objek):
    """True bila ada `/OpenAction` selain tujuan halaman atau aksi `/GoTo`."""
    for m in _RE_OPEN_ACTION.finditer(teks):
        if m.group(1) == b"[":
            continue
        if m.group(1) == b"<<":
            isi = teks[m.end():teks.find(b">>", m.end())]
        else:
            isi = objek.get(int(m.group(2)))
            if isi is None:
                return True  # tidak dapat ditelusuri → fail-closed
            isi = isi.strip()
            if isi.startswith(b"["):
                continue
        if not _RE_GOTO.search(isi):
            return True
    return False


def cari_objek_aktif(data):
    """Daftar temuan konten aktif pada `data` (bytes PDF); list kosong = aman."""
    try:
        return _cari(data)
    except Exception:  # noqa: BLE001 - berkas yang membuat pemindai galat = tidak aman
        return [TEMUAN_GALAT]


def _cari(data):
    luar, daftar_stream = _pisah_stream(data)
    luar = _normalisasi_nama(luar)
    bagian = [luar]
    objek = _objek_langsung(luar)
    temuan = set()

    sisa = MAKS_DEKOMPRESI
    for kamus, isi in daftar_stream:
        kamus = _normalisasi_nama(kamus)
        if not re.search(rb"/Type\s*/ObjStm" + _AKHIR_NAMA, kamus):
            continue
        try:
            hasil = _isi_objstm(kamus, isi, sisa)
        except _BatasTerlampaui:
            temuan.add(TEMUAN_BATAS_DEKOMPRESI)
            break
        if hasil is None:
            temuan.add(TEMUAN_OBJSTM_TAK_TERBACA)
            continue
        sisa -= len(hasil)
        hasil = _normalisasi_nama(hasil)
        bagian.append(hasil)
        objek.update(_objek_dalam_objstm(kamus, hasil))

    teks = b"\n".join(bagian)
    if _RE_ENCRYPT.search(teks):
        temuan.add(TEMUAN_TERENKRIPSI)
    temuan.update("/" + m.group(1).decode() for m in _RE_TERLARANG.finditer(teks))
    if _open_action_berbahaya(teks, objek):
        temuan.add("/OpenAction")
    return sorted(temuan)
