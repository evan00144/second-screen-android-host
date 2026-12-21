package io.github.evan00144.extendo;

import android.content.Context;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.util.DisplayMetrics;
import android.util.Log;
import android.view.Display;
import android.view.Surface;
import android.view.WindowManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.Closeable;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Keeps one stream running: USB first (adb reverse to 127.0.0.1:5000), otherwise the paired
 * host's TLS port on the LAN. While on Wi-Fi it probes USB every couple of seconds and
 * hands over as soon as a cable works; the host lets the newest valid stream win.
 */
final class ConnectionManager {
    private static final String TAG = "ExtendoConnection";
    static final String USB_HOST = "127.0.0.1";
    static final int USB_PORT = 5000;
    static final int LAN_PORT = 5001;
    static final String USB = "USB";
    static final String WIFI = "Wi-Fi";

    interface Listener {
        void onConnecting(String detail);
        void onConnected(ConnectionInfo info);
        void onCursor(CursorState state);
        void onInputState(boolean accepted, boolean locked);
        void onError(String message);
        void onDisconnected();
    }

    /** The host answered the handshake with an error meant for the user (e.g. locked). */
    static class HostRefusedException extends IOException {
        HostRefusedException(String message) {
            super(message);
        }
    }

    /** The host no longer has this device on its paired list. */
    static final class UnpairedException extends HostRefusedException {
        UnpairedException(String message) {
            super(message);
        }
    }

    // adb's device-side listener answers at once; refused means no reverse rule.
    private static final int USB_CONNECT_TIMEOUT_MS = 1_000;
    private static final int LAN_CONNECT_TIMEOUT_MS = 2_000;
    private static final int HANDSHAKE_LINE_LIMIT = 64 * 1024;
    // The host answers the handshake once its display is ready (a few hundred ms).
    private static final int HANDSHAKE_TIMEOUT_MS = 5_000;
    // Hosts send a heartbeat every second while idle, so a silent socket is dead. Kept
    // above the receiver watchdog (5 s) so its more specific message wins.
    private static final int STREAM_READ_TIMEOUT_MS = 7_000;
    private static final long RECONNECT_DELAY_MS = 1_000L;
    private static final long USB_PROBE_INTERVAL_MS = 2_000L;

    private final Context appContext;
    private final Listener listener;
    private final HostStore hostStore;
    private final HostDiscovery discovery;
    private final WifiManager.WifiLock wifiLock;
    private final Object lock = new Object();
    private ExecutorService executor;
    private volatile Surface surface;
    private volatile Closeable activeSocket;
    private volatile StreamReceiver activeReceiver;
    private volatile ControlChannel activeControl;
    private volatile ConnectionInfo activeInfo;
    private final boolean hevcDecoder;
    private final StreamStats stats = new StreamStats();
    private volatile boolean streamStarted;
    private volatile String transport;
    private Link handoff;
    private long generation;
    private boolean running;
    private boolean closed;

    /** A connected, handshaken stream socket. */
    private static final class Link implements Closeable {
        final Socket stream;
        final Closeable closer;
        final BufferedInputStream input;
        final HostStore.Host host;
        ConnectionInfo info;

        Link(Socket stream, Closeable closer, HostStore.Host host) throws IOException {
            this.stream = stream;
            this.closer = closer;
            this.host = host;
            this.input = new BufferedInputStream(stream.getInputStream(), 8 * 1024);
        }

        @Override
        public void close() {
            try {
                closer.close();
            } catch (IOException ignored) {
                // Best effort during reconnect and lifecycle teardown.
            }
        }
    }

