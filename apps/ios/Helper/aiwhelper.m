#import <Foundation/Foundation.h>
#import <sys/stat.h>
#import <sqlite3.h>
#import <unistd.h>
#import <limits.h>

// TrollStore root helper for safe iPhone system & app cache scanning and cleaning.
// Only ever touches allowlisted cache/tmp directories (App Library/Caches, App tmp,
// CrashReporter logs, /var/mobile/tmp, and safe /var/mobile/Library/Caches subdirs).
// Never accepts arbitrary paths from CLI arguments.

static NSSet<NSString *> *protectedSystemCacheDirs(void) {
    static NSSet<NSString *> *s = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        s = [NSSet setWithArray:@[
            @"com.apple.MobileAsset",
            @"com.apple.iconservices",
            @"com.apple.dyld",
            @"com.apple.LaunchServices",
            @"com.apple.nsurlsessiond",
            @"com.apple.icloud.fmfd",
            @"FamilyCircle",
            @"CloudKit",
            @"GeoServices",
            @"PassKit",
            @"TelephonyUtilities"
        ]];
    });
    return s;
}

static void dirSize(NSString *dir, uint64_t *bytesOut, uint64_t *filesOut) {
    NSFileManager *fm = [NSFileManager defaultManager];
    BOOL isDir = NO;
    if (![fm fileExistsAtPath:dir isDirectory:&isDir] || !isDir) return;
    NSDirectoryEnumerator<NSURL *> *en = [fm enumeratorAtURL:[NSURL fileURLWithPath:dir isDirectory:YES]
                                  includingPropertiesForKeys:@[NSURLIsRegularFileKey, NSURLIsSymbolicLinkKey, NSURLFileAllocatedSizeKey, NSURLFileSizeKey]
                                                     options:0
                                                errorHandler:^BOOL(NSURL *u, NSError *e) { return YES; }];
    for (NSURL *u in en) {
        NSNumber *isLink = nil;
        [u getResourceValue:&isLink forKey:NSURLIsSymbolicLinkKey error:nil];
        if (isLink.boolValue) continue;
        NSNumber *isReg = nil;
        [u getResourceValue:&isReg forKey:NSURLIsRegularFileKey error:nil];
        if (!isReg.boolValue) continue;
        NSNumber *sz = nil;
        [u getResourceValue:&sz forKey:NSURLFileAllocatedSizeKey error:nil];
        if (!sz) [u getResourceValue:&sz forKey:NSURLFileSizeKey error:nil];
        if (sz) *bytesOut += sz.unsignedLongLongValue;
        *filesOut += 1;
    }
}

static void cleanDirContents(NSString *dir, NSSet<NSString *> *skipTopNames, uint64_t *freedOut, uint64_t *filesOut, NSMutableArray<NSString *> *errors) {
    NSFileManager *fm = [NSFileManager defaultManager];
    BOOL isDir = NO;
    if (![fm fileExistsAtPath:dir isDirectory:&isDir] || !isDir) return;
    NSError *err = nil;
    NSArray<NSString *> *entries = [fm contentsOfDirectoryAtPath:dir error:&err];
    if (!entries) {
        if (err && errors) [errors addObject:[NSString stringWithFormat:@"%@: %@", dir, err.localizedDescription]];
        return;
    }
    for (NSString *name in entries) {
        if ([name hasPrefix:@"."]) continue;
        if (skipTopNames && [skipTopNames containsObject:name]) continue;
        NSString *full = [dir stringByAppendingPathComponent:name];
        uint64_t b = 0, f = 0;
        BOOL subDir = NO;
        if ([fm fileExistsAtPath:full isDirectory:&subDir]) {
            if (subDir) {
                dirSize(full, &b, &f);
            } else {
                NSDictionary *attr = [fm attributesOfItemAtPath:full error:nil];
                b = [attr[NSFileSize] unsignedLongLongValue];
                f = 1;
            }
        }
        NSError *rmErr = nil;
        if ([fm removeItemAtPath:full error:&rmErr]) {
            *freedOut += b;
            *filesOut += f;
        } else if (rmErr && errors && errors.count < 20) {
            [errors addObject:[NSString stringWithFormat:@"%@: %@", name, rmErr.localizedDescription]];
        }
    }
}

