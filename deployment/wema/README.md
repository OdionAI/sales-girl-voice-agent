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
Slow work gets one progress sentence after 10 seconds. Actual caller inactivity
gets at least 10 seconds before a check-in and 30 more before closure. The model
is told that the application owns the working messages, so it should continue
with the result or required confirmation instead of echoing an acknowledgment.
Number collection, input noise processing and speaker gating are preserved.

For the Wema development demo only, select `dev_transaction_demo=true` in the manual
workflow, or deploy with `--transaction-demo on` (`--airtime-demo` remains an alias).
The release validates that the approved Wema sandbox executor is enabled. After
a matching device proof for a prepared operation, airtime, data and transfers
complete locally with their corresponding success sentence. No financial write
is submitted in this mode, and previous bank journals are preserved. Cancelled,
expired or unmatched approval cannot complete a demo operation. The bank currently
exposes Airtime and Transfer ceremonies; the data demo explicitly reuses Airtime.
This does not implement a production data executor or enable real transfers.
Code and the workflow default off. Disable with `--transaction-demo off` before
production. `WEMA_DEV_AIRTIME_DEMO` is retained as a compatibility setting.

The initial acknowledgment plays concurrently with preparation instead of
delaying the HTTP request. The approval-setup request also gets a progress
update after 10 seconds, and logs its HTTP duration. Once the native sheet is
open, the model waits for the application outcome rather than speaking a stale
approval instruction over the device response.

Caller context is taken from the job, job-room, room and participant metadata,
with customer binding preserved. The SDK's targeted session-context phone fills
a missing phone; it cannot change the server-bound customer. Operator customer,
phone, alternate-line and account defaults are no longer used by this Wema path.
A per-call read-only balance preload runs alongside the greeting. All owned
accounts and balances update the agent's prompt; the preferred source is the
SDK-selected owned NGN account, or the highest available NGN balance when no
eligible account was supplied. Foreign-currency accounts remain
available as context but are not eligible for NGN purchases or transfers. Stale
or unowned profile accounts are discarded. Tool execution still checks ownership
and funds. Nothing is cached between customers.
Preparation automatically supplies the preferred NGN account when the model
omits a source account, preserving any explicit selection. This prevents the
connector's all-currency numeric-balance default from selecting a foreign account.

Wema has a scripted opening, avoiding first-turn LLM generation. Completed audio
is cached in the container under a key containing text, business, agent, voice,
owner, language, seed and runtime voice options. Repeat calls reuse that audio.
Interrupted synthesis is never cached, corrupted cache falls back to synthesis,
and the text is added to chat once so the model does not introduce itself again.
The first call for a voice still synthesizes it. This improves the worker/audio
portion of startup; SDK API bootstrap latency is measured separately.
