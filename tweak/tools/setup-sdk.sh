#!/bin/sh
# Copies Theos' iPhoneOS9.3.sdk into .sdk/ and removes the simulator
# architectures from its .tbd stubs. Without this, current Xcode linkers refuse
# to link armv7 ("building for 'iOS', but linking in dylib built for
# 'iOS-simulator'").
set -e
cd "$(dirname "$0")/.."
SRC="${1:-${THEOS:-$HOME/theos}/sdks/iPhoneOS9.3.sdk}"
DEST=".sdk/iPhoneOS9.3.sdk"
if [ ! -d "$SRC" ]; then
    echo "iPhoneOS9.3.sdk not found at $SRC" >&2
    echo "Get it from https://github.com/theos/sdks and pass its path." >&2
    exit 1
fi
rm -rf "$DEST"
mkdir -p .sdk
cp -R "$SRC" "$DEST"
find "$DEST" -type f -name '*.tbd' -exec sed -i '' -E 's/, i386, x86_64 \]/ ]/g; s/\[ i386, x86_64, /[ /g' {} +
# The 9.3 stubs leave out libSystem's memory routines (on device they come
# from libsystem_platform through symbol resolvers). Clang emits calls to
# them, so declare them in libsystem_c's export list.
TBD="$DEST/usr/lib/system/libsystem_c.tbd"
if ! grep -q ' _memset,' "$TBD"; then
    sed -i '' -E '0,/symbols:( *)\[ /s//symbols:\1[ _bzero, _memcmp, _memcpy, _memmove, _memset, /' "$TBD" 2>/dev/null || true
    if ! grep -q ' _memset,' "$TBD"; then
        perl -0pi -e 's/symbols:(\s*)\[ /symbols:$1\[ _bzero, _memcmp, _memcpy, _memmove, _memset, /' "$TBD"
    fi
fi
# libSystem re-exports libraries that have no stub in this SDK (liblaunch).
# Xcode 27's linker only warns about that; ld-classic, which Xcode 15-26 use
# for armv7, stops with "file not found: /usr/lib/system/liblaunch.dylib".
# Drop every re-export that has no stub.
LIBSYSTEM="$DEST/usr/lib/libSystem.B.tbd"
for lib in $(grep -o '/usr/lib/system/[A-Za-z0-9_.]*\.dylib' "$LIBSYSTEM" | sort -u); do
    if [ ! -e "$DEST${lib%.dylib}.tbd" ]; then
        LIB="$lib" perl -0pi -e 's/\Q$ENV{LIB}\E,\s*//; s/,\s*\Q$ENV{LIB}\E//' "$LIBSYSTEM"
        echo "Removed missing re-export $lib"
    fi
done
echo "Patched SDK ready at $DEST"
