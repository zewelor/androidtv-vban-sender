# Development

## Build and artifacts

`sh tools/build.sh` compiles Java to DEX and packages signed APKs using a pinned
SDK 36 image, with minimum/target API 31. Tests have no external network access;
the first run may require downloading the Docker image.

`vban.apk` is the normal build. `vban-dev.apk` enables debugging and `run-as`.
Both share package `app.vbansender` and the signing key, so they replace one another.
Select OFF before switching variants.

The local test signing key is generated in `build/signing/proof.p12`.
Keep it for updates to your own installation; it is not a production release key.
Each fresh CI job generates a different signing key. Its APKs are test artifacts,
stored as `vban-test-build`. Pushes and manual builds on `main` additionally produce
`vban-release-build/vban-release.apk` with the retained release key. Version tags
(`v*`) also produce this signed artifact and publish it as a GitHub Release after
verification succeeds. Pull requests and other branches do not receive release
secrets. The developer APK stays test-signed.
Changing from a test signature to the release signature requires one reinstall and
reauthorization. Later release builds preserve app data when installed as updates.
Increase `versionCode` and `versionName` in the manifest for each published version.
The app generates its ADB key in private app storage, independently of desktop ADB.
CI uploads only APK/JAR, checksums, and synthetic test results. Device diagnostics,
ADB keys, and signing keys remain outside published artifacts.

### Release signing

Generate one private PKCS12 keystore with alias `release`, a strong password, and
at least 25 years of certificate validity. Keep the keystore and password in a
private backup outside this repository. Never regenerate the key for later releases.
Set repository Actions secrets `RELEASE_KEYSTORE_BASE64` (base64 of the keystore)
and `RELEASE_KEYSTORE_PASSWORD` (its password). The workflow reconstructs them in
a temporary directory and removes it after signing; neither file is uploaded.
The release certificate is identified by its public SHA-256 fingerprint in CI logs.

To sign locally after a successful build:

```sh
sh tools/sign-release.sh /private/path/release.p12 /private/path/password.txt
```

This produces `build/vban-release.apk` and its checksum. Actions artifacts expire
after seven days; GitHub Release assets remain available independently.

### Publishing a release

Update `versionCode` and `versionName` in `app/AndroidManifest.xml`, commit and push
to `main`, and wait for Verify to pass. Then push a tag matching `versionName`
with a `v` prefix, for example:

```sh
git tag -a v0.15 -m 'VBAN Sender v0.15'
git push origin v0.15
```

The tag build rejects a mismatched version, runs the full build and synthetic test
suite, and signs the normal APK using the retained release key. A separate job
checks its SHA-256 and publishes `vban-release.apk` and `vban-release.apk.sha256`
with generated release notes. Test APKs, developer APKs, signing keys, and device
diagnostics are not release assets. Releases do not add an app updater.

## Runtime

The app starts `AudioEngine` as shell UID through authorized ADB on `127.0.0.1:5555`.
AudioRecord/REMOTE_SUBMIX → PCM S16LE, 48 kHz stereo → VBAN/UDP.
ADB carries control commands only. No root, receiver-side service, wake lock,
watchdog, or recording of captured content is required.

A local foreground observer allows capture after one second of stable recognition
of any foreground package except Netflix (`com.netflix.ninja`), Argosy
(`com.nendo.argosy`) and the default Home.
On each ON, the observer starts a filtered Android `logcat` reader and polls
`dumpsys` every 500 ms, or every two seconds in Argosy. Event standby starts
when a fresh package-change event agrees with `dumpsys`. In Netflix, Argosy,
Home or sleep, the observer then groups package and screen changes into one
`dumpsys` check per burst. If a fresh event from that burst still disagrees with
`dumpsys`, the observer checks once more after 500 ms. Activities within the
same package leave standby in place. A check once a minute detects missed
changes. A missed change or reader exit restores polling until the next ON.
An allowed foreground package is still checked every 500 ms, including during
the one-second stability interval.
The observer wakes the controller when capture can start, and the controller
checks the run and Stop markers every 500 ms in standby.
At engine startup, `cmd package resolve-activity --components --user current` resolves
`ACTION_MAIN` + `CATEGORY_HOME` with a two-second timeout. Invalid responses are fatal;
OFF → ON refreshes the resolved package after a launcher change.
Sleeping state and unknown or stale observations also prevent capture.
Detection can occur after a player creates AudioTrack, so seamless app transitions
are not guaranteed.

