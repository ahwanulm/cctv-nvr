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
| **Live view** | go2rtc **MSE over WebSocket**, transcode H.264 sekali di server. Latensi ~0.1 s, bukan 3–10 s seperti HLS. |
| **Rekam ke HDD** | Segmentasi 2 menit, `-c:v copy` (nol transcode, HEVC asli). Retensi 14 hari, berhenti kalau sisa disk < 15 GB. |
| **PTZ** | **ONVIF langsung di LAN** lewat daemon socket (`/api/ptz/{dir}`), ~60 ms per perintah. Tekan-tahan untuk bergerak. |
| **Deteksi gerak** | Selisih piksel lokal (160×90 grey, 10 fps) dengan gerbang *fill* + konfirmasi jendela. Foto bukti dari ring muxer, bukan snapshot on-demand. |
| **Akses publik** | nginx + Cloudflare Tunnel (**HTTP/2**, bukan QUIC). Panel di balik HTTP Basic auth. |
| **Playback** | Transcode on-demand HEVC → H.264 dengan cache 8 GB, agar browser bisa memutar rekaman. |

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
| `/api/recordings` | Daftar rekaman |
| `/rec/<file>` | File rekaman langsung (Range) |
| `/play/<file>` | Playback hasil transcode |
| `/hls/stream.m3u8` | Fallback HLS (on-demand) |
| `/go2rtc/api/ws?src=h6c_mse` | WebSocket MSE (Basic auth) |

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
