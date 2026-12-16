#import "ObjCTry.h"
#import <dlfcn.h>
#import <errno.h>
#import <fcntl.h>
#import <objc/message.h>
#import <objc/runtime.h>
#import <poll.h>
#import <signal.h>
#import <spawn.h>
#import <sys/stat.h>
#import <sys/time.h>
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

// ------------------------------------------------------------------ v4.0.31 native background assertion (zero audio)

static id sNativeAssertion = nil;
static NSString *sNativeAssertionMode = nil;
static void (^sNativeInvalidationHandler)(NSString *reason) = nil;

static NSObject *aiwAssertionLock(void) {
    static NSObject *lock = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ lock = [NSObject new]; });
    return lock;
}

static BOOL aiwIsAssertionValidLocked(id a) {
    if (!a) return NO;
    @try {
        if ([a respondsToSelector:@selector(isValid)]) {
            return ((BOOL (*)(id, SEL))objc_msgSend)(a, @selector(isValid));
        }
        if ([a respondsToSelector:@selector(valid)]) {
            return ((BOOL (*)(id, SEL))objc_msgSend)(a, @selector(valid));
        }
        return YES;
    } @catch (NSException *ex) {
        return NO;
    }
}

void AIWSetNativeAssertionInvalidationHandler(void (^ _Nullable handler)(NSString *reason)) {
    @synchronized (aiwAssertionLock()) {
        sNativeInvalidationHandler = [handler copy];
    }
}

BOOL AIWNativeBackgroundAssertionValid(void) {
    @synchronized (aiwAssertionLock()) {
        if (!sNativeAssertion) return NO;
        if (!aiwIsAssertionValidLocked(sNativeAssertion)) {
            sNativeAssertion = nil;
            sNativeAssertionMode = nil;
            return NO;
        }
        return YES;
    }
}

void AIWReleaseNativeBackgroundAssertion(void) {
    id old = nil;
    @synchronized (aiwAssertionLock()) {
        old = sNativeAssertion;
        sNativeAssertion = nil;
        sNativeAssertionMode = nil;
    }
    if (!old) return;
    @try {
        if ([old respondsToSelector:@selector(setInvalidationHandler:)]) {
            ((void (*)(id, SEL, id))objc_msgSend)(old, @selector(setInvalidationHandler:), nil);
        }
        if ([old respondsToSelector:@selector(invalidate)]) {
            ((void (*)(id, SEL))objc_msgSend)(old, @selector(invalidate));
        }
    } @catch (NSException *ex) {}
}

