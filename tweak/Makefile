# ClassicTube tweak for the stock YouTube app, iOS 3.1-5.1.1, armv7 devices.
#
# Modern Xcode links armv7 only against an SDK whose .tbd stubs do not list
# simulator architectures; tools/setup-sdk.sh makes such a copy in .sdk/.

TARGET := iphone:clang:9.3:4.3
ARCHS := armv7
SYSROOT := $(CURDIR)/.sdk/iPhoneOS9.3.sdk
ISYSROOT := $(SYSROOT)
INSTALL_TARGET_PROCESSES = YouTube
THEOS_PLATFORM_DEB_COMPRESSION_TYPE = gzip
_THEOS_PLATFORM_DPKG_DEB = dm.pl

include $(THEOS)/makefiles/common.mk

# The 9.3 SDK's module.map files are rejected by current clang; build without modules.
MODULESFLAGS :=

TWEAK_NAME = ClassicTube
ClassicTube_FILES = Tweak.x
# ARM, not Thumb: Xcode's current linker leaves the Thumb bit off code pointers
# (init functions, hook replacements), so iOS would run Thumb code in ARM mode and crash.
ClassicTube_CFLAGS = -fno-objc-arc -Wno-deprecated-declarations -mno-thumb
ClassicTube_FRAMEWORKS = Foundation CoreFoundation

include $(THEOS_MAKE_PATH)/tweak.mk

before-all::
	@test -d "$(SYSROOT)" || { echo "Run tools/setup-sdk.sh first (makes $(SYSROOT))"; exit 1; }