    ConnectionManager(Context context, Listener listener, HostStore hostStore, HostDiscovery discovery) {
        this.appContext = context.getApplicationContext();
        this.listener = listener;
        this.hostStore = hostStore;
        this.discovery = discovery;
        WifiManager wifi = (WifiManager) appContext.getSystemService(Context.WIFI_SERVICE);
        WifiManager.WifiLock created = null;
        if (wifi != null) {
            // Keeps the radio out of power save while streaming (the app is in the foreground).
            created = wifi.createWifiLock(WifiManager.WIFI_MODE_FULL_LOW_LATENCY, "extendo:stream");
            created.setReferenceCounted(false);
        }
        wifiLock = created;
        hevcDecoder = VideoDecoder.hardwareHevcAvailable();
        Log.i(TAG, "hardware HEVC decoder: " + (hevcDecoder ? "yes" : "no"));
    }

    void start(Surface surface) {
        if (surface == null || !surface.isValid()) {
            return;
        }
        synchronized (lock) {
            if (closed) {
                return;
            }
            this.surface = surface;
            if (running) {
                return;
            }
            running = true;
            long token = ++generation;
            executor = Executors.newSingleThreadExecutor(r -> {
                Thread thread = new Thread(r, "extendo-connection");
                thread.setDaemon(true);
                return thread;
            });
            executor.execute(() -> runConnectionLoop(token));
        }
    }

    void stop() {
        synchronized (lock) {
            running = false;
            generation++;
            closeActiveResourcesLocked();
            if (handoff != null) {
                handoff.close();
                handoff = null;
            }
            if (executor != null) {
                executor.shutdownNow();
                executor = null;
            }
        }
        releaseWifiLock();
    }

    void close() {
        synchronized (lock) {
            closed = true;
        }
        stop();
    }

    void reconnect() {
        Surface currentSurface = surface;
        stop();
        start(currentSurface);
    }

    StreamStats.Snapshot getStats() {
        return streamStarted ? stats.snapshot() : null;
    }

    /** "USB", "Wi-Fi", or null when no stream is running. */
    String getTransport() {
        return transport;
    }

    /** The running stream's handshake result, or null. */
    ConnectionInfo getConnectionInfo() {
        return activeInfo;
    }

    /** Where touch and pointer packets go; null unless the running stream negotiated input. */
    ControlChannel inputChannel() {
        ConnectionInfo info = activeInfo;
        return info != null && info.has(Features.INPUT) ? activeControl : null;
    }

    private void runConnectionLoop(long token) {
        String lastFailure = null;
        while (isCurrent(token)) {
            Link link = takeHandoff();
            String failure = null;
            if (link == null) {
                if (lastFailure == null) {
                    notifyConnecting(token, "Connecting over USB…");
                }
                try {
                    // Right after a cable pull adb may still answer for a moment; that
                    // attempt fails fast and the Wi-Fi attempt below runs in the same pass.
                    link = connectUsb();
                } catch (HostRefusedException e) {
                    failure = e.getMessage(); // the host is there over USB; Wi-Fi would say the same
                } catch (IOException e) {
                    Log.d(TAG, "USB: " + actionableMessage(e));
                }
            }
            if (link == null && failure == null && isCurrent(token)) {
                HostStore.Host host = hostStore.load();
                if (host == null) {
                    failure = "No USB connection.\nPlug in over USB, or tap PAIR WI-FI to connect wirelessly.";
                } else {
                    if (lastFailure == null) {
                        notifyConnecting(token, "Connecting to " + host.name + " over Wi-Fi…");
                    }
                    try {
                        link = connectWifi(host);
                    } catch (UnpairedException e) {
                        failure = host.name + " no longer knows this tablet.\n"
                                + "Tap PAIR WI-FI to pair again, or plug in over USB.";
                    } catch (HostRefusedException e) {
                        failure = e.getMessage();
                    } catch (IOException e) {
                        failure = actionableMessage(e) + "\nOr plug in over USB.";
                    }
                }
            }
            if (link == null) {
                if (!isCurrent(token)) {
                    return;
                }
                if (!failure.equals(lastFailure)) {
                    stats.reconnect(failure);
                    Log.w(TAG, "cannot connect: " + failure.replace('\n', ' '));
                    notifyError(token, failure);
                    lastFailure = failure;
                }
                if (!sleepBeforeReconnect(token)) {
                    return;
                }
                continue;
            }
            lastFailure = null;
            stream(token, link);
        }
    }

