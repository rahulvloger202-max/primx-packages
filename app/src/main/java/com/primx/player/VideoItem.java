package com.primx.player;

import android.net.Uri;
import java.util.Locale;

public class VideoItem {
    public final long id;
    public final Uri uri;
    public final String title;
    public final String folder;
    public final long durationMs;
    public final long sizeBytes;
    public final long dateAddedSec;

    public VideoItem(long id, Uri uri, String title, String folder, long durationMs, long sizeBytes, long dateAddedSec) {
        this.id = id;
        this.uri = uri;
        this.title = title != null ? title : "Untitled Video";
        this.folder = (folder != null && !folder.trim().isEmpty()) ? folder : "Storage";
        this.durationMs = Math.max(0L, durationMs);
        this.sizeBytes = Math.max(0L, sizeBytes);
        this.dateAddedSec = dateAddedSec;
    }

    public static String formatDuration(long ms) {
        if (ms <= 0) return "00:00";
        long totalSec = ms / 1000L;
        long sec = totalSec % 60L;
        long min = (totalSec / 60L) % 60L;
        long hrs = totalSec / 3600L;
        if (hrs > 0) {
            return String.format(Locale.US, "%d:%02d:%02d", hrs, min, sec);
        }
        return String.format(Locale.US, "%02d:%02d", min, sec);
    }

    public static String formatSize(long bytes) {
        if (bytes < 1024L) return bytes + " B";
        double kb = bytes / 1024.0;
        if (kb < 1024.0) return String.format(Locale.US, "%.0f KB", kb);
        double mb = kb / 1024.0;
        if (mb < 1024.0) return String.format(Locale.US, "%.1f MB", mb);
        return String.format(Locale.US, "%.2f GB", mb / 1024.0);
    }
}