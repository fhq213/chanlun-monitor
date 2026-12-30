package com.chanlun.web;

import android.app.Notification;
import android.app.NotificationManager;
import android.media.session.MediaSession;
import android.media.session.PlaybackState;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.BroadcastReceiver;
import android.content.IntentFilter;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Looper;
import android.service.notification.StatusBarNotification;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

/**
 * 缠论监测 · 常驻状态通知（前台服务）
 *
 * 目的：后台长跑时，通知栏一直有一条「运行中」通知，随时知道监控死没死；
 * 与信号推送是**两个独立渠道**（信号走 DSH Go 的推送，这条是 App 自己的前台服务通知）。
 *
 * - 每 60 秒查一次 http://127.0.0.1:8765/api/m/overview
 * - 正常：标题「运行中」，正文带组合数 / WS 状态 / 各品种价格 / 24h 信号数
 * - 连不上或监控进程没心跳：标题「未运行」，正文写原因
 * - 通知不可划掉（ongoing），点按打开 App；附「停止」按钮可结束常驻
 */
public class StatusService extends Service {

    public static final String ACTION_START = "com.chanlun.web.STATUS_START";
    public static final String ACTION_STOP = "com.chanlun.web.STATUS_STOP";
    public static final String ACTION_REPOST = "com.chanlun.web.STATUS_REPOST";

    private static final String TAG = "chanlun-status";
    private static final String CHANNEL_ID = "chanlun_status2";
    private static final int NOTIF_ID = 20261108;
    private static final int QUANT_NOTIF_ID = 20261109;
    private static final String API = "http://127.0.0.1:8765/api/m/overview";
    private static final String QUANT_API = "http://127.0.0.1:8765/api/m/quant/overview?days=1";
    private static final String QUANT_URL = "http://127.0.0.1:8765/m3/?v=57&nosw=1#/quant";
    private static final long POLL_MS = 60000L;
    private static final long QUANT_POLL_MS = 5000L;

    private HandlerThread thread;
    private Handler worker;
    private final Handler main = new Handler(Looper.getMainLooper());
    private MediaSession mediaSession;
    private SignalReceiver dynamicSignalReceiver;
    private NotificationHttpServer notifyHttp;
    private volatile Notification lastNotification;
    private volatile Notification lastQuantNotification;
    private volatile String lastTitle = "缠论监测 · 检查中";
    private volatile String lastText = "正在读取运行状态…";
    private volatile String lastQuantTitle = "量化持仓 · 检查中";
    private volatile String lastQuantText = "正在读取量化持仓…";
    private volatile String monitorLine = "监控检查中";

    /** 每 5 秒检查一次通知是否还在：被用户划掉就立刻补回来（Android 13+ 允许划掉 FGS 通知）。 */
    private final Runnable keepAlive = new Runnable() {
        @Override
        public void run() {
            ensureVisible();
            if (worker != null) worker.postDelayed(this, 5000L);
        }
    };

    private final Runnable poller = new Runnable() {
        @Override
        public void run() {
            PollResult r = query();
            monitorLine = r.bad ? "监控未运行" : firstLine(r.text);
            updateNotification(r.title, r.text);
            if (worker != null) worker.postDelayed(this, POLL_MS);
        }
    };

