package com.chanlun.web;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.media.RingtoneManager;
import android.net.Uri;
import android.os.Build;

import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;

/**
 * 缠论信号通知接收器 + 共用通知构建器。
 *
 * 两条入口：
 *  1) Python 通过 am broadcast（旧路径；proot 无 binder 时不可用）
 *  2) NotificationHttpServer 在 127.0.0.1:8899 收到的 HTTP 请求（新路径，不依赖 binder）
 *
 * IMPORTANCE_HIGH 通道 = 默认提示音 + 震动 + 悬浮横幅 + 锁屏可见。
 */
public class SignalReceiver extends BroadcastReceiver {
    public static final String ACTION = "com.chanlun.web.SIGNAL";
    public static final String ACTION_DYNAMIC = "com.chanlun.web.SIGNAL_DYNAMIC";
    public static final String CHANNEL_ID = "chanlun_signal_max2";
    private static int seq = 1000;

    @Override
    public void onReceive(Context ctx, Intent intent) {
        if (ctx == null || intent == null) return;
        String action = intent.getAction();
        if (!ACTION.equals(action) && !ACTION_DYNAMIC.equals(action)) return;
        String title = intent.getStringExtra("title");
        String text = intent.getStringExtra("text");
        String msgId = intent.getStringExtra("id");
        String openUrl = intent.getStringExtra("url");
        long whenMs = intent.getLongExtra("ts", 0L);
        if (whenMs <= 0L) whenMs = System.currentTimeMillis();
        boolean visible = post(ctx, title, text, openUrl, whenMs);
        if (visible && msgId != null && msgId.length() > 0) {
            ackAsync(msgId);
        }
    }

    /** 供广播和本地 HTTP 入口共用。返回 true 表示通知已发出且用户没有关闭通知。 */
    public static boolean post(Context ctx, String title, String text,
                               String openUrl, long whenMs) {
        if (ctx == null) return false;
        if (whenMs <= 0L) whenMs = System.currentTimeMillis();
        if (title == null || title.trim().isEmpty()) title = "缠论信号";
        if (text == null) text = "";
        try {
            NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm == null) return false;
            ensureChannel(nm);

            Intent open = new Intent(ctx, MainActivity.class);
            open.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
            if (openUrl != null) {
                String u = openUrl.trim();
                // 只允许本机手机页深链；和 Python 侧白名单一致
                if (u.startsWith("http://127.0.0.1:8765") || u.startsWith("http://localhost:8765")) {
                    open.setData(Uri.parse(u));
                    open.putExtra("url", u);
                }
            }
            int pflags = PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= 23) pflags |= PendingIntent.FLAG_IMMUTABLE;
            PendingIntent pi = PendingIntent.getActivity(ctx, 0, open, pflags);

            Notification.Builder b = builder(ctx);
            if (b == null) return false;
            b.setSmallIcon(R.drawable.notif_icon)
             .setContentTitle(title)
             .setContentText(text)
             .setStyle(new Notification.BigTextStyle().bigText(text))
             .setAutoCancel(true)
             .setWhen(whenMs)
             .setShowWhen(true)
             .setContentIntent(pi)
             .setVisibility(Notification.VISIBILITY_PUBLIC)
             .setCategory(Notification.CATEGORY_ALARM)
             .setGroup("chanlun_signals")
             .setDefaults(Notification.DEFAULT_ALL)
             .setPriority(Notification.PRIORITY_MAX)
             .setVibrate(new long[]{0, 350, 180, 350});

