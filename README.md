# CCTV NVR di STB Android (Amlogic S905X)

Mengubah STB HG680P bekas jadi NVR + web server untuk kamera Ezviz CS-H6C:
**live view latency rendah, rekam ke HDD, PTZ, deteksi gerak, dan akses publik** —
tanpa cloud Ezviz, tanpa langganan, tanpa NVR fisik.

Dijalankan di Armbian (Debian) pada STB 4-core RAM 1–2 GB. Semua komponen
open source, semua rekaman tetap di HDD lokal.

```
┌──────────┐  RTSP   ┌─────────┐  H.264 MSE   ┌────────┐
│ Ezviz    │────────▶│ go2rtc  │─────────────▶│ Browser│  latency ~0.1 s
│ CS-H6C   │  2 sesi │         │  WebSocket   └────────┘
└──────────┘         └────┬────┘
                          │ RTSP copy
                          ▼
                     ┌─────────┐      ┌──────────┐
                     │recorder │─────▶│ HDD /mnt │
                     └─────────┘      └──────────┘
                     ┌─────────┐
                     │ motion  │  selisih piksel + gerbang fill
                     └────┬────┘
                          │ ring 2 fps
                          ▼
                  motion/.latest.jpg  (foto bukti instan)

 PTZ: panel ──unix socket──▶ ptzd.py ──ONVIF/HTTP LAN──▶ kamera
      (cloud Ezviz membalas "sukses" tanpa menggerakkan apa pun)
```

## Fitur

| Fitur | Cara kerja |
|---|---|
| **Live view** | go2rtc **MSE over WebSocket**, H.264 kamera di-relay tanpa transcode. **HD** 2304×1296 / **SD** 768×432. Latensi ~0.1 s. |
| **Rekam ke HDD** | Segmentasi 2 menit, `-c:v copy` (nol transcode, H.264 asli kamera). Retensi 14 hari, hapus darurat kalau sisa disk < 15 GB. |
| **Putar ulang** | Rekaman diputar **langsung** di browser (tanpa konversi, bisa di-seek), dan klip berikutnya dimuat di elemen video kedua sehingga satu hari berjalan **tanpa jeda** seperti NVR. Klip HEVC lama masih dikonversi sekali (cache 8 GB). |
| **PTZ** | **ONVIF langsung di LAN** lewat daemon socket (`/api/ptz/{dir}`), ~60 ms per perintah. Tekan-tahan untuk bergerak. "Depan" bisa dibatalkan, catatan gerakannya tersimpan di disk. |
| **Deteksi gerak** | Selisih piksel lokal (160×90 grey, 10 fps, numpy) dengan gerbang *fill* + konfirmasi jendela. Satu decoder untuk deteksi + foto bukti. Diabaikan selama kamera diputar. Notifikasi Telegram opsional. |
| **Akses publik** | nginx + Cloudflare Tunnel (**HTTP/2**, bukan QUIC). Panel di balik HTTP Basic auth. |
| **Kesehatan** | Panel memperingatkan kalau rekaman berhenti ditulis > 5 menit, HDD tidak ter-mount / hampir penuh, kamera offline, atau deteksi mati. |

## Codec kamera: H.264, bukan H.265

Kamera ini default mengirim H.265 (HEVC). Browser tidak bisa memutarnya, jadi
dulu setiap live view dan setiap putar ulang harus dikonversi di STB — live
memakan ±1 core, dan satu klip 2 menit butuh ±2,5 menit untuk siap. ONVIF
Media2 kamera ternyata menawarkan H.264 juga (Baseline/Main/High, bitrate
256–1536 kbit/s sama dengan H.265), jadi kedua encoder dipindah ke H.264
dengan bitrate, resolusi, fps dan GOP yang sama persis:

    set -a; . /opt/cctv/camera.env; set +a
    python3 tools/onvif_codec.py show
    python3 tools/onvif_codec.py set H264     # backup ke /opt/cctv/backup/encoder-config.xml
    python3 tools/onvif_codec.py restore      # kembali ke H.265

Terukur setelahnya: load box 0,67 (sebelumnya 4,5–9), `/play/` menjawab dalam
10 ms, live HD/SD tanpa ffmpeg sama sekali. Harganya: pada bitrate yang sama
H.264 sedikit lebih kasar saat banyak gerakan. Kalau kamera dikembalikan ke
H.265, `h6c_mse` di `go2rtc.yaml` harus kembali ke `ffmpeg:...#video=h264`.

