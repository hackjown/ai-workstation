#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

/// Runs `block` inside Objective-C `@try/@catch`, catching any NSException (such as
/// AXRuntime's `_handleNonMainThreadCallback` or KVC errors on private classes) so
/// Swift callers can handle it as an error instead of aborting the process.
BOOL AIWObjCTry(void (^NS_NOESCAPE block)(void), NSString * _Nullable * _Nullable outError);

/// Spawns a bundled TrollStore root helper (e.g. AIW.app/aiwhelper) with root persona
/// override via `posix_spawn`, capturing stdout/stderr with a timeout.
int AIWSpawnHelper(NSString *helperPath,
                   NSArray<NSString *> *args,
                   int timeoutSeconds,
                   NSString * _Nullable * _Nullable outStdout,
                   NSString * _Nullable * _Nullable outStderr);

/// Spawns a bundled TrollStore root helper detached (does not wait; stdout/stderr redirected to /dev/null).
/// Returns spawned child pid (>0) on success, or <=0 on error.
int AIWSpawnHelperDetached(NSString *helperPath,
                           NSArray<NSString *> *args);

/// v4.0.31: Acquires a native iOS background assertion (BKSProcessAssertion / RBSAssertion,
/// PreventSuspend + AllowIdleSleep) using TrollStore's unlimitedassertions entitlement so Aiw
/// stays alive in the background with ZERO silent audio playback and ZERO location updates.
BOOL AIWAcquireNativeBackgroundAssertion(NSString * _Nullable * _Nullable outMode,
                                         NSString * _Nullable * _Nullable outError);

/// Releases any active native background assertion.
void AIWReleaseNativeBackgroundAssertion(void);

/// Returns YES if a native background assertion is currently held and still valid.
BOOL AIWNativeBackgroundAssertionValid(void);

/// Registers a callback invoked on the main queue if runningboardd invalidates the native assertion.
void AIWSetNativeAssertionInvalidationHandler(void (^ _Nullable handler)(NSString *reason));

/// Updates a file's mtime in-place using utimes() (creating it once if missing), avoiding temp files and fsync.
BOOL AIWTouchFileMtime(NSString *path);

NS_ASSUME_NONNULL_END

/// v4.0.49: where the malloc heap is: each zone's bytes in use, a size histogram of the default zone's live blocks and
/// the first printable bytes of a few of the biggest ones, as one line for the self-check. Locks the zone while it walks
/// (no allocation inside); takes tens of ms on a few hundred MB.
NSString *AIWHeapReport(void);
