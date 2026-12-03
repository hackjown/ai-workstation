#import "ObjCTry.h"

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
