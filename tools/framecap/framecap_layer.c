/* framecap_layer.c — take the frame CS2 actually rendered, at present time,
 * and hand it to the Python drainer through a ring file, instead of letting
 * startmovie write tens of GB of TGA files.
 *
 * This is the Linux equivalent of what HLAE's mirv_streams does on Windows:
 * grab the frame in-process and pipe it out. CS2's Vulkan rendersystem builds
 * its swapchain with VK_IMAGE_USAGE_TRANSFER_SRC_BIT (it prints "Vulkan
 * swapchain does not support VK_IMAGE_USAGE_TRANSFER_SRC_BIT. Screenshots not
 * supported." when it cannot), so a copy out of the presented image is legal.
 *
 * Loaded as an *implicit* Vulkan layer the same way CSDM injects its own
 * overlay layer: a manifest under <cs2>/game/csgo/csdm/vulkan/implicit_layer.d/
 * plus VK_ADD_IMPLICIT_LAYER_PATH and this layer's enable_environment variable.
 * Installation and teardown: cs2archive/render/framecap.py.
 *
 * Modes (CS2ARCHIVE_FRAMECAP_MODE):
 *   probe    no copies: one log line per present (frame id, monotonic
 *            timestamp, swapchain size/format, image index).
 *   capture  copy every presented frame into the ring while
 *            header->ctrl_active is 1.
 *
 * Nothing retries forever: a ring the drainer stops consuming for
 * STALL_SECONDS marks the header errored and the layer stops capturing, which
 * the drainer turns into a loud pipeline failure.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include <vulkan/vk_layer.h>
#include <vulkan/vulkan.h>

#include "framecap_conf.h"
#include "framecap_proto.h"

#define EXPORT __attribute__((visibility("default")))
#define MAX_DEVICES 8
#define MAX_QUEUES 32
#define MAX_SWAPCHAINS 8
#define MAX_SC_IMAGES 8
#define STALL_SECONDS 30

typedef struct {
    VkSwapchainKHR sc;
    uint32_t width;
    uint32_t height;
    VkFormat fmt;
    uint32_t image_count;
    VkImage images[MAX_SC_IMAGES];
} sc_state;

typedef struct {
    VkDevice dev;
    PFN_vkGetDeviceProcAddr next_gdpa;
    PFN_vkCreateSwapchainKHR pCreateSwapchainKHR;
    PFN_vkDestroySwapchainKHR pDestroySwapchainKHR;
    PFN_vkGetSwapchainImagesKHR pGetSwapchainImagesKHR;
    PFN_vkQueuePresentKHR pQueuePresentKHR;
    PFN_vkGetDeviceQueue pGetDeviceQueue;
    PFN_vkQueueWaitIdle pQueueWaitIdle;
    PFN_vkCreateBuffer pCreateBuffer;
    PFN_vkGetBufferMemoryRequirements pGetBufferMemoryRequirements;
    PFN_vkAllocateMemory pAllocateMemory;
    PFN_vkBindBufferMemory pBindBufferMemory;
    PFN_vkMapMemory pMapMemory;
    PFN_vkCreateCommandPool pCreateCommandPool;
    PFN_vkAllocateCommandBuffers pAllocateCommandBuffers;
    PFN_vkResetCommandBuffer pResetCommandBuffer;
    PFN_vkBeginCommandBuffer pBeginCommandBuffer;
    PFN_vkEndCommandBuffer pEndCommandBuffer;
    PFN_vkCmdPipelineBarrier pCmdPipelineBarrier;
    PFN_vkCmdCopyImageToBuffer pCmdCopyImageToBuffer;
    PFN_vkQueueSubmit pQueueSubmit;
    PFN_vkCmdCopyImageToBuffer pChainedCmdCopyImageToBuffer;
    /* Vulkan 1.3 / KHR copy_commands2 variant. CS2 asks the loader for this
     * one (the 1.0 entry point is never resolved), which is why the layer sat
     * at "device created" and never saw a single movie frame (2026-12-06). */
    PFN_vkCmdCopyImageToBuffer2 pChainedCmdCopyImageToBuffer2;
    uint64_t engine_copies;
    PFN_vkCreateFence pCreateFence;
    PFN_vkWaitForFences pWaitForFences;
    VkBuffer readback;
    VkDeviceMemory readback_mem;
    void *readback_map;
    VkCommandPool pool;
    VkCommandBuffer cmd;
    VkFence fence;
    uint32_t width;
    uint32_t height;
    int ready;
    int failed;
    uint64_t frame_id;
} dev_state;