## Kenapa arsitekturnya begini

Beberapa keputusan ini bukan pilihan gaya, tapi hasil dari bug yang sudah
dibuktikan dengan pengukuran. Semuanya penting kalau kamu memodifikasi sistem:

**Kamera hanya menerima 2 sesi RTSP.** Sesi #1 untuk rekaman full-res,
sesi #2 untuk substream. Semua konsumen lain (live view, deteksi gerak) **wajib**
mengambil dari server RTSP go2rtc sendiri (`rtsp://127.0.0.1:8554/...`), bukan
dari kamera. Menambah sesi ketiga ke kamera akan ditolak, atau lebih buruk:
diam-diam merusak dua sesi lain (video rusak + detektor gerak berhenti).

**Live view memakai MSE, bukan HLS.** HLS punya latensi 3–10 detik karena
segmentasi. MSE mengirim fragmen fMP4 tiap ~0.1 detik lewat WebSocket.

**HLS dibuat on-demand.** Muxer HLS memakan ~50% satu core 24/7 walau tidak ada
penonton. Di box 4-core yang juga menjalankan rekaman + encoder MSE, itu
membuat live view tersendat. `web.py` menyalakannya saat ada request `/hls/`
dan mematikannya setelah 120 detik idle.

Konsekuensinya, permintaan HLS pertama setelah idle membalas `503` selama
beberapa detik sampai segmen pertama tertulis (±10 detik total), lalu `200`.
Itu normal. Jangan menyalakan muxer permanen untuk "menghilangkan" 503 — itu
mengembalikan oversubscription yang membuat live view tersendat.

**PTZ lewat ONVIF, bukan cloud.** Cloud Ezviz menjawab `meta.code=200` untuk
setiap perintah sementara gambar tidak berubah sama sekali — diukur terhadap
kontrol tanpa perintah, pan 12 detik mengubah piksel sebanyak diam. ONVIF di LAN
benar-benar menggerakkan motor. Satu perangkap penting: `ContinuousMove` **tidak
boleh** menyertakan elemen `<Zoom>`, karena kamera ini tidak punya zoom space dan
menolak seluruh perintah dengan `ter:SpaceNotSupported` (HTTP 500).

**Deteksi gerak memakai selisih piksel, bukan filter `scene`.** `scene` bernilai
~1.0 pada frame pertama setiap koneksi (keyframe HEVC), sehingga setiap reconnect
menghasilkan gerakan palsu, dan untuk orang yang berjalan pelan nilainya
mendekati nol. Selisih piksel memberi dua angka yang bisa dikalibrasi: *ratio*
(berapa persen frame berubah) dan *fill* (seberapa padat perubahan itu). Subjek
nyata punya fill ≈ 0.5, bintik noise ≈ 0.01 — terpisah 35×.

**Foto bukti diambil dari ring muxer.** `/api/frame.jpeg` butuh 1–5 detik karena
harus menyalakan consumer dan menunggu keyframe. Satu muxer kecil yang terus
menulis `.latest.jpg` pada 2 fps membuat foto bukti hanya perlu disalin: 5–47 ms,
umur ≤ 0.5 s.

## Instalasi

Kebutuhan: Armbian/Debian di STB, HDD ter-mount, kamera Ezviz dengan RTSP aktif.

```bash
git clone https://github.com/<user>/<repo>.git cctv
cd cctv
cp .env.example .env
$EDITOR .env          # isi IP kamera, password RTSP, password panel
sudo ./install.sh
```

`install.sh` akan: memasang dependensi, mengunduh binary go2rtc sesuai arsitektur,
merender `go2rtc.yaml` dari template, membuat htpasswd nginx, memasang unit
systemd, dan menyalakan semua layanan.

Aktifkan **LAN Live View** di aplikasi Ezviz dulu, lalu set *verification code* —
itu yang jadi password RTSP (`CAM_PASS`).

### Cloudflare Tunnel (akses publik)

```bash
cloudflared tunnel login
cloudflared tunnel create cctv
cloudflared tunnel route dns cctv cctv.example.com
```

Tambahkan ke `/etc/cloudflared/config.yml`:

