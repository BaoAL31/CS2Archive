/* framecap_shim.c — stop CS2 writing startmovie TGA files at all.
 *
 * The Vulkan layer (framecap_layer.c) takes the frame CS2 rendered and pipes it
 * to the encoder, so the uncompressed TGA startmovie writes is pure waste: at
 * 1280x960 it is 4.9 MB per frame, ~4 GB per round, ~600 GB for a 24-round job,
 * and on the QLC volume it caps capture at 8-13 fps. But startmovie is also the
 * only thing that delimits sequences and writes the audio WAV, so it has to keep
 * running — we just point its frame writes into /dev/null.
 *
 * Loaded with LD_PRELOAD into the game only (sniper-gamescope.sh exports it), so
 * nothing else in the machine is affected. Any path matching the engine's movie
 * frame pattern (``<n>-sequence%08d.tga``) is redirected; everything else is
 * passed straight through to libc.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "framecap_conf.h"

#define LOG_ENV "CS2ARCHIVE_FRAMECAP_LOG"

static int (*real_open)(const char *, int, ...);
static int (*real_open64)(const char *, int, ...);
static int (*real_openat)(int, const char *, int, ...);
static int (*real_openat64)(int, const char *, int, ...);
static FILE *(*real_fopen)(const char *, const char *);
static FILE *(*real_fopen64)(const char *, const char *);
static int (*real_creat)(const char *, mode_t);
static pthread_once_t resolve_once = PTHREAD_ONCE_INIT;
static unsigned long swallowed;
static int logged;
static int shim_active;

static void resolve(void) {
    struct framecap_conf conf;
    /* Inert unless a render asked for capture: this library is preloaded into
     * every CS2 launch the render launcher performs. */
    shim_active = framecap_read_conf(&conf);
    real_open = dlsym(RTLD_NEXT, "open");
    real_open64 = dlsym(RTLD_NEXT, "open64");
    real_openat = dlsym(RTLD_NEXT, "openat");
    real_openat64 = dlsym(RTLD_NEXT, "openat64");
    real_fopen = dlsym(RTLD_NEXT, "fopen");
    real_fopen64 = dlsym(RTLD_NEXT, "fopen64");
    real_creat = dlsym(RTLD_NEXT, "creat");
}

/* ``…/<n>-sequence<8 digits>.tga`` — CSDM's movie frame naming. */
static int is_movie_frame(const char *path) {
    if (!path) {
        return 0;
    }
    size_t len = strlen(path);
    if (len < 16 || strcmp(path + len - 4, ".tga") != 0) {
        return 0;
    }
    const char *base = strrchr(path, '/');
    base = base ? base + 1 : path;
    const char *marker = strstr(base, "-sequence");
    if (!marker) {
        return 0;
    }
    const char *digits = marker + strlen("-sequence");
    if (strlen(digits) != 12) { /* 8 digits + ".tga" */
        return 0;
    }
    for (int i = 0; i < 8; i++) {
        if (digits[i] < '0' || digits[i] > '9') {
            return 0;
        }
    }
    return 1;
}

static int swallowed_enabled(const char *path) {
    return shim_active && is_movie_frame(path);
}

static void note_swallowed(const char *path) {
    swallowed++;
    if (logged) {
        return;
    }
    logged = 1;
    const char *log_path = getenv(LOG_ENV);
    if (!log_path || !*log_path) {
        return;
    }
    FILE *fh = real_fopen ? real_fopen(log_path, "a") : NULL;
    if (!fh) {
        return;
    }
    fprintf(fh, "cs2archive-framecap-shim: swallowing movie frames (first: %s)\n", path);
    fclose(fh);
}

int open(const char *path, int flags, ...) {
    pthread_once(&resolve_once, resolve);
    if (swallowed_enabled(path)) {
        note_swallowed(path);
        return real_open("/dev/null", O_WRONLY | O_CLOEXEC);
    }
    va_list ap;
    va_start(ap, flags);
    mode_t mode = va_arg(ap, mode_t);
    va_end(ap);
    return real_open(path, flags, mode);
}

int open64(const char *path, int flags, ...) {
    pthread_once(&resolve_once, resolve);
    if (swallowed_enabled(path)) {
        note_swallowed(path);
        return real_open64("/dev/null", O_WRONLY | O_CLOEXEC);
    }
    va_list ap;
    va_start(ap, flags);
    mode_t mode = va_arg(ap, mode_t);
    va_end(ap);
    return real_open64(path, flags, mode);
}

int openat(int dirfd, const char *path, int flags, ...) {
    pthread_once(&resolve_once, resolve);
    if (swallowed_enabled(path)) {
        note_swallowed(path);
        return real_open("/dev/null", O_WRONLY | O_CLOEXEC);
    }
    va_list ap;
    va_start(ap, flags);
    mode_t mode = va_arg(ap, mode_t);
    va_end(ap);
    return real_openat(dirfd, path, flags, mode);
}

int openat64(int dirfd, const char *path, int flags, ...) {
    pthread_once(&resolve_once, resolve);
    if (swallowed_enabled(path)) {
        note_swallowed(path);
        return real_open("/dev/null", O_WRONLY | O_CLOEXEC);
    }
    va_list ap;
    va_start(ap, flags);
    mode_t mode = va_arg(ap, mode_t);
    va_end(ap);
    return real_openat64(dirfd, path, flags, mode);
}

FILE *fopen(const char *path, const char *mode) {
    pthread_once(&resolve_once, resolve);
    if (swallowed_enabled(path)) {
        note_swallowed(path);
        return real_fopen("/dev/null", "wb");
    }
    return real_fopen(path, mode);
}

FILE *fopen64(const char *path, const char *mode) {
    pthread_once(&resolve_once, resolve);
    if (swallowed_enabled(path)) {
        note_swallowed(path);
        return real_fopen64("/dev/null", "wb");
    }
    return real_fopen64(path, mode);
}

int creat(const char *path, mode_t mode) {
    pthread_once(&resolve_once, resolve);
    if (swallowed_enabled(path)) {
        note_swallowed(path);
        return real_open("/dev/null", O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    }
    return real_creat(path, mode);
}