typedef struct {
    VkQueue queue;
    dev_state *dev;
} queue_entry;

static struct {
    PFN_vkGetInstanceProcAddr next_gipa;
    PFN_vkGetDeviceProcAddr next_gdpa;
    PFN_vkGetPhysicalDeviceMemoryProperties gpdmp;
    VkInstance instance;
    dev_state devices[MAX_DEVICES];
    int device_count;
    queue_entry queues[MAX_QUEUES];
    int queue_count;
    uint32_t queue_family;
    sc_state swapchains[MAX_SWAPCHAINS];
    int swapchain_count;
    struct framecap_conf conf;
    int out_fd;   /* frame FIFO write end */
    int ctl_fd;   /* control FIFO read end */
    int ctl_tried;
    int capture_on;
    int movie_pending;  /* engine read a frame back since the last captured present */
    uint64_t engine_copies;
    int mode_capture;
    int log_fd;
    int announced_size_mismatch;
    uint32_t error_code;
} g;

static void log_line(const char *fmt, ...) {
    char buf[512];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof(buf) - 2, fmt, ap);
    va_end(ap);
    if (n < 0) {
        return;
    }
    if (n > (int)sizeof(buf) - 2) {
        n = (int)sizeof(buf) - 2;
    }
    buf[n++] = '\n';
    const char *path = g.conf.log[0] ? g.conf.log : getenv(FRAMECAP_ENV_LOG);
    if (!path || !*path) {
        return;
    }
    if (g.log_fd <= 0) {
        g.log_fd = open(path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
        if (g.log_fd <= 0) {
            return;
        }
    }
    if (write(g.log_fd, buf, (size_t)n) < 0) {
        /* diagnostics only: never fail a frame over logging */
    }
}

static int64_t mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + (int64_t)ts.tv_nsec;
}

static void set_error(uint32_t code) {
    if (g.error_code == 0) {
        g.error_code = code;
        log_line("cs2archive-framecap: error %u", code);
    }
    g.capture_on = 0;
}

/* --------------------------------------------------------------- output ---- */

/* Open a FIFO endpoint, waiting (bounded) for the other side to exist.
 * Returns the fd or -1. */
static int open_fifo(const char *path, int flags, int seconds) {
    if (!path || !*path) {
        return -1;
    }
    for (int attempt = 0; attempt < seconds * 100; attempt++) {
        int fd = open(path, flags | O_NONBLOCK | O_CLOEXEC);
        if (fd >= 0) {
            /* Blocking from here on: a full pipe must push back on the game
             * (that is the whole point), not silently drop frames. */
            int fl = fcntl(fd, F_GETFL, 0);
            if (fl >= 0) {
                fcntl(fd, F_SETFL, fl & ~O_NONBLOCK);
            }
            return fd;
        }
        if (errno != ENXIO && errno != EAGAIN && errno != ENOENT) {
            log_line("cs2archive-framecap: open %s failed: %s", path, strerror(errno));
            return -1;
        }
        struct timespec ts = {0, 10000000};
        nanosleep(&ts, NULL);
    }
    return -1;
}

static int open_output(void) {
    if (g.out_fd > 0) {
        return 1;
    }
    g.out_fd = open_fifo(g.conf.fifo, O_WRONLY, 20);
    if (g.out_fd < 0) {
        set_error(FRAMECAP_E_NO_FIFO);
        return 0;
    }
    g.ctl_fd = open_fifo(g.conf.ctl, O_RDONLY, 1);
    log_line("cs2archive-framecap: frame fifo open, control fifo %s",
             g.ctl_fd > 0 ? "open" : "missing");
    return 1;
}

/* The drainer drives capture on/off over a one-byte-per-change FIFO. Every
 * byte is honoured, but only the newest state matters for the next frame. */
