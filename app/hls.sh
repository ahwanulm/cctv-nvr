#!/bin/sh
# Persistent HLS muxer: HEVC (camera) -> H.264 baseline (browser-safe).
# Writes a rolling playlist to $HLS_DIR.
HLS_DIR="${HLS_DIR:-/run/cctv-hls}"
SRC="${SRC:-rtsp://127.0.0.1:8554/h6c_sub}"

mkdir -p "$HLS_DIR"
rm -f "$HLS_DIR"/seg*.ts "$HLS_DIR"/index.m3u8

exec /usr/bin/ffmpeg -hide_banner -loglevel warning \
    -rtsp_transport tcp -fflags nobuffer -flags low_delay \
    -i "$SRC" \
    -an \
    -c:v libx264 -preset ultrafast -tune zerolatency \
    -profile:v baseline -level 3.1 \
    -vf "scale=854:-2,fps=10" \
    -b:v 600k -maxrate 700k -bufsize 1200k \
    -g 10 -keyint_min 10 -sc_threshold 0 \
    -f hls \
    -hls_time 1 \
    -hls_list_size 6 \
    -hls_flags delete_segments+omit_endlist+independent_segments+temp_file \
    -hls_delete_threshold 2 \
    -hls_segment_type mpegts \
    -hls_segment_filename "$HLS_DIR/seg%03d.ts" \
    "$HLS_DIR/index.m3u8"
