# Workaround: this platform+core combination fails to put framework
# library headers on the include path when one framework library
# includes another (first Network.h, then WiFi.h from HTTPUpdate).
# Append every framework library's src dir explicitly — the same
# approach the Arduino IDE takes.
Import("env")
import os
import shlex

framework_dir = env.PioPlatform().get_package_dir("framework-arduinoespressif32")
libs_dir = os.path.join(framework_dir, "libraries")
paths = []
if os.path.isdir(libs_dir):
    for name in os.listdir(libs_dir):
        src = os.path.join(libs_dir, name, "src")
        if os.path.isdir(src):
            paths.append(src)

# Make the ESP-IDF component headers visible to IntelliSense, which does not
# expand the framework's @flags/includes response file.
sdk_dir = env.PioPlatform().get_package_dir("framework-arduinoespressif32-esp32-libs")
include_flags = os.path.join(sdk_dir, "flags", "includes")
with open(include_flags, encoding="utf-8") as includes:
    args = shlex.split(includes.read())
sdk_include_dir = os.path.join(sdk_dir, "include")
for index, arg in enumerate(args[:-1]):
    if arg in ("-iwithprefix", "-iwithprefixbefore"):
        path = os.path.normpath(os.path.join(sdk_include_dir, args[index + 1]))
        if os.path.isdir(path) and path not in paths:
            paths.append(path)

env.Append(CPPPATH=paths)
