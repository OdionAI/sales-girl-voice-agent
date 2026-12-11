# Wema overlay release

`wema-main` is the separate Wema pre-RVC voice worker. Its voice, DeepFilter,
pVAD, speaker-shadow mounts and runtime environment must be retained.
The normal Lagos workflow deploys a different Compose worker.

After promoting reviewed changes through dev, staging and main, manually run
`Deploy Wema voice overlay` from main with `verify_only=false`. The workflow
archives that exact revision, builds on the current Wema image, and patches the
two entrypoint branches to attach the existing two-phase PasskeyFlow and tool
progress hooks. Unknown entrypoints fail before stopping a container.

The release waits for Wema calls to finish, preserves the entire container
configuration, replaces the main-module and inactivity-module binds and image, and retains the
previous container for rollback. Failed health checks restore it automatically.
The private previous-container snapshot contains environment credentials and
stays mode 600 in the server release directory; do not download or commit it.

Passkey requests and proofs use `attentive.fido2.v1`, targeted to the sole caller.
A spoken confirmation only starts the device ceremony. The connector executes
only after the matching caller supplies a proof, under the same session and
operation. The model cannot provide device credential fields. Closing the call
invalidates pending approval. A short acknowledgement starts the tool stage;
one delayed update covers slow tools and stops before the Face ID wait.

The Wema inactivity watcher reads the bridge's real tool, connector and device
approval state, as well as the session's thinking state. Those waits reset its
quiet clock, preventing a check-in or hangup while the caller waits for work.
Slow work gets one progress sentence after 15 seconds. Actual caller inactivity
gets at least 30 seconds before a check-in and 30 more before closure. The model
is told that the application owns the working messages, so it should continue
with the result or required confirmation instead of echoing an acknowledgment.
Number collection, input noise processing and speaker gating are preserved.