static NSDictionary<NSString *, NSString *> *loadBundleDisplayNames(void) {
    NSMutableDictionary<NSString *, NSString *> *names = [NSMutableDictionary dictionary];
    NSFileManager *fm = [NSFileManager defaultManager];
    NSArray<NSString *> *roots = @[@"/var/containers/Bundle/Application", @"/Applications"];
    for (NSString *root in roots) {
        NSArray<NSString *> *items = [fm contentsOfDirectoryAtPath:root error:nil];
        for (NSString *item in items) {
            NSString *base = [root stringByAppendingPathComponent:item];
            NSString *appDir = nil;
            if ([item hasSuffix:@".app"]) {
                appDir = base;
            } else {
                for (NSString *sub in [fm contentsOfDirectoryAtPath:base error:nil] ?: @[]) {
                    if ([sub hasSuffix:@".app"]) { appDir = [base stringByAppendingPathComponent:sub]; break; }
                }
            }
            if (!appDir) continue;
            NSDictionary *info = [NSDictionary dictionaryWithContentsOfFile:[appDir stringByAppendingPathComponent:@"Info.plist"]];
            NSString *bid = info[@"CFBundleIdentifier"];
            if (![bid isKindOfClass:[NSString class]] || bid.length == 0) continue;
            NSString *disp = info[@"CFBundleDisplayName"] ?: info[@"CFBundleName"] ?: bid;
            if ([disp isKindOfClass:[NSString class]] && disp.length > 0) names[bid] = disp;
        }
    }
    return names;
}

static NSDictionary<NSString *, NSString *> *appContainerMap(void) {
    NSMutableDictionary<NSString *, NSString *> *map = [NSMutableDictionary dictionary];
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *root = @"/var/mobile/Containers/Data/Application";
    NSArray<NSString *> *uuids = [fm contentsOfDirectoryAtPath:root error:nil];
    for (NSString *u in uuids) {
        NSString *dir = [root stringByAppendingPathComponent:u];
        NSString *metaPath = [dir stringByAppendingPathComponent:@".com.apple.mobile_container_manager.metadata.plist"];
        NSDictionary *meta = [NSDictionary dictionaryWithContentsOfFile:metaPath];
        NSString *bid = meta[@"MCMMetadataIdentifier"];
        if ([bid isKindOfClass:[NSString class]] && bid.length > 0) {
            map[bid] = dir;
        }
    }
    return map;
}

static void printJSON(NSDictionary *obj) {
    NSData *d = [NSJSONSerialization dataWithJSONObject:obj options:0 error:nil];
    if (d) {
        fwrite(d.bytes, 1, d.length, stdout);
        fputc('\n', stdout);
        fflush(stdout);
    }
}

