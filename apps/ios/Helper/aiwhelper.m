#import <Foundation/Foundation.h>
#import <sys/stat.h>
#import <sqlite3.h>
#import <unistd.h>
#import <limits.h>
#import <dlfcn.h>
#import <mach/mach_time.h>
#import <math.h>
#import <signal.h>
#import <errno.h>
#import <objc/message.h>
#import <sys/socket.h>
#import <sys/un.h>
#import <poll.h>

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

static NSString *abDigitsOnly(NSString *s) {
    if (!s.length) return @"";
    NSMutableString *d = [NSMutableString stringWithCapacity:s.length];
    for (NSUInteger i = 0; i < s.length; i++) {
        unichar ch = [s characterAtIndex:i];
        if (ch >= '0' && ch <= '9') [d appendFormat:@"%C", ch];
    }
    return d;
}

static NSString *abResolveContactName(NSString *rawPhone) {
    NSString *digits = abDigitsOnly(rawPhone);
    if (digits.length < 5) return @"";
    NSString *tail = digits.length > 7 ? [digits substringFromIndex:digits.length - 7] : digits;
    NSString *abPath = @"/var/mobile/Library/AddressBook/AddressBook.sqlitedb";
    if (![[NSFileManager defaultManager] fileExistsAtPath:abPath]) return @"";
    sqlite3 *db = NULL;
    if (sqlite3_open_v2(abPath.UTF8String, &db, SQLITE_OPEN_READONLY, NULL) != SQLITE_OK) {
        if (db) sqlite3_close(db);
        return @"";
    }
    NSString *sql =
        @"SELECT COALESCE(p.Nickname,''), COALESCE(p.Last,''), COALESCE(p.First,''), "
         "COALESCE(p.Organization,''), COALESCE(v.value,'') "
         "FROM ABMultiValue v JOIN ABPerson p ON p.ROWID = v.record_id "
         "WHERE v.property = 3 AND "
         "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(v.value,' ',''),'-',''),'(',''),')',''),'+','') LIKE ? LIMIT 20";
    sqlite3_stmt *stmt = NULL;
    NSString *best = @"";
    if (sqlite3_prepare_v2(db, sql.UTF8String, -1, &stmt, NULL) == SQLITE_OK) {
        NSString *pat = [NSString stringWithFormat:@"%%%@", tail];
        sqlite3_bind_text(stmt, 1, pat.UTF8String, -1, SQLITE_TRANSIENT);
        while (sqlite3_step(stmt) == SQLITE_ROW) {
            const unsigned char *cNick = sqlite3_column_text(stmt, 0);
            const unsigned char *cLast = sqlite3_column_text(stmt, 1);
            const unsigned char *cFirst = sqlite3_column_text(stmt, 2);
            const unsigned char *cOrg = sqlite3_column_text(stmt, 3);
            const unsigned char *cVal = sqlite3_column_text(stmt, 4);
            NSString *valDigits = abDigitsOnly(cVal ? [NSString stringWithUTF8String:(const char *)cVal] : @"");
            if (valDigits.length < 5) continue;
            BOOL match = [valDigits isEqualToString:digits] ||
                         (digits.length >= 7 && [valDigits hasSuffix:digits]) ||
                         (valDigits.length >= 7 && [digits hasSuffix:valDigits]);
            if (!match) continue;
            NSString *nick = cNick ? [[NSString stringWithUTF8String:(const char *)cNick] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] : @"";
            NSString *last = cLast ? [[NSString stringWithUTF8String:(const char *)cLast] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] : @"";
            NSString *first = cFirst ? [[NSString stringWithUTF8String:(const char *)cFirst] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] : @"";
            NSString *org = cOrg ? [[NSString stringWithUTF8String:(const char *)cOrg] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] : @"";
            if (nick.length) { best = nick; break; }
            if (last.length && first.length) {
                BOOL cjk = NO;
                for (NSUInteger i = 0; i < last.length; i++) {
                    if ([last characterAtIndex:i] >= 0x4E00) { cjk = YES; break; }
                }
                best = cjk ? [last stringByAppendingString:first] : [NSString stringWithFormat:@"%@ %@", first, last];
                break;
            }
            if (first.length) { best = first; break; }
            if (last.length) { best = last; break; }
            if (org.length) { best = org; break; }
        }
    }
    if (stmt) sqlite3_finalize(stmt);
    sqlite3_close(db);
    return best;
}