    /** 量化持仓：每 5 秒读一次本地接口，内容变化才更新通知（引擎本身约 20 秒一轮）。 */
    private final Runnable quantPoller = new Runnable() {
        @Override
        public void run() {
            PollResult r = queryQuant();
            updateQuantNotification(r.title, r.content, r.text);
            if (worker != null) worker.postDelayed(this, QUANT_POLL_MS);
        }
    };

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onCreate() {
        super.onCreate();
        createChannel();
        initMediaSession();
        registerDynamicSignalReceiver();
        notifyHttp = new NotificationHttpServer(this);
        notifyHttp.start();
        thread = new HandlerThread("chanlun-status-poll");
        thread.start();
        worker = new Handler(thread.getLooper());
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            stopSelf();
            return START_NOT_STICKY;
        }
        if (intent != null && ACTION_REPOST.equals(intent.getAction())) {
            // 用户划掉通知时 deleteIntent 会立刻回调到这里 → 马上补回来
            ensureVisible();
            return START_STICKY;
        }
        try {
            startForeground(NOTIF_ID, buildNotification("缠论监测 · 检查中", "正在读取运行状态…", false));
        } catch (Throwable t) {
            Log.w(TAG, "startForeground failed", t);
        }
        if (worker == null) {
            thread = new HandlerThread("chanlun-status-poll");
            thread.start();
            worker = new Handler(thread.getLooper());
        }
        worker.removeCallbacks(poller);
        worker.post(poller);
        worker.removeCallbacks(quantPoller);
        worker.post(quantPoller);
        worker.removeCallbacks(keepAlive);
        worker.post(keepAlive);
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        if (notifyHttp != null) {
            notifyHttp.stop();
            notifyHttp = null;
        }
        if (dynamicSignalReceiver != null) {
            try { unregisterReceiver(dynamicSignalReceiver); } catch (Throwable ignored) { }
            dynamicSignalReceiver = null;
        }
        if (worker != null) {
            worker.removeCallbacks(poller);
            worker.removeCallbacks(quantPoller);
            worker.removeCallbacks(keepAlive);
        }
        if (thread != null) thread.quitSafely();
        if (mediaSession != null) {
            try { mediaSession.setActive(false); mediaSession.release(); } catch (Throwable ignored) { }
            mediaSession = null;
        }
        try {
            NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            nm.cancel(QUANT_NOTIF_ID);
        } catch (Throwable ignored) { }
        try { stopForeground(true); } catch (Throwable ignored) { }
        super.onDestroy();
    }

    // ---------------------------------------------------------------- 状态查询
    private static class PollResult {
        final String title;
        final String content;
        final String text;
        final boolean bad;
        PollResult(String title, String text, boolean bad) {
            this(title, firstLine(text), text, bad);
        }
        PollResult(String title, String content, String text, boolean bad) {
            this.title = title; this.content = content; this.text = text; this.bad = bad;
        }
    }

    private static String firstLine(String text) {
        if (text == null) return "";
        int nl = text.indexOf('\n');
        return nl >= 0 ? text.substring(0, nl) : text;
    }

    private PollResult query() {
        HttpURLConnection conn = null;
        try {
            URL url = new URL(API);
            conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(4000);
            conn.setReadTimeout(4000);
            conn.setRequestProperty("Cache-Control", "no-store");
            if (conn.getResponseCode() != 200) throw new Exception("HTTP " + conn.getResponseCode());
            StringBuilder sb = new StringBuilder();
            BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), "UTF-8"));
            String line;
            while ((line = br.readLine()) != null) sb.append(line);
            br.close();

            JSONObject o = new JSONObject(sb.toString());
            JSONObject proc = o.optJSONObject("process");
            JSONObject mon = proc != null ? proc.optJSONObject("monitor") : null;
            boolean alive = mon != null && mon.optBoolean("alive");
            String ws = mon != null ? mon.optString("ws") : "";
            JSONArray targets = o.optJSONArray("targets");
            int n = targets != null ? targets.length() : 0;
            JSONObject kpi = o.optJSONObject("kpi");

            if (!alive) {
                return new PollResult("缠论监测 · 未运行",
                        "监控进程没有心跳。打开 DSH Go 后说「启动缠论」，或点「打开」后重试。", true);
            }
            StringBuilder d = new StringBuilder();
            d.append(n).append(" 组监控中 · ")
             .append("connected".equals(ws) ? "行情已连接" : "行情未连接");
            if (targets != null) {
                d.append("\n");
                int m = Math.min(n, 4);
                for (int i = 0; i < m; i++) {
                    JSONObject t = targets.optJSONObject(i);
                    if (t == null) continue;
                    if (i > 0) d.append(" · ");
                    d.append(t.optString("symbol")).append(" ").append(fmt(t.optDouble("price")));
                }
            }
            if (kpi != null) {
                d.append("\n24h 信号 ").append(kpi.optInt("signals_24h"))
                 .append(" · 累计 ").append(kpi.optInt("signals_total"));
            }
            d.append("\n更新 ").append(new SimpleDateFormat("HH:mm:ss", Locale.CHINA).format(new Date()));
            return new PollResult("缠论监测 · 运行中", d.toString(), false);
        } catch (Throwable e) {
            return new PollResult("缠论监测 · 未运行",
                    "连不上本机服务（" + e.getClass().getSimpleName() + "）。\n" +
                    "多半是 DSH Go 被系统停了，或监控进程没起来；点「打开」查看。", true);
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    /**
     * 量化持仓（/api/m/quant/overview）：
     * - 每 5 秒轮询一次；状态文件约 20 秒更新一轮，内容不变就不刷新通知；
     * - 标题显示仓位数 / 总收益 / 引擎状态；正文逐仓列出方向、品种、周期、数量、开仓价、浮盈；
     * - 同时带最近 2 笔离场（含原因与时间），解决「看一眼时持仓已经离场」的漏看问题；
     * - 展开后还能看到监控进程状态和更新时间；收起时优先显示最近一笔离场（空仓时）。
     */
    private PollResult queryQuant() {
        HttpURLConnection conn = null;
        String now = new SimpleDateFormat("HH:mm:ss", Locale.CHINA).format(new Date());
        try {
            URL url = new URL(QUANT_API);
            conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(3000);
            conn.setReadTimeout(3000);
            conn.setRequestProperty("Cache-Control", "no-store");
            if (conn.getResponseCode() != 200) throw new Exception("HTTP " + conn.getResponseCode());
            StringBuilder sb = new StringBuilder();
            BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), "UTF-8"));
            String line;
            while ((line = br.readLine()) != null) sb.append(line);
            br.close();

            JSONObject o = new JSONObject(sb.toString());
            if (!o.optBoolean("available", false)) {
                String reason = o.optString("reason", "状态文件不可用");
                String text = "量化状态不可用（" + reason + "）\n" + monitorLine;
                return new PollResult("量化持仓 · 未运行", text, text, false);
            }
            JSONObject engine = o.optJSONObject("engine");
            JSONObject account = o.optJSONObject("account");
            JSONArray positions = o.optJSONArray("positions");
            JSONArray recent = o.optJSONArray("recent_trades");
            int n = positions != null ? positions.length() : 0;
            double ret = account != null ? account.optDouble("return_pct", 0) : 0;
            boolean stale = engine != null && engine.optBoolean("stale", false);
            boolean halted = engine != null && engine.optBoolean("halted", false);
            boolean kill = engine != null && engine.optBoolean("kill_switch", false);

            String title = "量化持仓 " + (n > 0 ? n + "仓 " : "空仓 ") + signedPct(ret);
            if (kill) title = "量化持仓 已停止";
            else if (halted) title = "量化持仓 已暂停";
            else if (stale) title = "量化持仓 数据过期";

            StringBuilder d = new StringBuilder();
            if (stale) {
                double age = engine != null ? engine.optDouble("age", 0) : 0;
                d.append("状态 ").append(String.format(Locale.US, "%.0f", age)).append(" 秒未更新\n");
            }
            if (n > 0) {
                int m = Math.min(n, 5);
                for (int i = 0; i < m; i++) {
                    JSONObject p = positions.optJSONObject(i);
                    if (p == null) continue;
                    String side = "short".equalsIgnoreCase(p.optString("side")) ? "空" : "多";
                    String sym = shortSymbol(p.optString("symbol"));
                    String interval = p.optString("interval");
                    d.append(side).append(' ').append(sym).append(' ').append(interval)
                     .append(' ').append(fmtQty(p.optDouble("qty", 0)))
                     .append(" @").append(fmt(p.optDouble("entry_price", 0)))
                     .append(' ').append(signedPct(p.optDouble("unrealized_pct", 0))).append('\n');
                }
                if (n > m) d.append("… 另有 ").append(n - m).append(" 仓\n");
            } else {
                d.append("当前空仓\n");
            }

            String latestExit = "";
            if (recent != null && recent.length() > 0) {
                d.append("最近离场\n");
                int m = Math.min(recent.length(), 2);
                for (int i = 0; i < m; i++) {
                    JSONObject t = recent.optJSONObject(i);
                    if (t == null) continue;
                    String row = exitSummary(t);
                    if (i == 0) latestExit = row;
                    d.append("· ").append(row).append('\n');
                }
            } else {
                d.append("暂无离场记录\n");
            }
            String dt = engine != null ? engine.optString("dt", "") : "";
            String stamp = dt.length() >= 19 ? dt.substring(11, 19) : now;
            d.append(monitorLine).append(" · 状态 ").append(stamp);
            String text = d.toString();
            String content;
            if (n > 0) content = firstLine(text);
            else if (!latestExit.isEmpty()) content = "最近离场 " + latestExit;
            else content = "当前空仓 · " + monitorLine;
            return new PollResult(title, content, text, false);
        } catch (Throwable e) {
            String text = "读不到量化状态（" + e.getClass().getSimpleName() + "）\n" + monitorLine;
            return new PollResult("量化持仓 · 不可用", text, text, true);
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private String exitSummary(JSONObject t) {
        String side = "short".equalsIgnoreCase(t.optString("side")) ? "空" : "多";
        String sym = shortSymbol(t.optString("symbol"));
        String reason = reasonLabel(t.optString("reason"));
        long ts = t.optLong("exit_ts", 0);
        StringBuilder s = new StringBuilder();
        s.append(side).append(' ').append(sym).append(' ')
         .append(String.format(Locale.US, "%+.2f", t.optDouble("pnl", 0))).append(" USDT");
        if (!reason.isEmpty()) s.append("（").append(reason).append("）");
        if (ts > 0) s.append(' ').append(new SimpleDateFormat("HH:mm", Locale.CHINA)
                .format(new Date(ts * 1000L)));
        return s.toString();
    }

    private static String shortSymbol(String symbol) {
        if (symbol == null) return "";
        return symbol.endsWith("USDT") ? symbol.substring(0, symbol.length() - 4) : symbol;
    }

    private static String fmtQty(double q) {
        if (Double.isNaN(q) || Double.isInfinite(q)) return "—";
        String s = String.format(Locale.US, "%.8f", q);
        if (s.indexOf('.') >= 0) {
            int end = s.length();
            while (end > 0 && s.charAt(end - 1) == '0') end--;
            if (end > 0 && s.charAt(end - 1) == '.') end--;
            s = s.substring(0, end);
        }
        return s.isEmpty() ? "0" : s;
    }

    private static String signedPct(double v) {
        if (Double.isNaN(v) || Double.isInfinite(v)) return "—";
        return String.format(Locale.US, "%+.2f%%", v);
    }

    private static String reasonLabel(String reason) {
        if (reason == null) return "";
        switch (reason) {
            case "stop": return "止损";
            case "trailing": return "移动止损";
            case "take_profit": return "止盈";
            case "manual": return "手动";
            case "void": return "作废";
            case "flip": return "反手";
            case "cancel": return "取消";
            case "kill": return "紧急停止";
            case "invalid_structure": return "结构失效";
            case "daily_stop": return "日损";
            default: return reason;
        }
    }

    private String fmt(double v) {
        if (Double.isNaN(v) || Double.isInfinite(v)) return "—";
        if (v >= 1000) return String.format(Locale.US, "%,.1f", v);
        if (v >= 1) return String.format(Locale.US, "%.2f", v);
        return String.format(Locale.US, "%.4f", v);
    }

    // ---------------------------------------------------------------- 常驻保活
    private void initMediaSession() {
        try {
            mediaSession = new MediaSession(this, "chanlun-status");
            mediaSession.setActive(true);
            PlaybackState state = new PlaybackState.Builder()
                    .setActions(PlaybackState.ACTION_PLAY_PAUSE | PlaybackState.ACTION_STOP)
                    .setState(PlaybackState.STATE_PLAYING,
                            PlaybackState.PLAYBACK_POSITION_UNKNOWN, 1.0f)
                    .build();
            mediaSession.setPlaybackState(state);
        } catch (Throwable t) {
            Log.w(TAG, "MediaSession init failed", t);
            mediaSession = null;
        }
    }

    /**
     * 通知被划掉后立刻补回来。
     * Android 13+ 允许用户划掉前台服务通知（连 setOngoing 也拦不住），所以每 5 秒检查一次
     * getActiveNotifications()，不在就重新 notify + startForeground —— 效果上等同"划不掉"。
     * MediaStyle + MediaSession 让多数 ROM 把它归到播放器常驻卡片（类似网易云）。
     */
    private void ensureVisible() {
        try {
            NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            Notification n = lastNotification;
            if (n == null) n = buildNotification(lastTitle, lastText, false);
            boolean present = false;
            boolean quantPresent = false;
            try {
                StatusBarNotification[] act = nm.getActiveNotifications();
                if (act != null) {
                    for (StatusBarNotification a : act) {
                        if (a == null) continue;
                        if (a.getId() == NOTIF_ID) present = true;
                        if (a.getId() == QUANT_NOTIF_ID) quantPresent = true;
                    }
                }
            } catch (Throwable ignored) { }
            if (!present) {
                nm.notify(NOTIF_ID, n);
                startForeground(NOTIF_ID, n);
                Log.i(TAG, "notification was dismissed, re-posted");
            }
            Notification qn = lastQuantNotification;
            if (qn != null && !quantPresent) {
                nm.notify(QUANT_NOTIF_ID, qn);
                Log.i(TAG, "quant notification was dismissed, re-posted");
            }
        } catch (Throwable t) {
            Log.w(TAG, "ensureVisible failed", t);
        }
    }

    // ---------------------------------------------------------------- 通知
    private void updateNotification(final String title, final String text) {
        lastTitle = title;
        lastText = text;
        final Notification n = buildNotification(title, text, false);
        lastNotification = n;
        main.post(new Runnable() {
            @Override
            public void run() {
                try {
                    NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
                    nm.notify(NOTIF_ID, n);
                } catch (Throwable t) {
                    Log.w(TAG, "notify failed", t);
                }
            }
        });
    }

    private void updateQuantNotification(final String title, final String content, final String text) {
        if (title.equals(lastQuantTitle) && text.equals(lastQuantText)) return;
        lastQuantTitle = title;
        lastQuantText = text;
        final Notification n = buildQuantNotification(title, content, text);
        lastQuantNotification = n;
        main.post(new Runnable() {
            @Override
            public void run() {
                try {
                    NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
                    nm.notify(QUANT_NOTIF_ID, n);
                } catch (Throwable t) {
                    Log.w(TAG, "quant notify failed", t);
                }
            }
        });
    }

    private Notification.Builder newBuilder() {
        Notification.Builder b = null;
        if (Build.VERSION.SDK_INT >= 26) {
            // API 26+ 推荐构造函数 (Context, channelId)；构造失败再退回老构造 + setChannelId
            try {
                b = (Notification.Builder) Notification.Builder.class
                        .getConstructor(android.content.Context.class, String.class)
                        .newInstance(this, CHANNEL_ID);
            } catch (Throwable ignored) { }
        }
        if (b == null) {
            b = new Notification.Builder(this);
            if (Build.VERSION.SDK_INT >= 26) {
                for (String m : new String[]{"setChannelId", "setChannel"}) {
                    try {
                        Notification.Builder.class.getMethod(m, String.class).invoke(b, CHANNEL_ID);
                        break;
                    } catch (Throwable ignored) { }
                }
            }
        }
        return b;
    }

    /**
     * 量化持仓常驻通知：用 BigTextStyle 展开多行（逐仓 + 最近离场 + 监控状态），
     * 标题和收起行保留仓位/收益/最近离场；仍用静音渠道，不响不震。
     */
    private Notification buildQuantNotification(String title, String content, String text) {
        Notification.Builder b = newBuilder();
        b.setSmallIcon(R.drawable.notif_icon);
        b.setContentTitle(title);
        b.setContentText(content);
        try {
            b.setStyle(new Notification.BigTextStyle().bigText(text));
        } catch (Throwable ignored) { }
        b.setOngoing(true);
        b.setOnlyAlertOnce(true);
        b.setWhen(System.currentTimeMillis());
        b.setShowWhen(true);
        b.setVisibility(Notification.VISIBILITY_PUBLIC);
        try { b.setCategory(Notification.CATEGORY_STATUS); } catch (Throwable ignored) { }
        try { b.setPriority(Notification.PRIORITY_LOW); } catch (Throwable ignored) { }

        Intent open = new Intent(this, MainActivity.class);
        open.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        try { open.setData(android.net.Uri.parse(QUANT_URL)); } catch (Throwable ignored) { }
        int flags = PendingIntent.FLAG_UPDATE_CURRENT;
        try { flags |= PendingIntent.FLAG_IMMUTABLE; } catch (Throwable ignored) { }
        b.setContentIntent(PendingIntent.getActivity(this, 4, open, flags));

        Intent repost = new Intent(this, StatusService.class);
        repost.setAction(ACTION_REPOST);
        try {
            b.setDeleteIntent(PendingIntent.getService(this, 5, repost, flags));
        } catch (Throwable ignored) { }

        Intent stop = new Intent(this, StatusService.class);
        stop.setAction(ACTION_STOP);
        PendingIntent stopPi = PendingIntent.getService(this, 6, stop, flags);
        try { b.addAction(R.drawable.notif_icon, "停止常驻", stopPi); }
        catch (Throwable ignored) { b.addAction(0, "停止常驻", stopPi); }
        return b.build();
    }

    private Notification buildNotification(String title, String text, boolean badge) {
        Notification.Builder b = newBuilder();
        b.setSmallIcon(R.drawable.notif_icon);
        b.setContentTitle(title);
        b.setContentText(text.replace('\n', ' '));
        try {
            b.setStyle(new Notification.BigTextStyle().bigText(text));
        } catch (Throwable ignored) { }
        b.setOngoing(true);
        b.setOnlyAlertOnce(true);
        b.setWhen(System.currentTimeMillis());
        b.setShowWhen(true);
        b.setVisibility(Notification.VISIBILITY_PUBLIC);
        try { b.setCategory(Notification.CATEGORY_TRANSPORT); } catch (Throwable ignored) { }
        try { b.setPriority(Notification.PRIORITY_LOW); } catch (Throwable ignored) { }
        // 媒体风格：多数 ROM（含 OriginOS）把 MediaStyle 当播放器常驻卡片，更不容易被清掉，
        // 观感也接近网易云那种「后台一直在」的卡片。
        try {
            Notification.MediaStyle style = new Notification.MediaStyle();
            if (mediaSession != null) style.setMediaSession(mediaSession.getSessionToken());
            style.setShowActionsInCompactView(0);
            b.setStyle(style);
        } catch (Throwable ignored) { }

        Intent open = new Intent(this, MainActivity.class);
        open.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int flags = PendingIntent.FLAG_UPDATE_CURRENT;
        try { flags |= PendingIntent.FLAG_IMMUTABLE; } catch (Throwable ignored) { }
        b.setContentIntent(PendingIntent.getActivity(this, 1, open, flags));

        // 划掉通知时立刻回调服务补发（比 5 秒轮询更快，效果上"划不掉"）
        Intent repost = new Intent(this, StatusService.class);
        repost.setAction(ACTION_REPOST);
        try {
            b.setDeleteIntent(PendingIntent.getService(this, 3, repost, flags));
        } catch (Throwable ignored) { }

        Intent stop = new Intent(this, StatusService.class);
        stop.setAction(ACTION_STOP);
        PendingIntent stopPi = PendingIntent.getService(this, 2, stop, flags);
        try { b.addAction(R.drawable.notif_icon, "停止常驻", stopPi); }
        catch (Throwable ignored) { b.addAction(0, "停止常驻", stopPi); }
        return b.build();
    }

    /** API 26+ 必须建渠道；用反射以保持对 API 23 android.jar 的编译兼容。 */
    private void registerDynamicSignalReceiver() {
        // 动态接收器比 manifest receiver 更可靠：只要前台服务还活着，后台也能收到。
        try {
            dynamicSignalReceiver = new SignalReceiver();
            IntentFilter f = new IntentFilter(SignalReceiver.ACTION_DYNAMIC);
            // Android 13+ 跨 App 发广播给动态接收器时必须显式声明 exported；
            // target 28 的旧 overload 在部分 ROM 上默认不是 exported，导致后台收不到。
            boolean registered = false;
            if (Build.VERSION.SDK_INT >= 33) {
                try {
                    java.lang.reflect.Method m = android.content.Context.class.getMethod(
                            "registerReceiver", BroadcastReceiver.class, IntentFilter.class, int.class);
                    m.invoke(this, dynamicSignalReceiver, f, 2 /* RECEIVER_EXPORTED */);
                    registered = true;
                } catch (Throwable ignored) { }
            }
            if (!registered) registerReceiver(dynamicSignalReceiver, f);
        } catch (Throwable t) {
            Log.w(TAG, "register dynamic signal receiver failed", t);
            dynamicSignalReceiver = null;
        }
    }

    private void createChannel() {
        if (Build.VERSION.SDK_INT < 26) return;
        try {
            Class<?> chCls = Class.forName("android.app.NotificationChannel");
            Object ch = chCls.getConstructor(String.class, CharSequence.class, int.class)
                    .newInstance(CHANNEL_ID, "缠论监测 · 运行状态", 2 /* IMPORTANCE_LOW：静音但显示标题正文 */);
            NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            NotificationManager.class.getMethod("createNotificationChannel", chCls)
                    .invoke(nm, ch);
        } catch (Throwable t) {
            Log.w(TAG, "createChannel failed", t);
        }
    }
}
