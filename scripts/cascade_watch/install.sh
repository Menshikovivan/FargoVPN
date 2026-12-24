#!/bin/sh
# Install locally without enabling, starting or contacting any remote service.
set -eu
cd "$(dirname "$0")"
test "$(id -u)" -eq 0 || { echo 'Run as root.' >&2; exit 1; }
python=${PYTHON:-/usr/bin/python3}
case "$python" in
    /usr/bin/python3|/usr/bin/python3.[0-9][0-9]) ;;
    *) echo 'Use a system interpreter in /usr/bin.' >&2; exit 1 ;;
esac
"$python" -I -B -c 'import ssl,sys; sys.exit(sys.version_info < (3,11))' ||
    { echo 'Python 3.11+ with TLS is required.' >&2; exit 1; }
test -x /usr/bin/curl && test -s /etc/ssl/certs/ca-certificates.crt ||
    { echo 'Install curl and ca-certificates.' >&2; exit 1; }
name=fargovpn-cascade-watch
lib=/usr/local/lib/$name
conf=/etc/$name
install -d -m 0755 "$lib"
install -d -m 0700 "$conf"
install -m 0644 watch.py "$lib/watch.py"
ln -sfnT "$python" "$lib/python3"
if [ ! -e "$conf/routes.json" ]; then
    install -m 0600 routes.example.json "$conf/routes.json"
fi
if [ ! -e "$conf/bot-token" ]; then
    install -m 0600 /dev/null "$conf/bot-token"
fi
install -m 0644 "$name.service" "$name.timer" /etc/systemd/system/
systemctl daemon-reload
echo 'Installed. Configure both private files, run the dry check, then enable the timer.'