static void poll_control(void) {
    if (g.ctl_fd <= 0) {
        if (g.ctl_tried) {
            return;
        }
        g.ctl_tried = 1;
        g.ctl_fd = open_fifo(g.conf.ctl, O_RDONLY, 1);
        if (g.ctl_fd > 0) {
            log_line("cs2archive-framecap: control fifo open");
        }
        return;
    }
    for (;;) {
        char buf[64];
        ssize_t n = read(g.ctl_fd, buf, sizeof(buf));
        if (n <= 0) {
            if (n == 0) {
                /* Writer went away: stop capturing rather than run blind. */
                log_line("cs2archive-framecap: control fifo closed, stopping capture");
                g.capture_on = 0;
                g.ctl_fd = -1;
            }
            return;
        }
        for (ssize_t i = 0; i < n; i++) {
            if (buf[i] == FRAMECAP_CTL_ON) {
                g.capture_on = 1;
            } else if (buf[i] == FRAMECAP_CTL_OFF) {
                g.capture_on = 0;
            }
        }
        if (n < (ssize_t)sizeof(buf)) {
            return;
        }
    }
}

static int write_all(const void *data, size_t bytes) {
    const uint8_t *p = (const uint8_t *)data;
    size_t left = bytes;
    while (left > 0) {
        ssize_t n = write(g.out_fd, p, left);
        if (n <= 0) {
            if (n < 0 && (errno == EINTR || errno == EAGAIN)) {
                continue;
            }
            log_line("cs2archive-framecap: frame fifo write failed: %s", strerror(errno));
            set_error(FRAMECAP_E_BROKEN_PIPE);
            return -1;
        }
        p += n;
        left -= (size_t)n;
    }
    return 0;
}

static int write_frame(dev_state *d, sc_state *si, uint32_t image_index) {
    struct framecap_frame_header hdr;
    hdr.magic = FRAMECAP_FRAME_MAGIC;
    hdr.bytes = si->width * si->height * 4u;
    hdr.frame_id = d->frame_id - 1;
    hdr.mono_ns = mono_ns();
    hdr.width = si->width;
    hdr.height = si->height;
    hdr.vk_format = (uint32_t)si->fmt;
    hdr.pad = image_index;
    if (write_all(&hdr, FRAMECAP_FRAME_HEADER_BYTES) != 0) {
        return -1;
    }
    return write_all(d->readback_map, (size_t)hdr.bytes);
}

/* ------------------------------------------------------------- vulkan ----- */

static dev_state *dev_from_handle(VkDevice device) {
    for (int i = 0; i < g.device_count; i++) {
        if (g.devices[i].dev == device) {
            return &g.devices[i];
        }
    }
    return NULL;
}

static dev_state *dev_from_queue(VkQueue queue) {
    for (int i = 0; i < g.queue_count; i++) {
        if (g.queues[i].queue == queue) {
            return g.queues[i].dev;
        }
    }
    return NULL;
}

static sc_state *sc_from_handle(VkSwapchainKHR sc) {
    for (int i = 0; i < g.swapchain_count; i++) {
        if (g.swapchains[i].sc == sc) {
            return &g.swapchains[i];
        }
    }
    return NULL;
}

