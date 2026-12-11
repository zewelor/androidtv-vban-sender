package app.vbansender;

import java.io.File;

/** Per-run marker fences delayed launches; an emergency Stop always cancels the run. */
final class EngineRunGate {
    static final long CHECK_INTERVAL_NANOS = 500000000L;
    private final File runMarker;
    private final File stopMarker;
    private boolean checked;
    private boolean canceled;
    private long checkedAt;

    EngineRunGate(File runMarker, File stopMarker) {
        this.runMarker = runMarker;
        this.stopMarker = stopMarker;
    }

    boolean prepare() {
        canceled = canceled || !isEmptyMarker() || stopMarker.exists();
        return !canceled;
    }

    boolean enabled() {
        if (canceled) return false;
        if (checked && System.nanoTime() - checkedAt < CHECK_INTERVAL_NANOS) return true;
        return recheck();
    }

    boolean recheck() {
        checked = true;
        checkedAt = System.nanoTime();
        // An observed Stop is final even if its marker is subsequently recreated.
        canceled = canceled || !runMarker.isFile() || stopMarker.exists();
        return !canceled;
    }

    private boolean isEmptyMarker() {
        return runMarker.isFile() && runMarker.length() == 0;
    }
}
