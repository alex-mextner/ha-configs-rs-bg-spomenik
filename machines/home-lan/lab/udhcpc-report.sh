#!/bin/sh
# busybox udhcpc -s script: do not configure the interface, print what the server granted (one line per event).
case "$1" in
  bound|renew) echo "bound ip=$ip server=$serverid router=$router dns=$dns lease=$lease hostname=$hostname at=$(date +%s.%N)" ;;
  nak) echo "nak" ;;
esac
