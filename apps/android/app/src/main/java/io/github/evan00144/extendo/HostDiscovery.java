package io.github.evan00144.extendo;

import android.content.Context;
import android.net.nsd.NsdManager;
import android.net.nsd.NsdServiceInfo;
import android.util.Log;

import java.net.Inet4Address;
import java.net.InetAddress;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Finds Extendo hosts on the local network (mDNS `_extendo._tcp`, published by Avahi).
 *
 * <p>Runs while the activity is in the foreground. Resolves are serialized: older NsdManager
 * implementations reject a second concurrent resolve.
 */
final class HostDiscovery {
    private static final String TAG = "ExtendoDiscovery";
    static final String SERVICE_TYPE = "_extendo._tcp.";

    static final class Found {
        final String name;
        final String id;
        final String address;
        final int port;

        Found(String name, String id, String address, int port) {
            this.name = name;
            this.id = id;
            this.address = address;
            this.port = port;
        }
    }

    private final NsdManager nsd;
    private final Object lock = new Object();
    private final Map<String, Found> found = new LinkedHashMap<>();
    private final ArrayDeque<NsdServiceInfo> pending = new ArrayDeque<>();
    private NsdManager.DiscoveryListener discovery;
    private boolean resolving;

    HostDiscovery(Context context) {
        nsd = (NsdManager) context.getApplicationContext().getSystemService(Context.NSD_SERVICE);
    }

    void start() {
        synchronized (lock) {
            if (nsd == null || discovery != null) {
                return;
            }
            discovery = new Listener();
            try {
                nsd.discoverServices(SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, discovery);
            } catch (RuntimeException e) {
                Log.w(TAG, "mDNS discovery unavailable", e);
                discovery = null;
            }
        }
    }

    void stop() {
        synchronized (lock) {
            NsdManager.DiscoveryListener listener = discovery;
            discovery = null;
            pending.clear();
            if (listener != null) {
                try {
                    nsd.stopServiceDiscovery(listener);
                } catch (RuntimeException ignored) {
                    // Already stopped (e.g. discovery failed to start).
                }
            }
            // Entries are kept: a stale address is still worth one connection attempt.
        }
    }

    List<Found> snapshot() {
        synchronized (lock) {
            return new ArrayList<>(found.values());
        }
    }

    /** The current announcement of the paired host, or null. */
    Found find(HostStore.Host host) {
        String id = host.announcedId();
        synchronized (lock) {
            for (Found entry : found.values()) {
                if (id.equals(entry.id)) {
                    return entry;
                }
            }
        }
        return null;
    }

    private void enqueue(NsdServiceInfo info) {
        synchronized (lock) {
            if (discovery == null) {
                return;
            }
            pending.add(info);
            resolveNextLocked();
        }
    }

    @SuppressWarnings("deprecation") // resolveService works on every supported API level.
    private void resolveNextLocked() {
        if (resolving || discovery == null) {
            return;
        }
        NsdServiceInfo next = pending.poll();
        if (next == null) {
            return;
        }
        resolving = true;
        try {
            nsd.resolveService(next, new Resolver());
        } catch (RuntimeException e) {
            Log.w(TAG, "resolve failed to start", e);
            resolving = false;
        }
    }

    private void resolved(NsdServiceInfo info) {
        @SuppressWarnings("deprecation")
        InetAddress host = info.getHost();
        String name = info.getServiceName();
        if (host == null || name == null || info.getPort() <= 0) {
            return;
        }
        if (host.isLinkLocalAddress() && !(host instanceof Inet4Address)) {
            return; // Needs a scope id the host's dual-stack socket rarely gets right.
        }
        String id = "";
        Map<String, byte[]> attributes = info.getAttributes();
        if (attributes != null && attributes.get("id") != null) {
            id = new String(attributes.get("id"), StandardCharsets.UTF_8);
        }
        Found entry = new Found(name, id, host.getHostAddress(), info.getPort());
        synchronized (lock) {
            found.put(name, entry);
        }
        Log.i(TAG, "found " + name + " at " + entry.address + ":" + entry.port);
    }

    private final class Listener implements NsdManager.DiscoveryListener {
        @Override
        public void onStartDiscoveryFailed(String serviceType, int errorCode) {
            Log.w(TAG, "mDNS discovery failed to start: " + errorCode);
            synchronized (lock) {
                if (discovery == this) {
                    discovery = null;
                }
            }
        }

        @Override
        public void onStopDiscoveryFailed(String serviceType, int errorCode) {
        }

        @Override
        public void onDiscoveryStarted(String serviceType) {
        }

        @Override
        public void onDiscoveryStopped(String serviceType) {
        }

        @Override
        public void onServiceFound(NsdServiceInfo info) {
            enqueue(info);
        }

        @Override
        public void onServiceLost(NsdServiceInfo info) {
            synchronized (lock) {
                found.remove(info.getServiceName());
            }
        }
    }

    private final class Resolver implements NsdManager.ResolveListener {
        @Override
        public void onResolveFailed(NsdServiceInfo info, int errorCode) {
            Log.w(TAG, "resolve of " + info.getServiceName() + " failed: " + errorCode);
            done();
        }

        @Override
        public void onServiceResolved(NsdServiceInfo info) {
            resolved(info);
            done();
        }

        private void done() {
            synchronized (lock) {
                resolving = false;
                resolveNextLocked();
            }
        }
    }
}