The app serializes ON/OFF requests. The shell engine owns the capture lock;
a per-run marker fences delayed starts after OFF. Atomic status includes run, UID,
PID, state, and error; this live status does not force a physical storage sync.
Before enabling a new run, a shell helper acquires the shared capture lock and
clears an earlier emergency Stop. It fails without touching Stop if another capture
owner holds the lock. Once the helper finishes, a new emergency Stop is retained
and prevents delayed startup.
The audio loop checks run/stop files at most once per 500 ms, which can add up to
500 ms to OFF marker detection; an observed cancellation is final for that run.
Startup validates the run marker immediately.
OFF confirms own-process exit and restores the saved surround
setting. One monotonic 30-second budget covers Stop's ADB commands and polling;
each command is limited by the remaining budget. Timeout preserves cleanup state. Boot and reopening the UI also reconcile interrupted cleanup.
Unexpected failures remain visible without a restart loop.

Before starting, the service checks for an IPv4 route to the saved receiver using
`ConnectivityManager`. It listens for default-network/link-property changes with
`ACCESS_NETWORK_STATE`; it does not require Internet validation. Missing routes and
UDP network-unreachable/down errors enter `WAITING_NETWORK` after confirmed cleanup.
Retries wait 10, 20, 40, 80, 160, then 300 seconds. Each retry reads current
network state, so polling can recover even without a callback. A route-change event
wakes a waiting retry after a 250 ms quiet period that coalesces route-change bursts.
A successful health check after at least 30 seconds
of uninterrupted healthy operation resets backoff; startup alone does not reset it.
Any failed health check interrupts that window.
OFF cancels retries and still requires normal cleanup. Cleanup failures block retries.
The UI and notification show seconds remaining until the scheduled retry, refreshed
once per second while waiting. The deadline uses the same uptime clock as the Handler
timer, so reopening the screen does not restart the countdown. Other errors,
including ADB authorization, capture permission and stale heartbeats, remain fatal.

