#pragma once
#include "venus_gralloc_policy.h"
#include <errno.h>
#include <fcntl.h>
#include <linux/dma-heap.h>
#include <stdbool.h>
#include <stdint.h>
#include <sys/ioctl.h>
#include <unistd.h>

/* Bare-metal Linux /dev/dma_heap allocator: no Android Binder/gralloc needed. */
typedef struct AHardwareBuffer AHardwareBuffer;

static inline void venus_ahb_release(AHardwareBuffer *buffer) {
    (void)buffer;
}

static inline int venus_gralloc_allocate(uint64_t bytes, bool cached, AHardwareBuffer **out) {
    if (out) *out = NULL;
    if (!bytes || bytes > UINT64_C(256) * 1024 * 1024)
        return -EINVAL;
    const char *path = cached ? "/dev/dma_heap/system" : "/dev/dma_heap/system-uncached";
    int heap = open(path, O_RDONLY | O_CLOEXEC);
    if (heap < 0 && !cached)
        heap = open("/dev/dma_heap/system", O_RDONLY | O_CLOEXEC);
    if (heap < 0)
        return -errno;
    struct dma_heap_allocation_data data = {
        .len = bytes,
        .fd_flags = O_RDWR | O_CLOEXEC,
    };
    int rc = ioctl(heap, DMA_HEAP_IOCTL_ALLOC, &data);
    int err = errno;
    close(heap);
    if (rc < 0)
        return -err;
    return (int)data.fd;
}
