ARG BASE_IMAGE=ubuntu:24.04
FROM ${BASE_IMAGE} AS kernel

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        gcc-i686-linux-gnu binutils-i686-linux-gnu python3 make cpp \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY third_party/linux-0.11 /src/linux
COPY host/gen_agentd.py host/gen_agentos.py host/minix_install.py /src/
RUN python3 /src/gen_agentd.py /tmp/agentd \
    && python3 /src/gen_agentos.py /tmp/agentos \
    && python3 /src/minix_install.py /src/linux/hdc-0.11.img /bin/agentd /tmp/agentd \
    && python3 /src/minix_install.py /src/linux/hdc-0.11.img /bin/agentos /tmp/agentos \
    && python3 /src/minix_install.py --profile /src/linux/hdc-0.11.img \
    && make -C /src/linux \
        CC=i686-linux-gnu-gcc \
        AS=i686-linux-gnu-as \
        LD=i686-linux-gnu-ld \
        AR=i686-linux-gnu-ar \
        NM=i686-linux-gnu-nm \
        STRIP=i686-linux-gnu-strip \
        OBJCOPY=i686-linux-gnu-objcopy \
    && mkdir -p /images \
    && cp /src/linux/Image /src/linux/hdc-0.11.img /images/

ARG BASE_IMAGE=ubuntu:24.04
FROM ${BASE_IMAGE} AS runtime

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 qemu-system-x86 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=kernel /images /images
COPY host /opt/agentos/host
COPY skills /opt/agentos/skills
COPY docker/guest-entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

WORKDIR /opt/agentos
ENV IMAGE_DIR=/images \
    GUEST_HOST=guest \
    PYTHONUNBUFFERED=1
ENTRYPOINT ["/entrypoint.sh"]
