# Synthesize the implementation handoff

Type: grilling
Status: implemented
Blocked by: 04, 05, 06

## Question

What is the smallest ordered implementation and Reference-system acceptance plan that realizes the approved settings application without a second supervisor, duplicated state, hidden data loss, or support claims beyond the proven platform?

## Answer

The implementation reuses the existing Profile process, Upload queue, control socket, GTK application, systemd template, and Secret Service schema. One new durable lifecycle drives service draining and controller reconciliation; one local controller module maps it to actions and visible states; Gio exports the status item and fixed native menu; XDG autostart launches the held application. Reference acceptance must prove icon activation/menu behavior, Add with the folder picker, state transitions, background drain and notification recovery, exact permanent removal, session restart, and adaptive themes before extending support beyond the Reference system.
