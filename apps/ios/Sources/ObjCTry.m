#import "ObjCTry.h"
#import <dlfcn.h>
#import <errno.h>
#import <fcntl.h>
#import <poll.h>
#import <signal.h>
#import <spawn.h>
#import <sys/wait.h>
#import <unistd.h>

extern char **environ;

BOOL AIWObjCTry(void (^NS_NOESCAPE block)(void), NSString * _Nullable * _Nullable outError) {
    @try {
        block();
        return YES;
    } @catch (NSException *ex) {
        if (outError) {
            NSString *name = ex.name ?: @"NSException";
            NSString *reason = ex.reason ?: @"";
            *outError = reason.length > 0 ? [NSString stringWithFormat:@"%@: %@", name, reason] : name;
        }
        return NO;
    }
}

typedef int (*persona_np_fn)(const posix_spawnattr_t *, uid_t, uint32_t);
typedef int (*persona_uid_fn)(const posix_spawnattr_t *, uid_t);
typedef int (*persona_gid_fn)(const posix_spawnattr_t *, gid_t);

int AIWSpawnHelper(NSString *helperPath,
                   NSArray<NSString *> *args,
                   int timeoutSeconds,
                   NSString * _Nullable * _Nullable outStdout,
                   NSString * _Nullable * _Nullable outStderr) {
    if (outStdout) *outStdout = @"";
    if (outStderr) *outStderr = @"";
    if (!helperPath.length || access(helperPath.fileSystemRepresentation, F_OK) != 0) {
        if (outStderr) *outStderr = [NSString stringWithFormat:@"helper missing: %@ (errno=%d %s)", helperPath ?: @"(nil)", errno, strerror(errno)];
        return -1;
    }

    int outPipe[2] = {-1, -1};
    int errPipe[2] = {-1, -1};
    if (pipe(outPipe) != 0 || pipe(errPipe) != 0) {
        if (outPipe[0] >= 0) { close(outPipe[0]); close(outPipe[1]); }
        if (errPipe[0] >= 0) { close(errPipe[0]); close(errPipe[1]); }
        if (outStderr) *outStderr = @"pipe() failed";
        return -1;
    }

    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    posix_spawn_file_actions_addclose(&actions, outPipe[0]);
    posix_spawn_file_actions_addclose(&actions, errPipe[0]);
    posix_spawn_file_actions_adddup2(&actions, outPipe[1], STDOUT_FILENO);
    posix_spawn_file_actions_adddup2(&actions, errPipe[1], STDERR_FILENO);
    posix_spawn_file_actions_addclose(&actions, outPipe[1]);
    posix_spawn_file_actions_addclose(&actions, errPipe[1]);

    posix_spawnattr_t attr;
    posix_spawnattr_init(&attr);
    // TrollStore root persona override (99, POSIX_SPAWN_PERSONA_FLAGS_OVERRIDE = 1, uid=0, gid=0)
    persona_np_fn setPersona = (persona_np_fn)dlsym(RTLD_DEFAULT, "posix_spawnattr_set_persona_np");
    persona_uid_fn setUid = (persona_uid_fn)dlsym(RTLD_DEFAULT, "posix_spawnattr_set_persona_uid_np");
    persona_gid_fn setGid = (persona_gid_fn)dlsym(RTLD_DEFAULT, "posix_spawnattr_set_persona_gid_np");
    if (setPersona) setPersona(&attr, 99, 1);
    if (setUid) setUid(&attr, 0);
    if (setGid) setGid(&attr, 0);

    NSUInteger argc = 1 + args.count;
    char **argv = (char **)calloc(argc + 1, sizeof(char *));
    argv[0] = strdup(helperPath.fileSystemRepresentation);
    for (NSUInteger i = 0; i < args.count; i++) {
        argv[i + 1] = strdup([args[i] UTF8String] ?: "");
    }
    argv[argc] = NULL;

    pid_t pid = 0;
    int rc = posix_spawn(&pid, argv[0], &actions, &attr, argv, environ);
    posix_spawn_file_actions_destroy(&actions);
    posix_spawnattr_destroy(&attr);
    for (NSUInteger i = 0; i < argc; i++) free(argv[i]);
    free(argv);
    close(outPipe[1]);
    close(errPipe[1]);

    if (rc != 0) {
        close(outPipe[0]);
        close(errPipe[0]);
        if (outStderr) *outStderr = [NSString stringWithFormat:@"posix_spawn failed: %d (%s)", rc, strerror(rc)];
        return -rc;
    }

    fcntl(outPipe[0], F_SETFL, O_NONBLOCK);
    fcntl(errPipe[0], F_SETFL, O_NONBLOCK);

    NSMutableData *outData = [NSMutableData data];
    NSMutableData *errData = [NSMutableData data];
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:MAX(5, timeoutSeconds)];
    BOOL outOpen = YES, errOpen = YES, timedOut = NO;
    char buf[4096];

    while (outOpen || errOpen) {
        NSTimeInterval rem = [deadline timeIntervalSinceNow];
        if (rem <= 0) {
            timedOut = YES;
            kill(pid, SIGKILL);
            break;
        }
        struct pollfd fds[2];
        int nfds = 0;
        int outIdx = -1, errIdx = -1;
        if (outOpen) { outIdx = nfds; fds[nfds++] = (struct pollfd){outPipe[0], POLLIN, 0}; }
        if (errOpen) { errIdx = nfds; fds[nfds++] = (struct pollfd){errPipe[0], POLLIN, 0}; }
        int pr = poll(fds, (nfds_t)nfds, (int)MIN(500, MAX(50, rem * 1000)));
        if (pr < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (outIdx >= 0 && (fds[outIdx].revents & (POLLIN | POLLHUP | POLLERR))) {
            ssize_t n;
            while ((n = read(outPipe[0], buf, sizeof(buf))) > 0) [outData appendBytes:buf length:(NSUInteger)n];
            if (n == 0 || (n < 0 && errno != EAGAIN && errno != EINTR)) outOpen = NO;
        }
        if (errIdx >= 0 && (fds[errIdx].revents & (POLLIN | POLLHUP | POLLERR))) {
            ssize_t n;
            while ((n = read(errPipe[0], buf, sizeof(buf))) > 0) [errData appendBytes:buf length:(NSUInteger)n];
            if (n == 0 || (n < 0 && errno != EAGAIN && errno != EINTR)) errOpen = NO;
        }
    }
    close(outPipe[0]);
    close(errPipe[0]);

    int status = 0;
    waitpid(pid, &status, 0);
    if (outStdout) *outStdout = [[NSString alloc] initWithData:outData encoding:NSUTF8StringEncoding] ?: @"";
    if (outStderr) {
        NSString *es = [[NSString alloc] initWithData:errData encoding:NSUTF8StringEncoding] ?: @"";
        *outStderr = timedOut ? [es stringByAppendingString:@"\n(helper timed out)"] : es;
    }
    if (timedOut) return -124;
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    return -1;
}