static int cmdScan(void) {
    NSDictionary<NSString *, NSString *> *displayNames = loadBundleDisplayNames();
    NSDictionary<NSString *, NSString *> *containers = appContainerMap();
    NSMutableArray<NSDictionary *> *items = [NSMutableArray array];
    uint64_t totalBytes = 0;

    // 1. Per-app caches (Library/Caches + tmp)
    for (NSString *bid in containers) {
        NSString *base = containers[bid];
        uint64_t b = 0, f = 0;
        dirSize([base stringByAppendingPathComponent:@"Library/Caches"], &b, &f);
        dirSize([base stringByAppendingPathComponent:@"tmp"], &b, &f);
        totalBytes += b;
        if (b >= 64 * 1024) {
            [items addObject:@{
                @"id": [@"app:" stringByAppendingString:bid],
                @"kind": @"app",
                @"bundle_id": bid,
                @"name": displayNames[bid] ?: bid,
                @"bytes": @(b),
                @"files": @(f)
            }];
        }
    }

    // 2. System crash logs
    {
        uint64_t b = 0, f = 0;
        dirSize(@"/var/mobile/Library/Logs/CrashReporter", &b, &f);
        totalBytes += b;
        if (b > 0) {
            [items addObject:@{
                @"id": @"sys:crash_logs",
                @"kind": @"system",
                @"name": @"系统崩溃与诊断日志",
                @"bytes": @(b),
                @"files": @(f)
            }];
        }
    }

    // 3. System /var/mobile/Library/Caches (excluding protected dirs)
    {
        NSFileManager *fm = [NSFileManager defaultManager];
        NSSet<NSString *> *skip = protectedSystemCacheDirs();
        NSString *root = @"/var/mobile/Library/Caches";
        uint64_t b = 0, f = 0;
        for (NSString *name in [fm contentsOfDirectoryAtPath:root error:nil] ?: @[]) {
            if ([name hasPrefix:@"."] || [skip containsObject:name]) continue;
            NSString *full = [root stringByAppendingPathComponent:name];
            BOOL isDir = NO;
            if ([fm fileExistsAtPath:full isDirectory:&isDir]) {
                if (isDir) dirSize(full, &b, &f);
                else {
                    b += [[fm attributesOfItemAtPath:full error:nil][NSFileSize] unsignedLongLongValue];
                    f += 1;
                }
            }
        }
        totalBytes += b;
        if (b > 0) {
            [items addObject:@{
                @"id": @"sys:mobile_caches",
                @"kind": @"system",
                @"name": @"系统通用缓存",
                @"bytes": @(b),
                @"files": @(f)
            }];
        }
    }

    // 4. /var/mobile/tmp
    {
        uint64_t b = 0, f = 0;
        dirSize(@"/var/mobile/tmp", &b, &f);
        totalBytes += b;
        if (b > 0) {
            [items addObject:@{
                @"id": @"sys:mobile_tmp",
                @"kind": @"system",
                @"name": @"系统临时文件",
                @"bytes": @(b),
                @"files": @(f)
            }];
        }
    }

    [items sortUsingComparator:^NSComparisonResult(NSDictionary *a, NSDictionary *b) {
        return [b[@"bytes"] compare:a[@"bytes"]];
    }];
    if (items.count > 60) {
        [items removeObjectsInRange:NSMakeRange(60, items.count - 60)];
    }
    printJSON(@{
        @"ok": @YES,
        @"total_bytes": @(totalBytes),
        @"app_count": @(containers.count),
        @"items": items
    });
    return 0;
}