            int id = (int) (System.currentTimeMillis() % 100000) * 10 + (seq++ % 10);
            nm.notify(id, b.build());
            return notificationsVisible(nm);
        } catch (Throwable ignored) {
            return false;
        }
    }

    private void ackAsync(String msgId) {
        final PendingResult pending = goAsync();
        new Thread(new Runnable() {
            @Override
            public void run() {
                HttpURLConnection conn = null;
                try {
                    URL url = new URL("http://127.0.0.1:8898/ack?id=" + msgId);
                    conn = (HttpURLConnection) url.openConnection();
                    conn.setConnectTimeout(1500);
                    conn.setReadTimeout(1500);
                    conn.setRequestMethod("GET");
                    int code = conn.getResponseCode();
                    InputStream in = null;
                    try {
                        in = (code >= 400) ? conn.getErrorStream() : conn.getInputStream();
                        if (in != null) while (in.read() != -1) { /* drain */ }
                    } finally {
                        if (in != null) try { in.close(); } catch (Throwable ignored) { }
                    }
                } catch (Throwable ignored) {
                } finally {
                    if (conn != null) conn.disconnect();
                    try { pending.finish(); } catch (Throwable ignored) { }
                }
            }
        }, "chanlun-ack").start();
    }

    private static boolean notificationsVisible(NotificationManager nm) {
        try {
            if (Build.VERSION.SDK_INT >= 24) {
                Object enabled = NotificationManager.class.getMethod("areNotificationsEnabled").invoke(nm);
                if (enabled instanceof Boolean && !((Boolean) enabled)) return false;
            }
        } catch (Throwable ignored) { }
        if (Build.VERSION.SDK_INT >= 26) {
            try {
                Object ch = NotificationManager.class.getMethod("getNotificationChannel", String.class)
                        .invoke(nm, CHANNEL_ID);
                if (ch != null) {
                    Object imp = ch.getClass().getMethod("getImportance").invoke(ch);
                    if (imp instanceof Integer && ((Integer) imp) == 0) return false;
                }
            } catch (Throwable ignored) { }
        }
        return true;
    }

    private static Notification.Builder builder(Context ctx) {
        if (Build.VERSION.SDK_INT >= 26) {
            try {
                Notification.Builder b = (Notification.Builder) Notification.Builder.class
                        .getConstructor(Context.class, String.class)
                        .newInstance(ctx, CHANNEL_ID);
                if (b != null) return b;
            } catch (Throwable ignored) { }
        }
        Notification.Builder b = new Notification.Builder(ctx);
        if (Build.VERSION.SDK_INT >= 26) {
            for (String m : new String[]{"setChannelId", "setChannel"}) {
                try {
                    Notification.Builder.class.getMethod(m, String.class).invoke(b, CHANNEL_ID);
                    break;
                } catch (Throwable ignored) { }
            }
        }
        return b;
    }

    private static void ensureChannel(NotificationManager nm) {
        if (Build.VERSION.SDK_INT < 26) return;
        try {
            Class<?> chCls = Class.forName("android.app.NotificationChannel");
            Object ch = chCls.getConstructor(String.class, CharSequence.class, int.class)
                    .newInstance(CHANNEL_ID, "缠论信号（最高优先级）", 4 /* IMPORTANCE_HIGH */);
            set(chCls, ch, "setDescription", String.class, "缠论买卖点/背驰/预警推送");
            set(chCls, ch, "enableVibration", boolean.class, true);
            set(chCls, ch, "setVibrationPattern", long[].class, new long[]{0, 350, 180, 350});
            set(chCls, ch, "setShowBadge", boolean.class, true);
            set(chCls, ch, "setLockscreenVisibility", int.class, Notification.VISIBILITY_PUBLIC);
            try {
                Uri sound = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION);
                Class<?> aaCls = Class.forName("android.media.AudioAttributes");
                Class<?> aaBuilder = Class.forName("android.media.AudioAttributes$Builder");
                Object b = aaBuilder.getConstructor().newInstance();
                b = aaBuilder.getMethod("setUsage", int.class).invoke(b, 5 /* NOTIFICATION */);
                b = aaBuilder.getMethod("setContentType", int.class).invoke(b, 4 /* SONIFICATION */);
                Object aa = aaBuilder.getMethod("build").invoke(b);
                chCls.getMethod("setSound", Uri.class, aaCls).invoke(ch, sound, aa);
            } catch (Throwable ignored) { }
            try { chCls.getMethod("setBypassDnd", boolean.class).invoke(ch, true); }
            catch (Throwable ignored) { }
            NotificationManager.class.getMethod("createNotificationChannel", chCls)
                    .invoke(nm, ch);
        } catch (Throwable ignored) { }
    }

    private static void set(Class<?> cls, Object obj, String name, Class<?> type, Object value) {
        try {
            cls.getMethod(name, type).invoke(obj, value);
        } catch (Throwable ignored) { }
    }
}
