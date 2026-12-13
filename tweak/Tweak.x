/*
 * ClassicTube: points the stock iOS 3.1-6 YouTube app (com.apple.youtube)
 * at a ClassicTube server, which answers the retired GData v2 API with
 * data from today's YouTube.
 *
 * Built manual-retain-release, without blocks, GCD or @autoreleasepool,
 * so the same binary loads on iOS 3.1 through 6.
 */

#import <Foundation/Foundation.h>
#import <CoreFoundation/CoreFoundation.h>
#import <objc/runtime.h>
#include <substrate.h>

#define CT_PREFS_PATH @"/var/mobile/Library/Preferences/com.classictube.prefs.plist"
#define CT_PREFS_CHANGED "com.classictube.prefs/changed"
#define CT_FRAMEWORK_DOMAIN CFSTR("com.apple.youtubeframework")

static BOOL ctEnabled = NO;
static NSString *ctHost = nil;  /* "192.168.1.20:8080" */
static NSString *ctBase = nil;  /* "http://192.168.1.20:8080" */

/* Turn whatever was typed into "host[:port]". */
static NSString *CTNormalizeServer(NSString *value) {
    if (![value isKindOfClass:[NSString class]]) return nil;
    NSString *s = [value stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    NSRange scheme = [s rangeOfString:@"://"];
    if (scheme.location != NSNotFound) s = [s substringFromIndex:scheme.location + scheme.length];
    NSRange slash = [s rangeOfString:@"/"];
    if (slash.location != NSNotFound) s = [s substringToIndex:slash.location];
    return [s length] ? s : nil;
}

static void CTLoadPrefs(void) {
    NSAutoreleasePool *pool = [[NSAutoreleasePool alloc] init];
    NSDictionary *prefs = [NSDictionary dictionaryWithContentsOfFile:CT_PREFS_PATH];
    id enabled = [prefs objectForKey:@"Enabled"];
    NSString *host = CTNormalizeServer([prefs objectForKey:@"Server"]);

    [ctHost release];
    [ctBase release];
    ctHost = [host copy];
    ctBase = host ? [[NSString alloc] initWithFormat:@"http://%@", host] : nil;
    ctEnabled = (enabled == nil || [enabled boolValue]) && host != nil;
    NSLog(@"ClassicTube: %@", ctEnabled ? ctBase : @"off (no server set)");
    [pool drain];
}

static void CTPrefsChanged(CFNotificationCenterRef center, void *observer, CFStringRef name,
                           const void *object, CFDictionaryRef userInfo) {
    /* The framework caches the service host after its first request, so a
       new server takes effect the next time the app starts. */
    CTLoadPrefs();
}

/* ---- the framework's own override hooks ------------------------------------------
 * YouTube.framework reads these keys from the com.apple.youtubeframework
 * preferences domain: ServiceHost replaces gdata.youtube.com in every API
 * URL, SuggestionsURL replaces suggestqueries.google.com. */

static CFPropertyListRef (*orig_CFPreferencesCopyAppValue)(CFStringRef key, CFStringRef applicationID);

static CFPropertyListRef ct_CFPreferencesCopyAppValue(CFStringRef key, CFStringRef applicationID) {
    if (ctEnabled && key != NULL && applicationID != NULL
        && CFGetTypeID(applicationID) == CFStringGetTypeID()
        && CFEqual(applicationID, CT_FRAMEWORK_DOMAIN)) {
        if (CFEqual(key, CFSTR("ServiceHost"))) {
            return CFRetain((CFStringRef)ctHost);
        }
        if (CFEqual(key, CFSTR("SuggestionsURL"))) {
            return (CFStringRef)[[NSString alloc] initWithFormat:@"%@/complete/search?hl=en&ds=yt&json=t&q=", ctBase];
        }
        if (CFEqual(key, CFSTR("CategoriesURL"))) {
            return (CFStringRef)[[NSString alloc] initWithFormat:@"%@/schemas/2007/categories.cat", ctBase];
        }
    }
    return orig_CFPreferencesCopyAppValue(key, applicationID);
}

/* ---- hard-coded URLs ---------------------------------------------------------------
 * Sign-in (ClientLogin) and device registration go to www.google.com over
 * HTTPS, which these iOS versions can no longer reach. Send them, and any
 * other absolute gdata/suggestqueries URL, to the server. */

static NSString *CTRewrite(NSString *url) {
    if (!ctEnabled || ![url isKindOfClass:[NSString class]]) return url;
    static NSString *prefixes[] = {
        @"https://www.google.com/youtube/", @"/youtube/",
        @"http://www.google.com/youtube/", @"/youtube/",
        @"https://www.google.com/accounts/", @"/accounts/",
        @"https://gdata.youtube.com/", @"/",
        @"http://gdata.youtube.com/", @"/",
        @"http://suggestqueries.google.com/complete/", @"/complete/",
    };
    unsigned i;
    for (i = 0; i < sizeof(prefixes) / sizeof(prefixes[0]); i += 2) {
        if ([url hasPrefix:prefixes[i]]) {
            return [NSString stringWithFormat:@"%@%@%@", ctBase, prefixes[i + 1],
                                              [url substringFromIndex:[prefixes[i] length]]];
        }
    }
    return url;
}

%hook NSURL

+ (id)URLWithString:(NSString *)URLString {
    return %orig(CTRewrite(URLString));
}

+ (id)URLWithString:(NSString *)URLString relativeToURL:(NSURL *)baseURL {
    return %orig(CTRewrite(URLString), baseURL);
}

- (id)initWithString:(NSString *)URLString {
    return %orig(CTRewrite(URLString));
}

- (id)initWithString:(NSString *)URLString relativeToURL:(NSURL *)baseURL {
    return %orig(CTRewrite(URLString), baseURL);
}

%end

/* ---- device authentication ------------------------------------------------------------
 * From iOS 4 on, the app registers the device with Google using a per-device
 * certificate (applelogin1/applelogin2) and holds every request until that
 * succeeds. The server cannot check those certificates, and emulated or
 * activation-bypassed devices have none, so report a token straight away. */

static void CTSetIntIvar(id object, const char *name, int value) {
    Ivar ivar = class_getInstanceVariable(object_getClass(object), name);
    if (ivar == NULL) return;
    const char *type = ivar_getTypeEncoding(ivar);
    if (type == NULL || (type[0] != 'i' && type[0] != 'I')) return;
    *(int *)((char *)object + ivar_getOffset(ivar)) = value;
}

%group DeviceAuth

%hook YTDeviceAuthenticator

- (id)token {
    return ctEnabled ? @"ClassicTube" : %orig;
}

- (void)authenticate {
    if (!ctEnabled) %orig;
}

- (BOOL)isAuthenticating {
    return ctEnabled ? NO : %orig;
}

- (BOOL)canAuthenticate {
    return ctEnabled ? YES : %orig;
}

%end

%hook YTAuthenticator

- (void)addAuthenticationHeadersToRequest:(id)request accountAuthRequired:(BOOL)accountAuthRequired {
    if (ctEnabled) {
        /* 3 is "device authenticated": deferred requests are released as soon
           as the account part (if needed) is ready. */
        CTSetIntIvar(self, "_deviceAuthState", 3);
    }
    %orig;
}

%end

%end

%ctor {
    NSAutoreleasePool *pool = [[NSAutoreleasePool alloc] init];
    CTLoadPrefs();
    CFNotificationCenterAddObserver(CFNotificationCenterGetDarwinNotifyCenter(), NULL, CTPrefsChanged,
                                    CFSTR(CT_PREFS_CHANGED), NULL,
                                    CFNotificationSuspensionBehaviorDeliverImmediately);
    MSHookFunction((void *)CFPreferencesCopyAppValue, (void *)ct_CFPreferencesCopyAppValue,
                   (void **)&orig_CFPreferencesCopyAppValue);
    %init;
    if (objc_getClass("YTDeviceAuthenticator") != nil && objc_getClass("YTAuthenticator") != nil) {
        %init(DeviceAuth);
    }
    [pool drain];
}