static int cmdClean(NSArray<NSString *> *targets) {
    NSDictionary<NSString *, NSString *> *displayNames = loadBundleDisplayNames();
    NSDictionary<NSString *, NSString *> *containers = appContainerMap();
    BOOL cleanAll = [targets containsObject:@"--all"] || [targets containsObject:@"all"];
    NSMutableArray<NSString *> *want = [NSMutableArray array];
    if (cleanAll) {
        for (NSString *bid in containers) [want addObject:[@"app:" stringByAppendingString:bid]];
        [want addObjectsFromArray:@[@"sys:crash_logs", @"sys:mobile_caches", @"sys:mobile_tmp"]];
    } else {
        [want addObjectsFromArray:targets];
    }

    uint64_t totalFreed = 0, totalFiles = 0;
    NSMutableArray<NSDictionary *> *cleaned = [NSMutableArray array];
    NSMutableArray<NSString *> *errors = [NSMutableArray array];

    for (NSString *tid in want) {
        uint64_t b = 0, f = 0;
        NSString *name = tid;
        if ([tid hasPrefix:@"app:"]) {
            NSString *bid = [tid substringFromIndex:4];
            NSString *base = containers[bid];
            if (!base) {
                if (!cleanAll) [errors addObject:[NSString stringWithFormat:@"未找到 App 容器: %@", bid]];
                continue;
            }
            name = displayNames[bid] ?: bid;
            cleanDirContents([base stringByAppendingPathComponent:@"Library/Caches"], nil, &b, &f, errors);
            cleanDirContents([base stringByAppendingPathComponent:@"tmp"], nil, &b, &f, errors);
        } else if ([tid isEqualToString:@"sys:crash_logs"]) {
            name = @"系统崩溃与诊断日志";
            cleanDirContents(@"/var/mobile/Library/Logs/CrashReporter", nil, &b, &f, errors);
        } else if ([tid isEqualToString:@"sys:mobile_caches"]) {
            name = @"系统通用缓存";
            cleanDirContents(@"/var/mobile/Library/Caches", protectedSystemCacheDirs(), &b, &f, errors);
        } else if ([tid isEqualToString:@"sys:mobile_tmp"]) {
            name = @"系统临时文件";
            cleanDirContents(@"/var/mobile/tmp", nil, &b, &f, errors);
        } else {
            [errors addObject:[NSString stringWithFormat:@"不支持的清理项: %@", tid]];
            continue;
        }
        totalFreed += b;
        totalFiles += f;
        if (b > 0 || f > 0 || !cleanAll) {
            [cleaned addObject:@{@"id": tid, @"name": name, @"freed_bytes": @(b), @"files": @(f)}];
        }
    }

    [cleaned sortUsingComparator:^NSComparisonResult(NSDictionary *a, NSDictionary *b) {
        return [b[@"freed_bytes"] compare:a[@"freed_bytes"]];
    }];
    if (cleaned.count > 40) {
        [cleaned removeObjectsInRange:NSMakeRange(40, cleaned.count - 40)];
    }

    printJSON(@{
        @"ok": @YES,
        @"freed_bytes": @(totalFreed),
        @"removed_files": @(totalFiles),
        @"cleaned": cleaned,
        @"errors": errors
    });
    return 0;
}

