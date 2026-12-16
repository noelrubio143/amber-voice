package com.amber.chat;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.os.Bundle;
import android.webkit.*;
import android.widget.EditText;

public class MainActivity extends Activity {
    private WebView web;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        web = new WebView(this);
        setContentView(web);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        web.setWebViewClient(new WebViewClient() {
            @Override
            public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) askServer();
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onPermissionRequest(PermissionRequest r) {
                String url = getPreferences(0).getString("url", "");
                if (url.startsWith("https://" + r.getOrigin().getHost())) r.grant(r.getResources());
                else r.deny();
            }
        });
        requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, 1);
        String url = getPreferences(0).getString("url", null);
        if (url == null) askServer(); else web.loadUrl(url + "/api/m/app");
    }

    private void askServer() {
        EditText in = new EditText(this);
        in.setHint("1-2-3-4.sslip.io");
        new AlertDialog.Builder(this).setTitle("Voice server URL").setView(in).setCancelable(false)
            .setPositiveButton("OK", (d, w) -> {
                String host = in.getText().toString().trim().replaceFirst("^https?://", "").replaceAll("/.*$", "");
                getPreferences(0).edit().putString("url", "https://" + host).apply();
                web.loadUrl("https://" + host + "/api/m/app");
            }).show();
    }
}
