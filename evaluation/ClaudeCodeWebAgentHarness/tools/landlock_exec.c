#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <linux/landlock.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef LANDLOCK_ACCESS_FS_REFER
#define LANDLOCK_ACCESS_FS_REFER 0
#endif
#ifndef LANDLOCK_ACCESS_FS_TRUNCATE
#define LANDLOCK_ACCESS_FS_TRUNCATE 0
#endif

static int landlock_create_ruleset(const struct landlock_ruleset_attr *attr,
                                   size_t size, __u32 flags) {
    return syscall(__NR_landlock_create_ruleset, attr, size, flags);
}

static int landlock_add_rule(int ruleset_fd, enum landlock_rule_type type,
                             const void *attr, __u32 flags) {
    return syscall(__NR_landlock_add_rule, ruleset_fd, type, attr, flags);
}

static int landlock_restrict_self(int ruleset_fd, __u32 flags) {
    return syscall(__NR_landlock_restrict_self, ruleset_fd, flags);
}

static __u64 all_access(void) {
    return LANDLOCK_ACCESS_FS_EXECUTE |
           LANDLOCK_ACCESS_FS_WRITE_FILE |
           LANDLOCK_ACCESS_FS_READ_FILE |
           LANDLOCK_ACCESS_FS_READ_DIR |
           LANDLOCK_ACCESS_FS_REMOVE_DIR |
           LANDLOCK_ACCESS_FS_REMOVE_FILE |
           LANDLOCK_ACCESS_FS_MAKE_CHAR |
           LANDLOCK_ACCESS_FS_MAKE_DIR |
           LANDLOCK_ACCESS_FS_MAKE_REG |
           LANDLOCK_ACCESS_FS_MAKE_SOCK |
           LANDLOCK_ACCESS_FS_MAKE_FIFO |
           LANDLOCK_ACCESS_FS_MAKE_BLOCK |
           LANDLOCK_ACCESS_FS_MAKE_SYM |
           LANDLOCK_ACCESS_FS_REFER |
           LANDLOCK_ACCESS_FS_TRUNCATE;
}

static __u64 read_only_access(void) {
    return LANDLOCK_ACCESS_FS_EXECUTE |
           LANDLOCK_ACCESS_FS_READ_FILE |
           LANDLOCK_ACCESS_FS_READ_DIR;
}

static void add_path_rule(int ruleset_fd, const char *path, __u64 access) {
    int path_fd = open(path, O_PATH | O_CLOEXEC);
    if (path_fd < 0) {
        fprintf(stderr, "landlock: cannot open allowed path %s: %s\n",
                path, strerror(errno));
        exit(126);
    }
    struct stat path_stat;
    if (fstat(path_fd, &path_stat) < 0) {
        fprintf(stderr, "landlock: cannot stat allowed path %s: %s\n",
                path, strerror(errno));
        close(path_fd);
        exit(126);
    }
    if (!S_ISDIR(path_stat.st_mode)) {
        access &= LANDLOCK_ACCESS_FS_EXECUTE |
                  LANDLOCK_ACCESS_FS_WRITE_FILE |
                  LANDLOCK_ACCESS_FS_READ_FILE |
                  LANDLOCK_ACCESS_FS_TRUNCATE;
    }
    struct landlock_path_beneath_attr rule = {
        .allowed_access = access,
        .parent_fd = path_fd,
    };
    if (landlock_add_rule(ruleset_fd, LANDLOCK_RULE_PATH_BENEATH,
                          &rule, 0) < 0) {
        fprintf(stderr, "landlock: cannot allow %s: %s\n",
                path, strerror(errno));
        close(path_fd);
        exit(126);
    }
    close(path_fd);
}

int main(int argc, char **argv) {
    int abi = landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION);
    if (abi < 1) {
        fprintf(stderr, "landlock: unsupported by this kernel\n");
        return 126;
    }

    __u64 handled = all_access();
    if (abi < 2)
        handled &= ~LANDLOCK_ACCESS_FS_REFER;
    if (abi < 3)
        handled &= ~LANDLOCK_ACCESS_FS_TRUNCATE;

    struct landlock_ruleset_attr ruleset = {
        .handled_access_fs = handled,
    };
    int ruleset_fd = landlock_create_ruleset(&ruleset, sizeof(ruleset), 0);
    if (ruleset_fd < 0) {
        fprintf(stderr, "landlock: cannot create ruleset: %s\n",
                strerror(errno));
        return 126;
    }

    int separator = -1;
    for (int i = 1; i < argc; ) {
        if (strcmp(argv[i], "--") == 0) {
            separator = i;
            break;
        }
        if (i + 1 >= argc ||
            (strcmp(argv[i], "--ro") != 0 &&
             strcmp(argv[i], "--rw") != 0)) {
            fprintf(stderr,
                    "usage: %s [--ro PATH|--rw PATH]... -- COMMAND [ARG...]\n",
                    argv[0]);
            close(ruleset_fd);
            return 125;
        }
        __u64 allowed = strcmp(argv[i], "--rw") == 0
                            ? handled
                            : (read_only_access() & handled);
        add_path_rule(ruleset_fd, argv[i + 1], allowed);
        i += 2;
    }
    if (separator < 0 || separator + 1 >= argc) {
        fprintf(stderr, "landlock: missing command after --\n");
        close(ruleset_fd);
        return 125;
    }

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) < 0) {
        fprintf(stderr, "landlock: PR_SET_NO_NEW_PRIVS failed: %s\n",
                strerror(errno));
        close(ruleset_fd);
        return 126;
    }
    if (landlock_restrict_self(ruleset_fd, 0) < 0) {
        fprintf(stderr, "landlock: restriction failed: %s\n",
                strerror(errno));
        close(ruleset_fd);
        return 126;
    }
    close(ruleset_fd);

    execvp(argv[separator + 1], &argv[separator + 1]);
    fprintf(stderr, "landlock: exec failed for %s: %s\n",
            argv[separator + 1], strerror(errno));
    return 127;
}