static int cmdCallHistory(int limit, NSString *filter) {
    if (limit < 1) limit = 20;
    if (limit > 100) limit = 100;
    NSString *dbPath = @"/var/mobile/Library/CallHistoryDB/CallHistory.storedata";
    if (![[NSFileManager defaultManager] fileExistsAtPath:dbPath]) {
        printJSON(@{@"ok": @NO, @"error": @"未找到系统通话记录数据库"});
        return 1;
    }
    sqlite3 *db = NULL;
    if (sqlite3_open_v2(dbPath.UTF8String, &db, SQLITE_OPEN_READONLY, NULL) != SQLITE_OK) {
        NSString *err = db ? [NSString stringWithUTF8String:sqlite3_errmsg(db)] : @"open failed";
        if (db) sqlite3_close(db);
        printJSON(@{@"ok": @NO, @"error": [NSString stringWithFormat:@"无法读取通话记录：%@", err]});
        return 1;
    }
    NSString *where = @"1=1";
    if ([filter isEqualToString:@"missed"]) {
        where = @"ZORIGINATED = 0 AND ZANSWERED = 0";
    } else if ([filter isEqualToString:@"incoming"]) {
        where = @"ZORIGINATED = 0";
    } else if ([filter isEqualToString:@"outgoing"]) {
        where = @"ZORIGINATED = 1";
    }
    NSString *sql = [NSString stringWithFormat:
        @"SELECT COALESCE(ZADDRESS,''), COALESCE(ZDATE,0), COALESCE(ZDURATION,0), COALESCE(ZANSWERED,0), "
         "COALESCE(ZORIGINATED,0), COALESCE(ZNAME,''), COALESCE(ZLOCATION,''), COALESCE(ZISO_COUNTRY_CODE,'') "
         "FROM ZCALLRECORD WHERE %@ ORDER BY ZDATE DESC LIMIT %d", where, limit];
    sqlite3_stmt *stmt = NULL;
    if (sqlite3_prepare_v2(db, sql.UTF8String, -1, &stmt, NULL) != SQLITE_OK) {
        NSString *err = [NSString stringWithUTF8String:sqlite3_errmsg(db)];
        sqlite3_close(db);
        printJSON(@{@"ok": @NO, @"error": [NSString stringWithFormat:@"查询通话记录失败：%@", err]});
        return 1;
    }
    NSMutableArray<NSDictionary *> *items = [NSMutableArray array];
    NSISO8601DateFormatter *iso = [[NSISO8601DateFormatter alloc] init];
    while (sqlite3_step(stmt) == SQLITE_ROW) {
        const unsigned char *cAddr = sqlite3_column_text(stmt, 0);
        double coreDate = sqlite3_column_double(stmt, 1);
        double dur = sqlite3_column_double(stmt, 2);
        int answered = sqlite3_column_int(stmt, 3);
        int originated = sqlite3_column_int(stmt, 4);
        const unsigned char *cName = sqlite3_column_text(stmt, 5);
        const unsigned char *cLoc = sqlite3_column_text(stmt, 6);
        const unsigned char *cCountry = sqlite3_column_text(stmt, 7);
        double unixTs = coreDate > 0 ? (coreDate + 978307200.0) : 0;
        NSString *timeStr = unixTs > 0 ? [iso stringFromDate:[NSDate dateWithTimeIntervalSince1970:unixTs]] : @"";
        NSString *kind = originated ? @"outgoing" : (answered ? @"incoming" : @"missed");
        [items addObject:@{
            @"number": cAddr ? [NSString stringWithUTF8String:(const char *)cAddr] : @"",
            @"time": timeStr,
            @"timestamp": @(unixTs),
            @"duration": @((int)dur),
            @"answered": @(answered != 0),
            @"originated": @(originated != 0),
            @"kind": kind,
            @"name": cName ? [NSString stringWithUTF8String:(const char *)cName] : @"",
            @"location": cLoc ? [NSString stringWithUTF8String:(const char *)cLoc] : @"",
            @"country": cCountry ? [NSString stringWithUTF8String:(const char *)cCountry] : @""
        }];
    }
    sqlite3_finalize(stmt);
    sqlite3_close(db);
    printJSON(@{@"ok": @YES, @"count": @(items.count), @"items": items});
    return 0;
}

// ---------------------------------------------------------------------------------------------------------------
// v4.0.24 通话录音转文字 (CallRecorder.swift): read-only listing / copying of 巨魔录音机 TrollRecorder recordings, deleting ONE
// verified recording (v4.0.27: with its 保留通道 channel files), and listing TrollRecorder's processes - for when TrollRecorder's files or its root-spawned service
// are not visible to aiw (mobile). Paths are checked against TrollRecorder's own folders after resolving symlinks; only
// audio files are ever copied or removed; nothing else (TrollRecorder's database / settings) can be touched.
extern int proc_listallpids(void *buffer, int buffersize);
extern int proc_pidpath(int pid, void *buffer, uint32_t buffersize);
extern int proc_name(int pid, void *buffer, uint32_t buffersize);

static NSArray<NSString *> *trRoots(void) {
    // v4.0.26: + /var/mobile/Media/DCIM/TrollRecorder (Recordings/<date>/<id>/audio.mixed.m4a). Only that sub-folder of
    // DCIM, never the camera roll; compared after realpath (so /private/var/... and /var/... both match)
    NSMutableArray *roots = [NSMutableArray arrayWithArray:@[@"/var/mobile/Library/Preferences/wiki.qaq.trapp",
                                                             @"/var/mobile/Media/TrollRecorder",
                                                             @"/var/mobile/Media/DCIM/TrollRecorder"]];
    NSString *base = @"/var/mobile/Containers/Data/Application";
    for (NSString *uuid in [[NSFileManager defaultManager] contentsOfDirectoryAtPath:base error:nil] ?: @[]) {
        NSString *meta = [NSString stringWithFormat:@"%@/%@/.com.apple.mobile_container_manager.metadata.plist", base, uuid];
        NSDictionary *d = [NSDictionary dictionaryWithContentsOfFile:meta];
        if ([d[@"MCMMetadataIdentifier"] isEqual:@"wiki.qaq.trapp"]) {
            [roots addObject:[NSString stringWithFormat:@"%@/%@", base, uuid]];
        }
    }
    return roots;
}