    private void stream(long token, Link link) {
        boolean wifi = link.host != null;
        StreamReceiver receiver = null;
        ControlChannel control = null;
        Thread probe = null;
        Exception failure = null;
        long startedNanos = System.nanoTime();
        try {
            if (!installActiveSocket(token, link.closer)) {
                link.close();
                return;
            }
            link.stream.setSoTimeout(STREAM_READ_TIMEOUT_MS);
            if (!link.info.features.isEmpty()) {
                control = new ControlChannel(link.stream.getOutputStream());
            }
            receiver = new StreamReceiver(link.closer, link.input, surface, link.info, stats,
                    control, new StreamReceiver.Events() {
                        @Override
                        public void onCursor(CursorState state) {
                            notifyCursor(token, state);
                        }

                        @Override
                        public void onInputState(boolean accepted, boolean locked) {
                            if (isCurrent(token)) {
                                listener.onInputState(accepted, locked);
                            }
                        }
                    });
            if (!installActiveReceiver(token, link.closer, receiver)) {
                receiver.close();
                return;
            }
            streamStarted = true;
            transport = link.info.transport;
            activeInfo = link.info;
            activeControl = control;
            if (wifi) {
                acquireWifiLock();
                probe = startUsbProbe(token, receiver);
            }
            Log.i(TAG, "streaming over " + link.info.transport + " " + link.info.width + "x" + link.info.height);
            notifyConnected(token, link.info);
            receiver.run();
        } catch (IOException | RuntimeException e) {
            failure = e;
        } finally {
            transport = null;
            activeInfo = null;
            activeControl = null;
            if (control != null) {
                control.close();
            }
            if (probe != null) {
                // A probe that is mid-handshake is about to hand over; let it finish.
                probe.interrupt();
                try {
                    probe.join(HANDSHAKE_TIMEOUT_MS + 1_000L);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                }
            }
            if (wifi) {
                releaseWifiLock();
            }
            if (receiver != null) {
                receiver.close();
            }
            clearActiveResources(link.closer, receiver);
            link.close();
        }

        if (!isCurrent(token)) {
            return;
        }
        if (hasHandoff()) {
            Log.i(TAG, "switching from Wi-Fi to USB");
            return;
        }
        String reason = failure == null ? "stream ended" : actionableMessage(failure);
        stats.reconnect(reason);
        boolean lasted = System.nanoTime() - startedNanos > 3_000_000_000L;
        if (!wifi && lasted && hostStore.load() != null) {
            // Cable pulled while paired: go straight to Wi-Fi, the host keeps the monitor.
            Log.i(TAG, "USB stream ended (" + reason + "); trying Wi-Fi now");
            return;
        }
        if (failure != null) {
            Log.w(TAG, "connection ended: " + reason, failure);
            notifyError(token, reason);
        } else {
            notifyDisconnected(token);
        }
        sleepBeforeReconnect(token);
    }

    /** While on Wi-Fi: as soon as USB answers a full handshake, hand that link to the loop. */
    private Thread startUsbProbe(long token, StreamReceiver receiver) {
        Thread thread = new Thread(() -> {
            while (isCurrent(token)) {
                try {
                    Thread.sleep(USB_PROBE_INTERVAL_MS);
                } catch (InterruptedException e) {
                    return;
                }
                Link usb;
                try {
                    usb = connectUsb();
                } catch (IOException e) {
                    continue;
                }
                synchronized (lock) {
                    if (closed || !running || generation != token) {
                        usb.close();
                        return;
                    }
                    if (handoff != null) {
                        handoff.close();
                    }
                    handoff = usb;
                }
                Log.i(TAG, "USB is available; leaving Wi-Fi");
                receiver.close();
                return;
            }
        }, "extendo-usb-probe");
        thread.setDaemon(true);
        thread.start();
        return thread;
    }

