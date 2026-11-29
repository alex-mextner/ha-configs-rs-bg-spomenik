# Fireplace preparation and other media owners

The phone and AirPlay coordinator may inspect the fireplace preparation identity
without acquiring its resolver lock. Fireplace catalog or preference corruption
continues to block fireplace admission, but does not make an unrelated media
request fail when no fireplace preparation exists.

Cancellation accepts only the captured preparation identity. Once its fence is
durable, it succeeds even if resolver cleanup still holds the launch lock. The
monitor retires that preparation after the resolver unwinds. Cancellation itself
does not stop the active video or change its native repeat state; the next owner
must retain its own admission and exact native cleanup guards. A failed durable
write still fails closed.

The fireplace generation lives in `ha-host-actions/youtube/current-request.json`;
phone casting uses `ha-host-actions/youtube-cast/current-request.json`. Deferred
fireplace cleanup cannot rewrite the phone generation. The shared media intent
journal remains the coordinator's separate authority.
