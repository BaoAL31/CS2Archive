/* Wire format between the CS2 Vulkan capture layer and its Python drainer.
 *
 * Frames travel down a FIFO: the layer writes one fixed-size record per
 * captured frame, the drainer reads exactly that many bytes. A FIFO (not
 * shared memory) because the game runs inside Steam's pressure-vessel
 * container — /dev/shm is private there — and because a blocking pipe is the
 * backpressure we want: the game cannot run ahead of the encoder by more than
 * the pipe buffer, and no frame is ever dropped.
 *
 *   CS2ARCHIVE_FRAMECAP_FIFO   drainer -> layer : frame records
 *   CS2ARCHIVE_FRAMECAP_CTL    layer <- drainer : 1 byte '1' = capture on,
 *                                                 '0' = capture off
 *   CS2ARCHIVE_FRAMECAP_MODE   "capture" | "probe"
 *   CS2ARCHIVE_FRAMECAP_LOG    diagnostics log path
 */
#ifndef FRAMECAP_PROTO_H
#define FRAMECAP_PROTO_H

#include <stdint.h>

#define FRAMECAP_FRAME_MAGIC 0x57415246u /* 'FRAW' little-endian */
#define FRAMECAP_FRAME_HEADER_BYTES 40u
#define FRAMECAP_ENV_FIFO "CS2ARCHIVE_FRAMECAP_FIFO"
#define FRAMECAP_ENV_CTL "CS2ARCHIVE_FRAMECAP_CTL"
#define FRAMECAP_ENV_MODE "CS2ARCHIVE_FRAMECAP_MODE"
#define FRAMECAP_ENV_LOG "CS2ARCHIVE_FRAMECAP_LOG"

#define FRAMECAP_CTL_ON '1'
#define FRAMECAP_CTL_OFF '0'

/* Why the layer is not capturing (diagnostic; the drainer fails loudly). */
#define FRAMECAP_OK 0u
#define FRAMECAP_E_NO_FIFO 1u
#define FRAMECAP_E_BROKEN_PIPE 2u
#define FRAMECAP_E_SIZE 3u
#define FRAMECAP_E_VULKAN 4u
#define FRAMECAP_E_STALLED 5u

struct framecap_frame_header {
    uint32_t magic;
    uint32_t bytes; /* payload bytes that follow this header */
    uint64_t frame_id;
    int64_t mono_ns;
    uint32_t width;
    uint32_t height;
    uint32_t vk_format;
    uint32_t pad;
};

#endif /* FRAMECAP_PROTO_H */