    private Link connectUsb() throws IOException {
        Socket socket = new Socket();
        try {
            socket.setTcpNoDelay(true);
            socket.setKeepAlive(true);
            socket.setReceiveBufferSize(32 * 1024);
            socket.connect(new InetSocketAddress(USB_HOST, USB_PORT), USB_CONNECT_TIMEOUT_MS);
        } catch (IOException e) {
            closeQuietly(socket);
            throw new IOException("Cannot connect to " + USB_HOST + ":" + USB_PORT
                    + "; run `adb reverse tcp:5000 tcp:5000` and start the host", e);
        }
        Link link = new Link(socket, socket, null);
        try {
            link.info = handshake(link, null).over(USB, null);
            return link;
        } catch (IOException | RuntimeException e) {
            link.close();
            throw e;
        }
    }

    private Link connectWifi(HostStore.Host host) throws IOException {
        List<String> addresses = new ArrayList<>();
        List<Integer> ports = new ArrayList<>();
        HostDiscovery.Found announced = discovery == null ? null : discovery.find(host);
        if (announced != null) {
            addresses.add(announced.address);
            ports.add(announced.port);
        }
        if (host.address != null && (announced == null
                || !host.address.equals(announced.address) || host.port != announced.port)) {
            addresses.add(host.address);
            ports.add(host.port);
        }
        if (addresses.isEmpty()) {
            throw new IOException("Looking for " + host.name + " on Wi-Fi…");
        }
        byte[] fingerprint = Spake2.unhex(host.fingerprint);
        IOException last = null;
        boolean timedOut = false;
        for (int i = 0; i < addresses.size(); i++) {
            String address = addresses.get(i);
            int port = ports.get(i);
            WifiSocket socket;
            try {
                socket = WifiSocket.connect(address, port, fingerprint, LAN_CONNECT_TIMEOUT_MS);
            } catch (IOException e) {
                last = e;
                timedOut |= causedBy(e, SocketTimeoutException.class);
                continue;
            }
            Link link = new Link(socket.tls, socket, host);
            try {
                link.info = handshake(link, host.token).over(WIFI, host.name);
                hostStore.rememberAddress(host.fingerprint, address, port);
                return link;
            } catch (UnpairedException e) {
                link.close();
                hostStore.forget(host.fingerprint);
                throw e;
            } catch (HostRefusedException e) {
                link.close();
                throw e;
            } catch (IOException | RuntimeException e) {
                link.close();
                last = e instanceof IOException ? (IOException) e : new IOException(e);
            }
        }
        if (announced != null && timedOut) {
            // The host announces itself, yet its port does not answer: almost always a firewall.
            throw new IOException("Can't reach " + host.name + " on port " + announced.port
                    + ". If a firewall is on, run: sudo ufw allow " + announced.port + "/tcp", last);
        }
        throw new IOException("Cannot reach " + host.name + " over Wi-Fi ("
                + actionableMessage(last) + ")", last);
    }

    private ConnectionInfo handshake(Link link, String token) throws IOException {
        link.stream.setSoTimeout(HANDSHAKE_TIMEOUT_MS);
        try {
            return performHandshake(link.input, link.stream.getOutputStream(), token);
        } catch (SocketTimeoutException e) {
            throw new IOException("Host accepted the connection but did not answer the "
                    + "handshake within " + HANDSHAKE_TIMEOUT_MS / 1000 + " s", e);
        }
    }

