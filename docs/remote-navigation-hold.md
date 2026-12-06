# Held arrow navigation

The Odroid infrared receiver accelerates ordinary Up, Down, Left and Right navigation after a verified repeat of the same physical press. The initial press and distinct rapid taps keep the existing single-step route. Speaker-mode arrows, volume, climate, OK and the EKF learning receiver keep their existing behavior.

The repeat frequency follows `min(20, 9 + 5 * log1p(max(0, held_seconds - 0.2) / 0.35))` steps per second. It starts near the physical infrared cadence, reaches approximately 15 steps per second after one second, 18 after two seconds and a maximum of 20 after about three seconds. The device transport may impose a lower effective rate.

Each repeat awaits the existing guarded `script.remote_nav` service. There is at most one accelerator command in flight. Slow dispatch skips missed time slots; it never accumulates a batch to replay later. Cancelling a queued accelerator call removes only that script run.

Infrared does not send a release event. The accelerator therefore expires 230 milliseconds after the last verified physical capture, measured using the kernel's monotonic timestamp. A new key, target, receiver selection, disabling or unloading cancels it. Expired or delayed captures cannot start a repeat burst. A new physical press starts acceleration again from the initial rate.

Focused checks live in `tests/ekf_appliances/test_navigation_hold.py`, `test_navigation_hold_runtime.py`, `test_remote_control_boundary.py` and `test_native_ir.py`. They exercise timing, backpressure, real Home Assistant queue cancellation, target changes and eager-task reentrancy without transmitting appliance commands.
