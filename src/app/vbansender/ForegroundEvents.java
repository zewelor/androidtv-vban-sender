package app.vbansender;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.TimeUnit;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** A wake-up source only; dumpsys still decides whether capture is allowed. */
final class ForegroundEvents implements AutoCloseable {
    private static final long MAX_EVENT_AGE_US = TimeUnit.SECONDS.toMicros(3);
    private static final Pattern ENTRY = Pattern.compile(
            "^\\s*([0-9]{1,12})\\.([0-9]{6})\\s+\\d+\\s+\\d+\\s+I\\s+"
            + "(?:wm_set_resumed_activity:\\s+\\[0,([A-Za-z0-9_.]+)/[^,]+,[^\\]]+\\]"
            + "|screen_toggled:\\s+([01]))\\s*$");

    private final long startedAt = wallTimeMicros();
    private final Process process;
    private final Thread reader = new Thread(new Runnable() {
        @Override public void run() {
            read();
        }
    }, "foreground-event-reader");
    private boolean running = true;
    private long resumeAt;
    private String resumedPackage;
    private long screenAt;
    private boolean screenOn;

    ForegroundEvents() throws IOException {
        process = new ProcessBuilder("logcat", "-b", "events", "-T", "1",
                "-v", "epoch", "-v", "usec", "-s", "wm_set_resumed_activity:I", "screen_toggled:I")
                .redirectErrorStream(true).start();
        reader.setDaemon(true);
        reader.start();
    }

    static long wallTimeMicros() {
        return TimeUnit.MILLISECONDS.toMicros(System.currentTimeMillis());
    }

    private void read() {
        try (BufferedReader input = new BufferedReader(new InputStreamReader(
                process.getInputStream(), StandardCharsets.UTF_8))) {
            String line;
            while ((line = input.readLine()) != null) {
                Matcher entry = ENTRY.matcher(line);
                if (entry.matches()) {
                    long at = TimeUnit.SECONDS.toMicros(Long.parseLong(entry.group(1)))
                            + Long.parseLong(entry.group(2));
                    accept(at, entry.group(3), "1".equals(entry.group(4)));
                }
            }
        } catch (IOException ignored) {
            // EOF and read failure both switch the watcher back to polling.
        } finally {
            synchronized (this) {
                running = false;
                notifyAll();
            }
        }
    }

    private synchronized void accept(long at, String application, boolean on) {
        // -T 1 can replay a buffered entry. Wall time is only for comparing log timestamps.
        if (at <= startedAt || !fresh(at)) return;
        if (application != null && at > resumeAt) {
            resumeAt = at;
            resumedPackage = application;
            notifyAll();
        } else if (application == null && at > screenAt) {
            screenAt = at;
            screenOn = on;
            notifyAll();
        }
    }

    synchronized boolean isRunning() {
        return running && process.isAlive();
    }

    synchronized boolean confirms(String application, long since) {
        return isRunning() && resumeAt >= since && fresh(resumeAt)
                && application.equals(resumedPackage);
    }

    synchronized boolean hasChange(String application, boolean sleeping, long since) {
        return (resumeAt >= since && fresh(resumeAt) && !resumedPackage.equals(application))
                || (screenAt >= since && fresh(screenAt) && screenOn == sleeping);
    }

    synchronized boolean awaitChange(String application, boolean sleeping, long since,
            long timeoutNanos) throws InterruptedException {
        long deadline = System.nanoTime() + timeoutNanos;
        while (isRunning()) {
            if (hasChange(application, sleeping, since)) return true;
            long remaining = deadline - System.nanoTime();
            if (remaining <= 0) break;
            TimeUnit.NANOSECONDS.timedWait(this, remaining);
        }
        return false;
    }

    private static boolean fresh(long at) {
        long age = wallTimeMicros() - at;
        // Logcat has microsecond precision, while currentTimeMillis rounds down.
        return age >= -999 && age <= MAX_EVENT_AGE_US;
    }

    @Override public void close() {
        if (process.isAlive()) process.destroyForcibly();
        long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(1500);
        boolean interrupted = Thread.interrupted();
        try {
            // OFF interrupts the watcher to wake it, but it still owns the reader's cleanup.
            while (true) {
                try {
                    if (!process.waitFor(Math.max(0, deadline - System.nanoTime()), TimeUnit.NANOSECONDS)) {
                        throw new IllegalStateException("Foreground event process did not stop");
                    }
                    TimeUnit.NANOSECONDS.timedJoin(reader, deadline - System.nanoTime());
                    if (reader.isAlive()) {
                        throw new IllegalStateException("Foreground event reader did not stop");
                    }
                    return;
                } catch (InterruptedException stopped) {
                    interrupted = true;
                }
            }
        } finally {
            if (interrupted) Thread.currentThread().interrupt();
        }
    }
}