```yaml
ingress:
  - hostname: cctv.example.com
    service: http://127.0.0.1:80
  - service: http_status:404
```

Lalu `systemctl enable --now cloudflared`.

**Wajib: `--protocol http2`.** Dengan QUIC (default) tunnel putus-terputus di
banyak jalur ISP, dengan log `failed to accept QUIC stream: timeout`. Ubah
`ExecStart` di unit cloudflared menjadi:

```ini
ExecStart=/usr/bin/cloudflared --no-autoupdate --protocol http2 --config /etc/cloudflared/config.yml tunnel run
```

### Jeda di awal itu normal

WebSocket MSE yang baru dibuka selalu punya satu jeda 4–5 detik saat keyframe
pertama terbentuk. Yang perlu dicurigai hanya jeda **di tengah** streaming.
Diukur pada box ini: 700 detik, 6 956 fragmen lokal / 6 959 publik, tidak putus,
satu-satunya jeda di detik ke-4,7 pada kedua jalur sekaligus.

### Kalau live view tersendat, tentukan dulu siapa yang salah

Membuka layar dan menebak tidak berguna. Jalankan `tools/gap_attrib.py`: skrip
itu membuka **dua** WebSocket sekaligus — satu ke nginx di LAN, satu lewat
hostname publik — dari satu proses, jadi waktunya sebanding. Kalau keduanya
berhenti pada detik yang sama, yang tersendat adalah kamera (keyframe HEVC,
koneksi putus sendiri). Kalau hanya jalur publik yang berhenti, barulah
tunnel/nginx disalahkan.

```bash
python3 tools/gap_attrib.py 300
```

## Deploy perubahan

```bash
# .env: DEPLOY_HOST=root@192.168.1.50
./scripts/deploy.sh
```

Skrip ini cek sintaks Python, mem-backup `web.py` di box, menyalin kode, dan
merestart layanan. Secret di box tidak disentuh.

## Endpoint

| Path | Keterangan |
|---|---|
| `/` | Panel web (Basic auth) |
| `/api/status` | Status sistem, kamera, motion |
| `/api/ptz/<arah>` | `up` `down` `left` `right` `center` `stop`, `?ms=2000&speed=6` |
| `/api/ptz/<arah>?hold=1` | mulai bergerak, tetap bergerak sampai `/api/ptz/stop` |
| `/api/recordings` | Daftar rekaman terbaru (`?limit=`) |
| `/api/recordings?day=YYYY-MM-DD` | Semua segmen satu hari, dengan jam mulai (dari nama file) |
| `/api/days` | Hari yang punya rekaman/gerakan, dengan jumlahnya |
| `/api/events?day=YYYY-MM-DD&limit=` | Event gerak satu hari |
| `/rec/<file>` | File rekaman langsung (Range) |
| `/play/<file>` | Playback hasil transcode |
| `/hls/stream.m3u8` | Fallback HLS (on-demand) |
| `/go2rtc/api/ws?src=h6c_mse` | WebSocket MSE (Basic auth, hanya dari origin panel) |

Hanya WebSocket go2rtc yang dibuka lewat nginx; path `/go2rtc/` lainnya 404.
API go2rtc lengkap memberi password RTSP kamera (`/api/config`) dan menerima
sumber `exec:` (menjalankan perintah sebagai root), jadi jangan pernah membukanya.
POST ke panel juga ditolak kalau `Origin` bukan host panel sendiri (CSRF), dan
panel menolak semua request kalau `CCTV_PASS` kosong. Untuk uji lokal tanpa
password, set `CCTV_NO_AUTH=1` secara eksplisit.

## Konfigurasi detektor gerak

Nilai default sudah dikalibrasi pada kamera ini (160×90 grey, `DELTA=18`, 10 fps):

| Variabel | Nilai | Keterangan |
|---|---|---|
| `FPS` | 10 | `fps=5` hanya memberi 3,83 fps nyata; 10 memberi 8,56 fps dengan CPU sama |
| `TRIG` | 0.0025 | ~9× noise floor (p99 0.00028) |
| `MIN_FILL` | 0.10 | subjek 0.5, bintik noise 0.01 |
| `CONFIRM_FRAMES` / `CONFIRM_WINDOW` | 4 / 15 | 4 frame kandidat dalam 1,5 detik |
| `RISE_MULT` / `RISE_FRAMES` | 6.0 / 2 | jalur kedua untuk lonjakan kuat |
| `SCENE_RATIO` / `SCENE_FILL` | 0.25 / 0.85 | scene-change dibuang |
| `WARMUP_FRAMES` | 6 | buang frame awal tiap koneksi |
| `COOLDOWN` | 20 s | jarak antar event tersimpan |

