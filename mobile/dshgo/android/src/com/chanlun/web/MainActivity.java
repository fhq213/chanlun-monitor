package com.chanlun.web;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ActivityInfo;
import android.os.Build;
import android.graphics.Color;
import android.os.Bundle;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

/**
 * 缠论监测 · 独立窗口（WebView 壳）
 *
 * 只是把 http://127.0.0.1:8765/m/ 装进一个没有地址栏的原生窗口里：
 * 有自己的图标、名字，可以放桌面，像一个 App。
 */
public class MainActivity extends Activity {

    private static final String URL = "http://127.0.0.1:8765/m3/?v=57&nosw=1";
    private static final int BG = Color.rgb(18, 18, 18);

    private WebView webView;
    private FrameLayout root;
    private LinearLayout errorView;
    private ProgressBar progress;

    /**
     * 图表全屏桥（R75）：前端点「⛶」时让 Activity 真正切横屏。
     *
     * 为什么必须由原生切：WebView 里用 CSS rotate(90deg) 假装横屏，
     * 会让 lightweight-charts 的 pointer 命中测试与 overlay 尺寸错位
     * （实测双指缩放失效、中枢错位）。只有真正改变视口方向，
     * 图表库才会按新的宽高重新布局。
     */
    public class ChartHost {
        @JavascriptInterface
        public void setLandscape(final boolean on) {
            runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    try {
                        setRequestedOrientation(on
                                ? ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
                                : ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED);
                    } catch (Throwable ignored) {
                    }
                }
            });
        }

        @JavascriptInterface
        public boolean isApp() {
            return true;
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        try {
            Window w = getWindow();
            w.addFlags(WindowManager.LayoutParams.FLAG_DRAWS_SYSTEM_BAR_BACKGROUNDS);
            w.setStatusBarColor(BG);
            w.setNavigationBarColor(BG);
        } catch (Throwable ignored) {
        }

        root = new FrameLayout(this);
        root.setBackgroundColor(BG);

        webView = new WebView(this);
        webView.setBackgroundColor(BG);
        WebSettings s = webView.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setCacheMode(WebSettings.LOAD_NO_CACHE);

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageFinished(WebView view, String url) {
                hideError();
                if (progress != null) progress.setVisibility(View.GONE);
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request != null && request.isForMainFrame()) showError();
            }

            @SuppressWarnings("deprecation")
            @Override
            public void onReceivedError(WebView view, int errorCode, String description, String failingUrl) {
                showError();
            }

            @SuppressWarnings("deprecation")
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                return intercept(url);
            }
        });

        // 加载进度条
        progress = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        progress.setMax(100);
        progress.setVisibility(View.VISIBLE);
        FrameLayout.LayoutParams plp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(2), Gravity.TOP);
        root.addView(progress, plp);

        root.addView(webView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        buildErrorView();
        setContentView(root);
        startStatusService();
        requestNotifPermission();
        // 每次启动清一次 WebView 缓存，避免前端改版后仍加载旧 JS
        try { webView.clearCache(true); } catch (Throwable ignored) {}
        // 前端全屏用：window.ChartHost.setLandscape(true/false)
        try { webView.addJavascriptInterface(new ChartHost(), "ChartHost"); } catch (Throwable ignored) {}
        String deep = urlFromIntent(getIntent());
        webView.loadUrl(deep != null ? deep : URL);
    }

    /**
     * 通知点击带来的深链（2026-11-13 用户要求）。
     * 只接受本机手机页地址，防止广播里的任意字符串把 WebView 带到外网。
     */
    private String urlFromIntent(Intent intent) {
        if (intent == null) return null;
        String u = intent.getDataString();
        if (u == null || u.isEmpty()) u = intent.getStringExtra("url");
        if (u == null) return null;
        u = u.trim();
        if (u.startsWith("http://127.0.0.1:8765") || u.startsWith("http://localhost:8765")) {
            return u;
        }
        return null;
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        String deep = urlFromIntent(intent);
        if (deep != null && webView != null) {
            hideError();
            webView.loadUrl(deep);
        }
    }

    private boolean intercept(String url) {
        if (url == null) return true;
        if (url.startsWith("http://127.0.0.1:8765") || url.startsWith("http://localhost:8765")) {
            return false;
        }
        try {
            android.content.Intent i = new android.content.Intent(
                    android.content.Intent.ACTION_VIEW, android.net.Uri.parse(url));
            startActivity(i);
        } catch (Throwable ignored) {
        }
        return true;
    }

    private void buildErrorView() {
        errorView = new LinearLayout(this);
        errorView.setOrientation(LinearLayout.VERTICAL);
        errorView.setGravity(Gravity.CENTER);
        errorView.setBackgroundColor(BG);
        errorView.setVisibility(View.GONE);

        TextView title = new TextView(this);
        title.setText("连不上缠论监测");
        title.setTextColor(Color.WHITE);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 20);
        title.setGravity(Gravity.CENTER);
        errorView.addView(title);

        TextView hint = new TextView(this);
        hint.setText("服务可能还没启动，或 DSH Go 被系统停掉了。\n点下面重试；仍不行就在 DSH 里说「启动缠论」。");
        hint.setTextColor(Color.rgb(170, 170, 170));
        hint.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        hint.setGravity(Gravity.CENTER);
        hint.setPadding(dp(28), dp(12), dp(28), dp(20));
        errorView.addView(hint);

        Button retry = new Button(this);
        retry.setText("重试");
        retry.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                hideError();
                if (progress != null) progress.setVisibility(View.VISIBLE);
                webView.loadUrl(URL);
            }
        });
        errorView.addView(retry);

        root.addView(errorView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
    }

    private void showError() {
        if (progress != null) progress.setVisibility(View.GONE);
        if (errorView != null) errorView.setVisibility(View.VISIBLE);
        if (webView != null) webView.setVisibility(View.GONE);
    }

    private void hideError() {
        if (errorView != null) errorView.setVisibility(View.GONE);
        if (webView != null) webView.setVisibility(View.VISIBLE);
    }

    private int dp(int v) {
        return (int) (v * getResources().getDisplayMetrics().density + 0.5f);
    }

    /** 拉起常驻状态通知的前台服务（通知栏「缠论监测 · 运行中」）。 */
    private void startStatusService() {
        Intent svc = new Intent(this, StatusService.class);
        svc.setAction(StatusService.ACTION_START);
        try {
            if (Build.VERSION.SDK_INT >= 26) {
                Context.class.getMethod("startForegroundService", Intent.class)
                        .invoke(this, svc);
            } else {
                startService(svc);
            }
        } catch (Throwable t) {
            try { startService(svc); } catch (Throwable ignored) { }
        }
    }

    /** Android 13+ 需要运行时通知权限；低版本调用是空操作。 */
    private void requestNotifPermission() {
        if (Build.VERSION.SDK_INT < 33) return;
        try {
            requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 101);
        } catch (Throwable ignored) { }
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (webView != null && webView.getUrl() == null) {
            webView.loadUrl(URL);
        }
    }

    @Override
    protected void onDestroy() {
        if (webView != null) {
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
