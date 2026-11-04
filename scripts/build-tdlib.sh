#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
build_dir="$project_dir/.build-tdlib"
revision="4c6377aa7386c39217878a9a56d581922ad37ca4"

for dependency in curl cmake tar c++ gperf; do
    command -v "$dependency" >/dev/null || { echo "Missing build dependency: $dependency" >&2; exit 1; }
done
mkdir -p "$build_dir/source" "$project_dir/native/lib"
if [[ ! -f "$build_dir/source/CMakeLists.txt" ]]; then
    curl --fail --location --proto '=https' \
        "https://codeload.github.com/tdlib/td/tar.gz/$revision" -o "$build_dir/source.tar.gz"
    tar -xzf "$build_dir/source.tar.gz" -C "$build_dir/source" --strip-components=1
fi
cmake -S "$build_dir/source" -B "$build_dir/build" -DCMAKE_BUILD_TYPE=Release
cmake --build "$build_dir/build" --target tdjson -j "${JOBS:-2}"
cp -L "$build_dir/build"/libtdjson.so* "$project_dir/native/lib/"
cp "$build_dir/source/LICENSE_1_0.txt" "$project_dir/native/LICENSE_1_0.txt"
printf '%s\n' "$revision" > "$project_dir/native/TDLIB_REVISION"
echo "TDLib is available in $project_dir/native/lib"