Kalau `FPS` diubah, `TRIG` dan `MIN_FILL` **harus dikalibrasi ulang**: pada 10 fps
pergeseran antar-frame separuh, sehingga rasio orang ikut turun.

`MOTION_DEBUG=1` mencetak rasio dan fill tertinggi tiap detik — pakai itu untuk
kalibrasi, jangan menebak.

## Diagnosa

`tools/` berisi alat ukur yang dipakai untuk membuktikan di mana masalahnya
berada. Semua membaca kredensial dari environment:

```bash
export CCTV_USER=admin CCTV_PASS=... CCTV_HOST=cctv.example.com
python3 tools/pub_ws.py 200      # WebSocket publik tahan berapa lama
python3 tools/gap_attrib.py 300  # siapa yang jeda: kamera atau tunnel
python3 tools/tfdt_cont.py       # timeline media kontinu atau melompat
python3 tools/ping_test.py       # apakah go2rtc menjawab ping
node tools/plain_longrun.js      # panel asli, ukur freeze sungguhan
node tools/raw_ws.js             # WebSocket polos, tanpa video
node tools/test_freeze.js        # deteksi frame beku via hash screenshot
```

Aturannya: **jangan menyimpulkan dari instrumentasi**. Mengganti konstruktor
`MediaSource` pernah menghasilkan error palsu `isTypeSupported is not a function`
yang membuat seluruh pengukuran menyesatkan. Patch prototipe saja, atau jangan
instrumentasi sama sekali.

## Jebakan yang sudah menelan waktu

Dikumpulkan di sini supaya tidak terulang.

1. **Codec string harus cocok.** go2rtc meng-encode H.264 High profile level 4.1
   = `avc1.640029`. Mengumumkan `avc1.42E01E` (Baseline 3.0) membuat decoder
   menolak slice tepat saat bitrate naik — gambar membeku ketika ada gerakan.

2. **Jangan pernah membuang fragmen WebSocket.** Setiap fragmen adalah potongan
   satu timeline fMP4 kontinu. `if(queue.length > 12) queue.shift()` terlihat
   seperti cara membatasi latensi, tapi sebenarnya meninggalkan lubang. Decoder
   berhenti di lubang itu dengan buffer penuh dan **tidak pernah pulih** — inilah
   "freeze sepersekian detik" yang paling sulit dicari.

3. **`play()` harus diulang.** Autoplay ditolak saat elemen belum punya data,
   dan itulah kondisi tepat di `sourceopen`. Satu `play()` saja membuat
   `currentTime` tertahan di 0 selamanya sementara buffer tumbuh normal.

4. **`currentTime` mundur ke 0 ≠ timeline rusak.** Setiap reconnect memulai
   timeline baru, jadi angka itu wajar. Selalu verifikasi dugaan "timeline
   melompat" dengan tfdt di sisi server sebelum menyalahkan server.

5. **Chromium headless menutup WebSocket tanpa sebab.** Teramati `code=1005`
   dan `1006` di Chromium headless sementara klien Python melalui URL publik yang
   sama bertahan 200 detik. Jangan pakai headless untuk uji kestabilan socket
   jangka panjang — atau setidaknya jangan ambil kesimpulan darinya.

6. **Trim buffer jangan menyentuh posisi putar.** Memangkas dekat playhead
   membuat browser melompat. Pangkas hanya data yang sudah jauh dilewati.

7. **Latensi dikoreksi dengan `playbackRate`, bukan `seek`.** Seek selalu
   terlihat sebagai lompatan. Dua konstanta yang saling bertentangan
   (`KEEP_BUFFER=2.0` vs `DRIFT_MAX=1.0`) pernah membuat player memangkas lalu
   langsung melompat, setiap 5 detik.

8. **Cloudflare Tunnel dengan QUIC putus di jalur ISP tertentu.** Gejalanya
   `failed to accept QUIC stream: timeout` dan WebSocket putus-terputus.
   Perbaikannya `--protocol http2`, bukan menambah retry.

