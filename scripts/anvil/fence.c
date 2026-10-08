/* Restrict Julia and its children to one writable job and read-only inputs. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/landlock.h>
#include <linux/seccomp.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#ifndef LANDLOCK_ACCESS_FS_TRUNCATE
#define LANDLOCK_ACCESS_FS_TRUNCATE (1ULL << 14)
#endif

static const uint64_t read_only = LANDLOCK_ACCESS_FS_EXECUTE |
    LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_READ_DIR;

static void fail(const char *operation)
{
    perror(operation);
    exit(125);
}

static void allow(int rules, const char *path, uint64_t access, int optional)
{
    int fd = open(path, O_PATH | O_CLOEXEC);
    if (fd < 0 && optional && errno == ENOENT)
        return;
    if (fd < 0)
        fail(path);
    struct stat status;
    if (fstat(fd, &status))
        fail(path);
    if (!S_ISDIR(status.st_mode))
        access &= LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_WRITE_FILE |
                  LANDLOCK_ACCESS_FS_EXECUTE | LANDLOCK_ACCESS_FS_TRUNCATE;
    struct landlock_path_beneath_attr rule = { .allowed_access = access, .parent_fd = fd };
    if (syscall(SYS_landlock_add_rule, rules, LANDLOCK_RULE_PATH_BENEATH, &rule, 0))
        fail(path);
    close(fd);
}

int main(int argc, char **argv)
{
    if (argc < 6) {
        fputs("usage: fence JOB SEALED REGISTRIES JULIA COMMAND [ARG...]\n", stderr);
        return 125;
    }
    int abi = syscall(SYS_landlock_create_ruleset, NULL, 0, LANDLOCK_CREATE_RULESET_VERSION);
    if (abi < 3) {
        errno = ENOTSUP;
        fail("Landlock ABI 3");
    }
    const uint64_t access = (LANDLOCK_ACCESS_FS_TRUNCATE << 1) - 1;
    struct landlock_ruleset_attr config = { .handled_access_fs = access };
    int rules = syscall(SYS_landlock_create_ruleset, &config, sizeof(config), 0);
    if (rules < 0)
        fail("Landlock ruleset");
    allow(rules, argv[1], access, 0);
    for (int i = 2; i < 5; i++)
        allow(rules, argv[i], read_only, 0);
    const char *system_paths[] = {
        "/bin", "/lib", "/lib64", "/usr/bin", "/usr/lib", "/usr/lib64",
        "/usr/share/zoneinfo", "/etc/ld.so.cache", "/etc/localtime",
        "/proc/cpuinfo", "/proc/meminfo", "/dev/urandom", "/dev/random", "/dev/zero"
    };
    for (size_t i = 0; i < sizeof(system_paths) / sizeof(*system_paths); i++)
        allow(rules, system_paths[i], read_only, 1);
    allow(rules, "/dev/null", LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_WRITE_FILE, 0);

    const unsigned deny = SECCOMP_RET_ERRNO | ENETUNREACH;
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr)),
        BPF_JUMP(BPF_JMP | BPF_JGE | BPF_K, 0x40000000, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_socket, 2, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_connect, 1, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_io_uring_setup, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, deny),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
    };
    struct sock_fprog program = { .len = sizeof(filter) / sizeof(*filter), .filter = filter };
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) ||
        syscall(SYS_landlock_restrict_self, rules, 0) ||
        prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &program))
        fail("Apply Julia fence");
    close(rules);
    execv(argv[5], argv + 5);
    fail(argv[5]);
}
