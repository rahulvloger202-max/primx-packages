package com.primx.player;

import android.content.Context;
import android.content.SharedPreferences;

public class PlaybackStore {
    private static final String PREFS_NAME = "primx_player_positions";

    public static void savePosition(Context ctx, String uriKey, long positionMs, long durationMs) {
        if (ctx == null || uriKey == null) return;
        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        if (durationMs > 0 && (positionMs < 3000L || positionMs >= durationMs - 5000L)) {
            prefs.edit().remove(uriKey).apply();
        } else if (positionMs > 0) {
            prefs.edit().putLong(uriKey, positionMs).apply();
        }
    }

    public static long getPosition(Context ctx, String uriKey) {
        if (ctx == null || uriKey == null) return 0L;
        return ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).getLong(uriKey, 0L);
    }
}