9. **Pipa stderr ffmpeg yang tidak dibaca mematikan detektor tanpa error.**
   Kamera terus mengirim `PPS id out of range`; pipa 64 kB penuh, ffmpeg
   memblokir, berhenti mengeluarkan frame, detektor menunggu `read()` selamanya.
   Proses tetap "hidup", nol frame, nol error. → `stderr=subprocess.DEVNULL`.

10. **`ContinuousMove` dengan `<Zoom>` ditolak seluruhnya.** Kamera H6C tidak
    punya zoom space (`DefaultContinuousZoomVelocitySpace` kosong) sehingga
    membalas `ter:SpaceNotSupported` dengan HTTP 500. Fault-nya hanya ada di body
    SOAP. Kirim `PanTilt` saja.

11. **Snapshot on-demand tertinggal 2–5 detik.** Setiap koneksi RTSP baru butuh
    ~3 detik sebelum keyframe pertama. Jangan memakainya untuk foto bukti;
    pertahankan ring muxer.

12. **Background subtraction 100× lebih buruk di kamera ini.** Noise idle
    median 0.028 vs 0.0000 untuk selisih antar-frame, karena auto-exposure
    terus memperbarui model latar. Sudah diuji, jangan diganti tanpa mengukur.

13. **Mengukur latensi deteksi dengan polling log membulatkan ke detik.**
    `ts` integer membuat setiap percobaan tampak ~2,1 detik. Ukur dengan stempel
    waktu di dalam proses: hasil sebenarnya 93–1418 ms.

14. **Event "tanpa gerakan" sering berarti ada yang menekan PTZ.** Pan lalu
    kembali memberi dua event dengan foto hampir identik. Cek
    `grep "api/ptz" /var/log/nginx/*.log` sebelum menyalahkan detektor.

15. **`SIGTERM` from systemd skips `finally`.** The detector's evidence ring is
    a child ffmpeg; relying on `try/finally` left it running after every
    `systemctl restart`, so two muxers wrote the same `.latest.jpg` at ~20% of a
    core each. Nothing errored -- the file stayed valid, only the load average
    climbed (4.40 on a 4-core box). → a `SIGTERM` handler in `main()` plus a
    sweep in `ring_start()` that kills any leftover muxer for that file, so even
    a `SIGKILL` or a crash cannot double the cost.

16. **A child process does not die with its parent -- count the real
    processes.** After any restart involving ffmpeg, check
    `ps -eo pid,args | grep ffmpeg` rather than trusting `systemctl is-active`:
    the unit can be `active` while an old worker is still doing the job.

17. **This camera has no absolute position, and every "home" it advertises is a
    no-op or a drift.** Measured, not assumed:

    | attempt | result |
    |---|---|
    | `GetNodes` spaces | only `VelocityGenericSpace`, `VelocitySpaceFOV` |
    | `AbsoluteMove` | HTTP 500 `env:Sender` "the xml format error"; with a position space, `ter:SpaceNotSupported` |
    | `GetStatus` | `PanTilt=IDLE\|MOVING` only, **no** `<tt:Position>` |
    | `HomeSupported` | `false` |
    | `GotoHomePosition` | HTTP 200, `GetStatus` never `MOVING`, picture unchanged |
    | `GotoPreset` | moves, but never lands: 0.41, 0.43, 0.49, 0.50, 0.38, 0.44 over six calls |
    | `SetPreset` with a token | 500 "the requested preset token does not exist"; without a token it assigns one, but the preset often does not survive a session drop (`GetPresets` came back empty) |
    | ISAPI (Hikvision, since Ezviz is their brand) | every `/ISAPI/...` path 404 |

    So a "look forward" button cannot be one command. `ptzd.py` keeps a ledger
    of every move since the view was saved and mirrors it in reverse; that lands
    within about one minimum move (measured 0.09–0.27 on a 0–1 scale where
    identical is 0.00 and a full pan is 0.84).

18. **The frame-difference ratio is a cliff, not a ramp -- it saturates.**
    Calibrated on this camera: identical 0.00, one 125 ms move 0.28, one 250 ms
    move 0.57, anything past ~750 ms **0.80**. Beyond roughly fifteen degrees
    every direction measures the same, so a greedy hill climb has no gradient
    and simply stalls (observed: 0.7995 → 0.7986 having accepted no move at
    all). The metric only works near home, which is exactly where the ledger
    replay leaves you.