    private ConnectionInfo performHandshake(BufferedInputStream input, OutputStream output, String token)
            throws IOException {
        DisplayMetrics metrics = new DisplayMetrics();
        WindowManager windowManager = (WindowManager) appContext.getSystemService(Context.WINDOW_SERVICE);
        Display display = windowManager == null ? null : windowManager.getDefaultDisplay();
        if (display != null) {
            display.getRealMetrics(metrics);
        }
        int width = Math.max(1, metrics.widthPixels);
        int height = Math.max(1, metrics.heightPixels);
        if (width < height) {
            int swap = width;
            width = height;
            height = swap;
        }

        JSONObject request = new JSONObject();
        try {
            request.put("protocol", 1);
            request.put("device", deviceName());
            request.put("width", width);
            request.put("height", height);
            // Preference order; h264 is always offered (Windows and 0.23 hosts only know it).
            JSONArray decoderList = new JSONArray();
            if (hevcDecoder) {
                decoderList.put(VideoDecoder.H265);
            }
            decoderList.put(VideoDecoder.H264);
            request.put("decoder", decoderList);
            JSONArray features = new JSONArray();
            for (String feature : Features.CLIENT) {
                features.put(feature);
            }
            request.put("features", features);
            if (token != null) {
                request.put("token", token);
            }
        } catch (Exception e) {
            throw new IOException("Unable to construct handshake JSON", e);
        }
        byte[] requestBytes = (request.toString() + "\n").getBytes(StandardCharsets.UTF_8);
        output.write(requestBytes);
        output.flush();

        String line = readLine(input);
        final JSONObject response;
        try {
            response = new JSONObject(line);
        } catch (Exception e) {
            throw new ProtocolException("Host handshake is not valid JSON: " + e.getMessage());
        }
        if (response.has("error")) {
            String message = response.optString("message", "the host refused the connection");
            if ("unpaired".equals(response.optString("error"))) {
                throw new UnpairedException(message);
            }
            throw new HostRefusedException(message);
        }
        String codec = response.optString("codec", "").toLowerCase(java.util.Locale.ROOT);
        int responseWidth = response.optInt("width", 0);
        int responseHeight = response.optInt("height", 0);
        int fps = response.optInt("fps", 0);
        int bitrate = response.optInt("bitrate", 0);
        if (!VideoDecoder.H264.equals(codec) && !(hevcDecoder && VideoDecoder.H265.equals(codec))) {
            throw new ProtocolException("Host selected unsupported codec: " + codec);
        }
        // Only what both sides listed; unknown names from a newer host are ignored.
        Set<String> accepted = new HashSet<>();
        JSONArray hostFeatures = response.optJSONArray("features");
        if (hostFeatures != null) {
            for (int i = 0; i < hostFeatures.length(); i++) {
                String feature = hostFeatures.optString(i, "");
                for (String offered : Features.CLIENT) {
                    if (offered.equals(feature)) {
                        accepted.add(feature);
                    }
                }
            }
        }
        if (responseWidth <= 0 || responseHeight <= 0
                || responseWidth > 16_384 || responseHeight > 16_384) {
            throw new ProtocolException("Host returned invalid video dimensions: "
                    + responseWidth + "x" + responseHeight);
        }
        if (fps <= 0 || fps > 240) {
            throw new ProtocolException("Host returned invalid frame rate: " + fps);
        }
        if (bitrate <= 0) {
            throw new ProtocolException("Host returned invalid bitrate: " + bitrate);
        }
        Log.i(TAG, "handshake: codec " + codec + ", features " + accepted);
        return new ConnectionInfo(codec, responseWidth, responseHeight, fps, bitrate, accepted);
    }

    static String readLine(InputStream input) throws IOException {
        ByteArrayOutputStream line = new ByteArrayOutputStream();
        while (line.size() < HANDSHAKE_LINE_LIMIT) {
            int value = input.read();
            if (value < 0) {
                throw new IOException("Host closed the connection during handshake");
            }
            if (value == '\n') {
                return line.toString(StandardCharsets.UTF_8.name()).trim();
            }
            line.write(value);
        }
        throw new ProtocolException("Host handshake exceeds " + HANDSHAKE_LINE_LIMIT + " bytes");
    }

