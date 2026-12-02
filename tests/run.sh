#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
python3 -m unittest -v test_server test_relay
python3 ../bin/lavish-share --help >/dev/null