19. **A rejected probe must be undone by mirroring, never by an opposite move.**
    Each ONVIF move has ~130 ms of dead time before the motor starts, so
    `+step, -2step, +step` does not return to where it started. A polish loop
    that "put it back" by hand walked the view from 0.26 to 0.47 while accepting
    zero improvements. Logging the probe in the ledger and mirroring it is the
    only cancellation that measured clean.

20. **Short equal-and-opposite moves do NOT cancel; long ones do.** Because the
    dead time is a fixed ~130 ms per command, it is ~6% of a 2000 ms move (which
    therefore cancels to 0.005) and well over 100% of a 125 ms move (which
    drifts monotonically, 0.40 → 0.55 over five rounds). Consequence: the polish
    step must start *large* (~700 ms) and halve, and the finest step is limited
    by that dead time -- a residual of about one step is the floor, not a bug.

21. **The ring image lags the motor by ~2.4 s.** After a 1500 ms pan the frame
    kept changing until t = 4.2 s while `GetStatus` already said `IDLE`. Any
    capture made sooner is mid-travel, which silently corrupted most
    measurements in this investigation. `_settled_gray()` therefore waits for
    two consecutive frames to agree instead of using a fixed timer.

22. **"The view is too high" was the mount, not the PTZ -- prove it before
    moving anything.** Measured the vertical brightness in eight bands,
    top->bottom: 142 166 167 154 142 131 121 112. The two brightest, most
    uniform bands are the ceiling, and they filled the upper half of the frame.
    Tilting down in 400 ms steps then moved that bias (top mean minus bottom
    mean) only from 37.4 to 25.1 and it stopped changing from +1600 ms onward,
    so the motor was already at its bottom limit. No amount of PTZ work could
    fix it; the honest fix is to clip the top of the live picture (the
    "Potong atas" button, 0/15/25/35/50%) while the recording keeps the full
    frame, because it is a separate ffmpeg pipeline.

23. **A click on an arrow must last longer than the motor's dead time.**
    The panel sent `hold=1` on `pointerdown` and `stop` on `pointerup`, so a
    normal click fired both back to back. Every ONVIF command has ~130 ms of
    dead time before the motor starts, so the move was cancelled before it ever
    began. Measured with that exact sequence the picture changed by 0.038
    (noise); with the press held for a minimum 450 ms it changes by 0.81. This
    is what "tidak mengikuti gerakan" actually was, and it is worth measuring
    the stream first: the source was a healthy 1.2 s behind live with a fragment
    every 100 ms, so nothing was wrong with the video at all.

24. **Rewriting `innerHTML` deletes the wrapper someone else is styling.**
    `startMse()` replaced `#vwrap`'s contents with a bare `<video>` and in doing
    so removed the `#vclip` div that the "Potong atas" button applied its
    transform to, so the button appeared to do nothing. Any code that rebuilds a
    container must rebuild the wrappers inside it too, and apply the current
    state afterwards. Also prefer a bottom-anchored `scale()` over a `clip-path`
    for this: clipping the top leaves a black band, scaling keeps every pixel of
    the remaining scene undistorted.

25. **Trimming 2 s behind the playhead emptied the whole SourceBuffer, and that
    was the black-then-grey picture.** This one cost the most because every
    obvious suspect measured clean: the source was 1.2 s behind live, go2rtc
    sent one init segment with zero timebase jumps and lost 0.00 s of media in
    90 s, and the real `avcC` bytes were exactly `profile_idc=100`,
    `level_idc=41` -- matching the announced `avc1.640029`. The fault was in the
    player. Instrumenting `SourceBuffer.prototype.remove` in Chrome showed:

        remove:CALL  s=0 e=6.61  before [[0, 8.8]]  currentTime 8.61
        remove:DONE             after  []            <- entire buffer gone

    After that the clock sat at 8.77 with `readyState 2` while fragments kept
    arriving from 9.9 onward -- stranded in a hole it can never bridge -- until
    the watchdog reconnected, which rebuilds the timeline and shows black then
    grey. Rule: trim only for a genuinely huge backlog (a backgrounded tab),
    cut far behind the playhead, and afterwards verify the clock is still inside
    a buffered range, jumping it to the surviving range if not. A stuck clock in
    front of buffered data is a stranded playhead, not a dead socket: rescue it
    in place instead of reconnecting.

