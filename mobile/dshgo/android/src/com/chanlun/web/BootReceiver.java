package com.chanlun.web;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Build;
import android.util.Log;

/** 开机后把常驻状态服务拉起来（用户重开 App 也会拉）。 */
public class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null || !Intent.ACTION_BOOT_COMPLETED.equals(intent.getAction())) return;
        Intent svc = new Intent(context, StatusService.class);
        svc.setAction(StatusService.ACTION_START);
        try {
            if (Build.VERSION.SDK_INT >= 26) {
                Context.class.getMethod("startForegroundService", Intent.class)
                        .invoke(context, svc);
            } else {
                context.startService(svc);
            }
        } catch (Throwable t) {
            try { context.startService(svc); } catch (Throwable ignored) { }
            Log.w("chanlun-status", "boot start failed", t);
        }
    }
}
