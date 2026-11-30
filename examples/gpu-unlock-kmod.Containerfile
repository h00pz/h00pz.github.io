ARG DTK
FROM ${DTK} AS builder
ARG KVER
WORKDIR /build
RUN git clone --depth 1 https://github.com/Zagitta/gpu-unlock
COPY apply-patch.py /tmp/apply-patch.py
RUN python3 /tmp/apply-patch.py /build/gpu-unlock/kernel/gpu_unlock
RUN grep -q 'char \*targets = "all"' /build/gpu-unlock/kernel/gpu_unlock/main.c
RUN make -C /build/gpu-unlock/kernel/gpu_unlock KDIR=/usr/src/kernels/${KVER}
RUN modinfo /build/gpu-unlock/kernel/gpu_unlock/gpu_unlock.ko | grep vermagic
FROM registry.access.redhat.com/ubi9/ubi-minimal
ARG KVER
RUN microdnf install -y kmod && microdnf clean all
COPY --from=builder /build/gpu-unlock/kernel/gpu_unlock/gpu_unlock.ko /opt/lib/modules/${KVER}/gpu_unlock.ko
COPY firmware/ /firmware/
RUN depmod -b /opt ${KVER}
