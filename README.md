# RAWm Mouse Battery Tray

Aplikasi ikon area sistem (system tray) Windows untuk menampilkan **persentase
baterai asli mouse RAWm** (vendor HID `0x1915`) dan memperbaruinya otomatis
setiap 30 menit. Sebelum polling, aplikasi memeriksa apakah perangkat RAWm
sedang dipakai aplikasi lain (tab WebHID di Chrome/Edge/RAWm HUB, atau proses
lain yang memegang handle HID). Jika sedang dipakai, polling **ditunda** dan
tidak ada report HID yang dikirim sampai perangkat bebas.

> Tidak resmi / tidak berafiliasi dengan RAWm. Protokol direkonstruksi dari
> RAWm HUB Web dan diverifikasi silang dengan proyek `rawm-control` dan
> `rawm_battery`. Tidak ada data simulasi: angka yang ditampilkan hanya berasal
> dari jawaban nyata perangkat (JSON `CMD_QUERY_RESULT` atau notifikasi baterai).

## Fitur

- Angka persen besar di ikon tray:
  - hijau `>= 40%`, kuning `>= 30%`, merah `< 30%`,
  - biru + ikon petir saat sedang mengisi daya (`chr = 1`),
  - abu-abu `?` sebelum ada data asli.
- Poll baterai tiap **30 menit** (bisa diubah dengan `--interval`).
- Deteksi "perangkat sedang dipakai" sebelum tiap poll; saat sibuk poll
  ditunda dan dicek ulang tiap **60 detik** (bisa diubah `--busy-retry`) tanpa
  mengirim report HID apa pun.
- Jika mouse tidak menjawab (tidur/off) atau perangkat tidak ditemukan, coba
  lagi tiap **5 menit** (bisa diubah `--error-retry`).
- Tooltip menampilkan nama mouse, persen, status pengisian, waktu pembaruan,
  jadwal poll berikutnya, dan status `DITUNDA` bila perangkat sedang dipakai.
- Menu klik kanan: status, **Refresh sekarang** (klik kiri ikon juga), **Mulai
  dengan Windows** (per-user, `HKCU\...\Run`), info versi, **Keluar**.
- Notifikasi Windows saat baterai lemah (`< 20%` dan tidak sedang mengisi).
- Hanya satu instance yang boleh berjalan.
- Bisa dijalankan langsung sebagai `dist\RAWm.Mouse.Battery.exe` (tanpa
  konsol) atau dari source dengan `run_tray.bat`.

## Isi folder

| File | Keterangan |
|---|---|
| `rawm_mouse.py` | Protokol RAWm (encoder/decoder frame, reassembly), enumerasi perangkat, probe sibuk, `read_battery()`, CLI diagnosa |
| `tray_app.py` | Ikon tray, menu, penjadwal poll, notifikasi, entrypoint |
| `win_utils.py` | Autostart registry HKCU, single-instance mutex |
| `tests/test_protocol.py` | Unit test protokol, parser, alur `read_battery` dengan HID tiruan |
| `tests/test_tray.py` | Unit test ikon, state monitor, penjadwalan, menu |
| `run_tray.bat` | Launcher source (pakai `pythonw.exe` dari `.venv`) |
| `build.bat` | Bangun ulang `dist\RAWm.Mouse.Battery.exe` (PyInstaller onefile) |
| `requirements.txt` | Dependensi runtime (`hidapi`, `pystray`, `Pillow`) |
| `dist\RAWm.Mouse.Battery.exe` | Hasil build standalone |
| `assets\rawm.ico` | Ikon exe |

## Menjalankan

Langsung dari exe:

```powershell
.\dist\RAWm.Mouse.Battery.exe
```

Atau dari source:

```powershell
.\run_tray.bat
# atau:
.\.venv\Scripts\pythonw.exe .\tray_app.py
```

Argumen `tray_app.py` / exe:

| Argumen | Default | Arti |
|---|---|---|
| `--interval MENIT` | `30` | Interval poll sukses |
| `--busy-retry DETIK` | `60` | Interval cek ulang saat perangkat dipegang aplikasi lain |
| `--error-retry MENIT` | `5` | Interval coba lagi saat mouse tidak menjawab / tidak ditemukan |
| `--timeout DETIK` | `3` | Batas tunggu jawaban query HID |
| `--debug` | – | Log debug termasuk report HID mentah |
| `--console` | – | Tampilkan log ke konsol juga |

Diagnosa tanpa tray:

```powershell
.venv\Scripts\python.exe rawm_mouse.py            # baca sekali
.venv\Scripts\python.exe rawm_mouse.py --json     # hasil JSON
.venv\Scripts\python.exe rawm_mouse.py --check    # cek perangkat bebas/sibuk (exit 0=free, 2=busy, 3=tidak ada)
.venv\Scripts\python.exe rawm_mouse.py --debug    # dump report HID mentah
```