26. **Listrik mati meninggalkan segmen yang tidak akan pernah bisa diputar.**
    MP4 baru bisa dibaca setelah ffmpeg menulis trailer (`moov`); sampai saat
    itu header `mdat` berukuran 0. Box ini tidak punya RTC berbaterai, jadi
    setelah listrik kembali jam mulai dari 1970 lalu dimajukan ke waktu
    tersimpan terakhir — tertinggal beberapa menit — sehingga nama segmen baru
    bertabrakan dengan yang lama (dua klip "14:00"). Perekam sekarang menunggu
    NTP (maks 90 detik), dan panel menandai segmen yang tidak tertutup dan sudah
    berhenti ditulis > 3 menit sebagai **tidak lengkap**, bukan "sedang direkam".

27. **Restart layanan juga bisa merusak segmen yang sedang ditulis.** Dengan
    `KillMode=control-group` systemd mengirim SIGTERM ke python dan ffmpeg
    sekaligus, dan tidak ada yang membaca pipa log ffmpeg; terukur satu dari dua
    restart meninggalkan `mdat` = 0. Sekarang `KillMode=mixed`: hanya
    `recorder.py` yang menerima sinyal, lalu ia menghentikan ffmpeg dengan SIGINT
    sambil menguras pipanya. Tiga restart uji berturut-turut: ketiganya tertutup.

28. **Folder harian dipilih sekali, padahal ffmpeg berjalan berhari-hari.**
    Semua segmen setelah tengah malam masuk folder kemarin (pagi 29 Nov ada di
    `2026-11-28`). Folder kini bagian dari pola strftime, dan perekam membuat
    folder hari ini dan besok terlebih dulu karena ffmpeg tidak bisa membuat
    direktori. Panel memilih segmen berdasarkan tanggal di NAMA file, jadi
    rekaman lama yang salah folder tetap muncul di hari yang benar.

29. **Mengecek "file sudah ditutup" dari ujung file membaca HDD habis-habisan.**
    Membaca 2 MB terakhir tiap segmen berarti >1 GB untuk satu hari dan
    request > 60 detik; berjalan ke `moov` di ujung tetap 18 detik karena seek
    acak. Ukuran `mdat` di awal file sudah cukup (ditulis hanya saat ditutup):
    satu hari kini ~1 detik.

30. **Putar ulang dari main stream terlalu lambat untuk box ini.** Transcode
    2304×1296 HEVC berjalan ~0,85× waktu nyata saat live view aktif (klip 2
    menit ≈ 2,5 menit), dan setiap klik memulai job baru yang tak pernah
    dibatalkan: terukur 4 job bersamaan, load 7,9, tak satu pun selesai.
    Dekoder HEVC hardware (`hevc_v4l2m2m`, meson) membuat ffmpeg macet di kernel
    sampai harus `kill -9` — jangan dipakai. Solusinya: perekam juga merekam
    substream ke `rec-sub/` (~90 kbit/s, ±1 GB/hari, tanpa sesi kamera
    tambahan karena dari go2rtc), dan putar ulang memakai itu: 20 detik video
    dikonversi dalam 2,7 detik, satu klip siap ±16 detik. Konversi dibatasi 1
    sekaligus, dan job yang tidak lagi ditanyakan klien selama 12 detik
    dibunuh. Nama segmen kedua stream bisa beda beberapa detik (keyframe
    masing-masing), jadi pasangannya dicari yang terdekat dalam ±10 detik.
    Klip lama tanpa pasangan substream tetap dari main stream (lambat).
    **Sejak kamera diganti ke H.264 (lihat "Codec kamera") semua ini tidak
    diperlukan untuk rekaman baru**; rekaman substream kini mati secara
    default (`REC_SUB=1` untuk menyalakan).

31. **Watchdog detektor gerak tidak pernah bisa terpicu.** `read()` memblokir
    selama ffmpeg hidup tapi diam, dan pemeriksaan di dalam loop membandingkan
    `last_frame` dengan waktu yang baru saja diset ke nilai itu. Sekarang
    thread terpisah membunuh decoder setelah 10 detik tanpa frame, sehingga
    `read()` mendapat EOF dan detektor menyambung ulang.