static NSString *realPath(NSString *p) {
    char buf[PATH_MAX];
    if (!realpath(p.fileSystemRepresentation, buf)) return nil;
    return [NSString stringWithUTF8String:buf];
}

static BOOL underTR(NSString *p) {
    NSString *rp = realPath(p);
    if (!rp) return NO;
    for (NSString *r in trRoots()) {
        NSString *rr = realPath(r);
        if (!rr) continue;
        if ([rp isEqualToString:rr] || [rp hasPrefix:[rr stringByAppendingString:@"/"]]) return YES;
    }
    return NO;
}

static BOOL isAudio(NSString *p) {
    NSString *e = p.pathExtension.lowercaseString;
    return [@[@"m4a", @"caf", @"wav", @"aac", @"mp3"] containsObject:e];
}

static int cmdCallrecLs(NSString *dir) {
    if (!underTR(dir)) { printJSON(@{@"ok": @NO, @"error": @"not a TrollRecorder folder"}); return 1; }
    NSMutableArray *files = [NSMutableArray array];
    NSDirectoryEnumerator *en = [[NSFileManager defaultManager] enumeratorAtPath:dir];
    NSString *rel;
    while ((rel = [en nextObject])) {
        if (en.level > 4) { [en skipDescendants]; continue; }
        NSString *p = [dir stringByAppendingPathComponent:rel];
        NSDictionary *a = en.fileAttributes;
        if (![a.fileType isEqual:NSFileTypeRegular] || !isAudio(p)) continue;
        [files addObject:@{@"path": p, @"size": @(a.fileSize),
                           @"mtime": @([a.fileModificationDate timeIntervalSince1970])}];
        if (files.count >= 2000) break;
    }
    printJSON(@{@"ok": @YES, @"files": files});
    return 0;
}

static int cmdCallrecCp(NSString *src, NSString *dst) {
    if (!underTR(src) || !isAudio(src)) { printJSON(@{@"ok": @NO, @"error": @"not a TrollRecorder recording"}); return 1; }
    NSString *parent = realPath(dst.stringByDeletingLastPathComponent);
    BOOL inApps = parent && ([parent hasPrefix:@"/private/var/mobile/Containers/Data/Application/"] ||
                             [parent hasPrefix:@"/var/mobile/Containers/Data/Application/"]);
    if (!inApps || ![dst hasSuffix:@".callrec"]) {
        printJSON(@{@"ok": @NO, @"error": @"bad destination"}); return 1;
    }
    [[NSFileManager defaultManager] removeItemAtPath:dst error:nil];
    NSError *err = nil;
    if (![[NSFileManager defaultManager] copyItemAtPath:src toPath:dst error:&err]) {
        printJSON(@{@"ok": @NO, @"error": err.localizedDescription ?: @"copy failed"}); return 1;
    }
    chown(dst.fileSystemRepresentation, 501, 501);
    chmod(dst.fileSystemRepresentation, 0600);
    printJSON(@{@"ok": @YES});
    return 0;
}