BOOL AIWAcquireNativeBackgroundAssertion(NSString * _Nullable * _Nullable outMode,
                                         NSString * _Nullable * _Nullable outError) {
    if (outMode) *outMode = nil;
    if (outError) *outError = nil;
    @synchronized (aiwAssertionLock()) {
        if (sNativeAssertion && aiwIsAssertionValidLocked(sNativeAssertion)) {
            if (outMode) *outMode = sNativeAssertionMode ?: @"native";
            return YES;
        }
        sNativeAssertion = nil;
        sNativeAssertionMode = nil;

        NSMutableArray<NSString *> *errs = [NSMutableArray array];

        // 1) Try AssertionServices BKSProcessAssertion (PreventSuspend | AllowIdleSleep = 0x5, keeping CPU throttled & idle-sleepable)
        dlopen("/System/Library/PrivateFrameworks/AssertionServices.framework/AssertionServices", RTLD_LAZY);
        Class bksCls = NSClassFromString(@"BKSProcessAssertion");
        if (bksCls) {
            unsigned int flags = (1u << 0) | (1u << 2); // PreventSuspend | AllowIdleSleep
            unsigned int reasons[2] = { 10004u, 7u };   // FinishTaskUnbounded, Continuous
            NSString *reasonNames[2] = { @"FinishTaskUnbounded", @"Continuous" };
            SEL initSel = @selector(initWithPID:flags:reason:name:);
            for (int i = 0; i < 2; i++) {
                @try {
                    id allocObj = [bksCls alloc];
                    if (![allocObj respondsToSelector:initSel]) {
                        [errs addObject:@"BKSProcessAssertion missing initWithPID:flags:reason:name:"];
                        break;
                    }
                    id a = ((id (*)(id, SEL, int, unsigned int, unsigned int, NSString *))objc_msgSend)(
                        allocObj, initSel, (int)getpid(), flags, reasons[i], @"aiw.keepalive.native");
                    if (a && !aiwIsAssertionValidLocked(a) && [a respondsToSelector:@selector(acquire)]) {
                        ((BOOL (*)(id, SEL))objc_msgSend)(a, @selector(acquire));
                    }
                    if (a && aiwIsAssertionValidLocked(a)) {
                        NSString *mode = [NSString stringWithFormat:@"BKSProcessAssertion(%@)", reasonNames[i]];
                        __weak id weakA = a;
                        if ([a respondsToSelector:@selector(setInvalidationHandler:)]) {
                            void (^invBlock)(void) = ^{
                                void (^cb)(NSString *) = nil;
                                @synchronized (aiwAssertionLock()) {
                                    if (sNativeAssertion == weakA || !aiwIsAssertionValidLocked(sNativeAssertion)) {
                                        sNativeAssertion = nil;
                                        sNativeAssertionMode = nil;
                                        cb = sNativeInvalidationHandler;
                                    }
                                }
                                if (cb) {
                                    dispatch_async(dispatch_get_main_queue(), ^{ cb(mode); });
                                }
                            };
                            ((void (*)(id, SEL, void (^)(void)))objc_msgSend)(a, @selector(setInvalidationHandler:), invBlock);
                        }
                        sNativeAssertion = a;
                        sNativeAssertionMode = mode;
                        if (outMode) *outMode = mode;
                        return YES;
                    } else {
                        if (a && [a respondsToSelector:@selector(invalidate)]) {
                            ((void (*)(id, SEL))objc_msgSend)(a, @selector(invalidate));
                        }
                        [errs addObject:[NSString stringWithFormat:@"BKS(%@) invalid", reasonNames[i]]];
                    }
                } @catch (NSException *ex) {
                    [errs addObject:[NSString stringWithFormat:@"BKS(%@) ex:%@", reasonNames[i], ex.reason ?: ex.name]];
                }
            }
        } else {
            [errs addObject:@"BKSProcessAssertion unavailable"];
        }

        // 2) Fallback to RunningBoardServices RBSAssertion (domain com.apple.common / FinishTaskUnbounded)
        dlopen("/System/Library/PrivateFrameworks/RunningBoardServices.framework/RunningBoardServices", RTLD_LAZY);
        Class rbsTargetCls = NSClassFromString(@"RBSTarget");
        Class rbsAttrCls = NSClassFromString(@"RBSDomainAttribute");
        Class rbsAssertCls = NSClassFromString(@"RBSAssertion");
        if (rbsTargetCls && rbsAttrCls && rbsAssertCls) {
            @try {
                id target = ((id (*)(id, SEL))objc_msgSend)(rbsTargetCls, @selector(currentProcess));
                id attr = ((id (*)(id, SEL, NSString *, NSString *))objc_msgSend)(
                    rbsAttrCls, @selector(attributeWithDomain:name:), @"com.apple.common", @"FinishTaskUnbounded");
                if (target && attr) {
                    id a = ((id (*)(id, SEL, NSString *, id, NSArray *))objc_msgSend)(
                        [rbsAssertCls alloc], @selector(initWithExplanation:target:attributes:),
                        @"aiw.keepalive.native", target, @[attr]);
                    NSError *rbsErr = nil;
                    BOOL ok = a && ((BOOL (*)(id, SEL, NSError **))objc_msgSend)(a, @selector(acquireWithError:), &rbsErr);
                    if (ok && aiwIsAssertionValidLocked(a)) {
                        NSString *mode = @"RBSAssertion(FinishTaskUnbounded)";
                        sNativeAssertion = a;
                        sNativeAssertionMode = mode;
                        if (outMode) *outMode = mode;
                        return YES;
                    }
                    if (a && [a respondsToSelector:@selector(invalidate)]) {
                        ((void (*)(id, SEL))objc_msgSend)(a, @selector(invalidate));
                    }
                    [errs addObject:[NSString stringWithFormat:@"RBS failed: %@", rbsErr.localizedDescription ?: @"denied"]];
                }
            } @catch (NSException *ex) {
                [errs addObject:[NSString stringWithFormat:@"RBS ex:%@", ex.reason ?: ex.name]];
            }
        } else {
            [errs addObject:@"RBSAssertion unavailable"];
        }

        if (outError) *outError = [errs componentsJoinedByString:@"; "];
        return NO;
    }
}

BOOL AIWTouchFileMtime(NSString *path) {
    if (!path.length) return NO;
    const char *p = path.fileSystemRepresentation;
    if (utimes(p, NULL) == 0) return YES;
    int fd = open(p, O_WRONLY | O_CREAT | O_TRUNC, 0666);
    if (fd < 0) return NO;
    char buf[32];
    int len = snprintf(buf, sizeof(buf), "%ld\n", (long)time(NULL));
    if (len > 0) (void)write(fd, buf, (size_t)len);
    close(fd);
    chmod(p, 0666);
    return YES;
}

#pragma mark - v4.0.49 heap attribution

#include <malloc/malloc.h>
#include <mach/mach.h>

#define AIW_BUCKETS 9
static const vm_size_t kAIWBucketMax[AIW_BUCKETS] = {64, 256, 1024, 4096, 16384, 65536, 262144, 1048576, (vm_size_t)-1};
static uint64_t gAIWBucketBytes[AIW_BUCKETS];
static uint64_t gAIWBucketCount[AIW_BUCKETS];
#define AIW_SAMPLES 6
static vm_address_t gAIWSampleAddr[AIW_SAMPLES];
static vm_size_t gAIWSampleSize[AIW_SAMPLES];
static unsigned char gAIWSampleHead[AIW_SAMPLES][48];

