// Ollie agent shim for Chrome for Testing on macOS.
//
// Chrome 156 for Testing cannot start when its own Info.plist has
// LSUIElement=true: base::PathService then resolves DIR_ASSETS to a path that
// does not contain icudtl.dat, and the process exits before any window exists.
// Instead of modifying the app bundle, Ollie injects this small dylib with
// DYLD_INSERT_LIBRARIES. It turns the browser process into an accessory app at
// runtime (no Dock icon, no menu bar) and makes activation calls no-ops, so
// launching or focusing Chrome cannot pull the user out of their frontmost app.
//
// The shim is inert in helper processes: only the main Chrome bundle applies
// the policy, so renderer and GPU helpers do not initialize AppKit.

#import <AppKit/AppKit.h>
#import <CoreFoundation/CoreFoundation.h>
#import <objc/runtime.h>
#import <unistd.h>

static BOOL (*g_original_set_policy)(id, SEL, NSApplicationActivationPolicy) = NULL;

static BOOL ollie_set_policy(id self, SEL _cmd, NSApplicationActivationPolicy policy) {
    (void)policy;
    if (g_original_set_policy) {
        return g_original_set_policy(self, _cmd, NSApplicationActivationPolicyAccessory);
    }
    return NO;
}

static void ollie_noop_activate(id self, SEL _cmd, BOOL flag) {
    (void)self; (void)_cmd; (void)flag;
}

static void ollie_noop_activate0(id self, SEL _cmd) {
    (void)self; (void)_cmd;
}

static BOOL ollie_is_main_chrome(void) {
    CFBundleRef bundle = CFBundleGetMainBundle();
    if (!bundle) return NO;
    CFStringRef identifier = CFBundleGetIdentifier(bundle);
    if (!identifier) return NO;
    return CFStringCompare(identifier,
                           CFSTR("com.google.chrome.for.testing"),
                           kCFCompareCaseInsensitive) == kCFCompareEqualTo;
}

static void ollie_install_swizzles(Class app_class) {
    Method set_policy = class_getInstanceMethod(app_class, @selector(setActivationPolicy:));
    if (set_policy && g_original_set_policy == NULL) {
        g_original_set_policy = (BOOL (*)(id, SEL, NSApplicationActivationPolicy))
            method_getImplementation(set_policy);
        method_setImplementation(set_policy, (IMP)ollie_set_policy);
    }

    Method activate = class_getInstanceMethod(app_class, @selector(activateIgnoringOtherApps:));
    if (activate) method_setImplementation(activate, (IMP)ollie_noop_activate);
    Method activate0 = class_getInstanceMethod(app_class, @selector(activate));
    if (activate0) method_setImplementation(activate0, (IMP)ollie_noop_activate0);
}

static void ollie_force_accessory(void) {
    NSApplication *app = [NSApplication sharedApplication];
    if (!app) return;
    if (g_original_set_policy) {
        g_original_set_policy(app, @selector(setActivationPolicy:),
                              NSApplicationActivationPolicyAccessory);
    } else {
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
    }
}

// Chrome constrains its own window to the visible desktop and ignores an
// offscreen --window-position, and chromedriver cannot minimize an accessory
// app. Hide the NSWindow directly from inside the browser process: transparent,
// mouse-transparent, and moved far offscreen. The window stays ordered in, so
// the page remains "visible" to Chrome and keeps rendering and decoding.
static void ollie_hide_windows(void) {
    NSApplication *app = [NSApplication sharedApplication];
    if (!app) return;
    for (NSWindow *window in [app windows]) {
        @try {
            if (![window isVisible]) continue;
            [window setAlphaValue:0.0];
            [window setIgnoresMouseEvents:YES];
            NSRect frame = [window frame];
            if (frame.origin.x > -10000.0 || frame.origin.y > -10000.0) {
                [window setFrameOrigin:NSMakePoint(-20000.0, -20000.0)];
            }
        } @catch (NSException *exception) {
            (void)exception;
        }
    }
}

static dispatch_source_t g_hide_timer = NULL;

static void ollie_start_hide_timer(void) {
    if (g_hide_timer) return;
    g_hide_timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0,
                                          dispatch_get_main_queue());
    if (!g_hide_timer) return;
    dispatch_source_set_timer(g_hide_timer, DISPATCH_TIME_NOW,
                              200ull * NSEC_PER_MSEC, 50ull * NSEC_PER_MSEC);
    dispatch_source_set_event_handler(g_hide_timer, ^{
        ollie_force_accessory();
        ollie_hide_windows();
    });
    dispatch_resume(g_hide_timer);
}

__attribute__((constructor)) static void ollie_agent_init(void) {
    if (!ollie_is_main_chrome()) return;
    @autoreleasepool {
        // Install the swizzles as early as possible, before Chrome has a
        // chance to call -activate. In practice NSApplication is already
        // registered because AppKit is linked, but fall back to the main
        // queue if the class is not visible yet.
        Class app_class = objc_getClass("NSApplication");
        if (app_class) {
            ollie_install_swizzles(app_class);
        } else {
            dispatch_async(dispatch_get_main_queue(), ^{
                Class late = objc_getClass("NSApplication");
                if (late) ollie_install_swizzles(late);
            });
        }

        // Re-assert the accessory policy and keep the window invisible for the
        // lifetime of the browser process. Chrome sets its own policy during
        // startup, and the setter swizzle forces it back.
        dispatch_async(dispatch_get_main_queue(), ^{
            ollie_force_accessory();
            ollie_start_hide_timer();
        });
    }
}