static NSString *chReadAddrCol(sqlite3_stmt *stmt, int idx) {
    int tp = sqlite3_column_type(stmt, idx);
    if (tp == SQLITE_TEXT) {
        const unsigned char *t = sqlite3_column_text(stmt, idx);
        return t ? [[NSString stringWithUTF8String:(const char *)t] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] : @"";
    }
    if (tp == SQLITE_BLOB) {
        const void *b = sqlite3_column_blob(stmt, idx);
        int sz = sqlite3_column_bytes(stmt, idx);
        if (b && sz > 0 && sz <= 256) {
            NSString *s = [[NSString alloc] initWithBytes:b length:(NSUInteger)sz encoding:NSUTF8StringEncoding];
            if (s.length) return [s stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        }
    }
    return @"";
}

static NSDictionary<NSNumber *, NSString *> *chLoadRemoteHandles(sqlite3 *db) {
    NSMutableDictionary<NSNumber *, NSString *> *map = [NSMutableDictionary dictionary];
    sqlite3_stmt *ts = NULL;
    NSString *joinTbl = nil, *callCol = nil, *handleCol = nil;
    if (sqlite3_prepare_v2(db, "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%REMOTEPARTICIPANTHANDLES%'", -1, &ts, NULL) == SQLITE_OK) {
        if (sqlite3_step(ts) == SQLITE_ROW) {
            const unsigned char *tn = sqlite3_column_text(ts, 0);
            if (tn) joinTbl = [NSString stringWithUTF8String:(const char *)tn];
        }
    }
    if (ts) sqlite3_finalize(ts);
    if (!joinTbl.length || [joinTbl containsString:@"\""]) return map;

    sqlite3_stmt *ps = NULL;
    NSString *pragma = [NSString stringWithFormat:@"PRAGMA table_info(\"%@\")", joinTbl];
    if (sqlite3_prepare_v2(db, pragma.UTF8String, -1, &ps, NULL) == SQLITE_OK) {
        while (sqlite3_step(ps) == SQLITE_ROW) {
            const unsigned char *cn = sqlite3_column_text(ps, 1);
            if (!cn) continue;
            NSString *c = [NSString stringWithUTF8String:(const char *)cn];
            NSString *cu = c.uppercaseString;
            if ([cu containsString:@"CALL"] && !callCol) callCol = c;
            else if ([cu containsString:@"HANDLE"] && !handleCol) handleCol = c;
        }
    }
    if (ps) sqlite3_finalize(ps);
    if (!callCol.length || !handleCol.length) return map;

    NSString *q = [NSString stringWithFormat:
        @"SELECT j.\"%@\", COALESCE(h.ZVALUE,'') FROM \"%@\" j JOIN ZHANDLE h ON h.Z_PK = j.\"%@\" "
         "WHERE COALESCE(h.ZVALUE,'') != '' ORDER BY j.\"%@\" DESC LIMIT 600",
        callCol, joinTbl, handleCol, callCol];
    sqlite3_stmt *s = NULL;
    if (sqlite3_prepare_v2(db, q.UTF8String, -1, &s, NULL) == SQLITE_OK) {
        while (sqlite3_step(s) == SQLITE_ROW) {
            long long pk = sqlite3_column_int64(s, 0);
            const unsigned char *v = sqlite3_column_text(s, 1);
            if (v && !map[@(pk)]) {
                NSString *sv = [[NSString stringWithUTF8String:(const char *)v] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                if (sv.length) map[@(pk)] = sv;
            }
        }
    }
    if (s) sqlite3_finalize(s);
    return map;
}

static BOOL trLooksLikeWeChatId(NSString *s) {
    NSString *t = [s stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (t.length < 6 || t.length > 80) return NO;
    NSString *low = t.lowercaseString;
    if ([low hasPrefix:@"wxid_"] || [low hasPrefix:@"gh_"]) return YES;
    if ([low hasSuffix:@"@chatroom"] || [low hasSuffix:@"@openim"]) return YES;
    return NO;
}

static BOOL trIsLocalOrSelfKey(NSString *k) {
    if (k.length == 0) return NO;
    if ([k containsString:@"local"] || [k containsString:@"senderidentity"] || [k containsString:@"sender_identity"] ||
        [k containsString:@"owner"] || [k containsString:@"myphone"] || [k containsString:@"mynumber"] ||
        [k containsString:@"myname"] || [k containsString:@"my_"] || [k containsString:@"self"] ||
        [k containsString:@"sim"] || [k containsString:@"carrier"] || [k containsString:@"subscription"] ||
        [k containsString:@"device"] || [k containsString:@"host"] || [k containsString:@"currentuser"] ||
        [k containsString:@"loginuser"] || [k containsString:@"from_me"] || [k containsString:@"me_"]) {
        return YES;
    }
    return [k isEqualToString:@"me"] || [k isEqualToString:@"my"] || [k isEqualToString:@"line"];
}

static BOOL trDictIsLocalParticipant(NSDictionary *dict) {
    for (id rawKey in dict) {
        if (![rawKey isKindOfClass:[NSString class]]) continue;
        NSString *k = [(NSString *)rawKey lowercaseString];
        id v = dict[rawKey];
        if ([k isEqualToString:@"islocal"] || [k isEqualToString:@"is_local"] ||
            [k isEqualToString:@"isme"] || [k isEqualToString:@"is_me"] ||
            [k isEqualToString:@"isself"] || [k isEqualToString:@"is_self"]) {
            if ([v isKindOfClass:[NSNumber class]] && [v boolValue]) return YES;
            if ([v isKindOfClass:[NSString class]] && [@[@"1", @"true", @"yes"] containsObject:[(NSString *)v lowercaseString]]) return YES;
        }
        if (([k isEqualToString:@"role"] || [k isEqualToString:@"side"] || [k isEqualToString:@"type"]) &&
            [v isKindOfClass:[NSString class]]) {
            NSString *sv = [(NSString *)v lowercaseString];
            if ([sv isEqualToString:@"local"] || [sv isEqualToString:@"me"] || [sv isEqualToString:@"self"]) return YES;
        }
    }
    return NO;
}

// Parse WeChat WCDB_Contact.sqlite `dbContactRemark` protobuf (Field 3 = remark, Field 1 = nickname)
static NSString *wechatParseRemarkBlob(const uint8_t *buf, size_t len) {
    size_t i = 0;
    NSString *remark = @"";
    NSString *nick = @"";
    while (i < len) {
        uint64_t tag = 0;
        int shift = 0;
        while (i < len && shift < 64) {
            uint8_t b = buf[i++];
            tag |= (uint64_t)(b & 0x7F) << shift;
            if ((b & 0x80) == 0) break;
            shift += 7;
        }
        uint64_t field = tag >> 3;
        uint64_t wire = tag & 0x7;
        if (wire == 0) {
            while (i < len && (buf[i++] & 0x80)) {}
        } else if (wire == 1) {
            if (i + 8 > len) break;
            i += 8;
        } else if (wire == 5) {
            if (i + 4 > len) break;
            i += 4;
        } else if (wire == 2) {
            uint64_t slen = 0;
            shift = 0;
            while (i < len && shift < 64) {
                uint8_t b = buf[i++];
                slen |= (uint64_t)(b & 0x7F) << shift;
                if ((b & 0x80) == 0) break;
                shift += 7;
            }
            if (slen > len - i) break;
            if ((field == 1 || field == 3) && slen > 0 && slen <= 512) {
                NSString *sv = [[NSString alloc] initWithBytes:(buf + i) length:(NSUInteger)slen encoding:NSUTF8StringEncoding];
                sv = [sv stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                if (sv.length) {
                    if (field == 3 && !remark.length) remark = sv;
                    else if (field == 1 && !nick.length) nick = sv;
                }
            }
            i += (size_t)slen;
        } else {
            break;
        }
    }
    return remark.length ? remark : nick;
}

static NSString *wechatResolveContactName(NSString *rawWxid) {
    NSString *wxid = [rawWxid stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (wxid.length < 4 || wxid.length > 100) return @"";
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *appsRoot = @"/var/mobile/Containers/Data/Application";
    NSString *wxDocs = nil;
    for (NSString *uuid in [fm contentsOfDirectoryAtPath:appsRoot error:nil] ?: @[]) {
        NSString *meta = [[appsRoot stringByAppendingPathComponent:uuid] stringByAppendingPathComponent:@".com.apple.mobile_container_manager.metadata.plist"];
        NSDictionary *d = [NSDictionary dictionaryWithContentsOfFile:meta];
        if ([[d objectForKey:@"MCMMetadataIdentifier"] isEqualToString:@"com.tencent.xin"]) {
            wxDocs = [[appsRoot stringByAppendingPathComponent:uuid] stringByAppendingPathComponent:@"Documents"];
            break;
        }
    }
    if (!wxDocs.length) return @"";
    NSMutableArray<NSDictionary *> *dbs = [NSMutableArray array];
    for (NSString *sub in [fm contentsOfDirectoryAtPath:wxDocs error:nil] ?: @[]) {
        if (sub.length != 32) continue;
        NSString *dbp = [[[wxDocs stringByAppendingPathComponent:sub] stringByAppendingPathComponent:@"DB"] stringByAppendingPathComponent:@"WCDB_Contact.sqlite"];
        NSDictionary *attr = [fm attributesOfItemAtPath:dbp error:nil];
        if (attr) {
            [dbs addObject:@{@"path": dbp, @"mtime": @([attr.fileModificationDate timeIntervalSince1970])}];
        }
    }
    [dbs sortUsingComparator:^NSComparisonResult(NSDictionary *a, NSDictionary *b) {
        return [b[@"mtime"] compare:a[@"mtime"]];
    }];
    for (NSDictionary *entry in dbs) {
        NSString *dbp = entry[@"path"];
        sqlite3 *db = NULL;
        if (sqlite3_open_v2(dbp.UTF8String, &db, SQLITE_OPEN_READONLY, NULL) != SQLITE_OK) {
            if (db) sqlite3_close(db);
            continue;
        }
        NSString *found = @"";
        sqlite3_stmt *stmt = NULL;
        const char *sql = "SELECT dbContactRemark FROM Friend WHERE userName = ? LIMIT 1";
        if (sqlite3_prepare_v2(db, sql, -1, &stmt, NULL) == SQLITE_OK) {
            sqlite3_bind_text(stmt, 1, wxid.UTF8String, -1, SQLITE_TRANSIENT);
            if (sqlite3_step(stmt) == SQLITE_ROW) {
                const void *blob = sqlite3_column_blob(stmt, 0);
                int bsz = sqlite3_column_bytes(stmt, 0);
                if (blob && bsz > 0) {
                    found = wechatParseRemarkBlob((const uint8_t *)blob, (size_t)bsz);
                }
            }
        }
        if (stmt) sqlite3_finalize(stmt);
        sqlite3_close(db);
        if (found.length) return found;
    }
    return @"";
}

static NSString *trNormalizeApp(NSString *raw);
static BOOL trLooksGenericName(NSString *s);
static BOOL trLooksLikePhone(NSString *s);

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
    BOOL hasSvcProvider = NO;
    sqlite3_stmt *ps = NULL;
    if (sqlite3_prepare_v2(db, "PRAGMA table_info(ZCALLRECORD)", -1, &ps, NULL) == SQLITE_OK) {
        while (sqlite3_step(ps) == SQLITE_ROW) {
            const unsigned char *cn = sqlite3_column_text(ps, 1);
            if (cn && [[NSString stringWithUTF8String:(const char *)cn].uppercaseString isEqualToString:@"ZSERVICE_PROVIDER"]) {
                hasSvcProvider = YES;
            }
        }
    }
    if (ps) sqlite3_finalize(ps);

    NSDictionary<NSNumber *, NSString *> *handles = chLoadRemoteHandles(db);
    NSString *where = @"1=1";
    if ([filter isEqualToString:@"missed"]) {
        where = @"ZORIGINATED = 0 AND ZANSWERED = 0";
    } else if ([filter isEqualToString:@"incoming"]) {
        where = @"ZORIGINATED = 0";
    } else if ([filter isEqualToString:@"outgoing"]) {
        where = @"ZORIGINATED = 1";
    }
    NSString *svcExpr = hasSvcProvider ? @"COALESCE(ZSERVICE_PROVIDER,'')" : @"''";
    NSString *sql = [NSString stringWithFormat:
        @"SELECT Z_PK, ZADDRESS, COALESCE(ZDATE,0), COALESCE(ZDURATION,0), COALESCE(ZANSWERED,0), "
         "COALESCE(ZORIGINATED,0), COALESCE(ZNAME,''), COALESCE(ZLOCATION,''), COALESCE(ZISO_COUNTRY_CODE,''), %@ "
         "FROM ZCALLRECORD WHERE %@ ORDER BY ZDATE DESC LIMIT %d", svcExpr, where, limit];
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
        long long pk = sqlite3_column_int64(stmt, 0);
        NSString *addr = chReadAddrCol(stmt, 1);
        if (!addr.length) addr = handles[@(pk)] ?: @"";
        double coreDate = sqlite3_column_double(stmt, 2);
        double dur = sqlite3_column_double(stmt, 3);
        int answered = sqlite3_column_int(stmt, 4);
        int originated = sqlite3_column_int(stmt, 5);
        const unsigned char *cName = sqlite3_column_text(stmt, 6);
        const unsigned char *cLoc = sqlite3_column_text(stmt, 7);
        const unsigned char *cCountry = sqlite3_column_text(stmt, 8);
        const unsigned char *cSvc = sqlite3_column_text(stmt, 9);
        double unixTs = coreDate > 0 ? (coreDate + 978307200.0) : 0;
        NSString *timeStr = unixTs > 0 ? [iso stringFromDate:[NSDate dateWithTimeIntervalSince1970:unixTs]] : @"";
        NSString *kind = originated ? @"outgoing" : (answered ? @"incoming" : @"missed");
        NSString *name = cName ? [[NSString stringWithUTF8String:(const char *)cName] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] : @"";
        if (trLooksGenericName(name) || trLooksLikeWeChatId(name)) name = @"";
        if ((!name.length || trLooksLikePhone(name)) && addr.length && trLooksLikePhone(addr)) {
            NSString *resolved = abResolveContactName(addr);
            if (resolved.length) name = resolved;
        } else if (!name.length && addr.length && trLooksLikeWeChatId(addr)) {
            NSString *resolved = wechatResolveContactName(addr);
            if (resolved.length) name = resolved;
        }
        NSString *svc = cSvc ? [NSString stringWithUTF8String:(const char *)cSvc] : @"";
        NSString *appName = trNormalizeApp(svc);
        [items addObject:@{
            @"number": addr,
            @"time": timeStr,
            @"timestamp": @(unixTs),
            @"duration": @((int)dur),
            @"answered": @(answered != 0),
            @"originated": @(originated != 0),
            @"kind": kind,
            @"name": name,
            @"app": appName,
            @"service": svc,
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

static BOOL trLooksGenericName(NSString *s) {
    NSString *t = [s stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (t.length == 0 || t.length > 100) return YES;
    NSString *low = t.lowercaseString;
    if ([low hasPrefix:@"/"] || [low hasPrefix:@"file://"] || [low hasPrefix:@"http://"] || [low hasPrefix:@"https://"]) return YES;
    if ([low hasPrefix:@"com.apple."] || [low hasPrefix:@"com.tencent."] || [low hasPrefix:@"wiki.qaq."]) return YES;
    NSSet *bad = [NSSet setWithArray:@[
        @"audio", @"audio.mixed", @"audio.mixed.m4a", @"mixed", @"merged", @"recording", @"record", @"output",
        @"mic", @"microphone", @"speaker", @"uplink", @"downlink", @"local", @"remote", @"channel1", @"channel2",
        @"m4a", @"aac", @"wav", @"caf", @"mp3", @"iphone", @"ipad", @"trollrecorder", @"trapp", @"wiki.qaq.trapp",
        @"unknown", @"未知", @"未知对方", @"default", @"none", @"null", @"nil", @"true", @"false",
        // App / call-type / direction labels must NEVER be mistaken for a contact name
        @"电话", @"手机", @"通话", @"语音通话", @"视频通话", @"网络电话", @"微信", @"微信语音", @"微信视频",
        @"facetime", @"facetime音频", @"facetime视频", @"phone", @"call", @"mobilephone", @"incallservice",
        @"telephony", @"cellular", @"wechat", @"weixin", @"qq", @"whatsapp", @"telegram", @"dingtalk", @"钉钉", @"飞书",
        @"去电", @"来电", @"呼出", @"呼入", @"已拨", @"已接", @"未接", @"outgoing", @"incoming", @"missed", @"dialed", @"received"
    ]];
    if ([bad containsObject:low]) return YES;
    if ([low hasSuffix:@".m4a"] || [low hasSuffix:@".caf"] || [low hasSuffix:@".wav"] || [low hasSuffix:@".mp3"] || [low hasSuffix:@".aac"] || [low hasSuffix:@".json"] || [low hasSuffix:@".plist"]) return YES;
    // Skip UUID-like strings (8-4-4-4-12 hex)
    if (t.length == 36 && [t rangeOfString:@"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$" options:NSRegularExpressionSearch].location != NSNotFound) return YES;
    return NO;
}

static BOOL trLooksLikePhone(NSString *s) {
    NSString *t = [s stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (t.length < 3 || t.length > 26) return NO;
    if ([t rangeOfString:@"^\\+?[0-9][0-9\\s\\-()]{2,24}$" options:NSRegularExpressionSearch].location == NSNotFound) return NO;
    NSString *d = abDigitsOnly(t);
    if (d.length < 3 || d.length > 16) return NO;
    // Reject 4-digit years (1900-2199) and Unix timestamps (10 or 13 digits starting with 15-19)
    if (d.length == 4 && ([d hasPrefix:@"19"] || [d hasPrefix:@"20"] || [d hasPrefix:@"21"])) return NO;
    if ((d.length == 10 || d.length == 13) && ![t hasPrefix:@"+"] && ![t containsString:@"-"] && ![t containsString:@" "]) {
        unichar c0 = [d characterAtIndex:0], c1 = [d characterAtIndex:1];
        if (c0 == '1' && c1 >= '5' && c1 <= '9') return NO;
    }
    return YES;
}

static NSString *trNormalizeApp(NSString *raw) {
    NSString *low = [raw stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]].lowercaseString;
    if (low.length == 0) return @"";
    if ([low containsString:@"tencent.xin"] || [low containsString:@"wechat"] || [low containsString:@"微信"] || [low containsString:@"weixin"]) return @"微信";
    if ([low containsString:@"facetime"]) return @"FaceTime";
    if ([low containsString:@"mobilephone"] || [low containsString:@"incallservice"] || [low containsString:@"telephony"] ||
        [low containsString:@"cellular"] || [low isEqualToString:@"phone"] || [low isEqualToString:@"call"] || [low containsString:@"电话"]) return @"电话";
    if ([low containsString:@"tencent.mqq"] || [low isEqualToString:@"qq"]) return @"QQ";
    if ([low containsString:@"whatsapp"]) return @"WhatsApp";
    if ([low containsString:@"telegram"]) return @"Telegram";
    if ([low containsString:@"dingtalk"] || [low containsString:@"钉钉"]) return @"钉钉";
    if ([low containsString:@"feishu"] || [low containsString:@"lark"] || [low containsString:@"飞书"]) return @"飞书";
    return @"";
}

static NSString *trNormalizeDir(NSString *keyLow, id val) {
    if ([val isKindOfClass:[NSNumber class]]) {
        int n = [val intValue];
        if ([keyLow containsString:@"outgoing"] || [keyLow containsString:@"originated"]) return n ? @"outgoing" : @"incoming";
        if ([keyLow containsString:@"incoming"]) return n ? @"incoming" : @"outgoing";
        return @"";
    }
    if (![val isKindOfClass:[NSString class]]) return @"";
    NSString *low = [(NSString *)val stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]].lowercaseString;
    if ([low isEqualToString:@"out"] || [low isEqualToString:@"outgoing"] || [low isEqualToString:@"呼出"] || [low isEqualToString:@"去电"] || [low isEqualToString:@"dialed"]) return @"outgoing";
    if ([low isEqualToString:@"in"] || [low isEqualToString:@"incoming"] || [low isEqualToString:@"呼入"] || [low isEqualToString:@"来电"] || [low isEqualToString:@"received"]) return @"incoming";
    if ([keyLow containsString:@"outgoing"] || [keyLow containsString:@"originated"]) {
        if ([low isEqualToString:@"1"] || [low isEqualToString:@"true"] || [low isEqualToString:@"yes"]) return @"outgoing";
        if ([low isEqualToString:@"0"] || [low isEqualToString:@"false"] || [low isEqualToString:@"no"]) return @"incoming";
    }
    return @"";
}

static void trExtractStringWithKey(NSString *k, NSString *sv, NSMutableDictionary<NSString *, NSString *> *out, int *nameScore, int *numScore) {
    if (sv.length == 0 || sv.length > 160) return;
    // Never extract local / SIM / owner / device identity as the remote counterpart!
    if (trIsLocalOrSelfKey(k)) return;
    // App / bundle feature
    if ([k containsString:@"bundle"] || [k containsString:@"app"] || [k containsString:@"provider"] ||
        [k containsString:@"source"] || [k containsString:@"service"] || [k containsString:@"process"] || [k containsString:@"client"]) {
        NSString *ap = trNormalizeApp(sv);
        if (ap.length && !out[@"app"].length) out[@"app"] = ap;
    }
    // WeChat internal ID (wxid_...): record in wxid, NEVER put into name so real display-name lookups keep running
    if (trLooksLikeWeChatId(sv)) {
        if (!out[@"wxid"].length) out[@"wxid"] = sv;
        if (!out[@"app"].length) out[@"app"] = @"微信";
        return;
    }
    // Phone / handle / dialed target feature (covers both incoming and outgoing calls, with priority scoring)
    int nsc = 0;
    if ([k containsString:@"remote"] || [k containsString:@"caller"] || [k containsString:@"callee"] ||
        [k containsString:@"recipient"] || [k containsString:@"receiver"] || [k containsString:@"dialed"] ||
        [k containsString:@"destination"] || [k containsString:@"target"] || [k containsString:@"peer"] ||
        [k containsString:@"participant"] || [k isEqualToString:@"to"]) {
        nsc = 4;
    } else if ([k containsString:@"address"] || [k containsString:@"handle"]) {
        nsc = 2;
    } else if ([k containsString:@"phone"] || [k containsString:@"number"] || [k containsString:@"tel"] || [k containsString:@"mobile"]) {
        nsc = 1;
    }
    if (nsc > 0) {
        if (trLooksLikePhone(sv)) {
            if (nsc > *numScore || !out[@"number"].length) { out[@"number"] = sv; *numScore = nsc; }
        } else if (!trLooksGenericName(sv) && *nameScore < 2 && nsc >= 2) {
            out[@"name"] = sv; *nameScore = 2;
        }
    }
    // Skip app/bundle/provider/service/file/path keys from scoring as a contact name
    if ([k containsString:@"bundle"] || [k containsString:@"appname"] || [k containsString:@"provider"] ||
        [k containsString:@"service"] || [k containsString:@"process"] || [k containsString:@"filename"] ||
        [k containsString:@"filepath"] || [k containsString:@"dirname"]) {
        return;
    }
    // Contact / caller / callee / recipient name feature
    int score = 0;
    if ([k containsString:@"localizedcaller"] || [k containsString:@"callername"] || [k containsString:@"calleename"] ||
        [k containsString:@"recipientname"] || [k containsString:@"receivername"] || [k containsString:@"contactname"] ||
        [k containsString:@"displayname"] || [k containsString:@"remark"] || [k containsString:@"nickname"] ||
        [k containsString:@"peername"] || [k containsString:@"remotename"] || [k containsString:@"participantname"] ||
        [k containsString:@"friendname"] || [k containsString:@"chatname"] || [k containsString:@"conversationname"] ||
        [k containsString:@"sessionname"] || [k containsString:@"wxname"] || [k containsString:@"wechatname"] ||
        [k containsString:@"toname"] || [k containsString:@"targetname"]) {
        score = 4;
    } else if ([k containsString:@"caller"] || [k containsString:@"callee"] || [k containsString:@"recipient"] ||
               [k containsString:@"receiver"] || [k containsString:@"contact"] || [k containsString:@"peer"] ||
               [k containsString:@"remote"] || [k containsString:@"participant"] || [k containsString:@"counterpart"] ||
               [k containsString:@"alias"] || [k containsString:@"who"] || [k containsString:@"friend"] ||
               [k containsString:@"dialed"] || [k containsString:@"destination"] || [k containsString:@"target"] ||
               [k containsString:@"person"] || [k containsString:@"member"] || [k isEqualToString:@"to"]) {
        score = 3;
    } else if ([k isEqualToString:@"name"]) {
        score = 1;
    }
    if (score > 0 && !trLooksGenericName(sv)) {
        if (trLooksLikePhone(sv)) {
            if (score > *numScore || !out[@"number"].length) { out[@"number"] = sv; *numScore = score; }
        } else if (score > *nameScore) {
            out[@"name"] = sv; *nameScore = score;
        }
    }
}

static void trExtractFeaturesWithKey(id obj, NSString *parentKey, int depth, NSMutableDictionary<NSString *, NSString *> *out, int *nameScore, int *numScore) {
    if (!obj || depth > 5) return;
    if (trIsLocalOrSelfKey(parentKey ?: @"")) return;
    if ([obj isKindOfClass:[NSArray class]]) {
        for (id item in (NSArray *)obj) {
            if ([item isKindOfClass:[NSString class]]) {
                NSString *sv = [(NSString *)item stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                if (sv.length > 2 && ([sv hasPrefix:@"{"] || [sv hasPrefix:@"["])) {
                    id parsed = [NSJSONSerialization JSONObjectWithData:[sv dataUsingEncoding:NSUTF8StringEncoding] options:0 error:nil];
                    if (parsed) { trExtractFeaturesWithKey(parsed, parentKey, depth + 1, out, nameScore, numScore); continue; }
                }
                trExtractStringWithKey(parentKey ?: @"", sv, out, nameScore, numScore);
            } else {
                trExtractFeaturesWithKey(item, parentKey, depth + 1, out, nameScore, numScore);
            }
        }
        return;
    }
    if (![obj isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *dict = (NSDictionary *)obj;
    if (trDictIsLocalParticipant(dict)) return;
    for (id rawKey in dict) {
        if (![rawKey isKindOfClass:[NSString class]]) continue;
        NSString *k = [(NSString *)rawKey lowercaseString];
        if (trIsLocalOrSelfKey(k)) continue;
        id v = dict[rawKey];
        if ([v isKindOfClass:[NSDictionary class]] || [v isKindOfClass:[NSArray class]]) {
            trExtractFeaturesWithKey(v, k, depth + 1, out, nameScore, numScore);
            continue;
        }
        if ([k containsString:@"direction"] || [k containsString:@"outgoing"] || [k containsString:@"incoming"] || [k containsString:@"originated"]) {
            if (!out[@"direction"].length) {
                NSString *d = trNormalizeDir(k, v);
                if (d.length) out[@"direction"] = d;
            }
        }
        if (![v isKindOfClass:[NSString class]]) continue;
        NSString *sv = [(NSString *)v stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        if (sv.length == 0 || sv.length > 160) continue;
        if (sv.length > 2 && ([sv hasPrefix:@"{"] || [sv hasPrefix:@"["])) {
            id parsed = [NSJSONSerialization JSONObjectWithData:[sv dataUsingEncoding:NSUTF8StringEncoding] options:0 error:nil];
            if (parsed) { trExtractFeaturesWithKey(parsed, k, depth + 1, out, nameScore, numScore); continue; }
        }
        trExtractStringWithKey(k, sv, out, nameScore, numScore);
    }
}

static void trExtractFeatures(id obj, int depth, NSMutableDictionary<NSString *, NSString *> *out, int *nameScore, int *numScore) {
    trExtractFeaturesWithKey(obj, @"", depth, out, nameScore, numScore);
}

static double trToUnixTs(double raw) {
    if (raw <= 0) return 0;
    if (raw > 1e12 && raw < 5e12) return raw / 1000.0;        // Unix ms
    if (raw > 1.2e9 && raw < 4.5e9) return raw;                // Unix s
    if (raw > 3e8 && raw < 2e9) return raw + 978307200.0;      // Apple CFAbsoluteTime (CoreData)
    return 0;
}

static void trScanSqliteForMeta(NSString *dbPath, NSString *audioPath, NSString *folderId, double startTs,
                                NSMutableDictionary<NSString *, NSString *> *out, int *nameScore, int *numScore) {
    sqlite3 *db = NULL;
    if (sqlite3_open_v2(dbPath.UTF8String, &db, SQLITE_OPEN_READONLY, NULL) != SQLITE_OK) {
        if (db) sqlite3_close(db);
        return;
    }
    NSMutableArray<NSString *> *tables = [NSMutableArray array];
    sqlite3_stmt *tstmt = NULL;
    if (sqlite3_prepare_v2(db, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'", -1, &tstmt, NULL) == SQLITE_OK) {
        while (sqlite3_step(tstmt) == SQLITE_ROW) {
            const unsigned char *tn = sqlite3_column_text(tstmt, 0);
            if (tn) [tables addObject:[NSString stringWithUTF8String:(const char *)tn]];
        }
    }
    if (tstmt) sqlite3_finalize(tstmt);

    NSString *fname = audioPath.lastPathComponent ?: @"";
    BOOL genericFile = ([fname.lowercaseString hasPrefix:@"audio."] || [fname.lowercaseString isEqualToString:@"audio.m4a"]);

    for (NSString *tbl in tables) {
        if ([tbl containsString:@"\""]) continue;
        NSMutableArray<NSString *> *cols = [NSMutableArray array];
        NSMutableArray<NSString *> *locCols = [NSMutableArray array];
        NSMutableArray<NSString *> *tsCols = [NSMutableArray array];
        BOOL hasContactFeature = NO;

        NSString *pragma = [NSString stringWithFormat:@"PRAGMA table_info(\"%@\")", tbl];
        sqlite3_stmt *pstmt = NULL;
        if (sqlite3_prepare_v2(db, pragma.UTF8String, -1, &pstmt, NULL) == SQLITE_OK) {
            while (sqlite3_step(pstmt) == SQLITE_ROW) {
                const unsigned char *cn = sqlite3_column_text(pstmt, 1);
                if (!cn) continue;
                NSString *c = [NSString stringWithUTF8String:(const char *)cn];
                NSString *cl = c.lowercaseString;
                [cols addObject:c];
                if ([cl containsString:@"name"] || [cl containsString:@"caller"] || [cl containsString:@"callee"] ||
                    [cl containsString:@"recipient"] || [cl containsString:@"receiver"] || [cl containsString:@"dialed"] ||
                    [cl containsString:@"contact"] || [cl containsString:@"peer"] || [cl containsString:@"remote"] ||
                    [cl containsString:@"participant"] || [cl containsString:@"phone"] || [cl containsString:@"number"] ||
                    [cl containsString:@"handle"] || [cl containsString:@"address"] || [cl containsString:@"remark"] ||
                    [cl containsString:@"nick"] || [cl containsString:@"title"] || [cl containsString:@"meta"] ||
                    [cl containsString:@"info"] || [cl containsString:@"json"] || [cl containsString:@"extra"]) {
                    hasContactFeature = YES;
                }
                if ([cl containsString:@"path"] || [cl containsString:@"file"] || [cl containsString:@"dir"] ||
                    [cl containsString:@"folder"] || [cl containsString:@"url"] || [cl containsString:@"uuid"] ||
                    [cl containsString:@"ident"] || [cl isEqualToString:@"id"] || [cl containsString:@"record_id"] ||
                    [cl containsString:@"recording_id"] || [cl containsString:@"key"]) {
                    [locCols addObject:c];
                }
                if ([cl containsString:@"date"] || [cl containsString:@"time"] || [cl containsString:@"created"] ||
                    [cl containsString:@"start"] || [cl containsString:@"recorded"] || [cl containsString:@"timestamp"] ||
                    [cl hasSuffix:@"_at"] || [cl isEqualToString:@"ts"]) {
                    [tsCols addObject:c];
                }
            }
        }
        if (pstmt) sqlite3_finalize(pstmt);
        if (!hasContactFeature || cols.count == 0) continue;

        NSMutableDictionary *matchedRow = nil;
        // 1. Try direct locator match (folderId or non-generic filename)
        NSMutableArray<NSString *> *needles = [NSMutableArray array];
        if (folderId.length >= 4 && ![folderId isEqualToString:@"Recordings"]) [needles addObject:folderId];
        if (!genericFile && fname.length >= 4) [needles addObject:fname];
        for (NSString *lc in locCols) {
            if (matchedRow || [lc containsString:@"\""]) break;
            for (NSString *nd in needles) {
                NSString *q = [NSString stringWithFormat:@"SELECT * FROM \"%@\" WHERE CAST(\"%@\" AS TEXT) LIKE ? LIMIT 1", tbl, lc];
                sqlite3_stmt *s = NULL;
                if (sqlite3_prepare_v2(db, q.UTF8String, -1, &s, NULL) == SQLITE_OK) {
                    NSString *pat = [NSString stringWithFormat:@"%%%@%%", nd];
                    sqlite3_bind_text(s, 1, pat.UTF8String, -1, SQLITE_TRANSIENT);
                    if (sqlite3_step(s) == SQLITE_ROW) {
                        matchedRow = [NSMutableDictionary dictionary];
                        int n = sqlite3_column_count(s);
                        for (int i = 0; i < n; i++) {
                            const char *cname = sqlite3_column_name(s, i);
                            if (!cname) continue;
                            NSString *k = [NSString stringWithUTF8String:cname];
                            int tp = sqlite3_column_type(s, i);
                            if (tp == SQLITE_TEXT) {
                                const unsigned char *tv = sqlite3_column_text(s, i);
                                if (tv) matchedRow[k] = [NSString stringWithUTF8String:(const char *)tv];
                            } else if (tp == SQLITE_INTEGER) {
                                matchedRow[k] = @(sqlite3_column_int64(s, i));
                            } else if (tp == SQLITE_FLOAT) {
                                matchedRow[k] = @(sqlite3_column_double(s, i));
                            } else if (tp == SQLITE_BLOB) {
                                const void *b = sqlite3_column_blob(s, i);
                                int bsz = sqlite3_column_bytes(s, i);
                                if (b && bsz > 0 && bsz <= 65536) {
                                    NSData *bd = [NSData dataWithBytes:b length:(NSUInteger)bsz];
                                    id pl = [NSPropertyListSerialization propertyListWithData:bd options:0 format:NULL error:nil];
                                    if (pl) matchedRow[k] = pl;
                                    else {
                                        NSString *bs = [[NSString alloc] initWithData:bd encoding:NSUTF8StringEncoding];
                                        if (bs.length) matchedRow[k] = bs;
                                    }
                                }
                            }
                        }
                    }
                }
                if (s) sqlite3_finalize(s);
                if (matchedRow) break;
            }
        }
        // 2. Fallback: closest timestamp match within 120s
        if (!matchedRow && startTs > 0 && tsCols.count > 0) {
            NSString *tc = tsCols.firstObject;
            if (![tc containsString:@"\""]) {
                NSString *q = [NSString stringWithFormat:@"SELECT * FROM \"%@\" ORDER BY \"%@\" DESC LIMIT 200", tbl, tc];
                sqlite3_stmt *s = NULL;
                double bestDiff = 121.0;
                if (sqlite3_prepare_v2(db, q.UTF8String, -1, &s, NULL) == SQLITE_OK) {
                    int n = sqlite3_column_count(s);
                    while (sqlite3_step(s) == SQLITE_ROW) {
                        double rowDiff = 999999.0;
                        for (int i = 0; i < n; i++) {
                            const char *cname = sqlite3_column_name(s, i);
                            if (!cname) continue;
                            NSString *k = [NSString stringWithUTF8String:cname];
                            if (![tsCols containsObject:k]) continue;
                            double v = sqlite3_column_double(s, i);
                            double u = trToUnixTs(v);
                            if (u > 0) {
                                double df = fabs(u - startTs);
                                if (df < rowDiff) rowDiff = df;
                            }
                        }
                        if (rowDiff < bestDiff) {
                            bestDiff = rowDiff;
                            matchedRow = [NSMutableDictionary dictionary];
                            for (int i = 0; i < n; i++) {
                                const char *cname = sqlite3_column_name(s, i);
                                if (!cname) continue;
                                NSString *k = [NSString stringWithUTF8String:cname];
                                int tp = sqlite3_column_type(s, i);
                                if (tp == SQLITE_TEXT) {
                                    const unsigned char *tv = sqlite3_column_text(s, i);
                                    if (tv) matchedRow[k] = [NSString stringWithUTF8String:(const char *)tv];
                                } else if (tp == SQLITE_INTEGER) {
                                    matchedRow[k] = @(sqlite3_column_int64(s, i));
                                } else if (tp == SQLITE_FLOAT) {
                                    matchedRow[k] = @(sqlite3_column_double(s, i));
                                } else if (tp == SQLITE_BLOB) {
                                    const void *b = sqlite3_column_blob(s, i);
                                    int bsz = sqlite3_column_bytes(s, i);
                                    if (b && bsz > 0 && bsz <= 65536) {
                                        NSData *bd = [NSData dataWithBytes:b length:(NSUInteger)bsz];
                                        id pl = [NSPropertyListSerialization propertyListWithData:bd options:0 format:NULL error:nil];
                                        if (pl) matchedRow[k] = pl;
                                        else {
                                            NSString *bs = [[NSString alloc] initWithData:bd encoding:NSUTF8StringEncoding];
                                            if (bs.length) matchedRow[k] = bs;
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                if (s) sqlite3_finalize(s);
            }
        }
        if (matchedRow) {
            trExtractFeatures(matchedRow, 0, out, nameScore, numScore);
            // Also parse any embedded JSON string columns (e.g. metadata / info / extra)
            for (NSString *k in matchedRow) {
                if (trIsLocalOrSelfKey(k.lowercaseString)) continue;
                id v = matchedRow[k];
                if ([v isKindOfClass:[NSString class]]) {
                    NSString *sv = [(NSString *)v stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                    if (sv.length > 2 && ([sv hasPrefix:@"{"] || [sv hasPrefix:@"["])) {
                        id parsed = [NSJSONSerialization JSONObjectWithData:[sv dataUsingEncoding:NSUTF8StringEncoding] options:0 error:nil];
                        if (parsed) trExtractFeatures(parsed, 0, out, nameScore, numScore);
                    }
                }
            }
            if (out[@"name"].length) { out[@"source"] = [@"sqlite:" stringByAppendingString:dbPath.lastPathComponent]; break; }
        }
    }
    sqlite3_close(db);
}

static int cmdCallrecMeta(NSString *audioPath, double startTs) {
    if (!underTR(audioPath)) { printJSON(@{@"ok": @NO, @"error": @"not a TrollRecorder path"}); return 1; }
    NSMutableDictionary<NSString *, NSString *> *out = [NSMutableDictionary dictionary];
    int nameScore = 0;
    int numScore = 0;
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *dir = audioPath.stringByDeletingLastPathComponent;
    NSString *folderId = dir.lastPathComponent ?: @"";

    // 1. Scan all .json / .plist sidecars inside the recording's folder
    NSArray<NSString *> *entries = [[fm contentsOfDirectoryAtPath:dir error:nil] sortedArrayUsingSelector:@selector(localizedCaseInsensitiveCompare:)] ?: @[];
    for (NSString *fn in entries) {
        if ([fn hasPrefix:@"."]) continue;
        NSString *ext = fn.pathExtension.lowercaseString;
        if (![ext isEqualToString:@"json"] && ![ext isEqualToString:@"plist"]) continue;
        NSString *fp = [dir stringByAppendingPathComponent:fn];
        NSDictionary *attr = [fm attributesOfItemAtPath:fp error:nil];
        if ([attr[NSFileSize] unsignedLongLongValue] > 512 * 1024) continue;
        NSData *data = [NSData dataWithContentsOfFile:fp];
        if (!data) continue;
        id parsed = [ext isEqualToString:@"plist"]
            ? [NSPropertyListSerialization propertyListWithData:data options:0 format:NULL error:nil]
            : [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
        if (parsed) {
            int before = nameScore;
            trExtractFeatures(parsed, 0, out, &nameScore, &numScore);
            if (nameScore > before && !out[@"source"].length) out[@"source"] = [@"sidecar:" stringByAppendingString:fn];
        }
    }

    // 2. Scan TrollRecorder SQLite DBs by table/column feature if contact name is still missing
    if (!out[@"name"].length) {
        NSMutableArray<NSString *> *scanDirs = [NSMutableArray array];
        NSString *cur = dir;
        for (int i = 0; i < 4 && cur.length > 1; i++) {
            cur = cur.stringByDeletingLastPathComponent;
            if (underTR(cur) && ![scanDirs containsObject:cur]) [scanDirs addObject:cur];
        }
        for (NSString *r in trRoots()) {
            if ([fm fileExistsAtPath:r] && ![scanDirs containsObject:r]) [scanDirs addObject:r];
        }
        NSMutableSet<NSString *> *seenDb = [NSMutableSet set];
        for (NSString *sd in scanDirs) {
            if (out[@"name"].length) break;
            NSDirectoryEnumerator *en = [fm enumeratorAtPath:sd];
            NSString *rel;
            while ((rel = [en nextObject])) {
                if (en.level > 2) { [en skipDescendants]; continue; }
                NSString *ext = rel.pathExtension.lowercaseString;
                if (![@[@"sqlite", @"sqlite3", @"db", @"storedata"] containsObject:ext]) continue;
                NSString *dbp = [sd stringByAppendingPathComponent:rel];
                NSString *rp = realPath(dbp) ?: dbp;
                if ([seenDb containsObject:rp]) continue;
                [seenDb addObject:rp];
                trScanSqliteForMeta(dbp, audioPath, folderId, startTs, out, &nameScore, &numScore);
                if (out[@"name"].length) break;
            }
        }
    }

    // 3. Final resolution: WeChat wxid -> WCDB_Contact.sqlite; cellular phone -> AddressBook ONLY (clear leaked SIM/owner labels on stranger numbers!)
    BOOL isWeChat = [out[@"app"] isEqualToString:@"微信"] || out[@"wxid"].length > 0;
    if (out[@"wxid"].length && (!out[@"name"].length || trLooksLikeWeChatId(out[@"name"]))) {
        NSString *wxName = wechatResolveContactName(out[@"wxid"]);
        if (wxName.length) { out[@"name"] = wxName; if (!out[@"source"].length) out[@"source"] = @"wechat_db"; }
    }
    if (!isWeChat && out[@"number"].length && trLooksLikePhone(out[@"number"])) {
        NSString *resolved = abResolveContactName(out[@"number"]);
        if (resolved.length) {
            out[@"name"] = resolved;
        } else {
            // Stranger / hotline number not in AddressBook: never return a leaked SIM/owner label as contact name
            [out removeObjectForKey:@"name"];
        }
    }

    printJSON(@{
        @"ok": @YES,
        @"name": out[@"name"] ?: @"",
        @"number": out[@"number"] ?: @"",
        @"wxid": out[@"wxid"] ?: @"",
        @"app": out[@"app"] ?: @"",
        @"direction": out[@"direction"] ?: @"",
        @"source": out[@"source"] ?: @""
    });
    return 0;
}

static pid_t findAiwPid(void) {
    int n = proc_listallpids(NULL, 0);
    if (n <= 0) return 0;
    int cap = n + 64;
    int *pids = calloc(cap, sizeof(int));
    if (!pids) return 0;
    int got = proc_listallpids(pids, cap * (int)sizeof(int));
    pid_t found = 0;
    for (int i = 0; i < got; i++) {
        if (pids[i] <= 0) continue;
        char path[4096] = {0};
        if (proc_pidpath(pids[i], path, sizeof(path)) > 0) {
            NSString *p = [NSString stringWithUTF8String:path];
            if ([p hasSuffix:@"/AIW.app/AIW"]) {
                found = pids[i];
                break;
            }
        }
    }
    free(pids);
    return found;
}

static NSString *helperFrontBundle(void) {
    void *h = dlopen("/System/Library/PrivateFrameworks/SpringBoardServices.framework/SpringBoardServices", RTLD_LAZY);
    if (!h) return nil;
    typedef CFStringRef (*FrontFn)(void);
    FrontFn fn = (FrontFn)dlsym(h, "SBSCopyFrontmostApplicationDisplayIdentifier");
    if (!fn) return nil;
    CFStringRef cf = fn();
    if (!cf) return nil;
    NSString *s = (__bridge_transfer NSString *)cf;
    return s.length ? s : nil;
}

static BOOL relaunchAiwBackground(NSString *bundleId) {
    BOOL launched = NO;
    @try {
        dlopen("/System/Library/PrivateFrameworks/FrontBoardServices.framework/FrontBoardServices", RTLD_NOW);
        Class cls = NSClassFromString(@"FBSSystemService");
        SEL sharedSel = NSSelectorFromString(@"sharedService");
        SEL openSel = NSSelectorFromString(@"openApplication:options:withResult:");
        if (cls && [cls respondsToSelector:sharedSel]) {
            id svc = ((id (*)(id, SEL))objc_msgSend)(cls, sharedSel);
            if (svc && [svc respondsToSelector:openSel]) {
                NSDictionary *opts = @{@"__ActivateSuspended": @YES, @"__UnlockDevice": @NO};
                ((void (*)(id, SEL, NSString *, NSDictionary *, id))objc_msgSend)(svc, openSel, bundleId, opts, nil);
                launched = YES;
            }
        }
    } @catch (NSException *e) {
        (void)e;
    }
    if (!launched) {
        void *h = dlopen("/System/Library/PrivateFrameworks/SpringBoardServices.framework/SpringBoardServices", RTLD_NOW);
        if (h) {
            typedef int (*SbsLaunchFn)(CFStringRef, uint8_t);
            SbsLaunchFn fn = (SbsLaunchFn)dlsym(h, "SBSLaunchApplicationWithIdentifier");
            if (fn && fn((__bridge CFStringRef)bundleId, 1) == 0) {
                launched = YES;
            }
        }
    }
    return launched;
}

// v4.0.40: jetsam band for a background keep-alive. aiw was cold-launched every minute at night (iOS maintenance
// window = memory pressure): an app held only by a background assertion sits in a low jetsam band and is the first
// thing killed. The watcher (root) lifts aiw - and itself - to the band iOS gives background audio apps, every tick
// (RunningBoard may put it back on its next state change). Foreground aiw is left as RunningBoard sets it.
#define AIW_MEMORYSTATUS_CMD_SET_PRIORITY_PROPERTIES 2
#define AIW_JETSAM_PRIORITY_AUDIO_AND_ACCESSORY 12
typedef struct { int32_t priority; uint64_t user_data; } aiw_memorystatus_priority_properties_t;
extern int memorystatus_control(uint32_t command, int32_t pid, uint32_t flags, void *buffer, size_t buffersize);
static int gBoostErr = 0;
static void boostJetsam(pid_t pid, const char *who) {
    if (pid <= 1) return;
    aiw_memorystatus_priority_properties_t props = { AIW_JETSAM_PRIORITY_AUDIO_AND_ACCESSORY, 0 };
    int r = memorystatus_control(AIW_MEMORYSTATUS_CMD_SET_PRIORITY_PROPERTIES, pid, 0, &props, sizeof(props));
    int e = errno;
    if (r != 0 && gBoostErr != e) {
        gBoostErr = e;
        FILE *fp = fopen("/tmp/aiw-keepalive-note", "a");
        if (fp) { fprintf(fp, "提升 %s 内存优先级失败 errno=%d\n", who, e); fclose(fp); chmod("/tmp/aiw-keepalive-note", 0666); }
    } else if (r == 0) {
        gBoostErr = 0;
    }
}
static void watchNote(NSString *msg) {
    FILE *fp = fopen("/tmp/aiw-keepalive-note", "a");
    if (fp) { fprintf(fp, "%s\n", msg.UTF8String); fclose(fp); chmod("/tmp/aiw-keepalive-note", 0666); }
}


// ---------------------------------------------------------------------------------------------------------------------
// v4.0.58 守护心跳日志 + 定时唤醒. On 2026-12-17 aiw was gone 03:26-06:40 and the watcher logged nothing after 03:25:
// either iOS deep sleep froze it or it was killed, and nothing on the phone could tell which. Three small changes:
//  1. A heartbeat line every 5 min in /tmp/aiw-guard-log (epoch, local time, whether aiw is alive, the app heartbeat's
//     age, battery, the next scheduled wake, the last action), kept under 48 KB (the older half is dropped). A tick that
//     comes much later than planned logs the gap, so 自检 shows "守护停了 N 分钟" instead of silence.
//  2. The 30 s wait follows the wall clock (dispatch_semaphore_wait + dispatch_walltime) instead of sleep(): sleep()
//     counts only awake time, so after a deep sleep it kept waiting; a wall-clock deadline that passed while asleep
//     fires at the first moment the CPU runs again.
//  3. A scheduled wake (IOPMSchedulePowerEvent, type "wake"; powerd takes it from root - the watcher runs as root - or
//     with com.apple.iokit.wakerequest, added to Helper/entitlements.plist) so the phone does not sleep through the
//     night with the watcher frozen: every 12 min, only between 00:00 and 07:00 local time or while aiw is dead / its
//     heartbeat stopped. Battery-aware: none under 20 % on battery, every 30 min under 40 % on battery. A short
//     PreventUserIdleSystemSleep assertion covers a tick that relaunches aiw (released at the next tick, ~30 s), so a
//     relaunch is not cut off by the phone falling asleep again. IOKit is reached with dlsym (the iOS SDK ships no
//     IOPMLib.h). Nothing here can be verified off a real device: every return code goes into the log.
// ---------------------------------------------------------------------------------------------------------------------
static const char *kGuardLogFile = "/tmp/aiw-guard-log";
#define AIW_GUARD_LOG_MAX (96 * 1024)   // v4.0.60: 48 KB kept under a day; the 自检 sums up 24 h
#define AIW_GUARD_HB_EVERY 300
#define AIW_GUARD_WAKE_EVERY 720
#define AIW_GUARD_WAKE_LOWBAT 1800
#define AIW_GUARD_SCHEDULED_WAKE 0   // v4.0.60: off - battery first, nothing may wake the phone just to keep aiw up

static void guardLog(NSString *line) {
    time_t now = time(NULL);
    struct tm tmv;
    localtime_r(&now, &tmv);
    char ts[32];
    strftime(ts, sizeof ts, "%m-%d %H:%M:%S", &tmv);
    struct stat st;
    if (stat(kGuardLogFile, &st) == 0 && st.st_size > AIW_GUARD_LOG_MAX) {
        NSData *d = [NSData dataWithContentsOfFile:@(kGuardLogFile)];
        NSUInteger keep = AIW_GUARD_LOG_MAX / 2;
        if (d.length > keep) {
            NSData *tail = [d subdataWithRange:NSMakeRange(d.length - keep, keep)];
            const char *b = (const char *)tail.bytes;
            NSUInteger off = 0;
            while (off < tail.length && b[off] != '\n') off++;   // start at a whole line
            if (off < tail.length) off++;
            [[tail subdataWithRange:NSMakeRange(off, tail.length - off)] writeToFile:@(kGuardLogFile) atomically:NO];
        }
    }
    FILE *fp = fopen(kGuardLogFile, "a");
    if (fp) { fprintf(fp, "%ld %s %s\n", (long)now, ts, line.UTF8String); fclose(fp); chmod(kGuardLogFile, 0666); }
}

static void *guardIOKit(void) {
    static void *h = NULL;
    if (!h) h = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW);
    return h;
}

/// battery percent (-1 = unknown) and whether it is on external power
static int guardBattery(BOOL *external) {
    *external = NO;
    void *h = guardIOKit();
    if (!h) return -1;
    typedef CFTypeRef (*InfoFn)(void);
    typedef CFArrayRef (*ListFn)(CFTypeRef);
    typedef CFDictionaryRef (*DescFn)(CFTypeRef, CFTypeRef);
    InfoFn info = (InfoFn)dlsym(h, "IOPSCopyPowerSourcesInfo");
    ListFn list = (ListFn)dlsym(h, "IOPSCopyPowerSourcesList");
    DescFn desc = (DescFn)dlsym(h, "IOPSGetPowerSourceDescription");
    if (!info || !list || !desc) return -1;
    CFTypeRef blob = info();
    if (!blob) return -1;
    int pct = -1;
    CFArrayRef srcs = list(blob);
    if (srcs) {
        for (CFIndex i = 0; i < CFArrayGetCount(srcs) && pct < 0; i++) {
            NSDictionary *d = (__bridge NSDictionary *)desc(blob, CFArrayGetValueAtIndex(srcs, i));
            NSNumber *cur = d[@"Current Capacity"], *max = d[@"Max Capacity"];
            if (cur && max.intValue > 0) pct = (int)lround(cur.doubleValue * 100.0 / max.doubleValue);
            if ([d[@"Power Source State"] isEqual:@"AC Power"] || [d[@"Is Charging"] boolValue]) *external = YES;
        }
        CFRelease(srcs);
    }
    CFRelease(blob);
    return pct;
}

static time_t gWakeAt = 0;      // the wake this watcher scheduled (0 = none)
static int gWakeRc = 1;         // last IOPMSchedulePowerEvent result (logged when it changes)
static CFStringRef const kGuardWakeId = CFSTR("com.hackjown.aiworkstation.guard");

static int guardWakeCall(const char *sym, time_t at) {
    void *h = guardIOKit();
    typedef int (*SchedFn)(CFDateRef, CFStringRef, CFStringRef);
    SchedFn fn = h ? (SchedFn)dlsym(h, sym) : NULL;
    if (!fn) return -1;
    CFDateRef date = CFDateCreate(NULL, (CFAbsoluteTime)at - kCFAbsoluteTimeIntervalSince1970);
    int rc = fn(date, kGuardWakeId, CFSTR("wake"));
    CFRelease(date);
    return rc;
}

static void guardCancelWake(void) {
    if (gWakeAt > 0) guardWakeCall("IOPMCancelScheduledPowerEvent", gWakeAt);
    gWakeAt = 0;
}

/// keep one wake scheduled `period` seconds ahead while `want`; cancel it otherwise
static void guardPlanWake(BOOL want, int period, time_t now) {
    if (!want) { guardCancelWake(); return; }
    if (gWakeAt > now + 5) return;            // the next one is already set
    gWakeAt = 0;
    time_t at = now + period;
    int rc = guardWakeCall("IOPMSchedulePowerEvent", at);
    if (rc == 0) gWakeAt = at;
    if (rc != gWakeRc) {
        gWakeRc = rc;
        guardLog(rc == 0 ? [NSString stringWithFormat:@"定时唤醒已可用（每 %d 分钟）", period / 60]
                         : [NSString stringWithFormat:@"预约唤醒失败 rc=0x%x（深睡时守护可能被冻住）", rc]);
    }
}

static uint32_t gAwakeId = 0;
/// a brief PreventUserIdleSystemSleep assertion (released by guardAwakeEnd at the next tick)
static void guardAwakeBegin(NSString *why) {
    if (gAwakeId) return;
    void *h = guardIOKit();
    typedef int (*CreateFn)(CFStringRef, uint32_t, CFStringRef, uint32_t *);
    CreateFn fn = h ? (CreateFn)dlsym(h, "IOPMAssertionCreateWithName") : NULL;
    if (!fn) return;
    uint32_t aid = 0;
    if (fn(CFSTR("PreventUserIdleSystemSleep"), 255, (__bridge CFStringRef)why, &aid) == 0) gAwakeId = aid;
}
static void guardAwakeEnd(void) {
    if (!gAwakeId) return;
    void *h = guardIOKit();
    typedef int (*ReleaseFn)(uint32_t);
    ReleaseFn fn = h ? (ReleaseFn)dlsym(h, "IOPMAssertionRelease") : NULL;
    if (fn) fn(gAwakeId);
    gAwakeId = 0;
}

/// wait `secs` of wall-clock time (a deadline that passed during deep sleep fires as soon as the CPU runs again)
static void guardSleep(int secs) {
    static dispatch_semaphore_t sem;
    if (!sem) sem = dispatch_semaphore_create(0);
    dispatch_semaphore_wait(sem, dispatch_walltime(NULL, (int64_t)secs * NSEC_PER_SEC));
}

static BOOL guardNight(time_t now) {
    struct tm tmv;
    localtime_r(&now, &tmv);
    return tmv.tm_hour < 7;
}

static NSString *gGuardLast = @"启动";

static const char *kWatchPidFile = "/tmp/aiw-keepalive-watch.pid";
static const char *kWatchWantFile = "/tmp/aiw-keepalive-want";
static const char *kWatchHbFile = "/tmp/aiw-keepalive-hb";


// ------------------------------------------------------------------ v4.0.61 touch from root
// The app's own IOHIDEventSystemClient reached aiw's window in the 自检 but not WeChat (12-23, two taps, screen
// unchanged). A root process with event-dispatch is how TrollVNC injects into every app, so the app can hand a whole
// gesture here: touch <senderHex> <norm|pixel> <screenWpt> <screenHpt> <nativeScale> <step>...
// step = d,x,y (finger down) | m,x,y (move) | u,x,y (lift) | w,ms (wait). x / y are screen points. Same event shape
// as UIControl.touch(): a hand event with one finger child, IsDisplayIntegrated 0xB0019, Range|Touch|Identity.
typedef void *(*HIDClientCreate)(CFAllocatorRef);
typedef void *(*HIDDigitizer)(CFAllocatorRef, uint64_t, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t,
                              double, double, double, double, double, uint8_t, uint8_t, uint32_t);
typedef void *(*HIDFinger)(CFAllocatorRef, uint64_t, uint32_t, uint32_t, uint32_t,
                           double, double, double, double, double, uint8_t, uint8_t, uint32_t);
typedef void (*HIDAppend)(void *, void *, uint32_t);
typedef void (*HIDSetInt)(void *, uint32_t, long);
typedef void (*HIDSetFloat)(void *, uint32_t, double);
typedef void (*HIDSetSender)(void *, uint64_t);
typedef void (*HIDDispatch)(void *, void *);

typedef struct {
    HIDClientCreate create;
    HIDDigitizer digitizer;
    HIDFinger finger;
    HIDAppend append;
    HIDSetInt setInt;
    HIDSetFloat setFloat;
    HIDSetSender setSender;
    HIDDispatch dispatch;
} AIWHIDApi;

static BOOL loadHIDApi(AIWHIDApi *api) {
    void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW);
    api->create = (HIDClientCreate)dlsym(iokit ?: RTLD_DEFAULT, "IOHIDEventSystemClientCreate");
    api->digitizer = (HIDDigitizer)dlsym(RTLD_DEFAULT, "IOHIDEventCreateDigitizerEvent");
    api->finger = (HIDFinger)dlsym(RTLD_DEFAULT, "IOHIDEventCreateDigitizerFingerEvent");
    api->append = (HIDAppend)dlsym(RTLD_DEFAULT, "IOHIDEventAppendEvent");
    api->setInt = (HIDSetInt)dlsym(RTLD_DEFAULT, "IOHIDEventSetIntegerValue");
    api->setFloat = (HIDSetFloat)dlsym(RTLD_DEFAULT, "IOHIDEventSetFloatValue");
    api->setSender = (HIDSetSender)dlsym(RTLD_DEFAULT, "IOHIDEventSetSenderID");
    api->dispatch = (HIDDispatch)dlsym(RTLD_DEFAULT, "IOHIDEventSystemClientDispatchEvent");
    return api->create && api->digitizer && api->finger && api->append && api->setInt && api->setFloat && api->setSender && api->dispatch;
}

static int dispatchTouchSteps(void *client, const AIWHIDApi *api, uint64_t sender, BOOL pixel,
                              double sw, double sh, double scale, int nSteps, const char * const *steps) {
    int events = 0;
    for (int i = 0; i < nSteps; i++) {
        const char *st = steps[i];
        if (!st || !st[0]) continue;
        if (st[0] == 'w' || st[0] == 'p') {
            double ms = atof(st + 2);
            if (ms > 0 && ms < 10000) usleep((useconds_t)(ms * 1000));
            continue;
        }
        char ph = st[0];
        if (ph != 'd' && ph != 'm' && ph != 'u') continue;
        double px = 0, py = 0;
        if (sscanf(st + 2, "%lf,%lf", &px, &py) != 2) continue;
        double x = fmin(fmax(px / sw, 0), 1), y = fmin(fmax(py / sh, 0), 1);
        if (pixel) { x = px * scale; y = py * scale; }
        uint8_t touching = ph == 'u' ? 0 : 1;
        uint32_t mask = ph == 'd' ? ((0x1 | 0x2 | 0x20) | 0x4) : ph == 'm' ? 0x4 : ((0x1 | 0x2) | 0x4);
        uint64_t t = mach_absolute_time();
        // v4.0.79: pass (x, y) on parent hand event too so backboardd multi-window hit-testing (WeChat) lands on target
        void *hand = api->digitizer(kCFAllocatorDefault, t, 3, 0, 0, mask, 0, x, y, 0, 0, 0, touching, touching, 0);
        if (!hand) continue;
        api->setInt(hand, 4, 1);
        api->setInt(hand, 0xB0019, 1);
        void *f = api->finger(kCFAllocatorDefault, t, 2, 2, mask, x, y, 0, touching ? 0.5 : 0, 0, touching, touching, 0);
        if (f) {
            api->setInt(f, 4, 1);
            api->setInt(f, 0xB0019, 1);
            api->setFloat(f, 0xB0014, touching ? 5 : 0);
            api->setFloat(f, 0xB0015, touching ? 5 : 0);
            api->setSender(f, sender);
            api->append(hand, f, 0);
            CFRelease(f);
        }
        api->setSender(hand, sender);
        api->dispatch(client, hand);
        CFRelease(hand);
        events++;
    }
    return events;
}

static int cmdTouch(int argc, const char **argv) {
    // argv: aiwhelper touch sender coords w h scale steps...
    if (argc < 8) { printf("{\"ok\":false,\"error\":\"usage\"}\n"); return 2; }
    AIWHIDApi api = {0};
    if (!loadHIDApi(&api)) { printf("{\"ok\":false,\"error\":\"HID symbols missing\"}\n"); return 3; }
    void *client = api.create(kCFAllocatorDefault);
    if (!client) { printf("{\"ok\":false,\"error\":\"IOHIDEventSystemClientCreate failed\"}\n"); return 4; }
    uint64_t sender = strtoull(argv[2], NULL, 16);
    BOOL pixel = strcmp(argv[3], "pixel") == 0;
    double sw = atof(argv[4]), sh = atof(argv[5]), scale = atof(argv[6]);
    if (sw < 1 || sh < 1 || scale <= 0) { CFRelease(client); printf("{\"ok\":false,\"error\":\"bad screen\"}\n"); return 2; }
    int events = dispatchTouchSteps(client, &api, sender, pixel, sw, sh, scale, argc - 7, argv + 7);
    usleep(20000);   // let the HID system take the last event before the client goes away
    CFRelease(client);
    printf("{\"ok\":true,\"events\":%d,\"uid\":%d}\n", events, getuid());
    return 0;
}

// v4.0.69 / v4.0.81: Persistent root touch daemon over Unix domain socket (/tmp/aiw-touch.sock).
// Keeps one warm IOHIDEventSystemClient open so each tap / drag / draw executes in <5 ms without posix_spawn,
// AND monitors system-wide hardware digitizer touches (type=1 Monitor client) so we always know the real boot sender ID.
// Automatically exits after 10 minutes idle (zero battery overhead when screen control is not active).
static const char *kTouchSockPath = "/tmp/aiw-touch.sock";
static const char *kTouchPidPath = "/tmp/aiw-touch-daemon.pid";

typedef void *(*HIDClientCreateWithType)(CFAllocatorRef, int32_t, CFDictionaryRef);
typedef void (*HIDEventCallback)(void *, void *, void *, void *);
typedef void (*HIDRegisterCallback)(void *, HIDEventCallback, void *, void *);
typedef void (*HIDScheduleRunLoop)(void *, CFRunLoopRef, CFStringRef);
typedef uint32_t (*HIDGetType)(void *);
typedef uint64_t (*HIDGetSender)(void *);
typedef CFIndex (*HIDGetInt)(void *, uint32_t);
typedef CFArrayRef (*HIDGetChildren)(void *);

static volatile int gDaemonInjecting = 0;
static volatile uint64_t gDaemonLastInjectMs = 0;
static volatile uint64_t gDaemonRealSender = 0;
static HIDGetType gFnGetType = NULL;
static HIDGetSender gFnGetSender = NULL;
static HIDGetInt gFnGetInt = NULL;
static HIDGetChildren gFnGetChildren = NULL;

static uint64_t daemonNowMs(void) {
    return (uint64_t)([[NSProcessInfo processInfo] systemUptime] * 1000.0);
}

static BOOL isSyntheticTouchSender(uint64_t s) {
    return s == 0 || s == 0x8000000817319372ULL || s == 0x8000000817319371ULL || s == 0x000000010000027FULL;
}

static void daemonTouchMonitorCallback(void *target, void *refcon, void *sender, void *event) {
    (void)target; (void)refcon; (void)sender;
    if (!event || !gFnGetType || !gFnGetSender) return;
    if (__atomic_load_n(&gDaemonInjecting, __ATOMIC_ACQUIRE) != 0) return;
    uint64_t lastMs = __atomic_load_n(&gDaemonLastInjectMs, __ATOMIC_ACQUIRE);
    uint64_t now = daemonNowMs();
    if (now >= lastMs && (now - lastMs) < 250) return;
    if (gFnGetType(event) != 11 /* kIOHIDEventTypeDigitizer */) return;
    if (gFnGetInt) {
        BOOL touched = gFnGetInt(event, 0xB0009 /* kIOHIDEventFieldDigitizerTouch */) != 0;
        if (!touched && gFnGetChildren) {
            CFArrayRef kids = gFnGetChildren(event);
            if (kids) {
                CFIndex cnt = CFArrayGetCount(kids);
                for (CFIndex i = 0; i < cnt; i++) {
                    void *ch = (void *)CFArrayGetValueAtIndex(kids, i);
                    if (ch && gFnGetInt(ch, 0xB0009) != 0) { touched = YES; break; }
                }
            }
        }
        if (!touched) return;
    }
    uint64_t sid = gFnGetSender(event);
    if (!isSyntheticTouchSender(sid)) {
        __atomic_store_n(&gDaemonRealSender, sid, __ATOMIC_RELEASE);
    }
}

static void startDaemonTouchMonitor(void) {
    void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW);
    void *h = iokit ?: RTLD_DEFAULT;
    HIDClientCreateWithType cwt = (HIDClientCreateWithType)dlsym(h, "IOHIDEventSystemClientCreateWithType");
    HIDClientCreate create = (HIDClientCreate)dlsym(h, "IOHIDEventSystemClientCreate");
    HIDRegisterCallback reg = (HIDRegisterCallback)dlsym(h, "IOHIDEventSystemClientRegisterEventCallback");
    HIDScheduleRunLoop sched = (HIDScheduleRunLoop)dlsym(h, "IOHIDEventSystemClientScheduleWithRunLoop");
    gFnGetType = (HIDGetType)dlsym(RTLD_DEFAULT, "IOHIDEventGetType");
    gFnGetSender = (HIDGetSender)dlsym(RTLD_DEFAULT, "IOHIDEventGetSenderID");
    gFnGetInt = (HIDGetInt)dlsym(RTLD_DEFAULT, "IOHIDEventGetIntegerValue");
    gFnGetChildren = (HIDGetChildren)dlsym(RTLD_DEFAULT, "IOHIDEventGetChildren");
    if (!reg || !sched || !gFnGetType || !gFnGetSender) return;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INTERACTIVE, 0), ^{
        void *mon = cwt ? cwt(kCFAllocatorDefault, 1 /* kIOHIDEventSystemClientTypeMonitor */, NULL) : NULL;
        if (!mon && create) mon = create(kCFAllocatorDefault);
        if (!mon) return;
        reg(mon, daemonTouchMonitorCallback, NULL, NULL);
        sched(mon, CFRunLoopGetCurrent(), kCFRunLoopCommonModes);
        CFRunLoopRun();
    });
}

static int cmdTouchDaemon(void) {
    signal(SIGPIPE, SIG_IGN);
    AIWHIDApi api = {0};
    if (!loadHIDApi(&api)) return 3;
    void *client = api.create(kCFAllocatorDefault);
    if (!client) return 4;

    // Replace any older daemon if still around
    NSString *oldStr = [NSString stringWithContentsOfFile:@(kTouchPidPath) encoding:NSUTF8StringEncoding error:nil];
    pid_t oldPid = (pid_t)[oldStr intValue];
    if (oldPid > 1 && oldPid != getpid() && kill(oldPid, 0) == 0) {
        char oname[64] = {0};
        proc_name(oldPid, oname, sizeof(oname));
        if (strstr(oname, "aiwhelper") != NULL) kill(oldPid, SIGTERM);
    }
    unlink(kTouchSockPath);
    int srv = socket(AF_UNIX, SOCK_STREAM, 0);
    if (srv < 0) { CFRelease(client); return 5; }
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strncpy(addr.sun_path, kTouchSockPath, sizeof(addr.sun_path) - 1);
    if (bind(srv, (struct sockaddr *)&addr, sizeof(addr)) != 0 || listen(srv, 8) != 0) {
        close(srv); CFRelease(client); return 6;
    }
    chmod(kTouchSockPath, 0666);
    [[NSString stringWithFormat:@"%d\n", getpid()] writeToFile:@(kTouchPidPath) atomically:YES encoding:NSUTF8StringEncoding error:nil];
    chmod(kTouchPidPath, 0666);
    startDaemonTouchMonitor();

    const int idleLimitMs = 10 * 60 * 1000;
    for (;;) {
        struct pollfd pfd = { .fd = srv, .events = POLLIN, .revents = 0 };
        int pr = poll(&pfd, 1, idleLimitMs);
        if (pr == 0) break;             // 10 min idle -> exit cleanly
        if (pr < 0) { if (errno == EINTR) continue; break; }
        int cfd = accept(srv, NULL, NULL);
        if (cfd < 0) continue;
        struct timeval tv = { .tv_sec = 5, .tv_usec = 0 };
        setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

        NSMutableData *buf = [NSMutableData dataWithCapacity:4096];
        char tmp[4096];
        ssize_t n = 0;
        while ((n = read(cfd, tmp, sizeof(tmp))) > 0) {
            [buf appendBytes:tmp length:(NSUInteger)n];
            if (memchr(tmp, '\n', (size_t)n) != NULL || buf.length > 256 * 1024) break;
        }
        NSString *line = [[NSString alloc] initWithData:buf encoding:NSUTF8StringEncoding];
        line = [line stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        NSArray<NSString *> *parts = line.length ? [line componentsSeparatedByString:@" "] : @[];
        char resp[192];
        if (parts.count >= 6) {
            uint64_t sender = strtoull(parts[0].UTF8String, NULL, 16);
            uint64_t realSid = __atomic_load_n(&gDaemonRealSender, __ATOMIC_ACQUIRE);
            if (realSid != 0 && isSyntheticTouchSender(sender)) {
                sender = realSid;
            }
            BOOL pixel = [parts[1] isEqualToString:@"pixel"];
            double sw = parts[2].doubleValue, sh = parts[3].doubleValue, scale = parts[4].doubleValue;
            if (sw >= 1 && sh >= 1 && scale > 0) {
                int nSteps = (int)parts.count - 5;
                const char **stepPtrs = (const char **)calloc((size_t)nSteps, sizeof(char *));
                for (int i = 0; i < nSteps; i++) stepPtrs[i] = parts[(NSUInteger)(i + 5)].UTF8String;
                __atomic_store_n(&gDaemonInjecting, 1, __ATOMIC_RELEASE);
                int events = dispatchTouchSteps(client, &api, sender, pixel, sw, sh, scale, nSteps, stepPtrs);
                __atomic_store_n(&gDaemonLastInjectMs, daemonNowMs(), __ATOMIC_RELEASE);
                __atomic_store_n(&gDaemonInjecting, 0, __ATOMIC_RELEASE);
                free(stepPtrs);
                realSid = __atomic_load_n(&gDaemonRealSender, __ATOMIC_ACQUIRE);
                snprintf(resp, sizeof(resp),
                         "{\"ok\":true,\"events\":%d,\"daemon\":true,\"uid\":%d,\"used_sender\":\"%llx\",\"real_sender\":\"%llx\"}\n",
                         events, getuid(), (unsigned long long)sender, (unsigned long long)realSid);
            } else {
                snprintf(resp, sizeof(resp), "{\"ok\":false,\"error\":\"bad screen\"}\n");
            }
        } else if (parts.count >= 1 && [parts[0] isEqualToString:@"ping"]) {
            uint64_t realSid = __atomic_load_n(&gDaemonRealSender, __ATOMIC_ACQUIRE);
            snprintf(resp, sizeof(resp), "{\"ok\":true,\"daemon\":true,\"real_sender\":\"%llx\"}\n",
                     (unsigned long long)realSid);
        } else {
            snprintf(resp, sizeof(resp), "{\"ok\":false,\"error\":\"usage\"}\n");
        }
        ssize_t wr = write(cfd, resp, strlen(resp));
        (void)wr;
        close(cfd);
    }
    close(srv);
    unlink(kTouchSockPath);
    unlink(kTouchPidPath);
    CFRelease(client);
    return 0;
}

static int cmdKeepaliveStop(void) {
    unlink(kWatchWantFile);
    NSString *oldStr = [NSString stringWithContentsOfFile:[NSString stringWithUTF8String:kWatchPidFile]
                                                 encoding:NSUTF8StringEncoding error:nil];
    pid_t oldPid = (pid_t)[oldStr intValue];
    if (oldPid > 1 && oldPid != getpid()) {
        kill(oldPid, SIGTERM);
    }
    unlink(kWatchPidFile);
    printJSON(@{@"ok": @YES});
    return 0;
}

// v4.0.29: Lightweight detached watchdog for TrollStore Aiw keep-alive.
// If iOS suspends or Jetsam-kills Aiw while it yielded to a WeChat voice/video call or phone call,
// this helper silently revives Aiw in the background (__ActivateSuspended) once the call UI is gone.
static int cmdKeepaliveWatch(pid_t targetPid, NSString *bundleId) {
    if (![bundleId isEqualToString:@"com.hackjown.aiworkstation"]) {
        printJSON(@{@"ok": @NO, @"error": @"only com.hackjown.aiworkstation allowed"});
        return 1;
    }
    // Single-instance guard. v4.0.45: a live watcher is KEPT (it finds the new aiw by itself via findAiwPid).
    // Before, every relaunched aiw started a fresh watcher that SIGTERMed the old one, so the crash-loop counters and
    // the backoff were reset each time and aiw got relaunched every 60 s forever (field log 12-14 06:25-06:40).
    NSString *oldStr = [NSString stringWithContentsOfFile:[NSString stringWithUTF8String:kWatchPidFile]
                                                 encoding:NSUTF8StringEncoding error:nil];
    pid_t oldPid = (pid_t)[oldStr intValue];
    if (oldPid > 1 && oldPid != getpid() && kill(oldPid, 0) == 0) {
        char oname[64] = {0};
        proc_name(oldPid, oname, sizeof(oname));
        if (strstr(oname, "aiwhelper") != NULL) {
            printJSON(@{@"ok": @YES, @"reused": @(oldPid)});
            return 0;
        }
    }
    [[NSString stringWithFormat:@"%d\n", getpid()] writeToFile:[NSString stringWithUTF8String:kWatchPidFile]
                                                    atomically:YES encoding:NSUTF8StringEncoding error:nil];
    chmod(kWatchPidFile, 0666);

    time_t lastLaunch = 0;
    int backoff = 60;   // v4.0.45: 60 -> 120 -> 300 -> 600 -> 1800 s; back to 60 only after aiw stayed up 10 min
    time_t launches[6] = {0};   // v4.0.40: crash-loop guard - the last relaunch times
    int nLaunch = 0;
    time_t holdUntil = 0;
    boostJetsam(getpid(), "守护");
    guardLog([NSString stringWithFormat:@"守护启动 pid=%d（v4.0.60：心跳每 %d 分钟，不预约唤醒）", getpid(), AIW_GUARD_HB_EVERY / 60]);
    time_t lastTick = time(NULL), lastBeat = 0;
    // v4.0.60: when this watcher itself just came back from a sleep, the phone was asleep and aiw (a plain Timer on the
    // monotonic clock) has not had its first awake minute yet. Its heartbeat file then looks minutes old although
    // nothing is wrong. awakeSince is the first tick after such a gap; aiw is only called frozen after 90 s awake.
    time_t awakeSince = lastTick;
    for (;;) {
        // v4.0.31 power: wake every 30s instead of 5s (6x fewer wakeups/day). v4.0.58: on the wall clock (guardSleep)
        guardSleep(30);
        guardAwakeEnd();
        // Stop automatically if user disabled keep-alive
        if (access(kWatchWantFile, F_OK) != 0) break;

        @autoreleasepool {
            time_t tickAt = time(NULL);
            if (tickAt - lastTick > 45) awakeSince = tickAt;   // planned 30 s: the phone slept in between
            if (tickAt - lastTick > 150) {
                guardLog([NSString stringWithFormat:@"手机睡了 %ld 分钟（守护和 aiw 一起暂停，属正常省电）", (long)((tickAt - lastTick) / 60)]);
            }
            lastTick = tickAt;
            pid_t cur = (targetPid > 1 && kill(targetPid, 0) == 0) ? targetPid : findAiwPid();
            BOOL dead = (cur <= 0);
            BOOL frozen = NO;
            long hbAge = -1;
            if (!dead) {
                targetPid = cur;
                struct stat st;
                if (stat(kWatchHbFile, &st) == 0) {
                    time_t age = time(NULL) - st.st_mtime;
                    hbAge = (long)age;
                    // Heartbeat stale > 180s (3 missed 60s ticks) while not in foreground -> iOS suspended Aiw
                    if (age >= 180 && tickAt - awakeSince >= 90) {
                        NSString *front = helperFrontBundle();
                        if (![front isEqualToString:bundleId]) frozen = YES;
                    }
                }
            }
            // v4.0.58: battery-aware scheduled wake, and the heartbeat line
            BOOL external = NO;
            int bat = guardBattery(&external);
            BOOL lowBat = bat >= 0 && bat < 20 && !external;
            int period = (bat >= 0 && bat < 40 && !external) ? AIW_GUARD_WAKE_LOWBAT : AIW_GUARD_WAKE_EVERY;
            // v4.0.60 battery first (user, 2026-12-23): no scheduled wakes at all. The phone sleeps as it would without
            // aiw; aiw and this watcher resume whenever it wakes for anything else. A wake left by an older build is cancelled.
            (void)lowBat; (void)period;
            guardPlanWake(AIW_GUARD_SCHEDULED_WAKE && !lowBat && (guardNight(tickAt) || dead || frozen), period, tickAt);
            if (tickAt - lastBeat >= AIW_GUARD_HB_EVERY) {
                lastBeat = tickAt;
                char wbuf[16] = "无";
                if (gWakeAt) { struct tm wt; localtime_r(&gWakeAt, &wt); strftime(wbuf, sizeof wbuf, "%H:%M", &wt); }
                // v4.0.60: %@ with an NSString - %s reads the C string as MacRoman, so "无" showed as "Êó†"
                guardLog([NSString stringWithFormat:@"心跳 aiw=%@ App心跳=%@ 电量=%@%@ 下次唤醒=%@ 最近=%@",
                          dead ? @"不在" : [NSString stringWithFormat:@"%d", cur],
                          hbAge < 0 ? @"无" : [NSString stringWithFormat:@"%ld秒前", hbAge],
                          bat < 0 ? @"?" : [NSString stringWithFormat:@"%d%%", bat], external ? @"(充电)" : @"",
                          [NSString stringWithUTF8String:wbuf] ?: @"?", gGuardLast]);
            }
            if (!dead && !frozen) {
                gGuardLast = @"正常";
                // v4.0.45: aiw usually still looks alive at the first 30 s tick after a relaunch and then dies, which
                // used to reset the backoff every time. Only a long, healthy run earns the short interval back.
                if (lastLaunch == 0 || time(NULL) - lastLaunch >= 600) backoff = 60;
                boostJetsam(getpid(), "守护");
                NSString *fb = helperFrontBundle();
                if (![fb isEqualToString:bundleId]) boostJetsam(cur, "aiw");
                continue;
            }
            // Do not relaunch while system phone call screen is active
            NSString *front = helperFrontBundle();
            if ([front isEqualToString:@"com.apple.InCallService"]) { gGuardLast = @"通话中不拉起"; continue; }

            time_t now = time(NULL);
            if (now - lastLaunch < backoff) { gGuardLast = [NSString stringWithFormat:@"等退避 %d 秒", backoff]; continue; }
            if (now < holdUntil) { gGuardLast = @"反复退出，暂停中"; continue; }
            // v4.0.40: 4 relaunches within 10 minutes = aiw dies right after each start (a crash loop or memory):
            // stop for 10 minutes instead of burning battery, and say so in the app's log
            int recent = 0;
            for (int i = 0; i < 6; i++) if (launches[i] && now - launches[i] < 600) recent++;
            if (recent >= 4) {
                holdUntil = now + 600;
                backoff = 1800;
                memset(launches, 0, sizeof(launches));
                watchNote([NSString stringWithFormat:@"10 分钟内已拉起 %d 次仍反复退出，暂停 10 分钟（%@）", recent,
                           dead ? @"进程已不在" : @"心跳停了"]);
                guardLog([NSString stringWithFormat:@"10 分钟内拉起 %d 次仍反复退出，暂停 10 分钟", recent]);
                gGuardLast = @"反复退出，暂停中";
                continue;
            }
            lastLaunch = now;
            launches[nLaunch++ % 6] = now;
            guardAwakeBegin(@"aiw guardian relaunch");   // released at the next tick (~30 s)
            if (relaunchAiwBackground(bundleId)) {
                // Touch heartbeat so we give freshly launched Aiw time to boot and take over
                FILE *fp = fopen(kWatchHbFile, "w");
                if (fp) { fprintf(fp, "%ld\n", (long)now); fclose(fp); chmod(kWatchHbFile, 0666); }
                backoff = backoff < 120 ? 120 : (backoff < 300 ? 300 : (backoff < 600 ? 600 : 1800));
                watchNote([NSString stringWithFormat:@"已在后台拉起 aiw（%@），下次最早 %d 秒后", dead ? @"进程已不在" : @"心跳停了", backoff]);
                guardLog([NSString stringWithFormat:@"已拉起 aiw（%@）", dead ? @"进程已不在" : @"心跳停了"]);
                gGuardLast = @"已拉起 aiw";
            } else {
                guardLog(@"拉起 aiw 失败");
                gGuardLast = @"拉起失败";
            }
        }
    }
    guardAwakeEnd();
    guardCancelWake();
    guardLog(@"守护退出（保活已关闭）");
    unlink(kWatchPidFile);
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
        if ([cmd isEqualToString:@"callrec-meta"] && argc >= 3) {
            double ts = (argc >= 4) ? atof(argv[3]) : 0;
            return cmdCallrecMeta([NSString stringWithUTF8String:argv[2]], ts);
        }
        if ([cmd isEqualToString:@"callrec-contact"] && argc >= 3) {
            NSString *nm = abResolveContactName([NSString stringWithUTF8String:argv[2]]);
            printJSON(@{@"ok": @YES, @"name": nm ?: @""});
            return 0;
        }
        if ([cmd isEqualToString:@"callrec-wechat"] && argc >= 3) {
            NSString *nm = wechatResolveContactName([NSString stringWithUTF8String:argv[2]]);
            printJSON(@{@"ok": @YES, @"name": nm ?: @""});
            return 0;
        }
        if ([cmd isEqualToString:@"keepalive-watch"] && argc >= 4) {
            pid_t pid = (pid_t)atoi(argv[2]);
            return cmdKeepaliveWatch(pid, [NSString stringWithUTF8String:argv[3]]);
        }
        if ([cmd isEqualToString:@"touch"]) {   // v4.0.61
            return cmdTouch(argc, argv);
        }
        if ([cmd isEqualToString:@"touch-daemon"]) {   // v4.0.69
            return cmdTouchDaemon();
        }
        if ([cmd isEqualToString:@"keepalive-stop"]) {
            return cmdKeepaliveStop();
        }
        printJSON(@{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown command: %@", cmd]});
        return 1;
    }
}
