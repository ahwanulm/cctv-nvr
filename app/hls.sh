#!/bin/sh
# On-demand HLS muxer (fallback for browsers without MediaSource).
# Writes a rolling playlist to $HLS_DIR.
#
# The camera sends H.264 itself since it was switched from H.265 over ONVIF,
# so this only repackages (-c:v copy): no decode, no encode. It used to be a
# libx264 transcode that cost ~50% of a core while running. Segments can only
# be cut on keyframes; the substream has one every 4 s (GOP 40 at 10 fps).
HLS_DIR="${HLS_DIR:-/run/cctv-hls}"
SRC="${SRC:-rtsp://127.0.0.1:8554/h6c_sub}"

mkdir -p "$HLS_DIR"
rm -f "$HLS_DIR"/seg*.ts "$HLS_DIR"/index.m3u8

exec /usr/bin/ffmpeg -hide_banner -loglevel warning \
    -rtsp_transport tcp -fflags nobuffer -flags low_delay \
    -i "$SRC" \
    -an -c:v copy \
    -f hls \
    -hls_time 4 \
    -hls_list_size 5 \
    -hls_flags delete_segments+omit_endlist+independent_segments+temp_file \
    -hls_delete_threshold 2 \
    -hls_segment_type mpegts \
    -hls_segment_filename "$HLS_DIR/seg%03d.ts" \
    "$HLS_DIR/index.m3u8"
