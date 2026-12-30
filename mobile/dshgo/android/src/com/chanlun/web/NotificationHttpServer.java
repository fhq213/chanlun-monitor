package com.chanlun.web;

import android.content.Context;
import android.util.Log;

import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.util.Locale;

/**
 * 本机 HTTP 通知入口（127.0.0.1:8899）。
 *
 * 为什么需要它：本项目跑在 proot 里，/dev/binder 不可用，Python 侧的
 * `am broadcast` 无法把通知交给 com.chanlun.web。改成由常驻前台服务开一个
 * localhost HTTP 口，Python notify_bridge 直接 POST，不经过 binder。
 *
 * 仅绑定 127.0.0.1；通知标题/正文/深链与广播入口共用 SignalReceiver.post()，
 * 因此声音、震动、点击直达图表页的行为完全一致。
 */
public final class NotificationHttpServer {
    private static final String TAG = "chanlun-notify-http";
    public static final int PORT = 8899;
    private static final int MAX_BODY = 64 * 1024;

    private final Context ctx;
    private volatile boolean running;
    private ServerSocket server;
    private Thread thread;

    public NotificationHttpServer(Context ctx) {
        this.ctx = ctx.getApplicationContext();
    }

    public synchronized void start() {
        if (running) return;
        try {
            server = new ServerSocket();
            server.setReuseAddress(true);
            server.bind(new InetSocketAddress(InetAddress.getByName("127.0.0.1"), PORT), 16);
            running = true;
            thread = new Thread(new Runnable() {
                @Override public void run() { loop(); }
            }, "chanlun-notify-http");
            thread.setDaemon(true);
            thread.start();
            Log.i(TAG, "listening 127.0.0.1:" + PORT);
        } catch (Throwable t) {
            running = false;
            closeQuietly(server);
            server = null;
            Log.w(TAG, "start failed: " + t);
        }
    }

    public synchronized void stop() {
        running = false;
        closeQuietly(server);
        server = null;
        if (thread != null) {
            thread.interrupt();
            thread = null;
        }
    }

    private void loop() {
        while (running) {
            Socket s = null;
            try {
                s = server.accept();
                s.setSoTimeout(5000);
                handle(s);
            } catch (Throwable t) {
                if (running && !(t instanceof IOException)) Log.w(TAG, "handle failed: " + t);
            } finally {
                closeQuietly(s);
            }
        }
    }

    private void handle(Socket socket) throws Exception {
        InputStream in = new BufferedInputStream(socket.getInputStream());
        ByteArrayOutputStream head = new ByteArrayOutputStream();
        int state = 0;
        int c;
        while ((c = in.read()) != -1) {
            head.write(c);
            if (state == 0 && c == '\r') state = 1;
            else if (state == 1 && c == '\n') state = 2;
            else if (state == 2 && c == '\r') state = 3;
            else if (state == 3 && c == '\n') { state = 4; break; }
            else state = 0;
            if (head.size() > 16384) break;
        }
        if (state != 4) {
            respond(socket, 400, new JSONObject().put("ok", false).put("error", "bad request"));
            return;
        }
        String headerText = head.toString("UTF-8");
        String[] lines = headerText.split("\r\n");
        if (lines.length == 0) {
            respond(socket, 400, new JSONObject().put("ok", false).put("error", "bad request"));
            return;
        }
        String[] first = lines[0].split(" ");
        if (first.length < 2) {
            respond(socket, 400, new JSONObject().put("ok", false).put("error", "bad request"));
            return;
        }
        String method = first[0].toUpperCase(Locale.US);
        String path = first[1].split("\\?")[0];
        int contentLength = 0;
        for (String line : lines) {
            int colon = line.indexOf(':');
            if (colon <= 0) continue;
            if (line.substring(0, colon).trim().equalsIgnoreCase("content-length")) {
                try { contentLength = Integer.parseInt(line.substring(colon + 1).trim()); }
                catch (Throwable ignored) { contentLength = -1; }
            }
        }
        if (contentLength < 0 || contentLength > MAX_BODY) {
            respond(socket, 413, new JSONObject().put("ok", false).put("error", "body too large"));
            return;
        }
        byte[] body = new byte[contentLength];
        int read = 0;
        while (read < contentLength) {
            int n = in.read(body, read, contentLength - read);
            if (n < 0) break;
            read += n;
        }
        if (!"/notify".equals(path)) {
            if ("/health".equals(path)) {
                respond(socket, 200, new JSONObject().put("ok", true).put("port", PORT));
            } else {
                respond(socket, 404, new JSONObject().put("ok", false).put("error", "not found"));
            }
            return;
        }
        if (!"POST".equals(method)) {
            respond(socket, 405, new JSONObject().put("ok", false).put("error", "POST only"));
            return;
        }
        JSONObject req;
        try {
            req = new JSONObject(new String(body, 0, read, "UTF-8"));
        } catch (Throwable t) {
            respond(socket, 400, new JSONObject().put("ok", false).put("error", "invalid json"));
            return;
        }
        String title = req.optString("title", "缠论信号");
        String text = req.optString("text", "");
        String url = req.optString("url", "");
        long ts = req.optLong("ts", 0L);
        boolean ok = SignalReceiver.post(ctx, title, text, url, ts);
        respond(socket, ok ? 200 : 503,
                new JSONObject().put("ok", ok).put("channel", SignalReceiver.CHANNEL_ID));
    }

    private void respond(Socket socket, int status, JSONObject body) throws IOException {
        byte[] bytes = body.toString().getBytes("UTF-8");
        OutputStream out = socket.getOutputStream();
        String reason = status == 200 ? "OK" : (status == 503 ? "Service Unavailable" : "Bad Request");
        String head = "HTTP/1.1 " + status + " " + reason + "\r\n" +
                "Content-Type: application/json; charset=utf-8\r\n" +
                "Content-Length: " + bytes.length + "\r\n" +
                "Connection: close\r\n\r\n";
        out.write(head.getBytes("UTF-8"));
        out.write(bytes);
        out.flush();
    }

    private static void closeQuietly(java.io.Closeable c) {
        if (c != null) try { c.close(); } catch (Throwable ignored) { }
    }
}