Log tray: `%LOCALAPPDATA%\RAWmTray\tray.log` (rotasi 256 KB).

## Cara deteksi "sedang dipakai"

WebHID (Chrome/Edge), RAWm HUB, atau aplikasi lain membuka koleksi vendor HID
RAWm (`usage_page 0xFF00`) dan memegang handle-nya selama sesi terhubung.
Windows mengizinkan pengecekan tanpa menyentuh perangkat:

1. `probe_path()` memanggil `CreateFileW(path, GENERIC_READ|GENERIC_WRITE,
   dwShareMode=0, ..., OPEN_EXISTING)`. Share mode `0` berarti "hanya boleh
   saya".
2. Jika berhasil: perangkat bebas → handle langsung ditutup, lalu query normal.
3. Jika gagal dengan `ERROR_SHARING_VIOLATION (32)` atau `ERROR_ACCESS_DENIED
   (5)`: perangkat sedang dipegang proses lain → `RawmBusy`, **tidak ada
   report HID yang ditulis/dibaca**; poll dijadwalkan ulang 60 detik kemudian.
4. Saat perangkat bebas lagi (mis. tab HUB/widget ditutup atau koneksi HID
   diputus), poll dijalankan segera pada pengecekan berikutnya.

Jika hidapi gagal membuka perangkat tepat setelah probe (perangkat direbut
proses lain di sela-sela), error tersebut di-probe ulang dan tetap dianggap
sibuk bila memang sedang dipegang.

## Protokol RAWm (ringkas)

- Koleksi vendor: VID `0x1915`, `usage_page == 0xFF00`, report 64 byte,
  report ID 0. Keyboard `0x2342` (Z68A) dan `0x2345` (AK60) diabaikan.
- PID receiver/dongle: `0x232a, 0x232b, 0x2335, 0x2336, 0x233b, 0x233c,
  0x2346, 0x2347, 0x234b`; mouse kabel/direct lain (mis. LEVIATHAN V4
  `0x234a`) di-query langsung.
- Report host → device (65 byte di hidapi = report ID `0x00` + 64 byte):
  - direct: `[0x00] [0x80|len] [chunk <= 63 byte] [padding]`
  - receiver: `[0x00] [0xC0|ch] [0x80|len] [chunk <= 62 byte] [padding]`, `ch = 0`
- Frame query (`CMD_QUERY = 0x01`, subtype `OS_PC = 0x03`, 13 byte, sama
  dengan `send_event_query()` di RAWm HUB Web):
  `01 0D 03 00 00 <unix_seconds 8 byte little-endian>`
- Report device → host:
  - direct: `[0x80|len] [payload...]`
  - receiver: `[0xC0|ch] [0x80|len] [payload...]` (record `[0xC0|ch] [0x40|...]`
    adalah iklan buffer receiver dan diabaikan; channel selain 0 diabaikan).
- Stream payload berisi penanda `FF FF FF FF` lalu frame
  `[cmd | (len>>8)<<4] [len & 0xFF] [subtype] [data...]`.
  - `CMD_QUERY_RESULT = 0x02`: payload adalah JSON
    `{"dn": nama, "pi": pid, "battery": persen, "chr": 0/1, "wired": 0/1, "r": firmware, ...}`.
  - `CMD_NOTIFY = 0x0B`, subtype `0x17`: `[persen, charging]` sebagai fallback.
- Default web HUB `device_info.battery = 100` **tidak pernah** ditampilkan;
  hanya nilai numerik `battery` dari JSON/notifikasi yang diterima.

## Test & build ulang

```powershell
cd rawm-tray-widget
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Build ulang exe (butuh `pyinstaller`, sudah terpasang di `.venv`):

```powershell
cmd /c build.bat
# hasil: dist\RAWm.Mouse.Battery.exe
```

## Batasan

- Hanya untuk mouse RAWm; keyboard RAWm belum didukung.
- Jika mouse tidur/mati, ia tidak menjawab query; aplikasi mencoba lagi tiap
  5 menit. Gerakkan/klik mouse agar bangun lalu pilih "Refresh sekarang".
- Selama perangkat RAWm dipegang tab WebHID / RAWm HUB yang terhubung, tray
  hanya menampilkan data terakhir dengan status `DITUNDA` di tooltip. Data baru
  muncul setelah koneksi HID di tab/aplikasi tersebut dilepas.
- Jika receiver dipakai dan mouse tidak berada di channel ESB 0, pembacaan
  bisa tidak menemukan jawaban (channel 0 adalah channel mouse yang umum).
