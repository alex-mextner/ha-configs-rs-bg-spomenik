#!/bin/bash
# The scorer as systemd runs it (debian/units/home-lan-score.service): `home-lan score --loop`, ExecStopPost resets the
# track file to 0 whenever the scorer ends for any reason, Restart=always with RestartSec=2. The pid files let a scenario
# stop the supervisor (supervisor.pid) or crash the scorer itself (score.pid).
echo $$ > /run/home-lan/supervisor.pid
while :; do
    /usr/local/sbin/home-lan score --loop &
    echo $! > /run/home-lan/score.pid
    wait $!
    echo 0 > /run/home-lan/track
    sleep 2
done
