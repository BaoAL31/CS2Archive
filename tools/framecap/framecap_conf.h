/* Per-render configuration shared by the capture layer and the TGA shim.
 *
 * Why a file and not environment variables: CSDM's *server* process (not the
 * CLI we spawn) launches CS2, and it is long-lived — so the environment of a
 * render process never reaches the game. The one thing CSDM does set for us is
 * XDG_DATA_DIRS/VK_ADD_IMPLICIT_LAYER_PATH pointing at <csgo>/csdm/vulkan, so
 * the layer manifest is discovered without any help; everything the layer and
 * the shim need per render comes from this file, which the drainer writes just
 * before the game launches and removes afterwards.
 *
 * Absent or `active=0` => both libraries stay completely inert, which is what
 * every ordinary CS2 launch sees.
 */
#ifndef FRAMECAP_CONF_H
#define FRAMECAP_CONF_H

#include <dlfcn.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <unistd.h>

#define FRAMECAP_CONF_ENV "CS2ARCHIVE_FRAMECAP_CONF"
#define FRAMECAP_CONF_REL "/cs2archive-capture/framecap/active.conf"

struct framecap_conf {
    int active;
    char fifo[512];
    char ctl[512];
    char log[512];
    char mode[16];
};

static void framecap_conf_path(char *out, size_t size) {
    const char *env = getenv(FRAMECAP_CONF_ENV);
    if (env && *env) {
        snprintf(out, size, "%s", env);
        return;
    }
    /* Default: beside this library. HOME is not usable here — the game runs
     * inside Steam's pressure-vessel container, where the host's HOME is not
     * guaranteed, while the library's own directory is exactly the path CSDM
     * points the loader at and is bind-mounted read-write. */
    Dl_info info;
    if (dladdr((void *)framecap_conf_path, &info) && info.dli_fname) {
        char dir[512];
        snprintf(dir, sizeof(dir), "%s", info.dli_fname);
        char *slash = strrchr(dir, '/');
        if (slash) {
            *slash = '\0';
            snprintf(out, size, "%s/framecap.conf", dir);
            return;
        }
    }
    const char *home = getenv("HOME");
    snprintf(out, size, "%s%s", home && *home ? home : "/root", FRAMECAP_CONF_REL);
}

/* Reads through raw syscalls, never fopen/open: the shim overrides those, so a
 * libc call here would re-enter the shim (it hung every preloaded process
 * until this was fixed). Returns 1 when a usable config was read. A missing
 * config means "not capturing", not an error. */
static int framecap_read_conf(struct framecap_conf *conf) {
    memset(conf, 0, sizeof(*conf));
    snprintf(conf->mode, sizeof(conf->mode), "%s", "capture");
    char path[512];
    framecap_conf_path(path, sizeof(path));
    int fd = (int)syscall(SYS_openat, AT_FDCWD, path, O_RDONLY | O_CLOEXEC, 0);
    if (fd < 0) {
        return 0;
    }
    char buf[4096];
    size_t used = 0;
    for (;;) {
        long n = syscall(SYS_read, fd, buf + used, sizeof(buf) - 1 - used);
        if (n <= 0) {
            break;
        }
        used += (size_t)n;
        if (used >= sizeof(buf) - 1) {
            break;
        }
    }
    syscall(SYS_close, fd);
    buf[used] = '\0';

    char *cursor = buf;
    while (cursor && *cursor) {
        char *line = cursor;
        char *nl = strchr(cursor, '\n');
        if (nl) {
            *nl = '\0';
            cursor = nl + 1;
        } else {
            cursor = NULL;
        }
        char *eq = strchr(line, '=');
        if (!eq) {
            continue;
        }
        *eq = '\0';
        char *value = eq + 1;
        size_t len = strlen(value);
        while (len && (value[len - 1] == '\r')) {
            value[--len] = '\0';
        }
        if (strcmp(line, "fifo") == 0) {
            snprintf(conf->fifo, sizeof(conf->fifo), "%s", value);
        } else if (strcmp(line, "ctl") == 0) {
            snprintf(conf->ctl, sizeof(conf->ctl), "%s", value);
        } else if (strcmp(line, "log") == 0) {
            snprintf(conf->log, sizeof(conf->log), "%s", value);
        } else if (strcmp(line, "mode") == 0) {
            snprintf(conf->mode, sizeof(conf->mode), "%s", value);
        } else if (strcmp(line, "active") == 0) {
            conf->active = atoi(value) == 1;
        }
    }
    return conf->active && conf->fifo[0] != '\0';
}

#endif /* FRAMECAP_CONF_H */
