package com.striim.testing.inttest;

import java.util.ArrayList;
import java.util.List;

/**
 * What a writer told the application manager ({@code FlowComponent.notifyAppMgr}) in a case that
 * models it ({@code assert.app_manager:}). Shared by every {@link HarnessFlowComponent} one
 * {@link TargetCore} makes, so the reports of every start, restarts included, land in one list,
 * in the order they were made. Reports arrive from background threads, hence the lock.
 */
final class AppManagerRecord {

    private final List<TargetReport.AppManagerReport> reports = new ArrayList<>();

    /** Records one report, made on the calling thread. */
    void record(final Exception exception) {
        final TargetReport.AppManagerReport report = new TargetReport.AppManagerReport();
        report.exception = exception.getClass().getName();
        report.message = exception.getMessage();
        report.cause = exception.getCause() == null ? null : String.valueOf(exception.getCause());
        report.thread = Thread.currentThread().getName();
        synchronized (reports) {
            reports.add(report);
        }
    }

    /** Every report so far, in order. */
    List<TargetReport.AppManagerReport> reports() {
        synchronized (reports) {
            return new ArrayList<>(reports);
        }
    }
}