The engine publishes terminal `NETWORK_UNAVAILABLE` separately from `ERROR`.
UDP errors use `NoRouteToHostException` or Android errno `ENETUNREACH`, `EHOSTUNREACH`,
`ENETDOWN`. Android 12 NIO can discard errno in native `IOUtil`/`Net`; for that path
only, plain UDP I/O/socket/connect exceptions without a cause are compared with the
exact platform `Os.strerror` messages for those three codes. No substring matching
or generic I/O retry is used. See Android 12 [IOUtil.c](https://android.googlesource.com/platform/libcore/+/refs/heads/android12-release/ojluni/src/main/native/IOUtil.c)
and [Net.c](https://android.googlesource.com/platform/libcore/+/refs/heads/android12-release/ojluni/src/main/native/Net.c).

One routing loop supports finite probes and continuous operation. Packet pacing
follows the source clock within a bounded 1024-frame read. Late packets retain
their original deadlines and can catch up within that read (at most 21.3 ms of
audio), instead of adding waits that accumulate unread source audio. There is no
application queue. The capture buffer is twice the platform minimum, with
a minimum of one read block. Normal operation skips diagnostic sample statistics.
Temporary UDP port-unreachable notifications discard packets without stopping capture;
unexpected socket and capture failures remain visible. Lost audio is not replayed.
A foreground-detection timeout releases capture and retries; a fresh non-excluded app
observation must become stable before capture resumes. Permission errors remain fatal.
If the `dumpsys` process itself fails to exit within two seconds, it is forcibly
terminated and the detector reports a fatal error instead of waiting indefinitely.
`AudioRecord.ERROR_DEAD_OBJECT` releases and recreates the recorder after a cancellable
one-second delay, with at most three retries when failures recur within ten seconds.
Persistent recorder failures and other capture errors remain fatal. See the
[AudioRecord API](https://developer.android.com/reference/android/media/AudioRecord#ERROR_DEAD_OBJECT).
The service checks engine status every 15 seconds on the Start/Stop worker and
when the app is reopened and the default network changes. Checks report unexpected
failures without restarting a failed engine; network loss uses the retry policy above.
A v2 engine heartbeat at least 45 seconds old is reported as an error even if its
process is still alive. Silence and IDLE do not count as failures. A successful
check clears a temporary status-read error. Legacy snapshots have no heartbeat age.
Startup and adoption of an existing owned engine also run the health check before
reporting ON. The daily screen uses gray OFF, amber STARTING/WAITING/STOPPING,
green ready ON, and red ERROR/RETRY OFF. Technical exceptions stay in Settings and
logs; the main screen gives the recovery action. STARTING and WAITING can be
cancelled; STOPPING waits for cleanup, with retry available if cleanup fails.

The foreground service requests `START_STICKY` while saved ON or cleanup obligations
remain. After ordinary process death Android may recreate its owner with a null
Intent; reconciliation reads persisted requests, validates and adopts a healthy
existing engine, and does not start audio after confirmed OFF. Incomplete cleanup
retains its explicit recovery gate. A clean OFF stops the service. This does not
override a user's Android Force Stop. See the [Service lifecycle](https://developer.android.com/reference/android/app/Service#START_STICKY).
Fatal start/engine/cleanup failures retain a durable manual-recovery reason, so
owner recreation cannot silently launch a new engine after such a failure. A
validated healthy owned engine can still be adopted. Explicit OFF and confirmed
OFF cleanup clear the gate. Gate writes are tied to the last accepted OFF request;
an obsolete operation cannot re-block a newer OFF/ON request.
The UI saves the requested choice; controller callbacks publish progress and errors.
OFF acceptance atomically saves a unique pending token before service dispatch.
Intents only wake reconciliation of the latest persisted choice. Successful Stop
acknowledges only its captured token; newer OFF obligations survive. An incomplete
Stop retains ownership and requires a fresh explicit OFF to retry in the same controller.
Legacy incomplete cleanup is reconciled conservatively before explicit OFF/ON retry. Service shutdown requires current confirmed cleanup and an
accepted `stopSelfResult`, rather than an earlier OFF callback.
Every delivered OFF leaves a cleanup obligation before the next ON, including
during health checks and service replacement. Complete backend jobs share one
process-wide worker; closing a controller preserves pending cleanup, and destroyed
services stop publishing progress and errors.
The backend persists incomplete cleanup before touching the engine. Replacement
backends cannot adopt it until OFF has restored audio settings and cleared ownership.

## Diagnostics and tests

`tests/service-e2e.py` executes the service, controller, and toggle dispatch with
controlled Android lifecycle adapters. It covers delayed commands, failed cleanup
visibility, stale OFF callbacks, and rejected shutdown.
`tests/main-activity-retry-check.py` checks that failed OFF cleanup can be retried
directly, including when the receiver configuration is unavailable.
It also covers OFF → ON during a health check and service replacement during
Start or pending OFF cleanup. Reports are under
`build/e2e/service/`; the adapters do not establish Android lifecycle behavior.
`tests/backend-e2e.py` runs the actual backend with scripted transport failures and
settings readback, covering persisted cleanup and restoration. Its report is under
`build/e2e/backend/`.

Use your exact ADB device address and existing receiver configuration:

```sh
python3 tools/device.py --device "$BOX" inspect
python3 tools/device.py --device "$BOX" capture \
  --destination "$RECEIVER_IP" --port 6980 --stream vban-audio --seconds 30
python3 tools/device.py --device "$BOX" stop
adb -s "$BOX" shell am start -n app.vbansender/app.vbansender.app.ProofActivity --ei proof_seconds 10
```

`capture-probe.py` and `pilot-probe.py` measure local UDP packets/levels using
`--listen-ip`; they do not play audio. `device.py tone` sends a quiet test tone;
`app-aware` runs a finite routing probe. Do not run probes while the APK is ON.
`boot-probe.py --reboot` reboots the specified device; `--cold-power-cycle`
only observes a physical power cycle performed after READY. Use `--help` for options.
Device reports stay in `build/device/`; review them before sharing.

### Finite timing measurements

Use `tools/measure-wire.py` on the existing receiver to observe packet timing
without binding its UDP port or changing audio routing:

```sh
python3 tools/measure-wire.py --ssh-host "$RECEIVER_SSH" \
  --ssh-config "$SSH_CONFIG" --sender-ip "$BOX_IP" --seconds 60 \
  --output build/device/wire.json
```

This requires receiver-side `tcpdump`, Ethernet/IPv4 without options, and one
48 kHz stereo S16LE stream. Only its 70-byte protocol headers are captured;
the saved JSON contains timing, sequence gaps, and capture-drop counters.
No sequence gaps do not prove that Android capture lost no samples.

With the APK OFF and the expected app playing, `tools/measure-engine.py` runs
the exact supplied measurement JAR for a finite duration. It validates the device
copy, saves/restores the audio setting, removes its own marker and JAR, and checks
its own STOPPED state and process exit. Before remote mutations it writes a durable
local recovery report. Cleanup steps retain errors independently and permit one
retry per invocation for idempotent work. Restoration requires a fenced startup
and absence of capture engines; unrelated engines are never killed. Keep each
report in a new directory:

```sh
python3 tools/measure-engine.py --device "$BOX" --jar build/vban-engine.jar \
  --receiver-ip "$RECEIVER_IP" --app com.amazon.amazonvideo.livingroom \
  --seconds 60 --output build/device/prime-timing
```

If cleanup was interrupted, reconnect the same device and resume only cleanup:

```sh
python3 tools/measure-engine.py --device "$BOX" \
  --cleanup-report build/device/prime-timing/report.json
```

`CLEANUP_PENDING` retains unfinished steps, original settings, and primary/cleanup
errors. A resumed report never launches capture. Success requires verified cleanup.

The report distinguishes observed nonzero PCM from a silent capture session.
Receiver packet delivery and a successful timing measurement do not establish
audible quality. Repeat the same workload for both candidate and baseline.

For an owned, manually started shell engine, append `--measure-seconds 60` to
its normal five arguments. It self-terminates at that deadline, obeys the same
run marker, foreground policy and capture lock, and emits numeric capture
statistics to stdout at most once per second plus a final summary. They include
the actual capture-buffer size, maximum gap between read attempts, maximum read
duration, and the startup status callback duration. Keep stdout outside Git.
The APK's normal launch does not enable PCM amplitude sampling or stdout statistics.
Normal engine status now includes bounded v2 counters (`frames_read`, `sent`,
`dropped`) and monotonic observation/last-read/last-successful-send times. Counters
span the entire engine run. State changes publish immediately; unchanged-state
snapshots publish at most once per second from the existing loop, including IDLE.
The reader accepts legacy status without metrics; v2 is limited to 1024 bytes.
A successfully checked snapshot is cached every 15 seconds and shown in developer
tools. Empty reads, silence and IDLE are neutral. Counters do not confirm receiver
reception; no alarm, restart, or route change is inferred from absent data.
Select OFF before a diagnostic engine and restore the original audio setting
afterwards; never run two capture engines at once.

The full build checks protocol golden samples, real UDP, a synthetic TCP ADB peer,
pacing, routing, boot observation, and controller races. Reproducible reports are
in `build/e2e/`. These tests do not replace device playback and listening checks.

## Third-party code

The project is licensed under [Apache-2.0](../LICENSE).
`ShellContext.java` adapts the small `FakeContext` wrapper from
[scrcpy v3.3.4](https://github.com/Genymobile/scrcpy/tree/fb6381f5b9bb96f3fa823d899f4c32de2ec84ab3)
(Apache-2.0; `third-party-scrcpy-LICENSE`). The client uses
[vendored AdbLib and documented fixes](../vendor/adblib/README.md) (BSD-3-Clause).
This includes its Java ADB transport and authentication implementation, with four
local transport fixes. Original notices remain in the repository, APKs, and JAR.