static int init_readback(dev_state *d, sc_state *si, VkSwapchainKHR sc) {
    if (d->ready) {
        return 0;
    }
    if (d->failed) {
        return -1;
    }
    VkBufferCreateInfo bci = {VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO};
    bci.size = (VkDeviceSize)si->width * si->height * 4u;
    bci.usage = VK_BUFFER_USAGE_TRANSFER_DST_BIT;
    bci.sharingMode = VK_SHARING_MODE_EXCLUSIVE;
    if (d->pCreateBuffer(d->dev, &bci, NULL, &d->readback) != VK_SUCCESS) {
        goto fail;
    }
    VkMemoryRequirements req;
    d->pGetBufferMemoryRequirements(d->dev, d->readback, &req);
    if (!g.gpdmp) {
        goto fail;
    }
    /* CS2 has a single GPU; vkGetPhysicalDeviceMemoryProperties is the same
     * for every physical device, so the device's own handle is not needed. */
    VkPhysicalDeviceMemoryProperties props;
    g.gpdmp(VK_NULL_HANDLE, &props);
    uint32_t type_index = UINT32_MAX;
    const VkMemoryPropertyFlags want =
        VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT;
    for (uint32_t i = 0; i < props.memoryTypeCount; i++) {
        if ((req.memoryTypeBits & (1u << i)) &&
            (props.memoryTypes[i].propertyFlags & want) == want) {
            type_index = i;
            break;
        }
    }
    if (type_index == UINT32_MAX) {
        goto fail;
    }
    VkMemoryAllocateInfo mai = {VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
    mai.allocationSize = req.size;
    mai.memoryTypeIndex = type_index;
    if (d->pAllocateMemory(d->dev, &mai, NULL, &d->readback_mem) != VK_SUCCESS ||
        d->pBindBufferMemory(d->dev, d->readback, d->readback_mem, 0) != VK_SUCCESS ||
        d->pMapMemory(d->dev, d->readback_mem, 0, VK_WHOLE_SIZE, 0, &d->readback_map) !=
            VK_SUCCESS) {
        goto fail;
    }
    VkCommandPoolCreateInfo pci = {VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
    pci.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    pci.queueFamilyIndex = g.queue_family;
    if (d->pCreateCommandPool(d->dev, &pci, NULL, &d->pool) != VK_SUCCESS) {
        goto fail;
    }
    VkCommandBufferAllocateInfo cbi = {VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
    cbi.commandPool = d->pool;
    cbi.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    cbi.commandBufferCount = 1;
    if (d->pAllocateCommandBuffers(d->dev, &cbi, &d->cmd) != VK_SUCCESS) {
        goto fail;
    }
    VkFenceCreateInfo fci = {VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    if (d->pCreateFence(d->dev, &fci, NULL, &d->fence) != VK_SUCCESS) {
        goto fail;
    }
    uint32_t count = MAX_SC_IMAGES;
    if (d->pGetSwapchainImagesKHR(d->dev, sc, &count, si->images) != VK_SUCCESS) {
        goto fail;
    }
    si->image_count = count;
    d->width = si->width;
    d->height = si->height;
    d->ready = 1;
    log_line("cs2archive-framecap: readback ready %ux%u fmt=%u images=%u family=%u",
             d->width, d->height, (unsigned)si->fmt, count, g.queue_family);
    return 0;

fail:
    d->failed = 1;
    set_error(FRAMECAP_E_VULKAN);
    return -1;
}

/* Copy one presented image into the readback buffer. */
static int copy_frame(dev_state *d, VkQueue queue, sc_state *si, uint32_t image_index) {
    if (image_index >= si->image_count) {
        set_error(FRAMECAP_E_VULKAN);
        return -1;
    }
    if (d->pResetCommandBuffer(d->cmd, 0) != VK_SUCCESS) {
        return -1;
    }
    VkCommandBufferBeginInfo bi = {VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    bi.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    if (d->pBeginCommandBuffer(d->cmd, &bi) != VK_SUCCESS) {
        return -1;
    }
    VkImageMemoryBarrier barrier = {VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER};
    barrier.srcAccessMask = 0;
    barrier.dstAccessMask = VK_ACCESS_TRANSFER_READ_BIT;
    barrier.oldLayout = VK_IMAGE_LAYOUT_PRESENT_SRC_KHR;
    barrier.newLayout = VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL;
    barrier.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    barrier.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    barrier.image = si->images[image_index];
    barrier.subresourceRange.aspectMask = VK_IMAGE_ASPECT_COLOR_BIT;
    barrier.subresourceRange.levelCount = 1;
    barrier.subresourceRange.layerCount = 1;
    d->pCmdPipelineBarrier(d->cmd, VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT,
                          VK_PIPELINE_STAGE_TRANSFER_BIT, 0, 0, NULL, 0, NULL, 1, &barrier);

    VkBufferImageCopy region;
    memset(&region, 0, sizeof(region));
    region.imageSubresource.aspectMask = VK_IMAGE_ASPECT_COLOR_BIT;
    region.imageSubresource.layerCount = 1;
    region.imageExtent.width = si->width;
    region.imageExtent.height = si->height;
    region.imageExtent.depth = 1;
    d->pCmdCopyImageToBuffer(d->cmd, barrier.image, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL,
                             d->readback, 1, &region);

    VkImageMemoryBarrier back = barrier;
    back.srcAccessMask = VK_ACCESS_TRANSFER_READ_BIT;
    back.dstAccessMask = 0;
    back.oldLayout = VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL;
    back.newLayout = VK_IMAGE_LAYOUT_PRESENT_SRC_KHR;
    d->pCmdPipelineBarrier(d->cmd, VK_PIPELINE_STAGE_TRANSFER_BIT,
                          VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, 0, 0, NULL, 0, NULL, 1, &back);

    if (d->pEndCommandBuffer(d->cmd) != VK_SUCCESS) {
        return -1;
    }
    VkSubmitInfo submit = {VK_STRUCTURE_TYPE_SUBMIT_INFO};
    submit.commandBufferCount = 1;
    submit.pCommandBuffers = &d->cmd;
    if (d->pQueueSubmit(queue, 1, &submit, d->fence) != VK_SUCCESS) {
        return -1;
    }
    if (d->pWaitForFences(d->dev, 1, &d->fence, VK_TRUE, 30000000000ULL) != VK_SUCCESS) {
        return -1;
    }
    return 0;
}

static void handle_present(dev_state *d, VkQueue queue, VkSwapchainKHR sc,
                           uint32_t image_index) {
    sc_state *si = sc_from_handle(sc);
    if (!si) {
        return;
    }
    uint64_t seq = d->frame_id++;
    if (!g.mode_capture) {
        log_line("cs2archive-framecap: present %llu %lld %ux%u fmt=%u image=%u",
                 (unsigned long long)seq, (long long)mono_ns(), si->width, si->height,
                 (unsigned)si->fmt, image_index);
        return;
    }
    if (g.error_code != 0) {
        return;
    }
    poll_control();
    if (!g.capture_on) {
        return;
    }
    if (!g.movie_pending) {
        /* Not a recorded frame: menu, loading screen, paused demo. */
        return;
    }
    if (si->width == 0 || si->height == 0) {
        return;
    }
    if (init_readback(d, si, sc) != 0) {
        return;
    }
    if (d->width != si->width || d->height != si->height) {
        if (!g.announced_size_mismatch) {
            g.announced_size_mismatch = 1;
            log_line("cs2archive-framecap: swapchain resized %ux%u -> %ux%u, "
                     "readback is stale", d->width, d->height, si->width, si->height);
        }
        set_error(FRAMECAP_E_SIZE);
        return;
    }
    if (!open_output()) {
        return;
    }
    /* Our copy must not race the frame's own rendering commands. */
    if (d->pQueueWaitIdle(queue) != VK_SUCCESS) {
        set_error(FRAMECAP_E_VULKAN);
        return;
    }
    if (copy_frame(d, queue, si, image_index) != 0) {
        set_error(FRAMECAP_E_VULKAN);
        return;
    }
    g.movie_pending = 0;
    write_frame(d, si, image_index);
}


/* The delimiter, and the reason this backend needs no wall-clock guessing:
 * while a movie is recording CS2 reads every rendered frame back with
 * vkCmdCopyImageToBuffer (extent == render size) so it can encode the TGA.
 * Measured 2026-12-06: exactly one such call per frame CSDM's own encode
 * produces (1465 == 1465 for round 1 of liquid-vs-bc-game), and none while the
 * demo sits paused. So "the engine just took a movie frame" is a frame-exact
 * signal, and the present that follows is that frame. */
static VKAPI_ATTR void VKAPI_CALL my_CmdCopyImageToBuffer(
    VkCommandBuffer cmd, VkImage image, VkImageLayout layout, VkBuffer buffer,
    uint32_t region_count, const VkBufferImageCopy *regions) {
    if (region_count > 0 && regions) {
        g.movie_pending = 1;
        g.engine_copies++;
        if (!g.mode_capture) {
            log_line("cs2archive-framecap: engine readback %llu %lld %ux%u",
                     (unsigned long long)g.engine_copies, (long long)mono_ns(),
                     regions[0].imageExtent.width, regions[0].imageExtent.height);
        }
    }
    for (int i = 0; i < g.device_count; i++) {
        if (g.devices[i].pChainedCmdCopyImageToBuffer) {
            g.devices[i].pChainedCmdCopyImageToBuffer(cmd, image, layout, buffer,
                                                      region_count, regions);
            return;
        }
    }
}

/* Same delimiter, newer entry point: the whole copy is described by one
 * VkCopyImageToBufferInfo2, so the extent check reads info->pRegions[0]. */
static VKAPI_ATTR void VKAPI_CALL my_CmdCopyImageToBuffer2(
    VkCommandBuffer cmd, const VkCopyImageToBufferInfo2 *info) {
    if (info && info->regionCount > 0 && info->pRegions) {
        g.movie_pending = 1;
        g.engine_copies++;
        if (!g.mode_capture) {
            log_line("cs2archive-framecap: engine readback2 %llu %lld %ux%u",
                     (unsigned long long)g.engine_copies, (long long)mono_ns(),
                     info->pRegions[0].imageExtent.width,
                     info->pRegions[0].imageExtent.height);
        }
    }
    for (int i = 0; i < g.device_count; i++) {
        if (g.devices[i].pChainedCmdCopyImageToBuffer2) {
            g.devices[i].pChainedCmdCopyImageToBuffer2(cmd, info);
            return;
        }
    }
}

/* --------------------------------------------------------------- hooks ---- */

static VKAPI_ATTR VkResult VKAPI_CALL my_QueuePresentKHR(VkQueue queue,
                                                        const VkPresentInfoKHR *info) {
    dev_state *d = dev_from_queue(queue);
    if (!d || !d->pQueuePresentKHR) {
        return VK_SUCCESS;
    }
    if (info && info->swapchainCount > 0 && info->pSwapchains && info->pImageIndices) {
        handle_present(d, queue, info->pSwapchains[0], info->pImageIndices[0]);
    }
    return d->pQueuePresentKHR(queue, info);
}

static VKAPI_ATTR void VKAPI_CALL my_GetDeviceQueue(VkDevice device, uint32_t family,
                                                    uint32_t index, VkQueue *queue) {
    dev_state *d = dev_from_handle(device);
    if (!d) {
        return;
    }
    d->pGetDeviceQueue(device, family, index, queue);
    if (queue && *queue && g.queue_count < MAX_QUEUES) {
        g.queues[g.queue_count].queue = *queue;
        g.queues[g.queue_count].dev = d;
        g.queue_count++;
        g.queue_family = family;
    }
}

static VKAPI_ATTR VkResult VKAPI_CALL my_CreateSwapchainKHR(
    VkDevice device, const VkSwapchainCreateInfoKHR *info, const VkAllocationCallbacks *alloc,
    VkSwapchainKHR *out) {
    dev_state *d = dev_from_handle(device);
    if (!d) {
        return VK_ERROR_INITIALIZATION_FAILED;
    }
    VkResult r = d->pCreateSwapchainKHR(device, info, alloc, out);
    if (r == VK_SUCCESS && out && g.swapchain_count < MAX_SWAPCHAINS) {
        sc_state *si = &g.swapchains[g.swapchain_count++];
        memset(si, 0, sizeof(*si));
        si->sc = *out;
        si->width = info->imageExtent.width;
        si->height = info->imageExtent.height;
        si->fmt = info->imageFormat;
        log_line("cs2archive-framecap: swapchain %ux%u fmt=%u usage=0x%x minImages=%u",
                 si->width, si->height, (unsigned)si->fmt, (unsigned)info->imageUsage,
                 info->minImageCount);
    }
    return r;
}

static VKAPI_ATTR void VKAPI_CALL my_DestroySwapchainKHR(VkDevice device, VkSwapchainKHR sc,
                                                        const VkAllocationCallbacks *alloc) {
    for (int i = 0; i < g.swapchain_count; i++) {
        if (g.swapchains[i].sc == sc) {
            g.swapchains[i] = g.swapchains[g.swapchain_count - 1];
            g.swapchain_count--;
            break;
        }
    }
    dev_state *d = dev_from_handle(device);
    if (d) {
        d->pDestroySwapchainKHR(device, sc, alloc);
    }
}

static VKAPI_ATTR VkResult VKAPI_CALL my_CreateDevice(VkPhysicalDevice phys,
                                                     const VkDeviceCreateInfo *info,
                                                     const VkAllocationCallbacks *alloc,
                                                     VkDevice *out) {
    VkLayerDeviceCreateInfo *link = (VkLayerDeviceCreateInfo *)info->pNext;
    while (link && !(link->sType == VK_STRUCTURE_TYPE_LOADER_DEVICE_CREATE_INFO &&
                     link->function == VK_LAYER_LINK_INFO)) {
        link = (VkLayerDeviceCreateInfo *)link->pNext;
    }
    if (!link) {
        return VK_ERROR_INITIALIZATION_FAILED;
    }
    PFN_vkGetInstanceProcAddr next_gipa = link->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    PFN_vkGetDeviceProcAddr next_gdpa = link->u.pLayerInfo->pfnNextGetDeviceProcAddr;
    PFN_vkCreateDevice create = (PFN_vkCreateDevice)next_gipa(NULL, "vkCreateDevice");
    if (!create) {
        return VK_ERROR_INITIALIZATION_FAILED;
    }
    link->u.pLayerInfo = link->u.pLayerInfo->pNext;
    VkResult r = create(phys, info, alloc, out);
    if (r != VK_SUCCESS) {
        return r;
    }
    if (!g.gpdmp && g.instance) {
        g.gpdmp = (PFN_vkGetPhysicalDeviceMemoryProperties)next_gipa(
            g.instance, "vkGetPhysicalDeviceMemoryProperties");
    }
    if (g.device_count >= MAX_DEVICES) {
        return r;
    }
    dev_state *d = &g.devices[g.device_count++];
    memset(d, 0, sizeof(*d));
    d->dev = *out;
    d->next_gdpa = next_gdpa;
#define LOAD(name) d->p##name = (PFN_vk##name)next_gdpa(*out, "vk" #name)
    LOAD(CreateSwapchainKHR);
    LOAD(DestroySwapchainKHR);
    LOAD(GetSwapchainImagesKHR);
    LOAD(QueuePresentKHR);
    LOAD(GetDeviceQueue);
    LOAD(QueueWaitIdle);
    LOAD(CreateBuffer);
    LOAD(GetBufferMemoryRequirements);
    LOAD(AllocateMemory);
    LOAD(BindBufferMemory);
    LOAD(MapMemory);
    LOAD(CreateCommandPool);
    LOAD(AllocateCommandBuffers);
    LOAD(ResetCommandBuffer);
    LOAD(BeginCommandBuffer);
    LOAD(EndCommandBuffer);
    LOAD(CmdPipelineBarrier);
    LOAD(CmdCopyImageToBuffer);
    LOAD(QueueSubmit);
    d->pChainedCmdCopyImageToBuffer =
        (PFN_vkCmdCopyImageToBuffer)next_gdpa(*out, "vkCmdCopyImageToBuffer");
    d->pChainedCmdCopyImageToBuffer2 =
        (PFN_vkCmdCopyImageToBuffer2)next_gdpa(*out, "vkCmdCopyImageToBuffer2");
    if (!d->pChainedCmdCopyImageToBuffer2) {
        d->pChainedCmdCopyImageToBuffer2 = (PFN_vkCmdCopyImageToBuffer2)next_gdpa(
            *out, "vkCmdCopyImageToBuffer2KHR");
    }
    LOAD(CreateFence);
    LOAD(WaitForFences);
#undef LOAD
    log_line("cs2archive-framecap: device created");
    return r;
}

static VKAPI_ATTR VkResult VKAPI_CALL my_CreateInstance(const VkInstanceCreateInfo *info,
                                                       const VkAllocationCallbacks *alloc,
                                                       VkInstance *out) {
    VkLayerInstanceCreateInfo *link = (VkLayerInstanceCreateInfo *)info->pNext;
    while (link && !(link->sType == VK_STRUCTURE_TYPE_LOADER_INSTANCE_CREATE_INFO &&
                     link->function == VK_LAYER_LINK_INFO)) {
        link = (VkLayerInstanceCreateInfo *)link->pNext;
    }
    if (!link) {
        return VK_ERROR_INITIALIZATION_FAILED;
    }
    PFN_vkGetInstanceProcAddr next_gipa = link->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    g.next_gipa = next_gipa;
    PFN_vkCreateInstance create = (PFN_vkCreateInstance)next_gipa(NULL, "vkCreateInstance");
    if (!create) {
        return VK_ERROR_INITIALIZATION_FAILED;
    }
    link->u.pLayerInfo = link->u.pLayerInfo->pNext;
    VkResult r = create(info, alloc, out);
    if (r == VK_SUCCESS && out) {
        g.instance = *out;
    }
    return r;
}

static VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL my_GetDeviceProcAddr(VkDevice device,
                                                                   const char *name) {
    if (!name) {
        return NULL;
    }
    if (strcmp(name, "vkQueuePresentKHR") == 0) {
        return (PFN_vkVoidFunction)my_QueuePresentKHR;
    }
    if (strcmp(name, "vkGetDeviceQueue") == 0) {
        return (PFN_vkVoidFunction)my_GetDeviceQueue;
    }
    if (strcmp(name, "vkCreateSwapchainKHR") == 0) {
        return (PFN_vkVoidFunction)my_CreateSwapchainKHR;
    }
    if (strcmp(name, "vkDestroySwapchainKHR") == 0) {
        return (PFN_vkVoidFunction)my_DestroySwapchainKHR;
    }
    if (strcmp(name, "vkCmdCopyImageToBuffer") == 0) {
         return (PFN_vkVoidFunction)my_CmdCopyImageToBuffer;
    }
    if (strcmp(name, "vkCmdCopyImageToBuffer2") == 0
            || strcmp(name, "vkCmdCopyImageToBuffer2KHR") == 0) {
        return (PFN_vkVoidFunction)my_CmdCopyImageToBuffer2;
    }
    dev_state *d = dev_from_handle(device);
    if (d) {
        return d->next_gdpa(device, name);
    }
    if (g.next_gdpa) {
        return g.next_gdpa(device, name);
    }
    return NULL;
}

static VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL my_GetInstanceProcAddr(VkInstance instance,
                                                                     const char *name) {
    if (!name) {
        return NULL;
    }
    if (strcmp(name, "vkCreateInstance") == 0) {
        return (PFN_vkVoidFunction)my_CreateInstance;
    }
    if (strcmp(name, "vkCreateDevice") == 0) {
        return (PFN_vkVoidFunction)my_CreateDevice;
    }
    if (strcmp(name, "vkGetInstanceProcAddr") == 0) {
        return (PFN_vkVoidFunction)my_GetInstanceProcAddr;
    }
    if (strcmp(name, "vkGetDeviceProcAddr") == 0) {
        return (PFN_vkVoidFunction)my_GetDeviceProcAddr;
    }
    if (g.next_gipa) {
        return g.next_gipa(instance, name);
    }
    return NULL;
}

EXPORT VKAPI_ATTR VkResult VKAPI_CALL
vkNegotiateLoaderLayerInterfaceVersion(VkNegotiateLayerInterface *pVersionStruct) {
    if (pVersionStruct->loaderLayerInterfaceVersion < 2) {
        return VK_ERROR_INITIALIZATION_FAILED;
    }
    pVersionStruct->loaderLayerInterfaceVersion = 2;
    pVersionStruct->pfnGetInstanceProcAddr = my_GetInstanceProcAddr;
    pVersionStruct->pfnGetDeviceProcAddr = my_GetDeviceProcAddr;
    pVersionStruct->pfnGetPhysicalDeviceProcAddr = NULL;

    /* This layer is discovered by every CS2 launch (its manifest sits where
     * CSDM points the Vulkan loader), so it must stay completely inert unless a
     * render wrote a config: no config, no capture, no logging. */
    if (!framecap_read_conf(&g.conf)) {
        return VK_SUCCESS;
    }
    g.mode_capture = strcmp(g.conf.mode, "probe") != 0;
    /* A drainer that disappears mid-render must not kill the game with
     * SIGPIPE; write_all() turns EPIPE into a loud error instead. */
    signal(SIGPIPE, SIG_IGN);
    log_line("cs2archive-framecap: layer negotiated (mode=%s pid=%u)",
             g.mode_capture ? "capture" : "probe", (unsigned)getpid());
    return VK_SUCCESS;
}
