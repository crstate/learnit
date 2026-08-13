FROM python:3.12-slim AS ffmpeg-builder

ARG FFMPEG_VERSION=7.1.1
RUN apt-get update \
    && apt-get install --no-install-recommends -y build-essential ca-certificates curl xz-utils \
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
       --disable-x86asm \
       --enable-small \
       --enable-ffmpeg \
       --enable-protocol=file \
       --enable-demuxer=matroska,avi,mpegts,mpegvideo \
       --enable-muxer=mp4 \
       --enable-parser=aac,h264,hevc,mpeg4video,mpegaudio,mpegvideo \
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

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser VERSION ./VERSION
COPY --chown=appuser:appuser app ./app

USER appuser
EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
