# Define the controller state machine

Type: grilling
Status: resolved
Blocked by: 01, 02

## Question

How do systemd enablement, unit activity, the Profile control socket, Immich reachability, mount presence, Upload drain state, and failures map to the eight visible Profile states, allowed actions, aggregate icon color, notifications, and recovery transitions without lying during races?

## Answer

Use the durable Profile lifecycle as authority and inspect systemd plus the bounded local `status` response. `disabled` with inactive units is Disabled; enabled units progress through Enabling, Mounted, Offline, Disabling, or Failed; `draining` is Finishing uploads until a blocked or quarantined job makes it Needs attention. Enable and Disable reconcile systemd to the durable lifecycle. Red icon states outrank amber states, which outrank neutral states. A stable per-Profile notification opens Upload controls while attention remains.