32. **Setiap tekanan PTZ tersimpan sebagai "gerakan".** ptzd kini menulis
    `/run/cctv-ptz/busy_until` (waktu motor + ±3 detik lag gambar) dan
    detektor mengabaikan frame sampai saat itu.

33. **Pengecekan Origin WebSocket harus memakai `$http_host`, bukan `$host`.**
    `$host` tanpa port, jadi panel yang dibuka di port selain 80/443 ditolak
    403 dan live view hitam tanpa pesan.

## Tombol "Depan" (reset PTZ)

Panel punya dua tombol di kartu PTZ:

| tombol | arti |
|---|---|
| **⟲ Depan** | kembalikan kamera ke posisi yang disimpan |
| **Simpan** | simpan posisi sekarang sebagai "depan" |

Pakai: arahkan kamera sampai menghadap depan, tekan **Simpan**, lalu kapan pun
tekan **⟲ Depan**. Status kecil di bawah tombol menampilkan selisih dari posisi
depan (0 = sama).

Kenapa bukan satu perintah kamera: lihat jebakan #17 — kamera ini tidak punya
posisi absolut sama sekali. `ptzd.py` menyimpan catatan setiap gerakan sejak
**Simpan** ditekan, lalu membalik urutannya. Karena itu:

* reset paling akurat kalau **Simpan** ditekan saat kamera memang sudah di depan
* catatan gerakan disimpan di `/opt/cctv/ptz_home.json`, jadi restart
  `cctv-ptzd` tidak lagi menghapusnya
* selama menuju depan, tombol panah ditolak dan tombol tengah berubah jadi
  **■** untuk membatalkan
* sisa selisih sekitar satu langkah motor (≈0,1–0,15) itu normal; itu batas
  mekanis, bukan kegagalan

Perintah CLI yang setara:

    ptz.py home            # kembali ke depan
    ptz.py home save       # simpan posisi sekarang
    ptz.py home status     # berapa selisihnya
    ptz.py home clear      # lupakan posisi depan

## Tombol arah PTZ: tap dan tahan

Tombol panah di panel bekerja dengan cara **tekan = bergerak, lepas = berhenti**.

* **tap singkat** — tetap menggerakkan kamera. Tekanan diperpanjang otomatis ke
  450 ms, karena perintah ONVIF punya *dead time* ~130 ms sebelum motor mulai;
  lebih pendek dari itu gerakannya dibatalkan sebelum terjadi (terukur: 0,038 =
  tidak bergerak, versus 0,81 setelah diperbaiki).
* **tahan** — kamera bergerak terus sampai tombol dilepas. Daemon mengirim ulang
  perintah tiap 0,5 detik karena kamera menghentikan `ContinuousMove` sendiri
  setelah beberapa detik; tanpa itu pan terasa putus-putus.
* **berhenti sendiri di ujung** — wajar. Pan hanya punya sekitar 14–18 detik
  jarak tempuh; kalau sudah mentok, menekan lagi tidak menggerakkan apa pun.

## Potong atas (kamera terpasang terlalu tinggi)

Kalau kamera membidik terlalu ke atas, tekan **⬓ Potong atas**: 15% → 25% → 35%
→ 50% → penuh. Ini hanya memotong **tampilan**; rekaman tetap frame utuh.

Alasannya terukur: kecerahan delapan baris dari atas ke bawah 142 166 167 154 142
131 121 112 — langit-langit yang terang memenuhi separuh atas. Menekan tilt ke
bawah 3,2 detik hanya menggeser selisih itu dari 37 ke 25 lalu berhenti berubah,
jadi motor sudah di batas bawah dan penyebabnya posisi pemasangan, bukan PTZ.

## Spesifikasi yang dipakai

| | |
|---|---|
| STB | Amlogic S905X, 4 core, Armbian |
| Kamera | Ezviz CS-H6C, `2304x1296@15` (main) / `768x432@10` (sub) |
| Kodek | HEVC main, H.264 high 4.1 untuk browser |
| Rekaman | 2 menit/segmen, ~8–13 MB, retensi 14 hari |
| MSE | `-g 50 -preset superfast -tune zerolatency`, ~0.1 s/fragmen |

## Lisensi

MIT.