static void AIWHeapRecorder(task_t task, void *ctx, unsigned type, vm_range_t *ranges, unsigned count) {
    for (unsigned i = 0; i < count; i++) {
        vm_size_t sz = ranges[i].size;
        int b = 0;
        while (b < AIW_BUCKETS - 1 && sz > kAIWBucketMax[b]) b++;
        gAIWBucketBytes[b] += sz;
        gAIWBucketCount[b] += 1;
        if (sz < 4096) continue;
        // keep the AIW_SAMPLES biggest blocks (replace the smallest kept one)
        int minI = 0;
        for (int k = 1; k < AIW_SAMPLES; k++) if (gAIWSampleSize[k] < gAIWSampleSize[minI]) minI = k;
        if (sz > gAIWSampleSize[minI]) {
            gAIWSampleSize[minI] = sz;
            gAIWSampleAddr[minI] = ranges[i].address;
            memcpy(gAIWSampleHead[minI], (const void *)ranges[i].address, 48);
        }
    }
}

static kern_return_t AIWSelfReader(task_t task, vm_address_t address, vm_size_t size, void **ptr) {
    *ptr = (void *)address;
    return KERN_SUCCESS;
}

static NSString *AIWMB(uint64_t v) { return [NSString stringWithFormat:@"%.1f", v / 1048576.0]; }

NSString *AIWHeapReport(void) {
    NSMutableArray<NSString *> *zonesOut = [NSMutableArray array];
    vm_address_t *zones = NULL;
    unsigned zc = 0;
    if (malloc_get_all_zones(mach_task_self(), AIWSelfReader, &zones, &zc) != KERN_SUCCESS) zc = 0;
    malloc_zone_t *def = malloc_default_zone();
    for (unsigned i = 0; i < zc; i++) {
        malloc_zone_t *z = (malloc_zone_t *)zones[i];
        if (!z) continue;
        malloc_statistics_t st = {0};
        malloc_zone_statistics(z, &st);
        if (st.size_in_use < 1048576) continue;
        const char *nm = malloc_get_zone_name(z);
        [zonesOut addObject:[NSString stringWithFormat:@"%s %@ MB/%u 块", nm ? nm : "?", AIWMB(st.size_in_use), st.blocks_in_use]];
    }
    memset(gAIWBucketBytes, 0, sizeof gAIWBucketBytes);
    memset(gAIWBucketCount, 0, sizeof gAIWBucketCount);
    memset(gAIWSampleAddr, 0, sizeof gAIWSampleAddr);
    memset(gAIWSampleSize, 0, sizeof gAIWSampleSize);
    memset(gAIWSampleHead, 0, sizeof gAIWSampleHead);
    // walk every zone that holds memory (the default zone is often a thin wrapper over nano / scalable zones)
    for (unsigned i = 0; i < zc; i++) {
        malloc_zone_t *z = (malloc_zone_t *)zones[i];
        if (!z || !z->introspect || !z->introspect->enumerator || !z->introspect->force_lock) continue;
        malloc_statistics_t st = {0};
        malloc_zone_statistics(z, &st);
        if (st.size_in_use < 1048576) continue;
        z->introspect->force_lock(z);
        z->introspect->enumerator(mach_task_self(), NULL, MALLOC_PTR_IN_USE_RANGE_TYPE, (vm_address_t)z, AIWSelfReader, AIWHeapRecorder);
        z->introspect->force_unlock(z);
    }
    (void)def;
    static NSString *const names[AIW_BUCKETS] = {@"≤64B", @"≤256B", @"≤1K", @"≤4K", @"≤16K", @"≤64K", @"≤256K", @"≤1M", @">1M"};
    NSMutableArray<NSString *> *hist = [NSMutableArray array];
    for (int b = 0; b < AIW_BUCKETS; b++) {
        if (gAIWBucketBytes[b] < 1048576) continue;
        [hist addObject:[NSString stringWithFormat:@"%@ %@ MB×%llu", names[b], AIWMB(gAIWBucketBytes[b]), gAIWBucketCount[b]]];
    }
    NSMutableArray<NSString *> *samples = [NSMutableArray array];
    for (int k = 0; k < AIW_SAMPLES; k++) {
        if (!gAIWSampleSize[k]) continue;
        char txt[49];
        for (int j = 0; j < 48; j++) { unsigned char c = gAIWSampleHead[k][j]; txt[j] = (c >= 32 && c < 127) ? (char)c : '.'; }
        txt[48] = 0;
        [samples addObject:[NSString stringWithFormat:@"%luK[%s]", (unsigned long)(gAIWSampleSize[k] / 1024), txt]];
    }
    return [NSString stringWithFormat:@"分区 %@；大小分布 %@；最大块 %@",
            zonesOut.count ? [zonesOut componentsJoinedByString:@", "] : @"无",
            hist.count ? [hist componentsJoinedByString:@", "] : @"无",
            samples.count ? [samples componentsJoinedByString:@" "] : @"无"];
}
