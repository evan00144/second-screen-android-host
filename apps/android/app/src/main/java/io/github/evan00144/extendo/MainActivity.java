package io.github.evan00144.extendo;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.pm.ActivityInfo;
import android.graphics.Color;
import android.graphics.Typeface;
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
    private boolean statsVisible;
    private boolean surfaceReady;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        Log.i("ExtendoBuild", "version=" + BuildConfig.VERSION_NAME
                + " versionCode=" + BuildConfig.VERSION_CODE + " buildType=" + BuildConfig.BUILD_TYPE);
        setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE);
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
        surfaceView.setOnClickListener(view -> toggleStats());
        surfaceView.getHolder().addCallback(new SurfaceHolder.Callback() {
            @Override
            public void surfaceCreated(SurfaceHolder holder) {
                surfaceReady = true;
                connectionManager.start(holder.getSurface());
            }

            @Override
            public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {
                if (surfaceReady) {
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
        retryButton.setOnClickListener(view -> {
            if (surfaceReady) {
                connectionManager.reconnect();
            }
        });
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

        setContentView(root);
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

    private void toggleStats() {
        statsVisible = !statsVisible;
        statsView.setVisibility(statsVisible ? View.VISIBLE : View.GONE);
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
        statsView.setText(String.format(Locale.US,
                "%s\n%.0f FPS\n%s ms\n%.1f Mbps\n%d×%d\ndrop %d",
                transport == null ? "--" : transport,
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
            statusView.setText("Connecting (" + detail + ")…");
            statusView.setVisibility(View.VISIBLE);
            actions.setVisibility(View.GONE);
        });
    }

    @Override
    public void onConnected(ConnectionInfo info) {
        runOnUiThread(() -> {
            videoFrame.setAspectRatio(info.width, info.height);
            cursorOverlayView.setStreamSize(info.width, info.height);
            statusView.setVisibility(View.GONE);
            actions.setVisibility(View.GONE);
            Log.i("ExtendoMain", "connected over " + info.transport);
        });
    }

    @Override
    public void onCursor(CursorState state) {
        runOnUiThread(() -> cursorOverlayView.updateCursor(state));
    }

    @Override
    public void onError(String message) {
        runOnUiThread(() -> {
            statusView.setText(message);
            statusView.setVisibility(View.VISIBLE);
            actions.setVisibility(View.VISIBLE);
        });
    }

    @Override
    public void onDisconnected() {
        runOnUiThread(() -> {
            cursorOverlayView.clearCursor();
            statusView.setText("Host disconnected; retrying…");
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
                        connectionManager.reconnect();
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
                    connectionManager.reconnect();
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
        if (surfaceReady && surfaceView != null) {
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
        pairingExecutor.shutdownNow();
        if (connectionManager != null) {
            connectionManager.close();
        }
        super.onDestroy();
    }
}
