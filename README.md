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
                     │ motion  │  ffmpeg scene-detect, burst 20 s
                     └─────────┘
```

## Fitur

| Fitur | Cara kerja |
|---|---|
| **Live view** | go2rtc **MSE over WebSocket**, transcode H.264 sekali di server. Latensi ~0.1 s, bukan 3–10 s seperti HLS. |
| **Rekam ke HDD** | Segmentasi 2 menit, `-c:v copy` (nol transcode, HEVC asli). Retensi 14 hari, berhenti kalau sisa disk < 15 GB. |
| **PTZ** | Pan/tilt/zoom lewat API lokal kamera (`/api/ptz/{dir}`). |
| **Deteksi gerak** | ffmpeg `scene` filter lokal, burst 20 detik. Tidak butuh cloud. |
| **Akses publik** | nginx + Cloudflare Tunnel. Panel di balik HTTP Basic auth. |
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
| `/api/ptz/<arah>` | `up` `down` `left` `right` `stop`, `?ms=2000&speed=6` |
| `/api/recordings` | Daftar rekaman |
| `/rec/<file>` | File rekaman langsung (Range) |
| `/play/<file>` | Playback hasil transcode |
| `/hls/stream.m3u8` | Fallback HLS (on-demand) |
| `/go2rtc/api/ws?src=h6c_mse` | WebSocket MSE (Basic auth) |

## Diagnosa

`tools/` berisi alat ukur yang dipakai untuk membuktikan di mana masalahnya
berada. Semua membaca kredensial dari environment:

```bash
export CCTV_USER=admin CCTV_PASS=... CCTV_HOST=cctv.example.com
python3 tools/pub_ws.py 200      # WebSocket publik tahan berapa lama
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