int AIWSpawnHelperDetached(NSString *helperPath,
                           NSArray<NSString *> *args) {
    if (!helperPath.length || access(helperPath.fileSystemRepresentation, F_OK) != 0) {
        return -1;
    }
    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0);
    posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0);

    posix_spawnattr_t attr;
    posix_spawnattr_init(&attr);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSID);
    persona_np_fn setPersona = (persona_np_fn)dlsym(RTLD_DEFAULT, "posix_spawnattr_set_persona_np");
    persona_uid_fn setUid = (persona_uid_fn)dlsym(RTLD_DEFAULT, "posix_spawnattr_set_persona_uid_np");
    persona_gid_fn setGid = (persona_gid_fn)dlsym(RTLD_DEFAULT, "posix_spawnattr_set_persona_gid_np");
    if (setPersona) setPersona(&attr, 99, 1);
    if (setUid) setUid(&attr, 0);
    if (setGid) setGid(&attr, 0);

    NSUInteger argc = 1 + args.count;
    char **argv = (char **)calloc(argc + 1, sizeof(char *));
    argv[0] = strdup(helperPath.fileSystemRepresentation);
    for (NSUInteger i = 0; i < args.count; i++) {
        argv[i + 1] = strdup([args[i] UTF8String] ?: "");
    }
    argv[argc] = NULL;

    pid_t pid = 0;
    int rc = posix_spawn(&pid, argv[0], &actions, &attr, argv, environ);
    posix_spawn_file_actions_destroy(&actions);
    posix_spawnattr_destroy(&attr);
    for (NSUInteger i = 0; i < argc; i++) free(argv[i]);
    free(argv);
    return (rc == 0) ? (int)pid : -rc;
}