    static String deviceName() {
        String manufacturer = Build.MANUFACTURER == null ? "Android" : Build.MANUFACTURER.trim();
        String model = Build.MODEL == null ? "device" : Build.MODEL.trim();
        if (manufacturer.isEmpty()) {
            return model;
        }
        if (model.isEmpty()) {
            return manufacturer;
        }
        return manufacturer + " " + model;
    }

    private void acquireWifiLock() {
        if (wifiLock != null) {
            try {
                wifiLock.acquire();
            } catch (RuntimeException e) {
                Log.w(TAG, "Wi-Fi low-latency lock unavailable", e);
            }
        }
    }

    private void releaseWifiLock() {
        if (wifiLock != null && wifiLock.isHeld()) {
            try {
                wifiLock.release();
            } catch (RuntimeException ignored) {
                // Already released.
            }
        }
    }

    private boolean sleepBeforeReconnect(long token) {
        try {
            Thread.sleep(RECONNECT_DELAY_MS);
            return isCurrent(token);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return false;
        }
    }

    private boolean isCurrent(long token) {
        synchronized (lock) {
            return !closed && running && generation == token;
        }
    }

    private Link takeHandoff() {
        synchronized (lock) {
            Link link = handoff;
            handoff = null;
            return link;
        }
    }

    private boolean hasHandoff() {
        synchronized (lock) {
            return handoff != null;
        }
    }

    private void notifyConnecting(long token, String detail) {
        if (isCurrent(token)) {
            listener.onConnecting(detail);
        }
    }

    private void notifyConnected(long token, ConnectionInfo info) {
        if (isCurrent(token)) {
            listener.onConnected(info);
        }
    }

    private void notifyCursor(long token, CursorState state) {
        if (isCurrent(token)) {
            listener.onCursor(state);
        }
    }

    private void notifyError(long token, String message) {
        if (isCurrent(token)) {
            listener.onError(message);
        }
    }

    private void notifyDisconnected(long token) {
        if (isCurrent(token)) {
            listener.onDisconnected();
        }
    }

    private void closeActiveResourcesLocked() {
        StreamReceiver receiver = activeReceiver;
        activeReceiver = null;
        if (receiver != null) {
            receiver.close();
        }
        Closeable socket = activeSocket;
        activeSocket = null;
        closeQuietly(socket);
    }

    private boolean installActiveSocket(long token, Closeable socket) {
        synchronized (lock) {
            if (closed || !running || generation != token) {
                return false;
            }
            activeSocket = socket;
            return true;
        }
    }

    private boolean installActiveReceiver(long token, Closeable socket, StreamReceiver receiver) {
        synchronized (lock) {
            if (closed || !running || generation != token || activeSocket != socket) {
                return false;
            }
            activeReceiver = receiver;
            return true;
        }
    }

    private void clearActiveResources(Closeable socket, StreamReceiver receiver) {
        synchronized (lock) {
            if (activeReceiver == receiver) {
                activeReceiver = null;
            }
            if (activeSocket == socket) {
                activeSocket = null;
            }
        }
    }

    private static boolean causedBy(Throwable error, Class<? extends Throwable> type) {
        for (Throwable cause = error; cause != null; cause = cause.getCause()) {
            if (type.isInstance(cause)) {
                return true;
            }
        }
        return false;
    }

    static String actionableMessage(Throwable error) {
        if (error == null) {
            return "unknown error";
        }
        String message = error.getMessage();
        return message == null || message.trim().isEmpty()
                ? "Connection failed: " + error.getClass().getSimpleName()
                : message;
    }

    private static void closeQuietly(Closeable closeable) {
        if (closeable == null) {
            return;
        }
        try {
            closeable.close();
        } catch (IOException ignored) {
            // Best effort during reconnect and lifecycle teardown.
        }
    }
}