// v4.0.27 分声道: one recording = its mixed file + the channel files TrollRecorder's「保留通道」keeps next to it, removed
// together: EVERY path is checked first (regular audio file under TrollRecorder's folders) and nothing is removed when
// one of them fails the check.
static int cmdCallrecRm(NSArray<NSString *> *paths) {
    if (paths.count == 0 || paths.count > 8) { printJSON(@{@"ok": @NO, @"error": @"bad arguments"}); return 1; }
    for (NSString *path in paths) {
        struct stat st;
        if (lstat(path.fileSystemRepresentation, &st) != 0 || !S_ISREG(st.st_mode) || !underTR(path) || !isAudio(path)) {
            printJSON(@{@"ok": @NO, @"error": @"not a TrollRecorder recording"}); return 1;
        }
    }
    NSMutableArray *failed = [NSMutableArray array];
    for (NSString *path in paths) {
        if (unlink(path.fileSystemRepresentation) != 0) [failed addObject:path.lastPathComponent ?: @""];
    }
    if (failed.count) { printJSON(@{@"ok": @NO, @"error": @"unlink failed", @"failed": failed}); return 1; }
    printJSON(@{@"ok": @YES, @"removed": @(paths.count)});
    return 0;
}

static int cmdCallrecProcs(void) {
    int n = proc_listallpids(NULL, 0);
    if (n <= 0) { printJSON(@{@"ok": @NO, @"error": @"proc_listallpids failed"}); return 1; }
    int cap = n + 64;
    int *pids = calloc(cap, sizeof(int));
    int got = proc_listallpids(pids, cap * (int)sizeof(int));
    NSMutableArray *out = [NSMutableArray array];
    for (int i = 0; i < got; i++) {
        if (pids[i] <= 0) continue;
        char path[4096] = {0}, name[256] = {0};
        proc_pidpath(pids[i], path, sizeof(path));
        proc_name(pids[i], name, sizeof(name));
        NSString *p = [NSString stringWithUTF8String:path] ?: @"";
        NSString *nm = [NSString stringWithUTF8String:name] ?: @"";
        if ([p containsString:@"/TRApp.app/"] || [nm isEqualToString:@"TRCallMonitor"] || [p containsString:@"wiki.qaq.trapp"]) {
            [out addObject:@{@"pid": @(pids[i]), @"name": nm.length ? nm : p.lastPathComponent, @"path": p}];
        }
    }
    free(pids);
    printJSON(@{@"ok": @YES, @"procs": out});
    return 0;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc < 2) {
            printJSON(@{@"ok": @NO, @"error": @"usage: aiwhelper scan | clean [--all | id ...] | callhistory [limit] [filter]"});
            return 1;
        }
        NSString *cmd = [NSString stringWithUTF8String:argv[1]];
        if ([cmd isEqualToString:@"scan"]) {
            return cmdScan();
        }
        if ([cmd isEqualToString:@"clean"]) {
            NSMutableArray<NSString *> *args = [NSMutableArray array];
            for (int i = 2; i < argc; i++) {
                [args addObject:[NSString stringWithUTF8String:argv[i]]];
            }
            if (args.count == 0) {
                printJSON(@{@"ok": @NO, @"error": @"clean requires --all or at least one target id"});
                return 1;
            }
            return cmdClean(args);
        }
        if ([cmd isEqualToString:@"callhistory"]) {
            int limit = (argc >= 3) ? atoi(argv[2]) : 20;
            NSString *filter = (argc >= 4) ? [NSString stringWithUTF8String:argv[3]] : @"all";
            return cmdCallHistory(limit, filter);
        }
        if ([cmd isEqualToString:@"callrec-ls"] && argc >= 3) {
            return cmdCallrecLs([NSString stringWithUTF8String:argv[2]]);
        }
        if ([cmd isEqualToString:@"callrec-cp"] && argc >= 4) {
            return cmdCallrecCp([NSString stringWithUTF8String:argv[2]], [NSString stringWithUTF8String:argv[3]]);
        }
        if ([cmd isEqualToString:@"callrec-rm"] && argc >= 3) {
            NSMutableArray *ps = [NSMutableArray array];
            for (int i = 2; i < argc; i++) [ps addObject:[NSString stringWithUTF8String:argv[i]]];
            return cmdCallrecRm(ps);
        }
        if ([cmd isEqualToString:@"callrec-procs"]) {
            return cmdCallrecProcs();
        }
        printJSON(@{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown command: %@", cmd]});
        return 1;
    }
}
