package io.github.evan00144.extendo;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.SharedPreferences;
import android.content.pm.ActivityInfo;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputFilter;
import android.text.InputType;
import android.view.Gravity;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.Switch;
import android.widget.TextView;
import android.widget.Toast;
import android.util.Log;

import java.io.IOException;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public final class MainActivity extends Activity implements ConnectionManager.Listener {
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final Runnable statsUpdater = new Runnable() {
        @Override
        public void run() {
            updateStats();
            if (!isFinishing()) {
                mainHandler.postDelayed(this, 500L);
            }
        }
    };

    private final ExecutorService pairingExecutor = Executors.newSingleThreadExecutor();
    private final Runnable hideToast = () -> this.toastView.setVisibility(View.GONE);
    private static final String PREFS = "extendo_ui";
    private static final String PREF_TOUCH = "touch";
    private static final String PREF_STATS = "stats";
    private static final String PREF_STATS_BUTTON = "stats_button";

    private ConnectionManager connectionManager;
    private HostStore hostStore;
    private HostDiscovery discovery;
    private AspectFitLayout videoFrame;
    private SurfaceView surfaceView;
    private CursorOverlayView cursorOverlayView;
    private TextView statusView;
    private TextView statsView;
    private Button retryButton;
    private Button pairButton;
    private LinearLayout actions;
    private InputView inputView;
    private TextView toastView;
    private FrameLayout menuScrim;
    private TextView menuInfo;
    private TextView menuTouchState;
    private Switch statsSwitch;
    private TextView statsButton;
    private Switch touchSwitch;
    private Button forgetButton;
    private Button disconnectButton;
    private SharedPreferences prefs;
    private boolean statsVisible;
    private boolean surfaceReady;
    // Set by Disconnect in the menu: stay idle until RECONNECT.
    private boolean userDisconnected;
    private boolean touchEnabled;
    private boolean hostAcceptsInput;
    private boolean hostLocked;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        Log.i("ExtendoBuild", "version=" + BuildConfig.VERSION_NAME
                + " versionCode=" + BuildConfig.VERSION_CODE + " buildType=" + BuildConfig.BUILD_TYPE);
        setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE);
        prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        touchEnabled = prefs.getBoolean(PREF_TOUCH, true);
        hostStore = new HostStore(this);
        discovery = new HostDiscovery(this);
        connectionManager = new ConnectionManager(this, this, hostStore, discovery);
        buildContentView();
        configureImmersiveMode();
        mainHandler.post(statsUpdater);
    }

    private void buildContentView() {
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);

        surfaceView = new SurfaceView(this);
        surfaceView.setFocusable(false);
        surfaceView.getHolder().addCallback(new SurfaceHolder.Callback() {
            @Override
            public void surfaceCreated(SurfaceHolder holder) {
                surfaceReady = true;
                if (!userDisconnected) {
                    connectionManager.start(holder.getSurface());
                }
            }

            @Override
            public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {
                if (surfaceReady && !userDisconnected) {
                    connectionManager.start(holder.getSurface());
                }
            }

            @Override
            public void surfaceDestroyed(SurfaceHolder holder) {
                surfaceReady = false;
                connectionManager.stop();
            }
        });
        // Video and cursor share one letterboxed frame so cursor coordinates map onto the
        // visible picture rather than the whole panel.
        videoFrame = new AspectFitLayout(this);
        videoFrame.addView(surfaceView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));

        cursorOverlayView = new CursorOverlayView(this);
        videoFrame.addView(cursorOverlayView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));
        // Same bounds as the picture, so letterbox bars never send input.
        inputView = new InputView(this, this::inputChannel);
        videoFrame.addView(inputView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));
        root.addView(videoFrame, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
                Gravity.CENTER));

        statusView = new TextView(this);
        statusView.setTextColor(Color.WHITE);
        statusView.setTextSize(16f);
        statusView.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        statusView.setGravity(Gravity.CENTER);
        statusView.setPadding(32, 18, 32, 18);
        statusView.setText("Waiting for display surface…");
        statusView.setBackgroundColor(0xCC202124);
        FrameLayout.LayoutParams statusParams = new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.CENTER);
        root.addView(statusView, statusParams);

        retryButton = new Button(this);
        retryButton.setText("RECONNECT");
        retryButton.setOnClickListener(view -> reconnectNow());
        pairButton = new Button(this);
        pairButton.setText("PAIR WI-FI");
        pairButton.setOnClickListener(view -> showPairDialog());

        actions = new LinearLayout(this);
        actions.setOrientation(LinearLayout.HORIZONTAL);
        actions.addView(retryButton);
        LinearLayout.LayoutParams pairParams = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        pairParams.leftMargin = 24;
        actions.addView(pairButton, pairParams);
        actions.setVisibility(View.GONE);
        FrameLayout.LayoutParams actionParams = new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.CENTER_HORIZONTAL | Gravity.BOTTOM);
        actionParams.bottomMargin = 48;
        root.addView(actions, actionParams);

        statsView = new TextView(this);
        statsView.setTextColor(Color.WHITE);
        statsView.setTextSize(13f);
        statsView.setTypeface(Typeface.MONOSPACE);
        statsView.setGravity(Gravity.START);
        statsView.setPadding(16, 12, 16, 12);
        statsView.setBackgroundColor(0xB0000000);
        statsView.setVisibility(View.GONE);
        FrameLayout.LayoutParams statsParams = new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.TOP | Gravity.START);
        statsParams.topMargin = 12;
        statsParams.leftMargin = 12;
        root.addView(statsView, statsParams);

        // Small translucent shortcut for the stats overlay. It sits in the bottom-right corner,
        // the area of an extended desktop least likely to hold controls; the menu can hide it.
        statsButton = new TextView(this);
        statsButton.setText("FPS");
        statsButton.setTextColor(0xCCFFFFFF);
        statsButton.setTextSize(11f);
        statsButton.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        statsButton.setGravity(Gravity.CENTER);
        GradientDrawable statsButtonShape = new GradientDrawable();
        statsButtonShape.setColor(0x66000000);
        statsButtonShape.setCornerRadius(dp(14));
        statsButton.setBackground(statsButtonShape);
        statsButton.setContentDescription("Show or hide stats");
        statsButton.setOnClickListener(view -> setStatsVisible(!statsVisible));
        FrameLayout.LayoutParams statsButtonParams = new FrameLayout.LayoutParams(
                dp(40), dp(28), Gravity.BOTTOM | Gravity.END);
        statsButtonParams.rightMargin = dp(10);
        statsButtonParams.bottomMargin = dp(10);
        root.addView(statsButton, statsButtonParams);

        toastView = new TextView(this);
        toastView.setTextColor(Color.WHITE);
        toastView.setTextSize(15f);
        toastView.setPadding(28, 14, 28, 14);
        toastView.setBackgroundColor(0xCC202124);
        toastView.setVisibility(View.GONE);
        toastView.setClickable(false);
        FrameLayout.LayoutParams toastParams = new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        toastParams.topMargin = 32;
        root.addView(toastView, toastParams);

        root.addView(buildMenu(), new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));
        statsButton.setVisibility(prefs.getBoolean(PREF_STATS_BUTTON, true) ? View.VISIBLE : View.GONE);
        setStatsVisible(prefs.getBoolean(PREF_STATS, false));

        setContentView(root);
    }

    // ----- In-stream menu (Back) ------------------------------------------

    private View buildMenu() {
        menuScrim = new FrameLayout(this);
        menuScrim.setBackgroundColor(0x80000000);
        menuScrim.setClickable(true);
        menuScrim.setOnClickListener(view -> closeMenu());
        menuScrim.setVisibility(View.GONE);

        LinearLayout panel = new LinearLayout(this);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setBackgroundColor(0xF2202124);
        panel.setClickable(true); // taps on the panel do not close it
        int padding = dp(20);
        panel.setPadding(padding, padding, padding, padding);

        TextView title = new TextView(this);
        title.setText("Extendo");
        title.setTextColor(Color.WHITE);
        title.setTextSize(20f);
        title.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        panel.addView(title);

        menuInfo = new TextView(this);
        menuInfo.setTextColor(0xFFDADCE0);
        menuInfo.setTextSize(14f);
        menuInfo.setPadding(0, dp(6), 0, dp(10));
        panel.addView(menuInfo);

        statsSwitch = menuSwitch("Show stats");
        statsSwitch.setOnCheckedChangeListener((view, checked) -> setStatsVisible(checked));
        panel.addView(statsSwitch);

        Switch statsButtonSwitch = menuSwitch("Stats button");
        statsButtonSwitch.setChecked(prefs.getBoolean(PREF_STATS_BUTTON, true));
        statsButtonSwitch.setOnCheckedChangeListener((view, checked) -> {
            prefs.edit().putBoolean(PREF_STATS_BUTTON, checked).apply();
            statsButton.setVisibility(checked ? View.VISIBLE : View.GONE);
        });
        panel.addView(statsButtonSwitch);

        touchSwitch = menuSwitch("Touch input");
        touchSwitch.setChecked(touchEnabled);
        touchSwitch.setOnCheckedChangeListener((view, checked) -> {
            touchEnabled = checked;
            prefs.edit().putBoolean(PREF_TOUCH, checked).apply();
            updateMenu();
        });
        panel.addView(touchSwitch);

        menuTouchState = new TextView(this);
        menuTouchState.setTextColor(0xFF9AA0A6);
        menuTouchState.setTextSize(13f);
        menuTouchState.setPadding(0, 0, 0, dp(12));
        panel.addView(menuTouchState);

        Button pair = menuButton("Pair another computer");
        pair.setOnClickListener(view -> {
            closeMenu();
            showPairDialog();
        });
        panel.addView(pair);

        forgetButton = menuButton("Forget this computer");
        forgetButton.setOnClickListener(view -> {
            HostStore.Host paired = hostStore.load();
            closeMenu();
            if (paired != null) {
                hostStore.forget(null);
                Toast.makeText(this, "Forgot " + paired.name, Toast.LENGTH_SHORT).show();
                reconnectNow();
            }
        });
        panel.addView(forgetButton);

        disconnectButton = menuButton("Disconnect");
        disconnectButton.setOnClickListener(view -> {
            closeMenu();
            if (userDisconnected) {
                reconnectNow();
            } else {
                disconnect();
            }
        });
        panel.addView(disconnectButton);

        Button exit = menuButton("Exit");
        exit.setOnClickListener(view -> finish());
        panel.addView(exit);

        FrameLayout.LayoutParams panelParams = new FrameLayout.LayoutParams(
                dp(380), FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.CENTER);
        menuScrim.addView(panel, panelParams);
        return menuScrim;
    }

    private Switch menuSwitch(String label) {
        Switch view = new Switch(this);
        view.setText(label);
        view.setTextColor(Color.WHITE);
        view.setTextSize(16f);
        view.setPadding(0, dp(6), 0, dp(6));
        return view;
    }

    private Button menuButton(String label) {
        Button button = new Button(this);
        button.setText(label);
        button.setAllCaps(false);
        return button;
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private boolean menuOpen() {
        return menuScrim.getVisibility() == View.VISIBLE;
    }

    private void openMenu() {
        inputView.release();
        updateMenu();
        menuScrim.setVisibility(View.VISIBLE);
    }

    private void closeMenu() {
        menuScrim.setVisibility(View.GONE);
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        // Back opens the menu (which has Exit) instead of leaving the display.
        if (menuOpen()) {
            closeMenu();
        } else {
            openMenu();
        }
    }

    private void updateMenu() {
        ConnectionInfo info = connectionManager.getConnectionInfo();
        if (info == null) {
            menuInfo.setText(userDisconnected ? "Disconnected" : "Not connected");
        } else {
            StringBuilder line = new StringBuilder(info.transport);
            if (info.hostName != null) {
                line.append(" · ").append(info.hostName);
            }
            line.append(" · ").append(VideoDecoder.H265.equals(info.codec) ? "H.265" : "H.264")
                    .append(" · ").append(info.width).append('×').append(info.height)
                    .append(String.format(Locale.US, " · %.1f Mbps", info.bitrate / 1_000_000.0));
            menuInfo.setText(line);
        }
        menuTouchState.setText(touchStateText(info));
        HostStore.Host paired = hostStore.load();
        forgetButton.setVisibility(paired == null ? View.GONE : View.VISIBLE);
        if (paired != null) {
            forgetButton.setText("Forget " + paired.name);
        }
        disconnectButton.setText(userDisconnected ? "Reconnect" : "Disconnect");
    }

    private String touchStateText(ConnectionInfo info) {
        if (info == null) {
            return "";
        }
        if (!info.has(Features.INPUT)) {
            return "This computer's Extendo does not support touch yet; update it.";
        }
        if (!touchEnabled) {
            return "Off on this tablet.";
        }
        if (hostLocked) {
            return "Paused: the computer is locked.";
        }
        if (!hostAcceptsInput) {
            return "Turned off on the computer (Quick Settings → Extendo).";
        }
        return "Taps, drags, pen and mouse go to the computer.";
    }

    /** Where InputView sends; null while input is off for any reason. */
    private ControlChannel inputChannel() {
        if (!touchEnabled || !hostAcceptsInput || menuOpen()) {
            return null;
        }
        return connectionManager.inputChannel();
    }

    private void showToast(String text) {
        toastView.setText(text);
        toastView.setVisibility(View.VISIBLE);
        mainHandler.removeCallbacks(hideToast);
        mainHandler.postDelayed(hideToast, 2_000L);
    }

    private void reconnectNow() {
        userDisconnected = false;
        if (surfaceReady) {
            connectionManager.reconnect();
        }
    }

    private void disconnect() {
        userDisconnected = true;
        connectionManager.stop();
        cursorOverlayView.clearCursor();
        hostAcceptsInput = false;
        statusView.setText("Disconnected.\nTap RECONNECT to show the computer's display again.");
        statusView.setVisibility(View.VISIBLE);
        actions.setVisibility(View.VISIBLE);
    }

    private void configureImmersiveMode() {
        Window window = getWindow();
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        window.setStatusBarColor(Color.BLACK);
        window.setNavigationBarColor(Color.BLACK);
        if (android.os.Build.VERSION.SDK_INT >= 30) {
            WindowInsetsController controller = window.getInsetsController();
            if (controller != null) {
                controller.hide(WindowInsets.Type.statusBars() | WindowInsets.Type.navigationBars());
                controller.setSystemBarsBehavior(
                        WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
            }
        } else {
            window.getDecorView().setSystemUiVisibility(
                    View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                            | View.SYSTEM_UI_FLAG_FULLSCREEN
                            | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                            | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                            | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                            | View.SYSTEM_UI_FLAG_LAYOUT_STABLE);
        }
    }

    private void setStatsVisible(boolean visible) {
        if (statsSwitch.isChecked() != visible) {
            statsSwitch.setChecked(visible); // calls back here once
            return;
        }
        statsVisible = visible;
        statsView.setVisibility(visible ? View.VISIBLE : View.GONE);
        prefs.edit().putBoolean(PREF_STATS, visible).apply();
        updateStats();
    }

    private void updateStats() {
        if (!statsVisible || connectionManager == null) {
            return;
        }
        StreamStats.Snapshot snapshot = connectionManager.getStats();
        if (snapshot == null) {
            statsView.setText("no stream");
            return;
        }
        String latency = snapshot.latencyMs < 0 ? "--" : Long.toString(snapshot.latencyMs);
        String transport = connectionManager.getTransport();
        ConnectionInfo info = connectionManager.getConnectionInfo();
        String codec = info == null ? "" : (VideoDecoder.H265.equals(info.codec) ? " H.265" : " H.264");
        statsView.setText(String.format(Locale.US,
                "%s\n%.0f FPS\n%s ms\n%.1f Mbps\n%d×%d\ndrop %d",
                (transport == null ? "--" : transport) + codec,
                snapshot.windowFps,
                latency,
                snapshot.windowBitrate / 1_000_000.0,
                snapshot.width,
                snapshot.height,
                snapshot.droppedFrames));
    }

    @Override
    public void onConnecting(String detail) {
        runOnUiThread(() -> {
            hostAcceptsInput = false;
            statusView.setText(detail);
            statusView.setVisibility(View.VISIBLE);
            actions.setVisibility(View.VISIBLE);
        });
    }

    @Override
    public void onConnected(ConnectionInfo info) {
        runOnUiThread(() -> {
            videoFrame.setAspectRatio(info.width, info.height);
            cursorOverlayView.setStreamSize(info.width, info.height);
            statusView.setVisibility(View.GONE);
            actions.setVisibility(View.GONE);
            // Without input-state the host never says no, so input works from the start.
            hostAcceptsInput = info.has(Features.INPUT) && !info.has(Features.INPUT_STATE);
            hostLocked = false;
            showToast("Connected over " + info.transport
                    + (info.hostName == null ? "" : " to " + info.hostName));
            if (menuOpen()) {
                updateMenu();
            }
            Log.i("ExtendoMain", "connected over " + info.transport + ", " + info.codec);
        });
    }

    @Override
    public void onCursor(CursorState state) {
        runOnUiThread(() -> cursorOverlayView.updateCursor(state));
    }

    @Override
    public void onInputState(boolean accepted, boolean locked) {
        runOnUiThread(() -> {
            boolean wasLocked = hostLocked;
            hostAcceptsInput = accepted;
            hostLocked = locked;
            if (!accepted) {
                inputView.release();
            }
            if (locked && !wasLocked && touchEnabled) {
                showToast("Touch paused: the computer is locked");
            }
            if (menuOpen()) {
                updateMenu();
            }
        });
    }

    @Override
    public void onError(String message) {
        runOnUiThread(() -> {
            hostAcceptsInput = false;
            cursorOverlayView.clearCursor();
            statusView.setText(message);
            statusView.setVisibility(View.VISIBLE);
            actions.setVisibility(View.VISIBLE);
        });
    }

    @Override
    public void onDisconnected() {
        runOnUiThread(() -> {
            hostAcceptsInput = false;
            cursorOverlayView.clearCursor();
            statusView.setText("Connection lost, reconnecting…");
            statusView.setVisibility(View.VISIBLE);
            actions.setVisibility(View.VISIBLE);
        });
    }

    // ----- Wi-Fi pairing ----------------------------------------------------

    private void showPairDialog() {
        List<HostDiscovery.Found> hosts = discovery.snapshot();
        HostStore.Host paired = hostStore.load();
        int extra = paired == null ? 1 : 2;
        String[] items = new String[hosts.size() + extra];
        for (int i = 0; i < hosts.size(); i++) {
            HostDiscovery.Found host = hosts.get(i);
            items[i] = host.name + "  (" + host.address + ")";
        }
        items[hosts.size()] = "Enter the computer's address…";
        if (paired != null) {
            items[hosts.size() + 1] = "Forget " + paired.name;
        }
        new AlertDialog.Builder(this)
                .setTitle(hosts.isEmpty()
                        ? "Pair over Wi-Fi (no computer found yet)"
                        : "Pair over Wi-Fi")
                .setItems(items, (dialog, which) -> {
                    if (which < hosts.size()) {
                        HostDiscovery.Found host = hosts.get(which);
                        beginPairing(host.address, host.port, host.name);
                    } else if (which == hosts.size()) {
                        askForAddress(paired);
                    } else {
                        hostStore.forget(null);
                        Toast.makeText(this, "Forgot " + paired.name, Toast.LENGTH_SHORT).show();
                        reconnectNow();
                    }
                })
                .setNeutralButton("Search again", (dialog, which) -> mainHandler.postDelayed(
                        this::showPairDialog, 1_000L))
                .setNegativeButton("Cancel", null)
                .show();
    }

    private void askForAddress(HostStore.Host paired) {
        EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setHint("192.168.1.10");
        input.setSingleLine(true);
        if (paired != null && paired.address != null) {
            input.setText(paired.address);
        }
        new AlertDialog.Builder(this)
                .setTitle("Computer's address")
                .setMessage("The computer's IP address on this Wi-Fi network "
                        + "(on Ubuntu: Settings → Wi-Fi → ⚙).")
                .setView(padded(input))
                .setPositiveButton("Next", (dialog, which) -> {
                    String text = input.getText().toString().trim();
                    int port = ConnectionManager.LAN_PORT;
                    int colon = text.lastIndexOf(':');
                    if (colon > 0 && text.indexOf(':') == colon) {
                        try {
                            port = Integer.parseInt(text.substring(colon + 1));
                        } catch (NumberFormatException ignored) {
                            port = -1;
                        }
                        text = text.substring(0, colon);
                    }
                    if (text.isEmpty() || port <= 0 || port > 65_535) {
                        Toast.makeText(this, "Not a valid address", Toast.LENGTH_SHORT).show();
                        return;
                    }
                    beginPairing(text, port, text);
                })
                .setNegativeButton("Cancel", null)
                .show();
    }

    private void beginPairing(String address, int port, String name) {
        Toast.makeText(this, "Contacting " + name + "…", Toast.LENGTH_SHORT).show();
        pairingExecutor.execute(() -> {
            try {
                WifiPairing pairing = WifiPairing.open(address, port, ConnectionManager.deviceName());
                runOnUiThread(() -> askForCode(pairing, address, port, name, null));
            } catch (IOException e) {
                Log.w("ExtendoPairing", "pairing with " + address + " failed", e);
                runOnUiThread(() -> showPairingError(ConnectionManager.actionableMessage(e)));
            }
        });
    }

    private void askForCode(WifiPairing pairing, String address, int port, String name, String error) {
        if (isFinishing()) {
            pairingExecutor.execute(pairing::close);
            return;
        }
        EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_NUMBER);
        input.setFilters(new InputFilter[] {new InputFilter.LengthFilter(6)});
        input.setHint("6-digit code");
        input.setTextSize(28f);
        input.setGravity(Gravity.CENTER);
        input.setSingleLine(true);
        AlertDialog dialog = new AlertDialog.Builder(this)
                .setTitle("Enter the code shown on " + name)
                .setMessage(error != null ? error
                        : "The Extendo menu in the computer's Quick Settings now shows a 6-digit code.")
                .setView(padded(input))
                .setPositiveButton("Pair", (d, which) -> {
                    String code = input.getText().toString().trim();
                    if (!code.matches("[0-9]{6}")) {
                        askForCode(pairing, address, port, name, "The code has 6 digits.");
                        return;
                    }
                    submitCode(pairing, address, port, name, code);
                })
                .setNegativeButton("Cancel", (d, which) -> pairingExecutor.execute(pairing::close))
                .setOnCancelListener(d -> pairingExecutor.execute(pairing::close))
                .create();
        dialog.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE);
        dialog.show();
        input.requestFocus();
    }

    private void submitCode(WifiPairing pairing, String address, int port, String name, String code) {
        pairingExecutor.execute(() -> {
            try {
                HostStore.Host host = pairing.submit(code, name);
                hostStore.save(host);
                runOnUiThread(() -> {
                    Toast.makeText(this, "Paired with " + host.name, Toast.LENGTH_LONG).show();
                    reconnectNow();
                });
            } catch (WifiPairing.WrongCodeException e) {
                // The host keeps the same code on screen for a few more tries.
                pairing.close();
                try {
                    WifiPairing retry = WifiPairing.open(address, port, ConnectionManager.deviceName());
                    runOnUiThread(() -> askForCode(retry, address, port, name, e.getMessage()));
                } catch (IOException again) {
                    runOnUiThread(() -> showPairingError(ConnectionManager.actionableMessage(again)));
                }
                return;
            } catch (IOException | RuntimeException e) {
                Log.w("ExtendoPairing", "pairing failed", e);
                runOnUiThread(() -> showPairingError(ConnectionManager.actionableMessage(e)));
            }
            pairing.close();
        });
    }

    private void showPairingError(String message) {
        if (isFinishing()) {
            return;
        }
        new AlertDialog.Builder(this)
                .setTitle("Pairing failed")
                .setMessage(message)
                .setPositiveButton("OK", null)
                .show();
    }

    private View padded(View child) {
        FrameLayout frame = new FrameLayout(this);
        int padding = Math.round(20 * getResources().getDisplayMetrics().density);
        frame.setPadding(padding, padding / 2, padding, 0);
        frame.addView(child);
        return frame;
    }

    @Override
    protected void onResume() {
        super.onResume();
        configureImmersiveMode();
        discovery.start();
        if (surfaceReady && surfaceView != null && !userDisconnected) {
            connectionManager.start(surfaceView.getHolder().getSurface());
        }
    }

    @Override
    protected void onPause() {
        if (connectionManager != null) {
            connectionManager.stop();
        }
        discovery.stop();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        mainHandler.removeCallbacks(statsUpdater);
        mainHandler.removeCallbacks(hideToast);
        pairingExecutor.shutdownNow();
        if (connectionManager != null) {
            connectionManager.close();
        }
        super.onDestroy();
    }
}
