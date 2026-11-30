// Keep a real executable, argv[0], and open descriptors in the ownership scan.
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <spawn.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

static int start_requested(void)
{
    char start;
    ssize_t count;
    do {
        count = read(STDIN_FILENO, &start, 1);
    } while (count == -1 && errno == EINTR);
    if (count == -1)
        err(1, "read start signal");
    return count != 0;
}

static pid_t spawn(const char *executable, char **argv, const posix_spawn_file_actions_t *actions)
{
    pid_t pid;
    int error = posix_spawn(&pid, executable, actions, NULL, argv, environ);
    if (error) {
        errno = error;
        err(1, "spawn %s", executable);
    }
    return pid;
}

static int wait_for(pid_t child)
{
    int status;
    while (waitpid(child, &status, 0) == -1) {
        if (errno != EINTR)
            err(1, "wait for child");
    }
    return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}

int main(int argc, char **argv)
{
    // argv[3] is a label visible to ps (the target chat UUID or an empty string).
    if (argc < 4)
        errx(1, "usage: launcher SOCKET ROLLOUT LABEL [--peer EXEC ALIAS SOCKET LABEL] [COMMAND ...]");

    if (*argv[1]) {
        struct sockaddr_un address = {0};
        address.sun_family = AF_UNIX;
        if (strlcpy(address.sun_path, argv[1], sizeof(address.sun_path)) >= sizeof(address.sun_path))
            errx(1, "socket path too long: %s", argv[1]);
        int fd = socket(AF_UNIX, SOCK_STREAM, 0);
        if (fd == -1 || fcntl(fd, F_SETFD, FD_CLOEXEC) == -1 ||
            bind(fd, (struct sockaddr *)&address, sizeof(address)) == -1 || listen(fd, 1) == -1)
            err(1, "listen on %s", address.sun_path);
    }
    if (*argv[2] && open(argv[2], O_RDONLY | O_CLOEXEC) == -1)
        err(1, "open %s", argv[2]);

    // Give the orchestrator time to register this PID before starting the child.
    printf("ready %ld\n", (long)getpid());
    if (fflush(stdout) == EOF)
        err(1, "flush readiness");
    if (!start_requested() || argc == 4)
        return 0;

    if (strcmp(argv[4], "--peer") != 0)
        return wait_for(spawn(argv[4], &argv[4], NULL));
    if (argc < 10)
        errx(1, "missing peer or command arguments");

    // The peer is a sibling of the Bash child. Its stdin stays open until the
    // probe exits, independently of the start signals consumed by this process.
    int lifetime[2];
    if (pipe(lifetime) == -1 || fcntl(lifetime[1], F_SETFD, FD_CLOEXEC) == -1)
        err(1, "open peer lifetime pipe");
    posix_spawn_file_actions_t actions;
    if (posix_spawn_file_actions_init(&actions) ||
        posix_spawn_file_actions_adddup2(&actions, lifetime[0], STDIN_FILENO) ||
        posix_spawn_file_actions_addclose(&actions, lifetime[0])) {
        errx(1, "configure peer stdin");
    }
    char *peer_argv[] = {argv[6], argv[7], "", argv[8], NULL};
    pid_t peer = spawn(argv[5], peer_argv, &actions);
    posix_spawn_file_actions_destroy(&actions);
    close(lifetime[0]);

    // The orchestrator can now register the peer before starting the probe.
    int status = start_requested() ? wait_for(spawn(argv[9], &argv[9], NULL)) : 0;
    close(lifetime[1]);
    int peer_status = wait_for(peer);
    return status ? status : peer_status;
}
