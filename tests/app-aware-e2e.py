#!/usr/bin/env python3
"""Production foreground observer/controller, subprocess failures, and real synthetic UDP."""
import json
import os
import pathlib
import queue
import signal
import socket
import struct
import subprocess
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
OUTPUT = pathlib.Path(os.environ.get("APP_AWARE_OUTPUT", ROOT / "build" / "e2e" / "routing"))
CLASSES = os.environ.get("APP_AWARE_CLASSES",
                         str(ROOT / "build/classes") + ":" + str(ROOT / "build/test-classes"))
JAVA = ["java", "-cp", CLASSES,
        "app.vbansender.AppAwareHarness"]
YOUTUBE = "org.smarttube.stable"
PRIME = "com.amazon.amazonvideo.livingroom"
WHOLPHIN = "com.github.damontecres.wholphin"
NETFLIX = "com.netflix.ninja"
ARGOSY = "com.nendo.argosy"
HOME = "com.example.home"


def dump(package):
    return f"mResumedActivity: ActivityRecord{{fixture u0 {package}/.MainActivity t1}}\n"


class Trial:
    def __init__(self, name, initial, seconds=15, continuous=False, marker=True, home=HOME,
                 events=False):
        self.directory = OUTPUT / name
        self.directory.mkdir(parents=True, exist_ok=True)
        self.foreground = self.directory / "foreground.txt"
        self.stop = self.directory / "stop"
        self.marker = self.directory / "enabled-run"
        if self.stop.exists():
            self.stop.unlink()
        if self.marker.exists():
            self.marker.unlink()
        if continuous and marker:
            self.marker.touch()
        self.foreground.write_text(initial)
        self.capture_fault = self.directory / "capture.txt"
        self.capture_fault.write_text("OK")
        self.dump_count = self.directory / "dump-count"
        self.dump_count.write_text("")
        self.logcat_pid = self.directory / "logcat-pid"
        self.logcat_pid.unlink(missing_ok=True)
        self.event_pipe = self.directory / "logcat-events"
        self.event_pipe.unlink(missing_ok=True)
        self.event_fd = None
        if events:
            os.mkfifo(self.event_pipe)
            self.event_fd = os.open(self.event_pipe, os.O_RDWR | os.O_NONBLOCK)
        self.receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.receiver.bind(("127.0.0.1", 0))
        self.receiver.settimeout(.02)
        self.events = []
        self.packets = 0
        self.lines = queue.Queue()
        self.stderr_path = self.directory / "stderr.log"
        self.stderr = self.stderr_path.open("w")
        env = dict(os.environ, VBAN_SENDER_TEST_FOREGROUND=str(self.foreground),
                   VBAN_SENDER_TEST_HOME=home,
                   VBAN_SENDER_TEST_CAPTURE=str(self.capture_fault),
                   PATH=str(OUTPUT / "bin") + os.pathsep + os.environ["PATH"])
        command = [str(self.receiver.getsockname()[1]), "continuous", str(self.marker),
                   str(self.stop)] if continuous else [str(self.receiver.getsockname()[1]),
                                                        str(seconds), str(self.stop)]
        self.process = subprocess.Popen(JAVA + command, env=env, stdout=subprocess.PIPE,
                                        stderr=self.stderr, text=True)
        self.reader = threading.Thread(target=self.read_lines)
        self.reader.start()

    def read_lines(self):
        for line in self.process.stdout:
            self.lines.put((time.monotonic(), line.strip()))

    def pump(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                data, _ = self.receiver.recvfrom(2048)
                assert data[:4] == b"VBAN" and len(data) == 32
                assert struct.unpack_from("<I", data, 24)[0] == self.packets, "lost/reordered loopback packet"
                self.packets += 1
            except socket.timeout:
                pass
            while not self.lines.empty():
                at, line = self.lines.get_nowait()
                self.events.append({"time": at, "event": line})

    def change(self, contents):
        temporary = self.foreground.with_suffix(".tmp")
        temporary.write_text(contents)
        temporary.replace(self.foreground)
        return time.monotonic()

    def log_event(self, message, epoch=None):
        at = time.time() if epoch is None else epoch
        os.write(self.event_fd, f"{at:.6f}  497  653 I {message}\n".encode())

    def resume_event(self, package, activity=".MainActivity", epoch=None):
        self.log_event(f"wm_set_resumed_activity: [0,{package}/{activity},resumeTopActivity]", epoch)

    def polls(self):
        return len(self.dump_count.read_text())

    def wait(self, prefix, after=0, timeout=3):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.pump(.03)
            for event in self.events:
                if event["time"] >= after and event["event"].startswith(prefix):
                    return event["time"]
        raise AssertionError(f"missing event {prefix}: {self.events}; {self.stderr_path.read_text()}")

    def quiet(self, seconds=.3):
        before = self.packets
        self.pump(seconds)
        assert self.packets == before, "audio sent while capture should be disabled"

    def finish(self, expected=0):
        self.process.wait(timeout=4)
        self.reader.join(timeout=1)
        self.pump(.05)
        assert self.process.returncode == expected, self.stderr_path.read_text()
        self.quiet(.1)
        report = {"exit": self.process.returncode, "packets": self.packets, "events": self.events}
        (self.directory / "events.json").write_text(json.dumps(report, indent=2) + "\n")
        return report

    def close(self):
        if self.event_fd is not None:
            os.close(self.event_fd)
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        self.reader.join(timeout=1)
        self.process.stdout.close()
        self.stderr.close()
        self.receiver.close()


def transitions():
    trial = Trial("transitions", dump(NETFLIX), seconds=20)
    try:
        trial.wait("FOREGROUND " + NETFLIX)
        trial.quiet()
        changed = trial.change(dump("com.example.newplayer"))
        trial.wait("SESSION_STARTED", changed)
        trial.pump(.15)
        assert trial.packets > 0
        changed = trial.change(dump(NETFLIX))
        released = trial.wait("SESSION_RELEASED", changed)
        assert released - changed < 1, "Netflix stop reaction too slow on synthetic fixture"
        trial.quiet()
        changed = trial.change(dump(WHOLPHIN))
        trial.wait("SESSION_STARTED", changed)
        before = trial.packets
        trial.pump(.15)
        assert trial.packets > before, "Wholphin must send audio after stable recognition"
        argosy_polls = trial.directory / "argosy-polls"
        argosy_polls.unlink(missing_ok=True)
        changed = trial.change(dump(ARGOSY))
        trial.wait("SESSION_RELEASED", changed)
        trial.quiet(1.3)
        assert argosy_polls.read_text() == "x", "repeated foreground queries while Argosy was idle"
        changed = trial.change(dump(PRIME))
        trial.wait("SESSION_STARTED", changed)
        changed = trial.change(dump(PRIME) + dump(NETFLIX))
        trial.wait("SESSION_RELEASED", changed)
        trial.quiet()
        # A Netflix process remaining in the background does not disable foreground YouTube.
        changed = trial.change("background process com.netflix.ninja\n" + dump(YOUTUBE))
        trial.wait("SESSION_STARTED", changed)
        changed = trial.change(dump(HOME))
        trial.wait("SESSION_RELEASED", changed)
        trial.quiet(1.3)
        changed = trial.change(dump("com.example.newplayer"))
        trial.wait("SESSION_STARTED", changed)
        changed = trial.change("mResumedActivity: null\n")
        trial.wait("SESSION_RELEASED", changed)
        trial.quiet()
        # Stop during a pending restart must cancel it, even when another allowed app appears.
        trial.change(dump(PRIME))
        trial.pump(.35)
        stopped = time.monotonic()
        trial.stop.touch()
        trial.change(dump(YOUTUBE))
        report = trial.finish()
        assert not any(e["event"] == "SESSION_STARTED" and e["time"] > stopped
                       for e in trial.events), "capture restarted after manual Stop"
        return report
    finally:
        trial.close()


def event_standby():
    trial = Trial("event-standby", dump(ARGOSY), continuous=True, events=True)
    try:
        trial.wait("FOREGROUND " + ARGOSY)
        # A buffered entry and a new activity in the same package cannot qualify the reader.
        trial.resume_event(YOUTUBE, epoch=time.time() - 10)
        trial.resume_event(ARGOSY, ".Emulator")
        changed = trial.change(dump(YOUTUBE))
        trial.wait("SESSION_STARTED", changed, timeout=4)
        assert not any(e["event"] == "FOREGROUND_MODE events" for e in trial.events)
        trial.change(dump(NETFLIX))
        trial.resume_event(NETFLIX)
        trial.wait("SESSION_RELEASED", changed)
        trial.wait("FOREGROUND_MODE events", changed)

        polls = trial.polls()
        trial.change(dump(ARGOSY))
        trial.resume_event(ARGOSY)
        trial.resume_event(ARGOSY, ".Emulator")
        trial.wait("FOREGROUND " + ARGOSY, changed)
        assert trial.polls() == polls + 1, "the burst should produce one foreground query"
        polls += 1
        trial.resume_event(YOUTUBE, epoch=time.time() - 10)
        trial.resume_event(ARGOSY, ".ArgosyActivity")
        trial.resume_event(ARGOSY, ".Emulator")
        trial.quiet(2.2)
        assert trial.polls() == polls, "an old entry or a same-package activity woke standby"

        trial.resume_event(YOUTUBE, epoch=time.time() - 5)
        trial.pump(.25)
        assert trial.polls() == polls, "an old resume woke standby"
        timestamp = time.time()
        changed = time.monotonic()
        trial.resume_event(YOUTUBE, epoch=timestamp)
        trial.resume_event(YOUTUBE, epoch=timestamp)
        until = time.monotonic() + 1
        while trial.polls() == polls and time.monotonic() < until:
            trial.pump(.03)
        assert trial.polls() == polls + 1, "the fresh event should trigger a query"
        # ActivityManager can emit the wake before dumpsys reports the new foreground.
        trial.change(dump(YOUTUBE))
        resumed = trial.wait("SESSION_STARTED", changed, timeout=2.5)
        observed = next(e["time"] for e in trial.events if e["time"] >= changed
                        and e["event"].startswith("FOREGROUND " + YOUTUBE))
        assert resumed - observed >= .95, "capture skipped the stability interval"

        changed = trial.change(dump(HOME))
        trial.resume_event(HOME)
        trial.wait("SESSION_RELEASED", changed)
        trial.change(dump(HOME) + "mSleeping=true\n")
        trial.log_event("screen_toggled: 0")
        trial.wait("FOREGROUND unknown", changed)
        awake = trial.change(dump(HOME))
        trial.log_event("screen_toggled: 1")
        trial.wait("FOREGROUND " + HOME, awake, timeout=2)
        trial.quiet(.15)
        stopped = time.monotonic()
        trial.marker.unlink()
        assert trial.wait("CONTROLLER_STOPPED", stopped, timeout=1) - stopped < .75
        report = trial.finish()
        try:
            os.kill(int(trial.logcat_pid.read_text()), 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("logcat survived OFF")
        return report
    finally:
        trial.close()


def event_burst_with_intermediate_package():
    trial = Trial("event-burst-intermediate-package", dump(YOUTUBE), continuous=True, events=True)
    try:
        trial.wait("FOREGROUND " + YOUTUBE)
        changed = trial.change(dump(ARGOSY))
        trial.resume_event(ARGOSY)
        trial.wait("FOREGROUND_MODE events", changed)

        # Both resume events arrive before dumpsys catches up with the second one.
        changed = trial.change(dump(HOME))
        trial.resume_event(HOME)
        trial.resume_event(YOUTUBE)
        trial.wait("FOREGROUND " + HOME, changed)
        trial.change(dump(YOUTUBE))
        trial.wait("SESSION_STARTED", changed, timeout=2.5)
        assert not any(e["event"].startswith("FOREGROUND_MODE polling") for e in trial.events)
        trial.marker.unlink()
        return trial.finish()
    finally:
        trial.close()


def event_fallback(missed):
    trial = Trial("events-missed" if missed else "events-reader-exited", dump(YOUTUBE),
                  continuous=True, events=True)
    try:
        trial.wait("FOREGROUND " + YOUTUBE)
        changed = trial.change(dump(ARGOSY))
        trial.resume_event(ARGOSY)
        trial.wait("FOREGROUND_MODE events", changed)
        trial.wait("FOREGROUND " + ARGOSY, changed)
        polls = trial.polls()
        changed = trial.change(dump(YOUTUBE))
        if missed:
            trial.quiet(2.2)
            assert trial.polls() == polls, "standby still polls on the Argosy interval"
        else:
            os.kill(int(trial.logcat_pid.read_text()), signal.SIGTERM)
        trial.wait("FOREGROUND_MODE polling", changed, timeout=62 if missed else 1)
        trial.wait("SESSION_STARTED", changed, timeout=3)
        trial.change(dump(ARGOSY))
        # Avoid writing to the pipe: fallback must work after the reader has stopped.
        trial.wait("SESSION_RELEASED", changed)
        trial.quiet(2.2)
        assert trial.polls() >= polls + 4, "polling did not continue after fallback"
        trial.marker.unlink()
        return trial.finish()
    finally:
        trial.close()


def capture_recovers():
    trial = Trial("capture-recovers", dump(YOUTUBE), continuous=True)
    try:
        trial.wait("SESSION_STARTED")
        trial.capture_fault.write_text("DEAD")
        released = trial.wait("SESSION_RELEASED")
        trial.quiet(.3)
        assert trial.process.poll() is None, "dead recorder killed the engine"
        trial.capture_fault.write_text("OK")
        restarted = trial.wait("SESSION_STARTED", released, timeout=4)
        trial.capture_fault.write_text("DEAD")
        trial.wait("SESSION_RELEASED", restarted)
        changed = trial.change(dump(NETFLIX))
        trial.capture_fault.write_text("OK")
        trial.quiet(1.3)
        changed = trial.change(dump(YOUTUBE))
        trial.wait("SESSION_STARTED", changed, timeout=4)
        trial.capture_fault.write_text("ERROR")
        trial.wait("SESSION_RELEASED", changed)
        return trial.finish(expected=1)
    finally:
        trial.close()


def persistent_capture_failure():
    trial = Trial("persistent-capture-failure", dump(YOUTUBE), continuous=True)
    try:
        trial.wait("SESSION_STARTED")
        trial.capture_fault.write_text("DEAD")
        trial.wait("SESSION_RELEASED")
        report = trial.finish(expected=1)
        assert sum(e["event"] == "SESSION_STARTED" for e in trial.events) == 4
        assert "AudioRecord became invalid" in trial.stderr_path.read_text()
        return report
    finally:
        trial.close()


def stop_during_capture_recovery():
    trial = Trial("stop-during-capture-recovery", dump(YOUTUBE), continuous=True)
    try:
        trial.wait("SESSION_STARTED")
        trial.capture_fault.write_text("DEAD")
        trial.wait("SESSION_RELEASED")
        trial.stop.touch()
        report = trial.finish()
        assert sum(e["event"] == "SESSION_STARTED" for e in trial.events) == 1
        return report
    finally:
        trial.close()


def detector_recovers():
    trial = Trial("detector-recovers", dump(YOUTUBE), continuous=True)
    try:
        trial.wait("SESSION_STARTED")
        changed = trial.change("TIMEOUT")
        trial.wait("SESSION_RELEASED", changed)
        trial.quiet(.7)
        assert trial.process.poll() is None, "transient dump timeout killed the engine"
        changed = trial.change(dump(NETFLIX))
        trial.quiet(1.5)
        changed = trial.change(dump(YOUTUBE))
        trial.wait("SESSION_STARTED", changed, timeout=4)
        trial.stop.touch()
        return trial.finish()
    finally:
        trial.close()


def detector_hangs():
    trial = Trial("detector-hangs", dump(YOUTUBE), continuous=True)
    try:
        trial.wait("SESSION_STARTED")
        changed = trial.change("HANG")
        trial.wait("SESSION_RELEASED", changed, timeout=2.5)
        report = trial.finish(expected=1)
        assert time.monotonic() - changed < 3.5, "hung dumpsys was not bounded by a hard deadline"
        assert "Foreground dump timed out" in trial.stderr_path.read_text()
        pid = int((trial.directory / "dumpsys-hang.pid").read_text())
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("hung dumpsys process survived timeout")
        return report
    finally:
        trial.close()


def large_foreground_dump():
    trial = Trial("large-foreground-dump", "x" * 131072 + "\n" + dump(YOUTUBE), continuous=True)
    try:
        trial.wait("SESSION_STARTED")
        trial.stop.touch()
        return trial.finish()
    finally:
        trial.close()


def small_pipe_foreground_dump():
    trial = Trial("small-pipe-foreground-dump", "SMALLPIPE", continuous=True)
    try:
        trial.wait("SESSION_STARTED", timeout=4)
        trial.stop.touch()
        return trial.finish()
    finally:
        trial.close()


def failure():
    trial = Trial("detector-failure", dump(YOUTUBE))
    try:
        trial.wait("SESSION_STARTED")
        trial.pump(.15)
        changed = trial.change("ERROR")
        trial.wait("SESSION_RELEASED", changed)
        report = trial.finish(expected=1)
        assert "Foreground detection failed" in trial.stderr_path.read_text()
        return report
    finally:
        trial.close()


def sleep_gate():
    trial = Trial("sleep-gate", dump(YOUTUBE) + "mSleeping=true\n")
    try:
        trial.wait("FOREGROUND unknown")
        trial.quiet(.35)
        awake = trial.change(dump(YOUTUBE))
        trial.wait("SESSION_STARTED", awake)
        sleeping = trial.change(dump(YOUTUBE) + "mSleeping=true\n")
        trial.wait("SESSION_RELEASED", sleeping)
        trial.quiet()
        trial.stop.touch()
        return trial.finish()
    finally:
        trial.close()


def canceled_before_start():
    trial = Trial("canceled-before-start", dump(YOUTUBE), continuous=True, marker=False)
    try:
        trial.wait("CONTROLLER_STOPPED")
        report = trial.finish()
        assert trial.packets == 0, "engine captured after its run marker was absent"
        assert not any(e["event"].startswith("SESSION_STARTED") for e in trial.events)
        return report
    finally:
        trial.close()


def marker_stops_sending():
    trial = Trial("marker-stops-sending", dump(YOUTUBE), continuous=True)
    try:
        trial.wait("SESSION_STARTED")
        trial.pump(.2)
        assert trial.packets > 0
        trial.marker.unlink()
        trial.wait("SESSION_RELEASED")
        report = trial.finish()
        assert report["packets"] > 0
        return report
    finally:
        trial.close()


def marker_stops_idle():
    trial = Trial("marker-stops-idle", dump(NETFLIX), continuous=True)
    try:
        trial.wait("ENGINE_STATE IDLE")
        trial.quiet(.3)
        trial.marker.unlink()
        report = trial.finish()
        assert report["packets"] == 0
        assert not any(e["event"].startswith("SESSION_STARTED") for e in trial.events)
        return report
    finally:
        trial.close()


def stale():
    trial = Trial("stale-and-stop", dump(PRIME))
    try:
        trial.wait("SESSION_STARTED")
        changed = trial.change("STALL")
        trial.wait("SESSION_RELEASED", changed, timeout=2.5)
        trial.quiet()
        trial.stop.touch()
        return trial.finish()
    finally:
        trial.close()


def deadline():
    trial = Trial("deadline", dump(YOUTUBE), seconds=2)
    try:
        trial.wait("SESSION_STARTED")
        return trial.finish()
    finally:
        trial.close()


def resolved_home():
    alternate = "org.example.alternatehome"
    trial = Trial("resolved-home", dump(alternate), home=alternate)
    try:
        trial.wait("HOME " + alternate)
        trial.wait("FOREGROUND " + alternate)
        trial.quiet(1.3)
        changed = trial.change(dump(HOME))
        trial.wait("SESSION_STARTED", changed)
        trial.pump(.15)
        assert trial.packets > 0, "a different launcher package must not be hardcoded"
        changed = trial.change(dump(alternate))
        trial.wait("SESSION_RELEASED", changed)
        trial.quiet(1.3)
        trial.stop.touch()
        return trial.finish()
    finally:
        trial.close()


def home_failure(value):
    trial = Trial("home-" + value.lower().replace(" ", "-"), dump(YOUTUBE), home=value)
    try:
        report = trial.finish(expected=1)
        assert trial.packets == 0, "failed Home detection must prevent capture"
        assert "Home" in trial.stderr_path.read_text()
        return report
    finally:
        trial.close()


def stop_during_home_detection():
    trial = Trial("stop-during-home-detection", dump(YOUTUBE), continuous=True, home="STALL")
    try:
        trial.pump(.25)
        trial.marker.unlink()
        report = trial.finish()
        assert trial.packets == 0, "Stop during Home resolution must prevent capture"
        return report
    finally:
        trial.close()


def main():
    directory = OUTPUT / "bin"
    directory.mkdir(parents=True, exist_ok=True)
    fake = directory / "dumpsys"
    fake.write_text("""#!/usr/bin/env python3
import os,pathlib,sys,time
text=pathlib.Path(os.environ['VBAN_SENDER_TEST_FOREGROUND']).read_text()
with pathlib.Path(os.environ['VBAN_SENDER_TEST_FOREGROUND']).with_name('dump-count').open('a') as polls:
    polls.write('x')
if ' u0 com.nendo.argosy/' in text:
    with pathlib.Path(os.environ['VBAN_SENDER_TEST_FOREGROUND']).with_name('argosy-polls').open('a') as polls:
        polls.write('x')
if text=='ERROR':
    print('Permission Denial: fixture detector failure',file=sys.stderr)
    sys.exit(7)
if text=='TIMEOUT':
    print('DUMP TIMEOUT')
    sys.exit(0)
if text=='HANG':
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    pathlib.Path(os.environ['VBAN_SENDER_TEST_FOREGROUND']).with_name('dumpsys-hang.pid').write_text(str(os.getpid()))
    print('HANG',flush=True)
    time.sleep(30)
if text=='SMALLPIPE':
    import fcntl
    fcntl.fcntl(sys.stdout.fileno(), fcntl.F_SETPIPE_SZ, 4096)
    text = 'x' * 524288 + '\\nmResumedActivity: ActivityRecord{fixture u0 org.smarttube.stable/.MainActivity t1}'
if text=='STALL':
    time.sleep(3)
    text=pathlib.Path(os.environ['VBAN_SENDER_TEST_FOREGROUND']).read_text()
print(text)
""")
    fake.chmod(0o700)
    logcat = directory / "logcat"
    logcat.write_text("""#!/bin/sh
set -eu
dir=${VBAN_SENDER_TEST_FOREGROUND%/*}
test -p "$dir/logcat-events"
printf '%s\n' "$$" > "$dir/logcat-pid"
exec cat "$dir/logcat-events"
""")
    logcat.chmod(0o700)
    command = directory / "cmd"
    command.write_text("""#!/usr/bin/env python3
import os,sys,time
assert sys.argv[1:] == ['package', 'resolve-activity', '--components', '--user', 'current',
                       '-a', 'android.intent.action.MAIN', '-c', 'android.intent.category.HOME']
home=os.environ['VBAN_SENDER_TEST_HOME']
if home=='STALL':
    time.sleep(10)
if home=='ERROR':
    print('Permission Denial',file=sys.stderr)
    sys.exit(7)
print(home if home=='No activity found' else home+'/.MainActivity')
""")
    command.chmod(0o700)
    status_directory = OUTPUT / "status-check"
    status_directory.mkdir(parents=True, exist_ok=True)
    # Concurrent reads of 2000 status replacements test atomic publication.
    status = subprocess.run(JAVA + ["--status-check", str(status_directory)],
                            capture_output=True, text=True, timeout=30)
    assert status.returncode == 0 and "STATUS_CHECK_PASS" in status.stdout, \
        (status.stdout, status.stderr)
    scenarios = {"transitions": transitions, "event_standby": event_standby,
                 "event_burst_with_intermediate_package": event_burst_with_intermediate_package,
                 "events_reader_exited": lambda: event_fallback(missed=False),
                 "events_missed": lambda: event_fallback(missed=True),
                 "resolved_home": resolved_home,
                 "home_invalid": lambda: home_failure("No activity found"),
                 "home_error": lambda: home_failure("ERROR"),
                 "home_timeout": lambda: home_failure("STALL"),
                 "stop_during_home_detection": stop_during_home_detection,
                 "sleep_gate": sleep_gate,
                 "canceled_before_start": canceled_before_start,
                 "marker_stops_sending": marker_stops_sending,
                 "marker_stops_idle": marker_stops_idle, "detector_failure": failure,
                 "detector_recovers": detector_recovers, "detector_hangs": detector_hangs,
                 "large_foreground_dump": large_foreground_dump,
                 "small_pipe_foreground_dump": small_pipe_foreground_dump,
                 "capture_recovers": capture_recovers,
                 "persistent_capture_failure": persistent_capture_failure,
                 "stop_during_capture_recovery": stop_during_capture_recovery,
                 "stale_and_stop": stale, "finite_deadline": deadline}
    selected = os.environ.get("APP_AWARE_SCENARIO")
    if selected is not None:
        if selected not in scenarios:
            raise SystemExit("unknown APP_AWARE_SCENARIO: " + selected)
        results = {selected: scenarios[selected]()}
    else:
        results = {name: scenario() for name, scenario in scenarios.items()}
    report = {"result": "PASS", "scope": "Real observer/controller, synthetic dumpsys and UDP backend; no Android audio proof",
              "scenarios": results}
    (OUTPUT / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print("PASS: application transitions, sleep gate, run-marker cancellation, status atomicity, finite deadline")


if __name__ == "__main__":
    main()
