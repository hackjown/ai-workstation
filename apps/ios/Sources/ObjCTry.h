#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

/// Runs `block` inside Objective-C `@try/@catch`, catching any NSException (such as
/// AXRuntime's `_handleNonMainThreadCallback` or KVC errors on private classes) so
/// Swift callers can handle it as an error instead of aborting the process.
BOOL AIWObjCTry(void (^NS_NOESCAPE block)(void), NSString * _Nullable * _Nullable outError);

NS_ASSUME_NONNULL_END
