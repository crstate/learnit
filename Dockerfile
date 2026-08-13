FROM python:3.12-slim AS ffmpeg-builder

ARG FFMPEG_VERSION=7.1.1
RUN apt-get update \
    && apt-get install --no-install-recommends -y \
       ca-certificates curl gcc libc6-dev libx264-dev make nasm pkg-config xz-utils \
    && rm -rf /var/lib/apt/lists/*
RUN curl --fail --location --silent --show-error --retry 5 --retry-all-errors \
       "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" -o /tmp/ffmpeg.tar.xz \
    && tar -xf /tmp/ffmpeg.tar.xz -C /tmp \
    && cd "/tmp/ffmpeg-${FFMPEG_VERSION}" \
    && ./configure \
       --prefix=/opt/ffmpeg \
       --disable-everything \
       --disable-autodetect \
       --disable-doc \
       --disable-debug \
       --disable-network \
       --enable-small \
       --enable-gpl \
       --enable-libx264 \
       --enable-ffmpeg \
       --enable-ffprobe \
       --enable-protocol=file,pipe \
       --enable-demuxer=mov,matroska,avi,ogg,mpegts,mpegvideo,mpegps \
       --enable-muxer=mp4 \
       --enable-decoder=h264,hevc,mpeg1video,mpeg2video,mpeg4,vp8,vp9,theora,av1,mjpeg,msmpeg4v1,msmpeg4v2,msmpeg4v3,vc1,wmv1,wmv2,wmv3,aac,ac3,eac3,alac,flac,mp2,mp3,opus,vorbis,pcm_s16le,pcm_s24le,pcm_s16be,pcm_s24be,pcm_f32le,ass,ssa,subrip,text,movtext,webvtt \
       --enable-encoder=libx264,aac,movtext \
       --enable-filter=aresample,scale,format \
       --enable-parser=aac,av1,h264,hevc,mpeg4video,mpegaudio,mpegvideo,opus,vp8,vp9 \
       --enable-bsf=aac_adtstoasc,extract_extradata \
    && make -j"$(nproc)" \
    && make install \
    && rm -rf "/tmp/ffmpeg-${FFMPEG_VERSION}" /tmp/ffmpeg.tar.xz

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data

WORKDIR /opt/learnit

RUN addgroup --gid 1000 appuser \
    && adduser --disabled-password --gecos "" --uid 1000 --gid 1000 appuser

COPY --from=ffmpeg-builder /opt/ffmpeg/bin/ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg-builder /opt/ffmpeg/bin/ffprobe /usr/local/bin/ffprobe
COPY --from=ffmpeg-builder /usr/lib/x86_64-linux-gnu/libx264.so.* /usr/local/lib/
RUN ldconfig

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser VERSION ./VERSION
COPY --chown=appuser:appuser app ./app

USER appuser
EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
